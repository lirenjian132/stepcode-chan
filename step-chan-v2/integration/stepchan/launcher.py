"""StepCode 娘的启动器：拉起 StepCode，并尽可能把背景板接进它的主页面。

这个模块是 StepCode 的客人，不是进程管家。注入路上的任何失败都只让背景板退场，
StepCode 继续运行；收尾也只停状态监听和素材服务，绝不主动关闭或结束 StepCode。
页面地址可能带登录令牌，因此日志与通知统一先脱敏，且不记录页面 targetInfo。

和 StepCode 的生死关系（实测）：
- 带注入启动走调试管道，管道的两端在启动器手里：**启动器一退出，StepCode 立刻跟着退出**（不是「照常运行」）。
  所以带注入启动之后启动器必须守到 StepCode 自己退出——注入流程里出任何异常都只记日志、接着守；
  Ctrl+C / 终止信号要连发两次才算数，SIGHUP（关终端）不算。
- 普通启动（没注入）的 StepCode 是独立进程，启动器立刻返回，和它再无关系。
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Optional


# 直接执行本文件时把项目根加进搜索路径；包内导入时仍走同一个模块身份。
if __package__ in (None, ""):
    _PROJECT_ROOT = Path(__file__).resolve().parents[2]
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))

from integration.stepchan import assets, board, cdp, state_watcher


DEFAULT_EXE = "/Applications/StepCode.app/Contents/MacOS/StepCode"
DEFAULT_SESSIONS_ROOT = "~/.stepcode/agent/sessions"
DEFAULT_LOG_PATH = "~/Library/Logs/StepChan/launcher.log"
PAGE_URL_PREFIX = "http://127.0.0.1"
SHELL_ENV_FLAG = "STEPCODE_DESKTOP_SHELL_ENV"

EXIT_OK, EXIT_ERROR, EXIT_NO_EXE, EXIT_ALREADY_RUNNING = 0, 1, 2, 3

_LOG_LIMIT = 2 * 1024 * 1024
_MOUNT_TIMEOUT = 25.0
_MOUNT_INTERVAL = 0.1
_EXIT_POLL_INTERVAL = 0.25
_FORWARD_FAILURE_LIMIT = 5
# 看门狗：页面自己那道之外的第二道。正常开机动画 16 秒上下，黑幕只在挂载之前存在
_WATCHDOG_INTERVAL = 1.0
_COVER_LIMIT = 20.0
_STUCK_LIMIT = 45.0
# 带注入启动时 Ctrl+C / 终止信号要在这个窗口内连发两次才让启动器退出
_STOP_CONFIRM_WINDOW = 5.0

_MOUNT_STATUS_EXPRESSION = (
    "(() => { const s = window.__stepChan; "
    "return s ? { ready: !!s.ready, error: s.error || null } : null; })()"
)
_FORWARD_FUNCTION = (
    "(s) => { if (window.stepStage && window.stepStage.setState) { "
    "window.stepStage.setState(s); return true; } return false; }"
)
_HEALTH_EXPRESSION = (
    "(() => { const s = window.__stepChan; return s && s.health ? s.health() : null; })()"
)
# 放弃注入时让页面里那份脚本收摊（只在它还没自己拆掉时）：撤黑幕、还原宿主界面
_SHUTDOWN_IF_PRESENT = (
    "(() => { const s = window.__stepChan; "
    "if (s && s.shutdown && !s.error) s.shutdown('launcher: injection abandoned'); })()"
)
_DROP_COVER_EXPRESSION = (
    "(() => { if (document.documentElement) "
    "document.documentElement.removeAttribute('data-stepchan-cover'); "
    "const style = document.getElementById('stepchan-cover-style'); "
    "if (style) style.remove(); })()"
)


def _shutdown_expression(reason: str) -> str:
    return "(() => {{ const s = window.__stepChan; if (s && s.shutdown) s.shutdown({}); }})()".format(
        json.dumps(reason, ensure_ascii=False)
    )


def _stepcode_version(executable: str) -> str:
    """从应用包的 Info.plist 读版本（只读）：StepCode 会自动更新，日志里要留它是哪一版。"""
    try:
        with (Path(executable).resolve().parents[1] / "Info.plist").open("rb") as handle:
            info = plistlib.load(handle)
        return "{} ({})".format(
            info.get("CFBundleShortVersionString", "?"), info.get("CFBundleVersion", "?")
        )
    except Exception:
        return "未知"

# 先隐藏整段本机页面地址，再隐藏散落在异常文本里的 token。
_PAGE_URL_RE = re.compile(r"https?://127\.0\.0\.1:\d+(?:/[^\s\"'<>]*)?", re.IGNORECASE)
_TOKEN_RE = re.compile(r"#token=[^\s\"'#]*", re.IGNORECASE)


def _redact(text: Any) -> str:
    """日志和通知共用的脱敏；页面完整地址不离开本模块。"""
    value = str(text)

    def hide_page(match: re.Match) -> str:
        address = match.group(0)
        if re.search(r"#token=", address, re.IGNORECASE):
            return "<stepcode-page>#token=<hidden>"
        return "<stepcode-page>"

    value = _PAGE_URL_RE.sub(hide_page, value)
    return _TOKEN_RE.sub("#token=<hidden>", value)


class LauncherError(Exception):
    """启动器主动退出；exit_code 供命令行入口返回。"""

    def __init__(self, message: str, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class _Logger:
    """逐行加时间戳并脱敏；日志不可写时也不能影响 StepCode 启动。"""

    def __init__(self, path: Any, quiet: bool = False) -> None:
        self.path = Path(path).expanduser()
        self.quiet = quiet
        self._lock = threading.Lock()
        self._handle = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > _LOG_LIMIT:
                # 这是启动器自己的日志，超过上限时从空文件重新开始。
                with self.path.open("w", encoding="utf-8"):
                    pass
            self._handle = self.path.open("a", encoding="utf-8")
        except OSError:
            self._handle = None

    def write(self, message: Any) -> None:
        safe = _redact(message)
        lines = safe.splitlines() or [""]
        with self._lock:
            for line in lines:
                stamped = "{} {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), line)
                if self._handle is not None:
                    try:
                        self._handle.write(stamped + "\n")
                        self._handle.flush()
                    except (OSError, ValueError):
                        try:
                            self._handle.close()
                        except (OSError, ValueError):
                            pass
                        self._handle = None
                if not self.quiet:
                    try:
                        sys.stderr.write(stamped + "\n")
                        sys.stderr.flush()
                    except (OSError, ValueError):
                        pass

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None


def _applescript_quote(value: str) -> str:

    return '"{}"'.format(value.replace("\\", "\\\\").replace('"', '\\"'))


def _default_notifier(title: str, message: str) -> None:
    """通知只是礼貌提示，失败或超时都不影响启动流程。"""
    script = "display notification {} with title {}".format(
        _applescript_quote(message), _applescript_quote(title)
    )
    subprocess.run(
        ["/usr/bin/osascript", "-e", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=3.0,
    )


def _default_is_running() -> bool:
    """只用只读查询判断单实例；查询失败时不凭空断定 StepCode 正在运行。"""
    try:
        result = subprocess.run(
            ["/usr/bin/pgrep", "-x", "StepCode"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


class Launcher:
    """一次启动的编排器；所有外部依赖都从构造参数注入，便于无副作用测试。"""

    def __init__(
        self,
        project_root,
        *,
        stepcode_exe=DEFAULT_EXE,
        sessions_root=DEFAULT_SESSIONS_ROOT,
        log_path=DEFAULT_LOG_PATH,
        inject=True,
        env=None,
        browser_factory=None,
        popen_factory=None,
        server_factory=None,
        watcher_factory=None,
        is_running=None,
        notifier=None,
        clock=time.monotonic,
        sleep=time.sleep,
    ) -> None:
        self.project_root = Path(project_root).expanduser()
        self.stepcode_exe = os.path.expanduser(os.fspath(stepcode_exe))
        self.sessions_root = sessions_root
        self.log_path = os.path.expanduser(os.fspath(log_path))
        self.inject = bool(inject)

        self._env = os.environ.copy()
        if env is not None:
            self._env.update({str(key): str(value) for key, value in dict(env).items()})

        self._browser_factory = cdp.PipeBrowser if browser_factory is None else browser_factory
        self._popen_factory = subprocess.Popen if popen_factory is None else popen_factory
        self._server_factory = assets.AssetServer if server_factory is None else server_factory
        self._watcher_factory = (
            state_watcher.StateWatcher if watcher_factory is None else watcher_factory
        )
        self._is_running = _default_is_running if is_running is None else is_running
        self._notifier = _default_notifier if notifier is None else notifier
        self._clock = time.monotonic if clock is None else clock
        self._sleep = time.sleep if sleep is None else sleep

        self.browser = None
        self.session = None
        self.server = None
        self._watcher = None
        self._script = None
        self._script_id = None  # addScriptToEvaluateOnNewDocument 返回的注册号；放弃注入时按它撤回
        self._inject = False
        self._prepared = False
        self._watching = False
        self._watch = {"at": None, "cover": 0.0, "stuck": 0.0, "since": None}

        self._stop_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._state_lock = threading.Lock()
        self._forward_failures = 0
        self._forward_disabled = False

        self.quiet = False
        self._logger = _Logger(self.log_path)

    def _log(self, message: Any) -> None:
        self._logger.quiet = self.quiet
        self._logger.write(message)

    def _notify(self, title: str, message: str) -> None:
        try:
            self._notifier(_redact(title), _redact(message))
        except Exception:
            pass

    def _launch_env(self) -> Dict[str, str]:
        env = dict(self._env)
        # 让从终端或工具 shell 拉起的 StepCode 也读取登录 shell 环境，和 Dock 启动一致。
        env[SHELL_ENV_FLAG] = "1"
        return env

    def _stop_server(self) -> None:
        server = self.server
        self.server = None
        if server is None:
            return
        try:
            server.stop()
        except Exception as exc:
            self._log("停止素材服务失败（{}）".format(_redact(exc)))

    def prepare(self) -> bool:
        """预检并准备注入；返回 False 表示后续走普通启动。"""
        if self._prepared:
            return self._inject

        if not os.path.isfile(self.stepcode_exe) or not os.access(self.stepcode_exe, os.X_OK):
            message = "找不到可执行的 StepCode：{}".format(self.stepcode_exe)
            self._log(message)
            self._notify("StepCode 娘", message)
            raise LauncherError(message, EXIT_NO_EXE)
        self._log("StepCode 版本：{}".format(_stepcode_version(self.stepcode_exe)))

        try:
            already_running = bool(self._is_running())
        except Exception as exc:
            # 单实例检查本身出错时不要挡住启动；StepCode 自己仍会处理单实例竞争。
            self._log("检查 StepCode 是否运行失败（{}），继续启动".format(_redact(exc)))
            already_running = False
        if already_running:
            message = "StepCode 已经在运行，请先退出它再从这里启动"
            self._log(message)
            self._notify("StepCode 娘", message)
            raise LauncherError(message, EXIT_ALREADY_RUNNING)

        if not self.inject:
            self._inject = False
            self._prepared = True
            return False

        try:
            server = self._server_factory(self.project_root)
            self.server = server
            server.start()
            base_url = server.url("panel/")
            script = board.build_init_script(self.project_root, base_url, host="127.0.0.1")
        except Exception as exc:
            self._log("注入不可用（{}），改为普通启动".format(_redact(exc)))
            self._stop_server()
            self._script = None
            self._inject = False
            self._prepared = True
            return False

        self._script = script
        self._inject = True
        self._prepared = True
        return True

    def _run_plain(self) -> int:
        try:
            proc = self._popen_factory(
                [self.stepcode_exe],
                env=self._launch_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            raise LauncherError(
                "启动 StepCode 失败（{}）".format(_redact(exc)), EXIT_ERROR
            ) from exc
        self._log("StepCode 已普通启动（pid={}）".format(getattr(proc, "pid", "unknown")))
        return EXIT_OK

    def _run_injected(self) -> int:
        try:
            browser = self._browser_factory()
            self.browser = browser
            browser.launch(
                [self.stepcode_exe],
                env=self._launch_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            self._log("带注入启动 StepCode 失败（{}）".format(_redact(exc)))
            self._stop_server()
            try:
                already_up = bool(browser.running)
            except Exception:
                already_up = False
            if already_up:
                # 进程其实已经起来了（摆调试管道的中途出的错）：不能再起一个（单实例），守着它
                self._log("StepCode 进程已经在运行，启动器守着它直到退出")
                return self._wait_for_exit(browser)
            try:
                self._log("改为普通启动")
                return self._run_plain()
            except LauncherError:
                raise
            except Exception as plain_exc:
                self._log("普通启动也失败了（{}）".format(_redact(plain_exc)))
                raise LauncherError(
                    "启动 StepCode 失败（{}）".format(_redact(plain_exc)), EXIT_ERROR
                ) from plain_exc

        self._log("StepCode 已带注入启动（pid={}）".format(getattr(browser, "pid", "unknown")))

        # 从这一刻起启动器不能先于 StepCode 退出：调试管道一断，StepCode 就跟着退出。
        # 所以之后的任何异常都只记日志，然后照旧守到它自己退出。
        try:
            return self._inject_board(browser)
        except Exception:
            self._log("注入流程出错了（StepCode 不受影响）：\n{}".format(_redact(traceback.format_exc())))
            self._abandon_injection(browser)
            return self._wait_for_exit(browser)

    def _inject_board(self, browser) -> int:
        """找到主页面、注册引导脚本、确认挂上、转发状态；最后守到 StepCode 退出。"""
        try:
            page = browser.find_page(PAGE_URL_PREFIX, timeout=30)
        except Exception as exc:
            self._log(
                "没等到 StepCode 的主页面（{}），不再注入；StepCode 照常运行".format(
                    _redact(exc)
                )
            )
            self._stop_server()
            return self._wait_for_exit(browser)

        try:
            self.session = browser.attach(page["targetId"])
        except Exception as exc:
            self._log("附加 StepCode 主页面失败（{}），不再注入".format(_redact(exc)))
            self._stop_server()
            return self._wait_for_exit(browser)

        try:
            browser.call("Page.enable", session=self.session)
        except Exception as exc:
            # Page.enable 只是辅助能力，失败不阻止注册引导脚本。
            self._log("启用页面事件失败（{}），继续尝试注入".format(_redact(exc)))

        try:
            registered = browser.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": self._script},
                session=self.session,
            )
        except Exception as exc:
            self._log("注册注入脚本失败（{}），不再注入".format(_redact(exc)))
            self._stop_server()
            return self._wait_for_exit(browser)
        if isinstance(registered, dict):
            self._script_id = registered.get("identifier")
        # 从这一刻起页面里可能有我们铺的黑幕：守到退出为止，顺便看着它
        self._watching = True

        if not self._confirm_mounted(browser):
            self._abandon_injection(browser)
            return self._wait_for_exit(browser)

        self._start_watcher()
        return self._wait_for_exit(browser)

    def _abandon_injection(self, browser) -> None:
        """放弃注入：页面里那份脚本先收摊，再撤掉注册，最后停素材服务。

        撤注册这一步不能省：脚本还注册着的话，素材服务停了之后用户一重载页面，
        又会铺一遍黑幕、播一段没有素材的开机动画。"""
        if self.session is not None:
            try:
                browser.evaluate(self.session, _SHUTDOWN_IF_PRESENT, timeout=3.0)
            except Exception as exc:
                self._log("让页面里的背景板收摊失败（{}）".format(_redact(exc)))
            if self._script_id:
                try:
                    browser.call(
                        "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": self._script_id},
                        session=self.session,
                        timeout=3.0,
                    )
                except Exception as exc:
                    self._log("撤回注入脚本失败（{}）".format(_redact(exc)))
        self._script_id = None
        self._stop_server()

    def _confirm_mounted(self, browser) -> bool:
        """确认页面真的挂上。

        新文档脚本只对「注册之后才开始的文档」生效：附加得晚时这一份文档已经开始了，脚本赶不上，
        读到的就是「页面里有我们的脚本吗——没有」。这时在当前文档里补执行一次脚本就够（脚本开头有防重复的闸，
        已经跑过的文档里是空操作）。不重载页面：那等于把 StepCode 的界面重新加载一遍。
        「没有脚本」这个读数本身会骗人——页面正在导航时，这一条命令可能落在被换掉的那份旧文档上，
        所以它不触发任何一次性的动作，只按固定节拍重试，直到读到挂上（或出错、或超时）。"""
        deadline = self._clock() + _MOUNT_TIMEOUT
        next_inplace = None

        # 迭代上限是假时钟不动时的保险丝；正常情况下由 25 秒 deadline 决定结束。
        for _ in range(250):
            if self._stop_event.is_set() or self._clock() >= deadline:
                break
            try:
                status = browser.evaluate(
                    self.session, _MOUNT_STATUS_EXPRESSION, timeout=2.0
                )
            except Exception:
                # 页面正在导航或没有脚本上下文，下一拍再读。
                self._sleep(_MOUNT_INTERVAL)
                continue

            if isinstance(status, dict):
                if status.get("ready") is True:
                    self._log("背景板已挂载")
                    return True
                error = status.get("error")
                if error:
                    self._log(
                        "背景板挂载失败（{}），页面已自行恢复".format(_redact(error))
                    )
                    return False
            elif status is None and (
                next_inplace is None or self._clock() >= next_inplace
            ):
                # 这份文档里没有我们的脚本：补执行一次。读数可能来自被换掉的旧文档，
                # 所以不是「补一次就够」——按节拍重来，直到在哪一份文档里读到为止。
                try:
                    browser.evaluate(self.session, self._script, timeout=3.0)
                except Exception:
                    pass
                next_inplace = self._clock() + 1.0

            self._sleep(_MOUNT_INTERVAL)

        self._log("背景板 {} 秒内未挂上，停止注入；StepCode 照常运行".format(int(_MOUNT_TIMEOUT)))
        return False

    def _start_watcher(self) -> None:
        try:
            watcher = self._watcher_factory(self.sessions_root, on_change=self._on_state)
            self._watcher = watcher
            watcher.start()
        except Exception as exc:
            self._log("状态监听启动失败（{}），背景板继续运行".format(_redact(exc)))
            return

        try:
            initial_state = watcher.state
        except Exception as exc:
            self._log("读取初始状态失败（{}）".format(_redact(exc)))
            return
        self._on_state(initial_state)

    def _on_state(self, state: str) -> None:
        """监听线程直接转发；连续失败五次后放弃，避免拖住监听线程。"""
        with self._state_lock:
            if self._forward_disabled:
                return
            browser = self.browser
            session = self.session
            if browser is None or session is None:
                return
            try:
                browser.call_function(
                    session, _FORWARD_FUNCTION, state, timeout=2.0
                )
            except Exception as exc:
                self._forward_failures += 1
                if self._forward_failures >= _FORWARD_FAILURE_LIMIT:
                    self._forward_disabled = True
                    self._log(
                        "状态转发连续失败 {} 次，停止转发（{}）".format(
                            _FORWARD_FAILURE_LIMIT, _redact(exc)
                        )
                    )
            else:
                self._forward_failures = 0

    def _watchdog(self, browser) -> None:
        """页面里那道看门狗之外的第二道：页面脚本整体不对劲时，由启动器从外面撤黑幕、拆背景板。

        按墙钟累计，不看窗口可不可见：动画在窗口不可见时靠保险丝照常走完；真卡住了的话，
        用户切回来要面对的是黑屏，不能再让他空等 45 秒。"""
        now = self._clock()
        elapsed = 0.0 if self._watch["at"] is None else max(0.0, now - self._watch["at"])
        if self._watch["at"] is not None and elapsed < _WATCHDOG_INTERVAL:
            return
        self._watch["at"] = now
        try:
            health = browser.evaluate(self.session, _HEALTH_EXPRESSION, timeout=2.0)
        except Exception:
            # 页面正在导航或管道断了：没有新的读数就不累计
            self._watch["cover"] = 0.0
            self._watch["stuck"] = 0.0
            return
        if not isinstance(health, dict):
            self._watch["cover"] = 0.0
            self._watch["stuck"] = 0.0
            return

        if health.get("cover") and not health.get("ready"):
            self._watch["cover"] += elapsed
            if self._watch["cover"] >= _COVER_LIMIT:
                self._log("黑幕 {} 秒没撤，由启动器撤掉；StepCode 照常使用".format(int(_COVER_LIMIT)))
                try:
                    browser.evaluate(self.session, _DROP_COVER_EXPRESSION, timeout=2.0)
                except Exception as exc:
                    self._log("撤黑幕失败（{}）".format(_redact(exc)))
                self._watch["cover"] = 0.0
        else:
            self._watch["cover"] = 0.0

        stuck = (
            health.get("ready")
            and health.get("starting")
            and health.get("since") == self._watch["since"]
        )
        if not stuck:
            # 不在开机动画里，或者这一轮动画是刚开始的：重新计时
            self._watch["stuck"] = 0.0
            self._watch["since"] = health.get("since")
            return
        self._watch["stuck"] += elapsed
        if self._watch["stuck"] >= _STUCK_LIMIT:
            self._log("开机动画 {} 秒没结束，由启动器拆掉背景板；StepCode 照常使用".format(int(_STUCK_LIMIT)))
            try:
                browser.evaluate(
                    self.session,
                    _shutdown_expression("launcher watchdog: startup stuck"),
                    timeout=2.0,
                )
            except Exception as exc:
                self._log("拆背景板失败（{}）".format(_redact(exc)))
            self._watch["stuck"] = 0.0

    def _wait_for_exit(self, browser) -> int:
        while not self._stop_event.is_set():
            if self._watching:
                try:
                    self._watchdog(browser)
                except Exception as exc:
                    # 看门狗自己出错了就关掉它：不能把它的异常当成「StepCode 退出了」
                    self._log("看门狗出错（StepCode 不受影响）：{}".format(_redact(exc)))
                    self._watching = False
            try:
                running = browser.running
            except Exception as exc:
                self._log(
                    "读取 StepCode 运行状态失败（{}），按退出处理".format(_redact(exc))
                )
                running = False
            if not running:
                try:
                    code = browser.wait()
                except Exception as exc:
                    self._log("等待 StepCode 退出失败（{}）".format(_redact(exc)))
                    return EXIT_OK
                try:
                    code = int(code)
                except (TypeError, ValueError):
                    code = EXIT_OK
                self._log("StepCode 已退出（退出码 {}）".format(code))
                return code
            self._sleep(_EXIT_POLL_INTERVAL)
        return EXIT_OK

    def run(self) -> int:
        """准备、启动并守到 StepCode 退出。带注入启动时，这个函数返回之时 StepCode 必然已经退出。"""
        try:
            if not self._prepared:
                self.prepare()
            if not self._inject:
                return self._run_plain()
            return self._run_injected()
        finally:
            self.shutdown()

    def request_stop(self) -> None:
        """请求启动器收尾退出。带注入启动时它一退出 StepCode 就会跟着退出（调试管道断开）。"""
        self._stop_event.set()

    def shutdown(self) -> None:
        """幂等收尾；不持有锁等待线程，避免监听回调里收尾时与主线程互锁。"""
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
            watcher = self._watcher
            server = self.server
            self._watcher = None
            self.server = None

        if watcher is not None:
            try:
                watcher.stop()
            except Exception as exc:
                self._log("停止状态监听失败（{}）".format(_redact(exc)))
        if server is not None:
            try:
                server.stop()
            except Exception as exc:
                self._log("停止素材服务失败（{}）".format(_redact(exc)))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动 StepCode，并接入 StepCode 娘背景板")
    parser.add_argument("--no-inject", action="store_true", help="普通启动，不注入背景板")
    parser.add_argument("--exe", default=DEFAULT_EXE, help="StepCode 可执行文件路径")
    parser.add_argument("--sessions-root", default=DEFAULT_SESSIONS_ROOT, help="会话日志根目录")
    parser.add_argument("--log", default=DEFAULT_LOG_PATH, help="启动器日志路径")
    parser.add_argument("--quiet", action="store_true", help="不把日志写到 stderr")
    return parser


def _hold_until_stepcode_exits(launcher) -> None:
    """最后一道保险：只要带注入启动的 StepCode 还在跑，启动器就不返回（一返回管道就断，StepCode 跟着退出）。"""
    browser = getattr(launcher, "browser", None)
    while browser is not None:
        try:
            if not browser.running:
                return
            browser.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            continue
        except Exception:
            return


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    project_root = Path(__file__).resolve().parents[2]
    launcher = Launcher(
        project_root,
        stepcode_exe=args.exe,
        sessions_root=args.sessions_root,
        log_path=args.log,
        inject=not args.no_inject,
    )
    launcher.quiet = args.quiet

    # 带注入启动时启动器和 StepCode 连着一条调试管道：启动器一退出 StepCode 就退出。
    # 所以 Ctrl+C / 终止信号要连发两次才算数，关掉终端（SIGHUP）不算。
    last_signal = [None]

    def on_signal(_signum, _frame) -> None:
        now = time.monotonic()
        if last_signal[0] is not None and now - last_signal[0] <= _STOP_CONFIRM_WINDOW:
            launcher._log("再次收到退出信号，启动器退出")
            launcher.request_stop()
            return
        last_signal[0] = now
        message = "启动器退出会同时结束 StepCode；{} 秒内再发一次才退出".format(int(_STOP_CONFIRM_WINDOW))
        launcher._log(message)
        if launcher.browser is not None:
            launcher._notify("StepCode 娘", message)

    previous_handlers = {}
    for signum, handler in (
        (signal.SIGINT, on_signal),
        (signal.SIGTERM, on_signal),
        (signal.SIGHUP, signal.SIG_IGN),
    ):
        try:
            previous_handlers[signum] = signal.signal(signum, handler)
        except (OSError, ValueError, AttributeError):
            pass

    try:
        return launcher.run()
    except LauncherError as exc:
        launcher._log("启动器退出：{}".format(exc))
        # 这一类错误大多发生在 StepCode 起来之前（找不到、已在运行）；万一发生在起来之后，
        # 启动器先返回就等于把 StepCode 带走，所以先守到它退出
        _hold_until_stepcode_exits(launcher)
        return exc.exit_code
    except Exception:
        launcher._log("启动器未预期错误：\n{}".format(traceback.format_exc()))
        _hold_until_stepcode_exits(launcher)
        return EXIT_ERROR
    finally:
        try:
            launcher.shutdown()
        finally:
            for signum, handler in previous_handlers.items():
                try:
                    signal.signal(signum, handler)
                except (OSError, ValueError):
                    pass


if __name__ == "__main__":
    sys.exit(main())
