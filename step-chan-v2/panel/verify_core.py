"""验证脚本共用层：报告、浏览器探针、静态预检和补丁工具。

这里只放与具体检查组无关的机械实现。五步协议、状态层、音频和接入契约分别由
verify_protocol.py、verify_state.py、verify_audio.py、verify_integration.py 负责。
"""
from __future__ import annotations

import ast
import base64
import builtins
import io
import json
import math
import re
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image
from playwright.sync_api import TimeoutError as PWTimeout

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
SHOTS = ROOT / "work"
DEFAULT_URL = "http://127.0.0.1:8765/step-chan-v2/panel/index.html"
FILE_URL = (ROOT / "index.html").as_uri()
SIZES = ((1440, 900), (1024, 768), (390, 844))
VOICE_NAMES = ("startup", "startup-1", "startup-2", "startup-3", "done", "error")
MODULE_FILES = (
    "verify.py", "verify_core.py", "verify_assets.py", "verify_protocol.py",
    "verify_state.py", "verify_audio.py", "verify_integration.py",
)
EXPECTED_GROUPS = (
    "preflight", "assets", "protocol", "motion", "holo_pod_layout",
    "states", "audio", "resilience_a11y", "integration_contract",
)

# 无关检查组不创建真实 Audio，避免预加载解码干扰帧率与画面断言。
AUDIO_STUB = """() => { window.StepChanVoice = { enabled: false }; }"""

AUDIO_RECORDER = """() => {
  window.__audioInstances = [];
  window.__unhandledRejections = [];
  addEventListener('unhandledrejection', (event) => {
    const reason = event.reason;
    window.__unhandledRejections.push(String(reason && (reason.message || reason)));
  });
  const NativeAudio = window.Audio;
  window.Audio = class extends NativeAudio {
    constructor(...args) { super(...args); window.__audioInstances.push(this); }
  };
}"""

AUDIO_SNAPSHOT = """() => {
  const voice = window.stepVoice;
  return {
    state: window.stepStage && window.stepStage.state,
    current: voice && voice.current,
    lastPlayed: voice && voice.lastPlayed,
    lastResult: voice && voice.lastResult,
    unhandled: (window.__unhandledRejections || []).slice(),
    audios: (window.__audioInstances || []).map((a) => ({
      src: a.src, paused: a.paused, currentTime: a.currentTime,
      crossOrigin: a.crossOrigin, preload: a.preload,
    })),
  };
}"""

# 装上这个探针后，startup.js 末尾的自动 start() 仍会执行，但同一个微任务里立刻 finalState()。
# 状态层、布局和接入契约需要的是稳定终态，不需要陪自动开机跑十几秒。
SETTLED_INIT = """() => {
  let api = null;
  Object.defineProperty(window, 'stepStartup', {
    configurable: true,
    get() { return api; },
    set(value) {
      api = value;
      queueMicrotask(() => { if (api && api.running) api.finalState(); });
    },
  });
}"""

LAYOUT_PROBE = """() => {
  const $ = (s) => document.querySelector(s);
  const round = (o) => o && Object.fromEntries(Object.entries(o).map(([k, v]) => [k, Math.round(v * 10) / 10]));
  const rect = (el) => { const r = el.getBoundingClientRect(); return round({ l: r.left, t: r.top, r: r.right, b: r.bottom }); };
  const figure = $('#figure'), video = $('#figureVideo'), still = figure.querySelector('img');
  const media = (!video.hidden && video.readyState >= 2 && video.videoWidth > 0) ? video : still;
  const mw = media === video ? video.videoWidth : still.naturalWidth;
  const mh = media === video ? video.videoHeight : still.naturalHeight;
  const box = media.getBoundingClientRect();
  const scale = Math.min(box.width / mw, box.height / mh);
  const content = { left: box.left + (box.width - mw * scale) / 2, top: box.top + (box.height - mh * scale) / 2,
                    width: mw * scale, height: mh * scale };
  content.l = content.left; content.t = content.top;
  content.r = content.left + content.width; content.b = content.top + content.height;
  // 水印框从实际显示媒体的 contain 内容矩形推，不拿角色舱外沿冒充画面。
  const watermark = content.width ? round({
    l: content.left + content.width * .68, t: content.top + content.height * .93,
    r: content.left + content.width * .995, b: content.top + content.height * .995,
  }) : null;
  const de = document.documentElement;
  const visibleRect = (el) => {
    if (!el) return null;
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && Number(s.opacity) > .01 && r.width && r.height ? rect(el) : null;
  };
  return {
    vw: innerWidth, vh: innerHeight, scrollW: de.scrollWidth, scrollH: de.scrollHeight,
    overflowX: de.scrollWidth > innerWidth, overflowY: de.scrollHeight > innerHeight,
    starting: de.classList.contains('is-starting'),
    figure: rect(figure), media: rect(media), content: round(content), watermark,
    workbench: rect($('#workbench')), credit: rect($('.credit')),
    stagePointer: getComputedStyle($('#stage')).pointerEvents,
    figurePointer: getComputedStyle(figure).pointerEvents,
    decorative: ['.holo__tag', '.holo__rail--left', '.holo__rail--right', '.credit', '#startupSkip']
      .map((sel) => ({ sel, rect: visibleRect($(sel)) })).filter((x) => x.rect),
    figureVideo: { hidden: video.hidden, paused: video.paused, ready: video.readyState,
                   w: video.videoWidth, h: video.videoHeight, t: video.currentTime },
    stillHidden: still.hidden,
    stairs: document.querySelectorAll('#stairs .stair').length,
    stars: Boolean($('#stars') && $('#stars').width > 0),
    holo: Boolean($('.holo__field') && $('.holo__frame') && $('.holo__scan')),
    railsHidden: getComputedStyle($('.holo__rail--left')).display === 'none',
    stateButtons: [...document.querySelectorAll('.wb__state')].map((b) => b.dataset.state),
  };
}"""

PROTOCOL_PROBE = """() => {
  const $ = (s) => document.querySelector(s);
  const op = (s) => Number(getComputedStyle($(s)).opacity);
  const api = window.stepStartup;
  return {
    running: api.running, runId: api.runId, startedAt: api.startedAt, finishedAt: api.finishedAt,
    protocolStep: api.protocolStep, authorized: api.authorized, committed: api.committed,
    usePull: api.usePull, handoffStarted: api.handoffStarted, handoffAt: api.handoffAt,
    postShift: api.postShift, welcomeAt: api.welcomeAt,
    milestones: api.milestones.map((m) => ({ ...m })), voiceAt: { ...api.voiceAt },
    phase: $('#startup').dataset.phase, startupHidden: $('#startup').hidden,
    starting: document.documentElement.classList.contains('is-starting'),
    workbenchInert: $('#workbench').inert,
    voidOpacity: op('#stageVoid'), figureOpacity: op('#figure'), workbenchOpacity: op('#workbench'),
    bootOpacity: op('#startupBoot'), protocolOpacity: op('#startupProtocol'),
    faceOpacity: op('#startupFace'), pullOpacity: op('#startupPull'), welcomeOpacity: op('#startupWelcome'),
    grantHidden: $('#startupGrant').hidden,
    grantText: $('#startupGrant span').textContent.trim(),
    grantCode: $('#startupGrant small').textContent.trim(),
    title: $('#protocolTitle').textContent.trim(), code: $('#protocolCode').textContent.trim(),
    number: $('#protocolNumber').textContent.trim(),
    steps: [...document.querySelectorAll('.protocol__index li')].map((el) => ({
      step: Number(el.dataset.step), active: el.classList.contains('is-active'), done: el.classList.contains('is-done'),
    })),
    activeElement: document.activeElement && document.activeElement.id,
    skipLabel: $('#startupSkip').getAttribute('aria-label'),
    skipAriaHidden: Boolean($('#startupSkip').closest('[aria-hidden="true"]')),
    protocolLive: $('#protocolLog').getAttribute('aria-live'),
    welcomeText: [$('.welcome__brand').textContent.trim(), $('.welcome__line').textContent.trim()],
    markText: $('.mark__word').textContent.trim(),
  };
}"""

STATE_PROBE = """() => {
  const root = document.documentElement, fig = document.getElementById('figure');
  const rect = (el) => { const r = el.getBoundingClientRect(); return { l:r.left, t:r.top, r:r.right, b:r.bottom }; };
  const round = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, Math.round(v * 10) / 10]));
  const metas = { think: window.stepThinkMeta, done: window.stepDoneMeta, error: window.stepErrorMeta };
  const clips = [...fig.querySelectorAll('.stage__clip')].map((el) => {
    const v = el.querySelector('video'), c = el.querySelector('canvas'), r = rect(el), m = metas[el.dataset.state];
    return { state: el.dataset.state, hidden: el.hidden, opacity: Number(getComputedStyle(el).opacity),
      rect: round(r), canvas: c ? { w: c.width, h: c.height } : null,
      video: { paused: v.paused, loop: v.loop, t: v.currentTime, duration: v.duration,
               ready: v.readyState, error: Boolean(v.error), w: v.videoWidth, h: v.videoHeight } };
  });
  const gv = document.querySelector('#figureVideo'), img = fig.querySelector('img');
  return {
    state: window.stepStage.state, dataState: root.dataset.state,
    status: document.querySelector('.wb__status-text').textContent.trim(),
    holoStatus: document.querySelector('.holo__state-value').textContent.trim(),
    buttons: [...document.querySelectorAll('.wb__state')].map((b) => ({ state: b.dataset.state, pressed: b.getAttribute('aria-pressed') })),
    clips, visible: clips.filter((c) => !c.hidden && c.opacity > .01), clipCount: clips.length,
    figure: round(rect(fig)), workbench: round(rect(document.getElementById('workbench'))),
    resident: { hidden: gv.hidden, opacity: Number(getComputedStyle(gv).opacity), paused: gv.paused, ready: gv.readyState },
    still: { hidden: img.hidden, opacity: Number(getComputedStyle(img).opacity), w: img.naturalWidth, h: img.naturalHeight },
    flashHidden: document.getElementById('stateFlash').hidden,
    starting: root.classList.contains('is-starting'), vw: innerWidth, vh: innerHeight,
  };
}"""


class Report:
    def __init__(self):
        self.rows = []

    def add(self, check, ok, **detail):
        self.rows.append({"check": check, "ok": bool(ok), **detail})

    @property
    def failed(self):
        return [row for row in self.rows if not row["ok"]]


class Watcher:
    """收集控制台错误、页面异常和未处理拒绝。"""
    def __init__(self):
        self.console = []
        self.page_errors = []
        self.rejections = []

    def watch(self, page, *, real_audio=False, stub_audio=True):
        if stub_audio and not real_audio:
            page.add_init_script(f"({AUDIO_STUB})()")
        page.add_init_script("""() => {
          window.__unhandledRejections = [];
          addEventListener('unhandledrejection', (e) => window.__unhandledRejections.push(String(e.reason && (e.reason.message || e.reason))));
        }""")
        page.on("console", lambda m: self.console.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: self.page_errors.append(str(e)))
        return page

    def clear(self):
        self.console.clear()
        self.page_errors.clear()
        self.rejections.clear()

    @property
    def all(self):
        return self.console + self.page_errors + self.rejections


def overlaps(a, b):
    return bool(a and b and a["l"] < b["r"] and a["r"] > b["l"] and a["t"] < b["b"] and a["b"] > b["t"])


def inside(rect, w, h, tol=.5):
    return bool(rect and rect["l"] >= -tol and rect["t"] >= -tol and rect["r"] <= w + tol and rect["b"] <= h + tol)


def near(a, b, tol):
    return abs(a - b) <= tol


def screenshot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f"{name}.png"
    page.screenshot(path=str(path))
    return path


def two_frames(page):
    page.evaluate("() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def wait_stage(page, timeout=15000):
    page.wait_for_function("""() => window.stepStage && window.stepStartup && window.stepVoice
      && window.stepStage.residentStable
      && (document.querySelector('#figureVideo').hidden || document.querySelector('#figureVideo').readyState >= 2)""",
      timeout=timeout, polling="raf")


def route_patches(page, patches):
    """把内存里的源码补丁按请求文件名返回，不落盘、不改产品文件。"""
    for name, source in (patches or {}).items():
        def handler(route, request, source=source):
            route.fulfill(
                status=200,
                content_type="text/css" if name.endswith(".css") else "application/javascript",
                body=source,
            )
        page.route(f"**/{name}", handler)


def open_settled(browser, url, watch, *, viewport=None, reduced=False, patches=None,
                 real_audio=False, block=(), extra_init=None):
    context = browser.new_context(
        viewport=viewport or {"width": 1440, "height": 900},
        reduced_motion="reduce" if reduced else "no-preference",
    )
    page = watch.watch(context.new_page(), real_audio=real_audio)
    page.add_init_script(f"({SETTLED_INIT})()")
    if extra_init:
        page.add_init_script(extra_init)
    route_patches(page, patches)
    for name in block:
        page.route(f"**/assets/{name}.webm", lambda route: route.abort())
    page.goto(url, wait_until="load")
    wait_stage(page)
    return context, page


def source(name):
    return (ROOT / name).read_text(encoding="utf-8")


def project_source(name):
    return (PROJECT / name).read_text(encoding="utf-8")


def replace_required(source, old, new, label):
    if old not in source:
        raise RuntimeError(f"反面对照补丁未命中：{label}")
    return source.replace(old, new)


def sub_required(source, pattern, repl, label, flags=0):
    result, count = re.subn(pattern, repl, source, flags=flags)
    if count == 0:
        raise RuntimeError(f"反面对照补丁未命中：{label}")
    return result


# 有意多处命中的锚点。其余锚点都必须恰好出现一次。
PATCH_EVERYWHERE = {
    "    if (window.stepVoice) window.stepVoice.stop();\n": 2,
    "    if (!clip.painted) { clip.layer.hidden = true; syncResidentOpacity(); return; }\n": 2,
}

PATCH_SOURCES = {
    # 拆分模块常用短名；原有 *_source 注册名继续保留兼容。
    "startup": (ROOT / "startup.js"),
    "panel": (ROOT / "panel.js"),
    "css": (ROOT / "panel.css"),
    "startup_source": (ROOT / "startup.js"),
    "panel_source": (ROOT / "panel.js"),
    "startup_css_source": (ROOT / "startup.css"),
    "panel_css_source": (ROOT / "panel.css"),
    "index_source": (ROOT / "index.html"),
    "board_source": (PROJECT / "integration" / "embed" / "board.js"),
}


def unhit_patch_targets(source_texts=None):
    """开跑前核对所有字面量补丁锚点；链式补丁仍由 replace_required 在运行时把关。"""
    texts = {name: path.read_text(encoding="utf-8") for name, path in PATCH_SOURCES.items()}
    if source_texts:
        texts.update(source_texts)
    misses = []
    for filename in MODULE_FILES:
        path = ROOT / filename
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("replace_required", "sub_required")
                    and len(node.args) >= 2):
                continue
            name = getattr(node.args[0], "id", None)
            anchor = node.args[1]
            if name not in texts or not (isinstance(anchor, ast.Constant) and isinstance(anchor.value, str)):
                continue
            if node.func.id == "sub_required":
                flags = re.S if any(k.arg == "flags" and getattr(k.value, "attr", None) == "S" for k in node.keywords) else 0
                hits = len(re.findall("(?:" + anchor.value + ")", texts[name], flags))
            else:
                hits = texts[name].count(anchor.value)
            expected = PATCH_EVERYWHERE.get(anchor.value, 1)
            if hits == expected:
                continue
            label = (node.args[3].value if len(node.args) > 3 and isinstance(node.args[3], ast.Constant)
                     else anchor.value[:60])
            misses.append(f"{filename}:{node.lineno}「{label}」在 {name} 出现 {hits} 次（应为 {expected}）")
    return misses


def undefined_names(source):
    """只查整文件没有任何绑定的名字；作用域错位由分组独立运行和语法检查兜底。"""
    tree = ast.parse(source)
    bound = set(dir(builtins)) | {"__file__"}

    def bind_args(args):
        for a in args.args + args.kwonlyargs + args.posonlyargs:
            bound.add(a.arg)
        if args.vararg:
            bound.add(args.vararg.arg)
        if args.kwarg:
            bound.add(args.kwarg.arg)

    loads = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Store):
                bound.add(node.id)
            elif isinstance(node.ctx, ast.Load):
                loads.setdefault(node.id, node.lineno)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            if not isinstance(node, ast.ClassDef):
                bind_args(node.args)
        elif isinstance(node, ast.Lambda):
            bind_args(node.args)
        elif isinstance(node, ast.Import):
            bound.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            bound.update(a.asname or a.name for a in node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
    return sorted((name, line) for name, line in loads.items() if name not in bound)


def fields_with_ok(source):
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Tuple, ast.List)):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if not any(n.endswith("_fields") for n in names):
                continue
            for elt in node.value.elts:
                if isinstance(elt, ast.Constant) and elt.value == "ok":
                    out.append((names[0], elt.lineno))
    return out


@lru_cache(maxsize=1)
def built_conf():
    from integration.stepchan.board import build_conf
    return build_conf(PROJECT, "http://127.0.0.1:8765/step-chan-v2/panel/")


@lru_cache(maxsize=1)
def built_script():
    from integration.stepchan.board import build_init_script
    return build_init_script(PROJECT, "http://127.0.0.1:8765/step-chan-v2/panel/")


def dom_api_contract():
    index = source("index.html")
    startup = source("startup.js")
    panel = source("panel.js")
    required_ids = (
        "stepchan-root", "stage", "figure", "figureVideo", "stairs", "stars", "stateFlash",
        "startup", "startupBoot", "startupProtocol", "startupGrant", "startupSkip",
        "startupReplay", "startupWelcome", "workbench",
    )
    missing_ids = [name for name in required_ids if f'id="{name}"' not in index]
    api_names = (
        "start", "finalState", "T", "startedAt", "running", "runId", "usePull",
        "handoffStarted", "handoffAt", "finishedAt", "postShift", "welcomeAt",
        "protocolStep", "authorized", "committed", "milestones", "voiceAt", "dispose",
    )
    missing_api = [name for name in api_names if not re.search(rf"\b{re.escape(name)}\b", startup)]
    missing_voice = [name for name in VOICE_NAMES if name not in panel]
    steps = ("需要访问许可", "身份确认", "会话初始化", "工作区就绪", "欢迎访问 StepCode")
    missing_steps = [text for text in steps if text not in index or text not in startup]
    return {
        "missingIds": missing_ids, "missingApi": missing_api,
        "missingVoice": missing_voice, "missingSteps": missing_steps,
        "ok": not (missing_ids or missing_api or missing_voice or missing_steps),
    }


def preflight(report, groups=None):
    """五条纯静态/构建断言；任何一条失败都不应启动浏览器。"""
    registered = tuple(groups or EXPECTED_GROUPS)
    report.add("preflight 默认九组已注册", registered == tuple(EXPECTED_GROUPS) and len(set(registered)) == 9,
               groups=list(registered))

    problems = []
    probe = undefined_names("print(POST_KEYS)\nf = lambda cell: cell + 1\nprint(__file__)\n"
                            "def g():\n    global FOO\n    print(FOO)\n")
    if probe != [("FOO", 6), ("POST_KEYS", 1)]:
        problems.append(f"undefined_names 自测失败：{probe}")
    field_probe = fields_with_ok('a_fields = ("rest", "ok")\nb_fields = ["ok", "rest"]\n')
    if field_probe != [("a_fields", 1), ("b_fields", 2)]:
        problems.append(f"fields_with_ok 自测失败：{field_probe}")
    for filename in MODULE_FILES:
        path = ROOT / filename
        if not path.exists():
            problems.append(f"缺少模块 {filename}")
            continue
        text = path.read_text(encoding="utf-8")
        try:
            compile(text, str(path), "exec")
        except SyntaxError as exc:
            problems.append(f"{filename} 语法错误：{exc}")
            continue
        dangling = undefined_names(text)
        collide = fields_with_ok(text)
        problems.extend(f"{filename} 悬空名字 {name}@{line}" for name, line in dangling)
        problems.extend(f"{filename} 字段表含 ok {name}@{line}" for name, line in collide)
    report.add("preflight 无语法错误、悬空名字或字段冲突", not problems, problems=problems)

    misses = unhit_patch_targets()
    report.add("preflight 反面对照补丁锚点全部命中", not misses, misses=misses)

    # 自测必须真的造出一个缺失锚点，否则可能是预检本身漏检而误报通过。
    startup_text = source("startup.js")
    probe_anchor = "    milestones = [];"
    probe_text = startup_text.replace(probe_anchor, "", 1)
    if probe_text == startup_text:
        probe_ok = False
        probe_misses = [f"预检自测锚点本身不存在：{probe_anchor!r}"]
    else:
        probe_misses = unhit_patch_targets({"startup": probe_text})
        probe_ok = any("「重播不清里程碑」" in miss and "在 startup " in miss for miss in probe_misses)
    report.add("preflight 能发现 startup 已知锚点被删除", probe_ok, misses=probe_misses)

    try:
        script = built_script()
        conf = built_conf()
        node = subprocess.run(["/opt/homebrew/bin/node", "--check", "-"], input=script,
                              text=True, capture_output=True)
        build_ok = bool(script) and node.returncode == 0 and set(conf) == {
            "version", "host", "voiceBase", "css", "html", "layoutJs", "panelJs", "startupJs", "metas",
        }
        detail = {"bytes": len(script.encode()), "nodeStderr": node.stderr.strip(), "keys": sorted(conf)}
    except Exception as exc:
        build_ok, detail = False, {"error": str(exc)}
    report.add("preflight board.build_init_script 成功且 JavaScript 语法通过", build_ok, **detail)

    contract = dom_api_contract()
    report.add("preflight DOM/API/五步文案契约完整", contract["ok"],
               **{k: v for k, v in contract.items() if k != "ok"})


def element_pixels(page, selector, name, threshold=80):
    """截图真实元素并数亮像素；画面断言不依赖 DOM 自报。"""
    el = page.query_selector(selector)
    if not el:
        return {"ok": False, "reason": "missing", "path": None}
    path = SHOTS / f"{name}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    el.screenshot(path=str(path))
    image = np.asarray(Image.open(path).convert("RGB"))
    lum = image.mean(axis=2)
    return {"ok": bool(image.size and int((lum >= threshold).sum()) >= 12),
            "bright": int((lum >= threshold).sum()), "pixels": int(image.shape[0] * image.shape[1]),
            "path": str(path)}


def trash_path(path):
    """临时产物只移入废纸篓。"""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return
    subprocess.run(["/opt/homebrew/bin/trash", str(path)], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def temp_dir(prefix):
    SHOTS.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=SHOTS))


def frame_png(data):
    return np.asarray(Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB"))


def live_erode(mask, times=2):
    """往里收几个像素，排除半透明轮廓。"""
    m = mask.copy()
    for _ in range(times):
        n = m.copy()
        n[1:, :] &= m[:-1, :]
        n[:-1, :] &= m[1:, :]
        m[:, 1:] &= m[:, :-1]
        m[:, :-1] &= m[:, 1:]
        m = n
    return m


def live_fit(frame, start, end, mask):
    """返回画面在起点→终点连线上的位置、残差和份额偏差。"""
    f, s, e = frame[mask], start[mask], end[mask]
    d = e - s
    a = float(((f - s) * d).sum() / max(float((d * d).sum()), 1e-9))
    residual = float(np.sqrt(((f - s - a * d) ** 2).mean()))
    ss = max(float((s * s).sum()), 1e-9)
    rho = float((e * s).sum() / ss)
    share = float((f * s).sum() / ss)
    return a, residual, share - 1 - a * (rho - 1)


def screencast(page, context, *, duration_ms, every_nth=1, max_width=1440, max_height=900):
    """按合成器出帧抓屏，返回按时间戳排序的 (秒, PNG bytes)。"""
    holder = []
    cdp = context.new_cdp_session(page)

    def on_frame(event):
        holder.append((float(event["metadata"]["timestamp"]), event["data"]))
        cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})

    cdp.on("Page.screencastFrame", on_frame)
    cdp.send("Page.startScreencast", {"format": "png", "maxWidth": max_width,
                                      "maxHeight": max_height, "everyNthFrame": every_nth})
    page.wait_for_timeout(duration_ms)
    cdp.send("Page.stopScreencast")
    return sorted(holder, key=lambda item: item[0])
