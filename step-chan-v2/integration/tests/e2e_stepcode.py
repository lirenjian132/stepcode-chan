"""端到端验收（手动跑）：通过真实的 Launcher 起真实的 StepCode，看背景板在它里面到底是什么样。

不在单元测试的发现范围里（文件名不以 test_ 开头）：它要起真的 StepCode，必须在 StepCode 没开着的时候跑。

    /usr/bin/python3 -B integration/tests/e2e_stepcode.py main        # 主验收：开机时间线、常驻布局、思考 / 完成 / 出错、重播与跳过、拆背景板
    /usr/bin/python3 -B integration/tests/e2e_stepcode.py failopen    # 退回路径：原型脚本一上来就抛错；拼装失败改普通启动
    /usr/bin/python3 -B integration/tests/e2e_stepcode.py first       # 最初几帧有没有露出宿主自己的界面；免重载的注入办法

- 驱动状态用的是合成的会话日志（不读用户真实的会话内容）；真实会话目录只起一个只报状态名的监听，确认它在真目录上不出错。
- 截图和日志只落在 panel/work/e2e/ 下。
- 结束用 Browser.close；没关掉就按启动时记下的子进程发 SIGTERM（cdp.py 的 terminate 会先核对命令行）。
- 页面地址带登录令牌：任何输出先脱敏，不打印 targetInfo。
"""

from __future__ import annotations

import atexit
import base64
import io
import json
import math
import queue
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))

from integration.stepchan import assets, board, cdp, state_watcher  # noqa: E402
from integration.stepchan import launcher as launcher_module  # noqa: E402

EXE = launcher_module.DEFAULT_EXE
WORK = PROJECT / "panel" / "work" / "e2e"
STATE_FILE = Path("~/Library/Application Support/StepCode/desktop-state.json").expanduser()
TOKEN_RE = re.compile(r"#token=[^\s\"'#]*")
# StepCode 自己写到标准错误上的东西里也可能带登录令牌（页面地址、「Token: …」那种）：落盘前先抹掉
SECRET_RE = re.compile(
    r"(#?token=[^\s\"'#&]+)|((?:token|secret|password|api[_-]?key)[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9._\-]{8,})",
    re.IGNORECASE,
)

STARTUP_VOICE_FILES = ("startup-1", "startup-2", "startup-3")
# 五步协议里 step 和 voice 本来就会重复；只允许下面这些重复，并把它们的明细和先后一起钉住。
STARTUP_MILESTONE_SEQUENCE = (
    ("step", 0),
    ("authorized", None),
    ("voice", "startup-1"),
    ("step", 1),
    ("step", 2),
    ("step", 3),
    ("voice", "startup-2"),
    ("step", 4),
    ("voice", "startup-3"),
    ("reveal", None),
    ("handoff", None),
    ("welcome", None),
    ("workbench", None),
    ("finished", None),
)
# 分镜按第一次开机的实测里程碑取时刻：五步、自动授权、揭幕、交棒、欢迎语、工作台入场。
STORYBOARD_MILESTONES = (
    ("step-1", "step", 0),
    ("authorized", "authorized", None),
    ("step-2", "step", 1),
    ("step-3", "step", 2),
    ("step-4", "step", 3),
    ("step-5", "step", 4),
    ("reveal", "reveal", None),
    ("handoff", "handoff", None),
    ("welcome", "welcome", None),
    ("workbench", "workbench", None),
)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def startup_protocol_issues(startup) -> list[str]:
    """核对五步开机协议的终态、三句配音时点和里程碑序列；返回空列表才算通过。"""
    if not isinstance(startup, dict):
        return ["缺少 window.stepStartup 读数"]

    issues = []
    if startup.get("protocolStep") != 4:
        issues.append("protocolStep 应为 4（第五步），实际 {!r}".format(startup.get("protocolStep")))
    if startup.get("authorized") is not True:
        issues.append("authorized 应为 true，实际 {!r}".format(startup.get("authorized")))

    milestones = startup.get("milestones")
    if not isinstance(milestones, list) or not milestones:
        issues.append("milestones 缺失或为空")
    else:
        counts = {}
        keys = []
        times = []
        for index, item in enumerate(milestones):
            if not isinstance(item, dict):
                issues.append("milestones[{}] 不是对象".format(index))
                continue
            name = item.get("name")
            if not isinstance(name, str):
                issues.append("milestones[{}].name 不是字符串".format(index))
                continue
            counts[name] = counts.get(name, 0) + 1
            if name == "step":
                keys.append((name, item.get("index")))
            elif name == "voice":
                keys.append((name, item.get("file")))
            else:
                keys.append((name, None))
            at = item.get("at")
            if not _is_number(at) or at < 0:
                issues.append("milestones[{}].at 不是非负有限数".format(index))
                times.append(None)
            else:
                times.append(at)

        expected_counts = {}
        for name, _ in STARTUP_MILESTONE_SEQUENCE:
            expected_counts[name] = expected_counts.get(name, 0) + 1
        for name, expected in expected_counts.items():
            if counts.get(name, 0) != expected:
                issues.append("里程碑 {} 应为 {} 条，实际 {} 条".format(name, expected, counts.get(name, 0)))
        unknown = sorted(set(counts) - set(expected_counts))
        if unknown:
            issues.append("出现未登记的里程碑：{}".format(", ".join(unknown)))
        if keys != list(STARTUP_MILESTONE_SEQUENCE):
            issues.append("里程碑明细或顺序不符：应为 {}，实际 {}".format(
                list(STARTUP_MILESTONE_SEQUENCE), keys))
        if len(times) == len(milestones) and all(at is not None for at in times):
            if any(later < earlier for earlier, later in zip(times, times[1:])):
                issues.append("milestones 时间戳乱序")

    voice_at = startup.get("voiceAt")
    if not isinstance(voice_at, dict):
        issues.append("voiceAt 缺失或不是对象")
    else:
        values = []
        for name in STARTUP_VOICE_FILES:
            value = voice_at.get(name)
            if not _is_number(value) or value < 0:
                issues.append("voiceAt.{} 缺失或不是非负有限数".format(name))
            else:
                values.append(value)
        if len(values) == len(STARTUP_VOICE_FILES) and not values[0] < values[1] < values[2]:
            issues.append("三句配音时点必须严格递增：{}".format(values))
    return issues


def storyboard_targets(startup) -> list[dict]:
    """从第一次开机的里程碑派生 8–10 个分镜目标；缺项或歧义时明确报错。"""
    milestones = startup.get("milestones") if isinstance(startup, dict) else None
    if not isinstance(milestones, list) or not milestones:
        raise ValueError("第一次开机缺少 milestones，无法派生默认分镜")

    targets = []
    for label, name, detail in STORYBOARD_MILESTONES:
        matches = []
        for item in milestones:
            if not isinstance(item, dict) or item.get("name") != name:
                continue
            if name == "step" and item.get("index") != detail:
                continue
            if name == "voice" and item.get("file") != detail:
                continue
            matches.append(item)
        if len(matches) != 1:
            raise ValueError("里程碑 {}（{}）需要恰好 1 条，实际 {} 条".format(label, name, len(matches)))
        at = matches[0].get("at")
        if not _is_number(at) or at < 0:
            raise ValueError("里程碑 {} 的 at 不是非负有限数：{!r}".format(label, at))
        targets.append({"label": label, "name": name, "at": int(round(at))})

    if not 8 <= len(targets) <= 10:
        raise ValueError("分镜目标数应为 8–10 个，实际 {} 个".format(len(targets)))
    if any(later["at"] < earlier["at"] for earlier, later in zip(targets, targets[1:])):
        raise ValueError("用于分镜的里程碑时间戳乱序：{}".format(targets))
    return targets


class StepCodeGone(RuntimeError):
    """StepCode 在测试还没跑完时退出了。"""


class CapturingBrowser(cdp.PipeBrowser):
    """把 StepCode 写到标准错误上的东西脱敏后留在内存里（Session 收尾时落盘、打印末尾）：
    它要是不明不白退出了，原因多半在这里。"""

    def launch(self, argv, **kwargs):
        kwargs["stderr"] = subprocess.PIPE
        super().launch(argv, **kwargs)
        self.stderr_lines = []
        threading.Thread(target=self._pump_stderr, name="e2e-stderr", daemon=True).start()
        return self

    def _pump_stderr(self):
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for raw in iter(proc.stderr.readline, b""):
            line = SECRET_RE.sub("<hidden>", raw.decode("utf-8", "replace")).rstrip()
            if line:
                self.stderr_lines.append(time.strftime("%H:%M:%S") + " " + line[:400])

FAILURES = []


def say(message) -> None:
    print("{} {}".format(time.strftime("%H:%M:%S"), TOKEN_RE.sub("#token=<hidden>", str(message))), flush=True)


def check(ok, label, detail="") -> bool:
    say("{} {}{}".format("通过" if ok else "**不通过**", label, "" if detail == "" else "（{}）".format(detail)))
    if not ok:
        FAILURES.append(label)
    return ok


def stepcode_running() -> bool:
    result = subprocess.run(["/usr/bin/pgrep", "-x", "StepCode"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def assert_not_running() -> None:
    if stepcode_running():
        sys.exit("StepCode 正开着：不动它。请先退出 StepCode 再跑端到端。")


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def report_state_change(before) -> None:
    after = load_state()
    if not isinstance(before, dict) or not isinstance(after, dict):
        say("desktop-state.json 读不到，不做前后对比")
        return
    changed = sorted(key for key in set(before) | set(after) if before.get(key) != after.get(key))
    say("desktop-state.json 前后变了的顶层键：{}".format(changed or "无"))


def new_run_dir(flow: str) -> Path:
    run_dir = WORK / "{}-{}".format(flow, time.strftime("%Y%m%d-%H%M%S"))
    (run_dir / "shots").mkdir(parents=True, exist_ok=True)
    (run_dir / "sessions" / "ws-e2e").mkdir(parents=True, exist_ok=True)
    return run_dir


def save_small(png_base64, path, max_width=2200) -> None:
    """整幅截图是设备像素（这台机器上约 3286×2100），本地缩小存档，够看清就行。"""
    from PIL import Image

    image = Image.open(io.BytesIO(base64.b64decode(png_base64)))
    if image.width > max_width:
        image = image.resize((max_width, round(image.height * max_width / image.width)), Image.LANCZOS)
    image.save(path, optimize=True)


def shrink(path, max_width=2200) -> None:
    save_small(base64.b64encode(Path(path).read_bytes()).decode("ascii"), path, max_width)


def window_owners():
    """当前有哪些应用开着窗口（只读），找窗口号失败时用来看主人叫什么。"""
    js = ("ObjC.import('CoreGraphics');"
          "var ref = $.CGWindowListCopyWindowInfo($.kCGWindowListOptionAll, $.kCGNullWindowID);"
          "var arr = ObjC.deepUnwrap(ObjC.castRefToObject(ref)); var owners = {};"
          "arr.forEach(function (w) { var o = String(w.kCGWindowOwnerName); owners[o] = (owners[o] || 0) + 1; });"
          "JSON.stringify(owners);")
    try:
        result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", js], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return "(查不到)"
    return result.stdout.decode("utf-8", "replace").strip()[:600] or result.stderr.decode("utf-8", "replace")[:200]


def frontmost_app():
    js = ("ObjC.import('AppKit'); JSON.stringify(ObjC.unwrap($.NSWorkspace.sharedWorkspace.frontmostApplication.localizedName));")
    try:
        result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", js], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return "(查不到)"
    return result.stdout.decode("utf-8", "replace").strip().strip('"')[:60]


LIVE = []


def remember(item) -> None:
    LIVE.append(item)


def cleanup_live() -> None:
    """脚本怎么退出都把这一轮起的 StepCode 关掉（启动器一没，带注入启动的 StepCode 自己也会退）。"""
    while LIVE:
        item = LIVE.pop(0)
        try:
            item.close()
        except Exception as exc:
            say("收尾出错：{}".format(exc))


atexit.register(cleanup_live)


def wait_for(predicate, timeout, label, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(isinstance(item, Session) and item.gone() for item in LIVE):
            say("等待「{}」中断：StepCode 已经退出了".format(label))
            return None
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    say("等待超时：{}".format(label))
    return None


HOLO_FRAME_GEOMETRY_JS = r"""
(() => {
  const figure = document.querySelector("#stepchan-root .stage__figure");
  const frame = document.querySelector("#stepchan-root .holo__frame");
  if (!figure || !frame) return { ok: false, reason: "缺少角色画面框或全息舱外框" };
  const read = (el) => { const r = el.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; };
  const before = read(figure);
  const inlineDisplay = frame.style.display;
  frame.style.display = "none";
  const without = read(figure);
  frame.style.display = inlineDisplay;
  const round = (values) => values.map((value) => Math.round(value));
  return {
    ok: before.every((value, index) => Math.abs(value - without[index]) <= 0.01),
    before: round(before), without: round(without), position: getComputedStyle(frame).position,
  };
})()
"""

FACTS_JS = r"""
(() => {
  const html = document.documentElement;
  const chan = window.__stepChan;
  const rect = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) };
  };
  const holder = document.getElementById("stepchan-root");
  const root = document.getElementById("root");
  const startup = document.getElementById("startup");
  const video = (v) => ({
    id: v.id || v.className || "?",
    paused: v.paused, t: Math.round(v.currentTime * 1000) / 1000, ready: v.readyState,
    size: [v.videoWidth, v.videoHeight], shown: !v.hidden && !!(v.offsetWidth || v.offsetHeight),
  });
  const layout = chan && chan.layout;
  return {
    chan: chan ? { ready: chan.ready, error: chan.error, themeResets: chan.themeResets, runtimeErrors: chan.runtimeErrors.slice(-5) } : null,
    health: chan && chan.health ? chan.health() : null,
    layout: layout ? { show: layout.show, chatW: layout.chatW, figH: layout.figH, figW: layout.figW, personH: layout.personH, gapLeft: layout.gapLeft, card: layout.card,
      rightGap: layout.rightGap, bottomGap: layout.bottomGap, stairsLeft: layout.stairsLeft, chat: layout.chat } : null,
    theme: html.dataset.theme === undefined ? null : html.dataset.theme,
    isStarting: html.classList.contains("is-starting"),
    stepchan: html.dataset.stepchan === undefined ? null : html.dataset.stepchan,
    layoutMode: html.dataset.stepchanLayout === undefined ? null : html.dataset.stepchanLayout,
    cover: html.hasAttribute("data-stepchan-cover"),
    rootOpacity: root ? getComputedStyle(root).opacity : null,
    rootInert: root ? root.inert : null,
    rootTransform: root ? getComputedStyle(root).transform : null,
    state: holder ? (holder.dataset.state === undefined ? null : holder.dataset.state) : null,
    opening: holder ? holder.hasAttribute("data-stepchan-opening") : null,
    noframe: holder ? holder.hasAttribute("data-stepchan-noframe") : null,
    stepStage: typeof window.stepStage, stepStartup: typeof window.stepStartup, stepHost: typeof window.stepHost,
    startupHidden: startup ? startup.hidden : null,
    startupRunning: window.stepStartup ? window.stepStartup.running : null,
    startup: window.stepStartup ? {
      usePull: window.stepStartup.usePull, handoffStarted: window.stepStartup.handoffStarted,
      committed: window.stepStartup.committed, protocolStep: window.stepStartup.protocolStep,
      authorized: window.stepStartup.authorized,
      handoffAt: Math.round(window.stepStartup.handoffAt), finishedAt: Math.round(window.stepStartup.finishedAt),
      milestones: Array.isArray(window.stepStartup.milestones) ? window.stepStartup.milestones.map((m) => ({ ...m })) : null,
      voiceAt: window.stepStartup.voiceAt && typeof window.stepStartup.voiceAt === "object" ? { ...window.stepStartup.voiceAt } : null,
      wakeFailedMid: window.stepStartup.wakeFailedMid,
    } : null,
    anim: window.stepStartup && window.stepStartup.startedAt ? Math.round(performance.now() - window.stepStartup.startedAt) : null,
    vp: { w: innerWidth, h: innerHeight, dpr: devicePixelRatio },
    sidebar: rect(".app > .sidebar"), main: rect(".app > main.main"), header: rect(".main > .session-header"),
    stream: rect(".main > #stream"), streamInner: rect("#streamInner"), composer: rect("#composer"),
    composerZone: (() => { const c = document.querySelector("#composer"); return c && c.parentElement ? rect("#composer") && (() => { const r = c.parentElement.getBoundingClientRect(); return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height), cls: String(c.parentElement.className).slice(0, 50) }; })() : null; })(),
    rightPanel: rect(".app > .right-panel"),
    figure: rect("#stepchan-root .stage__figure"), figureVideo: rect("#stepchan-root #figureVideo"),
    holoFrame: rect("#stepchan-root .holo__frame"), credit: rect("#stepchan-root .credit"),
    // 人物的包围盒和水印的位置：按素材元数据在画面框里占的比例，从画面框的矩形换算出来
    person: (() => {
      const el = document.querySelector("#stepchan-root .stage__figure"); const m = window.stepFigureMeta;
      if (!el || !m || !m.frame || !m.figure) return null;
      const r = el.getBoundingClientRect(); const b = m.figure;
      return { x: Math.round(r.left + b.x0 / m.frame.w * r.width), y: Math.round(r.top + b.y0 / m.frame.h * r.height),
        w: Math.round((b.x1 - b.x0) / m.frame.w * r.width), h: Math.round((b.y1 - b.y0) / m.frame.h * r.height) };
    })(),
    watermark: (() => {
      const el = document.querySelector("#stepchan-root .stage__figure");
      if (!el) return null; const r = el.getBoundingClientRect();
      return { x: Math.round(r.left + 0.704 * r.width), y: Math.round(r.top + 0.945 * r.height), w: Math.round(0.244 * r.width), h: Math.round(0.028 * r.height) };
    })(),
    raf: typeof window.__e2eRaf === "function" ? window.__e2eRaf() : null,
    bgs: ["body", ".app", ".app > .sidebar", ".main > .session-header", ".main > #stream", ".main > .composer-zone", "#composer", "#streamInner"].map((sel) => {
      const el = document.querySelector(sel); if (!el) return sel + "：无";
      const cs = getComputedStyle(el);
      return sel + " bg=" + cs.backgroundColor + " 毛玻璃=" + (cs.backdropFilter === "none" ? "-" : cs.backdropFilter.slice(0, 24)) + " 阴影=" + (cs.boxShadow === "none" ? "-" : "有") + " 边框=" + cs.borderTopColor + "/" + cs.borderTopWidth;
    }),
    // 角色躯干那一点上，从上到下压着哪些元素、各自什么底色（查「角色被压暗」用）；舞台各层的状态
    stack: (() => {
      const out = [];
      for (const el of document.elementsFromPoint(innerWidth - 200, Math.round(innerHeight * 0.45))) {
        const cs = getComputedStyle(el);
        const name = el.tagName + (el.id ? "#" + el.id : "") + "." + String(el.className).split(" ").filter(Boolean).slice(0, 3).join(".");
        out.push(name.slice(0, 70) + " | bg=" + cs.backgroundColor + " op=" + cs.opacity + " img=" + (cs.backgroundImage === "none" ? "-" : "有") + " blend=" + cs.mixBlendMode + " z=" + cs.zIndex + " pos=" + cs.position);
        if (out.length >= 10) break;
      }
      return out; })(),
    stageBits: [".stage", ".stage__bg", ".stage__damp", ".stage__void", ".stage__stars", ".stage__stairs", ".stage__figure", ".stage__vignette"].map((sel) => {
      const el = document.querySelector("#stepchan-root " + sel); if (!el) return sel + "：无";
      const cs = getComputedStyle(el); const r = el.getBoundingClientRect();
      return sel + " op=" + cs.opacity + " vis=" + cs.visibility + " disp=" + cs.display + " z=" + cs.zIndex + " rect=" + [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)].join(",");
    }),
    skip: rect("#startupSkip"), replay: rect("#startupReplay"), welcome: rect("#stepchan-root .startup__welcome"),
    pull: rect("#startupPull"),
    clips: [...document.querySelectorAll("#stepchan-root .stage__clip")].map((c) => ({
      name: c.dataset.clip || c.dataset.name || "?", hidden: c.hidden, opacity: Number(getComputedStyle(c).opacity).toFixed(3),
      video: video(c.querySelector("video") || document.createElement("video")),
    })),
    videos: [...document.querySelectorAll("#stepchan-root video")].map(video),
    focusInStartup: startup ? startup.contains(document.activeElement) : null,
    visibility: document.visibilityState, hasFocus: document.hasFocus(),
    active: document.activeElement ? (document.activeElement.tagName + (document.activeElement.id ? "#" + document.activeElement.id : "")) : null,
    elementAtComposer: (() => { const r = rect("#composer"); if (!r) return null; const el = document.elementFromPoint(r.x + r.w / 2, r.y + r.h / 2); return el ? (el.tagName + (el.id ? "#" + el.id : "") + "." + String(el.className).slice(0, 40)) : null; })(),
    elementAtCredit: (() => { const r = rect("#stepchan-root .credit"); if (!r) return null; const el = document.elementFromPoint(r.x + r.w / 2, r.y + r.h / 2); return el ? (el.tagName + (el.id ? "#" + el.id : "") + "." + String(el.className).slice(0, 40)) : null; })(),
    autoplay: window.__e2eAutoplay || null,
    voice: window.stepVoice ? {
      current: window.stepVoice.current,
      lastPlayed: window.stepVoice.lastPlayed,
      lastResult: window.stepVoice.lastResult,
    } : null,
  };
})()
"""


class Session:
    """一次带注入的启动：后台线程跑真实的 Launcher，这边读页面、截图。"""

    locked_screen = None  # 主流程里换成「读最前面的应用」的函数（读一次要大半秒，所以用采样线程缓存的值）
    locked_shots = 0

    def __init__(self, run_dir, name, launcher=None):
        self.run_dir = run_dir
        self.name = name
        self.locked_shots = 0
        self.launcher = launcher or launcher_module.Launcher(
            PROJECT,
            sessions_root=run_dir / "sessions",
            log_path=run_dir / "launcher-{}.log".format(name),
            browser_factory=CapturingBrowser,
        )
        self.result = {}
        self.facts_stats = {"n": 0, "total": 0.0, "max": 0.0}
        self.shots_pending = queue.Queue()
        threading.Thread(target=self._shrink_worker, name="e2e-shrink", daemon=True).start()
        self._window_id = None
        self.thread = threading.Thread(target=self._run, name="e2e-launcher", daemon=True)
        self.t0 = time.monotonic()
        self.shots = []

    def _run(self):
        started = time.monotonic()
        try:
            self.result["code"] = self.launcher.run()
        except Exception as exc:  # 启动器自己的异常也要看得见
            self.result["error"] = "{!r}".format(exc)
        finally:
            self.result["at"] = time.strftime("%H:%M:%S")
            self.result["elapsed"] = round(time.monotonic() - started, 1)

    def start(self):
        self.thread.start()
        self.t0 = time.monotonic()
        ok = wait_for(lambda: self.launcher.session is not None, 40, "启动器附加到 StepCode 页面")
        if not ok:
            say("启动器日志：\n" + self.read_log())
        return bool(ok)

    @property
    def browser(self):
        return self.launcher.browser

    @property
    def session(self):
        return self.launcher.session

    def gone(self):
        """启动器线程已经收尾（= StepCode 已经退出）。"""
        return self.thread.ident is not None and not self.thread.is_alive()

    def ev(self, expression, timeout=8.0):
        try:
            return self.browser.evaluate(self.session, expression, timeout=timeout)
        except (cdp.CdpError, TimeoutError, BrokenPipeError, OSError):
            if self.gone():
                raise StepCodeGone("StepCode 已经退出了（{}）".format(self.result)) from None
            raise

    def stderr_tail(self, lines):
        return getattr(self.browser, "stderr_lines", [])[-lines:]

    # 轻量读数：只读一两个全局，不碰样式和布局。等动画走到某一刻用它——FACTS_JS 要算几十个元素的计算样式，
    # 每秒读二十次会把页面自己的帧挤掉（测出来的帧率就不是页面的了）
    ANIM_JS = "(() => { const s = window.stepStartup; return s && s.startedAt ? Math.round(performance.now() - s.startedAt) : null; })()"
    STARTUP_RUNNING_JS = "(() => (window.stepStartup ? window.stepStartup.running : null))()"
    STARTUP_OVER_JS = ("(() => { const s = window.stepStartup; return s ? (!s.running && "
                       "!document.documentElement.classList.contains('is-starting')) : null; })()")

    def anim_ms(self):
        try:
            return self.ev(self.ANIM_JS, timeout=4.0)
        except Exception:
            return None

    def startup_over(self):
        try:
            return self.ev(self.STARTUP_OVER_JS, timeout=4.0)
        except Exception:
            return None

    def startup_running(self):
        try:
            return self.ev(self.STARTUP_RUNNING_JS, timeout=4.0)
        except Exception:
            return None

    def _shrink_worker(self):
        while True:
            path = self.shots_pending.get()
            if path is None:
                return
            try:
                shrink(path)
            except Exception as exc:
                say("缩小截图失败（{}）：{}".format(path.name, exc))

    def facts(self):
        for attempt in range(3):
            started = time.monotonic()
            try:
                value = self.ev(FACTS_JS, timeout=8.0)
                spent = time.monotonic() - started
                stats = self.facts_stats
                stats["n"] += 1
                stats["total"] += spent
                stats["max"] = max(stats["max"], spent)
                return value
            except StepCodeGone as exc:
                say(str(exc))
                return None
            except Exception:
                time.sleep(0.2)
        say("读页面事实失败（三次）；此刻最前面的应用是 {}".format(frontmost_app()))
        return None

    # 怪癖（这台 StepCode，实测）：截图指令 Page.captureScreenshot 不回应——没注入时也一样；合成器的录屏流只在窗口
    # 没被别的窗口挡住时才出帧。所以这里用系统自己的窗口截图（screencapture -l 窗口号）：窗口被挡着也截得到，
    # 不用把它抢到最前面打扰人。需要「屏幕录制」权限（本机已授予运行本脚本的应用）
    WINDOW_ID_JS = (
        "ObjC.import('CoreGraphics');"
        "var ref = $.CGWindowListCopyWindowInfo($.kCGWindowListOptionAll, $.kCGNullWindowID);"
        "var arr = ObjC.deepUnwrap(ObjC.castRefToObject(ref)); var best = null;"
        "arr.forEach(function (w) { if (String(w.kCGWindowOwnerName).replace(/\\s+/g, '') !== 'StepCode' || Number(w.kCGWindowLayer) !== 0) return;"
        " if (!best || w.kCGWindowBounds.Width * w.kCGWindowBounds.Height > best.kCGWindowBounds.Width * best.kCGWindowBounds.Height) best = w; });"
        "best ? String(best.kCGWindowNumber) : '';"
    )

    def window_id(self):
        """StepCode 主窗口的窗口号（层 0 里最大的那一扇）。窗口换了号就重新找。"""
        if self._window_id:
            return self._window_id
        try:
            result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", self.WINDOW_ID_JS],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
        value = result.stdout.decode("utf-8", "replace").strip()
        if value.isdigit():
            self._window_id = int(value)
        else:
            say("找窗口号没成：stdout={!r} stderr={}".format(value[:80], result.stderr.decode("utf-8", "replace").strip()[:200]))
            say("  当前的窗口主人：{}".format(window_owners()))
        return self._window_id

    def shot(self, label):
        path = self.run_dir / "shots" / "{}-{}.png".format(self.name, label)
        window = self.window_id()
        if window is None:
            say("截图 {} 没拿到（找不到 StepCode 的窗口）".format(label))
            self.shots.append("{}(没拿到)".format(label))
            return None
        before = self.anim_ms()
        if self.locked_screen is not None and self.locked_screen() == "loginwindow":
            # 怪癖（实测）：屏幕锁着时窗口不再出帧，系统按窗口号截图给的是锁屏前那一帧的旧图
            say("**屏幕锁着：这张截图不可信（会是一张旧帧）**")
            self.locked_shots += 1
        try:
            result = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(window), str(path)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            say("截图 {} 没拿到（{}）".format(label, exc))
            self.shots.append("{}(没拿到)".format(label))
            return None
        if result.returncode != 0 or not path.exists() or path.stat().st_size == 0:
            self._window_id = None  # 窗口可能换了号
            say("截图 {} 没拿到（screencapture 退出码 {}：{}）".format(label, result.returncode, result.stderr.decode("utf-8", "replace")[:120]))
            self.shots.append("{}(没拿到)".format(label))
            return None
        self.last_shot_anim = (before, self.anim_ms())
        self.shots_pending.put(path)
        self.shots.append(path.name)
        return path

    def read_log(self):
        path = Path(self.launcher.log_path)
        return path.read_text(encoding="utf-8") if path.exists() else "(没有日志)"

    def enable_diagnostics(self):
        try:
            self.browser.call("Runtime.enable", session=self.session, timeout=5.0)
        except Exception as exc:
            say("Runtime.enable 失败：{}".format(exc))

    def timed(self, label, action, timeout):
        started = time.monotonic()
        try:
            action()
        except Exception as exc:
            say("{}：{} 秒后没成（{}）".format(label, round(time.monotonic() - started, 2), exc))
            return False
        say("{}：{} 秒，成功".format(label, round(time.monotonic() - started, 3)))
        return True

    def report_diagnostics(self, asset_origin):
        for event in self.browser.events("Runtime.exceptionThrown"):
            details = event.get("params", {}).get("exceptionDetails", {})
            text = (details.get("exception") or {}).get("description") or details.get("text") or "?"
            say("页面异常：{}".format(str(text).replace("\n", " ")[:300]))
        bad = []
        for event in self.browser.events("Log.entryAdded"):
            entry = event.get("params", {}).get("entry", {})
            if entry.get("level") in ("error", "warning"):
                bad.append("{} {}".format(entry.get("level"), str(entry.get("text"))[:160]))
        for line in bad[:25]:
            say("控制台：{}".format(TOKEN_RE.sub("#token=<hidden>", line)))
        try:
            prefix = json.dumps(asset_origin)
            resources = self.ev(
                "performance.getEntriesByType('resource').filter((e) => e.name.indexOf(" + prefix + ") === 0)"
                ".map((e) => ({ name: e.name.slice(" + str(len(asset_origin)) + "), status: e.responseStatus, size: e.transferSize, ms: Math.round(e.duration) }))",
                timeout=8.0,
            )
        except Exception as exc:
            say("读资源表失败：{}".format(exc))
            resources = None
        if resources is not None:
            for item in resources:
                flag = "" if (item.get("status") or 200) < 400 else "  **加载失败**"
                say("素材 {} status={} size={} {}ms{}".format(item["name"], item.get("status"), item.get("size"), item["ms"], flag))

    def close(self):
        """Browser.close → 等启动器线程收尾；没关掉再按记下的子进程发 SIGTERM。"""
        if self.browser is not None:
            try:
                self.browser.close(timeout=5.0)
            except Exception:
                pass
        self.thread.join(timeout=25.0)
        if self.thread.is_alive():
            say("Browser.close 之后 StepCode 还在，按记下的子进程发 SIGTERM")
            self.browser.terminate()
            self.thread.join(timeout=20.0)
        if self.thread.is_alive():
            say("**StepCode 仍在运行**（pid {}），请手动退出".format(getattr(self.browser, "pid", None)))
        say("启动器返回：{}".format(self.result))
        lines = self.stderr_tail(10**6)
        (self.run_dir / "stepcode-stderr.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        say("StepCode 标准错误共 {} 行，末尾：".format(len(lines)))
        for line in lines[-12:]:
            say("  " + line)


def brief(facts):
    if not facts:
        return "(读不到页面)"
    if not isinstance(facts, dict):
        return str(facts)
    layout = facts.get("layout") or {}
    return "theme={} state={} anim={}ms root不透明度={} inert={} show={} chatW={} figH={} gapLeft={} stairsLeft={}".format(
        facts.get("theme"), facts.get("state"), facts.get("anim"), facts.get("rootOpacity"), facts.get("rootInert"),
        layout.get("show"), layout.get("chatW"), layout.get("figH"), layout.get("gapLeft"), layout.get("stairsLeft"))


def turn_record(turn_id, phase, outcome=None):
    data = {"version": 1, "turnId": turn_id, "phase": phase, "at": int(time.time() * 1000)}
    if phase == "end":
        data["outcome"] = outcome
    else:
        data.update({"userEntryId": "e2e-entry", "trigger": "user"})
    return json.dumps({"type": "custom", "customType": "step.turn", "data": data, "id": "e2e-" + turn_id + "-" + phase,
                       "parentId": None, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z")}, ensure_ascii=False) + "\n"


def append_turn(run_dir, turn_id, phase, outcome=None):
    path = run_dir / "sessions" / "ws-e2e" / "2026-01-01_00-00-00_e2e-000000000000.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(turn_record(turn_id, phase, outcome))


def flow_main() -> None:
    assert_not_running()
    run_dir = new_run_dir("main")
    state_before = load_state()
    say("产物目录：{}".format(run_dir))
    # 真实会话目录上只起一个只报状态名的监听：确认它在真目录上能正常轮询（不打印任何内容）
    real_root = Path(launcher_module.DEFAULT_SESSIONS_ROOT).expanduser()
    real_changes = []
    real_watcher = state_watcher.StateWatcher(real_root, on_change=real_changes.append)
    real_watcher.poll()  # 只扫一遍：读数只用来确认它在真目录上能跑（不打印任何内容）

    sess = Session(run_dir, "main")
    remember(sess)

    def front_cached():
        return sampling_front.get("front")

    sampling_front = {"on": False, "front": None}
    sess.locked_screen = front_cached
    if not sess.start():
        say("启动器没附加上，日志：\n" + sess.read_log())
        sess.close()
        return
    say("StepCode 已启动 pid={}，{} 秒后附加".format(sess.browser.pid, round(time.monotonic() - sess.t0, 2)))
    sess.ev("""(() => {
      let last = 0, maxGap = 0, n = 0;
      const tick = (t) => { if (last && t - last > maxGap) maxGap = t - last; last = t; n += 1; requestAnimationFrame(tick); };
      requestAnimationFrame(tick);
      window.__e2eRaf = () => { const r = { frames: n, maxGapMs: Math.round(maxGap) }; n = 0; maxGap = 0; return r; };
      window.__e2eLong = [];
      try { new PerformanceObserver((list) => { for (const e of list.getEntries()) window.__e2eLong.push([Math.round(e.startTime), Math.round(e.duration)]); })
        .observe({ entryTypes: ["longtask"] }); } catch (e) { window.__e2eLong = "n/a: " + e.message; }
      return true; })()""")

    # 自动播放策略（第二期声音要用）：页面里没有用户手势时能不能出声
    try:
        sess.ev("(() => { try { const c = new AudioContext(); c.resume().then(() => { window.__e2eAutoplay = c.state; }, () => { window.__e2eAutoplay = 'rejected'; }); } catch (e) { window.__e2eAutoplay = 'error: ' + e.message; } return true; })()")
    except Exception as exc:
        say("AudioContext 探测失败：{}".format(exc))

    mounted = wait_for(lambda: (lambda f: f and f["chan"] and (f["chan"]["ready"] or f["chan"]["error"]))(sess.facts()), 30, "背景板挂载")
    f = sess.facts()
    say("挂载：{} {}".format(brief(f), "error={}".format(f and f["chan"] and f["chan"]["error"])))
    check(bool(f and f["chan"] and f["chan"]["ready"]), "背景板挂上", "")

    # 每 2 秒记一次最前面是谁、帧回调走了几个：窗口被别的窗口挡住时页面不出帧（帧回调停），判读要用
    front_log = []
    sampling = sampling_front  # 采样线程和截图共用这一份（「最前面是谁」缓存在里面）
    sampling["on"] = True

    def sample_front():
        while sampling["on"]:
            try:
                raf = sess.ev("(() => (typeof window.__e2eRaf === 'function') ? window.__e2eRaf() : null)()", timeout=4.0)
            except Exception:
                raf = None
            sampling["front"] = frontmost_app()
            front_log.append((round(time.monotonic() - sess.t0, 1), sampling["front"], raf))
            time.sleep(2.0)

    sampler = threading.Thread(target=sample_front, name="e2e-front", daemon=True)
    sampler.start()

    # 第一遍开机动画不打扰它（一张截图要约 1 秒，会挤掉动画的帧）；分镜在后面用「重播 → 到点截一张 → 跳过」逐张取
    sess.enable_diagnostics()
    sess.enable_diagnostics = lambda: None  # 下面已经开过，后面别重复开
    # 细一点的帧率记录：每 0.5 秒读一次帧回调数（只读一个数）。查「开机为什么慢」要看它
    fine_log = []

    def sample_fine():
        while sampling["on"]:
            try:
                raf = sess.ev("(() => (typeof window.__e2eRaf === 'function') ? window.__e2eRaf() : null)()", timeout=4.0)
            except Exception:
                raf = None
            fine_log.append((round(time.monotonic() - sess.t0, 1), raf["frames"] if raf else None))
            time.sleep(0.5)

    fine = threading.Thread(target=sample_fine, name="e2e-fine", daemon=True)
    fine.start()
    startup_started = sess.anim_ms()
    done = wait_for(sess.startup_over, 60, "开机动画结束")
    time.sleep(0.5)
    check(bool(done), "开机动画自己结束", "动画时钟 {}ms（开始读数时 {}ms）".format(sess.anim_ms(), startup_started))
    check(sampling["front"] != "loginwindow", "跑的时候屏幕没有锁着（锁着的话窗口不出帧、截图是旧帧）", str(sampling["front"]))
    f = sess.facts()
    startup = f.get("startup") or {}
    protocol_issues = startup_protocol_issues(startup)
    check(not protocol_issues, "五步开机协议、授权、三句配音时点与里程碑顺序正确",
          "；".join(protocol_issues) if protocol_issues else "5 步 / 自动授权 / 3 句配音 / 里程碑无意外重复或乱序")
    handoff_at, finished_at = startup.get("handoffAt"), startup.get("finishedAt")
    check(startup.get("committed") is True and startup.get("handoffStarted") is True
          and _is_number(handoff_at) and handoff_at > 0 and _is_number(finished_at) and finished_at >= handoff_at,
          "开机已提交并交棒（不依赖拉远素材）",
          "committed={} handoffStarted={} handoffAt={} finishedAt={}".format(
              startup.get("committed"), startup.get("handoffStarted"), handoff_at, finished_at))
    say("拉远素材：usePull={}（仅记录，不作为新开机协议的成功前提）".format(startup.get("usePull")))
    voice = f.get("voice") or {}
    check(voice.get("lastPlayed") == "startup" and voice.get("lastResult") in ("playing", "ended", "stopped"),
          "开机配音实际播放（不是被自动播放策略拦下）", str(voice))
    try:
        storyboard_specs = storyboard_targets(startup)
    except ValueError as exc:
        check(False, "从第一次开机里程碑派生分镜", str(exc))
        storyboard_specs = []
    else:
        check(8 <= len(storyboard_specs) <= 10, "分镜从第一次开机派生 8–10 个目标",
              str([(item["label"], item["at"]) for item in storyboard_specs]))
    time.sleep(0.8)
    f = sess.facts()
    sess.shot("09-resident")
    say("常驻：{}".format(brief(f)))
    (run_dir / "facts-resident.json").write_text(json.dumps(f, ensure_ascii=False, indent=1), encoding="utf-8")
    check(f["rootOpacity"] == "1" and f["rootInert"] is False, "宿主界面已交回（不透明、可交互）", "opacity={} inert={}".format(f["rootOpacity"], f["rootInert"]))
    check(f["theme"] == "dark", "主题是深色", str(f["theme"]))
    check(f["layoutMode"] == "strip", "对话列让位布局生效", "")
    check(f["opening"] is False, "阶梯已让出对话列（opening 撤掉）", "")
    if f["layout"] and f["layout"]["show"]:
        main, comp, fig = f["main"], f["composer"], f["figure"]
        person, mark = f["person"], f["watermark"]
        say("  画面框={} 视频={} 全息舱外框={} 人物={} 水印={}".format(
            fig, f["figureVideo"], f["holoFrame"], person, mark))
        check(f["figureVideo"] == fig, "常驻视频与角色画面框同矩形", "video={} figure={}".format(f["figureVideo"], fig))
        holo_geometry = sess.ev(HOLO_FRAME_GEOMETRY_JS, timeout=4.0)
        check(bool(holo_geometry and holo_geometry.get("ok")), "全息舱外框不改变角色画面框矩形", str(holo_geometry))
        check(bool(person) and person["x"] >= comp["x"] + comp["w"] + 4, "人物整个在对话列右边（至少留 4）",
              "对话列右边 {} 人物左边 {}".format(comp["x"] + comp["w"], person and person["x"]))
        check(bool(person) and person["x"] + person["w"] <= f["vp"]["w"] - 4 and person["y"] + person["h"] <= f["vp"]["h"],
              "人物整幅在窗口内", "人物 {} 窗口 {}".format(person, f["vp"]))
        check(bool(mark) and mark["x"] >= 0 and mark["x"] + mark["w"] <= f["vp"]["w"] and mark["y"] + mark["h"] <= f["vp"]["h"],
              "水印整块在窗口内", str(mark))
        say("  窗口 {}".format(sess.window_id()))
        check(comp["w"] == f["layout"]["chatW"], "对话列宽度等于布局公式给的", "{} vs {}".format(comp["w"], f["layout"]["chatW"]))
        say("  几何：viewport={} sidebar={} main={} header={} composer={} figure={} credit={}".format(
            f["vp"], f["sidebar"], f["main"], f["header"], f["composerZone"], f["streamInner"], comp, fig, f["credit"]))
        say("  署名位置上最上面的元素：{}；输入框中心最上面的元素：{}".format(f["elementAtCredit"], f["elementAtComposer"]))
    for line in f.get("stack", [])[:6]:
        say("  压在角色上：" + line)
    for line in f.get("bgs", [])[:4]:
        say("  宿主底色：" + line)
    idle = [v for v in f["videos"] if v["id"] == "figureVideo"]
    check(bool(idle) and not idle[0]["paused"] and idle[0]["shown"] and idle[0]["ready"] >= 2, "常驻视频在播", str(idle))

    # 思考 / 完成 / 出错：合成会话日志 → 启动器的监听 → 页面
    def state_is(name):
        return lambda: (lambda g: g and g.get("state") == name)(sess.facts())

    append_turn(run_dir, "t1", "start")
    check(bool(wait_for(state_is("think"), 4, "思考")), "发一轮 → 思考", "")
    time.sleep(1.0)
    f = sess.facts(); sess.shot("10-think")
    say("  思考：clips={}".format([(c["name"], c["hidden"], c["opacity"], c["video"]["paused"], c["video"]["t"]) for c in f["clips"]]))
    append_turn(run_dir, "t1", "end", "completed")
    check(bool(wait_for(state_is("done"), 4, "完成")), "一轮完成 → 完成", "")
    time.sleep(0.9)
    f = sess.facts(); sess.shot("11-done")
    say("  完成：clips={}".format([(c["name"], c["hidden"], c["opacity"], c["video"]["paused"], c["video"]["t"]) for c in f["clips"]]))
    voice = f.get("voice") or {}
    check(voice.get("lastPlayed") == "done" and voice.get("lastResult") in ("playing", "ended", "stopped"),
          "完成配音实际播放", str(voice))
    check(bool(wait_for(state_is("idle"), 8, "回待机")), "完成后回待机", "")
    append_turn(run_dir, "t2", "start")
    check(bool(wait_for(state_is("think"), 4, "思考（第二轮）")), "再发一轮 → 思考", "")
    append_turn(run_dir, "t2", "end", "error")
    check(bool(wait_for(state_is("error"), 4, "出错")), "一轮出错 → 出错", "")
    time.sleep(0.9)
    sess.shot("12-error")
    f = sess.facts()
    voice = f.get("voice") or {}
    check(voice.get("lastPlayed") == "error" and voice.get("lastResult") in ("playing", "ended", "stopped"),
          "出错配音实际播放", str(voice))
    check(bool(wait_for(state_is("idle"), 8, "回待机（出错后）")), "出错后回待机", "")

    # 分镜：时刻取自第一次开机的 milestones；每个目标各重播一遍，到实测时刻截一张再跳过。
    # 顺带验「点重播会重播」「Escape 能跳过」「跳过后宿主界面可见」。
    def escape():
        sess.ev("window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); true")
        return wait_for(sess.startup_over, 4, "Escape 跳过")

    storyboard = []

    def run_storyboard():
        for index, spec in enumerate(storyboard_specs, 1):
            target = spec["at"]
            sess.ev("document.getElementById('startupReplay').click(); true")
            started = wait_for(sess.startup_running, 3, "重播开始")
            if index == 1:
                check(bool(started), "点重播 → 开机动画重播", "")
                mid = wait_for(lambda: (lambda f: bool(f) and f.get("isStarting")
                                        and f.get("opening") is True and f.get("rootInert") is True
                                        and f.get("startupHidden") is False)(sess.facts()),
                               5, "重播布局让位")
                check(bool(mid), "重播时宿主界面让位、阶梯铺满", brief(mid))
            reached = wait_for(lambda: (lambda a: a is not None and a >= target)(sess.anim_ms()),
                               30, "重播走到里程碑 {}（{}ms）".format(spec["label"], target))
            if reached is None:
                check(False, "重播走到里程碑 {}（{}ms）".format(spec["label"], target), "动画时钟 {}ms".format(sess.anim_ms()))
                return
            path = sess.shot("sb-{:02d}-{}-{:05d}ms".format(index, spec["label"], target))
            before, after = getattr(sess, "last_shot_anim", (None, None))
            storyboard.append({
                "label": spec["label"], "name": spec["name"], "at": target,
                "before": before, "after": after, "shot": path.name if path else None,
            })
            say("  分镜：{} {}ms，截图前 {}ms、后 {}ms，{}".format(
                spec["label"], target, before, after, path.name if path else "(没拿到)"))
            if not escape():
                return
            time.sleep(0.25)

    try:
        run_storyboard()
    except StepCodeGone as exc:
        check(False, "分镜全程 StepCode 都在", "{}；此刻最前面的应用是 {}".format(exc, frontmost_app()))
    slow = [row for row in storyboard if row["after"] is not None and row["before"] is not None and row["after"] - row["before"] > 1200]
    check(not slow, "每张分镜截图时动画没有卡住（截图前后的动画时钟相差不超过 1.2 秒）",
          str([(row["label"], row["before"], row["after"]) for row in slow]))
    (run_dir / "storyboard.json").write_text(json.dumps(storyboard, ensure_ascii=False), encoding="utf-8")
    if sess.gone():
        sess.close()
        (run_dir / "front-log.json").write_text(json.dumps(front_log, ensure_ascii=False), encoding="utf-8")
        say("StepCode 提前退出：最前面的应用 / 帧回调（秒, 应用, 这 2 秒里的帧数, 最长间隔毫秒）")
        for row in front_log[:80]:
            say("  {}".format(row))
        report_state_change(state_before)
        real_watcher.stop()
        say("截图目录：{}".format(run_dir / "shots"))
        sys.exit(1)
    f = sess.facts()
    check(bool(f) and f.get("rootOpacity") == "1" and not f.get("isStarting"), "Escape 跳过后宿主界面可见", brief(f))
    expected_shots = len(storyboard_specs)
    check(expected_shots > 0 and len([row for row in storyboard if row["shot"]]) == expected_shots,
          "分镜 {} 张都拿到了".format(expected_shots),
          str([(row["label"], row["at"]) for row in storyboard if not row["shot"]]))
    check(sess.locked_shots == 0, "截图时屏幕都没有锁着", "{} 张不可信".format(sess.locked_shots))

    # 宿主自己改主题：写回浅色要被当场改回深色；宿主改成深色后，拆背景板要还回深色而不是挂载时的旧值
    resets = f["chan"]["themeResets"]
    sess.ev("document.documentElement.dataset.theme = 'light'; true")
    time.sleep(0.3)
    f = sess.facts()
    check(f["theme"] == "dark" and f["chan"]["themeResets"] == resets + 1,
          "宿主写回浅色 → 背景板当场改回深色", "theme={} resets={}".format(f["theme"], f["chan"]["themeResets"]))
    sess.ev("document.documentElement.dataset.theme = 'dark'; true")
    time.sleep(0.3)

    # 从外面拆背景板：StepCode 必须完整恢复
    sess.ev("window.__stepChan.shutdown('e2e: 手动拆'); true")
    time.sleep(0.6)
    f = sess.facts(); sess.shot("14-after-shutdown")
    (run_dir / "facts-after-shutdown.json").write_text(json.dumps(f, ensure_ascii=False, indent=1), encoding="utf-8")
    check(f["stepchan"] is None and f["isStarting"] is False and f["cover"] is False, "拆后 html 上没有我们的标记", "")
    check(f["rootOpacity"] == "1" and f["rootInert"] is False, "拆后宿主界面不透明、可交互", "opacity={} inert={}".format(f["rootOpacity"], f["rootInert"]))
    check(f["stepStage"] == "undefined" and f["stepStartup"] == "undefined" and f["stepHost"] == "undefined" and f["voice"] is None,
          "拆后原型的全局接口清掉", "")
    leftovers = sess.ev("['stepFigureMeta','stepFaceMeta','stepPullMeta','stepThinkMeta','stepDoneMeta','stepErrorMeta','StepChanLayout','StepChanVoice'].filter((n) => typeof window[n] !== 'undefined')")
    check(leftovers == [], "拆后元数据和布局公式的全局名也清掉", str(leftovers))
    errors_before = f["chan"]["runtimeErrors"][:] if f["chan"] else []
    sess.ev("window.dispatchEvent(new ErrorEvent('error', { message: 'e2e：宿主自己的报错' })); true")
    f = sess.facts()
    check(f["chan"]["runtimeErrors"] == errors_before, "拆后不再监听宿主自己的报错", str(f["chan"]["runtimeErrors"]))
    check(f["figure"] is None and f["skip"] is None, "拆后页面上没有背景板的元素", "")
    check(not any(v["shown"] for v in f["videos"]), "拆后没有还在显示的视频", str(f["videos"]))
    say("  拆后：theme={} error={}".format(f.get("theme"), f["chan"] and f["chan"]["error"]))
    check(f.get("theme") == "dark", "宿主自己选了深色 → 拆掉后仍是深色", str(f.get("theme")))
    # 拆完之后再来状态变化也不能出错
    append_turn(run_dir, "t3", "start"); time.sleep(0.5); append_turn(run_dir, "t3", "end", "completed"); time.sleep(0.5)
    f = sess.facts()
    check(f["stepchan"] is None, "拆后再来状态变化，页面没被重新挂上", "")

    sampling["on"] = False
    sampler.join(timeout=3.0)
    (run_dir / "front-log.json").write_text(json.dumps(front_log, ensure_ascii=False), encoding="utf-8")
    try:
        say("主线程长任务（页面时钟毫秒, 时长毫秒）：{}".format(sess.ev("window.__e2eLong", timeout=6.0)))
    except Exception as exc:
        say("读长任务失败：{}".format(exc))
    stats = sess.facts_stats
    say("整份页面事实读了 {} 次：平均 {}ms，最长 {}ms".format(stats["n"], round(stats["total"] / max(1, stats["n"]) * 1000), round(stats["max"] * 1000)))
    say("帧回调（每 0.5 秒一格；秒: 帧数）：")
    line = []
    for at, frames in fine_log[:400]:
        line.append("{}:{}".format(at, frames))
        if len(line) == 16:
            say("  " + "  ".join(line))
            line = []
    if line:
        say("  " + "  ".join(line))
    say("最前面的应用（秒, 应用）：{}".format("  ".join("{}:{}".format(at, app) for at, app, _ in front_log[:70])))
    asset_origin = sess.launcher.server.origin if sess.launcher.server else ""
    sess.report_diagnostics(asset_origin)
    sampling["on"] = False
    sess.shots_pending.put(None)
    time.sleep(2.5)
    sess.close()
    real_watcher.stop()
    report_state_change(state_before)
    say("真实会话目录上的监听：跟踪文件 {} 个，期间状态变化 {}".format(
        len(real_watcher.snapshot()["files"]), real_changes))
    say("截图目录：{}".format(run_dir / "shots"))
    say("截图：{}".format(", ".join(sess.shots)))
    say("自动播放探测（没有用户手势时 AudioContext 的状态）：{}".format(f.get("autoplay")))
    check(not stepcode_running(), "结束时 StepCode 已退出", "")


def flow_failopen() -> None:
    assert_not_running()
    run_dir = new_run_dir("failopen")
    say("产物目录：{}".format(run_dir))

    # 1. 原型脚本一上来就抛错：背景板自己拆干净、黑幕撤掉，StepCode 照常
    sess = Session(run_dir, "panel-error")
    remember(sess)
    if sess.launcher.prepare():
        conf = board.build_conf(PROJECT, sess.launcher.server.url("panel/"), host="127.0.0.1")
        conf["panelJs"] = "throw new Error('e2e：模拟原型脚本故障')"
        board_js = (PROJECT / "integration" / "embed" / "board.js").read_text(encoding="utf-8")
        sess.launcher._script = board_js.replace("__STEPCHAN_CONF__", json.dumps(conf, ensure_ascii=False))
    if not sess.start():
        say("启动器没附加上，日志：\n" + sess.read_log())
        sess.close()
        return
    f = wait_for(lambda: (lambda g: g and g["chan"] and g["chan"]["error"])(sess.facts()), 20, "背景板报错")
    time.sleep(0.8)
    f = sess.facts(); sess.shot("after")
    say("  页面：{}".format(brief(f)))
    say("  __stepChan.error = {}".format(f["chan"] and f["chan"]["error"]))
    check(bool(f and f["chan"] and str(f["chan"]["error"]).startswith("mount:")), "挂载失败被页面自己接住", "")
    check(f["cover"] is False and f["isStarting"] is False and f["stepchan"] is None, "黑幕撤了、宿主界面没有被压着", "")
    check(f["rootOpacity"] == "1" and f["rootInert"] is False and f["startupHidden"] in (None, True), "宿主界面完整可见", "")
    say("  拆后主题：{}".format(f.get("theme")))
    say("  启动器日志：\n    " + "\n    ".join(sess.read_log().strip().splitlines()[-6:]))
    sess.close()

    # 2. 拼装失败：改普通启动（不带调试管道），StepCode 照常
    procs = []

    def popen_factory(argv, **kwargs):
        proc = subprocess.Popen(argv, **kwargs)
        procs.append((argv, kwargs, proc))
        return proc

    with mock.patch.object(board, "build_init_script", side_effect=board.BoardBuildError("e2e：模拟拼装失败")):
        plain = launcher_module.Launcher(PROJECT, sessions_root=run_dir / "sessions",
                                         log_path=run_dir / "launcher-plain.log", popen_factory=popen_factory)
        code = plain.run()
    check(code == 0 and len(procs) == 1, "拼装失败 → 普通启动、启动器返回 0", "code={} 进程数={}".format(code, len(procs)))
    argv, kwargs, proc = procs[0] if procs else ([], {}, None)
    check("--remote-debugging-pipe" not in argv, "普通启动的命令行没有调试管道开关", "")
    check(kwargs.get("env", {}).get("STEPCODE_DESKTOP_SHELL_ENV") == "1", "普通启动也带了登录环境标记", "")
    say("    " + "\n    ".join(Path(plain.log_path).read_text(encoding="utf-8").strip().splitlines()[-4:]))
    time.sleep(6.0)
    check(proc is not None and proc.poll() is None, "普通启动的 StepCode 6 秒后仍在运行", "pid={}".format(getattr(proc, "pid", None)))
    check(stepcode_running(), "系统里看得到 StepCode 进程", "")
    if proc is not None and proc.poll() is None:
        proc.terminate()  # 这是我们自己 Popen 出来的那个进程
        try:
            proc.wait(timeout=20.0)
        except subprocess.TimeoutExpired:
            say("**普通启动的 StepCode 没有响应 SIGTERM**，请手动退出")
    check(not stepcode_running(), "结束时 StepCode 已退出", "")


def flow_first() -> None:
    assert_not_running()
    run_dir = new_run_dir("first")
    frames_dir = run_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    say("产物目录：{}".format(run_dir))
    server = assets.AssetServer(PROJECT, prefix=secrets.token_hex(8)).start()
    script = board.build_init_script(PROJECT, server.url("panel/"), host="127.0.0.1")
    env = dict(os.environ)
    env[launcher_module.SHELL_ENV_FLAG] = "1"
    browser = cdp.PipeBrowser()
    browser.launch([EXE], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.monotonic()
    say("StepCode 已启动 pid={}".format(browser.pid))
    frames = []

    def pump(until):
        for event in browser.take_events("Page.screencastFrame"):
            meta = event["params"].get("metadata", {})
            try:
                browser.call("Page.screencastFrameAck", {"sessionId": event["params"]["sessionId"]}, session=session, timeout=3.0)
            except Exception:
                pass
            frames.append((meta.get("timestamp"), event["params"]["data"]))
        return time.monotonic() < until

    session = None
    try:
        # 办法一：浏览器级自动附着 + 等调试器——新页面在跑任何脚本之前先被扣住
        browser.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}, timeout=5.0)
        say("已发 Target.setAutoAttach（{} 秒）".format(round(time.monotonic() - t0, 3)))
        attached = None
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and attached is None:
            for event in browser.events("Target.attachedToTarget"):
                info = event.get("params", {}).get("targetInfo", {})
                if info.get("type") == "page":
                    attached = (event, time.monotonic() - t0)
                    break
            time.sleep(0.01)
        if attached is None:
            say("办法一：没有收到页面的 attachedToTarget 事件 → 改用轮询找页面")
        else:
            event, at = attached
            session = event["params"]["sessionId"]
            say("办法一：{} 秒时自动附着到页面，waitingForDebugger={}".format(round(at, 3), event["params"].get("waitingForDebugger")))
            browser.call("Page.enable", session=session, timeout=5.0)
            browser.call("Page.startScreencast", {"format": "jpeg", "quality": 60, "everyNthFrame": 1}, session=session, timeout=5.0)
            browser.call("Page.addScriptToEvaluateOnNewDocument", {"source": script}, session=session, timeout=10.0)
            browser.call("Runtime.runIfWaitingForDebugger", session=session, timeout=5.0)
            # 和真启动器一致：当前文档可能已经开始了，立刻补执行一次（脚本有防重复的闸）
            browser.evaluate(session, script, timeout=10.0)
    except Exception as exc:
        say("办法一出错（{}）→ 改用轮询找页面".format(TOKEN_RE.sub("#token=<hidden>", str(exc))[:200]))
        session = None

    if session is None:
        page = browser.find_page(launcher_module.PAGE_URL_PREFIX, timeout=30)
        session = browser.attach(page["targetId"])
        say("{} 秒时轮询找到页面并附加（readyState={}，已有 #root：{}）".format(
            round(time.monotonic() - t0, 3),
            browser.evaluate(session, "document.readyState", timeout=5.0),
            browser.evaluate(session, "!!document.getElementById('root')", timeout=5.0),
        ))
        browser.call("Page.enable", session=session, timeout=5.0)
        browser.call("Page.startScreencast", {"format": "jpeg", "quality": 60, "everyNthFrame": 1}, session=session, timeout=5.0)
        browser.call("Page.addScriptToEvaluateOnNewDocument", {"source": script}, session=session, timeout=10.0)
        browser.evaluate(session, script, timeout=10.0)

    deadline = time.monotonic() + 3.5
    while pump(deadline):
        time.sleep(0.01)
    browser.call("Page.stopScreencast", session=session, timeout=5.0)

    from PIL import Image  # 只在这里用来算每一帧的平均亮度

    report = []
    for index, (stamp, data) in enumerate(frames):
        image = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
        small = image.resize((64, 36))
        pixels = list(small.getdata())
        luminance = [0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in pixels]
        mean = sum(luminance) / len(luminance)
        stddev = (sum((value - mean) ** 2 for value in luminance) / len(luminance)) ** .5
        report.append((index, stamp, round(mean, 1), image.size, round(stddev, 1)))
        if index < 14 or index == len(frames) - 1:
            (frames_dir / "frame-{:02d}.jpg".format(index)).write_bytes(base64.b64decode(data))
    say("最初 {:.1f} 秒共 {} 帧（序号, 合成器时间戳, 平均亮度 0–255, 尺寸）：".format(3.5, len(frames)))
    for row in report[:40]:
        say("  {}".format(row))
    if report:
        first = report[0]
        # attach 之前 StepCode 可能已经画出它自己的原生加载页（不是主界面）；主界面永远不该亮出来。
        # 原生加载页可能是深色底 + spinner，也可能是白底 + spinner；后者几乎纯白，标准差很低。
        first = report[0]
        native_dark = first[2] < 30
        native_light = first[2] > 250 and first[4] < 2
        check(native_dark or native_light, "第一帧没有露出宿主主界面（允许 StepCode 原生加载页）",
              "第一帧平均亮度 {} 标准差 {}".format(first[2], first[4]))
        (run_dir / "frames.json").write_text(json.dumps(report), encoding="utf-8")

    def mount_status():
        try:
            return browser.evaluate(session, "(() => { const s = window.__stepChan; return s ? { ready: s.ready, error: s.error } : null; })()", timeout=5.0)
        except Exception:
            return None

    mounted = wait_for(lambda: (lambda v: v if v and v.get("ready") else None)(mount_status()), 25, "背景板挂载")
    f = browser.evaluate(session, FACTS_JS, timeout=8.0)
    say("挂载结果：ready={} error={} themeResets={}".format(bool(mounted and mounted.get("ready")), f["chan"] and f["chan"]["error"], f["chan"] and f["chan"]["themeResets"]))
    check(bool(mounted and mounted.get("ready")), "背景板挂上（这条路径没有重载页面）", "")
    time.sleep(3.0)
    result = browser.call("Page.captureScreenshot", {"format": "png"}, session=session, timeout=20.0)
    save_small(result["data"], run_dir / "shots" / "first-3s.png")
    browser.close(timeout=5.0)
    try:
        browser.wait(timeout=25)
    except subprocess.TimeoutExpired:
        say("**StepCode 仍在运行**（pid {}），按记下的子进程发 SIGTERM".format(browser.pid))
        browser.terminate()
        try:
            browser.wait(timeout=20)
        except subprocess.TimeoutExpired:
            pass
    server.stop()
    check(not stepcode_running(), "结束时 StepCode 已退出", "")


def flow_probe() -> None:
    """摸清真机上哪些调试指令回应、窗口可见性怎么样（截图指令曾在这里挂住过）。"""
    assert_not_running()
    run_dir = new_run_dir("probe")
    say("产物目录：{}".format(run_dir))
    sess = Session(run_dir, "probe")
    remember(sess)
    if not sess.start():
        say("启动器没附加上，日志：\n" + sess.read_log())
        return
    started = time.monotonic()
    ok = wait_for(lambda: (lambda f: f and f["chan"] and f["chan"]["ready"])(sess.facts()), 30, "背景板挂载")
    say("挂载 {}（等了 {} 秒）".format("了" if ok else "没成", round(time.monotonic() - started, 2)))
    f = sess.facts()
    say("  {} visibility={} hasFocus={}".format(brief(f), f and f.get("visibility"), f and f.get("hasFocus")))

    def capture(name):
        sess.shot(name)

    sess.timed("系统窗口截图", lambda: capture("as-is"), 30.0)
    sess.timed("Runtime.enable", lambda: sess.browser.call("Runtime.enable", session=sess.session, timeout=4.0), 4.0)
    sess.timed("Log.enable", lambda: sess.browser.call("Log.enable", session=sess.session, timeout=4.0), 4.0)
    sess.timed("求值 1+1", lambda: sess.ev("1 + 1", timeout=4.0), 4.0)
    ok = wait_for(lambda: (lambda g: g and g.get("startupRunning") is False and not g.get("isStarting"))(sess.facts()), 25, "开机动画结束")
    time.sleep(0.6)
    f = sess.facts()
    sess.shot("resident")
    say("  结束时 {} visibility={}".format(brief(f), f and f.get("visibility")))
    for line in (f or {}).get("stack", []):
        say("  压在角色上：" + line)
    for line in (f or {}).get("stageBits", []):
        say("  舞台：" + line)
    for line in (f or {}).get("bgs", []):
        say("  宿主底色：" + line)
    t = time.monotonic()
    sess.shot("resident-2")
    say("  再截一张用时 {} 秒".format(round(time.monotonic() - t, 2)))
    sess.close()


FLOWS = {"main": flow_main, "failopen": flow_failopen, "first": flow_first, "probe": flow_probe}


def main(argv):
    flow = argv[0] if argv else "main"
    if flow not in FLOWS:
        sys.exit("用法：e2e_stepcode.py [main|failopen|first|probe]")
    try:
        FLOWS[flow]()
    finally:
        cleanup_live()
    say("")
    if FAILURES:
        say("不通过 {} 项：{}".format(len(FAILURES), "；".join(FAILURES)))
        return 1
    say("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
