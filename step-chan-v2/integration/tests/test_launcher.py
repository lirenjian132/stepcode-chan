"""Launcher 的单元测试：浏览器、进程、服务和监听器全是假对象。"""

from __future__ import annotations

import os
import subprocess
import unittest
import uuid
from pathlib import Path
from unittest import mock

from integration.stepchan import launcher as launcher_module
from integration.stepchan.board import BoardBuildError
from integration.stepchan.cdp import CdpError


_WORK_ROOT = Path(__file__).resolve().parent / ".work"
_TRASH = "/opt/homebrew/bin/trash"
_INJECTED_SCRIPT = "/* injected board */"
_EXPECTED_FORWARD = (
    "(s) => { if (window.stepStage && window.stepStage.setState) { "
    "window.stepStage.setState(s); return true; } return false; }"
)


def trash_path(path: Path) -> None:
    if path.exists() or path.is_symlink():
        subprocess.run(
            [_TRASH, str(path)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps = []
        self.on_sleep = None

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds
        if self.on_sleep is not None:
            self.on_sleep(seconds)


class FakeServer:
    def __init__(self) -> None:
        self.origin = "http://127.0.0.1:54321"
        self.prefix = "abc123"
        self.start_calls = 0
        self.stop_calls = 0
        self.url_calls = []
        self.start_error = None
        self.stop_error = None

    def start(self):
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        return self

    def url(self, rel):
        self.url_calls.append(rel)
        return "{}/{}/{}".format(self.origin, self.prefix, rel)

    def stop(self):
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error


class FakePopen:
    def __init__(self) -> None:
        self.pid = 4321
        self.wait_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        raise AssertionError("普通启动不应等待 StepCode 退出")


class FakeBrowser:
    def __init__(self) -> None:
        self.pid = 1234
        self.page = {
            "targetId": "target-main",
            "type": "page",
            "url": "http://127.0.0.1:3000/#token=SECRETTOKEN123",
        }
        self.session_id = "session-main"
        self.launch_calls = []
        self.find_calls = []
        self.attach_calls = []
        self.call_records = []
        self.evaluate_calls = []
        self.call_function_calls = []
        self.wait_calls = 0
        self.close_calls = 0
        self.terminate_calls = 0
        self.script_evaluations = 0
        self.reload_calls = 0
        self.shutdown_evaluations = 0
        self.running_checks = 0

        self.launch_error = None
        self.find_error = None
        self.attach_error = None
        self.wait_error = None
        self.call_errors = {}
        self.call_function_error = None
        self.status_results = []
        self.health_results = []
        # 默认是「挂好了、不在开机动画里」的健康读数
        self.health = {
            "cover": False,
            "ready": True,
            "starting": False,
            "running": False,
            "since": 0,
            "visible": True,
        }
        self.exit_code = 0
        self.exit_after_checks = 1
        self.on_running_check = None
        self._running = False

    def launch(self, argv, **kwargs):
        self.launch_calls.append((argv, kwargs))
        if self.launch_error is not None:
            raise self.launch_error
        self._running = True
        return self

    def find_page(self, url_prefix, timeout):
        self.find_calls.append((url_prefix, timeout))
        if self.find_error is not None:
            raise self.find_error
        return dict(self.page)

    def attach(self, target_id):
        self.attach_calls.append(target_id)
        if self.attach_error is not None:
            raise self.attach_error
        return self.session_id

    def call(self, method, params=None, session=None, timeout=20.0):
        self.call_records.append((method, params, session, timeout))
        if method == "Page.reload":
            self.reload_calls += 1
        error = self.call_errors.get(method)
        if error is not None:
            raise error
        if method == "Page.addScriptToEvaluateOnNewDocument":
            return {"identifier": "script-1"}
        return {}

    def called(self, method):
        return [record for record in self.call_records if record[0] == method]

    def _next_result(self, values, default):
        if not values:
            return default
        if len(values) == 1:
            return values[0]
        return values.pop(0)

    def evaluate(self, session, expression, timeout=20.0, await_promise=True):
        self.evaluate_calls.append((session, expression, timeout, await_promise))
        if expression == _INJECTED_SCRIPT:
            self.script_evaluations += 1
            return None
        if "shutdown" in expression:
            self.shutdown_evaluations += 1
            return None
        if expression == launcher_module._HEALTH_EXPRESSION:
            result = self._next_result(self.health_results, self.health)
            if isinstance(result, Exception):
                raise result
            return result
        if "window.__stepChan" in expression:
            result = self._next_result(self.status_results, None)
        else:
            raise AssertionError("意外的页面表达式：{}".format(expression))
        if isinstance(result, Exception):
            raise result
        return result

    def call_function(self, session, function_source, *args, timeout=20.0):
        self.call_function_calls.append((session, function_source, args, timeout))
        if self.call_function_error is not None:
            raise self.call_function_error
        return True

    @property
    def running(self):
        self.running_checks += 1
        if self.on_running_check is not None:
            self.on_running_check()
        if self.exit_after_checks is not None:
            if self.running_checks >= self.exit_after_checks:
                self._running = False
        return self._running

    def wait(self, timeout=None):
        self.wait_calls += 1
        self._running = False
        if self.wait_error is not None:
            raise self.wait_error
        return self.exit_code

    def close(self, timeout=5.0):
        self.close_calls += 1

    def terminate(self):
        self.terminate_calls += 1


class FakeWatcher:
    def __init__(self) -> None:
        self.state = "idle"
        self.on_change = None
        self.start_calls = 0
        self.stop_calls = 0
        self.start_error = None
        self.stop_error = None

    def start(self):
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error

    def stop(self):
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error

    def emit(self, state):
        self.state = state
        self.on_change(state)


class LauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        _WORK_ROOT.mkdir(parents=True, exist_ok=True)
        self.case = _WORK_ROOT / ("case-" + uuid.uuid4().hex)
        self.case.mkdir(parents=True)
        self.project = self.case / "project"
        self.project.mkdir()
        self.exe = self.case / "StepCode"
        self.exe.write_bytes(b"")
        self.exe.chmod(0o755)
        self.log_path = self.case / "logs" / "launcher.log"

        self.clock = FakeClock()
        self.browser = FakeBrowser()
        self.server = FakeServer()
        self.popen = FakePopen()
        self.watcher = FakeWatcher()
        self.server_roots = []
        self.watcher_calls = []
        self.popen_calls = []
        self.notifications = []

        patcher = mock.patch.object(
            launcher_module.board,
            "build_init_script",
            return_value=_INJECTED_SCRIPT,
        )
        self.build_mock = patcher.start()
        self.addCleanup(patcher.stop)

        self.launcher = self.make_launcher()

    def tearDown(self) -> None:
        try:
            self.launcher.shutdown()
            self.launcher._logger.close()
        finally:
            trash_path(self.case)

    def make_launcher(self, **overrides):
        if hasattr(self, "launcher"):
            self.launcher.shutdown()
            self.launcher._logger.close()

        def server_factory(root):
            self.server_roots.append(root)
            return self.server

        def watcher_factory(root, on_change):
            self.watcher_calls.append((root, on_change))
            self.watcher.on_change = on_change
            return self.watcher

        def popen_factory(argv, **kwargs):
            self.popen_calls.append((argv, kwargs))
            return self.popen

        options = {
            "project_root": self.project,
            "stepcode_exe": self.exe,
            "sessions_root": self.case / "sessions",
            "log_path": self.log_path,
            "inject": True,
            "env": {"LAUNCHER_TEST_INHERITED": "yes"},
            "browser_factory": lambda: self.browser,
            "popen_factory": popen_factory,
            "server_factory": server_factory,
            "watcher_factory": watcher_factory,
            "is_running": lambda: False,
            "notifier": lambda title, message: self.notifications.append((title, message)),
            "clock": self.clock,
            "sleep": self.clock.sleep,
        }
        options.update(overrides)
        launcher = launcher_module.Launcher(**options)
        launcher.quiet = True
        return launcher

    def read_log(self):
        return self.log_path.read_text(encoding="utf-8")

    def assert_process_untouched(self):
        self.assertEqual(self.browser.close_calls, 0)
        self.assertEqual(self.browser.terminate_calls, 0)

    def test_already_running_returns_3_without_starting_anything(self):
        self.launcher = self.make_launcher(is_running=lambda: True)

        with self.assertRaises(launcher_module.LauncherError) as caught:
            self.launcher.prepare()

        self.assertEqual(caught.exception.exit_code, 3)
        self.assertEqual(self.browser.launch_calls, [])
        self.assertEqual(self.popen_calls, [])
        self.assertEqual(self.server.start_calls, 0)
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("已经在运行", self.notifications[0][1])

    def test_missing_executable_returns_2_without_starting_anything(self):
        self.launcher = self.make_launcher(stepcode_exe=self.case / "missing")

        with self.assertRaises(launcher_module.LauncherError) as caught:
            self.launcher.prepare()

        self.assertEqual(caught.exception.exit_code, 2)
        self.assertEqual(self.browser.launch_calls, [])
        self.assertEqual(self.popen_calls, [])
        self.assertEqual(self.server.start_calls, 0)
        self.assertEqual(len(self.notifications), 1)

    def test_build_failure_falls_back_to_plain_launch_and_does_not_wait(self):
        self.build_mock.side_effect = BoardBuildError("bad board #token=SECRETTOKEN123")

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(len(self.popen_calls), 1)
        argv, kwargs = self.popen_calls[0]
        self.assertEqual(argv, [str(self.exe)])
        self.assertNotIn("--remote-debugging-pipe", argv)
        self.assertEqual(kwargs["env"]["STEPCODE_DESKTOP_SHELL_ENV"], "1")
        self.assertEqual(kwargs["env"]["LAUNCHER_TEST_INHERITED"], "yes")
        self.assertEqual(kwargs["env"]["PATH"], os.environ["PATH"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(self.popen.wait_calls, 0)
        self.assertEqual(self.browser.launch_calls, [])
        self.assertEqual(self.server.stop_calls, 1)
        self.build_mock.assert_called_once_with(
            self.project,
            "http://127.0.0.1:54321/abc123/panel/",
            host="127.0.0.1",
        )

    def test_injected_success_forwards_initial_and_later_states(self):
        self.browser.status_results = [None, {"ready": True, "error": None}]
        self.browser.exit_code = 17
        emitted = []

        def emit_later():
            if emitted:
                return
            for state in ("think", "done", "error", "idle"):
                emitted.append(state)
                self.watcher.emit(state)

        self.browser.on_running_check = emit_later

        self.assertEqual(self.launcher.run(), 17)

        self.assertIs(self.launcher.browser, self.browser)
        self.assertEqual(self.launcher.session, "session-main")
        self.assertEqual(self.browser.launch_calls[0][0], [str(self.exe)])
        self.assertEqual(
            self.browser.launch_calls[0][1]["env"]["STEPCODE_DESKTOP_SHELL_ENV"], "1"
        )
        self.assertEqual(self.browser.find_calls, [("http://127.0.0.1", 30)])
        self.assertEqual(self.browser.attach_calls, ["target-main"])
        self.assertEqual(self.browser.script_evaluations, 1)
        # 补执行用短超时：页面卡住时这一轮确认不能被一条命令堵住
        self.assertIn(
            ("session-main", _INJECTED_SCRIPT, 3.0, True),
            self.browser.evaluate_calls,
        )
        self.assertEqual(self.browser.reload_calls, 0)
        add_calls = [
            record for record in self.browser.call_records
            if record[0] == "Page.addScriptToEvaluateOnNewDocument"
        ]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(add_calls[0][1], {"source": _INJECTED_SCRIPT})
        self.assertEqual(add_calls[0][2], "session-main")
        self.assertEqual(self.watcher.start_calls, 1)
        self.assertEqual(self.watcher_calls[0][0], self.case / "sessions")
        states = [record[2][0] for record in self.browser.call_function_calls]
        self.assertEqual(states, ["idle", "think", "done", "error", "idle"])
        for session, source, args, timeout in self.browser.call_function_calls:
            self.assertEqual(session, "session-main")
            self.assertEqual(source, _EXPECTED_FORWARD)
            self.assertEqual(timeout, 2.0)
        self.assertEqual(self.browser.wait_calls, 1)
        self.assertEqual(self.watcher.stop_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assert_process_untouched()

    def test_document_without_script_gets_it_in_place_and_is_never_reloaded(self):
        # 附加得晚、这一份文档已经开始了：就地补执行脚本，页面不重载
        self.browser.status_results = [None, {"ready": True, "error": None}]

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(self.browser.reload_calls, 0)
        self.assertEqual(self.browser.script_evaluations, 1)
        self.assertEqual(self.watcher.start_calls, 1)
        self.assert_process_untouched()

    def test_script_missing_across_a_navigation_is_retried_without_reloading(self):
        # 页面正在导航：接连两次都读不到脚本（读到的是被换掉的旧文档），第三次才读到新文档里的
        self.browser.status_results = [
            TimeoutError("no context"),
            None,
            None,
            None,
            {"ready": True, "error": None},
        ]

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(self.browser.reload_calls, 0)
        # 0.1 秒读不到（异常）→ 0.2 秒补一次 → 之后的两次「没有脚本」在 1 秒节拍之内，不重复补
        self.assertEqual(self.browser.script_evaluations, 1)
        self.assertEqual(self.watcher.start_calls, 1)
        self.assert_process_untouched()

    def test_exit_is_logged_with_its_code(self):
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.exit_code = 0

        self.assertEqual(self.launcher.run(), 0)

        self.assertIn("StepCode 已退出（退出码 0）", self.read_log())

    def test_mount_error_skips_watcher_but_waits_for_stepcode(self):
        self.browser.status_results = [
            {"ready": False, "error": "mount failed #token=SECRETTOKEN123"}
        ]
        self.browser.exit_code = 9

        self.assertEqual(self.launcher.run(), 9)

        self.assertEqual(self.watcher_calls, [])
        self.assertEqual(self.browser.call_function_calls, [])
        self.assertEqual(self.browser.wait_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assertNotIn("SECRETTOKEN123", self.read_log())
        # 脚本撤回了：素材服务停了之后用户重载页面，不会又铺一遍黑幕、播一段没素材的开机动画
        self.assertEqual([record[1] for record in self.browser.called("Page.removeScriptToEvaluateOnNewDocument")],
                         [{"identifier": "script-1"}])
        self.assert_process_untouched()

    def test_mount_timeout_reinjects_at_a_bounded_rate_and_waits_for_stepcode(self):
        # 脚本一直没出现（补执行也没用）：每秒补一次直到超时，然后照旧守着 StepCode
        self.browser.exit_code = 6

        self.assertEqual(self.launcher.run(), 6)

        self.assertGreaterEqual(self.clock.value, 25.0)
        self.assertEqual(self.browser.reload_calls, 0)
        self.assertTrue(20 <= self.browser.script_evaluations <= 30, self.browser.script_evaluations)
        self.assertEqual(len(self.browser.called("Page.removeScriptToEvaluateOnNewDocument")), 1)
        # 页面里那份脚本（还没报错、还在等宿主界面）被叫去收摊
        self.assertEqual(self.browser.shutdown_evaluations, 1)
        for session, expression, timeout, await_promise in self.browser.evaluate_calls:
            if expression == _INJECTED_SCRIPT:
                self.assertLessEqual(timeout, 3.0)
        self.assertEqual(self.watcher_calls, [])
        self.assertEqual(self.browser.wait_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assertIn("25 秒内未挂上", self.read_log())
        self.assert_process_untouched()

    def test_board_that_never_becomes_ready_is_not_reinjected(self):
        # 脚本在、只是没走到就绪（或者已经被拆掉）：这是页面自己的事，不再往里补脚本
        self.browser.status_results = [{"ready": False, "error": None}]
        self.browser.exit_code = 7

        self.assertEqual(self.launcher.run(), 7)

        self.assertGreaterEqual(self.clock.value, 25.0)
        self.assertEqual(self.browser.script_evaluations, 0)
        self.assertEqual(self.browser.reload_calls, 0)
        self.assertEqual(self.watcher_calls, [])
        self.assertEqual(len(self.browser.called("Page.removeScriptToEvaluateOnNewDocument")), 1)
        self.assert_process_untouched()

    def test_find_page_timeout_leaves_stepcode_running_until_it_exits(self):
        self.browser.find_error = TimeoutError("no page")
        self.browser.exit_code = 4

        self.assertEqual(self.launcher.run(), 4)

        self.assertEqual(self.browser.attach_calls, [])
        self.assertEqual(self.watcher_calls, [])
        self.assertEqual(self.browser.wait_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assert_process_untouched()

    def test_forward_broken_pipe_stops_after_five_consecutive_failures(self):
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.call_function_error = BrokenPipeError("pipe closed")
        self.watcher.state = "think"

        def emit_failures():
            for state in ("done", "error", "idle", "think", "done", "idle"):
                self.watcher.emit(state)

        self.browser.on_running_check = emit_failures

        self.assertEqual(self.launcher.run(), 0)

        # 初始状态一次，加上监听回调；第五次失败后不再调用页面。
        self.assertEqual(len(self.browser.call_function_calls), 5)
        self.assertEqual(self.read_log().count("停止转发"), 1)
        self.assert_process_untouched()

    def test_log_redacts_token_and_complete_page_address(self):
        page_url = self.browser.page["url"]
        self.browser.find_error = TimeoutError("等待页面超时：{}".format(page_url))

        self.assertEqual(self.launcher.run(), 0)

        log = self.read_log()
        self.assertNotIn("SECRETTOKEN123", log)
        self.assertNotIn(page_url, log)
        self.assertIn("#token=<hidden>", log)
        self.assert_process_untouched()

    def test_shutdown_is_idempotent_and_swallows_stop_errors(self):
        self.browser.status_results = [{"ready": True, "error": None}]
        self.watcher.stop_error = RuntimeError("watcher stop failed")
        self.server.stop_error = RuntimeError("server stop failed")

        self.assertEqual(self.launcher.run(), 0)
        self.launcher.shutdown()

        self.assertEqual(self.watcher.stop_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assert_process_untouched()

    def test_request_stop_returns_zero_without_touching_stepcode(self):
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.exit_after_checks = None

        def request_on_exit_poll(seconds):
            if seconds == 0.25:
                self.launcher.request_stop()

        self.clock.on_sleep = request_on_exit_poll

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(self.browser.wait_calls, 0)
        self.assertTrue(self.browser.running_checks >= 1)
        self.assertEqual(self.watcher.stop_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assert_process_untouched()

    def test_no_inject_never_creates_server_or_builds_script(self):
        self.launcher = self.make_launcher(inject=False)

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(self.server_roots, [])
        self.assertEqual(self.server.start_calls, 0)
        self.build_mock.assert_not_called()
        self.assertEqual(self.browser.launch_calls, [])
        self.assertEqual(len(self.popen_calls), 1)
        self.assertEqual(self.popen_calls[0][1]["env"]["STEPCODE_DESKTOP_SHELL_ENV"], "1")

    def test_server_start_failure_uses_plain_launch(self):
        self.server.start_error = OSError("cannot bind")

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(self.server.stop_calls, 1)
        self.assertEqual(len(self.popen_calls), 1)
        self.assertNotIn("--remote-debugging-pipe", self.popen_calls[0][0])
        self.assertEqual(self.browser.launch_calls, [])

    def test_script_registration_failure_waits_without_watcher(self):
        self.browser.call_errors["Page.addScriptToEvaluateOnNewDocument"] = CdpError(
            -32000, "register failed"
        )
        self.browser.exit_code = 5

        self.assertEqual(self.launcher.run(), 5)

        self.assertEqual(self.watcher_calls, [])
        self.assertEqual(self.browser.wait_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assert_process_untouched()

    def test_navigation_evaluation_error_retries_on_next_tick(self):
        self.browser.status_results = [
            CdpError(None, "execution context was destroyed"),
            {"ready": True, "error": None},
        ]

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(self.watcher.start_calls, 1)
        self.assertEqual(self.browser.script_evaluations, 0)
        self.assertEqual(self.browser.reload_calls, 0)
        self.assert_process_untouched()

    def evaluated(self, needle):
        return [call for call in self.browser.evaluate_calls if needle in call[1]]

    def test_watchdog_drops_a_cover_that_never_goes_away(self):
        self.browser.status_results = [{"ready": False, "error": None}]
        self.browser.health = dict(self.browser.health, cover=True, ready=False)
        self.browser.exit_after_checks = None

        def stop_once_dropped(seconds):
            if self.evaluated(launcher_module._DROP_COVER_EXPRESSION):
                self.launcher.request_stop()

        self.clock.on_sleep = stop_once_dropped

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(len(self.evaluated(launcher_module._DROP_COVER_EXPRESSION)), 1)
        self.assertIn("黑幕 20 秒没撤", self.read_log())
        self.assertLess(self.clock.value, 50.0)
        self.assert_process_untouched()

    def test_watchdog_tears_down_a_startup_that_never_ends(self):
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.health = dict(
            self.browser.health, starting=True, running=True, since=123.0
        )
        self.browser.exit_after_checks = None

        def stop_once_torn_down(seconds):
            if self.evaluated("launcher watchdog: startup stuck"):
                self.launcher.request_stop()

        self.clock.on_sleep = stop_once_torn_down

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(len(self.evaluated("launcher watchdog: startup stuck")), 1)
        self.assertIn("开机动画 45 秒没结束", self.read_log())
        self.assertEqual(self.watcher.stop_calls, 1)
        self.assert_process_untouched()

    def test_watchdog_counts_time_while_the_window_is_hidden(self):
        # 窗口不可见时动画靠保险丝照常走完；真卡住了不能等用户切回来再从头数 45 秒
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.health = dict(
            self.browser.health, starting=True, running=True, since=123.0, visible=False
        )
        self.browser.exit_after_checks = None

        def stop_once_torn_down(seconds):
            if self.evaluated("launcher watchdog: startup stuck"):
                self.launcher.request_stop()

        self.clock.on_sleep = stop_once_torn_down

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(len(self.evaluated("launcher watchdog: startup stuck")), 1)
        self.assertLess(self.clock.value, 60.0)
        self.assert_process_untouched()

    def test_watchdog_ignores_a_healthy_board(self):
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.exit_after_checks = None
        self.clock.on_sleep = lambda seconds: (
            self.launcher.request_stop() if self.clock.value >= 90.0 else None
        )

        self.assertEqual(self.launcher.run(), 0)

        self.assertGreaterEqual(len(self.evaluated(launcher_module._HEALTH_EXPRESSION)), 60)
        self.assertEqual(self.evaluated("launcher watchdog"), [])
        self.assertEqual(self.evaluated(launcher_module._DROP_COVER_EXPRESSION), [])

    def test_unexpected_error_after_launch_still_waits_for_stepcode(self):
        # 调试管道在启动器手里：启动器先退出，StepCode 就跟着退出。启动之后的任何异常都不能让它提前返回。
        self.browser.exit_code = 3

        with mock.patch.object(
            launcher_module.Launcher, "_inject_board", side_effect=RuntimeError("e2e：注入流程炸了")
        ):
            self.assertEqual(self.launcher.run(), 3)

        self.assertIn("注入流程出错", self.read_log())
        self.assertEqual(self.browser.wait_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assert_process_untouched()

    def test_error_after_the_script_is_registered_withdraws_it(self):
        # 脚本已经注册、之后注入流程炸了（这里是启动状态监听时出错）：照样撤回注册再守着 StepCode
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.exit_code = 5

        with mock.patch.object(
            launcher_module.Launcher, "_start_watcher", side_effect=RuntimeError("e2e：监听起不来")
        ):
            self.assertEqual(self.launcher.run(), 5)

        self.assertIn("注入流程出错", self.read_log())
        self.assertEqual(len(self.browser.called("Page.removeScriptToEvaluateOnNewDocument")), 1)
        self.assertEqual(self.browser.shutdown_evaluations, 1)
        self.assertEqual(self.browser.wait_calls, 1)
        self.assert_process_untouched()

    def test_successful_mount_keeps_the_script_registered(self):
        self.browser.status_results = [{"ready": True, "error": None}]

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(self.browser.called("Page.removeScriptToEvaluateOnNewDocument"), [])
        self.assertEqual(self.browser.shutdown_evaluations, 0)

    def test_launch_failure_falls_back_to_plain_launch(self):
        # 带调试管道起不来（StepCode 没起来）：改普通启动，StepCode 照常可用
        self.browser.launch_error = OSError("e2e：管道起不来")

        self.assertEqual(self.launcher.run(), 0)

        self.assertEqual(len(self.browser.launch_calls), 1)
        self.assertEqual(len(self.popen_calls), 1)
        argv, kwargs = self.popen_calls[0]
        self.assertEqual(argv, [str(self.exe)])
        self.assertNotIn("--remote-debugging-pipe", argv)
        self.assertEqual(self.server.stop_calls, 1)
        self.assertIn("改为普通启动", self.read_log())
        self.assert_process_untouched()

    def test_launch_failure_with_a_live_process_waits_instead_of_starting_again(self):
        # 摆管道的中途出错、进程其实已经起来了：不能再起一个（单实例），守着它
        self.browser.launch_error = OSError("e2e：摆管道时出错")
        self.browser._running = True
        self.browser.exit_after_checks = 2  # 第一次读「还在跑吗」（判断进程起没起）时在，第二次读时已退出
        self.browser.exit_code = 4

        self.assertEqual(self.launcher.run(), 4)

        self.assertEqual(self.popen_calls, [])
        self.assertEqual(self.browser.wait_calls, 1)
        self.assertEqual(self.server.stop_calls, 1)
        self.assert_process_untouched()

    def test_watchdog_error_only_disables_the_watchdog(self):
        self.browser.status_results = [{"ready": True, "error": None}]
        self.browser.exit_after_checks = None

        def stop_after_a_while(seconds):
            if self.clock.value >= 5.0:
                self.launcher.request_stop()

        with mock.patch.object(
            launcher_module.Launcher, "_watchdog", side_effect=RuntimeError("看门狗自己炸了")
        ):
            self.clock.on_sleep = stop_after_a_while
            self.assertEqual(self.launcher.run(), 0)

        self.assertIn("看门狗出错", self.read_log())
        # 看门狗的异常没有被当成「StepCode 退出了」：又守了 5 秒才因请求收尾而返回
        self.assertEqual(self.browser.wait_calls, 0)
        self.assert_process_untouched()


if __name__ == "__main__":
    unittest.main()
