"""背景板验证。任一项不通过就以非零状态退出。

用法：
    python3 verify.py                 # 全部检查
    python3 verify.py --startup       # 只跑启动动画时间线
    python3 verify.py --audio         # 只跑正式配音
    python3 verify.py [url]

要先在项目根目录起本地服务：python3 -m http.server 8765
截图落在同目录的 work/ 下，看完用 trash 清掉。

启动时间线里的过渡态（淡入淡出到一半）用事件式断言：等到页面进入那个状态就算过，
不受截图和探查耗时造成的漂移影响；离散的时刻才按页面时钟对齐。
"""

import ast
import base64
import builtins
import io
import json
import math
import re
import subprocess
import time
from functools import lru_cache
import sys
import traceback
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
SHOTS = ROOT / "work"
EVIDENCE = SHOTS / "pixels"
DEFAULT_URL = "http://127.0.0.1:8765/step-chan-v2/panel/index.html"
FILE_URL = (ROOT / "index.html").as_uri()
SIZES = [(1440, 900), (1024, 768), (390, 844)]
# 生成水印文字在拉远素材画面里的位置（放大裁图实测：x 70.4%–94.8%、y 94.5%–97.3%，这里留了余量）
MARK = (0.70, 0.94, 0.95, 0.975)
# 水印墨迹底边所在的行（占画面高度的比例，按像素行实测）。整幅画面铺满卡片时它离卡片底边 2.65%，
# 改成 cover 上下各裁掉约 1.3% 后会下移约 10px——用它判断拉远视频有没有被裁切。
MARK_BOTTOM = 0.9735
PULL_PLAY_THRESHOLD = 0.85
PHONE = (390, 844)  # 手机视口：失败路径也要在这一档上过一遍
LOOP_SEAM_RATIO = 1.5  # 循环素材末帧接回起点那一步，最多是片内平常一步的多少倍
LOOP_SEAM_REGION_RATIO = 1.5  # 分区量：人物每个分区里，接缝那一步最多是本区片内最大一步的多少倍
LOOP_REGION_MOTION = 0.3  # 分区量：片内几乎不动的格子（最大一步不到它）按它当分母，静止处的接缝跳变同样要拦
LOOP_PINGPONG_MIRROR_RATIO = 0.75  # 正反放：后半段每一帧和它镜像位置那一帧的差，最多是正放段平常一步的多少倍
LOOP_TURN_RATIO = 1.5  # 正反放：折返那一步，最多是正放段平常一步的多少倍
LOOP_MODES = ("pingpong", "cut", "blend", "range")  # 循环素材的元数据必须写明 loopMode 是其中之一
PULL_CROSSFADE_MS = 160  # 规格值：拉远卡淡入 160ms。失败退场的期望时长由它和浏览器里的真实动画起点算，不读产品暴露的数
PULL_FAILURE_REGION_MIN = 0.75  # 失败退场交叉淡化中点，人像卡与常驻角色所在区域的亮度下限（占失败前的比例）
RESIDENT_FADE_SPAN_MIN = 180

# 无关检查组连音频元素都不创建，避免预加载解码干扰既有画面/帧率断言；--audio 组与默认整套里的
# audio() 显式用 real_audio=True 走真实 Audio。控制器仍会暴露，但这组不验声音。
AUDIO_STUB = """() => {
  window.StepChanVoice = { enabled: false };
}"""

AUDIO_RECORDER = """() => {
  window.__audioInstances = [];
  window.__unhandledRejections = [];
  addEventListener('unhandledrejection', (event) => {
    const reason = event.reason;
    window.__unhandledRejections.push(String(reason && (reason.message || reason)));
  });
  const NativeAudio = window.Audio;
  window.Audio = class extends NativeAudio {
    constructor(...args) {
      super(...args);
      window.__audioInstances.push(this);
    }
  };
}"""

AUDIO_SNAPSHOT = """() => {
  const voice = window.stepVoice;
  return {
    state: window.stepStage.state,
    current: voice.current,
    lastPlayed: voice.lastPlayed,
    lastResult: voice.lastResult,
    unhandled: window.__unhandledRejections.slice(),
    audios: window.__audioInstances.map((a) => ({
      src: a.src, paused: a.paused, currentTime: a.currentTime,
      crossOrigin: a.crossOrigin, preload: a.preload,
    })),
  };
}"""

PROBE = """() => {
  const rect = (sel) => { const r = document.querySelector(sel).getBoundingClientRect();
    return { l: r.left, t: r.top, r: r.right, b: r.bottom }; };
  const de = document.documentElement;
  const gv = document.querySelector('#figureVideo');
  const meta = window.stepFigureMeta;
  // 右下角水印所在的区域（三条片子的文字实测都在画面 x 70%–95%、y 94%–97.5% 以内，这里再留余量到 99.5%）
  const f = rect('#figure');
  const mark = meta ? { l: f.l + 0.68 * (f.r - f.l), t: f.t + 0.93 * (f.b - f.t), r: f.l + 0.995 * (f.r - f.l), b: f.t + 0.995 * (f.b - f.t) } : null;
  const round = (o) => o && Object.fromEntries(Object.entries(o).map(([k, v]) => [k, Math.round(v * 10) / 10]));
  return {
    vw: innerWidth, vh: innerHeight,
    scrollW: de.scrollWidth, scrollH: de.scrollHeight,
    figure: round(f), workbench: round(rect('#workbench')), credit: round(rect('.credit')), watermark: round(mark),
    steps: document.querySelectorAll('.stair').length,
    overflowX: de.scrollWidth > innerWidth, overflowY: de.scrollHeight > innerHeight,
    figureVideo: { hidden: gv.hidden, t: gv.currentTime, paused: gv.paused, ready: gv.readyState, w: gv.videoWidth },
    stillHidden: document.querySelector('#figure img').hidden,
  };
}"""

STARTUP_PROBE = """() => {
  const $ = (sel) => document.querySelector(sel);
  const op = (sel) => Number(getComputedStyle($(sel)).opacity);
  const fv = $('#startupFaceVideo'), gv = $('#figureVideo'), pu = $('#startupPull'), pv = $('#startupPullVideo');
  const fc = $('#startupFace'), fig = $('#figure'), mk = $('#startupMark');
  const t = (v) => Math.round(v.currentTime * 1000) / 1000;
  const blur = (el) => { const m = getComputedStyle(el).filter.match(/blur\(([\d.]+)px\)/); return m ? Number(m[1]) : 0; };
  const round = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, Math.round(v * 10) / 10]));
  const rect = (el) => { const r = el.getBoundingClientRect(); return round({ l: r.left, t: r.top, r: r.right, b: r.bottom }); };
  // 画面框矩形 → 框里某个比例区域（l, t, r, b 都占画面比例）在屏幕上的位置
  const zone = (r, l, tp, rt, b) => round({ l: r.left + l * r.width, t: r.top + tp * r.height, r: r.left + rt * r.width, b: r.top + b * r.height });
  const im = window.stepStage.meta, dm = window.stepStage.displayMeta || im, pm = window.stepPullMeta;
  const ig = fig.getBoundingClientRect(), ir = window.stepStage.displayRect || ig;
  // 独立按 #figure 矩形、静态图自然尺寸和 contain 规则算内容矩形，不读取 displayedRect() 的结果。
  const still = fig.querySelector('img');
  const expectedDisplayRect = (() => {
    if (gv && !gv.hidden && gv.readyState >= 2 && window.stepStage.residentStable) {
      return { left: ig.left, top: ig.top, width: ig.width, height: ig.height };
    }
    if (still && still.naturalWidth > 0 && still.naturalHeight > 0) {
      const scale = Math.min(ig.width / still.naturalWidth, ig.height / still.naturalHeight);
      const width = still.naturalWidth * scale, height = still.naturalHeight * scale;
      return { left: ig.left + (ig.width - width) / 2, top: ig.top + (ig.height - height) / 2, width, height };
    }
    return { left: ig.left, top: ig.top, width: ig.width, height: ig.height };
  })();
  const displayRectErrorCss = Math.max(...['left', 'top', 'width', 'height']
    .map((k) => Math.abs(ir[k] - expectedDisplayRect[k])));
  const pg = pu.getBoundingClientRect(), fg = fc.getBoundingClientRect();
  // 包围盒换算到屏幕：画面框矩形 × 元数据里的包围盒比例
  const figureBox = (r, m) => round({ l: r.left + r.width * m.figure.x0 / m.frame.w, t: r.top + r.height * m.figure.y0 / m.frame.h,
    w: r.width * (m.figure.x1 - m.figure.x0) / m.frame.w, h: r.height * (m.figure.y1 - m.figure.y0) / m.frame.h });
  // 上一镜的脸（wake 视频或静态特写）和拉远首帧的脸在屏幕上的位置与大小（眼到下巴的距离）
  const src = fv.hidden ? window.stepStartup.STILL_FACE : (window.stepFaceMeta ? window.stepFaceMeta.face : null);
  const c = pm ? pm.closeup : null;
  // 常驻角色的脸在屏幕上的位置与大小，按画面框当前用的素材几何算（视频，或回落后的静态立绘）
  const mf = dm.face;
  const idleFace = mf ? round({ x: ir.left + mf.x * ir.width, y: ir.top + mf.y * ir.height, eye: mf.eyeChin * ir.height }) : null;
  return {
    starting: document.documentElement.classList.contains('is-starting'),
    startupHidden: document.querySelector('#startup').hidden,
    void: Number(op('#stageVoid')).toFixed(2),
    figure: Number(op('#figure')).toFixed(2),
    workbench: Number(op('#workbench')).toFixed(2),
    workbenchInert: $('#workbench').inert,
    workbenchChildren: [...document.querySelectorAll('#workbench .wb__head, #workbench .wb__states, #workbench .wb__log .msg, #workbench .wb__input')].map((el) => ({
      opacity: Number(getComputedStyle(el).opacity), transform: getComputedStyle(el).transform,
    })),
    face: Number(op('#startupFace')).toFixed(2),
    faceBlur: blur(fc), faceFilter: getComputedStyle(fc).filter,
    faceScale: (() => { const m = new DOMMatrixReadOnly(getComputedStyle(fc).transform); return Math.hypot(m.a, m.b); })(),
    faceOpen: Number(op('#startupFaceOpen')).toFixed(2),
    mark: { hidden: mk.hidden, opacity: Number(op('#startupMark')).toFixed(2), rect: rect(mk),
            chars: [...mk.querySelectorAll('.mark__char')].map((el) => Number(getComputedStyle(el).opacity)),
            ruleScale: (() => { const m = new DOMMatrixReadOnly(getComputedStyle(mk.querySelector('.mark__rule')).transform); return Math.hypot(m.a, m.b); })(),
            letterSpacing: getComputedStyle(mk.querySelector('.mark__word')).letterSpacing },
    welcome: Number(op('#startupWelcome')).toFixed(2),
    welcomeChars: [...document.querySelectorAll('#startupWelcome .welcome__char')].map((el) => Number(getComputedStyle(el).opacity)),
    welcomeText: { brand: $('.welcome__brand').textContent, line: $('.welcome__line').textContent },
    welcomeLetterSpacing: getComputedStyle($('#startupWelcome .welcome__char')).letterSpacing,
    markLetterSpacing: getComputedStyle($('.mark__char')).letterSpacing,
    sweep: Number(op('.welcome__sweep')),
    bridge: { hidden: document.querySelector('#startupBridge').hidden, opacity: Number(op('#startupBridge')),
              rect: rect(document.querySelector('#startupBridge')) },
    settle: { hidden: document.querySelector('#startupSettle').hidden, opacity: Number(op('#startupSettle')),
              rect: rect(document.querySelector('#startupSettle')) },
    unlit: document.querySelector('#stage').classList.contains('stage--unlit'),
    faceVideo: { hidden: fv.hidden, t: t(fv), paused: fv.paused, ended: fv.ended, ready: fv.readyState, w: fv.videoWidth, error: Boolean(fv.error) },
    figureVideo: { hidden: gv.hidden, t: t(gv), paused: gv.paused, ready: gv.readyState, w: gv.videoWidth, error: Boolean(gv.error) },
    stillHidden: fig.querySelector('img').hidden,
    pull: { hidden: pu.hidden, opacity: Number(op('#startupPull')).toFixed(2),
            blur: blur(pu), filter: getComputedStyle(pu).filter,
            fill: Number(getComputedStyle($('.startup__pull-frame'), '::before').opacity).toFixed(2),
            alignmentClamped: pu.dataset.alignmentClamped === 'true', objectFit: getComputedStyle(pv).objectFit,
            t: t(pv), paused: pv.paused, ended: pv.ended, ready: pv.readyState, w: pv.videoWidth, rate: pv.playbackRate, error: Boolean(pv.error), rect: rect(pu) },
    usePull: window.stepStartup.usePull,
    handoffStarted: window.stepStartup.handoffStarted,
    handoffAt: Math.round(window.stepStartup.handoffAt),
    finishedAt: Math.round(window.stepStartup.finishedAt),
    postShift: Math.round(window.stepStartup.postShift),
    wakeHeld: window.stepStartup.wakeHeld,
    wakeResumed: window.stepStartup.wakeResumed,
    wakeClosed: window.stepStartup.wakeClosed,
    wakeFailedMid: window.stepStartup.wakeFailedMid,
    wakeRafId: window.stepStartup.wakeRafId,
    runId: window.stepStartup.runId,
    idleFigure: figureBox(ir, dm), pullFigure: pm ? figureBox(pg, pm) : null,
    displayRect: round(ir), expectedDisplayRect: round(expectedDisplayRect),
    displayRectErrorCss: Math.round(displayRectErrorCss * 10) / 10,
    pullFeet: pm && pm.feet ? { x: pm.feet.x, y: pm.feet.y } : null,
    faces: src && c ? {
      before: round({ x: fg.left + src.x * fg.width, y: fg.top + src.y * fg.height, eye: src.eyeChin * fg.height }),
      after: round({ x: pg.left + c.x * pg.width, y: pg.top + c.y * pg.height, eye: c.eyeChin * pg.height }),
    } : null,
    idleFace: idleFace,
    // 面板当前用的素材几何，和实际显示着的静态立绘的自然尺寸（回落检查的独立依据，见 uses_still_meta）
    meta: { w: im.frame.w, h: im.frame.h, face: im.face },
    displayMeta: { w: dm.frame.w, h: dm.frame.h, face: dm.face },
    residentReady: window.stepStage.residentReady,
    residentStable: window.stepStage.residentStable,
    wakeFace: window.stepFaceMeta && window.stepFaceMeta.face,
    stillSize: { w: fig.querySelector('img').naturalWidth, h: fig.querySelector('img').naturalHeight },
    idleMark: zone(ig, 0.68, 0.93, 0.995, 0.995), pullMark: pm ? zone(pg, 0.68, 0.93, 0.995, 0.995) : null,
    skip: rect($('#startupSkip')),
    skipLabel: $('#startupSkip').getAttribute('aria-label'),
    skipInAriaHidden: Boolean($('#startupSkip').closest('[aria-hidden="true"]')),
    startupAriaHidden: $('#startup').getAttribute('aria-hidden'),
    activeElement: document.activeElement && document.activeElement.id,
    credit: rect(document.querySelector('.credit')),
    faceRect: rect(fc),
    vw: innerWidth, vh: innerHeight,
    startedAt: window.stepStartup.startedAt,
  };
}"""

REDUCED_PROBE = """() => {
  const gv = document.querySelector('#figureVideo');
  const img = document.querySelector('#figure img');
  return {
    starting: document.documentElement.classList.contains('is-starting'),
    startupHidden: document.querySelector('#startup').hidden,
    figureVideoHidden: gv.hidden,
    stillHidden: img.hidden,
    stillWidth: img.naturalWidth,
    pullHidden: document.querySelector('#startupPull').hidden,
    bridgeHidden: document.querySelector('#startupBridge').hidden,
    settleHidden: document.querySelector('#startupSettle').hidden,
    sweepDisplay: getComputedStyle(document.querySelector('.welcome__sweep')).display,
    charStyles: [...document.querySelectorAll('#startupWelcome .welcome__char')].map((el) => {
      const s = getComputedStyle(el); return { opacity: Number(s.opacity), transform: s.transform, filter: s.filter };
    }),
    mark: { opacity: Number(getComputedStyle(document.querySelector('#startupMark')).opacity),
            ruleScale: (() => { const m = new DOMMatrixReadOnly(getComputedStyle(document.querySelector('.mark__rule')).transform); return Math.hypot(m.a, m.b); })(),
            charStyles: [...document.querySelectorAll('.mark__char')].map((el) => {
              const s = getComputedStyle(el); return { opacity: Number(s.opacity), transform: s.transform, filter: s.filter };
            }) },
  };
}"""

FALLBACK_PROBE = """() => {
  const gv = document.querySelector('#figureVideo');
  const img = document.querySelector('#figure img');
  return { figureVideoHidden: gv.hidden, stillHidden: img.hidden, stillWidth: img.naturalWidth };
}"""

STATE_PROBE = """() => {
  const root = document.documentElement;
  const fig = document.getElementById('figure');
  const rect = (el) => { const r = el.getBoundingClientRect(); return { l: r.left, t: r.top, r: r.right, b: r.bottom }; };
  const round = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, Math.round(v * 10) / 10]));
  const fr = rect(fig);
  const metas = { think: window.stepThinkMeta, done: window.stepDoneMeta, error: window.stepErrorMeta };
  const clips = [...fig.querySelectorAll('.stage__clip')].map((el) => {
    const v = el.querySelector('video');
    const r = rect(el);
    const m = metas[el.dataset.state];
    const face = m && m.face ? { x: r.l + m.face.x * (r.r - r.l), y: r.t + m.face.y * (r.b - r.t), eye: m.face.eyeChin * (r.b - r.t) } : null;
    // 元数据说的画幅和时长（帧数 / 帧率），用来核对真正加载进来的片子
    const frame = m && m.frame ? { w: m.frame.w, h: m.frame.h, seconds: m.frame.frames / m.frame.fps } : null;
    return { state: el.dataset.state, hidden: el.hidden, opacity: Number(getComputedStyle(el).opacity), rect: round(r), face: face && round(face),
      frame,
      video: { paused: v.paused, loop: v.loop, t: v.currentTime, duration: v.duration, ready: v.readyState, error: Boolean(v.error),
               w: v.videoWidth, h: v.videoHeight } };
  });
  const visible = clips.filter((c) => !c.hidden && c.opacity > 0.01);
  const base = window.stepStage.meta;
  const gv = document.querySelector('#figureVideo');
  const img = fig.querySelector('img');
  return {
    state: window.stepStage.state,
    dataState: root.dataset.state,
    starting: root.classList.contains('is-starting'),
    status: document.querySelector('.wb__status-text').textContent.trim(),
    buttons: [...document.querySelectorAll('.wb__state')].map((b) => ({ state: b.dataset.state, pressed: b.getAttribute('aria-pressed') })),
    clips, visible, clipCount: clips.length,
    figure: round(fr), workbench: round(rect(document.getElementById('workbench'))),
    states: round(rect(document.querySelector('.wb__states'))),
    baseFace: base.face ? round({ x: fr.l + base.face.x * (fr.r - fr.l), y: fr.t + base.face.y * (fr.b - fr.t), eye: base.face.eyeChin * (fr.b - fr.t) }) : null,
    // 面板当前用的素材几何，和实际显示着的静态立绘的自然尺寸（回落检查的独立依据，见 uses_still_meta）
    meta: { w: base.frame.w, h: base.frame.h, face: base.face },
    stillSize: { w: img.naturalWidth, h: img.naturalHeight }, stillHidden: img.hidden,
    idleVideo: { hidden: gv.hidden, paused: gv.paused, ready: gv.readyState, w: gv.videoWidth },
    flashHidden: document.getElementById('stateFlash').hidden,
    stairPeriod: getComputedStyle(document.querySelector('.stair')).animationDuration,
    vw: innerWidth, vh: innerHeight,
  };
}"""

# 状态层替身用例的片子：留档的 56 帧旧待机片（882×1323、4.67 秒），画幅和锚点与现在的待机片相同。
# 几处替身用例按这个片长写了时刻（回跳窗口、来得很晚的完成片播多久），待机片本身换过循环之后
# 不能再拿它当替身（片长和这些写死的时刻对不上）。它只给替身用例用；真实素材的用例走页面自己的 assets/。
STANDIN_CLIP = ROOT / "assets" / "idle-v1.webm"

STATE_META_INIT = """
const base = {
  frame: { w: 882, h: 1323, fps: 12, frames: 56 },
  figure: { x0: 14, y0: 44, x1: 849, y1: 1292 },
  feet: { x: 0.4892, y: 0.9652 },
};
window.stepThinkMeta = { ...base, name: 'think', face: { x: 0.53, y: 0.19, eyeChin: 0.05 }, loop: { start: 1, end: 4 } };
window.stepDoneMeta = { ...base, name: 'done', face: { x: 0.49, y: 0.17, eyeChin: 0.045 } };
window.stepErrorMeta = { ...base, name: 'error', face: { x: 0.54, y: 0.19, eyeChin: 0.055 } };
"""

# 面部锚点的独立实测值，在这里写死，不从页面元数据取。
# wake 第 42 帧与 pull 首帧的脸部比例不同：按 1.625 缩放、三区相关峰折中后的衔接锚点。
WAKE_FACE = {"x": 0.416155, "y": 0.526227, "eyeChin": 0.320260}
WAKE_HOLD_FRAME = 42
# 静态立绘的面部锚点与包围盒（实测值），在这里独立写死，不从 panel.js 的 META 取
STILL_FACE = {"x": 0.459, "y": 0.112, "eyeChin": 0.041}
STILL_FRAME = {"w": 1076, "h": 1631}
STILL_BOX = {"x0": 12, "y0": 12, "x1": 1064, "y1": 1619}
# 常驻视频的独立实测几何；淡入切换断言不从页面元数据取期望值。
IDLE_FRAME = {"w": 882, "h": 1323}
IDLE_FACE = {"x": 0.46, "y": 0.155, "eyeChin": 0.04}


def displayed_still_rect_ok(info):
    """displayRect 必须等于探针按 #figure 与静态图自然尺寸独立算出的 contain 内容矩形。"""
    actual, expected = info["displayRect"], info["expectedDisplayRect"]
    return (info["displayRectErrorCss"] <= 0.25
            and all(near(actual[k], expected[k], 0.25) for k in ("left", "top", "width", "height")))


def expected_still_figure(info):
    """用独立内容矩形和独立静态立绘包围盒算交棒期望落点，不与产品共用 displayRect。"""
    r = info["expectedDisplayRect"]
    return {
        "l": r["left"] + r["width"] * STILL_BOX["x0"] / STILL_FRAME["w"],
        "t": r["top"] + r["height"] * STILL_BOX["y0"] / STILL_FRAME["h"],
        "w": r["width"] * (STILL_BOX["x1"] - STILL_BOX["x0"]) / STILL_FRAME["w"],
        "h": r["height"] * (STILL_BOX["y1"] - STILL_BOX["y0"]) / STILL_FRAME["h"],
    }


def uses_still_meta(info):
    """常驻视频回落静态立绘后，面板用的几何必须就是这张静态图的。

    只比「状态片的脸 == 常驻角色的脸」不够：两边都是从同一份 META 算出来的，META 没换成静态立绘的
    几何也照样相等。这里另找两个独立依据：META 的画幅等于页面上那张静态图的自然尺寸、面部锚点等于
    实测值（视频素材的画幅和锚点都和它不同）。"""
    return (info["meta"]["w"] == info["stillSize"]["w"] and info["meta"]["h"] == info["stillSize"]["h"]
            and info["meta"]["face"] == STILL_FACE)


def uses_displayed_still_meta(info):
    """常驻视频挂起、静态立绘实际占位时，交棒几何必须按静态立绘算。

    不能只看两个包围盒相等：它们可能仍同源于视频 META。这里要求 displayMeta 的画幅等于静态图自然尺寸、
    面部锚点等于独立实测值，同时静态图确实可见、常驻视频还没出画。"""
    return (info["displayMeta"]["w"] == info["stillSize"]["w"]
            and info["displayMeta"]["h"] == info["stillSize"]["h"]
            and info["displayMeta"]["face"] == STILL_FACE
            and displayed_still_rect_ok(info)
            and not info["stillHidden"]
            and (not info.get("residentStable", False)
                 or info["figureVideo"]["hidden"] or info["figureVideo"]["ready"] < 2))


class Report:
    def __init__(self):
        self.rows = []

    def add(self, check, ok, **detail):
        self.rows.append({"check": check, "ok": bool(ok), **detail})

    @property
    def failed(self):
        return [row for row in self.rows if not row["ok"]]


class Watcher:
    """收集页面的控制台错误与未捕获异常。每个新页面都要 watch() 一次，否则那页的检查是空的。"""

    def __init__(self):
        self.console = []
        self.page_errors = []

    def watch(self, page, *, real_audio=False):
        if not real_audio and "--audio" not in sys.argv:
            page.add_init_script(f"({AUDIO_STUB})()")
        page.on("console", lambda m: self.console.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: self.page_errors.append(str(e)))
        return page

    def clear(self):
        self.console.clear()
        self.page_errors.clear()

    @property
    def all(self):
        return self.console + self.page_errors


def overlaps(a, b):
    return a["l"] < b["r"] and a["r"] > b["l"] and a["t"] < b["b"] and a["b"] > b["t"]


def inside(rect, w, h):
    """矩形完整落在视口内。"""
    return rect["l"] >= -0.5 and rect["t"] >= -0.5 and rect["r"] <= w + 0.5 and rect["b"] <= h + 0.5


def near(a, b, tol):
    return abs(a - b) <= tol


def screenshot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f"{name}.png"
    page.screenshot(path=str(path))
    return path


def two_frames(page):
    page.evaluate("() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def layout(page, url, watch, report):
    for w, h in SIZES:
        page.set_viewport_size({"width": w, "height": h})
        page.goto(url + "?startup=0", wait_until="load")
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        page.wait_for_timeout(700)
        info = page.evaluate(PROBE)
        tag = f"layout {w}x{h}"
        f, wb = info["figure"], info["workbench"]
        report.add(f"{tag} 无溢出", not info["overflowX"] and not info["overflowY"])
        report.add(f"{tag} 画面框在视口内", inside(f, w, h), figure=f)
        report.add(f"{tag} 角色不压工作台", not overlaps(f, wb), workbench=wb)
        if info["watermark"]:
            mark = info["watermark"]
            report.add(f"{tag} 水印区完整在视口内", inside(mark, w, h), watermark=mark)
            report.add(f"{tag} 署名不压水印", not overlaps(mark, info["credit"]), credit=info["credit"])
        v = info["figureVideo"]
        report.add(f"{tag} 常驻视频在播", (not v["hidden"]) and (not v["paused"]) and v["ready"] >= 2 and v["w"] > 0, video=v)
        report.add(f"{tag} 静态图已让位", info["stillHidden"])
        report.add(f"{tag} 阶梯 7 级", info["steps"] == 7, steps=info["steps"])
        report.add(f"{tag} 控制台 0 错误", not watch.all, errors=list(watch.all))
        watch.clear()
        screenshot(page, f"panel-{w}x{h}")


def mask_profile(browser, url, report, tag):
    """直接量拉远卡内层这个真实元素上的蒙版：另开一页，把卡片摆成 400×600 的纯白块，截图后
    逐边量亮度剖面（0 全透明、255 不透明）。

    蒙版的合成符和渐变方向写错了不会报错，只会悄悄变成没有羽化或者碰到水印，所以按数值卡住。"""
    page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page.goto(url + "?startup=0", wait_until="load")
    page.evaluate("""() => {
      const back = document.createElement('div');
      back.style.cssText = 'position:fixed;inset:0;background:#000;z-index:9;';
      const style = document.createElement('style');
      style.textContent = '.startup__pull-frame::before{background:#fff !important;opacity:1 !important}'
        + '.startup__pull video,.startup__skip{visibility:hidden}';
      const pull = document.getElementById('startupPull');
      Object.assign(pull.style, { left: '0px', top: '0px', width: '400px', height: '600px', transform: 'none', opacity: '1' });
      document.getElementById('startup').hidden = false;
      pull.hidden = false;
      document.head.append(style);
      document.body.append(back);
    }""")
    page.wait_for_timeout(200)
    SHOTS.mkdir(parents=True, exist_ok=True)
    shot = SHOTS / f"mask-{tag}.png"
    page.screenshot(path=str(shot), clip={"x": 0, "y": 0, "width": 400, "height": 600})
    page.close()
    image = Image.open(shot).convert("L")
    px = image.load()

    def lum(fx, fy):
        return px[min(image.width - 1, int(fx * image.width)), min(image.height - 1, int(fy * image.height))]

    left = [lum(f, 0.5) for f in (0, 0.06, 0.12, 0.5)]
    top = [lum(0.5, f) for f in (0, 0.06, 0.12)]
    right = [lum(f, 0.5) for f in (0.88, 0.94, 0.97, 0.999)]
    # 底部行（水印所在的 7%）：水印右缘在 94.8%，这里要不透明到 98.5%，只有最外约 1.3% 才衰减
    right_low = [lum(f, 0.96) for f in (0.948, 0.97, 0.985, 0.995, 0.999)]
    # 水印文字实际占的那块（x 70%–95%、y 94.5%–97.3%）逐点量，最小值必须完全不透明
    mark = min(lum(fx, fy) for fx in (0.70, 0.80, 0.90, 0.948, 0.97) for fy in (0.945, 0.96, 0.972))
    report.add(f"{tag} 拉远卡蒙版：左缘与顶部 12% 宽羽化",
               left[0] <= 30 and 40 <= left[1] <= 170 and left[2] >= 245 and left[3] >= 254
               and top[0] <= 30 and 40 <= top[1] <= 170 and top[2] >= 245, left=left, top=top)
    report.add(f"{tag} 拉远卡蒙版：右缘上部 12% 宽羽化、水印所在的底部不透明到最外 1.5% 以内",
               right[0] >= 245 and 90 <= right[1] <= 170 and 40 <= right[2] <= 130 and right[3] <= 30
               and min(right_low[:3]) >= 250 and 90 <= right_low[3] <= 160 and right_low[4] <= 40,
               right=right, right_low=right_low)
    report.add(f"{tag} 拉远卡蒙版：水印区完全不透明", mark >= 250, mark=mark)


LOOP_BG = (16, 18, 28)  # 量接缝时垫在透明像素下面的底色（面板的深空黑）


def loop_composite(frames):
    """RGBA 帧合成到深色底上（隔一行一列取样），返回 int16 的 (帧数, 高, 宽, 3)。"""
    bg = np.array(LOOP_BG, np.int16)
    comp = []
    for frame in frames:
        small = frame[::2, ::2].astype(np.int16)
        alpha = small[:, :, 3:4] / 255.0
        comp.append((small[:, :, :3] * alpha + bg * (1 - alpha)).astype(np.int16))
    return np.array(comp)


def loop_seam_ratio(frames):
    """循环素材的接缝：末帧接回首帧那一步的帧差 ÷ 片内平常一步的帧差（整幅逐像素平均差）。
    交叉淡化做错时（结尾淡向开头的第几帧、而不是循环回到的那一帧），接缝是平常一步的 3–5 倍。
    只量整幅不够：局部跳变会被其余画面稀释（见 loop_seam_regions）。"""
    if len(frames) < 4:
        return None
    comp = loop_composite(frames)
    steps = np.abs(np.diff(comp, axis=0)).mean(axis=(1, 2, 3))
    seam = float(np.abs(comp[0] - comp[-1]).mean())
    middle = float(np.median(steps))
    return round(seam / middle, 2) if middle > 0 else None


def loop_seam_regions(frames, figure, rows=12, cols=8, motion=LOOP_REGION_MOTION, stride=2):
    """分区量接缝：把人物包围盒切成 rows×cols 格，每一格里接缝那一步的帧差 ÷ max(本区片内最大的一步, motion)。
    整幅平均会把局部跳变稀释掉：待机片截在和她第 0 帧姿势几乎相同的一帧时，整幅只有平常一步的 0.78 倍，
    靴子轮廓、腰间徽章、魔方花纹那几格却是本区最大一步的 1.5～2.6 倍。片内几乎不动的格子也参与（分母取 motion）：
    静止的地方在接缝处冒出一块东西，别的格子再怎么动也稀释不掉它。
    正反放的素材末帧就是第 1 帧，接缝那一步本来就是片内的第一步，这项检查在它身上按构造超不过 1，只防导出损坏；
    折返点和后半段是不是真倒放由 pingpong_structure 量。
    figure 是元数据里的人物包围盒（x0 / y0 / x1 / y1，原尺寸像素），不用透明像素的并集：水印和抠像噪声也在并集里，
    会把格子撑歪、让右下那一格被静止的水印稀释。
    只拦得住「末帧和首帧在某一块里的差超过这块片内任何一步」的接缝；首帧到第 1 帧那一步也算在本区步长里
    （首帧是原图、其余是模型渲染，这一步带着两者的轮廓偏移），和它同量级的单帧抖动拦不住。
    stride 是 loop_composite 的取样间隔。返回 (最大的比值, 超过 LOOP_SEAM_REGION_RATIO 的格数)；
    没有人物包围盒、或包围盒小得切不开格子时返回 (None, 0)，调用处按不通过处理。"""
    if len(frames) < 4 or not figure:
        return None, 0
    comp = loop_composite(frames)
    y0, y1, x0, x1 = sampled_figure_box(comp, figure, stride)
    if y1 - y0 < rows or x1 - x0 < cols:
        return None, 0
    step_map = np.abs(np.diff(comp, axis=0)).mean(axis=3)
    seam_map = np.abs(comp[0] - comp[-1]).mean(axis=2)
    worst, hot = 0.0, 0
    for r, c, ya, yb, xa, xb in figure_cells(y0, y1, x0, x1, rows, cols):
        top = float(step_map[:, ya:yb, xa:xb].mean(axis=(1, 2)).max())
        ratio = float(seam_map[ya:yb, xa:xb].mean()) / max(top, motion)
        worst = max(worst, ratio)
        hot += ratio > LOOP_SEAM_REGION_RATIO
    return round(worst, 2), hot


def figure_cells(y0, y1, x0, x1, rows, cols):
    """人物包围盒切成 rows×cols 格，按 (行, 列, 上, 下, 左, 右) 逐格给出，坐标是取样后的。"""
    return [(r, c, y0 + (y1 - y0) * r // rows, y0 + (y1 - y0) * (r + 1) // rows,
             x0 + (x1 - x0) * c // cols, x0 + (x1 - x0) * (c + 1) // cols)
            for r in range(rows) for c in range(cols)]


def sampled_figure_box(comp, figure, stride):
    """元数据里的人物包围盒（原尺寸像素）换算到取样后的坐标，越界的先收进画面。返回 (上, 下, 左, 右)。"""
    h, w = comp.shape[1], comp.shape[2]
    y0, y1 = sorted((min(h, max(0, figure["y0"] // stride)), min(h, max(0, figure["y1"] // stride))))
    x0, x1 = sorted((min(w, max(0, figure["x0"] // stride)), min(w, max(0, figure["x1"] // stride))))
    return y0, y1, x0, x1


def pingpong_structure(frames):
    """正反放的结构：序列应当是「第 0…e 帧 + 第 e−1…1 帧」，e = 帧数 ÷ 2。返回 {mirror, turn, at}——
    mirror：后半段每一帧和它镜像位置那一帧的差（取最大）÷ 正放段平常一步。同一段原片编码了两遍，正常在 0.3～0.55 倍；
    有一帧放错了就是一步以上的动作。turn：折返那一步（第 e 帧 → 第 e+1 帧）÷ 正放段平常一步，折返点选得稳它就小。
    at：折返点的帧号。正放段各步都是 0、或后半段没有帧时返回 None。
    正反放素材的接缝按构造就是原片的第一步，接缝检查（整幅、分区）在它身上只防导出损坏，折返点和倒放段由这里量。"""
    comp = loop_composite(frames)
    n = len(comp)
    at = n // 2
    steps = np.abs(np.diff(comp[:at + 1], axis=0)).mean(axis=(1, 2, 3))
    middle = float(np.median(steps)) if len(steps) else 0.0
    if middle <= 0 or n - at - 1 < 1:
        return None
    mirror = max(float(np.abs(comp[j] - comp[2 * at - j]).mean()) for j in range(at + 1, n))
    turn = float(np.abs(comp[at + 1] - comp[at]).mean())
    return {"mirror": round(mirror / middle, 2), "turn": round(turn / middle, 2), "at": at}


def loop_static_cell_drift(frames, figure, rows=12, cols=8, motion=LOOP_REGION_MOTION, stride=2, tail=24):
    """反面对照用的坏接缝：人物包围盒里一块全程不动的地方，在最后 tail 帧里渐渐多出一小块东西。
    每一步的帧差不到 motion（按格子平均），累积到末帧却是它的七倍以上——循环一回首帧就凭空消失。
    单帧的异常造不出这种对照：它会让「进入末帧」那一步同样大，分母跟着变大。这一种恰恰是「片内几乎不动的格子
    被整个跳过」时漏得掉的。整幅帧差被其余画面稀释，整幅的接缝检查放过，只有分区的检查看得出来。
    优先用素材里本来就全程透明的格子；没有就把片内最静的那一格在所有帧里清成透明（清过的副本只给这条对照用，
    不依赖素材里碰巧有空格子）。返回 (改过的帧, 那一格的 (行, 列), 这格里片内最大的一步, 是否清过)；包围盒切不开时返回 None。"""
    comp = loop_composite(frames)
    y0, y1, x0, x1 = sampled_figure_box(comp, figure, stride)
    if y1 - y0 < rows or x1 - x0 < cols:
        return None
    step_map = np.abs(np.diff(comp, axis=0)).mean(axis=3)
    chosen = None
    for r, c, ya, yb, xa, xb in figure_cells(y0, y1, x0, x1, rows, cols):
        if max(int(frame[ya * stride:yb * stride, xa * stride:xb * stride, 3].max()) for frame in frames) == 0:
            chosen = (r, c, ya, yb, xa, xb, False)
            break
    if chosen is None:
        quiet = min(figure_cells(y0, y1, x0, x1, rows, cols),
                    key=lambda cell: float(step_map[:, cell[2]:cell[3], cell[4]:cell[5]].mean(axis=(1, 2)).max()))
        chosen = quiet + (True,)
    r, c, ya, yb, xa, xb, cleared = chosen
    out = np.array(frames)
    if cleared:
        out[:, ya * stride:yb * stride, xa * stride:xb * stride] = 0
    # 小块占这一格的 1.1% 左右（随格子大小换算边长）：每一步的帧差约 0.1，累积到末帧是 2 以上
    side = max(2, int(round(((yb - ya) * (xb - xa) * 0.011) ** 0.5))) * stride
    cy, cx = (ya + yb) // 2 * stride, (xa + xb) // 2 * stride
    for t in range(tail):
        level = round(255 * (t + 1) / tail)
        out[len(out) - tail + t][cy - side // 2:cy + side // 2, cx - side // 2:cx + side // 2] = (level, level, level, 255)
    top = round(float(np.abs(np.diff(loop_composite(out), axis=0)).mean(axis=3)[:, ya:yb, xa:xb].mean(axis=(1, 2)).max()), 3)
    return out, (r, c), top, cleared


def loop_cut_at_lookalike(frames):
    """反面对照用的坏接缝：把循环截在前半段里最像首帧的一帧（截断式循环）。
    待机片的前半段里有一帧和她第 0 帧的姿势几乎相同，截在那里整幅帧差不到平常一步，局部却有跳变。"""
    comp = loop_composite(frames)
    middle = float(np.median(np.abs(np.diff(comp, axis=0)).mean(axis=(1, 2, 3))))
    dist = {k: float(np.abs(comp[k] - comp[0]).mean()) for k in range(12, len(comp) // 2 + 1)}
    k = min(dist, key=dist.get)
    return frames[:k + 1], k, round(dist[k] / middle, 2) if middle > 0 else None


def asset_watermark(report):
    """每条抠好的素材本身：帧数要和元数据一致，每一帧右下角都要带着生成水印；循环播放的素材还要量接缝。

    水印是发白的字，压在绿幕上抠完是半透明的灰、压在人物上是浅色，所以数"发白且可见"的像素；
    被抠掉时这一块只剩透明背景，占比会掉到 0。"""
    for name in ("idle", "wake", "pull", "think", "done", "error"):
        webm, meta_path = ROOT / "assets" / f"{name}.webm", ROOT / "assets" / f"{name}.json"
        missing = [str(p) for p in (webm, meta_path) if not p.exists()]
        report.add(f"{name} 素材文件齐全", not missing, missing=missing)
        if missing:
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        w, h = meta["frame"]["w"], meta["frame"]["h"]
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(webm),
             "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
            capture_output=True, check=True,
        ).stdout
        size = w * h * 4
        count = len(raw) // size
        report.add(f"{name} 素材帧数与元数据一致", count == meta["frame"]["frames"], frames=count, meta=meta["frame"]["frames"])
        shares = []
        for i in range(count):
            frame = np.frombuffer(raw, np.uint8, size, i * size).reshape(h, w, 4)
            zone = frame[int(h * MARK[1]):int(h * MARK[3]), int(w * MARK[0]):int(w * MARK[2])]
            text = (zone[:, :, 3] > 100) & (zone[:, :, :3].min(axis=2) > 80)
            shares.append(round(float(text.mean()), 3))
        report.add(f"{name} 素材每一帧都带着水印", bool(shares) and min(shares) >= 0.03,
                   min=min(shares) if shares else None, max=max(shares) if shares else None,
                   framesChecked=len(shares))
        # 循环播放的素材量接缝：idle 整条循环（面板里是 <video loop>）；think 没有 meta.loop 时也是整条循环，
        # 有就只在循环段里打转
        if name in ("idle", "think"):
            frames = np.frombuffer(raw, np.uint8, count * size, 0).reshape(count, h, w, 4)
            loop_frames = frames
            if meta.get("loop"):
                fps = meta["frame"]["fps"]
                a = min(int(round(meta["loop"]["start"] * fps)), count - 4)
                b = max(a + 4, min(int(round(meta["loop"]["end"] * fps)), count))
                loop_frames = frames[a:b]
            ratio = loop_seam_ratio(loop_frames)
            figure = meta.get("figure")
            report.add(f"{name} 循环接缝不跳（末帧接回循环起点那一步不超过平常一步的 {LOOP_SEAM_RATIO} 倍）",
                       ratio is not None and ratio <= LOOP_SEAM_RATIO, ratio=ratio)
            worst, hot = loop_seam_regions(loop_frames, figure)
            report.add(f"{name} 循环接缝分区也不跳（人物每个分区里，接缝那一步不超过 max(本区片内最大一步, "
                       f"{LOOP_REGION_MOTION}) 的 {LOOP_SEAM_REGION_RATIO} 倍）",
                       worst is not None and worst <= LOOP_SEAM_REGION_RATIO and hot == 0, worst=worst, hot=hot)

            def seam_checks_pass(frames_):
                a, (b_, c_) = loop_seam_ratio(frames_), loop_seam_regions(frames_, figure)
                return a is not None and a <= LOOP_SEAM_RATIO and b_ is not None and b_ <= LOOP_SEAM_REGION_RATIO and c_ == 0

            # 反面对照：结尾不做交叉淡化、直接把开头 6 帧接上去（接缝等于把 5 帧的动作倒回去），
            # 片内其余各步不变，只有接缝这一项能拦下它
            spliced = np.concatenate([loop_frames[:-6], loop_frames[:6]])
            bad = loop_seam_ratio(spliced)
            report.add(f"反面对照：{name} 结尾不淡化、直接接上开头的几帧，被接缝检查判下",
                       ratio is not None and ratio <= LOOP_SEAM_RATIO and bad is not None and bad > LOOP_SEAM_RATIO,
                       ratio=bad)
            # 反面对照：本来不动的地方在最后 24 帧里渐渐多出一小块。每一步的帧差不到 0.3，累积到末帧是它的十倍以上——
            # 这种格子原来被整个跳过。整幅帧差被稀释、整幅的检查放过，只有分区的检查看得出来
            drifted = loop_static_cell_drift(loop_frames, figure)
            d_whole, (d_worst, d_hot) = ((loop_seam_ratio(drifted[0]), loop_seam_regions(drifted[0], figure)) if drifted
                                         else (None, (None, 0)))
            report.add(f"反面对照：{name} 本来不动的地方渐渐多出一小块（每一步不到 {LOOP_REGION_MOTION}），"
                       f"整幅的接缝检查放过、被分区的接缝检查判下",
                       drifted is not None and d_whole is not None and d_whole <= LOOP_SEAM_RATIO
                       and d_worst is not None and d_worst > LOOP_SEAM_REGION_RATIO and d_hot >= 1
                       and drifted[2] < LOOP_REGION_MOTION,
                       whole=d_whole, worst=d_worst, hot=d_hot, cell=drifted[1] if drifted else None,
                       maxStepInCell=drifted[2] if drifted else None, cellCleared=drifted[3] if drifted else None)
            del drifted
            # 循环做法必须写明：它是「量结构」还是「量接缝」的开关，缺了它正反放的结构检查会被静默跳过
            mode = meta.get("loopMode")
            report.add(f"{name} 素材写明了循环做法（元数据 loopMode 是 {' / '.join(LOOP_MODES)} 之一）",
                       mode in LOOP_MODES, loopMode=mode)
            if mode == "pingpong":
                # 正反放量结构（接缝检查在它身上只防导出损坏）：后半段是前半段的倒放，折返那一步不比平常一步大
                st = pingpong_structure(loop_frames)
                report.add(f"{name} 正反放的结构：后半段是前半段的倒放（镜像两帧的差不超过正放段平常一步的 "
                           f"{LOOP_PINGPONG_MIRROR_RATIO} 倍），折返那一步不超过 {LOOP_TURN_RATIO} 倍",
                           st is not None and st["mirror"] <= LOOP_PINGPONG_MIRROR_RATIO and st["turn"] <= LOOP_TURN_RATIO, **(st or {}))
                # 两条反面对照：整幅和分区的接缝检查都放过，只有结构检查判得下
                at = st["at"] if st else len(loop_frames) // 2
                j = min(len(loop_frames) - 2, at + 12)
                # 两条对照各只坏一个指标，证明镜像和折返两个阈值各自有效：
                # 后半段里有一帧放错——镜像坏了，折返那一步没动；
                # 折返点两侧对称错位——两帧换成同一帧，镜像关系还在，只有折返那一步变大。
                # 「接缝检查放过」量的是被弄坏的那一份，不是原片
                broken = loop_frames.copy()
                broken[j] = loop_frames[max(0, 2 * at - j - 6)]
                bs, seams_ok = pingpong_structure(broken), seam_checks_pass(broken)
                del broken
                report.add(f"反面对照：{name} 正反放后半段里有一帧放错了，整幅和分区的接缝检查都放过、折返那一步正常，"
                           f"被镜像检查（不超过 {LOOP_PINGPONG_MIRROR_RATIO} 倍）判下",
                           seams_ok and bs is not None and bs["mirror"] > LOOP_PINGPONG_MIRROR_RATIO
                           and bs["turn"] <= LOOP_TURN_RATIO,
                           seamsPassOnBroken=seams_ok,
                           mirror=bs["mirror"] if bs else None, turn=bs["turn"] if bs else None,
                           replacedFrame=j, withFrame=max(0, 2 * at - j - 6))
                broken = loop_frames.copy()
                broken[at + 1] = broken[at - 1] = loop_frames[max(1, at - 6)]
                ts, seams_ok = pingpong_structure(broken), seam_checks_pass(broken)
                del broken
                report.add(f"反面对照：{name} 正反放折返点两侧对称错位 6 帧，整幅和分区的接缝检查都放过、镜像关系还在，"
                           f"被折返检查（不超过 {LOOP_TURN_RATIO} 倍）判下",
                           seams_ok and ts is not None and ts["turn"] > LOOP_TURN_RATIO
                           and ts["mirror"] <= LOOP_PINGPONG_MIRROR_RATIO,
                           seamsPassOnBroken=seams_ok,
                           mirror=ts["mirror"] if ts else None, turn=ts["turn"] if ts else None,
                           replacedFrames=[at - 1, at + 1], withFrame=max(1, at - 6))
                del st
            if name == "idle":
                # 反面对照：截断式循环，证明分区这一项不是陪衬。待机片前半段里有一帧和她第 0 帧的姿势几乎相同，
                # 截在那里整幅帧差不到平常一步、整幅的检查放过，靴子轮廓、腰间徽章、魔方花纹那几格却跳。
                # 思考片的前半段里没有整幅像首帧的帧（最像的一帧也有平常一步的 3 倍多），这条对照只在待机片上成立。
                cut, k, look = loop_cut_at_lookalike(loop_frames)
                cut_whole, (cut_worst, cut_hot) = loop_seam_ratio(cut), loop_seam_regions(cut, figure)
                report.add("反面对照：待机片截在最像首帧的一帧（整幅帧差不到平常一步），整幅的接缝检查放过、被分区的接缝检查判下",
                           cut_whole is not None and cut_whole <= LOOP_SEAM_RATIO
                           and cut_worst is not None and cut_worst > LOOP_SEAM_REGION_RATIO and cut_hot >= 1,
                           cutFrame=k, lookalike=look, whole=cut_whole, worst=cut_worst, hot=cut_hot)


def face_matches(info):
    face = info.get("wakeFace") or info.get("meta", {}).get("face")
    return bool(face) and all(near(face[k], WAKE_FACE[k], 0.005) for k in WAKE_FACE)


@lru_cache(maxsize=1)
def wake_frames():
    """解码 wake 全部帧，供停帧和换镜瞬间的逐帧像素比对使用。"""
    meta = json.loads((ROOT / "assets" / "wake.json").read_text(encoding="utf-8"))
    w, h = meta["frame"]["w"], meta["frame"]["h"]
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(ROOT / "assets" / "wake.webm"),
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    size = w * h * 3
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w, 3)


@lru_cache(maxsize=1)
def face_references():
    """返回静态闭眼图与 wake 全部帧的 RGB 数组。"""
    frames = wake_frames()
    closed = Image.open(ROOT / "assets" / "face-closed.webp").convert("RGB")
    closed = np.asarray(closed.resize((frames.shape[2], frames.shape[1]), Image.Resampling.LANCZOS), dtype=np.float32)
    return closed, frames


def face_card_pixels(page, info, shot_path):
    """从截图里裁出人像卡并缩放到素材画幅，返回中心 70% 脸部区域。"""
    shot = Image.open(shot_path).convert("RGB")
    scale = shot.width / info["vw"]
    r = info["faceRect"]
    box = (max(0, int(r["l"] * scale)), max(0, int(r["t"] * scale)),
           min(shot.width, int(r["r"] * scale)), min(shot.height, int(r["b"] * scale)))
    card = shot.crop(box)
    ref_h, ref_w = face_references()[1].shape[1:3]
    card = card.resize((ref_w, ref_h), Image.Resampling.LANCZOS)
    arr = np.asarray(card, dtype=np.float32)
    h, w = arr.shape[:2]
    return arr[int(h * .15):int(h * .85), int(w * .15):int(w * .85)]


def face_frame_pixel_diff(page, info, shot_path, frame_index):
    card = face_card_pixels(page, info, shot_path)
    _, frames = face_references()
    ref = frames[int(frame_index)].astype(np.float32)
    h, w = ref.shape[:2]
    ref = ref[int(h * .15):int(h * .85), int(w * .15):int(w * .85)]
    return round(float(np.abs(card - ref).mean()), 3)


def face_pixel_diffs(page, info, shot_path, frame_indices=None):
    card = face_card_pixels(page, info, shot_path)
    closed, frames = face_references()
    h, w = frames.shape[1:3]
    closed = closed[int(h * .15):int(h * .85), int(w * .15):int(w * .85)]
    indices = list(frame_indices if frame_indices is not None else range(WAKE_HOLD_FRAME, WAKE_HOLD_FRAME + 5))
    diffs = {}
    for index in indices:
        ref = frames[int(index)].astype(np.float32)
        ref = ref[int(h * .15):int(h * .85), int(w * .15):int(w * .85)]
        diffs[str(index)] = round(float(np.abs(card - ref).mean()), 3)
    return {"closed": round(float(np.abs(card - closed).mean()), 3), "frames": diffs,
            "bestFrame": min(diffs, key=diffs.get) if diffs else None,
            "best": min(diffs.values()) if diffs else None}


def card_gradient_energy(shot_path, rect, viewport_width, margin=0.18):
    """人像卡内部（避开描边和四角）的亮度梯度能量，用于证明虚焦确实改变了像素。"""
    shot = Image.open(shot_path).convert("L")
    scale = shot.width / viewport_width
    width, height = rect["r"] - rect["l"], rect["b"] - rect["t"]
    box = (max(0, int((rect["l"] + width * margin) * scale)),
           max(0, int((rect["t"] + height * margin) * scale)),
           min(shot.width, int((rect["r"] - width * margin) * scale)),
           min(shot.height, int((rect["b"] - height * margin) * scale)))
    arr = np.asarray(shot.crop(box), dtype=np.float32)
    if arr.shape[0] < 3 or arr.shape[1] < 3:
        return 0.0
    gx = np.abs(np.diff(arr, axis=1)).mean()
    gy = np.abs(np.diff(arr, axis=0)).mean()
    return round(float((gx + gy) / 2), 4)


def _valid_ncc_map(image, template):
    """用 FFT 一次算完所有平移位置的归一化相关，避免尺度搜索把 Python 循环拖慢。"""
    th, tw = template.shape
    height, width = image.shape
    corr = np.fft.irfft2(
        np.fft.rfft2(image) * np.fft.rfft2(template[::-1, ::-1], s=image.shape),
        s=image.shape,
    )[th - 1:height, tw - 1:width]
    integral = np.pad(image, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
    square = np.pad(image * image, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
    sums = integral[th:, tw:] - integral[:-th, tw:] - integral[th:, :-tw] + integral[:-th, :-tw]
    squares = square[th:, tw:] - square[:-th, tw:] - square[th:, :-tw] + square[:-th, :-tw]
    count = th * tw
    template_centered = template - template.mean()
    template_var = float(np.sum(template_centered * template_centered))
    local_var = np.maximum(0, squares - sums * sums / count)
    denom = np.sqrt(template_var * local_var)
    return np.divide(corr - template.sum() * sums / count, denom,
                     out=np.full_like(corr, -1.0), where=denom > 1e-6)


def lower_face_registration(face_path, pull_path, info):
    """独立比较两张整屏截图：嘴部区域做 0.94–1.06 的尺度 + 平移局部 NCC。"""
    face_image = Image.open(face_path).convert("L")
    pull_image = Image.open(pull_path).convert("L")
    scale = face_image.width / info["vw"]
    if scale != 1:
        size = (round(face_image.width / scale), round(face_image.height / scale))
        face_image = face_image.resize(size, Image.Resampling.LANCZOS)
        pull_image = pull_image.resize(size, Image.Resampling.LANCZOS)
    rect = info["faceRect"]
    width, height = rect["r"] - rect["l"], rect["b"] - rect["t"]
    # 只取嘴角/唇线：睁闭眼不会改变这块内容，也不受两幅画面不同的头发边缘影响。
    box = (round(rect["l"] + width * .36), round(rect["t"] + height * .68),
           round(rect["l"] + width * .56), round(rect["t"] + height * .76))
    face_roi = np.asarray(face_image.crop(box).filter(ImageFilter.GaussianBlur(1)), dtype=np.float32)
    pull = np.asarray(pull_image.filter(ImageFilter.GaussianBlur(1)), dtype=np.float32)
    x0, y0, x1, y1 = box
    th, tw = face_roi.shape
    # 平移继续用原来的较宽嘴部区域、固定尺度 1，保留既有 ≤6px 判据；尺度用更紧的唇线区域单独搜。
    wide_box = (round(rect["l"] + width * .30), round(rect["t"] + height * .64),
                round(rect["l"] + width * .62), round(rect["t"] + height * .78))
    wide_template = np.asarray(face_image.crop(wide_box).filter(ImageFilter.GaussianBlur(1)), dtype=np.float32)
    translation_scores = _valid_ncc_map(pull, wide_template)
    wx0, wy0, wx1, wy1 = wide_box
    tx0, ty0 = max(0, wx0 - 12), max(0, wy0 - 16)
    tx1 = min(translation_scores.shape[1], wx0 + 13)
    ty1 = min(translation_scores.shape[0], wy0 + 17)
    translation_window = translation_scores[ty0:ty1, tx0:tx1]
    tiy, tix = np.unravel_index(int(np.argmax(translation_window)), translation_window.shape)
    translation_score = float(translation_window[tiy, tix])
    dx, dy = float(tx0 + int(tix) - wx0), float(ty0 + int(tiy) - wy0)
    best = (-1.0, 1.0, 0.0, 0.0)
    scale_scores = []
    template = face_roi
    cx, cy = x0 + tw / 2, y0 + th / 2
    # 尺度表示“pull 相对 wake 的倍率”：把 pull 以嘴部中心缩小/放大后，再与固定大小的 wake 模板比。
    # 固定模板尺寸避免不同尺寸模板的 NCC 天然偏高，确保真正的 1.05 起手会被尺度断言抓住。
    for step in range(94, 107):
        candidate_scale = step / 100
        inverse = 1 / candidate_scale
        warped = pull_image.transform(
            pull_image.size, Image.Transform.AFFINE,
            (inverse, 0, cx - cx * inverse, 0, inverse, cy - cy * inverse),
            resample=Image.Resampling.BICUBIC,
        ).filter(ImageFilter.GaussianBlur(1))
        scores = _valid_ncc_map(np.asarray(warped, dtype=np.float32), template)
        left = max(0, x0 - 12)
        right = min(scores.shape[1], x0 + 13)
        top = max(0, y0 - 16)
        bottom = min(scores.shape[0], y0 + 17)
        if left >= right or top >= bottom:
            continue
        window = scores[top:bottom, left:right]
        iy, ix = np.unravel_index(int(np.argmax(window)), window.shape)
        score = float(window[iy, ix])
        scale_scores.append({"scale": candidate_scale, "score": round(score, 5)})
        if score > best[0]:
            best = (score, candidate_scale, 0.0, 0.0)
    scale_score, best_scale, _, _ = best
    return {"dxCss": round(float(dx), 3), "dyCss": round(float(dy), 3),
            "distanceCss": round(float(np.hypot(dx, dy)), 3), "score": round(translation_score, 5),
            "bestScale": round(float(best_scale), 3), "scaleScore": round(scale_score, 5),
            "scaleScores": scale_scores}


def alignment_ok(alignment, tolerance=6, scale_tolerance=.02):
    # 尺度搜索要真的跑完 13 档并且给出可信的相关峰，否则 bestScale 停在初值 1 会让尺度判据空过。
    if not alignment or alignment["score"] < .45 or alignment["distanceCss"] > tolerance:
        return False
    return (len(alignment.get("scaleScores", [])) == 13 and alignment["scaleScore"] >= .45
            and abs(alignment["bestScale"] - 1) <= scale_tolerance)


def capture_wake_pull_alignment(page, crossing):
    """冻结换镜起点，分别只截图 wake 与 pull，用嘴部像素独立判断是否同位。"""
    if crossing is None:
        return None
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    info = page.evaluate(STARTUP_PROBE)
    face_path = EVIDENCE / "wake-pull-start-face.png"
    pull_path = EVIDENCE / "wake-pull-start-pull.png"
    state = page.evaluate("""() => {
      const f = document.querySelector('#startupFace'), p = document.querySelector('#startupPull');
      const b = document.querySelector('#startupBridge');
      return { faceHidden: f.hidden, pullHidden: p.hidden, bridgeHidden: b.hidden };
    }""")
    try:
        page.evaluate("""() => {
          const f = document.querySelector('#startupFace'), p = document.querySelector('#startupPull');
          const b = document.querySelector('#startupBridge');
          p.hidden = true; p.style.setProperty('display', 'none', 'important');
          b.hidden = true; b.style.setProperty('display', 'none', 'important');
          f.style.setProperty('opacity', '1', 'important'); f.style.setProperty('filter', 'none', 'important');
        }""")
        page.screenshot(path=str(face_path))
        page.evaluate("""() => {
          const f = document.querySelector('#startupFace'), p = document.querySelector('#startupPull');
          f.hidden = true; f.style.setProperty('display', 'none', 'important');
          p.hidden = false; p.style.removeProperty('display');
          p.style.setProperty('opacity', '1', 'important'); p.style.setProperty('filter', 'none', 'important');
        }""")
        page.screenshot(path=str(pull_path))
    finally:
        page.evaluate("""(s) => {
          const f = document.querySelector('#startupFace'), p = document.querySelector('#startupPull');
          const b = document.querySelector('#startupBridge');
          for (const el of [f, p, b]) { el.style.removeProperty('opacity'); el.style.removeProperty('filter'); el.style.removeProperty('display'); }
          f.hidden = s.faceHidden; p.hidden = s.pullHidden; b.hidden = s.bridgeHidden;
        }""", state)
        release_pull_fade_capture(page)
    return {**lower_face_registration(face_path, pull_path, info), "face": str(face_path), "pull": str(pull_path)}


def welcome_glyph_pixels(page, shot_path):
    """显影完成后逐字裁自己的矩形数亮像素，并记录亮像素平均色。"""
    rects = page.evaluate("""() => [...document.querySelectorAll('#startupWelcome .welcome__char')].map((el) => {
      const r = el.getBoundingClientRect();
      return { text: el.textContent, l: r.left, t: r.top, r: r.right, b: r.bottom };
    })""")
    shot = Image.open(shot_path).convert("RGB")
    scale = shot.width / page.evaluate("innerWidth")
    counts, means = [], []
    for rect in rects:
        box = (max(0, int(rect["l"] * scale)), max(0, int(rect["t"] * scale)),
               min(shot.width, int(np.ceil(rect["r"] * scale))), min(shot.height, int(np.ceil(rect["b"] * scale))))
        arr = np.asarray(shot.crop(box), dtype=np.float32)
        if arr.size:
            lum = arr[:, :, 0] * 0.2126 + arr[:, :, 1] * 0.7152 + arr[:, :, 2] * 0.0722
            mask = lum > 70
            counts.append(int(mask.sum()))
            means.append([round(float(v), 1) for v in arr[mask].mean(axis=0)] if mask.any() else [0, 0, 0])
        else:
            counts.append(0)
            means.append([0, 0, 0])
    return {"counts": counts, "means": means, "rects": rects, "scale": scale}


def welcome_pixels_ok(pixels):
    counts = pixels["counts"]
    return len(counts) == 15 and min(counts) >= 16


def mark_glyph_pixels(page, shot_path):
    """开场字标逐字裁自己的矩形数亮像素；不把 opacity 当作画出来的证据。"""
    rects = page.evaluate("""() => [...document.querySelectorAll('.mark__char')].map((el) => {
      const r = el.getBoundingClientRect();
      return { text: el.textContent, l: r.left, t: r.top, r: r.right, b: r.bottom };
    })""")
    shot = Image.open(shot_path).convert("RGB")
    scale = shot.width / page.evaluate("innerWidth")
    counts = []
    for rect in rects:
        box = (max(0, int(rect["l"] * scale)), max(0, int(rect["t"] * scale)),
               min(shot.width, int(np.ceil(rect["r"] * scale))), min(shot.height, int(np.ceil(rect["b"] * scale))))
        arr = np.asarray(shot.crop(box), dtype=np.float32)
        if arr.size:
            lum = arr[:, :, 0] * 0.2126 + arr[:, :, 1] * 0.7152 + arr[:, :, 2] * 0.0722
            counts.append(int((lum > 70).sum()))
        else:
            counts.append(0)
    return {"counts": counts, "rects": rects, "scale": scale}


def mark_pixels_ok(pixels):
    counts = pixels["counts"]
    return len(counts) == 8 and min(counts) >= 16


def mark_fully_visible(info):
    mark = info["mark"]
    return (not mark["hidden"]) and float(mark["opacity"]) >= 0.98 and len(mark["chars"]) == 8 \
        and min(mark["chars"]) >= 0.99


def mark_is_hidden(info):
    mark = info["mark"]
    return mark["hidden"] or float(mark["opacity"]) < 0.02


def capture_pull_content(page, name):
    """交棒前冻住页面，拍一张真实拉远卡，再藏掉视频拍同背景；差分出人物亮像素边界。"""
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    info = page.evaluate(STARTUP_PROBE)
    page.evaluate("""() => {
      const anims = document.getAnimations();
      const states = anims.map((a) => ({ a, time: a.currentTime, state: a.playState }));
      anims.forEach((a) => a.pause());
      const v = document.querySelector('#startupPullVideo');
      const stars = document.getElementById('stars');
      window.__pullFreeze = { states, videoTime: v.currentTime, videoPaused: v.paused,
        starsVisibility: stars.style.visibility };
      stars.style.visibility = 'hidden';
    }""")
    actual = EVIDENCE / f"{name}-actual.png"
    background = EVIDENCE / f"{name}-background.png"
    try:
        page.screenshot(path=str(actual))
        page.evaluate("() => { document.querySelector('#startupPullVideo').style.visibility = 'hidden'; }")
        page.screenshot(path=str(background))
    finally:
        page.evaluate("() => { document.querySelector('#startupPullVideo').style.visibility = ''; }")
        page.evaluate("""() => {
          const f = window.__pullFreeze;
          f.states.forEach(({ a, time, state }) => {
            a.currentTime = time;
            if (state === 'running') a.play();
          });
          const v = document.querySelector('#startupPullVideo');
          v.currentTime = f.videoTime;
          if (!f.videoPaused) v.play().catch(() => {});
          document.getElementById('stars').style.visibility = f.starsVisibility;
          delete window.__pullFreeze;
        }""")
    return pull_content_bounds(info, actual, background)


def pull_content_bounds(info, actual_path, background_path):
    actual = Image.open(actual_path).convert("RGB")
    background = Image.open(background_path).convert("RGB")
    scale = actual.width / info["vw"]
    r = info["pull"]["rect"]
    box = (max(0, int(r["l"] * scale)), max(0, int(r["t"] * scale)),
           min(actual.width, int(np.ceil(r["r"] * scale))), min(actual.height, int(np.ceil(r["b"] * scale))))
    a = np.asarray(actual.crop(box), dtype=np.float32)
    b = np.asarray(background.crop(box), dtype=np.float32)
    if a.shape != b.shape or not a.size:
        return {"ok": False, "reason": "empty crop", "actual": str(actual_path), "background": str(background_path)}
    # 只保留视频确实画上去的像素；水印文字不是人物，三个边界都不让它参与（否则文字会抢到人物右侧）。
    diff = np.abs(a - b).mean(axis=2)
    mask = diff > 10
    h, w = mask.shape
    mark_top = int(h * MARK[1])
    figure = mask.copy()
    figure[mark_top:int(h * MARK[3]), int(w * MARK[0]):int(w * MARK[2])] = False
    ys, xs = np.where(figure[:max(1, mark_top), :])
    all_y, _ = np.where(figure)
    if not len(xs) or not len(all_y):
        return {"ok": False, "reason": "no character pixels", "actual": str(actual_path), "background": str(background_path)}
    measured = {"l": int(xs.min()), "r": int(xs.max()), "b": int(all_y.max())}
    target = info["pullFigure"]
    expected = {
        "l": (target["l"] - r["l"]) * scale,
        "r": (target["l"] + target["w"] - r["l"]) * scale,
        "b": (target["t"] + target["h"] - r["t"]) * scale,
    }
    errors = {k: round(abs(measured[k] - expected[k]) / scale, 2) for k in measured}
    bbox_ok = all(errors[k] <= 4 for k in errors)
    # 水印底边：在水印所在的列里找最下面的已画像素。整幅画面按 fill 铺满时它落在 MARK_BOTTOM 那一行，
    # 上下被裁切（cover）时它会整体下移约 10px；只看有没有画上像素，与亮度阈值无关。
    mark_rows = np.where(mask[mark_top:, int(w * MARK[0]):int(w * MARK[2])].any(axis=1))[0]
    mark_bottom = round((h - 1 - (int(mark_rows.max()) + mark_top)) / scale, 2) if len(mark_rows) else None
    mark_expected = round((1 - MARK_BOTTOM) * h / scale, 2)
    mark_ok = mark_bottom is not None and abs(mark_bottom - mark_expected) <= 3
    # 脚底只量锚点附近：横向 ±12% 画面宽、纵向锚点上方 12%，并显式排除右下角水印文字区。
    # 这样浅色衣摆和别处的亮像素不能冒充“人物最下方亮像素”。
    feet = info.get("pullFeet")
    feet_ok, bottom_inset = False, None
    if feet:
        x0, x1 = max(0, int((feet["x"] - 0.12) * w)), min(w, int((feet["x"] + 0.12) * w))
        y0 = max(0, int((feet["y"] - 0.12) * h))
        region = np.zeros_like(mask)
        region[y0:, x0:x1] = True
        watermark = np.zeros_like(mask)
        watermark[mark_top:int(h * MARK[3]), int(w * MARK[0]):int(w * MARK[2])] = True
        lum = a @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
        bright_y, _ = np.where((lum > 150) & mask & region & ~watermark)
        bottom_inset = round((h - 1 - int(bright_y.max())) / scale, 2) if len(bright_y) else 0
        feet_ok = bool(len(bright_y)) and bottom_inset >= 1.5
    # fill / cover 的脚底亮像素差实测只有约 3px，易受帧与阈值影响：只作辅助记录，不作通过主判据。
    ok = bbox_ok and mark_ok
    return {"ok": ok, "bboxOk": bbox_ok, "markOk": mark_ok, "feetOk": feet_ok,
            "measured": measured, "expected": {k: round(v, 2) for k, v in expected.items()},
            "errorsCssPx": errors, "toleranceCssPx": 4, "brightBottomInsetCss": bottom_inset,
            "watermarkBottomCss": mark_bottom, "watermarkBottomExpectedCss": mark_expected,
            "actual": str(actual_path), "background": str(background_path)}


def prehandoff_pull_pixels(browser, url, watch, report):
    """独立页面做交棒前像素检查，避免冻帧/截图干扰主启动时间线。"""
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
    try:
        page.goto(url, wait_until="load")
        t = page.evaluate("window.stepStartup.T")
        page.wait_for_function("(x) => performance.now() - window.stepStartup.startedAt >= x",
                               arg=t["pullOut"][0] - 150, timeout=15000)
        bounds = capture_pull_content(page, "pull-prehandoff")
        report.add("startup 交棒前人物像素包围盒误差 ≤4px 且水印底边在未被裁切的位置（像素证据；脚底亮度差仅辅助记录）",
                   bounds["ok"], bounds=bounds)
    finally:
        page.close(); watch.clear()


def welcome_char_delays(page):
    return page.evaluate("""() => (window.__startupAnimations || [])
      .filter((r) => r.inWelcome && r.isWelcomeChar && r.anim.playState !== 'idle')
      .map((r) => ({ delay: Number(r.options.delay || 0), line: r.isWelcomeLine }))""")


def welcome_stagger_ok(delays):
    if len(delays) != 15:
        return False
    brand = [x["delay"] for x in delays if not x["line"]]
    line = [x["delay"] for x in delays if x["line"]]
    return (len(brand) == 8 and len(line) == 7
            and all(abs((brand[i + 1] - brand[i]) - 55) <= 1 for i in range(7))
            and all(abs((line[i + 1] - line[i]) - 42) <= 1 for i in range(6))
            and abs(line[0] - brand[0] - 260) <= 1)


# 交棒柔光分两段量（毫秒）：动画自己的起点落在实际交棒前后多久——动画是交棒那个任务里建的，要到下一帧才起步，主线程忙时更晚，
# 这段的抖动是负载造成的；峰值落在它自己起点之后多久——缓动在时序层上，ease-in-out 走到峰值那一帧（offset 0.25）时时间过了
# 34.6%，200ms 里是 69ms，这段由关键帧和缓动决定
BRIDGE_START_AFTER_HANDOFF = (-30, 150)
BRIDGE_PEAK_AFTER_START = (60, 80)


def startup_timing(page):
    """从真实动画对象和运行标记量晚结束时的交棒、欢迎语、柔光峰值与结束时刻。柔光峰值不取产品自己报的数：从动画记录里
    找到交棒柔光那一条，取它真正的起点（起跑那一刻记下的 startTime），按它的时长、缓动和峰值那一帧的 offset 反解——
    缓动在时序层上、作用于整段进度，关键帧的 offset 是缓动之后的位置。记不到起点的（动画没起跑）返回 None。"""
    t = page.evaluate("""() => {
      const started = window.stepStartup.startedAt;
      const recs = window.__startupAnimations || [];
      const rec = recs.find((r) => r.target === 'startupBridge' && r.options && Number(r.options.duration) === 200
        && Array.isArray(r.keyframes) && r.keyframes.some((k) => Number(k.opacity) === 0.5));
      let bridge = null;
      if (rec) {
        const ops = rec.keyframes.map((k) => Number(k.opacity)).filter(Number.isFinite);
        const at = rec.keyframes.findIndex((k) => Number(k.opacity) === Math.max(...ops));
        const timing = rec.anim.effect.getTiming();
        bridge = { start: typeof rec.startedAt === 'number' ? rec.startedAt + (Number(timing.delay) || 0) - started : null,
          duration: timing.duration, easing: String(timing.easing),
          offset: typeof rec.keyframes[at].offset === 'number' ? rec.keyframes[at].offset : null, done: rec.done };
      }
      return {
        plannedHandoff: window.stepStartup.T.pullOut[0],
        handoff: window.stepStartup.handoffAt,
        welcome: window.stepStartup.welcomeAt || null,
        bridge,
        end: window.stepStartup.finishedAt - started,
        plannedEnd: window.stepStartup.T.end,
        shift: window.stepStartup.postShift,
      };
    }""")
    bridge = t.pop("bridge")
    t["bridgePeak"] = (round(glow_peak_time({"startedAt": bridge["start"], "duration": bridge["duration"],
                                             "easing": bridge["easing"], "peakOffset": bridge["offset"]}), 1)
                       if bridge and bridge["start"] is not None and isinstance(bridge["offset"], (int, float)) else None)
    t["bridge"] = bridge
    t["bridgeStart"] = bridge["start"] if bridge else None
    return t


def bridge_peak_after_handoff(t):
    """交棒柔光：动画自己的起点落在实际交棒前后 BRIDGE_START_AFTER_HANDOFF 之内，峰值落在它自己起点之后
    BRIDGE_PEAK_AFTER_START 之内（都按动画真正的起点和缓动反解，不取产品自报的数）。"""
    if not (t and t["bridgePeak"] is not None and t["handoff"] is not None and t.get("bridgeStart") is not None):
        return False
    return bool(BRIDGE_START_AFTER_HANDOFF[0] <= t["bridgeStart"] - t["handoff"] <= BRIDGE_START_AFTER_HANDOFF[1]
                and BRIDGE_PEAK_AFTER_START[0] <= t["bridgePeak"] - t["bridgeStart"] <= BRIDGE_PEAK_AFTER_START[1])


def late_pull_timing_ok(t):
    if not t or t["handoff"] is None or t["welcome"] is None or t["bridgePeak"] is None or t["end"] is None:
        return False
    lateness = t["handoff"] - t["plannedHandoff"]
    return (150 <= lateness <= 300
            and t["welcome"] >= t["handoff"] + 350
            and bridge_peak_after_handoff(t)
            and abs(t["end"] - (t["plannedEnd"] + lateness)) <= 120)


def normal_pull_timing_ok(t):
    if not t or t["handoff"] is None or t["welcome"] is None or t["bridgePeak"] is None or t["end"] is None:
        return False
    return (abs(t["handoff"] - t["plannedHandoff"]) <= 40
            and abs(t["welcome"] - (t["plannedHandoff"] + 400)) <= 80
            and bridge_peak_after_handoff(t)
            and abs(t["end"] - t["plannedEnd"]) <= 120)


def pull_play_delay_ok(samples, pull_at, threshold=PULL_PLAY_THRESHOLD):
    """起播前 currentTime 必须为 0，且首次前进时拉远卡不透明度已达到阈值。"""
    first_motion = next((i for i, x in enumerate(samples) if x.get("pullT", 0) > .001), None)
    if first_motion is None:
        return False
    preplay = [x for x in samples[:first_motion] if x["elapsed"] >= pull_at]
    return bool(preplay) and all(x["pullT"] <= .001 for x in preplay) and samples[first_motion]["pull"] >= threshold


# 反面对照的补丁目标 → 它在源码里必须出现的次数。不在这里的都要求恰好出现一次：改了产品代码之后，锚点可能
# 消失、在别处多出一个同名的、或者落到别的函数里。登记在这里的是有意把所有同名位置一起改掉的，每条写明为什么。
PATCH_EVERYWHERE = {
    # 播放倍速在三处重设（播放那一次、排定拉远时、启动入口），只改一处会被别处覆盖回去
    "pullVideo.playbackRate = RATE;": 3,
    # 起手、落点、换镜起点三处都读显示中的几何，只改一处前后会自相矛盾
    "stage.displayMeta": 3,
    # 同一组蒙版渐变在 -webkit-mask-image 和 mask-image 里各写一遍
    "linear-gradient(to right, #000 88%, transparent)": 2,
    # 常驻 ready 事件在「静态图没显示、立即切换」和「淡入完成」两条路径上各派发一次
    '        residentStable = true;\n        dispatchEvent(new CustomEvent("stepcode:meta", { detail: { meta: META, reason: "ready" } }));\n        revealActiveClip();': 2,
    # 「还没出帧的层没有东西可淡，当场藏起来」在 hideClip 和 releaseHeld 里各写一遍（同一条修法的两个入口）
    "    if (!clip.painted) { clip.layer.hidden = true; syncResidentOpacity(); return; }\n": 2,
}


def replace_required(source, old, new, label):
    """反面对照的补丁必须真的命中；静默 no-op 会让断言恒真。"""
    if old not in source:
        raise RuntimeError(f"反面对照补丁未命中：{label}")
    return source.replace(old, new)


def unhit_patch_targets():
    """静态预检反面对照的补丁目标，开跑之前一次报全（纯读文件，不起浏览器）：本脚本里每条 replace_required /
    sub_required 的目标，在它要改的那份源码里必须出现恰好 PATCH_EVERYWHERE 写的次数（没写的按 1 次）。产品代码一改，
    锚点就可能消失、在别处多出一个同名的、或者落到别的函数里——第一种中途报错，第二种会被一起改掉，第三种让反面对照
    恒真。只能静态核对直接取自源文件的那三种（js_source / css_source / panel_source）；在补丁结果上再打的链式补丁由
    replace_required 在运行时把关。"""
    sources = {"js_source": (ROOT / "startup.js").read_text(encoding="utf-8"),
               "css_source": (ROOT / "startup.css").read_text(encoding="utf-8"),
               "panel_source": (ROOT / "panel.js").read_text(encoding="utf-8"),
               "panel_css_source": (ROOT / "panel.css").read_text(encoding="utf-8")}
    misses = []
    for node in ast.walk(ast.parse((ROOT / "verify.py").read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("replace_required", "sub_required")
                and len(node.args) >= 2):
            continue
        name = getattr(node.args[0], "id", None)
        anchor = node.args[1]
        if name not in sources or not (isinstance(anchor, ast.Constant) and isinstance(anchor.value, str)):
            continue
        if node.func.id == "sub_required":
            flags = re.S if any(k.arg == "flags" and getattr(k.value, "attr", None) == "S" for k in node.keywords) else 0
            hits = len(re.findall("(?:" + anchor.value + ")", sources[name], flags))
        else:
            hits = sources[name].count(anchor.value)
        if hits == PATCH_EVERYWHERE.get(anchor.value, 1):
            continue
        label = (node.args[3].value if len(node.args) > 3 and isinstance(node.args[3], ast.Constant)
                 else anchor.value[:60])
        misses.append(f"verify.py 第 {node.lineno} 行「{label}」：目标在 {name} 里出现 {hits} 次"
                      f"（应为 {PATCH_EVERYWHERE.get(anchor.value, 1)}）{anchor.value[:70]!r}")
    return misses


def undefined_names(source):
    """静态预检：引用了、但整个文件里没有任何绑定或定义的名字。嵌套函数搬到别处的时候把相邻的一行一起删掉、
    留下一个悬空的引用，整套要跑到那一组才以 NameError 中断——开跑前先查一遍。只认「哪里都没绑定过」的：
    作用域错位（内层用了只在另一个函数里绑定的名字）这里不查，靠每一组都能单独跑来兜（python3 verify.py --late 等）。
    返回 [(名字, 第一处引用的行号)]；__file__ 是解释器给的，不算。"""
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
    return sorted((n, ln) for n, ln in loads.items() if n not in bound)


def fields_with_ok(source):
    """静态预检：report.add(名字, ok, **{k: v[k] for k in 字段表}) 里展开的字段表不能含 "ok"——和第二个参数撞名，
    整组会以 TypeError 崩在这一行、后面的行全没了。只认赋给 *_fields 的元组 / 列表字面量。返回 [(名字, 行号)]。"""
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


def sub_required(source, pattern, repl, label, flags=0):
    result, count = re.subn(pattern, repl, source, flags=flags)
    if count == 0:
        raise RuntimeError(f"反面对照补丁未命中：{label}")
    return result


def run_late_pull(browser, url, watch, js_source):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=js_source))
    page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=25000, polling="raf")
        timing = startup_timing(page)
        errors = list(watch.all)
        return timing, errors
    finally:
        context.close()
        watch.clear()


def run_resident_fade_samples(browser, url, watch, panel_js=None):
    """常驻视频晚到：早跳过后放行，记录 240ms 淡入的计算样式与静态图让位时机。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    if panel_js is not None:
        page.route("**/panel.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=panel_js))
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=8000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        before = page.evaluate(STARTUP_PROBE)
        page.evaluate("""() => {
          window.__residentSamples = { samples: [], done: false };
          const tick = () => {
            const v = document.querySelector('#figureVideo'), img = document.querySelector('#figure img');
            const opacity = Number(getComputedStyle(v).opacity);
            const fade = v.getAnimations().find((a) => Number(a.effect.getTiming().duration) === 240);
            window.__residentSamples.samples.push({ t: Math.round(performance.now()), opacity,
              animTime: fade ? Number(fade.currentTime) : null,
              stillHidden: img.hidden, videoHidden: v.hidden, paused: v.paused,
              figureOpacity: Number(getComputedStyle(document.querySelector('#figure')).opacity) });
            if (img.hidden && opacity >= .99 && !v.paused) { window.__residentSamples.done = true; return; }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        page.wait_for_function("() => window.__residentSamples.done", timeout=8000, polling="raf")
        after = page.evaluate(STARTUP_PROBE)
        return {"before": before, "after": after, "samples": page.evaluate("window.__residentSamples.samples"),
                "errors": list(watch.all)}
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()


def opacity_crossing_time(samples, threshold):
    """在真实动画时钟上插值 0.1/0.9 交点，避免 rAF 采样点恰好落在阈值两侧时低估跨度。"""
    for before, after in zip(samples, samples[1:]):
        if before["animTime"] is None or after["animTime"] is None:
            continue
        if before["opacity"] < threshold <= after["opacity"]:
            ratio = (threshold - before["opacity"]) / (after["opacity"] - before["opacity"])
            return before["animTime"] + ratio * (after["animTime"] - before["animTime"])
    return None


def resident_fade_pixel_check(browser, url, watch, panel_js=None, tag="resident"):
    """把常驻淡入动画拨到五个时刻，量真实头顶位置与中点像素差异。"""
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    if panel_js is not None:
        page.route("**/panel.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=panel_js))
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=8000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        arm_resident_fade(page)
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        fade = read_resident_fade(page)
        if fade is None:
            return {"ok": False, "reason": "no resident fade animation"}
        page.evaluate("""() => {
          document.querySelector('#figureVideo').pause();
          window.__residentPixelAnims = document.getAnimations().filter((a) => {
            const target = a.effect && a.effect.target;
            const name = target && (target.id || (target.getAttribute('src') || '').split('/').pop());
            return ['figureVideo', 'character.webp'].includes(name) && Number(a.effect.getTiming().duration) === 240;
          });
          window.__residentPixelAnims.forEach((a) => a.pause());
          document.getElementById('stars').style.visibility = 'hidden';
        }""")
        rect = page.evaluate("""() => { const r = document.querySelector('#figure').getBoundingClientRect();
          return { l:r.left, t:r.top, r:r.right, b:r.bottom }; }""")
        paths = []
        for ms in (0, 60, 120, 180, 240):
            page.evaluate("""(t) => {
              window.__residentPixelAnims.forEach((a) => { a.pause(); a.currentTime = t; });
            }""", ms)
            two_frames(page)
            path = EVIDENCE / f"{tag}-{ms}ms.png"
            page.screenshot(path=str(path))
            paths.append(path)
        scale = Image.open(paths[0]).width / 1440
        box = (int(rect["l"] * scale), int(rect["t"] * scale),
               int(rect["r"] * scale), int(rect["b"] * scale))
        arrays = [np.asarray(Image.open(p).convert("RGB").crop(box), dtype=np.float32) for p in paths]
        head_arrays = [arr[:220] for arr in arrays]
        adjacent = [float(np.abs(b - a).mean()) for a, b in zip(head_arrays, head_arrays[1:])]
        median = float(np.median(adjacent)) if adjacent else 0
        max_ratio = max(adjacent) / median if median else 999
        mid_still = float(np.abs(arrays[2] - arrays[0]).mean())
        mid_video = float(np.abs(arrays[2] - arrays[4]).mean())
        # 真正逐帧切换会留下“相邻差分全为 0、只有一次骤变”的形状；连续淡化则四段头部差分都非零且接近。
        ok = (bool(adjacent) and min(adjacent) >= 1 and max_ratio <= 1.8
              and mid_still > 1.5 and mid_video > 1.5)
        return {"ok": ok, "fade": fade, "adjacentHeadDiffs": [round(x, 3) for x in adjacent],
                "maxAdjacentRatio": round(max_ratio, 3),
                "midStillDiff": round(mid_still, 3), "midVideoDiff": round(mid_video, 3),
                "paths": list(map(str, paths))}
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()


def expected_still_content_rect(figure_rect, still_size):
    """按 #figure 矩形与静态图自然尺寸独立计算 contain 内容矩形。"""
    frame_width = figure_rect["r"] - figure_rect["l"]
    frame_height = figure_rect["b"] - figure_rect["t"]
    scale = min(frame_width / still_size["w"], frame_height / still_size["h"])
    width, height = still_size["w"] * scale, still_size["h"] * scale
    return {"left": figure_rect["l"] + (frame_width - width) / 2,
            "top": figure_rect["t"] + (frame_height - height) / 2,
            "width": width, "height": height}


def run_resident_think_during_fade(browser, url, watch, panel_js=None):
    """idle 挂起时进入 think，放行后 240ms 淡入期间状态片与几何都必须继续按静态立绘。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    if panel_js is not None:
        page.route("**/panel.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=panel_js))
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    try:
        page.goto(url + "?startup=0", wait_until="domcontentloaded")
        page.wait_for_function("""() => {
          const img = document.querySelector('#figure img'), clip = document.querySelector('.stage__clip[data-state=think] video');
          return window.stepStage && img.naturalWidth > 0 && clip && clip.readyState >= 2;
        }""", timeout=8000)
        page.evaluate("window.stepStage.setState('think')")
        before = page.evaluate(STATE_PROBE)
        page.evaluate("""() => {
          const rec = window.__residentThink = { samples: [], events: [], done: false, releaseAt: 0, settledFrames: 0 };
          addEventListener('stepcode:meta', (event) => {
            if (!event.detail || event.detail.reason !== 'ready') return;
            const v = document.querySelector('#figureVideo'), img = document.querySelector('#figure img');
            const clip = document.querySelector('.stage__clip[data-state=think]');
            rec.events.push({ at: performance.now(), sinceRelease: performance.now() - rec.releaseAt,
              stable: window.stepStage.residentStable, opacity: Number(getComputedStyle(v).opacity),
              stillHidden: img.hidden, clipHidden: clip.hidden,
              displayMeta: { w: window.stepStage.displayMeta.frame.w, h: window.stepStage.displayMeta.frame.h,
                face: window.stepStage.displayMeta.face } });
          });
          const tick = () => {
            const v = document.querySelector('#figureVideo'), img = document.querySelector('#figure img');
            const clip = document.querySelector('.stage__clip[data-state=think]');
            const fr = document.querySelector('#figure').getBoundingClientRect();
            const dm = window.stepStage.displayMeta;
            rec.samples.push({ t: performance.now(), videoHidden: v.hidden, opacity: Number(getComputedStyle(v).opacity),
              stillHidden: img.hidden, stable: window.stepStage.residentStable,
              clipHidden: clip.hidden, clipOpacity: Number(getComputedStyle(clip).opacity),
              displayMeta: { w: dm.frame.w, h: dm.frame.h, face: dm.face },
              displayRect: window.stepStage.displayRect,
              figureRect: { l: fr.left, t: fr.top, r: fr.right, b: fr.bottom },
              stillSize: { w: img.naturalWidth, h: img.naturalHeight } });
            const anims = clip.getAnimations();
            const settled = img.hidden && !clip.hidden && (Number(getComputedStyle(clip).opacity) >= .9999
              || (anims.length > 0 && anims[anims.length - 1].playState === 'finished'));
            if (settled) {
              rec.settledFrames += 1;
              if (rec.settledFrames >= 2) { rec.done = true; return; }
            } else rec.settledFrames = 0;
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        page.evaluate("window.__residentThink.releaseAt = performance.now()")
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        try:
            page.wait_for_function("() => window.__residentThink.done", timeout=8000, polling="raf")
        except PWTimeout:
            return {"before": before, "after": page.evaluate(STATE_PROBE),
                    **page.evaluate("window.__residentThink"), "timeout": True, "errors": list(watch.all)}
        after = page.evaluate(STATE_PROBE)
        return {"before": before, "after": after, **page.evaluate("window.__residentThink"),
                "errors": list(watch.all)}
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()


def resident_sample_uses_still(sample):
    expected = expected_still_content_rect(sample["figureRect"], sample["stillSize"])
    return (not sample["stable"] and sample["clipHidden"]
            and sample["displayMeta"]["w"] == STILL_FRAME["w"] and sample["displayMeta"]["h"] == STILL_FRAME["h"]
            and sample["displayMeta"]["face"] == STILL_FACE
            and all(near(sample["displayRect"][k], expected[k], .25) for k in expected))


def resident_think_fade_ok(rec):
    if not rec or rec.get("timeout") or rec["before"]["state"] != "think" or rec["before"]["visible"] or not rec["samples"]:
        return False
    fading = [s for s in rec["samples"] if not s["videoHidden"] and not s["stable"]]
    if not fading or len(rec["events"]) != 1:
        return False
    if not all(resident_sample_uses_still(sample) for sample in fading):
        return False
    event = rec["events"][0]
    last = rec["samples"][-1]
    if (not event["stable"] or event["opacity"] < .99 or not event["stillHidden"]
        or event["displayMeta"]["w"] != IDLE_FRAME["w"] or event["displayMeta"]["h"] != IDLE_FRAME["h"]
        or event["displayMeta"]["face"] != IDLE_FACE):
        return False
    if (not last["stable"] or last["displayMeta"]["w"] != IDLE_FRAME["w"] or last["displayMeta"]["h"] != IDLE_FRAME["h"]
        or last["displayMeta"]["face"] != IDLE_FACE or last["opacity"] > .01):
        return False
    # displayRect 的键是 left/top/width/height，figureRect 是 l/t/r/b；单独换算避免同名误比。
    expected_video_rect = {"left": last["figureRect"]["l"], "top": last["figureRect"]["t"],
                           "width": last["figureRect"]["r"] - last["figureRect"]["l"],
                           "height": last["figureRect"]["b"] - last["figureRect"]["t"]}
    if any(not near(last["displayRect"][k], expected_video_rect[k], .25) for k in expected_video_rect):
        return False
    if not rec["after"]["visible"]:
        return False
    clip = rec["after"]["visible"][0]
    face, base = clip["face"], rec["after"]["baseFace"]
    return (clip["state"] == "think" and near(face["x"], base["x"], 2) and near(face["y"], base["y"], 2)
            and .98 < face["eye"] / base["eye"] < 1.02 and not rec["errors"])


def run_resident_ready_during_shrink(browser, url, watch, panel_js=None, wait_ready=True):
    """假拉远进行中放行常驻视频：ready 事件要重规划到视频几何，且当前卡片不能跳。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    if panel_js is not None:
        page.route("**/panel.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=panel_js))
    page.route("**/assets/pull.webm", lambda route: route.abort())
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= window.stepStartup.T.pullAt + 500",
                               timeout=15000)
        before = page.evaluate("""() => { const r = document.querySelector('#startupFace').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height, usePull:window.stepStartup.usePull }; }""")
        page.evaluate("""() => {
          window.__readyMeta = null;
          const rect = () => { const r = document.querySelector('#startupFace').getBoundingClientRect();
            return { l:r.left, t:r.top, w:r.width, h:r.height }; };
          const nativeDispatch = window.dispatchEvent;
          window.dispatchEvent = function (event) {
            if (event.type === 'stepcode:meta' && event.detail && event.detail.reason === 'ready') {
              const before = rect();
              const result = nativeDispatch.call(this, event);
              window.__readyMeta = { reason:'ready', at:performance.now(), before, after:rect() };
              return result;
            }
            return nativeDispatch.call(this, event);
          };
        }""")
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        if wait_ready:
            page.wait_for_function("() => Boolean(window.__readyMeta)", timeout=8000, polling="raf")
        else:
            page.wait_for_function("""() => {
              const v = document.querySelector('#figureVideo'), img = document.querySelector('#figure img');
              return !v.hidden && v.readyState >= 2 && img.hidden && Number(getComputedStyle(v).opacity) >= .99;
            }""", timeout=8000, polling="raf")
            page.wait_for_timeout(80)
        two_frames(page)
        after = page.evaluate("""() => { const r = document.querySelector('#startupFace').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height }; }""")
        page.evaluate("""() => {
          const props = (a) => { const k = a.effect.getKeyframes()[0] || {};
            return Object.keys(k).filter((p) => !['easing','offset','computedOffset','composite'].includes(p)).join(); };
          const anim = document.getAnimations().find((a) => a.effect.target && a.effect.target.id === 'startupFace'
            && props(a) === 'transform' && a.playState === 'running');
          if (anim) { anim.pause(); anim.currentTime = anim.effect.getTiming().delay + anim.effect.getTiming().duration; }
        }""")
        two_frames(page)
        info = page.evaluate(STARTUP_PROBE)
        return {"before": before, "after": after, "info": info, "ready": page.evaluate("window.__readyMeta")}
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()


def run_resident_ready_during_handoff(browser, url, watch, js_source, release_js=None, init_js=None):
    """真拉远交棒之后、拉远卡还在淡出的那一段里常驻视频才就绪：META 换成视频几何（派发 reason 为 ready 的 stepcode:meta）。
    记下派发前后拉远卡的矩形和当时的不透明度、监听之后卡上新建的 transform 动画的时序，再逐帧记到拉远卡藏起来为止：
    派发那一刻卡片离新布局盒多远；之后每一帧它的屏幕矩形、自己的布局盒、离布局盒的差、不透明度、那条动画此刻的 currentTime。
    js_source 是 startup.js 的全文。release_js 为空时 idle 的请求压到交棒开始才放行（配把交棒淡出拉长过的脚本，ready 稳稳落在这一段里）；
    给了 release_js（页面里的谓词，为真时放行）就由它定放行时刻——真实的 160ms 窗口靠它把 ready 控进淡出期间。
    init_js 是额外交给页面初始化的脚本（反面对照用）。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=js_source))
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    if init_js:
        page.add_init_script(f"({init_js})()")
    try:
        page.goto(url, wait_until="domcontentloaded")
        if release_js is None:
            page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=20000, polling="raf")
        page.evaluate("""() => {
          window.__readyMeta = null;
          window.__cardAfter = [];
          window.__idleLoadedAt = null;
          const card = document.querySelector('#startupPull');
          const rect = (el) => { const r = el.getBoundingClientRect(); return { l: r.left, t: r.top, w: r.width, h: r.height }; };
          const nativeDispatch = window.dispatchEvent;
          window.dispatchEvent = function (event) {
            if (event.type === 'stepcode:meta' && event.detail && event.detail.reason === 'ready' && !window.__readyMeta) {
              const before = rect(card), opacity = Number(getComputedStyle(card).opacity);
              const result = nativeDispatch.call(this, event);
              // 监听若让拉远卡挪向新落点，卡上会多出一条 transform 动画（从当前屏幕位置到自己的布局盒）：同步记下它的时序，
              // 之后每一帧按它算该在的位置。交棒时原先的移动动画已经取消，这里只剩这一条
              const moves = card.getAnimations().filter((a) => a.effect.getKeyframes().some((k) => k.transform !== undefined));
              const move = moves.length ? moves[moves.length - 1] : null;
              let retarget = null;
              if (move) {
                const timing = move.effect.getTiming(), kfs = move.effect.getKeyframes();
                retarget = { duration: timing.duration, delay: timing.delay, easing: String(timing.easing), rate: move.playbackRate,
                  from: kfs[0].transform, to: kfs[kfs.length - 1].transform };
              }
              // 派发那一刻（同步）新布局盒在哪、卡片离它多远：长帧会让第一个采样到来时动画已经走出去一截，不拿它当「一开始的差」
              const base0 = card.offsetParent ? card.offsetParent.getBoundingClientRect() : { left: 0, top: 0 };
              const home0 = { l: base0.left + card.offsetLeft, t: base0.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight };
              const away = (a, b) => Math.max(Math.abs(a.l - b.l), Math.abs(a.t - b.t), Math.abs(a.w - b.w), Math.abs(a.h - b.h));
              window.__readyMeta = { at: performance.now() - window.stepStartup.startedAt, opacity, before, after: rect(card),
                hidden: card.hidden, handoffAt: window.stepStartup.handoffAt, retarget, gap0: away(before, home0) };
              const sample = () => {
                if (card.hidden) return;
                const base = card.offsetParent ? card.offsetParent.getBoundingClientRect() : { left: 0, top: 0 };
                const home = { l: base.left + card.offsetLeft, t: base.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight };
                const q = rect(card);
                window.__cardAfter.push({ t: Math.round(performance.now() - window.stepStartup.startedAt),
                  opacity: Number(getComputedStyle(card).opacity), rect: q, home,
                  gap: Math.max(Math.abs(q.l - home.l), Math.abs(q.t - home.t), Math.abs(q.w - home.w), Math.abs(q.h - home.h)),
                  ct: move ? move.currentTime : null, state: move ? move.playState : null });
                requestAnimationFrame(sample);
              };
              requestAnimationFrame(sample);
              return result;
            }
            return nativeDispatch.call(this, event);
          };
          // 请求被拦着，这个监听一定赶在 loadeddata 之前挂上；挂在 panel.js 那个之后，量到的是它起播淡入的时刻
          document.querySelector('#figureVideo').addEventListener("loadeddata", () => { window.__idleLoadedAt = performance.now(); });
        }""")
        if release_js is not None:
            page.wait_for_function(release_js, timeout=20000, polling="raf")
        released_at = page.evaluate("performance.now()")
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        page.wait_for_function("() => Boolean(window.__readyMeta)", timeout=8000, polling="raf")
        page.wait_for_function("() => document.querySelector('#startupPull').hidden", timeout=5000, polling="raf")
        samples = page.evaluate("window.__cardAfter")
        page.wait_for_function("() => !window.stepStartup.running && window.stepStartup.finishedAt", timeout=30000, polling=500)
        info = page.evaluate("""() => ({ usePull: window.stepStartup.usePull, pullHidden: document.querySelector('#startupPull').hidden,
          videoPaused: document.querySelector('#figureVideo').paused })""")
        info["errors"] = list(watch.all)
        clock = page.evaluate("""() => ({ startedAt: window.stepStartup.startedAt, handoffAt: window.stepStartup.handoffAt,
          idleLoadedAt: window.__idleLoadedAt })""")
        ready = page.evaluate("window.__readyMeta")
        # 放行、首帧可显示、派发 ready 各在交棒前后多少毫秒（相对交棒那一刻；交棒时刻取跑完之后的读数，ready 早于交棒时也算得对）
        hand = clock["startedAt"] + clock["handoffAt"]
        timing = dict(released=round(released_at - hand, 1),
                      loaded=None if clock["idleLoadedAt"] is None else round(clock["idleLoadedAt"] - hand, 1),
                      ready=None if not ready else round(clock["startedAt"] + ready["at"] - hand, 1))
        return {"ready": ready, "samples": samples, "info": info, "timing": timing}
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()


# 交叉淡化中点的取样条件；outgoing 是正在退场的那一层（先撤拉远卡的那条路看人像卡，其余看拉远卡）
MIDPOINT_JS = """(outgoing) => {
  const p = document.querySelector('#startupPull'), out = document.getElementById(outgoing);
  const op = (el) => Number(getComputedStyle(el).opacity);
  const o = op(document.querySelector('#figure'));
  const late = performance.now() - window.stepStartup.startedAt >= window.__earlyPullFailure.errorAt + 100;
  return (op(out) >= .3 && op(out) <= .6 && (out !== p || !p.hidden))
      || (late && o >= .3 && o <= .7 && (p.hidden || op(p) <= .05));
}"""

# 每个定时器回调返回之后调用 window.__afterPullStart（只有「淡入还没起跑就失败」的用例会定义它）
AFTER_TIMER_HOOK = """() => {
  const original = window.setTimeout;
  window.setTimeout = function (fn, ms, ...rest) {
    if (typeof fn !== 'function') return original.call(window, fn, ms, ...rest);
    return original.call(window, (...args) => {
      fn.apply(window, args);
      if (typeof window.__afterPullStart === 'function') window.__afterPullStart();
    }, ms, ...rest);
  };
}"""


def run_early_pull_failure(browser, url, watch, js_source=None, bridge=False, failure_offset=40,
                           pixels=False, tag="early-pull-failure", failure_when=None, size=(1440, 900)):
    """拉远失败：逐帧记录 face/pull/figure，并按需留存失败前、退场中点、稳态像素。

    failure_when="face-mid"：不按固定时刻。人像卡淡出只有 60ms，逐帧去追中点会漏，所以等它排上并起跑后，
    把同一时刻建的整组换镜动画拨到淡出中点，同一个任务里注入失败。
    failure_when="pending"：排定拉远的定时器回调一返回就注入，赶在下一帧之前——淡入动画还没起跑。
    failure_when="fading"：等拉远卡的淡入确实起跑、它自己的时钟走到 failure_offset 毫秒时再注入——不按墙钟，
    拉远卡一显示常有四五十毫秒的长帧，按墙钟数到 40ms 时淡入可能还没起跑。
    """
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
    if js_source is not None:
        page.route("**/startup.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=js_source))
    failure_trigger = """([observeBridge, offset, failureWhen]) => {
      const record = () => {
        const p = document.querySelector('#startupPull'), f = document.querySelector('#startupFace');
        const fig = document.querySelector('#figure'), wake = document.querySelector('#startupFaceVideo');
        const blur = (el) => { const m = getComputedStyle(el).filter.match(/blur\(([\d.]+)px\)/); return m ? Number(m[1]) : 0; };
        const op = (el) => Number(getComputedStyle(el).opacity);
        const rect = (el) => { const r = el.getBoundingClientRect(); return { l: r.left, t: r.top, w: r.width, h: r.height }; };
        window.__earlyPullFailure = { samples: [], done: false,
          errorAt: performance.now() - window.stepStartup.startedAt,
          hiddenAt: null, pullAt: window.stepStartup.T.pullAt, crossfade: window.stepStartup.CROSSFADE,
          // 淡入动画的真实起点：趁产品还没取消它，直接从浏览器里读 Animation.startTime 和时长
          fadeClock: (() => {
            const fade = document.getAnimations().find((a) => a.effect && a.effect.target === p
              && a.effect.getKeyframes().length === 2 && Number(a.effect.getKeyframes()[0].opacity) === 0
              && Number(a.effect.getKeyframes()[1].opacity) === 1);
            return fade ? { startTime: fade.startTime == null ? null : fade.startTime - window.stepStartup.startedAt,
              duration: fade.effect.getTiming().duration, currentTime: fade.currentTime } : null;
          })(),
          before: { hidden: p.hidden, opacity: op(p), faceOpacity: op(f), figureOpacity: op(fig), faceBlur: blur(f),
            pullRect: rect(p), figureRect: rect(fig),
            // 不带变换的布局盒 = 落位；半路的卡片离它多远、有没有在往它收，都拿它量
            pullBox: { l: p.offsetLeft, t: p.offsetTop, w: p.offsetWidth, h: p.offsetHeight },
            // 人像卡的虚焦峰值（和产品 defocusPeak() 同一个算式，产品改了系数这里会报出来）；重叠期模糊的下限按它的六成算
            defocusPeak: f.offsetWidth * 0.031,
            wakeT: wake.currentTime, wakePaused: wake.paused, wakeError: Boolean(wake.error) } };
        const hiddenObserver = new MutationObserver(() => {
          const rec = window.__earlyPullFailure;
          if (p.hidden && rec.hiddenAt === null) rec.hiddenAt = performance.now() - window.stepStartup.startedAt;
        });
        hiddenObserver.observe(p, { attributes: true, attributeFilter: ['hidden'] });
        document.querySelector('#startupPullVideo').dispatchEvent(new Event('error'));
        // 注入失败的那个任务里卡片就已经藏起来：渲染只发生在任务之间，没有哪一帧能把它画出来
        window.__earlyPullFailure.hiddenSync = p.hidden;
        // 注入失败的那个任务里（下一帧之前）拉远卡的位置：产品在这一刻有没有让它跳位，以这个读数为准
        window.__earlyPullFailure.afterRect = p.hidden ? null : rect(p);
        const end = observeBridge ? window.stepStartup.T.pullOut[0] + 500 : window.__earlyPullFailure.errorAt + 850;
        // 采样时刻取这一帧的时间戳：样式里动画走到哪一刻就是按它算的（和文档时间线同源）。
        // 用回调里的 performance.now() 会把回调本身的延迟混进来，主线程一忙就是十几毫秒。
        const tick = (frameTime) => {
          const rec = window.__earlyPullFailure, b = document.querySelector('#startupBridge');
          const now = frameTime - window.stepStartup.startedAt;
          if (p.hidden && rec.hiddenAt === null) rec.hiddenAt = now;
          rec.samples.push({ t: Math.round(now), tu: now, hidden: p.hidden,
            opacity: op(p), faceOpacity: op(f), figureOpacity: op(fig), faceBlur: blur(f), pullBlur: blur(p),
            pullRect: rect(p),
            wakeT: wake.currentTime, wakePaused: wake.paused, wakeError: Boolean(wake.error),
            bridgeHidden: b.hidden, bridgeOpacity: op(b) });
          if (now >= end) { rec.done = true; return; }
          requestAnimationFrame(tick);
        };
        requestAnimationFrame(tick);
      };
      if (failureWhen === 'pending') {
        // 整段触发器由 init script 在页面脚本之前装上：加载再慢，也一定早于排定拉远的那个定时器。
        // 淡入动画刚建、startTime 还没解析（currentTime 为 0）时注入，赶在下一帧之前；
        // AFTER_TIMER_HOOK 在每个定时器回调之后调用它。
        window.__afterPullStart = () => {
          const p = document.querySelector('#startupPull');
          if (!p || p.hidden) return;
          window.__afterPullStart = null;
          record();
        };
        return;
      }
      const fire = () => {
        const now = performance.now() - window.stepStartup.startedAt;
        const p = document.querySelector('#startupPull'), f = document.querySelector('#startupFace');
        const fig = document.querySelector('#figure');
        const frames = (a) => { try { return a.effect.getKeyframes(); } catch (e) { return []; } };
        if (failureWhen === 'handover') {
          // 交棒途中：常驻角色按计划淡入（160ms）进行到一半时失败。等那条淡入进入活动段，把它拨到中点、
          // 同一个任务里注入；迟迟等不到就在交棒时刻之后兜底触发，由「落在淡入中点」那条断言报出来
          const fadeIn = document.getAnimations().find((a) => a.effect && a.effect.target === fig
            && frames(a).length === 2 && Number(frames(a)[0].opacity) === 0 && Number(frames(a)[1].opacity) === 1);
          if (!fadeIn || fadeIn.startTime == null || !(fadeIn.currentTime >= fadeIn.effect.getTiming().delay)) {
            if (now < window.stepStartup.T.pullOut[0] + 500) { requestAnimationFrame(fire); return; }
          } else {
            fadeIn.currentTime = fadeIn.effect.getTiming().delay + fadeIn.effect.getTiming().duration / 2;
          }
        } else if (failureWhen === 'handover-late') {
          // 交棒的淡出已经在跑：常驻角色的淡入拨到 3/4、拉远卡的交棒淡出（1→0，160ms）拨到 1/4，同一个任务里注入。
          // 这时叠在拉远卡不透明度最上面的是后建的交棒淡出——溶接必须改它，改已经播完的淡入是看不见的。
          const fadeIn = document.getAnimations().find((a) => a.effect && a.effect.target === fig
            && frames(a).length === 2 && Number(frames(a)[0].opacity) === 0 && Number(frames(a)[1].opacity) === 1);
          const fadeOut = document.getAnimations().find((a) => !p.hidden && a.effect && a.effect.target === p
            && frames(a).length === 2 && Number(frames(a)[0].opacity) === 1 && Number(frames(a)[1].opacity) === 0);
          if (!fadeIn || fadeIn.startTime == null || !fadeOut || fadeOut.startTime == null) {
            if (now < window.stepStartup.T.pullOut[0] + 400) { requestAnimationFrame(fire); return; }
          } else {
            fadeIn.currentTime = fadeIn.effect.getTiming().delay + fadeIn.effect.getTiming().duration * 0.75;
            fadeOut.currentTime = fadeOut.effect.getTiming().duration * 0.25;
          }
        } else if (failureWhen === 'handover-end') {
          // 常驻角色已经完整现身、拉远卡的交棒淡出走了一半：这时常驻那条淡入是「1 → 1」的保持动画
          const fadeIn = document.getAnimations().find((a) => a.effect && a.effect.target === fig
            && frames(a).length === 2 && Number(frames(a)[0].opacity) === 0 && Number(frames(a)[1].opacity) === 1);
          const fadeOut = document.getAnimations().find((a) => !p.hidden && a.effect && a.effect.target === p
            && frames(a).length === 2 && Number(frames(a)[0].opacity) === 1 && Number(frames(a)[1].opacity) === 0);
          if (!fadeIn || fadeIn.startTime == null || !fadeOut || fadeOut.startTime == null) {
            if (now < window.stepStartup.T.pullOut[0] + 400) { requestAnimationFrame(fire); return; }
          } else {
            fadeIn.currentTime = fadeIn.effect.getTiming().delay + fadeIn.effect.getTiming().duration;
            fadeOut.currentTime = fadeOut.effect.getTiming().duration * 0.5;
          }
        } else if (failureWhen === 'moving') {
          // 拉远卡走在半路（移动动画进行中）时失败
          if (!(document.querySelector('#startupPullVideo').currentTime > 1.6)) { requestAnimationFrame(fire); return; }
        } else if (failureWhen === 'face-mid') {
          // 人像卡的淡出（1→0，60ms）只有中间 24ms 落在 30%–70%：靠逐帧去追，掉一帧就错过；只认读数还会
          // 撞上开场人像卡自己的淡入。等淡出排上并起跑后，把同一时刻建好的整组换镜动画拨到淡出中点，
          // 同一个任务里注入失败——画面就是自然播到那一刻的状态，不随帧率变。
          // 只认真拉远（拉远卡已经显示）：假拉远里人像卡也有一条同样形状的淡出，认错了会拨错整组动画
          const out = p.hidden ? undefined : document.getAnimations().find((a) => a.effect && a.effect.target === f
            && frames(a).length === 2 && Number(frames(a)[0].opacity) === 1 && Number(frames(a)[1].opacity) === 0);
          if (!out || out.startTime == null) {
            // 迟迟等不到（例如淡出根本没排上）就在 +400ms 兜底触发，由「落在淡出中点」那条断言报出来
            if (now < window.stepStartup.T.pullAt + 400) { requestAnimationFrame(fire); return; }
          } else {
            const mid = out.effect.getTiming().delay + out.effect.getTiming().duration / 2;
            for (const a of document.getAnimations()) {
              if (a !== out && a.startTime != null && Math.abs(a.startTime - out.startTime) < 1) a.currentTime = mid;
            }
            out.currentTime = mid;
          }
        } else if (failureWhen === 'fading') {
          // 拉远卡的淡入（0→1）确实已经起跑、并且它自己的时钟走到 offset 毫秒时注入。不按墙钟：拉远卡一显示常有四五十毫秒的长帧，
          // 按墙钟数到 40ms 时淡入可能还没起跑，会落进「淡入还没起跑就失败」那条路径（产品直接撤卡），量不到退场。
          // 迟迟等不到（淡入没排上、或早已被别的动画接替）就在拉远起手 400ms 后兜底触发，由读数报出来
          const fadeIn = document.getAnimations().find((a) => !p.hidden && a.effect && a.effect.target === p
            && frames(a).length === 2 && Number(frames(a)[0].opacity) === 0 && Number(frames(a)[1].opacity) === 1);
          if (!fadeIn || fadeIn.startTime == null || !(fadeIn.currentTime >= offset)) {
            if (now < window.stepStartup.T.pullAt + 400) { requestAnimationFrame(fire); return; }
          }
        } else if (now < window.stepStartup.T.pullAt + offset) { requestAnimationFrame(fire); return; }
        record();
      };
      requestAnimationFrame(fire);
    }"""
    if failure_when == "pending":
        # init script 只对此后的导航生效，必须在 goto 之前装
        page.add_init_script(f"({AFTER_TIMER_HOOK})()")
        page.add_init_script(f"({failure_trigger})({json.dumps([bridge, failure_offset, failure_when])})")
    try:
        page.goto(url, wait_until="load")
        baseline = None
        if pixels:
            # 截图会占住主线程；先在另一轮启动里取基线，再重播本页，避免把失败注入点挤到失败之后。
            # 基线一般取在换镜之前；交棒途中的那一例失败在交棒前 80ms，基线取在再往前 250ms（拉远卡已基本落位），
            # 量的区域也跟着从人像卡换成拉远卡
            handover = failure_when == "handover"
            baseline_at = page.evaluate("(handover) => handover ? window.stepStartup.T.figureIn[0] - 250 : window.stepStartup.T.pullAt - 500",
                                        handover)
            page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=baseline_at, timeout=15000)
            baseline_path = EVIDENCE / f"{tag}-before.png"
            page.screenshot(path=str(baseline_path))
            baseline = page.evaluate("""(handover) => {
              const f = document.querySelector(handover ? '#startupPull' : '#startupFace').getBoundingClientRect();
              const g = document.querySelector('#figure').getBoundingClientRect();
              return { l: Math.min(f.left, g.left), t: Math.min(f.top, g.top),
                r: Math.max(f.right, g.right), b: Math.max(f.bottom, g.bottom), vw: innerWidth };
            }""", handover)
            page.reload(wait_until="load")
        if failure_when != "pending":
            page.evaluate(failure_trigger, [bridge, failure_offset, failure_when])
        # 交棒途中的那一例要到 9 秒才注入，等它的时间要给够
        page.wait_for_function("() => Boolean(window.__earlyPullFailure)",
                               timeout=15000 if failure_when in ("handover", "handover-late", "handover-end") else 8000,
                               polling="raf")
        midpoint_path = None
        if pixels:
            # 退场层一闪就没时（反面对照常见）退而等常驻角色淡入到 30%–70%；再等不到也照样截图，由断言报出来
            outgoing = "startupFace" if failure_when is None else "startupPull"
            try:
                page.wait_for_function(MIDPOINT_JS, arg=outgoing, timeout=2500, polling="raf")
                midpoint_sampled = True
            except PWTimeout:
                midpoint_sampled = False
            midpoint_path = EVIDENCE / f"{tag}-midpoint.png"
            page.screenshot(path=str(midpoint_path))
        page.wait_for_function("() => window.__earlyPullFailure.done", timeout=5000, polling="raf")
        rec = page.evaluate("window.__earlyPullFailure")
        rec["midpointSampled"] = midpoint_sampled if pixels else None
        rec["animations"] = page.evaluate("""(errorAt) => (window.__startupAnimations || [])
          .filter((r) => r.createdAt - window.stepStartup.startedAt >= errorAt - 1)
          .map((r) => ({ target: r.target, createdAt: r.createdAt - window.stepStartup.startedAt,
            duration: r.options && r.options.duration, delay: r.options && r.options.delay,
            easing: r.options && r.options.easing, opacityBefore: r.opacityBefore,
            // 这条动画真正起跑的时刻（浏览器解析出来的 startTime）；还没解析的是 null
            startAt: r.anim && r.anim.startTime != null ? r.anim.startTime - window.stepStartup.startedAt : null,
            keyframes: r.keyframes }))""", rec["errorAt"])
        rec["faceFade"] = next((a for a in rec["animations"] if a["target"] == "startupFace"
                                and a["duration"] == 400 and len(a["keyframes"]) == 2
                                and float(a["keyframes"][0]["opacity"]) > 0
                                and float(a["keyframes"][1]["opacity"]) == 0), None)
        rec["figureFade"] = next((a for a in rec["animations"] if a["target"] == "figure"
                                  and a["duration"] == 400 and len(a["keyframes"]) == 2
                                  and float(a["keyframes"][1]["opacity"]) == 1), None)
        # 拉远卡自己的 400ms 溶接（从当前不透明度到 0）；按剩余时长退场的那条不是 400ms，不会混进来
        def opacity_pair(a):
            k = a["keyframes"]
            if len(k) != 2 or "opacity" not in k[0] or "opacity" not in k[1]:
                return None
            return float(k[0]["opacity"]), float(k[1]["opacity"])

        rec["pullDissolve"] = next((a for a in rec["animations"] if a["target"] == "startupPull"
                                    and a["duration"] == 400 and opacity_pair(a)
                                    and opacity_pair(a)[0] > 0 and opacity_pair(a)[1] == 0), None)
        # 走在半路的拉远卡在溶接的同时收到落位（transform 关键帧）；时长不限，反面对照会把它改短
        rec["pullSettle"] = next((a for a in rec["animations"] if a["target"] == "startupPull"
                                  and len(a["keyframes"]) == 2
                                  and "transform" in a["keyframes"][0] and "transform" in a["keyframes"][1]), None)
        # 拉远卡的退场动画（人像卡还完整时：按淡入的剩余时长退场，短于 400ms）。登记的时长就是产品算出来的剩余时长，
        # 和帧调度、机器负载无关；拿墙钟时间去比动画时长，长帧下会误报。
        rec["pullExit"] = next((a for a in rec["animations"] if a["target"] == "startupPull"
                                and opacity_pair(a) and opacity_pair(a)[0] > 0 and opacity_pair(a)[1] == 0
                                and a["duration"] < 400), None)
        if pixels:
            end_path = EVIDENCE / f"{tag}-steady.png"
            page.screenshot(path=str(end_path))
            rec["pixelPaths"] = [str(baseline_path), str(midpoint_path), str(end_path)]
            rec["pixelRegion"] = baseline
        rec["errors"] = list(watch.all)
        return rec
    finally:
        context.close()
        watch.clear()


def failure_pixel_ratios(rec):
    """失败前、交叉淡化中点、稳态三张截图的平均亮度（整幅，以及人像卡 + 常驻角色所在区域），都除以失败前。

    只有中点参与断言：稳态是全身立绘，本来就比近景卡片暗，拿它去比近景说明不了过渡好不好，只记录。
    """
    if not rec.get("pixelPaths"):
        return None
    region = rec.get("pixelRegion")
    means, region_means = [], []
    for path in rec["pixelPaths"]:
        # 整幅画面和人像卡 + 常驻角色所在区域各量一次：只量整幅会被固定的深空背景稀释。
        image = Image.open(path).convert("L")
        array = np.asarray(image, dtype=np.float32)
        means.append(float(array.mean()))
        if region:
            scale = image.width / region["vw"]  # 截图是 2 倍
            left, top = int(region["l"] * scale), int(region["t"] * scale)
            right, bottom = int(np.ceil(region["r"] * scale)), int(np.ceil(region["b"] * scale))
            region_means.append(float(array[top:bottom, left:right].mean()))
    ratios = {"before": round(means[0], 3), "midpoint": round(means[1], 3), "steady": round(means[2], 3),
              "midpointRatio": round(means[1] / means[0], 4) if means[0] else 0,
              "steadyRatio": round(means[2] / means[0], 4) if means[0] else 0}
    if len(region_means) == 3 and region_means[0]:
        ratios["region"] = {"before": round(region_means[0], 3), "midpoint": round(region_means[1], 3),
                            "steady": round(region_means[2], 3),
                            "midpointRatio": round(region_means[1] / region_means[0], 4),
                            "steadyRatio": round(region_means[2] / region_means[0], 4)}
    return ratios


def failure_midpoint_ok(rec):
    """交叉淡化中点的像素证据：整屏亮度不低于失败前的 85%，人像卡 + 常驻角色所在区域不低于 75%。
    没等到中点那一帧、只是超时后补拍的截图不算（反面对照里退场层一闪就没时会出现）。"""
    pixel = failure_pixel_ratios(rec)
    return bool(pixel and rec.get("midpointSampled") and pixel["midpointRatio"] >= .85
                and pixel.get("region", {}).get("midpointRatio", 0) >= PULL_FAILURE_REGION_MIN)


def expected_exit_ms(rec):
    """失败退场的期望时长：规格里的 160ms 减去失败那一刻淡入动画已经走过的毫秒数。

    进度读浏览器里动画自己的 currentTime（产品也是按它算的）；和记录下来的时刻差着一个帧调度，
    淡出被用例拨过之后更不能拿时刻相减。基准缺失时返回 None，调用方要当成「没法判定」而不是通过。
    """
    clock = rec.get("fadeClock") if rec else None
    if not clock or clock.get("duration") != PULL_CROSSFADE_MS:
        return None
    progress = clock.get("currentTime")
    return max(16, PULL_CROSSFADE_MS - (0 if progress is None else max(0, progress)))


def handover_finished(rec):
    """采样结束时交叉淡化已经走完：常驻角色完整现身，退场的两层已不可见或已藏起。
    动画对象建出来不等于走完——被暂停在一半的淡出在这里过不去。"""
    last = rec["samples"][-1] if rec.get("samples") else None
    return bool(last) and last["figureOpacity"] >= .99 and last["faceOpacity"] <= .01 \
        and (last["hidden"] or last["opacity"] <= .01)


def no_gap(rec):
    """交叉淡化全程，三层里最亮的一层都不低于 0.3：没有哪一帧三层同时接近不可见。"""
    visibility = [{**rec["before"], "t": rec["errorAt"]}, *rec["samples"]]
    return min(max(x["faceOpacity"], 0 if x["hidden"] else x["opacity"], x["figureOpacity"])
               for x in visibility) >= .3


FRAME_MS = 16.7  # 一帧的时长；平滑的上限按它折算成「每毫秒最多前进多少」
# 几何包络里留给「采样时刻和动画时钟对不齐」的毫秒数。采样时刻取的是这一帧的时间戳（和文档时间线同源），
# 起点是浏览器解析出来的 startTime，理论上没有差，这 5ms 是给亚像素舍入和读样式的延迟。系数不能大：
# 全程约 381px、400ms 的 ease-in-out 峰值约 1.6px/ms，要保证 20px 的跳位在任何一个阶段都超出容差，
# 系数就得小于 (20 − 8) / 1.64 ≈ 7.3ms。
TOLERANCE_MS = 5


def eased_through(rec, key, start, end, min_steps=3, max_step=None):
    """采样里这一项从失败那一刻的值（start）附近单调走向 end：相邻两次采样之间有明显前进（不少于起终点差的 2%）
    的不少于 min_steps 次——不是停在起点、最后一步跳到终点，中途也不反向。给了 max_step 时，前进的速度还不得超过
    「一帧（16.7ms）走完起终点差的这个比例」：每一段都按真实时间算（第一段从失败时刻到第一个采样），长帧、
    首帧迟到都不会误报。带截图的用例采样有几百毫秒的空洞，不传它：分档跳过去和渐变在采样里长得一样，
    那种由 eases_smoothly 看动画登记的渐变函数。
    起终点相同的是保持动画（常驻角色已经完整现身时再淡入一次就是 1 → 1）：全程停在这个值上就算走完。"""
    samples = rec["samples"]
    values = [start, *(x[key] for x in samples)]
    if abs(end - start) <= 1e-6:
        return all(abs(v - start) <= 0.02 for v in values)
    times = [rec["errorAt"], *(x.get("tu", x["t"]) for x in samples)]
    direction = 1 if end >= start else -1
    span = abs(end - start)
    advances = [(b - a) * direction for a, b in zip(values, values[1:])]
    fastest = max((v / max(1.0, tb - ta) for v, ta, tb in zip(advances, times, times[1:])), default=0)
    return (sum(1 for v in advances if v >= 0.02 * span) >= min_steps
            and all(v >= -0.02 * span for v in advances)
            and (max_step is None or fastest < max_step * span / FRAME_MS))


# 失败路径上那几条动画用到的渐变函数。只认这几种平滑的：分档跳变（steps(...)，Chrome 会把 steps(8, end)
# 规范化成 steps(8)）和前段几乎不动、最后几帧跳完的极端 cubic-bezier 都不在此列。
SMOOTH_EASINGS = {"linear", "ease-in-out", "ease-out", "ease-in"}


def eases_smoothly(*anims):
    """这几条动画的渐变函数都是平滑的，全局的和每个关键帧自己的都得是 SMOOTH_EASINGS 里的几种。采样只看得到
    帧与帧之间的差，分几档跳过去和平滑渐变在采样里可以长得一样（带截图的用例中间还有几百毫秒的空洞），所以直接看
    动画登记的缓动函数；没有记录的（None）不算。"""
    for a in anims:
        if not a:
            continue
        easings = [str(a.get("easing") or "linear"), *(str(k.get("easing") or "linear") for k in a["keyframes"])]
        if any(e not in SMOOTH_EASINGS for e in easings):
            return False
    return True


def keeps_opacity(anim, shown):
    """这条动画建立（或就地换效果）之前，元素的不透明度没有先落回基础样式。常驻角色的基础样式是全透明：
    取消原定的淡入再新建，主线程上这一刻读到 0；就地换效果读到的仍是原动画当前的值。"""
    before = (anim or {}).get("opacityBefore")
    return before is not None and before >= shown - 0.02


def rect_gap(a, b):
    """两个矩形的最大边差（CSS 像素）。"""
    return max(abs(a[k] - b[k]) for k in ("l", "t", "w", "h")) if a and b else float("inf")


EDGES = ("l", "t", "w", "h")


def edge_offsets(rect, box):
    """矩形的四条边各自离落位（不带变换的布局盒）多远，带符号。只看最大边差的话，行程大的那条边会盖住另一条边上的
    跳位（手机视口上拉远中途失败时纵向离落位约 260px、横向约 114px，横向跳 20px 在最大边差里看不出来）。"""
    return {k: rect[k] - box[k] for k in EDGES}


def pull_stays_put(rec):
    """注入失败没有让拉远卡跳位，分两段看：
    ① 注入失败的那个任务里（下一帧之前）它的矩形和失败前相差不超过 1px——同步读数，不受帧时长影响；
    ② 到第一帧采样为止也没跳，四条边各自看：没建「收到落位」动画的原地不动（不超过 2px）；建了的，每条边走过的
       距离不超过它自己的全程乘这一刻的进度，另加 6px 余量。
    更晚的跳位由 pull_moves_toward_home（向外）和 settle_report 的 onTrack（沿着缓动该在的路线，向内向外都算）看。
    没有同步读数的旧记录只看第一帧采样（不超过 6px）。"""
    if not rec or not rec["samples"]:
        return False
    after = rec.get("afterRect")
    if after is None:
        return rect_gap(rec["samples"][0]["pullRect"], rec["before"]["pullRect"]) <= 6
    if rect_gap(after, rec["before"]["pullRect"]) > 1:
        return False
    first = rec["samples"][0]
    profile = glide_profile(rec)
    if profile is None:
        return rect_gap(first["pullRect"], after) <= 2
    box = rec["before"]["pullBox"]
    start0, now0 = edge_offsets(after, box), edge_offsets(first["pullRect"], box)
    moment = first.get("tu", first["t"])
    if profile is False:
        # 曲线算不出来：只按「不超过线性」留余量，路线对不对交给 onTrack 判
        progress = min(1.0, max(0.0, moment - rec["errorAt"]) / 400)
    else:
        start, delay, duration, curve = profile
        progress = curve((moment - start - delay) / max(1, duration))
    return all(abs(now0[k] - start0[k]) <= abs(start0[k]) * progress + 6 for k in EDGES)


def pull_moves_toward_home(rec):
    """失败之后拉远卡不乱动：没建「收到落位」动画的原地不动（每个还看得见的采样都和失败前相差不超过 2px）；
    建了的，四条边各自离落位的距离从不比失败那一刻更远（容差 1.5px）。注入那一刻同步读到它没跳位，并不保证
    之后也不跳（一条带延迟、起点写错的移动动画要到下一帧才露出来）。"""
    if not rec or not rec.get("samples"):
        return False
    if not rec.get("pullSettle"):
        return all(rect_gap(x["pullRect"], rec["before"]["pullRect"]) <= 2 for x in rec["samples"] if not x["hidden"])
    box = rec["before"]["pullBox"]
    far = edge_offsets(rec.get("afterRect") or rec["before"]["pullRect"], box)
    return all(abs(x["pullRect"][k] - box[k]) <= abs(far[k]) + 1.5
               for x in rec["samples"] if not x["hidden"] for k in EDGES)


def easing_curve(easing):
    """把动画登记的缓动函数变成「x → 进度」的函数：linear、CSS 的四个关键字、cubic-bezier(...)。
    认不出的（分档跳变等）返回 None。cubic-bezier 用二分法反解，和浏览器里的曲线一致到小数点后六位左右。"""
    name = str(easing or "linear")
    keywords = {"ease": (.25, .1, .25, 1), "ease-in": (.42, 0, 1, 1),
                "ease-out": (0, 0, .58, 1), "ease-in-out": (.42, 0, .58, 1)}
    if name == "linear":
        return lambda x: min(1.0, max(0.0, x))
    match = re.fullmatch(r"cubic-bezier\(([^)]+)\)", name)
    if match:
        try:
            points = tuple(float(v) for v in match.group(1).split(","))
        except ValueError:
            return None
        # 只认合法的 cubic-bezier：四个数都得有限，横坐标在 0 到 1 之间（否则 x(t) 可能不单调，二分法失效）
        if (len(points) != 4 or not all(math.isfinite(v) for v in points)
                or not all(0 <= v <= 1 for v in (points[0], points[2]))):
            return None
    elif name in keywords:
        points = keywords[name]
    else:
        return None

    def curve(x):
        target = min(1.0, max(0.0, x))
        lo, hi = 0.0, 1.0
        for _ in range(40):
            t = (lo + hi) / 2
            at = 3 * (1 - t) ** 2 * t * points[0] + 3 * (1 - t) * t * t * points[2] + t ** 3
            if at < target:
                lo = t
            else:
                hi = t
        t = (lo + hi) / 2
        return 3 * (1 - t) ** 2 * t * points[1] + 3 * (1 - t) * t * t * points[3] + t ** 3
    return curve


def glide_profile(rec):
    """「收到落位」那条动画的（起跑时刻、延迟、时长、进度曲线）。三种结果：
    没有这条动画 → None；有、但曲线算不出来 → False（全局缓动不是认得的那几种，或者关键帧上另写了缓动）；
    算得出来 → 四元组。调用方要把 False 当「不通过」处理，不能当成没有这条动画。
    曲线只按全局缓动算：关键帧上写 linear 不影响——关键帧缓动作用在全局缓动之后，linear 是恒等。
    起跑时刻取浏览器解析出来的 startTime：在帧回调里新建的动画要到下一帧才起步，比注入失败晚约一帧，
    拿失败时刻当起点，收尾时会差出十几像素。"""
    anim = rec.get("pullSettle") if rec else None
    if not anim:
        return None
    curve = easing_curve(anim.get("easing"))
    per_keyframe = [k.get("easing") for k in anim.get("keyframes", []) if k.get("easing") not in (None, "linear")]
    if curve is None or per_keyframe:
        return False
    start = anim.get("startAt") if anim.get("startAt") is not None else rec["errorAt"]
    return start, (anim.get("delay") or 0), (anim.get("duration") or 0), curve


def settle_report(rec):
    """走在半路的拉远卡在溶接里收到落位的过程，逐项给出（四条边各自和落位比；行程最大的那条边代表「离落位多远」）：
    monotonic（每条边离落位的距离只减不增，容差 1.5px）、drops（行程最大的那条边明显前进 ≥8px 的次数）、
    onTrack（每个还看得见的采样、每条边都落在「按这条动画登记的缓动，这一刻该在的位置」附近，向内向外都算；
    容差是 8px 加该边当时的速度乘 TOLERANCE_MS，缓动两头回到 8px）、margin（离容差还剩多少像素，所有边、
    所有采样里的最小值）、last / lastOk（最后一个还看得见的采样离落位多远、是否在该有的剩余距离加容差之内）、
    fastest（最快的一段，px/ms）。曲线从这条动画真正起跑的时刻算起；第一段从注入失败的那个任务里同步读到的位置
    算起，采样看不到的间隙也在里面。缓动认不出（分档跳变）时 onTrack、lastOk 都是 False。"""
    empty = {"monotonic": False, "drops": 0, "onTrack": False, "margin": None, "last": None, "lastOk": False,
             "fastest": None}
    if not rec or not rec.get("samples"):
        return empty
    box = rec["before"]["pullBox"]
    first = rec.get("afterRect") or rec["before"]["pullRect"]
    pts = [(rec["errorAt"], first)] + [(x.get("tu", x["t"]), x["pullRect"]) for x in rec["samples"] if not x["hidden"]]
    if len(pts) < 2:
        return {**empty, "last": rect_gap(pts[-1][1], box) if pts else None}
    times = [p[0] for p in pts]
    lead = max(EDGES, key=lambda k: abs(first[k] - box[k]))
    dist = [abs(r[lead] - box[lead]) for _, r in pts]
    drops = [a - b for a, b in zip(dist, dist[1:])]
    speeds = [(a - b) / max(1, tb - ta) for a, b, ta, tb in zip(dist, dist[1:], times, times[1:])]

    def never_farther(k):
        values = [abs(r[k] - box[k]) for _, r in pts]
        return all(b <= a + 1.5 for a, b in zip(values, values[1:]))

    report = {**empty, "monotonic": all(never_farther(k) for k in EDGES),
              "drops": sum(1 for d in drops if d >= 8), "last": dist[-1], "fastest": max(speeds)}
    profile = glide_profile(rec)
    if profile is None or profile is False:
        return report
    start, delay, duration, curve = profile
    off0 = edge_offsets(first, box)

    def at(t, k):
        """这一刻这条边的（该有的离落位距离、容差）。容差 = 8px + 这条边当时的速度 × TOLERANCE_MS：缓动两头
        速度接近 0，容差也就回到 8px，跳位一出现就超。斜率在两头用单侧差分——曲线在 0、1 之外是截断的，
        中央差分在那里只会算出一半（linear 会被算成 0.5）。"""
        x = min(1.0, max(0.0, (t - start - delay) / max(1, duration)))
        h = 1e-3
        if x < h:
            slope = (curve(x + h) - curve(0.0)) / (x + h)
        elif x > 1 - h:
            slope = (curve(1.0) - curve(x - h)) / (1 - x + h)
        else:
            slope = (curve(x + h) - curve(x - h)) / (2 * h)
        return abs(off0[k]) * (1 - curve(x)), 8.0 + abs(off0[k]) * max(0.0, slope) / max(1, duration) * TOLERANCE_MS

    margins = [at(t, k)[1] - abs(abs(r[k] - box[k]) - at(t, k)[0]) for t, r in pts[1:] for k in EDGES]
    report["onTrack"] = bool(margins) and min(margins) >= 0
    report["margin"] = round(min(margins), 1) if margins else None
    report["lastOk"] = all(abs(pts[-1][1][k] - box[k]) <= sum(at(pts[-1][0], k)) for k in EDGES)
    return report


def pull_settles_home(rec):
    """走在半路的拉远卡在溶接里平滑收到落位（settle_report 的五项都过）：只减不增，明显前进不少于 3 次，
    每个采样都沿着缓动该在的路线（向内向外都不跳），最后一个可见采样离落位不远，速度不超过 3px/ms
    （400ms 缓动的峰值约 1.5px/ms；分几档跳过去的一帧里就走完一整档）。"""
    r = settle_report(rec)
    return r["monotonic"] and r["drops"] >= 3 and r["onTrack"] and r["lastOk"] \
        and r["fastest"] is not None and r["fastest"] <= 3


def overlap_frames(rec, weight_key):
    """失败 120ms 之后（退场层加深到峰值虚焦要 100ms）、退场层和常驻角色权重都在 25% 以上的采样帧。"""
    return [x for x in rec["samples"] if x["t"] >= rec["errorAt"] + 120
            and x[weight_key] >= .25 and x["figureOpacity"] >= .25]


def defocus_floor(rec):
    """重叠期退场层模糊的下限：人像卡宽度 × 0.031 的六成（1440×900 下峰值约 16px、下限约 9.5px；手机上峰值约 9.4px）。
    写死 10px 的话，手机上正确的产品也过不了。记录里没有峰值时按 10px。"""
    peak = (rec.get("before") or {}).get("defocusPeak")
    return max(4.0, 0.6 * peak) if peak else 10.0


def overlap_soft(rec, weight_key, blur_key):
    """这些帧里退场层的模糊都不低于 defocus_floor(rec)：交叉淡化时不叠成两张清晰的画。"""
    frames = overlap_frames(rec, weight_key)
    return bool(frames) and all(x[blur_key] >= defocus_floor(rec) for x in frames)


def pending_case_valid(rec):
    """这一例确实落在「淡入动画还没起跑」上（startTime 还没解析），而且产品做出了反应；
    不然断言和反面对照都是空过。"""
    return bool(rec and rec.get("fadeClock") and rec["fadeClock"].get("startTime") is None
                and rec.get("hiddenAt") is not None and rec.get("faceFade") and rec.get("figureFade")
                and rec["samples"])


def pending_pull_failure_ok(rec):
    """淡入动画还没起跑就失败：卡片还没露出可见的一帧，注入失败的任务里就撤掉（渲染只在任务之间发生，
    所以没有哪一帧画得出它）；人像卡从全不透明起、在失败后 30ms 内与常驻淡入同步走 400ms 并走完。"""
    if not pending_case_valid(rec) or not rec.get("hiddenSync"):
        return False
    face, figure = rec["faceFade"], rec["figureFade"]
    return (all(x["hidden"] for x in rec["samples"]) and handover_finished(rec) and no_gap(rec)
            and eased_through(rec, "faceOpacity", 1, 0, max_step=.25)
            and eased_through(rec, "figureOpacity", rec["before"]["figureOpacity"], 1, max_step=.25)
            and eases_smoothly(face, figure) and keeps_opacity(figure, rec["before"]["figureOpacity"])
            and face["duration"] == 400 and figure["duration"] == 400
            and abs(face["createdAt"] - figure["createdAt"]) <= 20
            and abs(face["createdAt"] - rec["errorAt"]) <= 30
            and float(face["keyframes"][0]["opacity"]) >= .99
            and abs(float(figure["keyframes"][0]["opacity"]) - rec["before"]["figureOpacity"]) <= 0.03)


def early_pull_failure_exit_ok(rec):
    """拉远淡入中失败时，退场时长就是淡入动画自己时钟里剩下的时间，分三条看：
    ① 退场动画登记的时长和按淡入时钟算出的剩余时长一致（相差不超过 1ms）——这是产品算出来的数，和帧调度、
       机器负载都无关；
    ② 卡片确实在那之后藏起：从注入到藏起的墙钟时间不早于「剩余时长减 10ms」、不晚于「剩余时长加 150ms」
       （动画要到某一帧才结束，结束事件可能再晚一帧，回调也占时间；墙钟只卡这个粗界，不拿来量时长）；
    ③ 中间经过至少一个中间不透明度。"""
    if not rec or rec.get("hiddenAt") is None:
        return False
    expected = expected_exit_ms(rec)
    exit_anim = rec.get("pullExit")
    if expected is None or not exit_anim:
        return False
    actual = rec["hiddenAt"] - rec["errorAt"]
    intermediate = any(rec["errorAt"] <= x["t"] <= rec["hiddenAt"]
                       and .01 < x["opacity"] < rec["before"]["opacity"] - .01 for x in rec["samples"])
    return (abs(exit_anim["duration"] - expected) <= 1
            and expected - 10 <= actual <= expected + 150 and intermediate)


def pull_failure_rescue_ok(rec):
    """人像卡还完整时失败：拉远卡先按剩余淡入时长退场，藏起前后 30ms 内人像卡（从失败那一刻的不透明度起）
    和常驻角色（从失败那一刻的不透明度起）同步各走 400ms；wake 继续播；人像卡不闪回、没有空窗；
    采样结束时两者都已走完；中点像素亮度达标。"""
    if not rec or rec.get("hiddenAt") is None or not rec.get("faceFade") or not rec.get("figureFade"):
        return False
    face, figure = rec["faceFade"], rec["figureFade"]
    sync_ms = abs(face["createdAt"] - figure["createdAt"])
    wake_resumed = any(x["t"] >= rec["errorAt"] and not x["wakePaused"]
                       and x["wakeT"] > rec["before"]["wakeT"] + .02 for x in rec["samples"])
    failed_at = rec["before"]["faceOpacity"]
    no_flash = all(x["faceOpacity"] <= failed_at + 0.02 for x in rec["samples"])
    smooth = None if rec.get("pixelPaths") else .25
    return (no_flash and handover_finished(rec) and no_gap(rec)
            and face["duration"] == 400 and figure["duration"] == 400
            and sync_ms <= 20 and abs(face["createdAt"] - rec["hiddenAt"]) <= 30
            and abs(float(face["keyframes"][0]["opacity"]) - failed_at) <= 0.03
            and abs(float(figure["keyframes"][0]["opacity"]) - rec["before"]["figureOpacity"]) <= 0.03
            and eased_through(rec, "faceOpacity", failed_at, 0, max_step=smooth)
            and eased_through(rec, "figureOpacity", rec["before"]["figureOpacity"], 1, max_step=smooth)
            and eases_smoothly(face, figure) and keeps_opacity(figure, rec["before"]["figureOpacity"])
            and pull_stays_put(rec) and pull_moves_toward_home(rec)
            and overlap_soft(rec, "faceOpacity", "faceBlur")
            and wake_resumed and failure_midpoint_ok(rec))


def pull_failure_dissolve_ok(rec, skip=()):
    """人像卡已经开始退场（或已退完）时失败：屏上的近景只剩拉远卡，它在失败后 30ms 内从当前不透明度起、
    与常驻角色（从当前不透明度起）同步各走 400ms；人像卡走完自己那条淡出、不闪回，也不另建救援淡出；
    拉远卡不反向变亮；没有空窗；采样结束时都已走完。建了「收到落位」动画的，它还得沿着缓动该在的路线走。
    skip 里写上的判据（stays_put / toward_home / on_track）不查，反面对照用它证明只剩某一项没过。"""
    if not rec or rec.get("hiddenAt") is None or not rec.get("pullDissolve") or not rec.get("figureFade"):
        return False
    dissolve, figure = rec["pullDissolve"], rec["figureFade"]
    sync_ms = abs(dissolve["createdAt"] - figure["createdAt"])
    smooth = None if rec.get("pixelPaths") else .25
    # 已经落位的拉远卡和常驻角色是同一幅画，溶接就是普通交叉淡化，不要求虚焦
    settled = rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) <= 2
    return (not rec.get("faceFade") and handover_finished(rec) and no_gap(rec)
            and dissolve["duration"] == 400 and figure["duration"] == 400
            and sync_ms <= 20 and abs(dissolve["createdAt"] - rec["errorAt"]) <= 30
            and abs(float(dissolve["keyframes"][0]["opacity"]) - rec["before"]["opacity"]) <= 0.03
            and abs(float(figure["keyframes"][0]["opacity"]) - rec["before"]["figureOpacity"]) <= 0.03
            and all(x["opacity"] <= rec["before"]["opacity"] + 0.02 for x in rec["samples"])
            and all(x["faceOpacity"] <= rec["before"]["faceOpacity"] + 0.02 for x in rec["samples"])
            and eased_through(rec, "opacity", rec["before"]["opacity"], 0, max_step=smooth)
            and eased_through(rec, "figureOpacity", rec["before"]["figureOpacity"], 1, max_step=smooth)
            and eases_smoothly(dissolve, figure, rec.get("pullSettle"))
            and keeps_opacity(figure, rec["before"]["figureOpacity"])
            and (settled or overlap_soft(rec, "opacity", "pullBlur"))
            and ("stays_put" in skip or pull_stays_put(rec))
            and ("toward_home" in skip or pull_moves_toward_home(rec))
            and ("on_track" in skip or glide_profile(rec) is None or settle_report(rec)["onTrack"]))


def run_late_wake_error_after_still(browser, url, watch, js_source=None):
    """wake 请求挂起并回落后再迟到 error：静态脸不能重新淡入。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    if js_source is not None:
        page.route("**/startup.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=js_source))
    pending = []
    page.route("**/assets/wake.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3100", timeout=10000)
        page.evaluate("""() => {
          window.__lateWakeError = { animations: 0 };
          const animate = Element.prototype.animate;
          Element.prototype.animate = function (keyframes, options) {
            if (this.id === 'startupFaceOpen') window.__lateWakeError.animations += 1;
            return animate.call(this, keyframes, options);
          };
        }""")
        before = page.evaluate("""() => ({
          opacity: Number(getComputedStyle(document.querySelector('#startupFaceOpen')).opacity),
          videoHidden: document.querySelector('#startupFaceVideo').hidden,
          animations: window.__lateWakeError.animations,
        })""")
        page.evaluate("() => document.querySelector('#startupFaceVideo').dispatchEvent(new Event('error'))")
        page.wait_for_timeout(150)
        after = page.evaluate("""() => ({
          opacity: Number(getComputedStyle(document.querySelector('#startupFaceOpen')).opacity),
          videoHidden: document.querySelector('#startupFaceVideo').hidden,
          animations: window.__lateWakeError.animations,
        })""")
        return {"before": before, "after": after, "errors": list(watch.all)}
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()


def late_wake_error_after_still_ok(rec):
    return (rec["before"]["videoHidden"] and rec["after"]["videoHidden"]
            and rec["before"]["opacity"] >= .99 and rec["after"]["opacity"] >= .99
            and rec["after"]["animations"] == rec["before"]["animations"] and not rec["errors"])


def run_wake_failure_case(browser, url, watch, stage, js_source=None, error_mode="real"):
    """wake 停帧后的三个错误时点：真实 MediaError 自然命中分支，或单独覆盖合成 error 监听路径。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    if js_source is not None:
        page.route("**/startup.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=js_source))
    if error_mode == "real":
        page.route("**/__stepchan_media_error_probe__.mp4*", lambda route: route.fulfill(
            status=200, content_type="video/mp4", body="not a video"))
    try:
        page.goto(url, wait_until="load")
        page.evaluate("""() => {
          window.__closedSeeks = [];
          const video = document.querySelector('#startupFaceVideo');
          const desc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
          Object.defineProperty(video, 'currentTime', {
            configurable: true,
            get() { return desc.get.call(this); },
            set(value) {
              if (Math.abs(Number(value) - 2) < 1e-6 && window.stepStartup
                  && performance.now() - window.stepStartup.startedAt >= window.stepStartup.T.pullAt + 100) {
                window.__closedSeeks.push({ at: performance.now() - window.stepStartup.startedAt, value: Number(value) });
              }
              desc.set.call(this, value);
            },
          });
        }""")
        if error_mode == "real":
            page.evaluate("""async () => {
              const probe = document.createElement('video');
              probe.preload = 'auto';
              probe.muted = true;
              const error = await new Promise((resolve) => {
                probe.addEventListener('error', () => resolve(probe.error), { once: true });
                probe.src = 'assets/__stepchan_media_error_probe__.mp4?' + Date.now();
                probe.load();
                setTimeout(() => resolve(probe.error), 3000);
              });
              if (!error) throw new Error('临时 video 没有产生真实 MediaError');
              window.__realMediaError = error;
            }""")
        page.evaluate("""(mode) => {
          window.__wakeErrorInfo = { mode, installed: false, at: null, currentTime: null, flags: null,
            code: null, message: null };
          window.__triggerWakeError = () => {
            const info = window.__wakeErrorInfo;
            if (info.installed) return;
            const v = document.querySelector('#startupFaceVideo');
            info.at = performance.now() - window.stepStartup.startedAt;
            info.currentTime = v.currentTime;
            info.flags = { wakeHeld: window.stepStartup.wakeHeld,
              wakeResumed: window.stepStartup.wakeResumed, wakeClosed: window.stepStartup.wakeClosed,
              wakeFailedMid: window.stepStartup.wakeFailedMid };
            if (mode === 'real') {
              const own = Object.getOwnPropertyDescriptor(v, 'error');
              Object.defineProperty(v, 'error', {
                configurable: true,
                get() { return window.__realMediaError; },
              });
              window.__restoreWakeError = () => {
                if (own) Object.defineProperty(v, 'error', own);
                else delete v.error;
              };
              info.code = window.__realMediaError.code;
              info.message = window.__realMediaError.message;
            } else {
              v.dispatchEvent(new Event('error'));
            }
            info.installed = true;
          };
        }""", error_mode)
        if stage == "held":
            page.wait_for_function("() => window.stepStartup.wakeHeld && !window.stepStartup.wakeResumed", timeout=8000, polling="raf")
            frame_range = range(42, 48)
        elif stage == "resumed":
            # 用页面自己的逐帧回调命中 1.78–1.98s 窗口；只安装 error getter，不派发合成事件。
            page.evaluate("""() => {
              window.__wakeErrorTriggered = false;
              const v = document.querySelector('#startupFaceVideo');
              const watch = (_now, metadata) => {
                const t = metadata && metadata.mediaTime;
                if (window.stepStartup.wakeResumed && !window.stepStartup.wakeClosed && t > 1.78 && t < 1.98) {
                  window.__triggerWakeError();
                  window.__wakeErrorTriggered = true;
                  return;
                }
                v.requestVideoFrameCallback(watch);
              };
              v.requestVideoFrameCallback(watch);
            }""")
            page.wait_for_function("() => window.__wakeErrorTriggered", timeout=8000, polling="raf")
            frame_range = range(42, 49)
        elif stage == "closed":
            # 闭眼后 150ms 保险丝就会检查 error；在页面内第一帧看见 wakeClosed 时立刻装 getter，避免 Python 往返错过。
            page.evaluate("""() => {
              window.__wakeErrorTriggered = false;
              const watch = () => {
                if (window.stepStartup.wakeClosed) {
                  window.__triggerWakeError();
                  window.__wakeErrorTriggered = true;
                  return;
                }
                requestAnimationFrame(watch);
              };
              requestAnimationFrame(watch);
            }""")
            page.wait_for_function("() => window.__wakeErrorTriggered", timeout=8000, polling="raf")
            frame_range = range(48, 51)
        else:
            raise ValueError(stage)
        if stage == "held":
            page.evaluate("window.__triggerWakeError()")
        # 真实 MediaError 不派发事件：等定时器 / 逐帧回调自己看见 error 并进入失败分支。
        # 反面对照故意让守卫拦住失败分支，这里仍要返回记录，让失败语义断言去判负。
        try:
            page.wait_for_function("() => window.stepStartup.wakeFailedMid", timeout=4000, polling="raf")
        except PWTimeout:
            pass
        error_info = page.evaluate("window.__wakeErrorInfo")
        failed_at = error_info["currentTime"]
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        failed = page.evaluate(STARTUP_PROBE)
        # 像素证据只隔离人像卡：去掉虚焦、暂藏拉远卡，并把卡片固定在完全不透明，
        # 避免截图耗时把闭眼时点推到交叉淡化之后。视频本身仍 paused 在出错帧。
        isolated = page.evaluate("""() => {
          const face = document.querySelector('#startupFace'), pull = document.querySelector('#startupPull');
          const bridge = document.querySelector('#startupBridge');
          const state = { pullHidden: pull.hidden, bridgeHidden: bridge.hidden };
          pull.hidden = true; bridge.hidden = true;
          pull.style.setProperty('display', 'none', 'important');
          bridge.style.setProperty('display', 'none', 'important');
          face.style.setProperty('opacity', '1', 'important');
          face.style.setProperty('filter', 'none', 'important');
          const w = face.offsetWidth, h = face.offsetHeight;
          face.style.setProperty('transform', `translate(${(innerWidth - w) / 2}px, ${(innerHeight - h) / 2}px) scale(1)`, 'important');
          return state;
        }""")
        try:
            shot = screenshot(page, f"startup-wake-error-{stage}-{error_mode}")
            info = page.evaluate(STARTUP_PROBE)
            diffs = face_pixel_diffs(page, info, shot, frame_range)
        finally:
            page.evaluate("""(s) => {
              const face = document.querySelector('#startupFace'), pull = document.querySelector('#startupPull');
              const bridge = document.querySelector('#startupBridge');
              const elapsed = performance.now() - window.stepStartup.startedAt;
              face.style.removeProperty('opacity'); face.style.removeProperty('filter'); face.style.removeProperty('transform');
              pull.style.removeProperty('display'); bridge.style.removeProperty('display');
              // 截图可能跨过 5.2s；若拉远已经按时间线出场，不能再把旧的 hidden=true 写回去。
              pull.hidden = s.pullHidden && !(window.stepStartup.usePull && elapsed >= window.stepStartup.T.pullAt);
              bridge.hidden = elapsed >= window.stepStartup.T.pullAt + window.stepStartup.CROSSFADE ? true : s.bridgeHidden;
            }""", isolated)
        try:
            page.wait_for_function("""() => {
              const f = document.querySelector('#startupFace'), p = document.querySelector('#startupPull');
              return !p.hidden && Number(getComputedStyle(f).opacity) <= .01 && Number(getComputedStyle(p).opacity) >= .99;
            }""", timeout=8000, polling="raf")
        except PWTimeout:
            pass
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                               arg=page.evaluate("window.stepStartup.T.pullAt + window.stepStartup.CLOSED_FUSE + 120"),
                               timeout=5000)
        final = page.evaluate(STARTUP_PROBE)
        return {"stage": stage, "errorMode": error_mode, "errorInfo": error_info,
                "realMediaError": error_mode == "real" and error_info["code"] is not None,
                "failedAt": failed_at, "failed": failed, "final": final,
                "diffs": diffs, "closedSeeks": page.evaluate("window.__closedSeeks"),
                "errors": list(watch.all)}
    finally:
        try:
            page.evaluate("() => { if (window.__restoreWakeError) window.__restoreWakeError(); }")
        except Exception:
            pass
        context.close(); watch.clear()


def wake_failure_case_ok(rec):
    if not rec:
        return False
    failed, final = rec["failed"], rec["final"]
    info = rec["errorInfo"]
    flags = info["flags"]
    frame = int(rec["diffs"]["bestFrame"]) if rec["diffs"].get("bestFrame") is not None else -1
    expected = range(48, 51) if rec["stage"] == "closed" else range(42, 48)
    if rec["stage"] == "held":
        branch_ready = flags["wakeHeld"] and not flags["wakeResumed"] and not flags["wakeClosed"]
    elif rec["stage"] == "resumed":
        branch_ready = flags["wakeHeld"] and flags["wakeResumed"] and not flags["wakeClosed"]
    else:
        branch_ready = flags["wakeHeld"] and flags["wakeResumed"] and flags["wakeClosed"]
    real_error_ok = rec["errorMode"] != "real" or rec["realMediaError"]
    return (real_error_ok and info["installed"] and branch_ready and not flags["wakeFailedMid"]
            and failed["wakeFailedMid"] and failed["wakeHeld"] and failed["wakeResumed"]
            and failed["faceVideo"]["paused"] and not failed["faceVideo"]["hidden"]
            and abs(failed["faceVideo"]["t"] - rec["failedAt"]) < .03
            and frame in expected and rec["diffs"]["best"] < 8
            and final["wakeFailedMid"] and abs(final["faceVideo"]["t"] - rec["failedAt"]) < .03
            and float(final["face"]) <= .01 and not final["pull"]["hidden"] and float(final["pull"]["opacity"]) >= .99
            and final["usePull"] and not rec["closedSeeks"] and not rec["errors"])


VERDICT_FIELDS = ("rest", "noJump", "movedSmoothly", "jump", "gap0", "commitLag", "finalGap", "scrub", "life", "others",
                  "homeStable", "durationOk", "remaining", "besidesDuration", "route")
# 「换的那条动画的时长 = 剩下的时间」的容差。两边的读数在同一个任务里、不跨帧，实测差 0.4～0.9ms（派发前那次读数早于监听执行）；
# 对照（写死 60ms、或不按剩余时间换）差 50ms 以上——放到 5ms 不损失判别力，长跑里多留些余量
DURATION_TOL_MS = 5


def retarget_after_meta_verdict(rec, completed, info, delay_ms=80):
    """ended 之后（delay_ms 毫秒后）再收一次 META 那条用例的判读。
    rest：交棒照常完成（拉远卡藏起、常驻视频在播），派发在 ended 后 delay_ms − 20 ～ delay_ms + 40ms、派发那一刻还没交棒、
    拉远卡还显示着；
    noJump：派发前后（同步读，不靠下一帧）拉远卡的屏幕矩形一致——派发那一刻没跳位；
    durationOk / remaining：监听换的那条移动动画的时长，等于原重规划剩下的时间（remaining：派发前同步读——原动画建立的
    时钟时刻 + 延迟 + 时长 − 派发的时钟时刻，都是 performance.now 的钟；不足 60ms 的按 60ms 托底），误差 DURATION_TOL_MS 内。读数
    各自独立：产品按它自己建立那一刻的 elapsed() 算，判读按自己记下的时钟算，成对的两个读数之间不跨帧（中间只有同一个
    任务里监听自己的几何读取），帧时长不影响这个容差。写死 60ms 的实现在 80ms 时机下不能可靠区分——那时剩下的本来
    就只有 60～80ms，剩 63ms 以内时它也落在容差里；所以另有 30ms 时机（剩 110～130ms）的用例，「写死 60ms」的对照只在它上面跑；
    movedSmoothly：监听让拉远卡换了一条移动动画、沿着它走、走完才提交——派发那一刻不跳、离落点确实还有一段路（至少 4px，
    场景造出来了）；卡上有那条 transform 动画、没有延迟、缓动认得出、倍速 1、从当前的位置通向布局盒，时长等于原重规划
    剩下的时间（durationOk）；besidesDuration：movedSmoothly 里除 durationOk 以外的子条件全部成立（「写死 60ms」的
    反面对照靠它断言「只有时长那一项不过」，不逐项重抄一遍——重抄的清单漏了一项，对照就恒真）；派发之后同一个任务里把它依次拨到 25% / 50% / 75%，读到的屏幕矩形都落在按它登记的缓动
    该在的位置上（scrub_route，同步做、不受帧时长影响）；这条动画后来正常走完、没有在走完之前被取消（同步路线只证明
    拨到那里时卡片跟着走，证明不了派发之后的真实播放；取消之后再一步设到落位，要靠它自己的 finish / cancel 事件和
    finished 承诺拦）；逐帧采样期间卡上没有别的 transform 动画、布局盒一直是派发那一刻那一个（没有改 left / top / 宽高
    把它挪过去）；逐帧路线采到两帧以上时也要对（route，不足两帧时不判）；派发结束那一刻还没交棒、提交交棒（handoffAt）
    不早于这条动画走完，藏起来之前最后一帧已经落在布局盒上。"""
    jump = max(abs(rec["before"][k] - rec["after"][k]) for k in ("l", "t", "w", "h"))
    # 采样只记显示着的拉远卡（藏起来就停），所以全是显示期间的帧
    shown = rec["samples"]
    ret, route = rec.get("retarget"), retarget_route({"ready": rec, "samples": rec["samples"]})
    duration = ret["duration"] if ret else 0
    rest = (completed and delay_ms - 20 <= rec["delta"] <= delay_ms + 40 and not rec["handoffStartedAtDispatch"]
            and not rec["pullHiddenAtDispatch"] and info["handoffStarted"] and info["pull"]["hidden"]
            and not info["figureVideo"]["hidden"] and not info["figureVideo"]["paused"])
    scrub = scrub_route(rec)
    life = rec.get("life") or {}
    # 这条动画正常走完：它自己的 finished 承诺是兑现的、浏览器派发的 finish 事件到了；取消只允许发生在走完之后
    # （提交交棒时会顺手取消一条已经走完的动画）。合成的事件不算（只认 isTrusted）
    finished_clean = (life.get("settled") == "finished" and life.get("finished") is True
                      and (not life.get("cancelled") or life.get("cancelledAt", 0) >= life.get("finishedAt", float("inf"))))
    # 逐帧采样期间，卡上除它之外没有别的 transform 动画；布局盒一直是派发那一刻那一个
    others = max((x.get("others", 0) for x in shown), default=0)
    home0 = rec.get("home0") or {}
    home_stable = bool(shown) and bool(home0) and all(
        max(abs(x["home"][k] - home0[k]) for k in ("l", "t", "w", "h")) <= 0.5 for x in shown)
    # 原重规划剩下的时间：原动画建立的时钟时刻 + 延迟 + 时长 − 派发的时钟时刻，不足 60ms 的按 60ms 托底
    prior = rec.get("prior") or {}
    remaining = None
    if prior.get("createdAt") is not None and ret:
        remaining = max(60, prior["createdAt"] + (prior.get("delay") or 0) + (prior.get("duration") or 0) - rec["dispatchClock"])
    duration_ok = remaining is not None and abs(duration - remaining) <= DURATION_TOL_MS
    besides = bool(rest and jump <= 1 and rec["gap0"] >= 4 and not retarget_shape_bad(ret or {})
                   and (route["delay"] or 0) == 0 and 55 <= duration <= 200
                   and (ret or {}).get("from") != (ret or {}).get("to")
                   and not rec["handoffStartedAfterDispatch"]
                   and rec["handoffAt"] - rec["dispatchedAt"] >= duration - 5
                   and scrub["ok"] and finished_clean and others == 0 and home_stable
                   and (route["used"] < 2 or route["ok"])
                   and shown and shown[-1]["gap"] <= 2.5)
    return dict(rest=rest, noJump=jump <= 1, jump=round(jump, 3), gap0=rec["gap0"],
                movedSmoothly=bool(besides and duration_ok),
                commitLag=None if not completed else round(rec["handoffAt"] - rec["dispatchedAt"], 1),
                finalGap=shown[-1]["gap"] if shown else None, scrub=scrub, life=life, others=others,
                homeStable=home_stable, durationOk=duration_ok, besidesDuration=besides,
                remaining=None if remaining is None else round(remaining, 1), route=route)


def retarget_old_algorithm_ok(v, rec):
    """反面对照「重规划期间仍按离计划交棒的剩余时间算」：场景造出来了，而且只有「不跳位」「走完才提交」两项为假——
    交棒照常完成；派发那一刻离落点至少 4px；跳过去的量不小于那段差的八成；没有建新的移动动画（没有可走的路线）；提交交棒
    是同步调用的，10ms 内；布局盒没挪、卡上没有别的动画、最后一帧在落位。"""
    return bool(v["rest"] and (v["gap0"] or 0) >= 4 and v["jump"] >= 0.8 * v["gap0"] and not v["noJump"]
                and rec.get("retarget") is None and v["commitLag"] is not None and v["commitLag"] <= 10
                and not v["movedSmoothly"] and not v["besidesDuration"] and v["durationOk"] is False
                and v["homeStable"] and v["others"] == 0 and v["finalGap"] is not None and v["finalGap"] <= 2.5)


def detour_scenario_built(v):
    """带偏对照的场景造没造出来（只决定要不要再跑一遍，不参与判定）：启动走完、派发那一刻离落点至少 4px、卡上确实有带偏的
    那条动画、逐帧路线至少采到两帧——不到两帧时不判路线，对照就无从证明「路线相关的判据拦得住」。"""
    return bool(v["rest"] and v["gap0"] >= 4 and v["others"] >= 1 and v["route"]["used"] >= 2)


def retarget_detour_ok(v, rec):
    """反面对照「另有一条同样时长的移动动画把拉远卡带偏」：派发那一刻不跳；这条动画没有延迟、缓动认得出、从当前位置通向
    布局盒、时长等于原重规划剩下的时间；派发结束那一刻还没交棒、提交不早于它走完、它正常走完；最后一帧在落位、布局盒没挪；
    同步路线、逐帧路线（采到两帧以上时）不过，卡上有别的 transform 动画。"""
    d = rec.get("retarget") or {}
    return bool(v["rest"] and v["noJump"] and v["gap0"] >= 4 and d and not retarget_shape_bad(d)
                and (d.get("delay") or 0) == 0 and d.get("from") != d.get("to") and v["durationOk"] is True
                and not rec["handoffStartedAfterDispatch"]
                and v["commitLag"] is not None and v["commitLag"] >= d["duration"] - 5
                and v["life"].get("settled") == "finished"
                and v["finalGap"] is not None and v["finalGap"] <= 2.5 and v["homeStable"]
                and not v["scrub"]["ok"] and v["route"]["used"] >= 2 and not v["route"]["ok"]
                and v["others"] >= 1 and not v["movedSmoothly"])


def retarget_cancel_ok(v, rec):
    """反面对照「同步路线量完之后下一帧取消动画、把拉远卡直接设到落位、另起定时器提交」：派发那一刻不跳；这条动画形状正常、
    时长等于原重规划剩下的时间；同步路线对；卡上没有别的 transform 动画、布局盒没挪；提交不早于它的时长、最后一帧在落位、
    逐帧路线采到两帧以上时也对；只有「这条动画正常走完」为假（被取消、finished 承诺落空）。"""
    gone = rec.get("retarget") or {}
    return bool(v["rest"] and v["noJump"] and v["gap0"] >= 4 and gone and not retarget_shape_bad(gone)
                and (gone.get("delay") or 0) == 0 and 55 <= (gone.get("duration") or 0) <= 110
                and gone.get("from") != gone.get("to") and v["durationOk"] is True
                and not rec["handoffStartedAfterDispatch"]
                and v["scrub"]["ok"] and v["others"] == 0 and v["homeStable"]
                and v["finalGap"] is not None and v["finalGap"] <= 2.5
                and v["commitLag"] is not None and v["commitLag"] >= gone["duration"] - 5
                and (v["route"]["used"] < 2 or v["route"]["ok"])
                and v["life"].get("finished") is False and v["life"].get("cancelled") is True
                and v["life"].get("settled") == "cancelled" and not v["movedSmoothly"])


def retarget_30ms_ok(v, rec):
    """30ms 时机的正向行：场景造出来了（派发那一刻离落点至少 4px、原重规划至少还剩 95ms，写死的 60ms 在这里必露），不跳位，
    换的动画时长等于剩下的时间、沿着它走完才提交。"""
    return bool(v["rest"] and v["gap0"] >= 4 and v["noJump"] and (v["remaining"] or 0) >= 95 and v["movedSmoothly"])


def retarget_fixed_ok(v, rec):
    """反面对照「换的那条动画写死 60ms」（30ms 时机）：场景造出来了，建的是一条 60ms 的动画，「时长等于剩下的时间」为假；
    除时长以外的子条件全部成立——只有这一项不过。"""
    fixed = rec.get("retarget") or {}
    return bool(v["rest"] and v["noJump"] and v["gap0"] >= 4 and (v["remaining"] or 0) >= 95
                and fixed.get("duration") == 60 and v["durationOk"] is False
                and v["besidesDuration"] and not v["movedSmoothly"])


def meta_dispatch_common(rec):
    """META 派发那一刻和之后的公共读数（三种触发方式共用）：派发前后拉远卡的屏幕矩形差（跳位）、派发那一刻离新落点的差、
    监听换的那条移动动画形状对不对（没有延迟、缓动认得出、倍速 1、从当前位置通向布局盒）、同步路线、这条动画有没有正常走完、
    派发之后卡上有没有别的 transform 动画、布局盒有没有挪、逐帧路线（不足两帧不判）、最后一帧离布局盒的差。"""
    ret = rec.get("retarget") or {}
    shown = rec.get("samples") or []
    # 第一条移动的路线只用它还在走时的采样：第二次派发之后新建的那条动画（after2 为真的采样读的是它的进度）不算进来
    first = [s for s in rec["samples"] if not s.get("after2")] if rec.get("samples") is not None else []
    route = retarget_route({"ready": rec, "samples": first}) if rec.get("samples") is not None else {}
    life = rec.get("life") or {}
    home0 = rec.get("home0") or {}
    if rec.get("before") is None or rec.get("after") is None or not home0:
        # 没派发成（场景没造出来）：各项都是假，不崩
        return dict(base=False, jump=None, noJump=False, gap0=0, gapOld0=None, duration=None, shapeOk=False, scrubOk=False,
                    lifeOk=False, others=0, homeStable=False, routeOk=False, routeUsed=0, finalGap=None)
    # 派发那一刻离新落点多远：新落点是布局盒再挪 24×3px（测试挪的量）。过了计划交棒才来 META 时卡片已经走到旧落点附近，
    # 按旧落点量不到 1px，场景有没有造出来要看它离新落点的差
    away = lambda a, b: max(abs(a[k] - b[k]) for k in ("l", "t", "w", "h"))
    jump = away(rec["before"], rec["after"])
    return dict(
        base=rec.get("dispatchedAt") is not None and rec["dispatchedAt"] >= 0,
        jump=round(jump, 3), noJump=jump <= 1,
        gap0=away(rec["before"], {"l": home0["l"] + 24, "t": home0["t"] + 3, "w": home0["w"], "h": home0["h"]}),
        gapOld0=rec["gap0"], duration=ret.get("duration"),
        shapeOk=bool(ret) and not retarget_shape_bad(ret) and (ret.get("delay") or 0) == 0 and ret.get("from") != ret.get("to"),
        scrubOk=scrub_route(rec)["ok"],
        lifeOk=(life.get("settled") == "finished" and life.get("finished") is True
                and (not life.get("cancelled") or life.get("cancelledAt", 0) >= life.get("finishedAt", float("inf")))),
        others=max((x.get("others", 0) for x in shown), default=0),
        homeStable=bool(shown) and bool(home0) and all(
            max(abs(x["home"][k] - home0[k]) for k in ("l", "t", "w", "h")) <= 0.5 for x in shown),
        routeOk=not ret or (route.get("used", 0) < 2 or route.get("ok")), routeUsed=route.get("used", 0),
        finalGap=shown[-1]["gap"] if shown else None)


STEP_RATE_MAX = 0.6  # 逐帧采样里拉远卡挪动的速度上限（像素 / 毫秒）：平滑收到落位最快约 0.21，一步跳 24px 是 1.4 以上


def hide_gap(rec):
    """拉远卡藏起来那一刻（hidden 的 setter 里同步读）它离自己的布局盒多远；没藏起来过就是 None。"""
    if rec.get("hiddenRect") and rec.get("hiddenHome"):
        return round(max(abs(rec["hiddenRect"][k] - rec["hiddenHome"][k]) for k in ("l", "t", "w", "h")), 2)
    return None


def max_step_rate(rec):
    """逐帧采样里相邻两帧之间拉远卡挪得最快的速度（像素 / 毫秒）；采样时刻用 rAF 回调的时间戳。"""
    shown = rec.get("samples") or []
    worst = None
    for a, b in zip(shown, shown[1:]):
        if a.get("ts") is None or b.get("ts") is None or b["ts"] <= a["ts"]:
            continue
        rate = max(abs(b["rect"][k] - a["rect"][k]) for k in ("l", "t", "w", "h")) / (b["ts"] - a["ts"])
        worst = rate if worst is None else max(worst, rate)
    return None if worst is None else round(worst, 3)


def off_new_home(rec):
    """拉远卡藏起来那一刻离「新落点」（派发那一刻的布局盒再挪 24×3px）多远。"""
    if rec.get("hiddenRect") and rec.get("home0"):
        return round(away_from_new_home(rec["hiddenRect"], rec["home0"]), 2)
    return None


def glide_after_dispatch(rec):
    """派发之后卡上新建的 transform 动画（createdAfter）：正好一条时返回它，否则 None。"""
    made = rec.get("createdAfter") or []
    return made[0] if len(made) == 1 else None


def glide_life_ok(glide):
    """这条动画正常走完：浏览器派发的 finish 事件到了、finished 承诺兑现，没有在走完之前被取消。"""
    return bool(glide and glide["settled"] == "finished" and glide["finishedAt"] is not None
                and (glide["cancelledAt"] is None or glide["cancelledAt"] >= glide["finishedAt"]))


def glide_route(rec, glide):
    """派发之后新建的那条移动动画和逐帧采到的屏幕矩形对不对得上（不足两帧不判）。"""
    if not glide:
        return {"used": 0, "ok": False, "worst": None}
    route = retarget_route({"ready": {**rec, "retarget": glide}, "samples": rec["samples"]})
    return {"used": route.get("used", 0), "ok": bool(route.get("used", 0) < 2 or route.get("ok")), "worst": route.get("worst")}


def late_meta_verdict(rec, completed, info):
    """过了计划交棒、拉远片还在播时来 META（run_handoff_meta_retarget 的 replan / longFrame 模式）的判读。
    rest（场景造出来了）：启动走完（交棒完成、拉远卡藏起、常驻视频在播）；派发在计划交棒之后、拉远片播完之前，那一刻产品算出的
    「片子还剩多久」（leftAtDispatch）够走一段、离交棒的保险丝也够（roomAtDispatch）——和产品走重规划那一支的条件是同一条；
    派发那一刻还没交棒、拉远卡还显示着、离新落点至少 4px。
    ok：派发那一刻不跳位；换的是一条没有延迟、从当前位置通向布局盒的移动动画，时长不短于 60ms、走完不晚于拉远片播完
    （交棒那一刻卡片已经在落位上）、也不晚于交棒的保险丝（inTime）；同步路线对、逐帧路线采到两帧以上时也对；这条动画正常走完
    （lifeOk）；派发之后卡上没有别的 transform 动画、布局盒没挪；交棒不早于拉远片播完、不早于这条动画走完（handoffOk）；
    交棒那一刻这条动画已经走完（afterGlide，量的是 finish 事件的时刻）；逐帧采样里没有一步跳变（noStepJump）；
    最后一帧和藏起来那一刻都在落位上。"""
    v = meta_dispatch_common(rec)
    ended = rec.get("endedAt")
    at = rec.get("dispatchedAt")
    ready = ended is not None and at is not None and at >= 0
    left, room = rec.get("leftAtDispatch"), rec.get("roomAtDispatch")
    v["leftAtDispatch"] = left
    v["rest"] = bool(v["base"] and ready and completed and info["usePull"] and info["handoffStarted"] and info["pull"]["hidden"]
                     and not info["figureVideo"]["paused"] and not info["figureVideo"]["hidden"]
                     and at >= rec["planned"] and left is not None and room is not None and left >= 150 and room >= 60
                     and not rec["handoffStartedAtDispatch"] and not rec["pullHiddenAtDispatch"] and v["gap0"] >= 4)
    duration = v["duration"] or 0
    v["inTime"] = bool(ready and 60 <= duration and at + duration <= ended + 5 and at + duration <= rec["planned"] + 400)
    v["handoffOk"] = bool(ready and completed and rec["handoffAt"] >= ended - 20 and rec["handoffAt"] >= at + duration - 5)
    v["afterGlide"] = bool(ready and completed and rec.get("life", {}).get("finishedAt") is not None
                           and rec["handoffAt"] >= rec["life"]["finishedAt"] - 5)
    # 布局盒在派发那一刻换成了新落点，之后一直是它
    v["homeMoved"] = box_moved_to_new_home(rec)
    v["gapAtHide"] = hide_gap(rec)
    v["maxRate"] = max_step_rate(rec)
    v["noStepJump"] = v["maxRate"] is not None and v["maxRate"] <= STEP_RATE_MAX
    # 至少两帧路线证据：低帧率下采不到两帧时，逐帧路线那条等于没量——算场景没造出来，重来
    v["seen"] = v["routeUsed"] >= 2
    v["ok"] = bool(v["rest"] and v["noJump"] and v["shapeOk"] and v["inTime"] and v["scrubOk"] and v["lifeOk"]
                   and v["others"] == 0 and v["homeMoved"] and v["routeOk"] and v["handoffOk"] and v["afterGlide"]
                   and v["noStepJump"] and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5
                   and v["finalGap"] is not None and v["finalGap"] <= 2.5)
    return v


def late_meta_old_ok(v, rec):
    """反面对照「过了计划交棒仍按离计划交棒的剩余时间算」（算出 0）：场景造出来了；拉远卡一步跳到新落位（跳的量不小于派发那一刻
    离落点的差的八成）、没有建新的移动动画；拉远片播完照常交棒，最后一帧和藏起来那一刻都在新落位上，逐帧采样里没有别的移动。"""
    ended = rec.get("endedAt")
    return bool(v["rest"] and not v["noJump"] and v["jump"] >= 0.8 * v["gap0"] and rec.get("retarget") is None
                and ended is not None and rec["handoffAt"] >= ended - 20
                and v["finalGap"] is not None and v["finalGap"] <= 2.5 and v["others"] == 0
                and v["noStepJump"] and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5)


def late_meta_long_frame_old_ok(v, rec):
    """反面对照「交棒不等在途的移动动画」（长帧用例）：场景造出来了；派发那一刻不跳位、动画形状和时长都对、同步路线对、
    布局盒换成了新落点、交棒不早于片子播完、藏起来那一刻在落位上；只有「移动正常走完、交棒在它走完之后」拦得住——
    片子播完时它被取消（lifeOk 假、afterGlide 假），卡片一步跳到新落位（noStepJump 假）。"""
    return bool(v["rest"] and v["noJump"] and v["shapeOk"] and v["inTime"] and v["scrubOk"] and v["routeOk"]
                and v["homeMoved"] and v["handoffOk"] and v["others"] == 0
                and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5
                and v["finalGap"] is not None and v["finalGap"] <= 2.5
                and not v["lifeOk"] and not v["afterGlide"] and not v["noStepJump"])


def late_meta_skip_verdict(rec, completed, info, handoff_ms):
    """过了计划交棒、拉远片快播完时来 META（skipEnded 模式）的判读：产品算出来不够时间平滑收到，先不动；片子播完那一刻由交棒前的
    复核换一套落点、160ms 走到位再交棒。
    rest（场景造出来了）：启动走完（交棒完成、拉远卡藏起、常驻视频在播）；派发在计划交棒之后、片子播完之前，产品算出的
    「片子还剩多久」在 60～150ms 之间（不够走一段）；那一刻还没交棒、拉远卡还显示着、离新落点至少 4px。
    ok：派发那一刻不跳位、没有建移动动画；播完那一刻建了一条没有延迟、时长 160ms、从当前位置通向布局盒的移动动画，它正常走完、
    逐帧路线对；交棒不早于播完、也不早于它走完；最后一帧和藏起来那一刻都在新落位上。"""
    v = meta_dispatch_common(rec)
    at = rec.get("dispatchedAt")
    ended = rec.get("endedEventAt")
    left = rec.get("leftAtDispatch")
    v["leftAtDispatch"] = left
    v["rest"] = bool(v["base"] and completed and info["usePull"] and info["handoffStarted"] and info["pull"]["hidden"]
                     and not info["figureVideo"]["paused"] and not info["figureVideo"]["hidden"]
                     and at is not None and at >= rec["planned"] and left is not None and 60 <= left < 150
                     and ended is not None and ended - at >= 30
                     and not rec["handoffStartedAtDispatch"] and not rec["pullHiddenAtDispatch"] and v["gap0"] >= 4)
    v["noMoveAtDispatch"] = rec.get("retarget") is None
    made = rec.get("createdAfter") or []
    v["glideCount"] = len(made)
    glide = glide_after_dispatch(rec)
    v["glideOk"] = bool(glide and ended is not None and abs(glide["at"] - ended) <= 10 and glide["duration"] == handoff_ms
                        and (glide["delay"] or 0) == 0 and not retarget_shape_bad(glide))
    v["glideDone"] = glide_life_ok(glide)
    route = glide_route(rec, glide)
    v["routeOk"], v["routeUsed"] = route["ok"], route["used"]
    v["seen"] = v["routeUsed"] >= 2
    v["handoffAfterGlide"] = bool(glide and glide["finishedAt"] is not None and rec.get("handoffAt") is not None
                                  and rec["handoffAt"] >= max(ended or 0, glide["finishedAt"]) - 5)
    v["gapAtHide"] = hide_gap(rec)
    v["offNewHome"] = off_new_home(rec)
    v["ok"] = bool(v["rest"] and v["noJump"] and v["noMoveAtDispatch"] and v["glideOk"] and v["glideDone"] and v["routeOk"]
                   and v["handoffAfterGlide"] and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5
                   and v["offNewHome"] is not None and v["offNewHome"] <= 1.5
                   and v["finalGap"] is not None and v["finalGap"] <= 2.5 and v["others"] <= 1)
    return v


def late_meta_skip_old_ok(v, rec):
    """反面对照「不够时间时仍一步跳到新落位」：场景造出来了；派发那一刻一步跳到新落位（跳的量不小于派发那一刻离落点的差的八成）、
    没有建移动动画，播完那一刻也没有 160ms 的重规划；交棒不早于播完，最后一帧和藏起来那一刻都在新落位上。"""
    return bool(v["rest"] and not v["noJump"] and v["jump"] >= 0.8 * v["gap0"] and v["noMoveAtDispatch"]
                and not v["glideOk"] and v["glideCount"] == 0
                and rec.get("endedAt") is not None and rec["handoffAt"] >= rec["endedAt"] - 20
                and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5
                and v["offNewHome"] is not None and v["offNewHome"] <= 1.5
                and v["finalGap"] is not None and v["finalGap"] <= 2.5 and v["others"] <= 1)


def late_meta_fuse_verdict(rec, completed, info):
    """过了计划交棒、离交棒的保险丝不到 60ms 时来 META（skipFuse 模式）的判读：产品算出来不够时间平滑收到，先不动；保险丝到点、
    片子还没播完，按拉远失败处理——拉远卡溶接到常驻角色此刻的几何上（布局盒换成新落点），不带着旧几何溶完。
    rest（场景造出来了）：启动走完（拉远卡藏起、常驻视频在播、没再走真拉远）；派发在计划交棒后 345～380ms、片子还没播完，
    产品算出的 room < 60ms；保险丝在片子播完之前到点（片子被暂停，没有 ended）。
    ok：派发那一刻不跳位、没有建移动动画；保险丝那一刻不跳位（fuseJump：失败处理前后拉远卡的屏幕矩形）；之后只有一条 400ms 的
    收到落位动画、它正常走完、逐帧路线对；藏起来那一刻它和自己的布局盒重合、离新落点也在 1.5px 内；最后一帧在落位上。"""
    v = meta_dispatch_common(rec)
    at = rec.get("dispatchedAt")
    room = rec.get("roomAtDispatch")
    fuse_at = rec.get("fuseAt")
    v["roomAtDispatch"] = room
    v["rest"] = bool(v["base"] and completed and not info["usePull"] and info["pull"]["hidden"]
                     and not info["figureVideo"]["paused"] and not info["figureVideo"]["hidden"]
                     and at is not None and rec["planned"] + 345 <= at <= rec["planned"] + 380
                     and room is not None and room < 60
                     and not rec["handoffStartedAtDispatch"] and not rec["pullHiddenAtDispatch"] and v["gap0"] >= 4
                     and fuse_at is not None and rec["planned"] + 390 <= fuse_at <= rec["planned"] + 470
                     and rec.get("endedAt") is None and rec.get("endedEventAt") is None)
    v["noMoveAtDispatch"] = rec.get("retarget") is None
    v["fuseJump"] = (round(max(abs(rec["fuseBefore"][k] - rec["fuseAfter"][k]) for k in ("l", "t", "w", "h")), 2)
                     if rec.get("fuseBefore") and rec.get("fuseAfter") else None)
    made = rec.get("createdAfter") or []
    v["glideCount"] = len(made)
    glide = glide_after_dispatch(rec)
    v["glideOk"] = bool(glide and glide["duration"] == 400 and (glide["delay"] or 0) == 0 and not retarget_shape_bad(glide)
                        and fuse_at is not None and glide["at"] >= fuse_at - 30)
    v["glideDone"] = glide_life_ok(glide)
    route = glide_route(rec, glide)
    v["routeOk"], v["routeUsed"] = route["ok"], route["used"]
    v["seen"] = v["routeUsed"] >= 2
    v["gapAtHide"] = hide_gap(rec)
    v["offNewHome"] = off_new_home(rec)
    v["ok"] = bool(v["rest"] and v["noJump"] and v["noMoveAtDispatch"] and v["fuseJump"] is not None and v["fuseJump"] <= 1
                   and v["glideOk"] and v["glideDone"] and v["routeOk"] and v["others"] <= 1
                   and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5
                   and v["offNewHome"] is not None and v["offNewHome"] <= 1.5
                   and v["finalGap"] is not None and v["finalGap"] <= 2.5)
    return v


def late_meta_fuse_old_ok(v, rec):
    """反面对照「拉远失败时仍溶到旧的几何」：场景造出来了；派发那一刻不跳位也不建动画、保险丝那一刻不跳位、之后那条 400ms 的
    收到落位动画正常走完、逐帧路线对、藏起来那一刻它和自己的布局盒重合、最后一帧在落位上；只有「溶到此刻的落点」拦得住——
    藏起来那一刻离新落点还有测试挪的那 24px。"""
    return bool(v["rest"] and v["noJump"] and v["noMoveAtDispatch"] and v["fuseJump"] is not None and v["fuseJump"] <= 1
                and v["glideOk"] and v["glideDone"] and v["routeOk"] and v["others"] <= 1
                and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5
                and v["finalGap"] is not None and v["finalGap"] <= 2.5
                and v["offNewHome"] is not None and v["offNewHome"] >= 20)


def dissolve_meta_verdict(rec, completed, info, delay_ms, last_window=False):
    """拉远中途失败、溶接里来 META（fail_after 模式）的判读。
    rest（场景造出来了）：拉远失败走了溶接（启动走完：拉远卡藏起、常驻视频在播、没再走真拉远）；META 在失败后
    delay_ms − 20 ～ delay_ms + 70ms 派发（按溶接淡出动画自己的时钟定的时刻），那一刻溶接的淡出还在走（记下了它的进度）、
    拉远卡还显示着、离新落点至少 4px；淡出剩下的时间（400 − 进度）在 60ms 以上（last_window 为假）或不到 60ms
    （last_window 为真：按 60ms 的下限走，等移动走完才藏）。
    ok：派发那一刻不跳位；换的是一条没有延迟、从当前位置通向布局盒的移动动画，时长等于淡出剩下的时间（不足 60ms 按 60ms，
    DURATION_TOL_MS 内；durationOk）；同步路线对、逐帧路线采到两帧以上时也对；这条动画正常走完；派发之后卡上没有别的
    transform 动画；布局盒换成了新落点（和派发那一刻的布局盒差 24×3px，就是测试挪的量；landedOnNewHome）；拉远卡在这条
    动画走完之后才藏起（hiddenAfterGlide）、藏起来的时刻不早于淡出自己走完（hideLag）；藏起来那一刻它已经在新落位上
    （gapAtHide，藏起来的 setter 里同步读——逐帧采样的最后一帧至少早一帧，量不到走完那一刻）。"""
    v = meta_dispatch_common(rec)
    at = rec.get("dispatchedAt")
    ct = rec.get("dissolveCt")
    v["rest"] = bool(v["base"] and at is not None and completed and not info["usePull"] and info["pull"]["hidden"]
                     and not info["figureVideo"]["paused"] and not info["figureVideo"]["hidden"]
                     and rec.get("failedAt") is not None and delay_ms - 20 <= at - rec["failedAt"] <= delay_ms + 70
                     and ct is not None and not rec["usePullAtDispatch"]
                     and not rec["pullHiddenAtDispatch"] and v["gap0"] >= 4
                     and ((400 - ct <= 59) if last_window else (400 - ct >= 60)))
    duration = v["duration"] or 0
    v["durationOk"] = bool(duration and ct is not None
                           and abs(duration - max(60, 400 - ct)) <= DURATION_TOL_MS)
    v["landedOnNewHome"] = box_moved_to_new_home(rec)
    hidden = next((t for t, value in rec.get("hiddenChanges", []) if value and at is not None and t >= at), None)
    v["hiddenAfterGlide"] = hidden is not None and hidden >= at + duration - 5
    # 淡出自己走完（派发那一刻 + 它剩下的时间）到藏起来隔了多久：等移动走完时是 20ms 以上，不等时是 0 上下
    v["hideLag"] = round(hidden - (at + 400 - ct), 1) if hidden is not None and ct is not None else None
    v["gapAtHide"] = hide_gap(rec)
    v["ok"] = bool(v["rest"] and v["noJump"] and v["shapeOk"] and v["durationOk"] and v["scrubOk"] and v["lifeOk"]
                   and v["others"] == 0 and v["routeOk"] and v["landedOnNewHome"] and v["hiddenAfterGlide"]
                   and v["hideLag"] is not None and v["hideLag"] >= (10 if last_window else -15)
                   and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5)
    return v


def away_from_new_home(rect, home0):
    """一个屏幕矩形离「新落点」（派发那一刻的布局盒再挪 24×3px）多远。"""
    return max(abs(rect[k] - (home0[k] + d)) for k, d in (("l", 24), ("t", 3), ("w", 0), ("h", 0)))


def box_moved_to_new_home(rec):
    """派发之后逐帧采到的布局盒一直是新落点：派发那一刻的布局盒再挪 24×3px（测试挪的量），宽高不变。一帧都没采到时
    （淡出剩下的时间不到一帧、藏起来之前没有帧回调）用藏起来那一刻同步读到的布局盒——监听把布局盒换成了新落点的话它就是新落点，
    没换的话它就是旧落点。"""
    home0 = rec.get("home0") or {}
    shown = rec.get("samples") or []
    boxes = [x["home"] for x in shown] or ([rec["hiddenHome"]] if rec.get("hiddenHome") else [])
    return bool(boxes and home0 and all(
        abs(b["l"] - (home0["l"] + 24)) <= 1 and abs(b["t"] - (home0["t"] + 3)) <= 1
        and abs(b["w"] - home0["w"]) <= 0.5 and abs(b["h"] - home0["h"]) <= 0.5 for b in boxes))


def dissolve_meta_old_ok(v, rec):
    """反面对照「拉远失败的溶接期间不理 META」：场景造出来了；派发那一刻不跳（什么也没做）、卡上还是原来那条 400ms 的收到落位动画
    （没有按剩余时间换一条）、它正常走完、派发之后卡上没有别的 transform 动画；拉远卡照常在 400ms 后藏起，布局盒没换，却停在旧的
    几何上——藏起来那一刻它离新落点还有测试挪的那 24px（和自己的布局盒是对齐的，gapAtHide 很小；离的是新落点）。
    不拿两条当理由：「等移动走完才藏」（hiddenAfterGlide）——那条 400ms 的移动比 META 早 150ms 起跑，藏起来的时刻自然早于派发
    时刻 + 400ms；同步路线和逐帧路线——它们判的是「监听换上的新动画」（从派发那一刻的位置出发、通向新落点），卡上原有的这条是从
    更早的位置起跑的，套上去只会误判。"""
    off = off_new_home(rec)
    return bool(v["rest"] and v["noJump"] and v["shapeOk"] and v["lifeOk"] and v["others"] == 0
                and v["duration"] == 400 and not v["durationOk"] and not v["landedOnNewHome"]
                and v["gapAtHide"] is not None and v["gapAtHide"] <= 2.5 and off is not None and off >= 20)


def dissolve_meta_last_old_ok(v, rec):
    """反面对照「淡出剩下的时间不到 60ms 时不等移动走完就藏」：场景造出来了（那一刻淡出只剩不到 25ms：按 375ms 派发）；其余照常——不跳位、
    动画形状对、时长是 60ms、同步路线和逐帧路线对、动画正常走完、布局盒换成了新落点；只有「等移动走完才藏」拦得住：
    拉远卡在淡出走完时就被藏起（hiddenAfterGlide 假），那时它离落位还有好几像素（gapAtHide ≥ 5）。"""
    return bool(v["rest"] and v["noJump"] and v["shapeOk"] and v["durationOk"] and v["scrubOk"] and v["routeOk"] and v["lifeOk"]
                and v["others"] == 0 and v["landedOnNewHome"]
                and not v["hiddenAfterGlide"] and v["gapAtHide"] is not None and v["gapAtHide"] >= 5)


def second_home(home0):
    """第二次派发之后的新落点：第一次派发那一刻的布局盒再挪两档（测试挪的量 24×3px 的两倍）。"""
    return {"l": home0["l"] + 48, "t": home0["t"] + 6, "w": home0["w"], "h": home0["h"]}


def box_away(a, b):
    return max(abs(a[k] - b[k]) for k in ("l", "t", "w", "h"))


def second_move(rec):
    """第二次派发之后新建的 transform 动画（createdAfter 里建立时刻不早于第二次派发的那几条）：正好一条时返回它，否则 None；
    第二个返回值是条数（第二次派发之后又多了别的 transform 动画时大于 1）。不靠 createdAfter 的序号认——头一条是不是第一次派发
    建的，要看建立时刻。"""
    at2 = rec.get("dispatched2At")
    made = [m for m in rec.get("createdAfter") or [] if at2 is not None and m["at"] >= at2]
    return (made[0] if len(made) == 1 else None), len(made)


def second_route(rec):
    """第二次派发之后新建的那条移动动画的路线：同步路线（建立之后、首帧之前拨到 25% / 50% / 75% 各读一次）和逐帧路线
    （第二次派发之后的采样，至少两个读到进度才算量过）。起点取动画建立那一刻的屏幕矩形——不是第二次派发前后的读数：
    18d 里这条动画是第一条走完之后才建的，起点在第一处新落点上。"""
    second, _ = second_move(rec)
    out = {"scrubOk": False, "scrubWorst": None, "routeUsed": 0, "routeOk": False, "routeWorst": None, "advancing": False}
    if second is None or not rec.get("secondStart"):
        return out
    scrub = scrub_route(rec, retarget=second, reads=rec.get("scrub2"), start=rec["secondStart"])
    out.update(scrubOk=bool(scrub["ok"]), scrubWorst=scrub["worst"])
    route = retarget_route({"ready": {**rec, "retarget": second, "before": rec["secondStart"]},
                            "samples": [s for s in rec.get("samples") or [] if s.get("after2")]})
    out.update(routeUsed=int(route.get("used", 0)), routeOk=bool(route.get("ok")), routeWorst=route.get("worst"),
               advancing=bool(route.get("advancing")))
    return out


def second_meta_handoff_verdict(rec, completed, info, handoff_ms):
    """交棒在等移动走完时又来 META（常驻角色再换一次几何；run_handoff_meta_retarget 的 second_mode="ended"）：片子已经播完，
    META 监听算出来不够时间平滑收到、什么都不做——提交交棒前要复核落点，按交棒淡出的时长收到新落点再交棒。
    rest2（场景造出来了）：第一次派发的场景照旧（late_meta_verdict 的 rest）；第二次派发在片子播完（ended 事件）之后、
    交棒开始之前、第一条移动动画还在走（moveStateAt2 为 running）；那一刻布局盒是第一次派发换上的新落点、卡片还显示着。
    ok：第二次派发那一刻不跳位；之后卡上新建了恰好一条移动动画（时长等于交棒淡出、没有延迟、通向布局盒），它正常走完，
    卡片确实沿着它走（同步拨到 25% / 50% / 75% 的读数、至少两个读到进度的逐帧采样，都落在按它的缓动该在的位置上）；
    交棒不早于它走完；藏起来那一刻卡片和它的布局盒都在第二次的新落点上（home0 再挪 48×6px，1.5px 内）。"""
    v = late_meta_verdict(rec, completed, info)
    at2 = rec.get("dispatched2At")
    ended = rec.get("endedEventAt")
    home0 = rec.get("home0") or {}
    home1 = rec.get("home1") or {}
    v["at2"] = at2
    v["home1Ok"] = bool(home0 and home1 and box_away(home1, {"l": home0["l"] + 24, "t": home0["t"] + 3, "w": home0["w"],
                                                            "h": home0["h"]}) <= 1)
    v["rest2"] = bool(v["rest"] and at2 is not None and ended is not None and at2 >= ended
                      and not rec.get("handoffStartedAtDispatch2") and not rec.get("pullHiddenAtDispatch2")
                      and rec.get("moveStateAt2") == "running" and v["home1Ok"])
    v["jump2"] = round(box_away(rec["before2"], rec["after2"]), 3) if rec.get("before2") and rec.get("after2") else None
    second, count = second_move(rec)
    v["secondCount"] = count
    v["secondOk"] = bool(second and second["duration"] == handoff_ms and (second["delay"] or 0) == 0
                         and not retarget_shape_bad(second) and second["settled"] == "finished" and second["finishedAt"] is not None)
    r2 = second_route(rec)
    v["scrub2Ok"], v["scrub2Worst"] = r2["scrubOk"], r2["scrubWorst"]
    v["route2Used"], v["route2Ok"], v["route2Worst"] = r2["routeUsed"], r2["routeOk"], r2["routeWorst"]
    v["seen2"] = r2["advancing"]        # 逐帧路线至少两个读到进度、确实在往前走的采样，采不到算场景没造出来，重来
    v["handoffAfterSecond"] = bool(second and second.get("finishedAt") is not None and rec.get("handoffAt") is not None
                                   and rec["handoffAt"] >= second["finishedAt"] - 5)
    v["off2"] = round(box_away(rec["hiddenRect"], second_home(home0)), 2) if rec.get("hiddenRect") and home0 else None
    v["box2"] = round(box_away(rec["hiddenHome"], second_home(home0)), 2) if rec.get("hiddenHome") and home0 else None
    v["ok"] = bool(v["rest2"] and v["seen"] and v["jump2"] is not None and v["jump2"] <= 1 and v["secondOk"]
                   and v["scrub2Ok"] and v["seen2"] and v["route2Ok"]
                   and v["handoffAfterSecond"] and v["off2"] is not None and v["off2"] <= 1.5
                   and v["box2"] is not None and v["box2"] <= 1.5)
    return v


def second_meta_handoff_old_ok(v, rec):
    """反面对照「提交交棒前不复核落点」：场景造出来了；第二次派发那一刻不跳位、也不建动画；第一条移动动画走完就交棒；
    藏起来那一刻卡片在自己的布局盒上（和旧落点重合），却离第二次的新落点还有测试挪的那 24px——只有「复核落点」这一组拦得住。"""
    life = rec.get("life") or {}
    return bool(v["rest2"] and v["seen"] and v["jump2"] is not None and v["jump2"] <= 1 and v["secondCount"] == 0
                and life.get("settled") == "finished" and life.get("finishedAt") is not None
                and rec.get("handoffAt") is not None and rec["handoffAt"] >= life["finishedAt"] - 5
                and v["gapAtHide"] is not None and v["gapAtHide"] <= 1.5
                and v["off2"] is not None and v["off2"] >= 20)


def second_meta_handoff_detour_ok(v, rec):
    """反面对照「第二次的重规划中途绕路」（起点、终点、时长都对，只有路线不对）：场景造出来了；不跳位，动画的时长 / 形状 / 结局照常，
    逐帧路线采到了两帧以上；交棒不早于它走完，藏起来那一刻在第二次的新落点上——只有「同步路线」和「逐帧路线」两条不过，
    而且两条都是量到了、偏得明显（各 3px 以上）才算被拦下：没量到（读数凑不满、采样没往前走）和判不过要分开。"""
    return bool(v["rest2"] and v["seen"] and v["jump2"] is not None and v["jump2"] <= 1 and v["secondOk"]
                and v["handoffAfterSecond"] and v["off2"] is not None and v["off2"] <= 1.5
                and v["box2"] is not None and v["box2"] <= 1.5 and v["seen2"]
                and not v["scrub2Ok"] and not v["route2Ok"] and far_off(v))


def far_off(v):
    """两条路线都量到了、都偏得明显：同步读数凑满了三个（worst 有值）、逐帧采样确实在往前走（seen2，worst 有值），各在 3px 以上。"""
    return bool(v["scrub2Worst"] is not None and v["scrub2Worst"] >= 3
                and v["route2Worst"] is not None and v["route2Worst"] >= 3)


def second_meta_dissolve_verdict(rec, completed, info, delay_ms):
    """溶接的淡出已经走完、卡上那条 60ms 的移动还在走时又来 META（常驻角色再换一次几何；second_mode="dissolveDone"）：
    旧移动被取消、换上一条新的 60ms 移动；拉远卡要等新的那条走完才藏。
    rest2（场景造出来了）：第一次派发的场景照旧（dissolve_meta_verdict 的 rest，last_window）；第二次派发在淡出走完之后
    （fadeStateAt2 为 finished）、第一条移动还在走（moveStateAt2 为 running）、卡片还显示着。
    ok：第二次派发不跳位；之后新建了恰好一条 60ms 的移动，它正常走完，卡片确实沿着它走（同步路线 + 至少两个读到进度的
    逐帧采样）；拉远卡在它走完之后才藏起；藏起来那一刻卡片和它的布局盒都在第二次的新落点上（1.5px 内）。"""
    v = dissolve_meta_verdict(rec, completed, info, delay_ms, last_window=True)
    at2 = rec.get("dispatched2At")
    home0 = rec.get("home0") or {}
    v["at2"] = at2
    v["rest2"] = bool(v["rest"] and at2 is not None and rec.get("fadeStateAt2") == "finished"
                      and rec.get("moveStateAt2") == "running" and not rec.get("pullHiddenAtDispatch2"))
    v["jump2"] = round(box_away(rec["before2"], rec["after2"]), 3) if rec.get("before2") and rec.get("after2") else None
    second, count = second_move(rec)
    v["secondCount"] = count
    v["secondOk"] = bool(second and second["duration"] == 60 and (second["delay"] or 0) == 0 and not retarget_shape_bad(second)
                         and second["settled"] == "finished" and second["finishedAt"] is not None)
    r2 = second_route(rec)
    v["scrub2Ok"], v["scrub2Worst"] = r2["scrubOk"], r2["scrubWorst"]
    v["route2Used"], v["route2Ok"], v["route2Worst"] = r2["routeUsed"], r2["routeOk"], r2["routeWorst"]
    v["seen2"] = r2["advancing"]        # 逐帧路线至少两个读到进度、确实在往前走的采样，采不到算场景没造出来，重来
    hidden = next((t for t, value in rec.get("hiddenChanges", []) if value and at2 is not None and t >= at2), None)
    v["hiddenAt2"] = hidden
    v["hiddenAfterSecond"] = bool(second and second.get("finishedAt") is not None and hidden is not None
                                  and hidden >= second["finishedAt"] - 5)
    v["off2"] = round(box_away(rec["hiddenRect"], second_home(home0)), 2) if rec.get("hiddenRect") and home0 else None
    v["box2"] = round(box_away(rec["hiddenHome"], second_home(home0)), 2) if rec.get("hiddenHome") and home0 else None
    v["ok"] = bool(v["rest2"] and v["jump2"] is not None and v["jump2"] <= 1 and v["secondOk"] and v["scrub2Ok"]
                   and v["seen2"] and v["route2Ok"] and v["hiddenAfterSecond"]
                   and v["off2"] is not None and v["off2"] <= 1.5 and v["box2"] is not None and v["box2"] <= 1.5)
    return v


def second_meta_dissolve_old_ok(v, rec):
    """反面对照「淡出走完后只等当时那条移动动画」：场景造出来了；第二次派发不跳位、之后新建了一条 60ms 的移动并正常走完；
    只有「等新的那条走完才藏」拦得住：旧移动一被取消拉远卡就被藏起（早于新移动走完），那时它离第二次的新落点还有 20px 以上。
    其余照常：新换的那条 60ms 移动建了、也只建了它一条、时长形状结局都对，布局盒在第二次的新落点上。不拿路线当理由：
    这个对照里卡片在第二次派发的那一刻就被藏起，那条新动画的路线量不到（同步读数读到的是隐藏元素的空矩形、逐帧采样当场停）。"""
    return bool(v["rest2"] and v["jump2"] is not None and v["jump2"] <= 1 and v["secondOk"]
                and v["box2"] is not None and v["box2"] <= 1.5
                and not v["hiddenAfterSecond"] and v["off2"] is not None and v["off2"] >= 20)


def second_meta_dissolve_detour_ok(v, rec):
    """反面对照「淡出走完后换上的那条移动中途绕路」（起点、终点、时长都对，只有路线不对）：场景造出来了；不跳位，动画的时长 / 形状 /
    结局照常，逐帧路线采到了两帧以上；拉远卡等它走完才藏，藏起来那一刻在第二次的新落点上、布局盒也在——只有「同步路线」和
    「逐帧路线」两条不过，而且都是量到了、偏得明显（各 3px 以上）才算被拦下。"""
    return bool(v["rest2"] and v["jump2"] is not None and v["jump2"] <= 1 and v["secondOk"] and v["hiddenAfterSecond"]
                and v["off2"] is not None and v["off2"] <= 1.5 and v["box2"] is not None and v["box2"] <= 1.5
                and v["seen2"] and not v["scrub2Ok"] and not v["route2Ok"] and far_off(v))


def scrub_route(rec, retarget=None, reads=None, start=None):
    """派发之后、同一个任务里把监听到的那条移动动画依次拨到 25% / 50% / 75%（run_handoff_meta_retarget 的 scrub），
    同步读拉远卡的屏幕矩形：每一处都要落在「按这条动画登记的缓动，它此刻该在的位置」1.5px 内——拉远卡确实沿着这条动画走
    （同步读数没有帧对齐的误差，容差比逐帧路线的 2.5px 收得紧；19px 的行程按线性而不是 ease-in-out 走，三点里最大偏 2.3px，
    2.5px 是拦不住的）。
    同步做，不经过一帧、不画出来，不受帧时长影响；只证明不了真实时间线上一帧一帧怎么走（那是逐帧路线 route 的事，
    采到两帧以上时也判）。
    retarget / reads / start 不传时是第一次派发那条；第二次派发之后新建的那条由 second_route 传 retarget2 / scrub2 / secondStart。"""
    ret = rec.get("retarget") or {} if retarget is None else retarget
    reads = rec.get("scrub") or [] if reads is None else reads
    base = rec["before"] if start is None else start
    out = {"points": len(reads), "worst": None, "ok": False}
    curve = easing_curve(ret.get("easing"))
    duration = ret.get("duration") or 0
    # 三个读数必须正好落在 25% / 50% / 75% 上：少记一个、或记错位置，证明力会悄悄退化成「派发那一刻没跳」
    if len(reads) != 3 or duration <= 0 or curve is None or retarget_shape_bad(ret):
        return out
    if any(abs(s["ct"] - duration * f) > 0.01 for s, f in zip(reads, (0.25, 0.5, 0.75))):
        return out
    worst = 0.0
    for s in reads:
        e = curve(s["ct"] / duration)
        for k in ("l", "t", "w", "h"):
            worst = max(worst, abs(base[k] + (s["home"][k] - base[k]) * e - s["rect"][k]))
    out.update(worst=round(worst, 2), ok=worst <= 1.5)
    return out


def run_handoff_meta_retarget(browser, url, watch, js_source=None, delay_ms=80, at_planned=None, fail_after=None,
                              late_mode="clock", stall_after_ms=0, second_mode=None, second_ms=20):
    """ended 后 delay_ms 毫秒再派发 META，返回重规划窗口与交棒是否完成。
    派发前后拉远卡的屏幕矩形同步读（派发那一刻跳没跳，不靠下一帧）；监听跑完之后卡上那条新建的 transform 动画的时序；
    之后逐帧的屏幕矩形和离布局盒的差（到藏起为止）；提交交棒的时刻（handoffAt）；藏起来那一刻它离自己的布局盒多远。
    另几种触发：
      at_planned + late_mode="clock"——过了计划交棒 at_planned 毫秒、拉远片还在播时派发（记下拉远片播完的时刻；派发前片子已经
        播完就是场景没造出来，dispatchedAt 记成 −1）；
      late_mode="replan" / "longFrame" / "skipEnded"——同样过了计划交棒 20ms，但按拉远片此刻还剩多久（left）挑派发的时刻：
        180～320ms（够走一段）/ 290～420ms（够走一段，且拖长主线程之后片子才播完）/ 60～140ms（不够走一段）；
      late_mode="skipFuse"——计划交棒后 345～380ms（离交棒的保险丝不到 60ms）派发；窗口过去了没派发成就是场景没造出来；
      fail_after——拉远开始 fail_after 毫秒后（移动已经在走）给拉远片派发 error，等溶接的淡出动画自己走到 delay_ms（按它自己的
        时钟，不按墙钟——拉远卡一显示常有长帧）再派发 META（记下溶接淡出动画此刻的进度）。
    stall_after_ms——派发之后当场把主线程拖长这么久：移动动画要到下一帧才起步，起步就晚了。
      second_mode="ended"——片子播完（ended 事件）之后 second_ms 毫秒再派发一次 META，常驻角色的几何再挪一档（+48×6px）：交棒在等
        移动走完时又来 META；second_mode="dissolveDone"——溶接的淡出已经走完、卡上那条 60ms 的移动还在走时再派发一次。第二次派发
        前后的屏幕矩形（before2 / after2）、那一刻的布局盒（home1）、卡上那条移动和溶接淡出的状态（moveStateAt2 / fadeStateAt2）
        都记下来；之后新建的动画照常记进 createdAfter。第二次派发之后新建的第一条 transform 动画另记 retarget2（时序）、
        secondStart（建立那一刻的屏幕矩形）、scrub2（建立之后、首帧之前拨到 25% / 50% / 75% 的同步读数），之后的逐帧采样
        （after2 为真的那些）读的是它的进度。
    派发那一刻产品算出的「片子还剩多久」和「离交棒的保险丝还剩多久」记在 leftAtDispatch / roomAtDispatch（startup.js 里的
    HANDOFF_FUSE 是 400，改它要同步改这里）；派发之后卡上新建的每条 transform 动画记在 createdAfter 里（建立的时刻、时序、
    走完 / 被取消的时刻）；skipFuse 模式还记保险丝到点的时刻（usePull 变假，下一帧才看得到）和那一刻前后拉远卡的屏幕矩形
    （失败处理里 pause() 拉远片时读前、收到落位的动画建完读后）。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    if js_source is not None:
        page.route("**/startup.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=js_source))
    try:
        page.goto(url, wait_until="load")
        page.evaluate(r"""([delayMs, atPlanned, failAfter, lateMode, stallAfterMs, secondMode, secondMs]) => {
          const desc = Object.getOwnPropertyDescriptor(window.stepStage, 'displayRect');
          const original = desc.get;
          Object.defineProperty(window.stepStage, 'displayRect', { configurable: true, get() {
            const r = original.call(window.stepStage);
            // true 是第一档（+24×3px）；第二次派发前设成 2：再挪一档（+48×6px）
            const n = window.__shiftHandoffHome === true ? 1 : (Number(window.__shiftHandoffHome) || 0);
            return n ? { ...r, left: r.left + 24 * n, top: r.top + 3 * n } : r;
          } });
          const S = window.stepStartup;
          const rec = window.__handoffMeta = { endedAt: null, endedEventAt: null, dispatchedAt: null, delta: null,
            planned: S.T.pullOut[0], failedAt: null, missed: null, dissolveCt: null, usePullAtDispatch: null, hiddenChanges: [],
            createdAfter: [], fuseAt: null, fuseBefore: null, fuseAfter: null, leftAtDispatch: null, roomAtDispatch: null,
            moveStartSeen: null, handoffStartedAtDispatch: null, pullHiddenAtDispatch: null, samples: [],
            dispatched2At: null, before2: null, after2: null, home1: null, handoffStartedAtDispatch2: null,
            pullHiddenAtDispatch2: null, moveStateAt2: null, fadeStateAt2: null,
            retarget2: null, scrub2: null, secondStart: null };
          const card = document.querySelector('#startupPull'), v = document.querySelector('#startupPullVideo');
          const rect = (el) => { const r = el.getBoundingClientRect(); return { l: r.left, t: r.top, w: r.width, h: r.height }; };
          const away = (a, b) => Math.max(Math.abs(a.l - b.l), Math.abs(a.t - b.t), Math.abs(a.w - b.w), Math.abs(a.h - b.h));
          v.addEventListener('ended', () => {
            rec.endedEventAt = performance.now() - S.startedAt;
            // 交棒在等移动走完时再派发一次 META（常驻角色再换一次几何）：片子已经播完，监听算出来不够时间平滑收到
            if (secondMode === 'ended') setTimeout(() => { window.__shiftHandoffHome = 2; fire2(); }, secondMs);
          });
          // 拉远卡每一次显示 / 隐藏的时刻（溶接走完才藏）：换 hidden 的读写器，同步记
          const hdesc = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'hidden');
          Object.defineProperty(card, 'hidden', { configurable: true, get() { return hdesc.get.call(this); },
            set(value) {
              // 藏起来那一刻它和自己的布局盒重合到什么程度：同步读（逐帧采样的最后一帧至少早一帧）
              if (value) {
                const r = card.getBoundingClientRect(), b = card.offsetParent.getBoundingClientRect();
                rec.hiddenRect = { l: r.left, t: r.top, w: r.width, h: r.height };
                rec.hiddenHome = { l: b.left + card.offsetLeft, t: b.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight };
              }
              hdesc.set.call(this, value);
              rec.hiddenChanges.push([Math.round(performance.now() - S.startedAt), Boolean(value)]);
            } });
          let move = null;
          let move2 = null;       // 第二次派发之后新建的那条移动动画：之后的逐帧采样改读它
          const moves = () => card.getAnimations().filter((a) => a.effect.getKeyframes().some((k) => k.transform !== undefined));
          // 派发之前卡上已有的 transform 动画（已经走完的那条收到落位）：之后新建的才算监听建的
          const before = new Set();
          // 记下卡上每条 transform 动画建立的时钟时刻：判「换的那条动画的时长 = 原重规划剩下的时间」要用
          const born = new WeakMap();
          const origAnimate = Element.prototype.animate;
          Element.prototype.animate = function (keyframes, options) {
            const anim = origAnimate.call(this, keyframes, options);
            if (this === card && Array.isArray(keyframes) && keyframes.some((k) => k.transform !== undefined)) {
              const at = performance.now() - S.startedAt;
              born.set(anim, performance.now());
              if (rec.dispatchedAt !== null) {
                const timing = anim.effect.getTiming(), kfs = anim.effect.getKeyframes();
                const entry = { at, duration: timing.duration, delay: timing.delay, easing: String(timing.easing), rate: anim.playbackRate,
                  from: kfs[0].transform, to: kfs[kfs.length - 1].transform, finishedAt: null, cancelledAt: null, settled: null };
                rec.createdAfter.push(entry);
                anim.addEventListener('finish', (e) => { if (e.isTrusted) entry.finishedAt = performance.now() - S.startedAt; });
                anim.addEventListener('cancel', (e) => { if (e.isTrusted) entry.cancelledAt = performance.now() - S.startedAt; });
                anim.finished.then(() => { entry.settled = 'finished'; }, () => { entry.settled = 'cancelled'; });
                // 第二次派发之后新建的那条移动动画：记它的时序，并在建立它的那个任务结束时（首帧之前）把它依次拨到 25% / 50% / 75%
                // 同步读屏幕矩形。只记第一条：之后又建了别的 transform 动画时由判读按条数判不对
                if (rec.dispatched2At !== null && at >= rec.dispatched2At) {
                  move2 = anim;
                  queueMicrotask(() => {
                    if (rec.retarget2) return;
                    const timing2 = anim.effect.getTiming(), kfs2 = anim.effect.getKeyframes();
                    rec.retarget2 = { duration: timing2.duration, delay: timing2.delay, easing: String(timing2.easing), rate: anim.playbackRate,
                      from: kfs2[0].transform, to: kfs2[kfs2.length - 1].transform };
                    // 卡片已经藏起（对照里旧移动一被取消就藏）：隐藏元素的矩形读不出路线，不拨它
                    if (card.hidden || !card.offsetParent) { rec.scrub2 = null; return; }
                    // 起点取动画建立那一刻的位置（它还在第 0 帧）：不是第二次派发前后的读数——18d 里这条动画是第一条走完之后才建的
                    rec.secondStart = rect(card);
                    rec.scrub2 = [];
                    const total2 = timing2.duration, was2 = anim.currentTime;
                    try {
                      [0.25, 0.5, 0.75].forEach((f) => {
                        anim.currentTime = total2 * f;
                        const base = card.offsetParent.getBoundingClientRect();
                        rec.scrub2.push({ ct: anim.currentTime, rect: rect(card),
                          home: { l: base.left + card.offsetLeft, t: base.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight } });
                      });
                    } finally {
                      // 中途读不出（抛了异常）也要把进度拨回去，别把这条动画留在半路
                      anim.currentTime = Number.isFinite(was2) ? was2 : 0;
                    }
                  });
                }
                // 保险丝到点（拉远失败）建的「收到落位」动画：建完这一刻的屏幕矩形（失败处理已经把布局盒换成了此刻的落点）
                if (rec.fuseBefore && !rec.fuseAfter) rec.fuseAfter = rect(card);
              }
            }
            return anim;
          };
          // 拉远失败处理里 pause() 拉远片的那一刻：拉远卡还在失败前的位置
          const origPause = HTMLMediaElement.prototype.pause;
          HTMLMediaElement.prototype.pause = function () {
            if (this === v && rec.dispatchedAt !== null && rec.failedAt === null && !card.hidden && !rec.fuseBefore) rec.fuseBefore = rect(card);
            return origPause.call(this);
          };
          const tick = () => {
            if (!v.ended) { requestAnimationFrame(tick); return; }
            rec.endedAt = performance.now() - S.startedAt;
            setTimeout(fire, delayMs);
          };
          // 拉远中途失败：等拉远卡的移动开始之后再派发 error，等溶接的淡出动画自己走到 delayMs 再派发 META
          const failTick = () => {
            if (performance.now() - S.startedAt < S.T.pullAt + failAfter) { requestAnimationFrame(failTick); return; }
            rec.failedAt = performance.now() - S.startedAt;
            v.dispatchEvent(new Event('error'));
            // 失败处理按旧的几何做完它的事，之后再把常驻角色的几何挪开
            window.__shiftHandoffHome = true;
            const dissolveTick = () => {
              const fades = card.getAnimations().filter((a) => Number(a.effect.getTiming().duration) === 400
                && a.effect.getKeyframes().some((k) => k.opacity !== undefined));
              if (fades.length && Number(fades[fades.length - 1].currentTime) >= delayMs) {
                fire();
                if (secondMode === 'dissolveDone') requestAnimationFrame(secondTick);
                return;
              }
              requestAnimationFrame(dissolveTick);
            };
            requestAnimationFrame(dissolveTick);
          };
          // 过了计划交棒、拉远片还在播：派发。clock 按墙钟；其余按片子此刻还剩多久（left）挑时刻
          const lateTick = () => {
            if (v.ended) { rec.missed = 'ended'; rec.dispatchedAt = -1; return; }
            const e = performance.now() - S.startedAt, planned = S.T.pullOut[0];
            const left = (v.duration - v.currentTime) / v.playbackRate * 1000;
            let go = false;
            if (lateMode === 'clock') go = e >= planned + atPlanned;
            else if (lateMode === 'replan') go = e >= planned + 20 && left >= 180 && left <= 320;
            else if (lateMode === 'longFrame') go = e >= planned + 20 && left >= 290 && left <= 420;
            else if (lateMode === 'skipEnded') go = e >= planned + 20 && left >= 60 && left <= 140;
            else if (lateMode === 'skipFuse') {
              if (e > planned + 380) { rec.missed = 'window'; rec.dispatchedAt = -1; return; }
              go = e >= planned + 345;
            }
            if (!go) { requestAnimationFrame(lateTick); return; }
            fire();
          };
          const endedWatch = () => {
            if (v.ended) { if (rec.endedAt === null) rec.endedAt = performance.now() - S.startedAt; return; }
            requestAnimationFrame(endedWatch);
          };
          // 保险丝到点的时刻：usePull 变假（拉远失败处理），下一帧才看得到
          const fuseWatch = () => {
            if (rec.fuseAt === null && !S.usePull) rec.fuseAt = performance.now() - S.startedAt;
            if (rec.fuseAt === null || !card.hidden) requestAnimationFrame(fuseWatch);
          };
          const fire = () => {
              rec.dispatchedAt = performance.now() - S.startedAt;
              rec.delta = rec.endedAt === null ? null : rec.dispatchedAt - rec.endedAt;
              rec.handoffStartedAtDispatch = S.handoffStarted;
              rec.usePullAtDispatch = S.usePull;
              // 产品这一刻算出的「片子还剩多久」和「离交棒的保险丝还剩多久」（HANDOFF_FUSE = 400）：判场景用，
              // 和产品走哪一支是同一条算式
              const leftNow = (v.duration - v.currentTime) / v.playbackRate * 1000;
              rec.leftAtDispatch = Number.isFinite(leftNow) ? leftNow : null;
              rec.roomAtDispatch = Number.isFinite(leftNow) ? Math.min(leftNow - 60, S.T.pullOut[0] + 400 - rec.dispatchedAt) : null;
              // 溶接的淡出动画此刻走到了哪里（拉远中途失败的用例：换的那条移动动画的时长要等于它剩下的时间）
              const dissolves = card.getAnimations().filter((a) => Number(a.effect.getTiming().duration) === 400
                && a.effect.getKeyframes().some((k) => k.opacity !== undefined));
              rec.dissolveCt = dissolves.length ? Number(dissolves[dissolves.length - 1].currentTime) : null;
              rec.pullHiddenAtDispatch = card.hidden;
              // 派发那一刻（同步）离布局盒多远：不拿之后的第一帧当「一开始的差」，长帧下那时动画已经走出去一截
              // 派发之前（同步）原重规划动画还在：记它建立的时钟时刻、延迟、时长，和这一刻的时钟——剩下的时间由此算
              rec.dispatchClock = performance.now();
              const waiting = moves();
              // 派发之前已经走完的 transform 动画（起手时建的收到落位，fill:forwards 留在卡上）：之后新建的才算监听建的。
              // 还在走的不算——监听没动它时，它就是「卡上那条」（交棒前复核的 160ms、失败后那条 400ms 的收到落位）
              waiting.forEach((a) => { if (a.playState === "finished") before.add(a); });
              const prior = waiting.length ? waiting[waiting.length - 1] : null;
              rec.prior = prior ? { createdAt: born.get(prior) === undefined ? null : born.get(prior),
                duration: prior.effect.getTiming().duration, delay: prior.effect.getTiming().delay } : null;
              const base0 = card.offsetParent.getBoundingClientRect();
              const home0 = { l: base0.left + card.offsetLeft, t: base0.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight };
              rec.home0 = home0;
              rec.gap0 = away(rect(card), home0);
              rec.before = rect(card);
              dispatchEvent(new CustomEvent('stepcode:meta', { detail: { reason: 'handoff-retarget-test' } }));
              // 监听已经跑完，同步读：跳位在这里量
              rec.after = rect(card);
              rec.handoffStartedAfterDispatch = S.handoffStarted;
              const m = moves().filter((a) => !before.has(a));
              move = m.length ? m[m.length - 1] : null;
              if (move) {
                const timing = move.effect.getTiming(), kfs = move.effect.getKeyframes();
                rec.retarget = { duration: timing.duration, delay: timing.delay, easing: String(timing.easing), rate: move.playbackRate,
                  from: kfs[0].transform, to: kfs[kfs.length - 1].transform };
              } else rec.retarget = null;
              // 派发之后、同一个任务里把这条动画依次拨到 25% / 50% / 75%，同步读拉远卡的屏幕矩形（不经过一帧、不画出来）：
              // 每一处都要落在按它登记的缓动该在的位置上——拉远卡确实沿着这条动画走。读完拨回原处
              rec.scrub = [];
              if (move) {
                const total = move.effect.getTiming().duration, was = move.currentTime;
                [0.25, 0.5, 0.75].forEach((f) => {
                  move.currentTime = total * f;
                  const base = card.offsetParent.getBoundingClientRect();
                  rec.scrub.push({ ct: move.currentTime, rect: rect(card),
                    home: { l: base.left + card.offsetLeft, t: base.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight } });
                });
                move.currentTime = Number.isFinite(was) ? was : 0;
              }
              // 这条动画后来是正常走完的，还是在走完之前就被取消（取消之后把卡片直接设到落位，同步路线量不出来）
              rec.life = { finished: false, cancelled: false, settled: null };
              if (move) {
                // 只认浏览器派发的事件（isTrusted）；另外看它自己的 finished 承诺——走完才兑现、被取消就拒绝
                move.addEventListener('finish', (e) => { if (e.isTrusted) { rec.life.finished = true; rec.life.finishedAt = performance.now() - S.startedAt; } });
                move.addEventListener('cancel', (e) => { if (e.isTrusted) { rec.life.cancelled = true; rec.life.cancelledAt = performance.now() - S.startedAt; } });
                move.finished.then(() => { rec.life.settled = 'finished'; }, () => { rec.life.settled = 'cancelled'; });
              }
              // 派发之后卡上除它之外还有几条新建的 transform 动画
              const others = () => moves().filter((a) => a !== move && a !== move2 && !before.has(a)).length;
              const sample = (ts) => {
                if (card.hidden) return;
                const base = card.offsetParent.getBoundingClientRect();
                const home = { l: base.left + card.offsetLeft, t: base.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight };
                const q = rect(card);
                // 派发那一刻没有新建动画的几种触发：之后新建的那条（交棒前的复核 / 保险丝后的收到落位）也算进逐帧路线。
                // 第二次派发之后新建的那条（move2）优先：第一次派发那条之后不是卡片在走的动画，它的进度不再代表路线
                const live = move2 || move || moves().filter((a) => !before.has(a)).pop() || null;
                if (move && rec.moveStartSeen === null && typeof move.startTime === 'number') rec.moveStartSeen = performance.now() - S.startedAt;
                rec.samples.push({ t: Math.round(performance.now() - S.startedAt), ts, rect: q, home, gap: away(q, home),
                  ct: live ? live.currentTime : null, state: live ? live.playState : null, others: others(), after2: move2 !== null });
                requestAnimationFrame(sample);
              };
              requestAnimationFrame(sample);
              // 派发之后当场把主线程拖长：移动动画要到下一帧才起步，起步就晚了
              if (stallAfterMs > 0) { const until = performance.now() + stallAfterMs; while (performance.now() < until) { /* 占住主线程 */ } }
          };
          // 第二次派发（second_mode）：常驻角色再换一次几何（__shiftHandoffHome = 2）。只记派发前后的屏幕矩形、那一刻的布局盒、
          // 卡上那条移动动画 / 溶接淡出的状态；之后新建的动画由上面的 animate 钩子记进 createdAfter
          const fire2 = () => {
            rec.dispatched2At = performance.now() - S.startedAt;
            rec.handoffStartedAtDispatch2 = S.handoffStarted;
            rec.pullHiddenAtDispatch2 = card.hidden;
            const live = move || moves().filter((a) => !before.has(a)).pop() || null;
            rec.moveStateAt2 = live ? live.playState : null;
            const fades = card.getAnimations().filter((a) => Number(a.effect.getTiming().duration) === 400
              && a.effect.getKeyframes().some((k) => k.opacity !== undefined));
            rec.fadeStateAt2 = fades.length ? fades[fades.length - 1].playState : null;
            const base = card.offsetParent.getBoundingClientRect();
            rec.home1 = { l: base.left + card.offsetLeft, t: base.top + card.offsetTop, w: card.offsetWidth, h: card.offsetHeight };
            rec.before2 = rect(card);
            dispatchEvent(new CustomEvent('stepcode:meta', { detail: { reason: 'handoff-retarget-test-2' } }));
            rec.after2 = rect(card);
          };
          const secondTick = () => {
            // 溶接的淡出已经走完、卡上那条 60ms 的移动还在走：这时再派发一次
            const fades = card.getAnimations().filter((a) => Number(a.effect.getTiming().duration) === 400
              && a.effect.getKeyframes().some((k) => k.opacity !== undefined));
            const fade = fades.length ? fades[fades.length - 1] : null;
            const mv = moves().filter((a) => !before.has(a)).pop() || null;
            if (fade && fade.playState === 'finished' && mv && mv.playState === 'running') { window.__shiftHandoffHome = 2; fire2(); return; }
            if (!card.hidden) requestAnimationFrame(secondTick);
          };
          if (failAfter !== null) requestAnimationFrame(failTick);
          else if (atPlanned !== null || lateMode === 'skipFuse') {
            requestAnimationFrame(endedWatch); requestAnimationFrame(lateTick);
            if (lateMode === 'skipFuse') requestAnimationFrame(fuseWatch);
          }
          else requestAnimationFrame(tick);
        }""", [delay_ms, at_planned, fail_after, late_mode, stall_after_ms, second_mode, second_ms])
        if fail_after is None:
            planned = page.evaluate("window.stepStartup.T.pullOut[0]")
            page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                                   arg=planned - 150, timeout=15000)
            page.evaluate("window.__shiftHandoffHome = true")
        # 拉远中途失败那一对要等拉远开始、移动走起来才派发（启动开始后六秒多），等派发的上限放宽
        page.wait_for_function("() => window.__handoffMeta && window.__handoffMeta.dispatchedAt !== null",
                               timeout=5000 if fail_after is None else 15000, polling="raf")
        if second_mode is not None:
            try:
                page.wait_for_function("() => window.__handoffMeta.dispatched2At !== null", timeout=1500, polling="raf")
            except PWTimeout:
                pass
        try:
            page.wait_for_function("""() => {
              const p = document.querySelector('#startupPull'), v = document.querySelector('#figureVideo');
              return p.hidden && !v.paused && v.currentTime > 0;
            }""", timeout=2500, polling="raf")
            completed = True
        except PWTimeout:
            completed = False
        # 拉远卡藏起来之后，卡上新建的动画可能还要再走一小段（400ms 的收到落位比淡出晚一帧起步；60ms 的下限比剩下的淡出时间长）：
        # 等它们各自有了结局（走完 / 被取消）再读记录，否则读到的是「还没走完」
        try:
            page.wait_for_function("""() => { const r = window.__handoffMeta;
              return r.createdAfter.every((e) => e.settled !== null) && (r.retarget === null || r.life.settled !== null); }""",
                                   timeout=1500, polling="raf")
        except PWTimeout:
            pass
        # 逐帧记录要到拉远卡藏起来才采完：等交棒完成之后再读，读早了只有派发后头一两帧
        rec = page.evaluate("window.__handoffMeta")
        rec["handoffAt"] = page.evaluate("window.stepStartup.handoffAt")
        return rec, completed, page.evaluate(STARTUP_PROBE)
    finally:
        context.close()
        watch.clear()


STARTUP_ANIMATION_RECORDER = """() => {
  if (window.__startupAnimRecorderInstalled) return;
  window.__startupAnimRecorderInstalled = true;
  window.__startupAnimations = [];
  // 动画真正的起点（起跑那一刻才知道）和最后走完没有：取消之后 startTime 会变成 null，所以起跑时就记下来
  const noteStart = (rec, anim) => {
    rec.startedAt = null;
    rec.done = null;
    anim.ready.then(() => { if (typeof anim.startTime === 'number') rec.startedAt = anim.startTime; }, () => {});
    anim.finished.then(() => { rec.done = 'finished'; }, () => { rec.done = 'cancelled'; });
  };
  // 这三个元素上，每条动画建立（或就地换效果）之前的不透明度同步读一次：取消旧动画再新建，它会先落回基础样式
  const WATCHED = new Set(['figure', 'startupPull', 'startupFace']);
  const opacityBefore = (el) => (WATCHED.has(el.id) ? Number(getComputedStyle(el).opacity) : null);
  const animate = Element.prototype.animate;
  Element.prototype.animate = function (keyframes, options) {
    const shown = opacityBefore(this);
    const anim = animate.call(this, keyframes, options);
    window.__startupAnimations.push({
      target: this.id || this.className || this.tagName,
      inWelcome: Boolean(this.closest('#startupWelcome')),
      inWorkbench: Boolean(this.closest('#workbench')),
      isWelcomeChar: this.classList.contains('welcome__char'),
      isWelcomeLine: Boolean(this.closest('.welcome__line')),
      isWorkbenchChild: this.matches('#workbench .wb__head, #workbench .wb__states, #workbench .wb__log .msg, #workbench .wb__input'),
      createdAt: performance.now(), keyframes, options, anim, opacityBefore: shown,
    });
    noteStart(window.__startupAnimations[window.__startupAnimations.length - 1], anim);
    return anim;
  };
  // 就地把一条动画换成新的效果（retarget）不经过 animate()，同样记一笔：目标、新关键帧、新时序
  const desc = Object.getOwnPropertyDescriptor(Animation.prototype, "effect");
  if (desc && desc.set) {
    Object.defineProperty(Animation.prototype, "effect", {
      configurable: true, enumerable: desc.enumerable,
      get() { return desc.get.call(this); },
      set(effect) {
        const el = effect.target;
        const shown = opacityBefore(el);
        desc.set.call(this, effect);
        window.__startupAnimations.push({
          target: el.id || el.className || el.tagName,
          inWelcome: Boolean(el.closest('#startupWelcome')),
          inWorkbench: Boolean(el.closest('#workbench')),
          isWelcomeChar: el.classList.contains('welcome__char'),
          isWelcomeLine: Boolean(el.closest('.welcome__line')),
          isWorkbenchChild: el.matches('#workbench .wb__head, #workbench .wb__states, #workbench .wb__log .msg, #workbench .wb__input'),
          createdAt: performance.now(), keyframes: effect.getKeyframes(), options: effect.getTiming(), anim: this,
          opacityBefore: shown,
        });
        noteStart(window.__startupAnimations[window.__startupAnimations.length - 1], this);
      },
    });
  }
}"""


def install_startup_animation_recorder(page):
    page.evaluate(STARTUP_ANIMATION_RECORDER)


def actual_welcome_hold(page):
    """从实际 Web Animations 对象的起止时间量停留，不拿时间线常量相减。"""
    return page.evaluate("""() => {
      const recs = window.__startupAnimations || [];
      const chars = recs.filter((r) => r.inWelcome && r.isWelcomeChar && r.anim.playState !== 'idle');
      const out = recs.find((r) => r.inWelcome && r.target === 'startupWelcome'
        && r.keyframes.length === 2 && Number(r.keyframes[0].opacity) === 1
        && Number(r.keyframes[1].opacity) === 0 && r.anim.playState !== 'idle');
      if (!chars.length || !out) return null;
      const end = Math.max(...chars.map((r) => {
        const t = r.anim.effect.getTiming();
        return Number(r.anim.startTime || 0) + Number(t.delay || 0) + Number(t.duration || 0);
      }));
      const timing = out.anim.effect.getTiming();
      const start = Number(out.anim.startTime || 0) + Number(timing.delay || 0);
      return { revealEnd: end, outStart: start, hold: start - end, chars: chars.length };
    }""")


def workbench_child_animations(page):
    return page.evaluate("""() => (window.__startupAnimations || [])
      .filter((r) => r.isWorkbenchChild && r.anim.playState !== 'idle')
      .map((r) => ({ target: r.target, duration: r.options.duration, delay: r.options.delay }))""")


PULL_FADE_RECORDER = """() => {
  if (window.__pullFadeRecorderInstalled) return;
  window.__pullFadeRecorderInstalled = true;
  const animate = Element.prototype.animate;
  Element.prototype.animate = function (keyframes, options) {
    const anim = animate.call(this, keyframes, options);
    const fade = this.id === 'startupPull' && options && options.duration === window.stepStartup.CROSSFADE
      && keyframes.length === 2 && Number(keyframes[0].opacity) === 0 && Number(keyframes[1].opacity) === 1;
    if (fade && !(window.__pullFade && window.__pullFade.entry)) {
      const rec = window.__pullFade = { samples: [], entry: null, anim, released: false };
      const tick = () => {
        const video = document.querySelector('#startupFaceVideo');
        const blur = (el) => { const m = getComputedStyle(el).filter.match(/blur\(([\d.]+)px\)/); return m ? Number(m[1]) : 0; };
        const sample = { elapsed: Math.round(performance.now() - window.stepStartup.startedAt),
          opacity: Number(getComputedStyle(this).opacity), pullBlur: blur(this),
          faceBlur: blur(document.querySelector('#startupFace')),
          wakeT: video.currentTime, wakePaused: video.paused };
        rec.samples.push(sample);
        if (sample.opacity >= 0.5) {
          rec.entry = sample;
          const pullVideo = document.querySelector('#startupPullVideo');
          const frozen = document.getAnimations().filter((a) => a.effect && a.effect.target
            && ['startupFace', 'startupPull', 'startupBridge'].includes(a.effect.target.id));
          frozen.forEach((a) => a.pause());
          rec.frozen = frozen;
          rec.pausedAt = performance.now();
          rec.pullT = pullVideo.currentTime;
          rec.pullPaused = pullVideo.paused;
          rec.nativePullPlay = pullVideo.play;
          // 截图会占住主线程，晚起播定时器却可能在此期间触发；冻结期间屏蔽它， release 时再按推进后的时间线起播。
          pullVideo.pause();
          pullVideo.play = () => Promise.resolve();
          video.pause();
          rec.release = () => {
            if (rec.released) return;
            rec.released = true;
            const pausedFor = performance.now() - rec.pausedAt;
            frozen.forEach((a) => {
              if (Number.isFinite(a.currentTime)) a.currentTime = Number(a.currentTime) + pausedFor;
              if (a.playState === 'paused') a.play();
            });
            pullVideo.play = rec.nativePullPlay;
            try { pullVideo.currentTime = rec.pullT; } catch {}
            if (window.stepStartup.usePull && !pullVideo.ended) rec.nativePullPlay.call(pullVideo).catch(() => {});
            if (!sample.wakePaused) video.play().catch(() => {});
          };
          return;
        }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    }
    return anim;
  };
}"""


def install_pull_fade_recorder(page):
    page.evaluate(PULL_FADE_RECORDER)


# 拉远卡一显示就把主线程占住一阵（startPull 那个任务一结束）：淡入动画要到下一帧才起步，这一帧被拖长了，
# 排定的起播时刻卡片还不够实。只在拉远到点之后、拉远卡第一次显示时占一次，时刻记在 window.__pullStalled。
# 监听挂在 document 上：init script 运行时挂到 documentElement 上收不到任何记录。
def stall_on_pull_show(ms=45):
    return f"""() => {{
  new MutationObserver(() => {{
    const s = window.stepStartup, p = document.querySelector('#startupPull');
    if (!s || !s.startedAt || !p || p.hidden || window.__pullStalled) return;
    const now = performance.now() - s.startedAt;
    if (now < s.T.pullAt - 50) return;
    window.__pullStalled = now;
    const until = performance.now() + {ms};
    while (performance.now() < until) {{}}
  }}).observe(document, {{ subtree: true, attributes: true, attributeFilter: ['hidden'] }});
}}"""


# 让 document.hidden 从拉远起手前 60ms 起读作 true、520ms 后读回 false（覆盖 Document.prototype 上的取值器），
# 模拟「拉远起手时标签页在后台」。页面其实还在前台、帧回调照走，所以要和拖长主线程一起用：淡入在保险丝到点之前
# 走不到 0.85，守卫不会先起播，才走得到「后台由保险丝起播」那一条。时刻记在 window.__hiddenAt / __visibleAt。
FORCE_HIDDEN_AROUND_PULL = """() => {
  Object.defineProperty(Document.prototype, 'hidden', {
    configurable: true, get() { return window.__forceHidden === true; },
  });
  const tick = () => {
    const s = window.stepStartup;
    if (!s || !s.startedAt) { requestAnimationFrame(tick); return; }
    const t = performance.now() - s.startedAt;
    if (t < s.T.pullAt - 60) { requestAnimationFrame(tick); return; }
    window.__forceHidden = true;
    window.__hiddenAt = t;
    setTimeout(() => {
      window.__forceHidden = false;
      window.__visibleAt = performance.now() - s.startedAt;
    }, 520);
  };
  requestAnimationFrame(tick);
}"""


# 启动全程记录「拉远之后」那一组有没有真的演过（终态是 finalState() 一次性摆出来的，结束时读 DOM 看不出它们演没演）。
# 逐帧采样：欢迎语容器和 15 个字各自的最高不透明度、第一次到位的时刻；工作台 7 个子块各自的最高不透明度和第一次过 0.95 的时刻；
# 柔光元素可见期间的 (时刻, 不透明度)。
# 同步记录（不受帧时长影响）：柔光（#startupBridge）和入场柔光（#startupSettle）的每一条动画，在建立那一刻记下时刻、时长、
# 延迟、峰值、那一刻画不画得出来（在文档里、不是 display:none / visibility:hidden、有尺寸、没带 hidden）和矩形；柔光元素
# 每一次显示 / 隐藏的时刻（换掉它的 hidden 读写器）；动画真正的起点（起跑那一刻才知道，排定的起点在长帧下会早于它）
# 和最后走完没有、倍速和 endDelay（不是默认值时峰值和走完的时刻算不准）；拉远卡（#startupPull）每一次显示 / 隐藏的时刻和显示期间的 (时刻, 不透明度)——失败路径上量它的溶接退场。
# 时刻都是启动时间线上的毫秒。
# 柔光该盖的东西在建立那一刻的真实矩形（peer）也同步记下：入场柔光对应工作台（它那时可能还带着滑入起点的位移），
# 柔光元素上的动画对应人像卡（换镜柔光落在它的左上 82% 里）。终态时的矩形不作参照：坐标系不同源
POST_PULL_WATCH = """() => {
  const w = window.__postPullWatch = { welcomeMax: 0, welcomeAt: null, chars: [], children: [], bridge: [], settle: [], pull: [],
    anims: [], bridgeVis: null, settleVis: null, pullVis: null };
  const children = '#workbench .wb__head, #workbench .wb__states, #workbench .wb__log .msg, #workbench .wb__input';
  const now = () => {
    const s = window.stepStartup;
    return s && s.startedAt ? Math.round(performance.now() - s.startedAt) : null;
  };
  // 柔光元素的显示 / 隐藏同步记下（不靠逐帧采样）：第一次给这个元素建动画时，把它的 hidden 换成带记录的读写器
  const trap = (el, key) => {
    if (w[key]) return;
    const desc = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'hidden');
    w[key] = [[now(), el.hidden]];
    Object.defineProperty(el, 'hidden', {
      configurable: true,
      get() { return desc.get.call(this); },
      set(v) { desc.set.call(this, v); w[key].push([now(), Boolean(v)]); },
    });
  };
  // 柔光只有 120–200ms，逐帧采样在长帧下可能整段漏掉：动画一建立就同步记下它
  const animate = Element.prototype.animate;
  Element.prototype.animate = function (keyframes, options) {
    const anim = animate.call(this, keyframes, options);
    if (this.id === 'startupSettle' || this.id === 'startupBridge') {
      const s = window.stepStartup;
      const frames = Array.isArray(keyframes) ? keyframes : [];
      const ops = frames.map((k) => Number(k.opacity)).filter(Number.isFinite);
      // 峰值那一帧的 offset（没写 offset 的首末帧按 0 / 1）：算屏上到峰值的时刻要用
      let peakOffset = null;
      frames.forEach((k, i) => {
        if (Number(k.opacity) === Math.max(...ops)) {
          peakOffset = typeof k.offset === 'number' ? k.offset : (i === 0 ? 0 : i === frames.length - 1 ? 1 : null);
        }
      });
      const cs = getComputedStyle(this), box = this.getBoundingClientRect();
      const rec = { id: this.id, at: now(), duration: options && options.duration, delay: (options && options.delay) || 0,
        peak: ops.length ? Math.max(...ops) : null, hidden: this.hidden, done: null,
        rendered: this.isConnected && cs.display !== 'none' && cs.visibility !== 'hidden' && box.width > 0 && box.height > 0,
        rect: { l: Math.round(box.left), t: Math.round(box.top), r: Math.round(box.right), b: Math.round(box.bottom) },
        iterations: anim.effect.getTiming().iterations, peakOffset, startedAt: null, late: null,
        rate: anim.playbackRate, endDelay: anim.effect.getTiming().endDelay, easing: String(anim.effect.getTiming().easing) };
      const peer = this.id === 'startupSettle' ? document.getElementById('workbench')
        : this.id === 'startupBridge' ? document.getElementById('startupFace') : null;
      if (peer) { const pb = peer.getBoundingClientRect();
        rec.peer = { l: Math.round(pb.left), t: Math.round(pb.top), r: Math.round(pb.right), b: Math.round(pb.bottom) }; }
      // 交棒柔光盖的是常驻角色：记下它建立那一刻 #figure 的矩形
      if (this.id === 'startupBridge') { const fb = document.getElementById('figure').getBoundingClientRect();
        rec.figure = { l: Math.round(fb.left), t: Math.round(fb.top), r: Math.round(fb.right), b: Math.round(fb.bottom) }; }
      // 浏览器真正的起点在它起跑那一刻才知道
      anim.ready.then(() => {
        if (typeof anim.startTime === 'number' && s && s.startedAt) {
          rec.startedAt = Math.round(anim.startTime + rec.delay - s.startedAt);
          rec.late = rec.startedAt - (rec.at + rec.delay);
        }
      }, () => {});
      // 建立过不等于落过：建了又被取消的那一次屏上看不到，等它走完或被取消再记
      anim.finished.then(() => { rec.done = 'finished'; }, () => { rec.done = 'cancelled'; });
      w.anims.push(rec);
      trap(this, this.id === 'startupBridge' ? 'bridgeVis' : 'settleVis');
    }
    return anim;
  };
  // 采样时刻用帧回调的时间戳参数：这一帧的计算样式对应的就是它，回调里的 performance.now() 还要晚几毫秒
  const tick = (now) => {
    const s = window.stepStartup;
    if (!s || !s.startedAt) { requestAnimationFrame(tick); return; }
    const t = Math.round(now - s.startedAt);
    const welcome = document.querySelector('#startupWelcome');
    const opacity = Number(getComputedStyle(welcome).opacity);
    w.welcomeMax = Math.max(w.welcomeMax, opacity);
    if (opacity >= 0.9 && w.welcomeAt === null) w.welcomeAt = t;
    welcome.querySelectorAll('.welcome__char').forEach((el, i) => {
      if (!w.chars[i]) w.chars[i] = { max: 0, at: null };
      const o = Number(getComputedStyle(el).opacity);
      w.chars[i].max = Math.max(w.chars[i].max, o);
      if (o >= 0.95 && w.chars[i].at === null) w.chars[i].at = t;
    });
    document.querySelectorAll(children).forEach((el, i) => {
      if (!w.children[i]) w.children[i] = { max: 0, at: null };
      const o = Number(getComputedStyle(el).opacity);
      w.children[i].max = Math.max(w.children[i].max, o);
      if (o >= 0.95 && w.children[i].at === null) w.children[i].at = t;
    });
    const bridge = document.querySelector('#startupBridge');
    if (!bridge.hidden) w.bridge.push([t, Number(getComputedStyle(bridge).opacity)]);
    const settle = document.querySelector('#startupSettle');
    if (!settle.hidden) w.settle.push([t, Number(getComputedStyle(settle).opacity)]);
    const pull = document.querySelector('#startupPull');
    if (pull && !w.pullVis) trap(pull, 'pullVis');
    if (pull && !pull.hidden) w.pull.push([t, Number(getComputedStyle(pull).opacity)]);
    if (s.running) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}"""

WELCOME_CHARS = 15  # 欢迎语 15 个字：品牌 8 个 + 副标题 7 个
WELCOME_BRAND_CHARS = 8
POST_KEYS = ("welcome", "workbench", "bridge", "settle")  # post_pull_ok 的四项
POST_KEYS_NAME = {"welcome": "欢迎语", "workbench": "工作台", "bridge": "交棒柔光", "settle": "入场柔光"}
VIEWPORT = (1440, 900)  # 晚播这一组的视口（patched_startup_page）
# 三次柔光的签名：(时长范围 ms, 不透明度峰值范围, 允许盖出参照物几像素)。三处都查位置：换镜那一次落在人像卡的左上 82% 里
# （右下角是生成水印），交棒那一次盖在常驻角色上，入场那一次盖在工作台建立那一刻的真实矩形上（设计上向外 18px）。参照物见 glow_ref
CROSS_GLOW = ((140, 180), (0.25, 0.4), 2)
HANDOFF_GLOW = ((150, 250), (0.45, 0.6), 2)
SETTLE_GLOW = ((100, 200), (0.2, 0.6), 20)


def shown_intervals(vis):
    """把同步记下的显示 / 隐藏（[(时刻, 是否隐藏)]，第一项是初态）变成显示着的区间 [(开始, 结束或 None)]。"""
    out, opened = [], None
    for t, hidden in vis or []:
        if not hidden and opened is None:
            opened = t
        elif hidden and opened is not None:
            out.append((opened, t))
            opened = None
    if opened is not None:
        out.append((opened, None))
    return out


def shown_between(vis, lo, hi):
    """柔光元素在 [lo, hi] 这段时间里显示着（有一个显示区间和它相交）。"""
    return any(s < hi and (e is None or e > lo) for s, e in shown_intervals(vis))


def glow_shown(vis, lo, hi, anim):
    """柔光元素在 [lo, hi] 里恰好显示一次，而且那一次一直显示到这条柔光在屏上到峰值（glow_peak_time）、走完（glow_end_time）：
    峰值之前就被藏起来的，屏上没有落过这次柔光；动画还没走完就被藏起来的，是淡到一半被掐掉（宽限 20ms——末尾那一点亮度
    一步归零看不出来）。"""
    hits = [(s, e) for s, e in shown_intervals(vis) if s < hi and (e is None or e > lo)]
    return len(hits) == 1 and (hits[0][1] is None or (hits[0][1] >= glow_peak_time(anim)
                                                     and hits[0][1] >= glow_end_time(anim) - 20))


def glow_start_time(anim):
    """这条柔光在屏上的起点：浏览器真正的起点（没记到就按排定的起点）。"""
    return anim["startedAt"] if anim.get("startedAt") is not None else glow_scheduled(anim)


def glow_end_time(anim):
    """这条柔光在屏上走完的时刻：起点加上它自己的时长。"""
    return glow_start_time(anim) + (anim["duration"] or 0)


def eased_time(anim, fraction):
    """这条柔光在屏上走到「缓动后的进度等于 fraction」的时刻（相对它自己的起点，毫秒）。缓动写在动画的时序层上、
    作用于整段进度，关键帧的 offset 是缓动之后的位置：cubic-bezier(.2,.7,.2,1) 的时间走到 45% 时进度已经是 0.91，
    按时长 × offset 去找峰值，找到的是不透明度只剩零头的地方。认得出的缓动按曲线反解，认不出的按线性估。"""
    duration = anim.get("duration") or 0
    curve = easing_curve(anim.get("easing"))
    if curve is None:
        return duration * fraction
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if curve(mid) < fraction:
            lo = mid
        else:
            hi = mid
    return duration * (lo + hi) / 2


def glow_peak_time(anim):
    """这条柔光在屏上到峰值的时刻：起点（glow_start_time）加上按缓动反解出来的峰值时刻（eased_time；没记到峰值位置就按播完算）。
    不按标称时长写死：时长落在签名范围里偏大的一头、或带延迟时，峰值比标称的晚。"""
    offset = anim.get("peakOffset")
    return glow_start_time(anim) + (eased_time(anim, offset) if isinstance(offset, (int, float)) and 0 <= offset <= 1
                                    else (anim["duration"] or 0))


def glow_scheduled(anim):
    """一条柔光排定的起点：建立时刻 + 延迟。浏览器真正的起点（startedAt）要等它起跑才知道，长帧下会晚于它。"""
    return anim["at"] + (anim["delay"] or 0)


def glow_signature(anim, signature):
    (lo_ms, hi_ms), (lo_peak, hi_peak) = signature[0], signature[1]
    return lo_ms <= (anim["duration"] or 0) <= hi_ms and lo_peak <= (anim["peak"] or 0) <= hi_peak


def glow_ref(anim, kind):
    """一条柔光该盖的地方，以建立那一刻的同步读数为准（POST_PULL_WATCH 的 peer / figure）：settle 是工作台当时的真实矩形，
    cross 是人像卡当时的左上 82%，handoff 是当时的常驻角色。读数没记到的返回 None（位置判断不过）。"""
    if kind == "handoff":
        return anim.get("figure") or None
    peer = anim.get("peer")
    if not peer:
        return None
    if kind == "settle":
        return peer
    return {"l": peer["l"], "t": peer["t"], "r": peer["l"] + (peer["r"] - peer["l"]) * 0.82,
            "b": peer["t"] + (peer["b"] - peer["t"]) * 0.82}


def glow_easing_ok(anim):
    """这条柔光登记的缓动认得出、而且单调：峰值时刻按它反解，认不出或不单调的反解不准。记录里没写缓动的也算认不出。
    单调性按 32 段采样检查，不是数学证明。"""
    easing = anim.get("easing")
    curve = easing_curve(easing) if isinstance(easing, str) and easing else None
    return curve is not None and all(curve((i + 1) / 32) >= curve(i / 32) - 1e-6 for i in range(32))


def glow_ok(anim, signature, ref):
    """一条柔光的动画记录和位置对不对（调用前已确认它符合签名 signature）。延迟不超过 50ms、只播一遍、走完了（没被取消）——
    建立过不算落过，建了又被取消的那一次屏上没有；建立那一刻画得出来（rendered：在文档里、不是 display:none /
    visibility:hidden、有尺寸、没带 hidden）。位置：盖住 ref（它该盖的那个东西，见 glow_ref）并至多向外扩
    signature 里的像素、整块落在视口里——动画对象一切正常、元素却在别处或根本不渲染，屏上同样没有它。
    起步时刻没记到的、倍速不是 1 的、带 endDelay 的、缓动认不出或不单调的也不过：峰值和走完的时刻按默认时序算，
    这几种情况下算不准。"""
    r, pad = anim.get("rect") or {}, signature[2]
    # 签名里没写允许盖出几像素的不做位置判断；参照物没记到的（ref 为空）判不过
    placed = True if pad is None else bool(r and ref and (
        ref["l"] - pad <= r["l"] <= ref["l"] + 2 and ref["t"] - pad <= r["t"] <= ref["t"] + 2
        and ref["r"] - 2 <= r["r"] <= ref["r"] + pad and ref["b"] - 2 <= r["b"] <= ref["b"] + pad
        and r["l"] >= -1 and r["t"] >= -1 and r["r"] <= VIEWPORT[0] + 1 and r["b"] <= VIEWPORT[1] + 1))
    return (anim.get("rendered") is True and not anim["hidden"] and (anim["delay"] or 0) <= 50
            and anim.get("iterations") == 1 and anim["done"] == "finished" and placed
            and anim.get("startedAt") is not None and anim.get("rate") == 1 and (anim.get("endDelay") or 0) == 0
            and glow_easing_ok(anim))


def dissolve_report(post, planned_handoff, fuse=400):
    """拉远被判失败之后拉远卡的溶接退场（拉远卡已经落位、拉远片还在播的那一条：failPull 的 faceLeaving 分支）。
    读数两处：显示 / 隐藏的同步记录（pullVis）给出它什么时候藏起来，逐帧采样（pull: [(时刻, 不透明度)]）给出藏起来之前
    不透明度怎么走的。要满足：交棒保险丝到点（计划交棒 + fuse）之前它一直显示着、最后一帧还在 0.9 以上；到点之后
    在 300–700ms 里藏起来，这期间不透明度只降不升（容差 0.03）、至少采到 3 帧、降到了 0.35 以下。时刻以同步记录的藏起时刻
    为准，采样只用来定形状——长帧漏掉头尾几帧不会误报，硬切（藏起来时还是 1）和半途停住（藏起来前没降下去）都过不了。"""
    t_fuse = planned_handoff + fuse
    before = [(t, o) for t, o in post.get("pull") or [] if t <= t_fuse]
    after = [(t, o) for t, o in post.get("pull") or [] if t > t_fuse]
    shown = shown_intervals(post.get("pullVis"))
    last = shown[-1] if shown else None
    out = {"shownFrom": last[0] if last else None, "hiddenAt": last[1] if last else None, "samples": len(after),
           "lastBeforeFuse": before[-1] if before else None, "first": after[0] if after else None,
           "lastSample": after[-1] if after else None}
    out["rises"] = sum(1 for i in range(len(after) - 1) if after[i + 1][1] > after[i][1] + 0.03)
    out["minAfter"] = min((o for _, o in after), default=None)
    out["ok"] = bool(before and after and last and last[1] is not None and last[0] <= t_fuse
                     and before[-1][1] >= 0.9 and len(after) >= 3 and out["minAfter"] <= 0.35 and out["rises"] == 0
                     and 300 <= last[1] - t_fuse <= 700)
    return out


def post_pull_ok(info, real_pull):
    """按 POST_PULL_WATCH 的记录判「拉远之后」那一组是不是真的演过（终态是 finalState() 一次性摆出来的，
    只记最高不透明度会被它冒充，所以每个元素都要有「第一次到位的时刻」，并落在按时间线算出来的窗口里）：
    欢迎语容器淡到 0.9 以上、15 个字各自显影到位且次序不乱（真拉远晚交棒时整体后移迟到量）；
    工作台 7 个子块错峰落到 1；入场柔光落一次；交棒柔光只在真交棒时闪，失败路径上不闪。
    柔光按三样东西一起判，缺一样都不算落过：动画记录（签名、排定的起点、走完了）、元素显示 / 隐藏的同步记录
    （那一刻显示着，并且一直显示到它在屏上到峰值、走完——没走完就被藏起来的，屏上这次柔光被掐在半路）、建立那一刻画得出来且盖在对的地方。逐帧采样在长帧下会整段
    漏掉，只作参考、不参与判定；「真的画出来了」由 glow_pixel_sentinel 另外证明。失败路径上柔光元素从换镜结束
    （拉远起手后 1 秒）起就不能再显示，和真交棒路径的下界一样。"""
    w, T = info["post"], info["T"]
    shift = info["shift"] or 0
    win = T["welcomeIn"][0] + shift
    chars = w["chars"]
    # 次序只在品牌 8 个字之内、副标题 7 个字之内要求不乱：副标题比品牌字晚起 260ms，品牌的最后一字比副标题的第一字晚到位是设计如此
    in_order = (len(chars) == WELCOME_CHARS and all(c["at"] is not None for c in chars)
                and all(chars[i]["at"] <= chars[i + 1]["at"] + 40 for i in range(len(chars) - 1) if i != WELCOME_BRAND_CHARS - 1))
    chars_ok = (len(chars) == WELCOME_CHARS and in_order
                and all(c["max"] >= 0.95 and c["at"] is not None and win + 100 <= c["at"] <= win + 1200 for c in chars))
    welcome_ok = (w["welcomeMax"] >= 0.95 and w["welcomeAt"] is not None and win + 60 <= w["welcomeAt"] <= win + 400
                  and chars_ok)
    kids = w["children"]
    enter = T["workbenchIn"][0] + shift
    workbench_ok = (len(kids) == 7 and all(
        k["max"] >= 0.95 and k["at"] is not None and enter - 60 <= k["at"] <= enter + 900 for k in kids)
        and all(kids[i]["at"] <= kids[i + 1]["at"] + 40 for i in range(len(kids) - 1)))
    hand = info["handoff"] or info["plannedHandoff"]
    pull_at = info["pullAt"]
    anims = [a for a in w["anims"] if a["at"] is not None]
    bridge_anims = [a for a in anims if a["id"] == "startupBridge"]
    cross = [a for a in bridge_anims if glow_signature(a, CROSS_GLOW)]
    handoff = [a for a in bridge_anims if glow_signature(a, HANDOFF_GLOW)]
    settle_anims = [a for a in anims if a["id"] == "startupSettle"]
    bridge_vis, settle_vis = w.get("bridgeVis"), w.get("settleVis")
    # 换镜那一次柔光：签名对、只有一条、排定在拉远起手附近；时序和生命周期同另外两处（起步时刻记到了、走完了、默认倍速、
    # 没有 endDelay）；落在人像卡建立那一刻的左上 82% 里；柔光元素在那时显示过一次、活过了峰值并走完
    cross_ok = (len(cross) == 1 and glow_ok(cross[0], CROSS_GLOW, glow_ref(cross[0], "cross"))
                and pull_at - 50 <= glow_scheduled(cross[0]) <= pull_at + 300
                and glow_shown(bridge_vis, pull_at - 50, pull_at + 400, cross[0]))
    # 入场柔光 120ms、峰值 0.42，排定在工作台入场的那一刻，盖在工作台建立那一刻的真实矩形上（向外 18px；工作台那时
    # 可能还带着位移）。签名在这里查：时长为 0 的动画建立过、也走完了，不查签名会算它落过
    settle_ok = (len(settle_anims) == 1 and glow_signature(settle_anims[0], SETTLE_GLOW)
                 and glow_ok(settle_anims[0], SETTLE_GLOW, glow_ref(settle_anims[0], "settle"))
                 and enter - 80 <= glow_scheduled(settle_anims[0]) <= enter + 200
                 and glow_shown(settle_vis, enter - 80, enter + 200, settle_anims[0]))
    hand_sampled = max((o for t, o in w["bridge"] if t >= hand - 100), default=0)
    if real_pull:
        # 交棒柔光 200ms、峰值 0.5：柔光元素上总共只有两条动画（换镜、交棒），交棒那条恰好一条、排定在实际交棒附近、
        # 走完了、盖在它建立那一刻的常驻角色上；元素在交棒时显示、一直显示到峰值，换镜之后到交棒之前不再显示
        bridge_ok = (cross_ok and len(bridge_anims) == 2 and len(handoff) == 1
                     and glow_ok(handoff[0], HANDOFF_GLOW, glow_ref(handoff[0], "handoff"))
                     and hand - 100 <= glow_scheduled(handoff[0]) <= hand + 120
                     and glow_shown(bridge_vis, hand - 10, hand + 60, handoff[0])
                     and not shown_between(bridge_vis, pull_at + 1000, hand - 100))
    else:
        # 失败路径上交棒柔光不闪：按「柔光元素在不在屏上」判——换镜那次结束后（拉远起手 1 秒后）它不再显示，直到启动结束。
        # 不按建立过什么动画判：建了又在显形之前取消的那一次屏上没有，不算闪；峰值不到签名的错位柔光只要显示了就算
        bridge_ok = cross_ok and not shown_between(bridge_vis, pull_at + 1000, float("inf"))
    return {"welcome": welcome_ok, "workbench": workbench_ok, "bridge": bridge_ok, "settle": settle_ok,
            "welcomeAt": w["welcomeAt"], "welcomeMax": round(w["welcomeMax"], 3),
            "charsAt": [c["at"] for c in chars], "charsMax": [round(c["max"], 3) for c in chars],
            "childrenAt": [k["at"] for k in kids], "childrenMax": [round(k["max"], 3) for k in kids],
            "bridgeAnims": bridge_anims, "settleAnims": settle_anims,
            "bridgeShown": shown_intervals(bridge_vis), "settleShown": shown_intervals(settle_vis),
            "settleLate": settle_anims[0]["late"] if settle_anims else None,
            "settlePeak": glow_peak_time(settle_anims[0]) if settle_anims else None,
            "settleEnd": glow_end_time(settle_anims[0]) if settle_anims else None,
            # 参照物报的就是判定时比的那一份：建立那一刻的常驻角色矩形 / 工作台矩形（glow_ref）
            "handoffRect": handoff[0]["rect"] if handoff else None, "figureRect": glow_ref(handoff[0], "handoff") if handoff else None,
            "settleRect": settle_anims[0]["rect"] if settle_anims else None,
            "workbenchRect": glow_ref(settle_anims[0], "settle") if settle_anims else None,
            "bridgeSampled": round(hand_sampled, 3),
            "settleSampled": round(max((o for _, o in w["settle"]), default=0), 3)}


# 入场柔光一显示就把主线程占住 200ms：后段的判定要靠同步记录（起步时刻、走完没有、显示 / 隐藏的时刻）。
# 时刻记在 window.__settleStalled。
STALL_ON_SETTLE_SHOW = """() => {
  new MutationObserver(() => {
    const s = window.stepStartup, el = document.getElementById('startupSettle');
    if (!s || !s.startedAt || !el || el.hidden || window.__settleStalled) return;
    window.__settleStalled = Math.round(performance.now() - s.startedAt);
    const until = performance.now() + 200;
    while (performance.now() < until) {}
  }).observe(document, { subtree: true, attributes: true, attributeFilter: ['hidden'] });
}"""


PULL_PLAY_DELAY_RECORDER = """() => {
  window.__pullPlayDelay = { samples: [], playCalls: [], done: false };
  const nativePlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    const rec = window.__pullPlayDelay;
    if (this.id === 'startupPullVideo' && window.stepStartup) {
      const pull = document.querySelector('#startupPull');
      rec.playCalls.push({
        elapsed: Math.round(performance.now() - window.stepStartup.startedAt),
        pull: pull ? Number(getComputedStyle(pull).opacity) : 0,
        pullT: this.currentTime, paused: this.paused,
      });
    }
    return nativePlay.apply(this, args);
  };
  const tick = () => {
    const rec = window.__pullPlayDelay, p = document.querySelector('#startupPull');
    const v = document.querySelector('#startupPullVideo');
    if (!p || !v || !window.stepStartup) { requestAnimationFrame(tick); return; }
    const elapsed = performance.now() - window.stepStartup.startedAt;
    if (!p.hidden) {
      const opacity = Number(getComputedStyle(p).opacity);
      rec.samples.push({ elapsed: Math.round(elapsed), pull: opacity, pullT: v.currentTime });
      if (opacity >= .85 && rec.playCalls.length) { rec.done = true; return; }
    }
    if (elapsed > window.stepStartup.T.pullAt + 1000) { rec.done = true; return; }
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}"""


def install_pull_play_delay_recorder(page):
    page.evaluate(PULL_PLAY_DELAY_RECORDER)


def pull_fade_crossing(page, timeout=4000):
    try:
        page.wait_for_function("() => window.__pullFade && window.__pullFade.entry", timeout=timeout, polling="raf")
    except PWTimeout:
        return None
    return page.evaluate("() => window.__pullFade.entry")


def release_pull_fade_capture(page):
    page.evaluate("() => { if (window.__pullFade && window.__pullFade.release) window.__pullFade.release(); }")


def capture_wake_pull_pixels(page, crossing):
    """在淡入首次过 0.5 时冻住页面：实际合成截图证明虚焦，再去掉 filter 拍同一刻证明梯度下降。"""
    info = page.evaluate(STARTUP_PROBE)
    actual = EVIDENCE / "wake-pull-crossing-actual.png"
    sharp = EVIDENCE / "wake-pull-crossing-unblurred.png"
    isolated = EVIDENCE / "wake-pull-crossing-wake-only.png"
    page.screenshot(path=str(actual))
    blurred_energy = card_gradient_energy(actual, info["faceRect"], info["vw"])
    page.evaluate("""() => {
      document.querySelector('#startupFace').style.setProperty('filter', 'none', 'important');
      document.querySelector('#startupPull').style.setProperty('filter', 'none', 'important');
    }""")
    try:
        page.screenshot(path=str(sharp))
    finally:
        page.evaluate("""() => {
          document.querySelector('#startupFace').style.removeProperty('filter');
          document.querySelector('#startupPull').style.removeProperty('filter');
        }""")
    sharp_energy = card_gradient_energy(sharp, info["faceRect"], info["vw"])
    hidden = page.evaluate("""() => {
      const p = document.querySelector('#startupPull'), b = document.querySelector('#startupBridge');
      const state = { pull: p.hidden, bridge: b.hidden };
      p.hidden = true; b.hidden = true;
      document.querySelector('#startupFace').style.setProperty('filter', 'none', 'important');
      return state;
    }""")
    try:
        page.screenshot(path=str(isolated))
        # 完全闭眼帧是 48–50；解码器在边界可能呈现相邻帧，逐帧找最接近的一张，仍要求落在闭眼窗内。
        candidates = [i for i in (48, 49, 50) if 0 <= i < page.evaluate("window.stepFaceMeta.frame.frames")]
        diffs = {i: face_frame_pixel_diff(page, info, isolated, i) for i in candidates}
        best_frame = min(diffs, key=diffs.get)
        diff = diffs[best_frame]
    finally:
        page.evaluate("(s) => { document.querySelector('#startupFace').style.removeProperty('filter'); document.querySelector('#startupPull').hidden = s.pull; document.querySelector('#startupBridge').hidden = s.bridge; }", hidden)
        release_pull_fade_capture(page)
    ratio = round(blurred_energy / sharp_energy, 4) if sharp_energy else 1.0
    return {"frame": best_frame, "diff": diff, "diffs": diffs, "actual": str(actual), "sharp": str(sharp),
            "isolated": str(isolated), "crossing": crossing, "gradient": {
                "blurred": blurred_energy, "sharp": sharp_energy, "ratio": ratio,
            }}


def blink_window_ok(entry):
    # 第一个完全闭眼帧是第 48 帧（2.000s）；浏览器 currentTime 可能落后一帧内，留半帧测量余量。
    return bool(entry) and abs(entry["wakeT"] - 48 / 24) < 1 / 24 + 0.01


SENTINEL = 100          # 几何色块的边长（CSS 像素）：录屏最后一帧里量它，得到页面在帧里的真实缩放
SENTINEL_JS = """(size) => { const el = document.createElement('div'); el.style.cssText =
  `position:fixed;left:0;top:0;width:${size}px;height:${size}px;background:#ff00ff;z-index:2147483647;pointer-events:none`;
  (document.body || document.documentElement).appendChild(el); }"""


def recording_geometry(video_path, w, h, sentinel=None):
    """量录屏最后一帧的几何，只出读数、不判合格。录屏帧 = 窗口内容区按比例缩进视频尺寸、贴左上角、其余补灰，所以页面在帧里的
    缩放和位置不能假设，要量。读数：
    - sentinel 给了（页面左上角贴的那块品红色块的边长）：sentinel = [左, 上, 宽, 高]，宽 ÷ 边长就是页面在帧里的缩放（scale）；
      找不到、或品红像素不连成一块时抛 RuntimeError；
    - leftPad / rightPad：左、右两边整列灰边各有几列（在高度 30%–70% 这一段里看）；padLeft / padRight 是其中落在最外 4 列里的列数；
    - firstPadRow：底部灰边从第几行开始（没有灰边就是 h）。"""
    count = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries", "stream=nb_read_frames",
         "-of", "csv=p=0", str(video_path)], capture_output=True, check=True, text=True).stdout.strip()
    select = "select='eq(n\\,%d)'" % (int(count) - 1)
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video_path), "-vf", select, "-frames:v", "1", "-vsync", "0",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    if len(raw) != w * h * 3:
        raise RuntimeError(f"录屏最后一帧是 {len(raw)} 字节，不是 {w}x{h} 的 RGB 帧")
    frame = np.frombuffer(raw, np.uint8).reshape(h, w, 3).astype(np.int16)
    if (frame.max(axis=2) < 40).mean() < 0.2:
        raise RuntimeError("录屏最后一帧不是页面画面（暗像素不到两成），量不了几何")
    pad = np.abs(frame - 128).max(axis=2) <= 8
    col = pad[int(h * 0.3):int(h * 0.7)].mean(axis=0) >= 0.98
    row = pad[:, int(w * 0.3):int(w * 0.7)].mean(axis=1) >= 0.98

    def leading(mask):
        """从头起连续为真的个数。"""
        return int(np.argmax(~mask)) if (~mask).any() else int(mask.size)

    info = {"leftPad": leading(col), "rightPad": leading(col[::-1]), "firstPadRow": h - leading(row[::-1])}
    info.update(padLeft=int(col[:4].sum()), padRight=int(col[-4:].sum()))
    if sentinel is not None:
        zone = frame[:int(sentinel * 1.5), :int(sentinel * 1.5)].astype(int)
        magenta = (zone[..., 0] > 170) & (zone[..., 2] > 170) & (zone[..., 1] < 100)
        per_col, per_row = magenta.sum(axis=0), magenta.sum(axis=1)
        # 认的是「一整块」：每行至少要有半个色块那么宽的品红像素，零星几个同色像素（页面里的 Logo 之类）不算
        if per_row.max() < sentinel // 2:
            raise RuntimeError(f"录屏最后一帧的左上角没有找到 {sentinel}px 的几何色块"
                               f"（缩放不到一半时它不足 {sentinel // 2}px，认不出）")
        cols = np.nonzero(per_col * 2 >= per_row.max())[0]
        rows = np.nonzero(per_row * 2 >= per_row.max())[0]
        if len(cols) != cols[-1] - cols[0] + 1 or len(rows) != rows[-1] - rows[0] + 1:
            raise RuntimeError(f"录屏最后一帧里几何色块的边缘认不出（品红像素不连成一块：列 {len(cols)} 个跨 "
                               f"{cols[-1] - cols[0] + 1}、行 {len(rows)} 个跨 {rows[-1] - rows[0] + 1}）")
        if cols[0] > 2 or rows[0] > 2 or abs(len(cols) - len(rows)) > 2:
            raise RuntimeError(f"录屏最后一帧里几何色块不在左上角、或者不是方的（左 {int(cols[0])}、上 {int(rows[0])}、"
                               f"{len(cols)}x{len(rows)}）——别处的品红块冒充不了它")
        info["sentinel"] = [int(cols[0]), int(rows[0]), int(len(cols)), int(len(rows))]
        info["scale"] = round(len(cols) / sentinel, 4)
    return info


def frame_region_ok(geo, w, h, x, y, size):
    """帧里的裁区 [x, y] 起的 size×size 要整块落在页面画面上：不碰左右两边的灰边列，下边不超过底部灰边的第一行。
    返回 (是否, 原因)。"""
    left, right, bottom = geo["leftPad"], w - geo["rightPad"], geo["firstPadRow"]
    if x < left or x + size > right:
        return False, f"裁区（x {x}–{x + size}）碰到了左右的灰边（画面占 x {left}–{right}）"
    if y < 0 or y + size > bottom:
        return False, f"裁区（y {y}–{y + size}）压进了底部灰边（灰边从第 {bottom} 行起）"
    return True, ""


def card_luminance_series(video_path, x, y, size):
    """把录屏里 [x, y] 起的 size×size 一块逐帧解码、缩成 180×180。返回 (每帧的真实 PTS, 每帧的平均亮度, 解码出来的帧)。
    时间轴取 ffprobe 的真实 PTS，不假定录屏帧率；只解码这一块，不把整屏帧堆进内存。"""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts_time",
         "-of", "json", str(video_path)], capture_output=True, check=True)
    pts = [float(f["pts_time"]) for f in json.loads(probe.stdout)["frames"]]
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video_path),
         "-vf", f"crop={size}:{size}:{x}:{y},scale=180:180", "-vsync", "0",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True).stdout
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 180, 180, 3)
    if len(frames) != len(pts):
        raise RuntimeError(f"录屏 PTS 数 {len(pts)} 与解码帧数 {len(frames)} 不一致")
    means = frames.astype(np.float32) @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
    return pts, means.mean(axis=(1, 2)), frames


def luminance_curve(browser, url, watch, viewport, tag, report, patched_js=None, window_bounds=None):
    """用 Playwright 录屏逐帧量 wake→pull 交叠亮度；时间轴取 ffprobe 的真实 PTS。
    window_bounds 只给对照用：给了就在导航前把窗口设成这个尺寸（录屏几何随之变，见 recording_geometry）。"""
    w, h = viewport
    record_dir = EVIDENCE / "luminance" / tag
    record_dir.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=1,
                                  record_video_dir=str(record_dir), record_video_size={"width": w, "height": h})
    page = watch.watch(context.new_page())
    # 窗口不动（只给对照用的 window_bounds 例外）。页面在录屏帧里的缩放不假设：窗口内容区和视口不一致时页面会被缩小
    # （窗口比视口高；视口比窗口的最小宽度窄——390 档实测 0.78），录完在最后一帧里量（见下面的 recording_geometry）
    if window_bounds is not None:
        window_session = context.new_cdp_session(page)
        window_id = window_session.send("Browser.getWindowForTarget")["windowId"]
        window_session.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": window_bounds})
        # 尺寸是异步落定的：读回确认，再等一会儿才导航——同一段录屏前后的几何要一致，最后一帧量出来的才能代表整段
        applied = window_session.send("Browser.getWindowBounds", {"windowId": window_id})["bounds"]
        if (applied["width"], applied["height"]) != (window_bounds["width"], window_bounds["height"]):
            raise RuntimeError(f"窗口没设成对照要的尺寸：要 {window_bounds}，读回 {applied}")
        page.wait_for_timeout(350)
    if patched_js is not None:
        page.route("**/startup.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=patched_js))
    try:
        page.goto(url, wait_until="load")
        timeline = page.evaluate("window.stepStartup.T")
        page.evaluate("""() => {
          window.__cfViewport = { samples: [], done: false };
          const blur = (el) => { const m = getComputedStyle(el).filter.match(/blur\(([\d.]+)px\)/); return m ? Number(m[1]) : 0; };
          const tick = () => {
            const e = performance.now() - window.stepStartup.startedAt;
            const f = document.querySelector('#startupFace'), p = document.querySelector('#startupPull');
            if (e >= window.stepStartup.T.pullAt - 40 && e <= window.stepStartup.T.pullAt + 500) {
              window.__cfViewport.samples.push({ e: Math.round(e), face: Number(getComputedStyle(f).opacity),
                pull: Number(getComputedStyle(p).opacity), faceBlur: blur(f), pullBlur: blur(p), faceWidth: f.offsetWidth });
            }
            if (e >= window.stepStartup.T.pullAt + 500) { window.__cfViewport.done = true; return; }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                               arg=timeline["pullAt"] + 800, timeout=15000)
        cf_viewport = page.evaluate("window.__cfViewport")
        # 亮度要量的那段已经录完：往页面左上角贴一块已知边长的色块，等录屏把它拍进去，最后一帧拿它量页面在帧里的缩放和位置
        page.evaluate(SENTINEL_JS, SENTINEL)
        page.wait_for_timeout(400)
        video = page.video
    finally:
        context.close()
        watch.clear()
    video_path = Path(video.path())
    card = round(min(0.57 * h, 0.78 * w))
    x0, y0 = (w - card) // 2, (h - card) // 2
    # 裁区 = 页面坐标 × 量到的缩放 + 色块在帧里的位置；再确认它整块落在画面上（没碰灰边）、没被缩得太小
    geometry = recording_geometry(video_path, w, h, sentinel=SENTINEL)
    seen = geometry["sentinel"]
    scale = seen[2] / SENTINEL
    cx, cy, cs = seen[0] + round(x0 * scale), seen[1] + round(y0 * scale), round(card * scale)
    geometry_ok, reason = frame_region_ok(geometry, w, h, cx, cy, cs)
    if geometry_ok and cs < 120:
        geometry_ok, reason = False, f"人像卡在帧里只有 {cs}px（缩放 {scale:.3f}），量不准"
    report.add(f"{tag} 录屏几何量得出来、人像卡的裁区整块落在画面里（色块 {SENTINEL}px 量到 {seen[2]}px）", geometry_ok,
               **geometry, crop=[cx, cy, cs], reason=reason)
    pts, means, frames = card_luminance_series(video_path, cx, cy, cs)
    # 黑底约 5；首次明显亮起的人像卡对齐页面时钟 60ms，后续页面时间全由真实 PTS 推导。
    bright = np.flatnonzero(means > 8)
    if not len(bright):
        raise RuntimeError("录屏里找不到人像卡首次亮起")
    anchor_index = int(bright[0])
    anchor_pts = pts[anchor_index]
    page_times = [60 + (p - anchor_pts) * 1000 for p in pts]
    selected = [i for i, t in enumerate(page_times) if timeline["pullAt"] - 200 <= t <= timeline["pullAt"] + 800]
    samples = [{"offset": round(page_times[i] - timeline["pullAt"], 1),
                "pts": round(pts[i], 6), "mean": round(float(means[i]), 2)} for i in selected]
    steady = float(np.mean([x["mean"] for x in samples[:4]]))
    floor = steady * 0.85
    smooth = all(x["mean"] >= floor for x in samples)
    dip = any(samples[i + 2]["mean"] < samples[i]["mean"] * 0.92
              and samples[i + 3]["mean"] > samples[i + 2]["mean"] * 1.08
              for i in range(len(samples) - 3))
    report.add(f"{tag} wake→pull 交叠亮度全程 ≥ steady 85% 且无先降后升",
               smooth and not dip, steady=round(steady, 2), floor=round(floor, 2),
               min=min(x["mean"] for x in samples),
               minRatio=round(min(x["mean"] for x in samples) / steady, 3), curve=samples,
               video=str(video_path), ptsAnchor={"frame": anchor_index, "pts": anchor_pts, "pageMs": 60},
               alignmentErrorMs=round(abs(page_times[anchor_index] - 60), 3), geometryOk=geometry_ok)
    cf_samples = cf_viewport["samples"]
    cf_overlap = [x for x in cf_samples if x["face"] >= 0.25 and x["pull"] >= 0.25]
    cf_peak = max((x["faceBlur"] for x in cf_samples), default=0)
    cf_expected = cf_samples[0]["faceWidth"] * 0.031 if cf_samples else 0
    report.add(f"{tag} 虚焦峰值按人像卡宽度缩放（计算样式）",
               abs(cf_peak - cf_expected) <= 0.5, peak=round(cf_peak, 3), expected=round(cf_expected, 3),
               faceWidth=cf_samples[0]["faceWidth"] if cf_samples else None)
    threshold = max(10, cf_expected * 0.6) if w == 1440 else cf_expected * 0.6
    report.add(f"{tag} 双层 ≥25% 窗口两卡虚焦不低于峰值 60%（1440 档硬阈值 10px）",
               bool(cf_overlap) and all(x["faceBlur"] >= threshold and x["pullBlur"] >= threshold for x in cf_overlap),
               threshold=round(threshold, 3), samples=len(cf_overlap),
               minFaceBlur=round(min((x["faceBlur"] for x in cf_overlap), default=0), 3),
               minPullBlur=round(min((x["pullBlur"] for x in cf_overlap), default=0), 3))
    cf_fade_end = next((x for x in cf_samples if x["e"] >= timeline["pullAt"] and x["pull"] >= 0.999), None)
    cf_clear = next((x for x in cf_samples if cf_fade_end and x["e"] >= cf_fade_end["e"] and x["pullBlur"] <= 0.01), None)
    report.add(f"{tag} 拉远卡淡入结束后 150ms 内回清晰",
               cf_fade_end is not None and cf_clear is not None and cf_clear["e"] - cf_fade_end["e"] <= 150,
               fadeEnd=cf_fade_end["e"] if cf_fade_end else None, clearAt=cf_clear["e"] if cf_clear else None,
               delta=cf_clear["e"] - cf_fade_end["e"] if cf_fade_end and cf_clear else None)

    from PIL import ImageDraw
    thumbs = []
    for sample in samples:
        idx = min(range(len(pts)), key=lambda i: abs(pts[i] - sample["pts"]))
        tile = Image.fromarray(frames[idx]).resize((180, 180), Image.Resampling.LANCZOS)
        labeled = Image.new("RGB", (180, 202), "#05060c")
        labeled.paste(tile, (0, 0))
        ImageDraw.Draw(labeled).text((6, 184), f"{sample['offset']:+.0f}ms {sample['mean']:.1f}", fill="#e8ecf8")
        thumbs.append(labeled)
    cols = 5
    rows = (len(thumbs) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * 180, rows * 202), "#05060c")
    for i, tile in enumerate(thumbs):
        sheet.paste(tile, ((i % cols) * 180, (i // cols) * 202))
    sheet_path = record_dir / "contact.png"
    sheet.save(sheet_path)
    return sheet_path


def startup(page, url, watch, report):
    page.set_viewport_size({"width": 1440, "height": 900})
    page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
    page.goto(url, wait_until="load")
    timeline = page.evaluate("window.stepStartup.T")
    started = page.evaluate("window.stepStartup.startedAt")
    has_pull = page.evaluate("Boolean(window.stepPullMeta)")
    errors = []

    def at_time(ms):
        page.wait_for_function("([s, t]) => performance.now() - s >= t", arg=[started, ms], timeout=40000)

    def until(js, timeout=9000):
        """等页面满足条件为止，返回是否等到。"""
        try:
            page.wait_for_function(js, timeout=timeout, polling="raf")
            return True
        except PWTimeout:
            return False

    def probe(name, shot=True):
        # 先等两帧：截图之后浏览器的动画时钟会停一小会儿，紧接着读到的透明度还是截图那一刻的旧值
        page.evaluate("() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        info = page.evaluate(STARTUP_PROBE)
        info["elapsed"] = page.evaluate("Math.round(performance.now() - window.stepStartup.startedAt)")
        errors.extend(f"{name}: {e}" for e in watch.all)
        watch.clear()
        if shot:
            screenshot(page, f"startup-{name}")
        return info

    pull_at = timeline["pullAt"]

    # 光扫只发生一次；从启动开始就采样，避免交棒检查把短暂的扫光窗口挤过去。
    page.evaluate("""() => {
      window.__sweep = { samples: [], done: false };
      const tick = () => {
        const elapsed = performance.now() - window.stepStartup.startedAt;
        const opacity = Number(getComputedStyle(document.querySelector('.welcome__sweep')).opacity);
        if (elapsed >= window.stepStartup.T.welcomeIn[0] - 500 && elapsed <= window.stepStartup.T.welcomeIn[0] + 2000) {
          window.__sweep.samples.push({ elapsed: Math.round(elapsed), opacity });
        }
        if (elapsed >= window.stepStartup.T.welcomeIn[0] + 2000) { window.__sweep.done = true; return; }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    }""")

    report.add("startup wake 第 42 帧衔接锚点与独立实测一致", face_matches(page.evaluate(STARTUP_PROBE)),
               expected=WAKE_FACE, actual=page.evaluate("window.stepFaceMeta.face"))
    wake_meta = page.evaluate("window.stepFaceMeta.frame")
    report.add("startup wake 素材为 24fps、60 帧、2.5 秒",
               wake_meta["fps"] == 24 and wake_meta["frames"] == 60
               and abs(wake_meta["frames"] / wake_meta["fps"] - 2.5) < 0.001, frame=wake_meta)
    duration_ok = 15000 <= timeline["end"] <= 16000 if has_pull else 14000 <= timeline["end"] <= 15000
    report.add("startup 总时长符合当前拉远模式", duration_ok, end=timeline["end"], hasPull=has_pull)
    a11y = page.evaluate(STARTUP_PROBE)
    report.add("startup 启动期间工作台 inert、跳过按钮可访问",
               a11y["workbenchInert"] and not a11y["skipInAriaHidden"]
               and a11y["skipLabel"] == "跳过启动动画" and a11y["startupAriaHidden"] is None,
               workbenchInert=a11y["workbenchInert"], skipInAriaHidden=a11y["skipInAriaHidden"],
               skipLabel=a11y["skipLabel"], startupAriaHidden=a11y["startupAriaHidden"])
    report.add("startup 页面加载不移动焦点", a11y["activeElement"] == "",
               activeElement=a11y["activeElement"])

    at_time(500)
    s500 = probe("0.5s", shot=True)
    shot500 = Image.open(SHOTS / "startup-0.5s.png").convert("RGB")
    arr500 = np.asarray(shot500, dtype=np.float32)
    lum500 = arr500[:, :, 0] * 0.2126 + arr500[:, :, 1] * 0.7152 + arr500[:, :, 2] * 0.0722
    fr = s500["faceRect"]
    # 页面截图 device_scale_factor=2；按人像卡实际屏幕矩形裁出中心区域
    x0, y0 = max(0, int(fr["l"] * 2)), max(0, int(fr["t"] * 2))
    x1, y1 = min(shot500.width, int(fr["r"] * 2)), min(shot500.height, int(fr["b"] * 2))
    core500 = lum500[y0:y1, x0:x1]
    bright500 = float(np.percentile(core500, 95)) if core500.size else 0
    mean500 = float(core500.mean()) if core500.size else 0
    report.add("startup 0.5s 人像卡区域已有可辨识亮度",
               float(s500["face"]) > 0.25 and bright500 > 28 and mean500 > 5,
               face=s500["face"], p95=round(bright500, 2), mean=round(mean500, 2), rect=fr)

    at_time(1200)
    s = probe("1.2s")
    report.add("startup 1.2s 特写视频已起播", (not s["faceVideo"]["paused"]) and 0 < s["faceVideo"]["t"] < 2.5, faceVideo=s["faceVideo"])
    at_time(3000)
    s3 = probe("3.0s")
    diffs = face_pixel_diffs(page, s3, SHOTS / "startup-3.0s.png", range(42, 47))
    held_frame = int(diffs["bestFrame"]) if diffs["bestFrame"] is not None else -1
    report.add("startup 3.0s 停在第 42–46 帧且人像卡显示对应素材帧（像素证据）",
               s3["faceVideo"]["paused"] and 42 <= held_frame <= 46
               and diffs["closed"] > 8 and diffs["best"] < 8,
               faceVideo=s3["faceVideo"], bestFrame=held_frame, diffs=diffs)
    at_time(3800)
    s = probe("3.8s")
    report.add("startup 3.8s 特写视频准确停在第 42–46 帧",
               s["faceVideo"]["paused"] and 42 / 24 - 0.03 <= s["faceVideo"]["t"] <= 46 / 24 + 0.03,
               faceVideo=s["faceVideo"], expected=[42 / 24, 46 / 24])
    at_time(pull_at - 40)
    pushed = probe("拉远前推近", shot=False)
    report.add("startup 停帧推近到拉远前达到 1.02", 1.018 <= pushed["faceScale"] <= 1.022,
               scale=pushed["faceScale"], expected=1.02)

    if has_pull:
        # 页面内逐帧记录虚焦起点到拉远完全清晰：不透明度、模糊半径和两条视频的时钟一起钉住。
        page.evaluate("""() => {
          window.__crossfade = { samples: [], done: false };
          const blur = (el) => { const m = getComputedStyle(el).filter.match(/blur\(([\d.]+)px\)/); return m ? Number(m[1]) : 0; };
          const tick = () => {
            const elapsed = performance.now() - window.stepStartup.startedAt;
            const faceEl = document.querySelector('#startupFace'), pullEl = document.querySelector('#startupPull');
            const faceVideo = document.querySelector('#startupFaceVideo'), pullVideo = document.querySelector('#startupPullVideo');
            const face = Number(getComputedStyle(faceEl).opacity), pull = Number(getComputedStyle(pullEl).opacity);
            const bridge = Number(getComputedStyle(document.querySelector('#startupBridge')).opacity);
            const start = window.stepStartup.T.pullAt - window.stepStartup.FACE_DEFOCUS_RAMP - 40;
            const end = window.stepStartup.T.pullAt + window.stepStartup.PULL_DEFOCUS_DURATION + 800;
            if (elapsed >= start && elapsed <= end) {
              window.__crossfade.samples.push({ elapsed: Math.round(elapsed), face, pull, bridge, max: Math.max(face, pull),
                faceBlur: blur(faceEl), pullBlur: blur(pullEl), faceWidth: faceEl.offsetWidth,
                wakeT: faceVideo.currentTime, wakePaused: faceVideo.paused, wakeClosed: window.stepStartup.wakeClosed,
                pullT: pullVideo.currentTime, pullPaused: pullVideo.paused });
            }
            if (elapsed >= end) { window.__crossfade.done = true; return; }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        # 黑幕淡出也在页面内逐帧记录；截图会让动画时钟短暂停走，事后再等中间态会漏采。
        page.evaluate("""() => {
          window.__voidFade = { samples: [], done: false };
          const tick = () => {
            const elapsed = performance.now() - window.stepStartup.startedAt;
            if (elapsed >= window.stepStartup.T.pullAt - 50 && elapsed <= window.stepStartup.T.pullAt + 2050) {
              window.__voidFade.samples.push({ elapsed: Math.round(elapsed),
                opacity: Number(getComputedStyle(document.querySelector('#stageVoid')).opacity) });
            }
            if (elapsed >= window.stepStartup.T.pullAt + 2050) { window.__voidFade.done = true; return; }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        # 记录起手后 420ms 的真实矩形：FADE=450ms，卡片必须一直不动。
        page.evaluate("""() => {
          window.__pullMotion = { samples: [], done: false };
          const tick = () => {
            const p = document.querySelector('#startupPull');
            if (!p.hidden) {
              const r = p.getBoundingClientRect();
              window.__pullMotion.samples.push({ l: r.left, t: r.top, r: r.right, b: r.bottom });
            }
            if (performance.now() - window.stepStartup.startedAt >= window.stepStartup.T.pullAt + 420) {
              window.__pullMotion.done = true; return;
            }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        # 同步截住拉远视频的 play()：记下调用那一刻卡片的不透明度，比事后按帧看 currentTime 更直接。
        page.evaluate("""() => {
          window.__pullPlayCalls = [];
          const nativePlay = HTMLMediaElement.prototype.play;
          HTMLMediaElement.prototype.play = function (...args) {
            if (this.id === 'startupPullVideo') {
              const p = document.querySelector('#startupPull');
              window.__pullPlayCalls.push({ elapsed: Math.round(performance.now() - window.stepStartup.startedAt),
                pull: p.hidden ? 0 : Number(getComputedStyle(p).opacity), pullT: this.currentTime });
            }
            return nativePlay.apply(this, args);
          };
        }""")
        # 拉远卡出现的瞬间先读几何，再做耗时像素截图，避免卡片已经进入移动段。
        shown = until("() => !document.querySelector('#startupPull').hidden", timeout=pull_at + 5000)
        s = probe("拉远起手", shot=False)
        p, r = s["pull"], s["pull"]["rect"]
        report.add("startup 拉远卡到点出现", shown and not p["hidden"], elapsed=s["elapsed"], pullAt=pull_at)
        report.add("startup 拉远视频计算样式为 fill（整幅画面不裁切）", p["objectFit"] == "fill", objectFit=p["objectFit"])
        report.add("startup 拉远卡起手时整幅画面在视口内", inside(r, s["vw"], s["vh"]), rect=r)
        report.add("startup 拉远起手未因视口收边破坏对位", not p["alignmentClamped"], clamped=p["alignmentClamped"])
        if s["faces"]:
            a, b = s["faces"]["before"], s["faces"]["after"]
            report.add("startup 拉远起手面部锚点公式自洽（矩形辅助，非像素证据）",
                       near(a["x"], b["x"], 6) and near(a["y"], b["y"], 6) and 0.9 < b["eye"] / a["eye"] < 1.1,
                       before=a, after=b)
        until("() => window.__pullMotion && window.__pullMotion.done", timeout=3000)
        motion = page.evaluate("window.__pullMotion")
        rects = motion["samples"]
        drift = max((max(r[k] for r in rects) - min(r[k] for r in rects) for k in ("l", "t", "r", "b")), default=999)
        report.add("startup 拉远起手后 0.42 秒卡片仍不动", motion["done"] and len(rects) > 5 and drift <= 0.6,
                   samples=len(rects), maxDrift=round(drift, 3))
        until("() => window.__crossfade && window.__crossfade.done", timeout=3000)
        crossfade = page.evaluate("window.__crossfade")
        crossing = next((x for x in crossfade["samples"] if x["pull"] >= 0.5), None)
        report.add("startup 拉远淡入首次过 0.5 时 wake 暂停在闭眼帧（逐帧计算样式）",
                   blink_window_ok(crossing) and crossing["wakePaused"], crossing=crossing)
        window_samples = [x for x in crossfade["samples"] if pull_at <= x["elapsed"] <= pull_at + page.evaluate("window.stepStartup.CROSSFADE")]
        report.add("startup 换镜窗口内两层不会同时接近不可见",
                   crossfade["done"] and bool(window_samples) and min(x["max"] for x in window_samples) >= 0.95,
                   minMaxOpacity=round(min((x["max"] for x in window_samples), default=0), 3),
                   samples=len(window_samples))
        overlap = [x for x in crossfade["samples"] if x["pull"] >= 0.25 and x["face"] >= 0.25]
        min_face_blur = min((x["faceBlur"] for x in overlap), default=0)
        min_pull_blur = min((x["pullBlur"] for x in overlap), default=0)
        report.add("startup 双层权重均 ≥25% 的每一帧两卡模糊都 ≥10px",
                   bool(overlap) and min_face_blur >= 10 and min_pull_blur >= 10,
                   samples=len(overlap), minFaceBlur=round(min_face_blur, 3), minPullBlur=round(min_pull_blur, 3))
        fade_samples = [x for x in crossfade["samples"]
                        if pull_at - 10 <= x["elapsed"] <= pull_at + page.evaluate("window.stepStartup.CROSSFADE") + 40]
        closed_ok = bool(fade_samples) and all(x["wakePaused"] and abs(x["wakeT"] - 48 / 24) < 1 / 24 + 0.01
                                               for x in fade_samples)
        report.add("startup 整个人像卡淡化期间 wake 暂停在第一个完全闭眼帧（误差 <1 帧）",
                   closed_ok, samples=len(fade_samples),
                   minT=min((x["wakeT"] for x in fade_samples), default=None),
                   maxT=max((x["wakeT"] for x in fade_samples), default=None),
                   allPaused=all(x["wakePaused"] for x in fade_samples))
        first_motion = next((i for i, x in enumerate(crossfade["samples"]) if x["pullT"] > .001), None)
        preplay = [x for x in crossfade["samples"][:first_motion] if x["elapsed"] >= pull_at] if first_motion is not None else []
        first_motion_sample = crossfade["samples"][first_motion] if first_motion is not None else None
        play_calls = page.evaluate("window.__pullPlayCalls || []")
        first_call = play_calls[0] if play_calls else None
        report.add("startup 拉远卡不透明度超过 0.85 才起播（play() 调用时同步记录，此前 currentTime=0）",
                   pull_play_delay_ok(crossfade["samples"], pull_at) and first_call is not None
                   and first_call["pull"] >= PULL_PLAY_THRESHOLD and first_call["pullT"] <= .001,
                   threshold=PULL_PLAY_THRESHOLD, playCalls=play_calls, samples=len(preplay),
                   maxT=max((x["pullT"] for x in preplay), default=None),
                   lastOpacity=round(preplay[-1]["pull"], 3) if preplay else None,
                   firstMotionOpacity=round(first_motion_sample["pull"], 3) if first_motion_sample else None)
        fade_end = next((x for x in crossfade["samples"] if x["elapsed"] >= pull_at and x["pull"] >= 0.999), None)
        clear = next((x for x in crossfade["samples"] if fade_end and x["elapsed"] >= fade_end["elapsed"]
                      and x["pullBlur"] <= 0.01), None)
        report.add("startup 拉远卡在淡入结束后 150ms 内模糊回到 0",
                   fade_end is not None and clear is not None and clear["elapsed"] - fade_end["elapsed"] <= 150,
                   fadeEnd=fade_end["elapsed"] if fade_end else None,
                   clearAt=clear["elapsed"] if clear else None,
                   delta=clear["elapsed"] - fade_end["elapsed"] if fade_end and clear else None)
        peak = max((x["faceBlur"] for x in crossfade["samples"]), default=0)
        expected_peak = (crossfade["samples"][0]["faceWidth"] * 0.031) if crossfade["samples"] else 0
        report.add("startup 虚焦峰值按人像卡宽度 0.031 倍计算",
                   abs(peak - expected_peak) <= 0.5, peak=round(peak, 3), expected=round(expected_peak, 3),
                   faceWidth=crossfade["samples"][0]["faceWidth"] if crossfade["samples"] else None)
        report.add("startup wake→pull 交叠有柔光桥接",
                   any(x["bridge"] > 0.02 for x in crossfade["samples"]),
                   maxBridgeOpacity=round(max((x["bridge"] for x in crossfade["samples"]), default=0), 3))

    if has_pull:
        # 等卡片真正显形、人像卡退场、底色开始下降；截图会短暂停住动画时钟，不能按 +700ms 硬取。
        until("""() => {
          const p = document.querySelector('#startupPull'), f = document.querySelector('#startupFace');
          const fill = Number(getComputedStyle(document.querySelector('.startup__pull-frame'), '::before').opacity);
          return !p.hidden && Number(getComputedStyle(p).opacity) >= .99
            && Number(getComputedStyle(f).opacity) <= .01 && fill > 0 && fill < 1
            && document.querySelector('#startupPullVideo').currentTime > .6;
        }""", timeout=4000)
        s = probe("拉远中段")
        p = s["pull"]
        report.add("startup 拉远视频在播、卡片已完全显形",
                   (not p["hidden"]) and (not p["paused"]) and p["t"] > 0.6 and float(p["opacity"]) >= 0.99 and p["rate"] > 1,
                   pull=p)
        report.add("startup 拉远中人像卡已退场、卡片底色跟着黑幕在退",
                   float(s["face"]) <= 0.01 and 0 < float(p["fill"]) < 1, face=s["face"], fill=p["fill"])
        report.add("startup 拉远中跳过按钮不压水印", not overlaps(s["pullMark"], s["skip"]), mark=s["pullMark"], skip=s["skip"])
        report.add("startup 拉远中署名不压水印", not overlaps(s["pullMark"], s["credit"]), mark=s["pullMark"], credit=s["credit"])

        until("() => window.__voidFade && window.__voidFade.done", timeout=3000)
        void_fade = page.evaluate("window.__voidFade")
        void_mid = [x for x in void_fade["samples"] if 0.2 < x["opacity"] < 0.8]
        report.add("startup 黑幕淡出经过中间态", void_fade["done"] and bool(void_mid),
                   void=void_mid[len(void_mid) // 2]["opacity"] if void_mid else None,
                   elapsed=void_mid[len(void_mid) // 2]["elapsed"] if void_mid else None,
                   samples=len(void_fade["samples"]))

        # 交棒两层同时 >0.2 的窗口：从交棒前 120ms 开始按帧记录，拉远卡隐藏后停止
        page.evaluate("""() => {
          window.__handoff = { samples: [], done: false };
          const tick = () => {
            const pull = document.querySelector('#startupPull'), fig = document.querySelector('#figure');
            const bridge = document.querySelector('#startupBridge');
            const po = Number(getComputedStyle(pull).opacity), fo = Number(getComputedStyle(fig).opacity);
            window.__handoff.samples.push({ t: performance.now() - window.stepStartup.startedAt, pull: po, figure: fo,
              bridgeHidden: bridge.hidden, bridgeOpacity: Number(getComputedStyle(bridge).opacity) });
            if (pull.hidden && fo > 0.99) { window.__handoff.done = true; return; }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        # 交棒几何必须在 handoffStarted 翻真的那一刻读；ended 可能比交棒定时器早一帧。
        page.evaluate("""() => {
          window.__endedInfo = null;
          const v = document.querySelector('#startupPullVideo');
          const capture = () => {
            const p = document.querySelector('#startupPull'), r = p.getBoundingClientRect();
            const round = (o) => Object.fromEntries(Object.entries(o).map(([k,v]) => [k, Math.round(v*10)/10]));
            const zone = (q, l, t, rr, b) => round({ l: q.left+l*q.width, t: q.top+t*q.height,
              r: q.left+rr*q.width, b: q.top+b*q.height, w: q.width*(rr-l), h: q.height*(b-t) });
            const fig = document.querySelector('#figure'), im = window.stepStage.displayMeta || window.stepStage.meta;
            const gv = document.querySelector('#figureVideo');
            const fr = fig.getBoundingClientRect();
            const dr = window.stepStage.displayRect || fr;
            const box = (q, m) => round({ l:q.left+q.width*m.figure.x0/m.frame.w, t:q.top+q.height*m.figure.y0/m.frame.h,
              w:q.width*(m.figure.x1-m.figure.x0)/m.frame.w, h:q.height*(m.figure.y1-m.figure.y0)/m.frame.h });
            window.__endedInfo = { elapsed: Math.round(performance.now()-window.stepStartup.startedAt),
              pull: { hidden:p.hidden, rect:round({l:r.left,t:r.top,r:r.right,b:r.bottom}) },
              idleFigure: box(dr, im), pullFigure: box(r, window.stepPullMeta),
              pullMark: zone(r,.68,.93,.995,.995),
              skip: (() => { const q = document.querySelector('#startupSkip').getBoundingClientRect();
                return round({ l:q.left, t:q.top, r:q.right, b:q.bottom }); })(),
              figureVideo: { hidden:gv.hidden, paused:gv.paused, t:gv.currentTime },
              pullEnded: v.ended, handoffStarted: window.stepStartup.handoffStarted,
              vw:innerWidth, vh:innerHeight };
          };
          const tick = () => {
            if (window.stepStartup.handoffStarted) capture();
            else requestAnimationFrame(tick);
          };
          tick();
        }""")
        ok = until("() => window.__handoff && window.__handoff.done", timeout=3000)
        handoff = page.evaluate("window.__handoff.samples")
        visible = [x for x in handoff if x["pull"] > 0.2 and x["figure"] > 0.2]
        overlap_ms = (visible[-1]["t"] - visible[0]["t"]) if visible else 0
        report.add("startup 交棒两层同时 >0.2 的窗口 ≤220ms", ok and 0 < overlap_ms <= 220,
                   overlapMs=round(overlap_ms, 1), samples=len(handoff), first=visible[0] if visible else None,
                   last=visible[-1] if visible else None)
        # 交棒柔光必须在真实渲染出的交棒淡出起点 ±60ms 内可见，并与这 160ms 淡出重叠。
        # 锚点取 pull 首次离开 1 的那一帧，不把 Web Animations 尚未开始渲染的 pending 帧算进去。
        handoff_at = page.evaluate("window.stepStartup.handoffAt")
        fade_starts = [x["t"] for x in handoff if x["t"] >= handoff_at - 100 and x["pull"] < 0.999]
        fade_start = min(fade_starts) if fade_starts else None
        bridge_window = [x for x in handoff if fade_start is not None and abs(x["t"] - fade_start) <= 60]
        bridge_overlap = [x for x in handoff if fade_start is not None and not x["bridgeHidden"]
                          and x["bridgeOpacity"] >= 0.2 and 0 < x["pull"] < 1
                          and fade_start <= x["t"] <= fade_start + 160]
        bridge_max = max((x["bridgeOpacity"] for x in bridge_window), default=0)
        report.add("startup 交棒柔光在真实交棒 ±60ms 可见且与 160ms 淡出重叠（逐帧计算样式）",
                   fade_start is not None and bool(bridge_window) and bridge_max <= 0.5
                   and any(not x["bridgeHidden"] and x["bridgeOpacity"] >= 0.2 for x in bridge_window)
                   and bool(bridge_overlap), handoffAt=round(handoff_at, 1),
                   renderedFadeStart=round(fade_start, 1) if fade_start is not None else None,
                   renderDelay=round(fade_start - handoff_at, 1) if fade_start is not None else None,
                   maxOpacity=round(bridge_max, 3),
                   visibleSamples=sum(not x["bridgeHidden"] and x["bridgeOpacity"] >= 0.2 for x in bridge_window),
                   overlapSamples=len(bridge_overlap))

        # 交棒这一秒里有两个过渡态要看，两个都取完样再截图：截图耗时会把后一个取样推出窗口。
        # 160ms 的淡入不能靠事后等待；用已录下的逐帧样本证明它确实经过中间态。
        mid_samples = [x for x in handoff if 0.05 < x["figure"] < 0.95]
        report.add("startup 全身淡入经过中间态", bool(mid_samples),
                   figure=mid_samples[len(mid_samples) // 2]["figure"] if mid_samples else None,
                   elapsed=mid_samples[len(mid_samples) // 2]["t"] if mid_samples else None)
        page.wait_for_function("() => Boolean(window.__endedInfo)", timeout=3000, polling="raf")
        ended_info = page.evaluate("window.__endedInfo")
        a, b = ended_info["idleFigure"], ended_info["pullFigure"]
        aligned = all(near(a[k], b[k], 2) for k in ("l", "t", "w", "h")) \
            and near(a["l"] + a["w"], b["l"] + b["w"], 2)
        report.add("startup 交棒时拉远末帧全身与常驻角色对齐（含宽度）",
                   aligned and not ended_info["pull"]["hidden"], idle=a, pull=b)
        report.add("startup 交棒那一刻 pullVideo.ended 为真",
                   ended_info["pullEnded"] and ended_info["handoffStarted"], pullEnded=ended_info["pullEnded"],
                   handoffStarted=ended_info["handoffStarted"])
        fv = ended_info["figureVideo"]
        report.add("startup 交棒时常驻视频从头在播",
                   (not fv["hidden"]) and (not fv["paused"]) and 0 <= fv["t"] < 0.5,
                   figureVideo=fv)
        report.add("startup 拉远末帧整幅画面在视口内", inside(ended_info["pull"]["rect"], ended_info["vw"], ended_info["vh"]), rect=ended_info["pull"]["rect"])
        report.add("startup 交棒时跳过按钮不压水印", not overlaps(ended_info["pullMark"], ended_info["skip"]), mark=ended_info["pullMark"], skip=ended_info["skip"])
        s = ended_info
    else:
        ok = until("() => { const v = Number(getComputedStyle(document.querySelector('#figure')).opacity); return v > 0 && v < 1; }")
        s = probe("全身淡入中")
        report.add("startup 全身淡入经过中间态", ok, figure=s["figure"], elapsed=s["elapsed"])

    until("() => { const c = [...document.querySelectorAll('#startupWelcome .welcome__char')].map(e => Number(getComputedStyle(e).opacity)); return c[0] > .05 && c[c.length - 1] < .05; }")
    early = probe("欢迎语显影 early", shot=False)
    until("() => { const c = [...document.querySelectorAll('#startupWelcome .welcome__char')].map(e => Number(getComputedStyle(e).opacity)); return c[0] > .5 && c[c.length - 1] > .05; }")
    mid = probe("欢迎语显影 mid", shot=False)
    until("() => document.querySelector('#startupPull').hidden && Number(getComputedStyle(document.querySelector('#figure')).opacity) > .99 && Number(getComputedStyle(document.querySelector('#startupWelcome')).opacity) > 0")
    s = probe("交棒完成")
    report.add("startup 交棒完成：拉远卡退场、全身显形、欢迎语浮现",
               s["pull"]["hidden"] and s["figure"] == "1.00" and float(s["welcome"]) > 0,
               pull=s["pull"], figure=s["figure"], welcome=s["welcome"])
    report.add("startup 欢迎语浮现时跳过按钮不压水印", not overlaps(s["idleMark"], s["skip"]), mark=s["idleMark"], skip=s["skip"])
    report.add("startup 欢迎语浮现时署名不压水印", not overlaps(s["idleMark"], s["credit"]), mark=s["idleMark"], credit=s["credit"])
    report.add("startup 欢迎语逐字显影采样确实在推进",
               max(early["welcomeChars"]) > 0 and max(mid["welcomeChars"]) > max(early["welcomeChars"]),
               earlyMax=max(early["welcomeChars"]), midMax=max(mid["welcomeChars"]))
    # 逐字显影：早期首字已现、末字未现；中段首字近完成、末字开始现
    ec, mc = early["welcomeChars"], mid["welcomeChars"]
    report.add("startup 欢迎语字符逐字显影而非整块出现",
               len(ec) == 15 and ec[0] > 0.05 and ec[-1] < 0.05 and mc[0] > ec[0] and mc[-1] > ec[-1],
               early=ec, mid=mc)
    welcome_delays = welcome_char_delays(page)
    report.add("startup 欢迎语实际动画 delay 为品牌 55ms、副标题 42ms 且副标题晚 260ms",
               welcome_stagger_ok(welcome_delays), delays=welcome_delays)
    hold_info = actual_welcome_hold(page)
    hold = hold_info["hold"] if hold_info else -1
    report.add("startup 欢迎语静态停留 2.2–3.0 秒（实际动画起止）",
               2200 <= hold <= 3000, actual=hold_info)
    at_time(timeline["welcomeRevealEnd"] + 250)
    probe("欢迎语显影完成", shot=False)
    welcome_shot = EVIDENCE / "welcome-final.png"
    page.screenshot(path=str(welcome_shot))
    welcome_pixels = welcome_glyph_pixels(page, welcome_shot)
    report.add("startup 欢迎语品牌 8 个字母逐个有亮像素（像素证据）",
               len(welcome_pixels["counts"][:8]) == 8 and min(welcome_pixels["counts"][:8]) >= 16,
               counts=welcome_pixels["counts"][:8], shot=str(welcome_shot))
    report.add("startup 欢迎语副标题 7 个字逐个有亮像素（像素证据）",
               len(welcome_pixels["counts"][8:]) == 7 and min(welcome_pixels["counts"][8:]) >= 16,
               counts=welcome_pixels["counts"][8:], shot=str(welcome_shot))
    report.add("startup 欢迎语文案与字符字距正确",
               s["welcomeText"] == {"brand": "StepCode", "line": "把想法写成代码"}
               and s["welcomeLetterSpacing"] == "normal" and s["markLetterSpacing"] == "normal",
               text=s["welcomeText"], welcomeLetterSpacing=s["welcomeLetterSpacing"],
               markLetterSpacing=s["markLetterSpacing"])
    first_mean, last_mean = welcome_pixels["means"][0], welcome_pixels["means"][7]
    gradient_ok = (min(first_mean) > 120 and last_mean[2] > last_mean[0] + 20
                   and last_mean[2] > last_mean[1] + 10)
    report.add("startup 欢迎语渐变跨词变化：首字母冰白、末字母偏紫（像素证据）",
               gradient_ok, first=first_mean, last=last_mean)
    sweep_anim = page.evaluate("""() => document.getAnimations().filter((a) => a.effect.target.classList.contains('welcome__sweep'))
      .map((a) => ({ duration: a.effect.getTiming().duration, iterations: a.effect.getTiming().iterations }))""")
    sweep_samples = page.evaluate("window.__sweep.samples")
    report.add("startup 欢迎语光扫只发生一次且中途确实可见",
               len(sweep_anim) == 1 and sweep_anim[0]["iterations"] == 1
               and any(x["opacity"] > 0.05 for x in sweep_samples),
               animations=sweep_anim, maxOpacity=max((x["opacity"] for x in sweep_samples), default=0))

    # 120ms 的收束按帧追会漏；在动画创建那一刻截住关键帧和真实矩形，再放它继续跑。
    page.evaluate("""() => {
      window.__settleRec = null;
      const animate = Element.prototype.animate;
      Element.prototype.animate = function (keyframes, options) {
        const anim = animate.call(this, keyframes, options);
        if (this.id === 'startupSettle' && options && options.duration === 120) {
          const r = this.getBoundingClientRect();
          window.__settleRec = { duration: options.duration, hidden: this.hidden,
            peak: Math.max(...keyframes.map((k) => Number(k.opacity) || 0)),
            rect: { l:r.left, t:r.top, r:r.right, b:r.bottom } };
        }
        return anim;
      };
    }""")
    at_time(timeline["workbenchIn"][0] + 250)
    settling = probe("工作台收束", shot=False)
    settle_rec = page.evaluate("window.__settleRec")
    report.add("startup 工作台入场有 100–150ms 柔光收束",
               settle_rec is not None and 100 <= settle_rec["duration"] <= 150
               and 0 < settle_rec["peak"] <= 0.5 and not settle_rec["hidden"]
               and not overlaps(settle_rec["rect"], settling["idleMark"]), settle=settle_rec)
    child_anims = workbench_child_animations(page)
    child_ok = (len(child_anims) == 7 and all(x["duration"] == 420 for x in child_anims)
                and all(abs((child_anims[i + 1]["delay"] - child_anims[i]["delay"]) - 70) <= 1
                        for i in range(len(child_anims) - 1)))
    report.add("startup 工作台 7 个子块按 70ms 错峰、420ms 落位", child_ok, animations=child_anims)

    # 自然结束前把焦点放进启动层，隐藏后应交给重播按钮；页面加载和尺寸重播不抢焦点。
    page.focus("#startupSkip")
    at_time(timeline["end"] + 800)
    s = probe("终态")
    report.add("startup 自然结束且焦点在启动层时移到重播按钮", s["activeElement"] == "startupReplay",
               activeElement=s["activeElement"])
    if has_pull:
        normal_timing = startup_timing(page)
        report.add("startup 正常时序：交棒、欢迎语、柔光峰值与结束保持原排期",
                   normal_pull_timing_ok(normal_timing), timing=normal_timing)
    report.add("startup 进入终态",
               (not s["starting"]) and s["startupHidden"] and s["figure"] == "1.00" and s["workbench"] == "1.00"
               and not s["unlit"] and s["pull"]["hidden"] and s["bridge"]["hidden"] and s["settle"]["hidden"]
               and not s["workbenchInert"], row=s)
    report.add("startup 全程控制台 0 错误", not errors, errors=errors)

    # 跳过：等拉远确实开始后再点，点完等终态条件，不按固定睡眠取样。
    page.goto(url, wait_until="load")
    page.wait_for_function("() => { const v = document.querySelector('#startupPullVideo'); return !document.querySelector('#startupPull').hidden && !v.paused && v.currentTime > .3; }", timeout=15000)
    page.click("#startupSkip")
    page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
    skipped = page.evaluate(STARTUP_PROBE)
    report.add("startup 拉远途中跳过后进入终态",
               (not skipped["starting"]) and skipped["startupHidden"] and skipped["figure"] == "1.00"
               and skipped["workbench"] == "1.00" and skipped["pull"]["hidden"] and skipped["pull"]["paused"]
               and skipped["faceVideo"]["paused"] and not skipped["workbenchInert"]
               and skipped["activeElement"] == "startupReplay",
               pull=skipped["pull"], faceVideo=skipped["faceVideo"], activeElement=skipped["activeElement"])

    # 重播：等新的 startedAt 和 wake 起播条件，不睡 1.5 秒。
    previous = skipped["startedAt"]
    page.click("#startupReplay")
    page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=3000, polling="raf")
    page.wait_for_function("() => { const v = document.querySelector('#startupFaceVideo'); return !v.paused && v.currentTime > .1; }", timeout=5000, polling="raf")
    replayed = page.evaluate(STARTUP_PROBE)
    report.add("startup 重播从头开始且焦点移到跳过按钮",
               replayed["starting"] and (not replayed["startupHidden"]) and (not replayed["faceVideo"]["paused"])
               and replayed["faceVideo"]["t"] < 1.5 and replayed["pull"]["hidden"] and replayed["workbenchInert"]
               and replayed["activeElement"] == "startupSkip",
               faceVideo=replayed["faceVideo"], activeElement=replayed["activeElement"])

    # 启动期间改窗口尺寸：尺寸稳定后应从头重播，而不是停在旧几何上
    previous = replayed["startedAt"]
    page.set_viewport_size({"width": 1100, "height": 700})
    page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=5000, polling="raf")
    resized = page.evaluate(STARTUP_PROBE)
    report.add("startup 改窗口尺寸后重播且不移动焦点",
               resized["starting"] and resized["startedAt"] > replayed["startedAt"]
               and resized["activeElement"] == replayed["activeElement"],
               startedAt=[replayed["startedAt"], resized["startedAt"]],
               activeElement=[replayed["activeElement"], resized["activeElement"]])

    # 工作台 inert 时不能真实聚焦输入框；派发合成按键验证全局快捷键仍明确排除输入控件。
    page.evaluate("""() => document.querySelector('.wb__input input').dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }))""")
    typed = page.evaluate(STARTUP_PROBE)
    report.add("startup 输入框按键不误杀动画", typed["starting"] and not watch.page_errors, errors=list(watch.page_errors))
    page.evaluate("""() => document.querySelector('.wb__input input').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))""")
    escaped = page.evaluate(STARTUP_PROBE)
    report.add("startup 输入框里的 Escape 不跳过启动", escaped["starting"] and not escaped["startupHidden"],
               starting=escaped["starting"], startupHidden=escaped["startupHidden"])
    watch.clear()


def startup_mark(browser, url, watch, report):
    """开场字标：三档视口量像素、布局与退场，并检查跳过后重播和拉远 404 回落。"""
    for w, h in SIZES:
        context = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=2)
        page = watch.watch(context.new_page())
        try:
            page.goto(url, wait_until="load")
            started = page.evaluate("window.stepStartup.startedAt")

            def at(ms):
                since = page.evaluate("window.stepStartup.startedAt")
                page.wait_for_function("([s, t]) => performance.now() - s >= t", arg=[since, ms], timeout=15000)

            def probe(name, shot=False):
                two_frames(page)
                info = page.evaluate(STARTUP_PROBE)
                info["elapsed"] = page.evaluate("Math.round(performance.now() - window.stepStartup.startedAt)")
                path = screenshot(page, f"mark-{w}x{h}-{name}") if shot else None
                return info, path

            at(1700)
            s17, shot17 = probe("1.7s", shot=True)
            pixels17 = mark_glyph_pixels(page, shot17)
            report.add(f"startup 字标 {w}x{h} 1.7s 8 个字母逐个有亮像素（像素证据）",
                       mark_fully_visible(s17) and mark_pixels_ok(pixels17),
                       counts=pixels17["counts"], shot=str(shot17), mark=s17["mark"])

            at(3000)
            s3, _ = probe("3.0s")
            rect = s3["mark"]["rect"]
            report.add(f"startup 字标 {w}x{h} 3.0s 矩形完整在视口内", inside(rect, w, h), rect=rect)
            report.add(f"startup 字标 {w}x{h} 3.0s 不与人像卡相交",
                       not overlaps(rect, s3["faceRect"]), mark=rect, face=s3["faceRect"])
            report.add(f"startup 字标 {w}x{h} 3.0s 不与署名相交",
                       not overlaps(rect, s3["credit"]), mark=rect, credit=s3["credit"])
            report.add(f"startup 字标 {w}x{h} 3.0s 不与跳过按钮相交",
                       not overlaps(rect, s3["skip"]), mark=rect, skip=s3["skip"])

            at(4500)
            s45, shot45 = probe("4.5s", shot=True)
            pixels45 = mark_glyph_pixels(page, shot45)
            report.add(f"startup 字标 {w}x{h} 4.5s 仍完整且有亮像素",
                       mark_fully_visible(s45) and mark_pixels_ok(pixels45),
                       counts=pixels45["counts"], shot=str(shot45))

            at(6200)
            s62, _ = probe("6.2s")
            report.add(f"startup 字标 {w}x{h} 6.2s 已不可见", mark_is_hidden(s62), mark=s62["mark"])

            # 2.0s 跳过 → 整层隐藏；重播后字标必须从干净初始态再来一次
            page.goto(url, wait_until="load")
            started = page.evaluate("window.stepStartup.startedAt")
            at(2000)
            page.click("#startupSkip")
            page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
            skipped = page.evaluate(STARTUP_PROBE)
            report.add(f"startup 字标 {w}x{h} 2.0s 跳过后整层隐藏",
                       skipped["startupHidden"] and not skipped["starting"], startupHidden=skipped["startupHidden"])
            previous = skipped["startedAt"]
            page.click("#startupReplay")
            page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=3000, polling="raf")
            started = page.evaluate("window.stepStartup.startedAt")
            at(1700)
            replayed, replay_shot = probe("重播-1.7s", shot=True)
            replay_pixels = mark_glyph_pixels(page, replay_shot)
            report.add(f"startup 字标 {w}x{h} 跳过后重播 1.7s 再次完整出现",
                       mark_fully_visible(replayed) and mark_pixels_ok(replay_pixels),
                       counts=replay_pixels["counts"], shot=str(replay_shot))
        finally:
            context.close()
            watch.clear()

    # 拉远视频 404：时间线仍按 pullAt 退场，不能把字标一起卡住
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
    page.route("**/assets/pull.webm", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        started = page.evaluate("window.stepStartup.startedAt")
        page.wait_for_function("(s) => performance.now() - s >= 1700", arg=started, timeout=10000)
        two_frames(page)
        fallback17 = page.evaluate(STARTUP_PROBE)
        shot = screenshot(page, "mark-pull-404-1.7s")
        pixels = mark_glyph_pixels(page, shot)
        report.add("startup 字标拉远 404 时 1.7s 照常出现（像素证据）",
                   mark_fully_visible(fallback17) and mark_pixels_ok(pixels),
                   counts=pixels["counts"], shot=str(shot))
        page.wait_for_function("(s) => performance.now() - s >= 6200", arg=started, timeout=10000)
        two_frames(page)
        fallback62 = page.evaluate(STARTUP_PROBE)
        pull_error = page.evaluate("Boolean(document.querySelector('#startupPullVideo').error)")
        report.add("startup 字标拉远 404 时仍在 pullAt 后退场",
                   pull_error and fallback62["pull"]["hidden"] and mark_is_hidden(fallback62),
                   pullError=pull_error, pull=fallback62["pull"], mark=fallback62["mark"])
        figure_durations = page.evaluate("""() => (window.__startupAnimations || [])
          .filter((r) => r.target === 'figure' && r.keyframes.length === 2
            && Number(r.keyframes[0].opacity) === 0 && Number(r.keyframes[1].opacity) === 1)
          .map((r) => r.options.duration)""")
        report.add("startup 元数据在+拉远 404 的假拉远全身淡入固定为 1400ms",
                   figure_durations == [1400], durations=figure_durations)
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=20000, polling="raf")
        fallback_end = page.evaluate("""() => ({ duration: window.stepStartup.finishedAt - window.stepStartup.startedAt,
          planned: window.stepStartup.T.end, usePull: window.stepStartup.usePull,
          starting: document.documentElement.classList.contains('is-starting'),
          pullHidden: document.querySelector('#startupPull').hidden })""")
        report.add("startup 元数据在+拉远 404 时假拉远后续时间线仍约 15.5 秒且无异常",
                   15000 <= fallback_end["duration"] <= 16000 and not fallback_end["usePull"]
                   and not fallback_end["starting"] and fallback_end["pullHidden"] and not watch.page_errors,
                   timing=fallback_end, errors=list(watch.page_errors))
    finally:
        context.close()
        watch.clear()


def crossfade_pixel_evidence(browser, url, watch, report):
    """独立页面冻结换镜中点，避免截图干扰主时间线的逐帧采样。"""
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
    try:
        page.add_init_script(f"({PULL_FADE_RECORDER})()")
        page.goto(url, wait_until="load")
        crossing = pull_fade_crossing(page, timeout=8000)
        pixels = capture_wake_pull_pixels(page, crossing) if crossing else None
        report.add("startup 换镜中点 wake 位于第一个完全闭眼帧（冻结截图+素材像素证据）",
                   blink_window_ok(crossing) and pixels is not None and pixels["diff"] < 8
                   and 48 <= pixels["frame"] <= 50, crossing=crossing, pixels=pixels)
        report.add("startup 换镜中点虚焦版梯度能量 ≤ 不虚焦同刻的 60%（像素证据）",
                   pixels is not None and pixels["gradient"]["ratio"] <= 0.6,
                   gradient=pixels["gradient"] if pixels else None,
                   actual=pixels["actual"] if pixels else None, sharp=pixels["sharp"] if pixels else None)
    finally:
        page.close(); watch.clear()


def startup_alignment_pixel_evidence(browser, url, watch, report):
    """换镜起点的独立像素对位；不读取产品锚点常量作为期望值。"""
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
    try:
        page.add_init_script(f"({PULL_FADE_RECORDER})()")
        page.goto(url, wait_until="load")
        crossing = pull_fade_crossing(page, timeout=8000)
        alignment = capture_wake_pull_alignment(page, crossing)
        report.add("startup 换镜起点 wake 闭眼帧与 pull 首帧嘴部尺度/平移对位（尺度 ±0.02、平移 ≤6px）",
                   alignment_ok(alignment), crossing=crossing, alignment=alignment,
                   toleranceCss=6, scaleTolerance=.02)
    finally:
        page.close(); watch.clear()


def startup_motion_extras(browser, url, watch, report):
    """启动模式补跑：换镜像素、交棒前像素、三档交叠亮度、减少动态效果、file:// 与移动态蒙版。"""
    crossfade_pixel_evidence(browser, url, watch, report)
    startup_alignment_pixel_evidence(browser, url, watch, report)
    prehandoff_pull_pixels(browser, url, watch, report)
    # 三档视口各量一次 wake→pull 交叠亮度，保留采样截图与接触表
    for w, h in SIZES:
        sheet = luminance_curve(browser, url, watch, (w, h), f"{w}x{h}", report)
        report.add(f"{w}x{h} 亮度接触表已生成", sheet.exists(), path=str(sheet))

    # 移动态：把真实拉远卡摆到半程变换，量右缘剖面，防止静态样本掩盖移动时的硬边
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
    page.goto(url + "?startup=0", wait_until="load")
    page.evaluate("""() => {
      const back = document.createElement('div');
      back.style.cssText = 'position:fixed;inset:0;background:#000;z-index:9;';
      const style = document.createElement('style');
      style.textContent = '.startup__pull-frame::before{background:#fff!important;opacity:1!important}'
        + '.startup__pull video,.startup__skip{visibility:hidden}';
      const pull = document.getElementById('startupPull');
      Object.assign(pull.style, { left: '170px', top: '90px', width: '400px', height: '600px',
        transform: 'translate(90px, 30px) scale(.72)', opacity: '1' });
      document.getElementById('startup').hidden = false;
      pull.hidden = false;
      document.head.append(style); document.body.append(back);
    }""")
    page.wait_for_timeout(150)
    moving_shot = SHOTS / "mask-startup-moving.png"
    page.screenshot(path=str(moving_shot), clip={"x": 170, "y": 90, "width": 400, "height": 600})
    page.close()
    image = Image.open(moving_shot).convert("L")
    px = image.load()
    def mlum(fx, fy):
        return px[min(image.width - 1, int(fx * image.width)), min(image.height - 1, int(fy * image.height))]
    # 截图 clip 的是未变换容器；真正卡片左移/上移 90/30px 并缩到 .72，按屏幕坐标换算回容器比例
    def card_lum(fx, fy):
        return mlum((90 + fx * 400 * .72) / 400, (30 + fy * 600 * .72) / 600)
    right = [card_lum(f, .5) for f in (.88, .94, .97, .999)]
    low = [card_lum(f, .96) for f in (.948, .97, .985, .995, .999)]
    moving_ok = (right[0] >= 245 and 90 <= right[1] <= 170 and 40 <= right[2] <= 130 and right[3] <= 30
                 and min(low[:3]) >= 250 and 90 <= low[3] <= 160 and low[4] <= 40)
    report.add("startup 拉远移动态右缘无硬边且水印带仍不透明", moving_ok, right=right, right_low=low)
    watch.clear()

    # 减少动态效果：新动画不创建，直接终态；重播也不能把动画跑起来。
    context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    page = watch.watch(context.new_page())
    page.goto(url, wait_until="load")
    page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=5000)
    info = page.evaluate(REDUCED_PROBE)
    reduced_ok = ((not info["starting"]) and info["startupHidden"] and info["figureVideoHidden"]
                  and (not info["stillHidden"]) and info["stillWidth"] > 0 and info["pullHidden"]
                  and info["bridgeHidden"] and info["settleHidden"] and info["sweepDisplay"] == "none"
                  and all(c["opacity"] == 1 and c["transform"] == "none" and c["filter"] == "none"
                          for c in info["charStyles"])
                  and info["mark"]["opacity"] == 1 and info["mark"]["ruleScale"] == 1
                  and all(c["opacity"] == 1 and c["transform"] == "none" and c["filter"] == "none"
                          for c in info["mark"]["charStyles"]) and not watch.all)
    report.add("startup 减少动态效果下新动画直接呈现终态", reduced_ok, state=info, errors=list(watch.all))
    previous = page.evaluate("window.stepStartup.startedAt")
    page.click("#startupReplay")
    page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=3000, polling="raf")
    replay_info = page.evaluate("""() => ({ starting: document.documentElement.classList.contains('is-starting'),
      hidden: document.querySelector('#startup').hidden, inert: document.querySelector('#workbench').inert,
      animations: document.getAnimations().length })""")
    report.add("startup 减少动态效果下重播仍保持终态且不创建动画",
               not replay_info["starting"] and replay_info["hidden"] and not replay_info["inert"]
               and replay_info["animations"] == 0, state=replay_info)
    context.close()
    watch.clear()

    # file:// 直接打开：wake 在停帧前、pull 与 idle 都实际推进过，不只检查 videoWidth。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
    page.goto(FILE_URL, wait_until="load")
    page.wait_for_function("() => { const v = document.querySelector('#startupFaceVideo'); return !v.paused && v.currentTime > .3; }", timeout=10000)
    face_file = page.evaluate(STARTUP_PROBE)["faceVideo"]
    page.wait_for_function("() => { const v = document.querySelector('#startupPullVideo'); return !document.querySelector('#startupPull').hidden && !v.paused && v.currentTime > .3; }", timeout=15000)
    pull_file = page.evaluate(STARTUP_PROBE)["pull"]
    page.wait_for_function("() => { const v = document.querySelector('#figureVideo'); return !v.hidden && !v.paused && v.currentTime > .3; }", timeout=15000)
    idle_file = page.evaluate(STARTUP_PROBE)["figureVideo"]
    report.add("startup file:// 直接打开三个视频都实际在播",
               all(not x["paused"] and x["t"] > .3 and x["w"] > 0 for x in (face_file, pull_file, idle_file))
               and not watch.all,
               faceVideo=face_file, figureVideo=idle_file, pull=pull_file, errors=list(watch.all))
    page.close()
    watch.clear()

    # wake 请求挂起：既不 fulfill 也不 abort，2.3s 保险丝必须切到静态睁眼图
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    pending = []
    page.route("**/assets/wake.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3000", timeout=10000)
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        info = page.evaluate(STARTUP_PROBE)
        report.add("startup wake 请求挂起时保险丝显示静态睁眼图且无控制台错误",
                   info["faceVideo"]["hidden"] and float(info["faceOpen"]) >= 0.99
                   and info["starting"] and not watch.all,
                   faceVideo=info["faceVideo"], faceOpen=info["faceOpen"], errors=list(watch.all))
    finally:
        # 测量完成后再放行挂起请求，避免关闭 context 时 Playwright 取消 route 回调打栈
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close()
        watch.clear()


def retarget_route(res):
    """交棒之后 META 监听让拉远卡挪向新落点的那条移动动画，和逐帧采到的屏幕矩形对不对得上。
    有这条动画；它没有延迟；缓动认得出；倍速是 1；末关键帧通向拉远卡自己的布局盒（写的是 translate(0, 0) scale(1)，
    浏览器报出来是 translate(0px, 0px) scale(1)）；至少有两个读到进度的采样、进度确实在往前走（末一个已经过了起点，
    两个不相等）——带延迟的动画在可见期里一步不动、首帧之前就被取消的动画读不到进度，这两种都不算；每个采到进度的采样、
    每条边都落在「按这条动画登记的缓动，它此刻该在的位置」2.5px 之内，进度直接读动画自己的 currentTime，不靠墙钟。
    只看「离新落点的差只减不增」不够：恒定 36px 的错位也只减不增；动画被淡出藏起拦在半路时，终点的对齐检查又量不到。
    布局盒（新落点）本身算得对不对由别的检查管：末帧全身和常驻角色对齐那一组，走的是同一个 pullHome()。"""
    rh, samples = res["ready"], res["samples"]
    ret = (rh or {}).get("retarget")
    out = {"has": bool(ret), "duration": None, "delay": None, "to": None, "easing": None, "used": 0, "worst": None, "ok": False}
    if not ret:
        return out
    used = [s for s in samples if s.get("ct") is not None]
    out.update(duration=ret.get("duration"), delay=ret.get("delay"), to=ret.get("to"), easing=ret.get("easing"), used=len(used))
    advancing = ((ret.get("delay") or 0) == 0 and len(used) >= 2
                 and used[-1]["ct"] > used[0]["ct"] and used[-1]["ct"] > 0)
    out["advancing"] = bool(advancing)
    if retarget_shape_bad(ret) or not advancing:
        return out
    curve = easing_curve(ret.get("easing"))
    worst = 0.0
    for s in used:
        e = curve(s["ct"] / max(1, ret.get("duration") or 1))
        for k in ("l", "t", "w", "h"):
            worst = max(worst, abs(rh["before"][k] + (s["home"][k] - rh["before"][k]) * e - s["rect"][k]))
    out.update(worst=round(worst, 2), ok=worst <= 2.5)
    return out


def retarget_shape_bad(ret):
    """这条动画的缓动认得出、倍速是 1、末关键帧通向布局盒。"""
    return (easing_curve(ret.get("easing")) is None or ret.get("rate") != 1
            or ret.get("to") not in ("translate(0, 0) scale(1)", "translate(0px, 0px) scale(1)"))


def handoff_meta_controls(browser, url, watch, report):
    """常驻视频在交棒之后、拉远卡还在淡出时才就绪：META 换成视频几何，淡出中的拉远卡不跳位、并在剩下的淡出时间里平滑收到
    新的落点。前三行的交棒淡出在补丁里拉长到 1500ms，好让 ready 稳稳落在这一段里（走的是同一段代码，窗口长度只影响剩下的淡出时间）；
    后面各行的交棒淡出不拉长，把 idle 的请求压到拉远片快播完才放行，ready 要落进真实的 160ms 窗口里要的那一段：早段（交棒后 85ms 之前，
    那条动画在淡出走完时正好走完）、后段（104～136ms，剩下的淡出时间不到 60ms 的下限、至少两个采样读到进度且卡片已经朝新落点挪了
    0.5px 以上；挪了多少随 ready 的时刻和帧对齐变化，只记录）。
    落不进那一段、或采不到两帧，就按实测偏差挪放行时刻再来，最多四次。整套和 --startup 经由 startup_combinations 跑它；
    单独调这一个函数走的是同一段代码。"""
    js_source = (ROOT / "startup.js").read_text(encoding="utf-8")
    handoff_ms = int(re.search(r"const HANDOFF = (\d+);", js_source).group(1))
    long_fade = 1500  # 前三行把交棒淡出拉到这么长（毫秒），好让 ready 稳稳落在这一段里
    # 锚点写成字面量：静态预检只认得了直接写在 replace_required 里的目标
    teleport_js = replace_required(
        js_source,
        "retargetPull(ms, handoffDone);", "retargetPull(undefined, handoffDone);", "交棒之后瞬移到新落点")
    no_replan_js = replace_required(
        js_source,
        "retargetPull(ms, handoffDone);", "if (!handoffStarted) retargetPull(undefined, handoffDone);", "交棒之后不重规划")
    shortened_js = replace_required(
        js_source,
        "if (handoffStarted) ms = Math.max(60, handoffAt + HANDOFF - elapsed());",
        "if (handoffStarted) ms = Math.max(60, handoffAt + HANDOFF - elapsed() - 35);", "重规划的动画短 35ms")
    delayed_js = replace_required(
        js_source, '{ duration: ms, delay, easing: "ease-in-out" });',
        '{ duration: ms, delay: delay + 60, easing: "ease-in-out" });', "重规划的动画带 60ms 延迟")
    # 派发结束（测试的记录器已经记下那条动画）之后、首帧之前把它取消：动画对象记下了，进度却一帧也读不到
    cancel_init_js = """() => {
      addEventListener('stepcode:meta', () => queueMicrotask(() => {
        document.querySelector('#startupPull').getAnimations()
          .filter((a) => a.effect.getKeyframes().some((k) => k.transform !== undefined)).forEach((a) => a.cancel());
      }));
    }"""

    def run(source):
        return run_resident_ready_during_handoff(
            browser, url, watch,
            replace_required(source, "const HANDOFF = 160;", f"const HANDOFF = {long_fade};", "交棒淡出拉长到 1500ms"))

    def common(res):
        rh, samples = res["ready"], res["samples"]
        return dict(
            ready=rh, samples=samples, timing=res["timing"],
            jump=None if not rh else max(abs(rh["before"][k] - rh["after"][k]) for k in ("l", "t", "w", "h")),
            rest=(res["info"]["usePull"] and res["info"]["pullHidden"] and not res["info"]["videoPaused"]
                  and not res["info"]["errors"]))

    def verdict(res):
        v = common(res)
        samples, rh = v["samples"], v["ready"]
        v["final"] = samples[-1] if samples else None
        v["in_fade"] = bool(rh) and not rh["hidden"] and rh["opacity"] >= .3 and rh["handoffAt"] < rh["at"] <= rh["handoffAt"] + long_fade
        # 离新落点的差只减不增：平滑地收到新落点
        v["monotone"] = all(samples[i]["gap"] <= samples[i - 1]["gap"] + 1 for i in range(1, len(samples)))
        return v

    def fields(v):
        return dict(maxJump=None if v["jump"] is None else round(v["jump"], 3), inFade=v["in_fade"], rest=v["rest"],
                    samples=len(v["samples"]), monotone=v["monotone"], final=v["final"], timing=v["timing"], ready=v["ready"])

    def off(a, b, keys=("l", "t", "w", "h")):
        return max(abs(a[k] - b[k]) for k in keys)

    v = verdict(run(js_source))
    target = v["final"]["rect"] if v["final"] else None
    # 落点确实换了：最后停住的几何和派发前的屏幕矩形不是一回事
    moved = bool(v["final"]) and off(v["final"]["rect"], v["ready"]["before"]) >= 20
    report.add("startup 常驻视频在交棒之后、拉远卡还在淡出时才就绪：拉远卡不跳位，并在剩下的淡出时间里平滑收到新的落点，其余照常",
               v["in_fade"] and v["rest"] and v["jump"] <= 1 and len(v["samples"]) >= 5 and v["final"] is not None
               and v["final"]["gap"] <= 1.5 and v["monotone"] and moved, movedToNewLayout=moved, **fields(v))

    v = verdict(run(teleport_js))
    report.add("反面对照：交棒之后仍按老办法重规划（瞬移到新落点）时，淡出中的拉远卡跳位，其余照常，只有「不跳位」的断言拦得住",
               v["in_fade"] and v["rest"] and v["jump"] >= 4 and v["final"] is not None
               and off(v["final"]["rect"], target) <= 1.5, **fields(v))

    v = verdict(run(no_replan_js))
    far = bool(v["final"]) and target is not None and off(v["final"]["rect"], target) >= 20
    report.add("反面对照：交棒之后完全不重规划时，拉远卡不跳、却带着旧的几何淡完，和已经换成视频几何的常驻角色对不上，"
               "其余照常，只有「收到新的落点」的断言拦得住",
               v["in_fade"] and v["rest"] and v["jump"] <= 1 and far, stillOffBy=far, **fields(v))

    # 真实的窗口：不拉长交棒淡出。拉远片 1.25 倍速，放行时片内还剩 lead 秒、合实际 lead / 1.25 秒；首帧可显示之后常驻视频
    # 淡入 240ms 才派发 ready，所以想让 ready 落在交棒后某刻，放行要提早到那之前 240ms 加上取回和解码的时间。
    def real_verdict(res):
        v = common(res)
        rh, samples = v["ready"], v["samples"]
        after = res["timing"]["ready"]
        route = retarget_route(res)
        v.update(
            after=after, route=route, final=samples[-1] if samples else None,
            # 窗口内：交棒之后、淡出走完（宽限一帧）之前，拉远卡还显示着。不按不透明度卡——淡出后段卡片已经很淡，跳位照样要防
            in_window=bool(rh) and not rh["hidden"] and 0 < after <= handoff_ms + 20,
            # 交棒后 100ms 之前就绪：那条动画在淡出走完之前就该走完，藏起来时拉远卡已经收到新落点
            lands_before_hide=bool(rh) and after <= handoff_ms - 60)
        first_gap = rh.get("gap0") if rh else None
        v.update(
            monotone=all(samples[i]["gap"] <= samples[i - 1]["gap"] + 1 for i in range(1, len(samples))),
            # 时长就是剩下的淡出时间（最少 60ms）。记录里的 ready 时刻比监听里读到的只晚几毫秒（同一个任务里），容差 20ms
            duration_ok=bool(route["has"]) and abs(route["duration"] - max(60, handoff_ms - after)) <= 20,
            # 沿着那条动画走：路线对得上、至少两个采样读到了进度
            on_route=route["ok"] and route["used"] >= 2,
            # 藏起来之前已经和布局盒（新落点）重合
            landed=bool(v["final"]) and v["lands_before_hide"] and v["final"]["gap"] <= 2.5,
            # 藏起来之前已经朝新落点挪了 0.5px 以上（后段：淡出先走完，动画被拦在半路；起步越晚走到的越少——挪了多少随 ready 的
            # 时刻和帧对齐变化：60ms 的下限、起步又晚，剩 25ms 时只走出几个像素，所以只判「挪了」、不判挪了多少）
            shrunk=bool(v["final"]) and first_gap is not None and v["final"]["gap"] <= first_gap - 0.5,
            # 只报告、不判：后段里藏起来时那条动画通常还在走（时长是 60ms 的下限、起步又在 110ms 之后），帧对齐偶尔会让它先走完
            still_running=bool(samples) and samples[-1].get("state") == "running",
            first_gap=first_gap)
        return v

    def real_common(v):
        return (v["in_window"] and v["rest"] and v["jump"] <= 1 and len(v["samples"]) >= 2 and v["final"] is not None
                and v["monotone"])

    def real_fields(v):
        return dict(afterMs=v["after"], timing=v["timing"], inWindow=v["in_window"], route=v["route"],
                    durationOk=v["duration_ok"], onRoute=v["on_route"], landed=v["landed"], shrunk=v["shrunk"],
                    stillRunning=v["still_running"], firstGap=None if v["first_gap"] is None else round(v["first_gap"], 2),
                    landsBeforeHide=v["lands_before_hide"], maxJump=None if v["jump"] is None else round(v["jump"], 3),
                    rest=v["rest"], samples=len(v["samples"]), monotone=v["monotone"], final=v["final"], ready=v["ready"])

    def land(js, want, accept, init_js=None):
        """在真实的窗口里跑一次：场景造出来了（ready 在窗口里、拉远卡至少采到两帧、accept）才算数；不然按实测偏差
        挪放行时刻再来，最多四次。只重试「场景没造出来」，不重试断言不过。"""
        lead, misses = 0.25, []
        for attempt in range(4):
            release_js = ("() => { const v = document.querySelector('#startupPullVideo');"
                          " return Boolean(v) && Number.isFinite(v.duration) && !v.paused && v.currentTime >= v.duration - %s; }" % lead)
            v = real_verdict(run_resident_ready_during_handoff(browser, url, watch, js, release_js, init_js))
            if v["in_window"] and len(v["samples"]) >= 2 and accept(v):
                return v, attempt + 1, misses
            misses.append(dict(lead=lead, after=v["after"], hidden=None if not v["ready"] else v["ready"]["hidden"],
                               samples=len(v["samples"]), timing=v["timing"]))
            # 晚了就提早放行、早了就推迟
            lead = round(min(0.6, max(0.08, lead + ((v["after"] or 0) - want) / 1000 * 1.25)), 3)
        return v, 4, misses

    early = lambda v: v["after"] <= handoff_ms - 75          # 交棒后 85ms 之前
    late = lambda v: handoff_ms - 56 < v["after"] <= handoff_ms - 24   # 104～136ms
    # 后段里要有得看：至少两个采样读到进度、且卡片已经朝新落点挪了 0.5px 以上（ready 太晚、片子马上藏起来时读不到，
    # 那算场景没造出来，重来）
    late_seen = lambda v: late(v) and v["route"]["used"] >= 2 and v["route"].get("advancing") and v["shrunk"]
    v, attempts, misses = land(js_source, 60, early)
    report.add("常驻视频在交棒淡出的早段才就绪（真实的 %dms 窗口，不拉长：idle 的请求压到拉远片快播完才放行，ready 在交棒后 85ms 之前）："
               "拉远卡不跳位，沿着按剩余淡出时间建的那条移动动画走，淡出走完时正好收到新落点，其余照常" % handoff_ms,
               real_common(v) and v["lands_before_hide"] and v["duration_ok"] and v["on_route"] and v["landed"],
               attempts=attempts, misses=misses, **real_fields(v))
    v, attempts, misses = land(js_source, 120, late_seen)
    report.add("常驻视频在交棒淡出的后段才就绪（真实的 %dms 窗口，不拉长；ready 在交棒后 104～136ms）：剩下的淡出时间不到下限，"
               "拉远卡按 60ms 的下限沿着那条移动动画朝新落点走（至少两个采样读到进度、位置都对得上），其余照常；"
               "藏起来之前离新落点还差多少随 ready 的时刻和帧对齐变化，只记录"
               % handoff_ms,
               real_common(v) and not v["lands_before_hide"] and abs(v["route"]["duration"] - 60) <= 5 and v["on_route"],
               attempts=attempts, misses=misses, **real_fields(v))
    v, attempts, misses = land(no_replan_js, 100, lambda v: True)
    report.add("反面对照：真实的 %dms 窗口里、交棒之后完全不重规划时，拉远卡不跳、也不朝新落点走（没有那条移动动画，"
               "停在原来的几何上），其余照常，只有「沿着移动动画收到新落点」的断言拦得住" % handoff_ms,
               real_common(v) and not v["route"]["has"] and v["final"]["gap"] <= 1.5,
               attempts=attempts, misses=misses, **real_fields(v))
    # 下面三条对照各自只坏「沿着移动动画收到新落点」里的一个子条件，后段 / 早段的其余子条件都成立
    v, attempts, misses = land(delayed_js, 120, late)
    report.add("反面对照：重规划的动画带上 60ms 延迟时，可见期里拉远卡一步不动（进度一直是 0，按缓动算的位置恒等于起点）、"
               "路线检查若不看延迟就会放行；后段里只有「沿着移动动画朝新落点走」不过",
               real_common(v) and v["route"]["has"] and v["route"]["delay"] == 60 and not v["on_route"] and not v["shrunk"]
               and abs(v["route"]["duration"] - 60) <= 5 and not v["lands_before_hide"],
               attempts=attempts, misses=misses, **real_fields(v))
    v, attempts, misses = land(js_source, 120, late, init_js=cancel_init_js)
    report.add("反面对照：重规划的动画在派发结束之后、首帧之前被取消时，动画对象记下了、进度却一帧也读不到，拉远卡一步不动；"
               "路线检查若把读不到进度的采样跳过、仍算通过就会放行；后段里只有「沿着移动动画朝新落点走」不过",
               real_common(v) and v["route"]["has"] and v["route"]["used"] == 0 and not v["on_route"] and not v["shrunk"]
               and abs(v["route"]["duration"] - 60) <= 5 and not v["lands_before_hide"],
               attempts=attempts, misses=misses, **real_fields(v))
    # 落点在 65ms 之前时缩短量恒为 35ms；再晚，缩短之后的时长被 60ms 的下限托住，差不到 25ms，这条对照就不成立了
    v, attempts, misses = land(shortened_js, 50, lambda v: 0 < v["after"] <= 65)
    report.add("反面对照：重规划的动画短了 35ms 时，路线、到位都没问题，只有「时长等于剩余的淡出时间」不过",
               real_common(v) and v["on_route"] and v["landed"] and v["lands_before_hide"] and not v["duration_ok"]
               and abs(v["route"]["duration"] - max(60, handoff_ms - v["after"])) >= 25,
               attempts=attempts, misses=misses, **real_fields(v))


def startup_combinations(browser, url, watch, report):
    """启动修复点的组合用例：逐项用真实页面状态或像素证据钉住。"""
    # 1) 没有 requestVideoFrameCallback：退回 rAF，也要停在睁眼稳定帧。
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    page.add_init_script("delete HTMLVideoElement.prototype.requestVideoFrameCallback;")
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3000", timeout=10000)
        info = page.evaluate(STARTUP_PROBE)
        shot = screenshot(page, "startup-no-rvfc-3s")
        diffs = face_pixel_diffs(page, info, shot, range(42, 47))
        best = int(diffs["bestFrame"]) if diffs["bestFrame"] is not None else -1
        report.add("startup 无 requestVideoFrameCallback 时 rAF 仍停在第 42–46 帧（像素证据）",
                   info["faceVideo"]["paused"] and 42 <= best <= 46 and diffs["best"] < 8,
                   faceVideo=info["faceVideo"], bestFrame=best, diffs=diffs)
    finally:
        context.close(); watch.clear()

    # 2) 只把停帧保险丝定时器推迟 150ms；逐帧监视应先停住，不能靠定时器碰运气。
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    page.add_init_script("""() => {
      const native = window.setTimeout;
      window.setTimeout = (fn, ms, ...args) => native(fn, ms >= 2300 && ms <= 2400 ? ms + 150 : ms, ...args);
    }""")
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3000", timeout=10000)
        info = page.evaluate(STARTUP_PROBE)
        shot = screenshot(page, "startup-delayed-fuse-3s")
        diffs = face_pixel_diffs(page, info, shot, range(42, 47))
        best = int(diffs["bestFrame"]) if diffs["bestFrame"] is not None else -1
        report.add("startup 停帧定时器推迟 150ms 仍停在睁眼稳定帧（像素证据）",
                   info["faceVideo"]["paused"] and 42 <= best <= 46 and diffs["best"] < 8,
                   faceVideo=info["faceVideo"], bestFrame=best, diffs=diffs)
    finally:
        context.close(); watch.clear()

    # 3) 常驻视频在拉远开始后失败：META 事件要重规划，且交棒对齐静态立绘。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 6000", timeout=12000)
        before = page.evaluate("""() => { const r = document.querySelector('#startupPull').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height }; }""")
        after = page.evaluate("""async () => {
          document.querySelector('#figureVideo').dispatchEvent(new Event('error'));
          await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          const r = document.querySelector('#startupPull').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height };
        }""")
        page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=10000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        a, b = expected_still_figure(info), info["pullFigure"]
        aligned = all(near(a[k], b[k], 2) for k in ("l", "t", "w", "h")) \
            and near(a["l"] + a["w"], b["l"] + b["w"], 2)
        jump = max(abs(before[k] - after[k]) for k in ("l", "t", "w", "h"))
        report.add("startup 常驻视频 6 秒失败时拉远卡按当前位置无跳变重规划",
                   jump <= 1 and uses_still_meta(info) and not info["stillHidden"], before=before, after=after,
                   maxJump=round(jump, 3), meta=info["meta"], still=info["stillSize"])
        report.add("startup 常驻视频拉远中失败后交棒对齐静态立绘（含宽度和右边）",
                   aligned and info["handoffStarted"], idle=a, pull=b, handoffStarted=info["handoffStarted"])
    finally:
        page.close(); watch.clear()

    # 4) 拉远请求挂起 + 常驻视频晚放行：假拉远不能把常驻角色冻在首帧。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    pending = []
    page.route("**/assets/pull.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 7000", timeout=12000)
        fallback = page.evaluate("() => ({ usePull: window.stepStartup.usePull, hidden: document.querySelector('#startupPull').hidden })")
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        page.wait_for_function("() => { const v = document.querySelector('#figureVideo'); return !v.hidden && !v.paused && v.currentTime > .3; }", timeout=8000)
        idle = page.evaluate(STARTUP_PROBE)["figureVideo"]
        report.add("startup 拉远挂起+常驻视频晚加载时角色继续播放",
                   not fallback["usePull"] and fallback["hidden"] and not idle["paused"] and idle["t"] > .3,
                   fallback=fallback, idle=idle)
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 5) 常驻视频挂起时 1.0s 早跳过：静态立绘必须一直在舞台上。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=8000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        report.add("startup 常驻视频挂起时 1.0s 早跳过仍有静态角色",
                   not info["stillHidden"] and info["figureVideo"]["hidden"] and info["figure"] == "1.00"
                   and info["activeElement"] == "startupReplay",
                   stillHidden=info["stillHidden"], figureVideo=info["figureVideo"], figure=info["figure"],
                   activeElement=info["activeElement"])
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 5b) 常驻视频晚到：静态图撑到 240ms 淡入结束，不能让位给一帧跳变。
    resident = run_resident_fade_samples(browser, url, watch)
    samples = resident["samples"]
    mid = [x for x in samples if 0.1 < x["opacity"] < 0.9]
    sampled_span = mid[-1]["t"] - mid[0]["t"] if len(mid) >= 2 else 0
    cross_01 = opacity_crossing_time(samples, .1)
    cross_09 = opacity_crossing_time(samples, .9)
    span = cross_09 - cross_01 if cross_01 is not None and cross_09 is not None else 0
    report.add("startup 常驻视频晚到时以 240ms 线性淡入，0.1–0.9 中间态至少 3 采样且跨度 ≥180ms",
               len(mid) >= 3 and span >= RESIDENT_FADE_SPAN_MIN, samples=len(mid), spanMs=round(span, 1),
               sampledSpanMs=sampled_span, crossing01=cross_01, crossing09=cross_09,
               first=mid[0] if mid else None, last=mid[-1] if mid else None)
    report.add("startup 常驻视频淡完前静态图一直可见，淡完后隐藏且视频在播",
               not resident["before"]["stillHidden"] and resident["before"]["figureVideo"]["hidden"]
               and all(not x["stillHidden"] for x in samples if x["opacity"] < .99)
               and resident["after"]["stillHidden"] and not resident["after"]["figureVideo"]["hidden"]
               and not resident["after"]["figureVideo"]["paused"],
               before=resident["before"]["stillHidden"], after=resident["after"]["stillHidden"],
               video=resident["after"]["figureVideo"], errors=resident["errors"])
    resident_pixels = resident_fade_pixel_check(browser, url, watch)
    report.add("startup 常驻淡入头部区域逐采样连续，无单帧跳变（像素证据）",
               resident_pixels["ok"], adjacentHeadDiffs=resident_pixels.get("adjacentHeadDiffs"),
               maxAdjacentRatio=resident_pixels.get("maxAdjacentRatio"), paths=resident_pixels.get("paths"))
    report.add("startup 常驻淡入中点既不同于纯静态也不同于纯视频（像素证据）",
               resident_pixels["ok"] and resident_pixels.get("midStillDiff", 0) > 1.5
               and resident_pixels.get("midVideoDiff", 0) > 1.5,
               midStillDiff=resident_pixels.get("midStillDiff"), midVideoDiff=resident_pixels.get("midVideoDiff"))
    resident_fade = resident_pixels.get("fade")
    resident_keyframes = resident_fade["keyframes"] if resident_fade else []
    report.add("startup 常驻视频实际淡入关键帧为线性 0→1、240ms",
               resident_fade is not None and resident_fade["duration"] == 240
               and resident_fade["easing"] == "linear" and len(resident_keyframes) == 2
               and float(resident_keyframes[0]["opacity"]) == 0
               and float(resident_keyframes[1]["opacity"]) == 1,
               fade=resident_fade)
    # 5b-2) idle 挂起时先进入 think：放行后的 240ms 淡入里，状态片与 display* 都继续按静态立绘。
    resident_think = run_resident_think_during_fade(browser, url, watch)
    fading = [s for s in resident_think["samples"] if not s["videoHidden"] and not s["stable"]]
    event = resident_think["events"][0] if len(resident_think["events"]) == 1 else None
    switch_ms = event["at"] - fading[0]["t"] if event and fading else None
    report.add("startup idle 淡入 240ms 内 think 保持隐藏且 display* 继续静态立绘几何",
               bool(fading) and all(resident_sample_uses_still(s) for s in fading)
               and resident_think["before"]["state"] == "think" and not resident_think["before"]["visible"],
               samples=len(fading), first=fading[0] if fading else None, last=fading[-1] if fading else None)
    report.add("startup idle 淡入完成瞬间 display* 切到视频几何并派发 ready",
               event is not None and event["stable"] and event["opacity"] >= .99 and event["stillHidden"]
               and event["displayMeta"]["w"] == IDLE_FRAME["w"] and event["displayMeta"]["h"] == IDLE_FRAME["h"]
               and event["displayMeta"]["face"] == IDLE_FACE and switch_ms is not None and 180 <= switch_ms <= 320,
               event=event, switchMs=round(switch_ms, 1) if switch_ms is not None else None,
               expectedMeta={"frame": IDLE_FRAME, "face": IDLE_FACE})
    after_clip = resident_think["after"]["visible"][0] if resident_think["after"]["visible"] else None
    after_aligned = bool(after_clip) and near(after_clip["face"]["x"], resident_think["after"]["baseFace"]["x"], 2) \
        and near(after_clip["face"]["y"], resident_think["after"]["baseFace"]["y"], 2) \
        and .98 < after_clip["face"]["eye"] / resident_think["after"]["baseFace"]["eye"] < 1.02
    report.add("startup think 在常驻淡入结束后按视频几何显形",
               resident_think_fade_ok(resident_think) and after_aligned, clip=after_clip,
               baseFace=resident_think["after"]["baseFace"], errors=resident_think["errors"])

    ready_shrink = run_resident_ready_during_shrink(browser, url, watch)
    ready_before = ready_shrink["ready"]["before"] if ready_shrink["ready"] else ready_shrink["before"]
    ready_after = ready_shrink["ready"]["after"] if ready_shrink["ready"] else ready_shrink["after"]
    jump = max(abs(ready_before[k] - ready_after[k]) for k in ("l", "t", "w", "h"))
    card, idle = ready_shrink["info"]["faces"]["before"], ready_shrink["info"]["idleFace"]
    aligned = near(card["x"], idle["x"], 6) and near(card["y"], idle["y"], 6) and 0.97 < idle["eye"] / card["eye"] < 1.03
    video_geometry = (ready_shrink["info"]["displayMeta"]["w"] != ready_shrink["info"]["stillSize"]["w"]
                      and ready_shrink["info"]["displayMeta"]["h"] != ready_shrink["info"]["stillSize"]["h"])
    report.add("startup 假拉远中放行常驻视频时 ready 重规划不改变当前卡片位置",
               not ready_shrink["before"]["usePull"] and ready_shrink["ready"] and jump <= 1,
               before=ready_before, after=ready_after, maxJump=round(jump, 3),
               ready=ready_shrink["ready"])
    report.add("startup 假拉远中放行常驻视频后落点按视频几何计算",
               aligned and video_geometry, card=card, idle=idle,
               displayMeta=ready_shrink["info"]["displayMeta"], stillSize=ready_shrink["info"]["stillSize"])

    handoff_meta_controls(browser, url, watch, report)

    # 5c) 常驻视频淡入途中出错：撤掉视频，静态立绘继续占位。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=8000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        page.evaluate("""() => {
          window.__residentReadyCount = 0;
          addEventListener('stepcode:meta', (event) => {
            if (event.detail && event.detail.reason === 'ready') window.__residentReadyCount += 1;
          });
        }""")
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        page.wait_for_function("""() => { const v = document.querySelector('#figureVideo');
          const o = Number(getComputedStyle(v).opacity); return !v.hidden && o > .1 && o < .9; }""",
          timeout=8000, polling="raf")
        page.evaluate("() => document.querySelector('#figureVideo').dispatchEvent(new Event('error'))")
        page.wait_for_function("() => document.querySelector('#figureVideo').hidden", timeout=3000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        report.add("startup 常驻视频淡入途中出错时回落静态立绘且不派发 ready",
                   info["figureVideo"]["hidden"] and not info["stillHidden"] and info["figure"] == "1.00"
                   and uses_displayed_still_meta(info) and page.evaluate("window.__residentReadyCount") == 0
                   and not watch.page_errors, figureVideo=info["figureVideo"], stillHidden=info["stillHidden"],
                   readyCount=page.evaluate("window.__residentReadyCount"), displayMeta=info["displayMeta"],
                   errors=list(watch.page_errors))
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 6) 拉远淡入走到 40ms 时失败（按淡入自己的时钟，不按墙钟）：以淡入真实 startTime 为基准，剩余退场约 120ms。
    rec = run_early_pull_failure(browser, url, watch, bridge=True, failure_when="fading", failure_offset=40)
    samples = rec["samples"]
    visibility = [{**rec["before"], "t": rec["errorAt"]}, *samples]
    direct_hide = any(a["hidden"] != b["hidden"] and not a["hidden"] and a["opacity"] > 0.3
                      for a, b in zip(visibility, visibility[1:]))
    soft = [x for x in samples if x["t"] >= rec["errorAt"] and x["faceOpacity"] >= .25]
    expected_exit = expected_exit_ms(rec)
    actual_exit = rec["hiddenAt"] - rec["errorAt"] if rec.get("hiddenAt") is not None else None
    intermediate = [x for x in samples if rec["errorAt"] <= x["t"] <= rec["hiddenAt"]
                    and .01 < x["opacity"] < rec["before"]["opacity"] - .01] if rec.get("hiddenAt") is not None else []
    report.add("startup 拉远淡入中失败按真实淡入起点剩余时长退场（登记时长与按淡入时钟算出的一致，之后按时藏起）且经过中间态",
               early_pull_failure_exit_ok(rec) and rec["before"]["opacity"] < .99,
               before=rec["before"], fadeClock=rec.get("fadeClock"),
               expectedMs=round(expected_exit, 1) if expected_exit is not None else None,
               declaredMs=(rec.get("pullExit") or {}).get("duration"),
               actualMs=round(actual_exit, 1) if actual_exit is not None else None,
               hiddenAt=rec.get("hiddenAt"), intermediateSamples=len(intermediate),
               directHide=direct_hide)
    report.add("startup 拉远淡入中失败时人像卡保持峰值虚焦（溶接期间不退回清晰）",
               bool(soft) and min(x["faceBlur"] for x in soft) >= defocus_floor(rec),
               errorAt=round(rec["errorAt"], 1), samples=len(soft),
               minFaceBlur=round(min(x["faceBlur"] for x in soft), 2) if soft else None)
    flashes = [x for x in samples if x["t"] > rec["errorAt"] + 60
               and (not x["bridgeHidden"] or x["bridgeOpacity"] > 0.01)]
    report.add("startup 拉远淡入走到 40ms 时失败，之后没有柔光闪现", not flashes,
               errorAt=round(rec["errorAt"], 1), samples=len(samples), flashes=flashes[:5])

    # 6b) 换镜途中两个失败点，各带中点像素证据（失败前、交叉淡化中点、稳态三张截图；不是逐帧亮度曲线）。
    #     人像卡还完整时（+100ms）：拉远卡先按剩余时长退场，人像卡再与常驻角色同步溶接，wake 继续播。
    #     人像卡淡出走到一半时：屏上只剩拉远卡这一层近景，由它溶接到常驻角色，人像卡不闪回。
    cases = (("+100ms", {"failure_offset": 100}, "pull-failure-100", pull_failure_rescue_ok,
              "失败人像卡不闪回、无空窗，400ms 溶接与常驻淡入同步起播并走完"),
             ("淡出中途", {"failure_when": "face-mid"}, "pull-failure-face-mid", pull_failure_dissolve_ok,
              "失败由拉远卡 400ms 溶接到常驻角色：无空窗、人像卡不闪回、两者同步走完"))
    for label, trigger, tag, judge, claim in cases:
        rec = run_early_pull_failure(browser, url, watch, pixels=True, tag=tag, **trigger)
        pixel = failure_pixel_ratios(rec)
        visible = [{**rec["before"], "t": rec["errorAt"]}, *rec["samples"]]
        min_visible = min(max(x["faceOpacity"], 0 if x["hidden"] else x["opacity"], x["figureOpacity"])
                          for x in visible)
        report.add(f"startup 拉远换镜途中（{label}）{claim}", judge(rec),
                   errorAt=round(rec["errorAt"], 1),
                   hiddenAfterMs=(round(rec["hiddenAt"] - rec["errorAt"], 1) if rec.get("hiddenAt") is not None else None),
                   faceOpacityAtFailure=round(rec["before"]["faceOpacity"], 3),
                   maxFaceOpacityAfter=max((x["faceOpacity"] for x in rec["samples"]), default=None),
                   minMaxOpacity=round(min_visible, 3), faceFade=rec.get("faceFade"),
                   figureFade=rec.get("figureFade"), pullDissolve=rec.get("pullDissolve"),
                   brightness=pixel, samples=rec["samples"], errors=rec["errors"])
        if trigger.get("failure_when") == "face-mid":
            # 「淡出中途」这一例必须真的落在淡出的一半上，否则这一例什么都没证明（兜底触发时人像卡早已淡完）
            report.add("startup 换镜途中失败的用例落在人像卡淡出的中点（不透明度 50% ±5）",
                       abs(rec["before"]["faceOpacity"] - .5) <= .05,
                       faceOpacityAtFailure=rec["before"]["faceOpacity"], fadeClock=rec.get("fadeClock"))
        report.add(f"startup 拉远换镜途中（{label}）失败退场在交叉淡化中点整屏亮度 ≥85%、角色所在区域 ≥75%（像素证据）",
                   failure_midpoint_ok(rec), brightness=pixel, regionMin=PULL_FAILURE_REGION_MIN,
                   paths=rec.get("pixelPaths"))

    # 6b2) 淡入动画刚建、startTime 还没解析就失败：卡片还没露出可见的一帧，注入失败的任务里就撤掉；
    #      人像卡与常驻角色从那一刻起同步交叉淡化。
    rec = run_early_pull_failure(browser, url, watch, failure_when="pending", tag="pull-failure-pending")
    report.add("startup 拉远淡入还没起跑就失败：同一个任务里撤卡（没有哪一帧画得出它），400ms 交叉淡化同步开始并走完",
               pending_pull_failure_ok(rec), errorAt=round(rec["errorAt"], 1), fadeClock=rec.get("fadeClock"),
               hiddenSync=rec.get("hiddenSync"), faceFade=rec.get("faceFade"), figureFade=rec.get("figureFade"),
               samples=rec["samples"][:4], lastSample=rec["samples"][-1] if rec["samples"] else None,
               errors=rec["errors"])

    # 6c) 换镜之后才失败（+220ms）：人像卡已经淡完，同样由拉远卡溶接到常驻角色，不另建人像卡的救援淡出。
    control = run_early_pull_failure(browser, url, watch, failure_offset=220)
    report.add("startup 拉远 +220ms 失败由拉远卡 400ms 溶接到常驻角色（渐变、按时藏起）、不另建人像卡淡出",
               control["before"]["faceOpacity"] <= .01 and pull_failure_dissolve_ok(control)
               and 300 <= control["hiddenAt"] - control["errorAt"] <= 480,
               errorAt=round(control["errorAt"], 1),
               hiddenAfterMs=round(control["hiddenAt"] - control["errorAt"], 1) if control.get("hiddenAt") is not None else None,
               before=control["before"],
               faceFade=control.get("faceFade"), figureFade=control.get("figureFade"),
               pullDissolve=control.get("pullDissolve"))

    # 6d) 交棒途中失败（常驻角色按计划淡入到 50% 时）：拉远卡已经落位，注入失败不跳位；
    #     它从 1 溶接到 0、常驻从 50% 接着淡入；中点像素亮度达标。
    rec = run_early_pull_failure(browser, url, watch, failure_when="handover", pixels=True, tag="pull-failure-handover")
    pixel = failure_pixel_ratios(rec)
    report.add("startup 拉远交棒途中失败：拉远卡不跳位、400ms 溶接与常驻角色同步走完，中点亮度 ≥85% / 区域 ≥75%（像素证据）",
               abs(rec["before"]["figureOpacity"] - .5) <= .05
               and rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) <= 2
               and pull_failure_dissolve_ok(rec) and failure_midpoint_ok(rec),
               before=rec["before"], pullDissolve=rec.get("pullDissolve"), figureFade=rec.get("figureFade"),
               firstSample={k: rec["samples"][0][k] for k in ("t", "opacity", "figureOpacity", "pullRect")} if rec["samples"] else None,
               brightness=pixel, midpointSampled=rec.get("midpointSampled"), paths=rec.get("pixelPaths"), errors=rec["errors"])

    # 6e) 拉远卡走在半路时失败：注入失败不跳位，溶接的 400ms 里收到落位，之后藏起；常驻角色从 0 淡入。
    rec = run_early_pull_failure(browser, url, watch, failure_when="moving", tag="pull-failure-moving")
    report.add("startup 拉远中途失败：拉远卡不跳位、边溶接边收到落位，400ms 后藏起且常驻角色完整现身",
               rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) > 40
               and pull_stays_put(rec) and pull_settles_home(rec)
               and rec.get("pullSettle") is not None and pull_failure_dissolve_ok(rec)
               and 300 <= rec["hiddenAt"] - rec["errorAt"] <= 480,
               errorAt=round(rec["errorAt"], 1),
               hiddenAfterMs=round(rec["hiddenAt"] - rec["errorAt"], 1) if rec.get("hiddenAt") is not None else None,
               before=rec["before"], pullSettle=rec.get("pullSettle"), pullDissolve=rec.get("pullDissolve"),
               firstSample={k: rec["samples"][0][k] for k in ("t", "opacity", "pullRect")} if rec["samples"] else None,
               lastVisible=next((x for x in reversed(rec["samples"]) if not x["hidden"]), None), errors=rec["errors"])

    # 7) wake 首次 404、重播放行：恢复视频，并再次停到正确帧。
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    block = {"wake": True}
    page.route("**/assets/wake.webm", lambda route: route.abort() if block["wake"] else route.continue_())
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => document.querySelector('#startupFaceVideo').hidden && Number(getComputedStyle(document.querySelector('#startupFaceOpen')).opacity) > .9", timeout=8000)
        page.click("#startupSkip")
        block["wake"] = False
        page.click("#startupReplay")
        page.wait_for_function("() => { const v = document.querySelector('#startupFaceVideo'); return !v.hidden && !v.paused && v.currentTime > .3; }", timeout=8000)
        page.wait_for_function("() => window.stepStartup.wakeHeld", timeout=8000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        shot = screenshot(page, "startup-wake-replay-held")
        diffs = face_pixel_diffs(page, info, shot, range(42, 47))
        best = int(diffs["bestFrame"]) if diffs["bestFrame"] is not None else -1
        report.add("startup wake 首次 404 后重播恢复视频并重新停对帧",
                   not info["faceVideo"]["hidden"] and info["faceVideo"]["paused"]
                   and 42 <= best <= 46 and diffs["best"] < 8,
                   faceVideo=info["faceVideo"], bestFrame=best, diffs=diffs)
    finally:
        context.close(); watch.clear()

    # 8) wake 第一次出错、还没停帧：保留当前帧，失败守卫置位且推近动画恰好启动一次。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => { const v = document.querySelector('#startupFaceVideo'); return !v.paused && v.currentTime > .8 && v.currentTime < 1.3; }", timeout=8000)
        failure = page.evaluate("""() => { const v = document.querySelector('#startupFaceVideo');
          const t = v.currentTime; const elapsed = performance.now() - window.stepStartup.startedAt;
          v.dispatchEvent(new Event('error')); return { t, elapsed }; }""")
        failed_at = failure["t"]
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=10000)
        info = page.evaluate(STARTUP_PROBE)
        push_count = page.evaluate("""(failedElapsed) => (window.__startupAnimations || []).filter((r) => {
          const elapsed = r.createdAt - window.stepStartup.startedAt;
          return r.target === 'startupFace' && elapsed >= failedElapsed - 1
            && r.keyframes.length === 2 && r.keyframes.every((k) => 'transform' in k);
        }).length""", failure["elapsed"])
        report.add("startup wake 第一次中途出错置位失败/停帧守卫且推近动画恰好一次",
                   info["wakeFailedMid"] and info["wakeHeld"] and info["wakeResumed"] and push_count == 1
                   and info["faceVideo"]["paused"] and abs(info["faceVideo"]["t"] - failed_at) < .03
                   and not info["pull"]["hidden"] and not info["faceVideo"]["hidden"],
                   failedAt=failed_at, wakeFailedMid=info["wakeFailedMid"], wakeHeld=info["wakeHeld"],
                   wakeResumed=info["wakeResumed"], pushAnimations=push_count,
                   faceVideo=info["faceVideo"], pullHidden=info["pull"]["hidden"])
    finally:
        page.close(); watch.clear()

    # 8a-0) wake 挂起回落之后才迟到 error：静态脸不能重新淡入。
    late_wake = run_late_wake_error_after_still(browser, url, watch)
    report.add("startup wake 保险丝回落后再触发 error 时静态脸不重新淡入",
               late_wake_error_after_still_ok(late_wake), before=late_wake["before"],
               after=late_wake["after"], errors=late_wake["errors"])

    # 8a) wake 停帧后的三个错误时点：注入真实 MediaError，让定时器 / 逐帧回调自己命中分支。
    for stage, label in (("held", "继续播之前"), ("resumed", "继续播之后到闭眼帧之前"), ("closed", "闭眼停住之后")):
        rec = run_wake_failure_case(browser, url, watch, stage)
        report.add(f"startup wake {label}真实 MediaError 出错保留当前帧、不 seek 闭眼帧且换镜完成",
                   wake_failure_case_ok(rec), stage=stage, failedAt=rec["failedAt"],
                   errorInfo=rec["errorInfo"], failed=rec["failed"], final=rec["final"], diffs=rec["diffs"],
                   closedSeeks=rec["closedSeeks"], errors=rec["errors"])

    # 8a-s) 合成 error 事件只覆盖监听路径，不冒充真实 MediaError 分支。
    synthetic = run_wake_failure_case(browser, url, watch, "held", error_mode="synthetic")
    report.add("startup wake 合成 error 事件经监听路径保留当前帧且换镜完成",
               wake_failure_case_ok(synthetic), stage="synthetic", failedAt=synthetic["failedAt"],
               errorInfo=synthetic["errorInfo"], failed=synthetic["failed"], final=synthetic["final"],
               diffs=synthetic["diffs"], closedSeeks=synthetic["closedSeeks"], errors=synthetic["errors"])

    # 8b) 没有 wake 视频时，静态特写也走同一套虚焦和淡化。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/assets/wake.webm", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        page.evaluate("""() => {
          window.__stillCrossfade = { samples: [], done: false };
          const blur = (el) => { const m = getComputedStyle(el).filter.match(/blur\(([\d.]+)px\)/); return m ? Number(m[1]) : 0; };
          const tick = () => {
            const e = performance.now() - window.stepStartup.startedAt;
            const f = document.querySelector('#startupFace'), p = document.querySelector('#startupPull');
            if (e >= window.stepStartup.T.pullAt - 40 && e <= window.stepStartup.T.pullAt + 220) {
              window.__stillCrossfade.samples.push({ face: Number(getComputedStyle(f).opacity), pull: Number(getComputedStyle(p).opacity),
                faceBlur: blur(f), pullBlur: blur(p), faceWidth: f.offsetWidth });
            }
            if (e >= window.stepStartup.T.pullAt + 220) { window.__stillCrossfade.done = true; return; }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        page.wait_for_function("() => window.__stillCrossfade.done", timeout=10000, polling="raf")
        rec = page.evaluate("window.__stillCrossfade")
        overlap = [x for x in rec["samples"] if x["face"] >= .25 and x["pull"] >= .25]
        peak = max((x["faceBlur"] for x in rec["samples"]), default=0)
        expected = rec["samples"][0]["faceWidth"] * .031 if rec["samples"] else 0
        report.add("startup 静态特写兜底也使用双卡虚焦，重叠窗口两卡 ≥10px",
                   page.evaluate("document.querySelector('#startupFaceVideo').hidden") and bool(overlap)
                   and all(x["faceBlur"] >= 10 and x["pullBlur"] >= 10 for x in overlap),
                   samples=len(overlap), peak=round(peak, 3), expected=round(expected, 3))
    finally:
        context.close(); watch.clear()

    # 9) 删掉 wake 元数据行：守卫不能抛异常，启动仍能走静态特写。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.route("**/assets/wake.meta.js", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 500", timeout=5000)
        info = page.evaluate(STARTUP_PROBE)
        report.add("startup 缺 wake 元数据时安全回落静态特写",
                   info["faceVideo"]["hidden"] and info["starting"] and not watch.page_errors,
                   faceVideo=info["faceVideo"], errors=list(watch.page_errors))
    finally:
        page.close(); watch.clear()

    # 10) wake 静态特写 + 假拉远：起始关键帧取真实缩放，不能从 1.02 起跳。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/assets/wake.webm", lambda route: route.abort())
    page.route("**/assets/pull.webm", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        pull_at = page.evaluate("window.stepStartup.T.pullAt")
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=pull_at - 80, timeout=15000)
        before = page.evaluate(STARTUP_PROBE)["faceScale"]
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=pull_at + 80, timeout=5000)
        after = page.evaluate(STARTUP_PROBE)["faceScale"]
        report.add("startup 静态特写+假拉远从真实缩放接续、无跳变",
                   abs(after - before) < .002 and abs(before - 1) < .002, before=before, after=after)
    finally:
        context.close(); watch.clear()

    # 11) 真无拉远模式：删元数据行后总时长按约 14.7 秒，不再套 15–16 秒断言。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.route("**/assets/pull.meta.js", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        end = page.evaluate("window.stepStartup.T.end")
        report.add("startup 无拉远元数据时总时长为约 14.7 秒且无异常",
                   14000 <= end <= 15000 and not watch.page_errors, end=end, errors=list(watch.page_errors))
    finally:
        page.close(); watch.clear()

    # 11b) 重播后焦点在“跳过”上：Escape 仍应跳过启动。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=8000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        previous = page.evaluate("window.stepStartup.startedAt")
        page.click("#startupReplay")
        page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=3000, polling="raf")
        focused = page.evaluate("document.activeElement.id")
        page.keyboard.press("Escape")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        report.add("startup 焦点在跳过按钮上时 Escape 仍能跳过",
                   focused == "startupSkip" and info["startupHidden"] and not info["starting"]
                   and info["activeElement"] == "startupReplay",
                   focused=focused, startupHidden=info["startupHidden"], activeElement=info["activeElement"])
    finally:
        page.close(); watch.clear()

    # 12) 输入框焦点态：沿用冰色描边，不能只有 outline:0。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    try:
        page.goto(url + "?startup=0", wait_until="load")
        page.focus(".wb__input input")
        focus = page.evaluate("""() => { const s = getComputedStyle(document.querySelector('.wb__input input'));
          return { style: s.outlineStyle, width: s.outlineWidth, color: s.outlineColor }; }""")
        report.add("startup 输入框有可见的冰色焦点态",
                   focus["style"] != "none" and float(focus["width"].replace("px", "")) >= 2
                   and focus["color"] == "rgb(135, 212, 255)", focus=focus)
    finally:
        page.close(); watch.clear()

    # 13) 无视频元数据时，静态立绘延迟放行：就绪标记不能提前为真。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    pending_still = []
    page.route("**/assets/character.webp", lambda route: pending_still.append(route))
    page.route("**/assets/idle.meta.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=""))
    try:
        page.goto(url + "?startup=0", wait_until="domcontentloaded")
        for _ in range(40):
            if pending_still:
                break
            page.wait_for_timeout(50)
        before = page.evaluate("""() => ({ ready: window.stepStage.residentReady,
          complete: document.querySelector('#figure img').complete,
          naturalWidth: document.querySelector('#figure img').naturalWidth })""")
        report.add("startup 静态立绘未放行时 residentReady 保持 false",
                   bool(pending_still) and not before["ready"], before=before, pending=len(pending_still))
        still_bytes = (ROOT / "assets" / "character.webp").read_bytes()
        for route in pending_still:
            route.fulfill(status=200, body=still_bytes, headers={"Content-Type": "image/webp"})
        pending_still.clear()
        page.wait_for_function("""() => window.stepStage.residentReady
          && document.querySelector('#figure img').complete
          && document.querySelector('#figure img').naturalWidth > 0""", timeout=5000, polling="raf")
        after = page.evaluate("""() => ({ ready: window.stepStage.residentReady,
          complete: document.querySelector('#figure img').complete,
          naturalWidth: document.querySelector('#figure img').naturalWidth })""")
        report.add("startup 静态立绘解码完成后 residentReady 才变为 true",
                   after["ready"] and after["complete"] and after["naturalWidth"] > 0, after=after)
    finally:
        for route in pending_still:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 14) 常驻视频一直挂起：交棒按当前实际显示的静态立绘几何，不按尚未出画的视频几何。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    pending_idle = []
    page.route("**/assets/idle.webm", lambda route: pending_idle.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=20000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        a, b = expected_still_figure(info), info["pullFigure"]
        aligned = all(near(a[k], b[k], 2) for k in ("l", "t", "w", "h")) \
            and near(a["l"] + a["w"], b["l"] + b["w"], 2)
        report.add("startup 常驻视频挂起时 displayMeta 独立等于静态立绘几何",
                   uses_displayed_still_meta(info), display=info["displayMeta"], still=info["stillSize"],
                   figureVideo=info["figureVideo"])
        report.add("startup 常驻视频挂起时 displayRect 独立等于静态立绘 contain 内容矩形",
                   displayed_still_rect_ok(info), displayRect=info["displayRect"],
                   expected=info["expectedDisplayRect"], errorCss=info["displayRectErrorCss"])
        report.add("startup 常驻视频挂起过交棒时拉远末帧对齐静态立绘（含宽度和右边）",
                   aligned and uses_displayed_still_meta(info), idle=a, pull=b)
    finally:
        for route in pending_idle:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 15) META 在起手 450ms 停顿期内变化：重规划保留剩余停顿，不能提前滑动。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    try:
        page.goto(url, wait_until="load")
        pull_at = page.evaluate("window.stepStartup.T.pullAt")
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=12000)
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                               arg=pull_at + 100, timeout=5000)
        before = page.evaluate("""() => { const r = document.querySelector('#startupPull').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height }; }""")
        page.evaluate("() => dispatchEvent(new CustomEvent('stepcode:meta', { detail: { reason: 'test' } }))")
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                               arg=pull_at + 300, timeout=5000)
        after = page.evaluate("""() => { const r = document.querySelector('#startupPull').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height }; }""")
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                               arg=pull_at + 700, timeout=5000)
        moved = page.evaluate("""() => { const r = document.querySelector('#startupPull').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height }; }""")
        drift = max(abs(before[k] - after[k]) for k in before)
        travel = max(abs(before[k] - moved[k]) for k in before)
        report.add("startup META 停顿期重规划保留剩余 450ms 停帧且之后继续滑动",
                   drift <= 0.6 and travel > 1, drift=round(drift, 3), travel=round(travel, 3),
                   before=before, after=after, moved=moved)
    finally:
        page.close(); watch.clear()

    # 16) 无 requestVideoFrameCallback 且 wake 挂起：showStills 后不能继续空转 rAF。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.add_init_script("delete HTMLVideoElement.prototype.requestVideoFrameCallback;")
    pending_wake = []
    page.route("**/assets/wake.webm", lambda route: pending_wake.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3000", timeout=10000)
        info = page.evaluate(STARTUP_PROBE)
        report.add("startup 无 rVFC 且 wake 挂起后停止轮询、不空转到启动结束",
                   info["faceVideo"]["hidden"] and float(info["faceOpen"]) >= 0.99
                   and info["wakeRafId"] == 0 and info["starting"],
                   faceVideo=info["faceVideo"], faceOpen=info["faceOpen"], wakeRafId=info["wakeRafId"])
    finally:
        for route in pending_wake:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 17) 拉远晚 150–300ms ended：欢迎语、柔光峰值和结束都随实际交棒后移。
    js_source = (ROOT / "startup.js").read_text(encoding="utf-8")
    late_js = replace_required(js_source, "pullVideo.playbackRate = RATE;",
                               "pullVideo.playbackRate = 1.1875;", "拉远晚 200ms")
    timing, errors = run_late_pull(browser, url, watch, late_js)
    lateness = timing["handoff"] - timing["plannedHandoff"]
    report.add("startup 拉远晚结束用例实际迟到 150–300ms", 150 <= lateness <= 300,
               lateness=round(lateness, 1), timing=timing, errors=errors)
    report.add("startup 拉远晚结束时欢迎语不早于实际交棒 +350ms",
               timing["welcome"] >= timing["handoff"] + 350,
               welcome=timing["welcome"], handoff=timing["handoff"], gap=round(timing["welcome"] - timing["handoff"], 1))
    report.add("startup 拉远晚结束时结束时刻按实际迟到毫秒后移",
               abs(timing["end"] - (timing["plannedEnd"] + lateness)) <= 120,
               end=timing["end"], plannedEnd=timing["plannedEnd"], lateness=round(lateness, 1))
    report.add(f"startup 拉远晚结束时交棒柔光在自己的起点之后 {BRIDGE_PEAK_AFTER_START[0]}～{BRIDGE_PEAK_AFTER_START[1]}ms 到峰值、"
               f"起点落在实际交棒前后 {BRIDGE_START_AFTER_HANDOFF[0]}～{BRIDGE_START_AFTER_HANDOFF[1]}ms"
               "（按动画真正的起点和缓动反解，不取产品自报的数）",
               bridge_peak_after_handoff(timing),
               bridgePeak=timing["bridgePeak"], bridgeStart=timing.get("bridgeStart"), handoff=timing["handoff"],
               delta=None if timing["bridgePeak"] is None else round(timing["bridgePeak"] - timing["handoff"], 1),
               bridge=timing.get("bridge"))
    # 交棒柔光推迟 200ms：峰值跟着晚 200ms。按动画真正的起点反解看得出；产品原先自报的是「交棒 + 50ms」，看不出
    bridge_delayed_js = replace_required(
        js_source, '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" });',
        '], { duration: BRIDGE, delay: 200, easing: "ease-in-out" });', "交棒柔光推迟 200ms")
    timing, errors = run_late_pull(browser, url, watch, bridge_delayed_js)
    delta = None if timing["bridgePeak"] is None else round(timing["bridgePeak"] - timing["handoff"], 1)
    report.add(f"反面对照：交棒柔光推迟 200ms 时，峰值确实落到交棒后 240ms 之外（场景造出来了），"
               f"「起点落在实际交棒前后 {BRIDGE_START_AFTER_HANDOFF[0]}～{BRIDGE_START_AFTER_HANDOFF[1]}ms」判不过"
               "（峰值离它自己的起点还是 69ms，这一半照常）",
               delta is not None and 240 <= delta <= 340 and not bridge_peak_after_handoff(timing)
               and not late_pull_timing_ok(timing), delta=delta, timing=timing, errors=errors)

    # 18) ended 之后再收 META：交棒重规划的 160ms 动画被取消时，提交回调仍必须存活；拉远卡不跳位，
    #     按重规划剩下的时间换一条移动动画、采样到的路线都沿着它、它走完才提交交棒。
    #     两个时机（80ms、30ms）各跑一遍：换的那条动画的时长要等于原重规划剩下的时间——80ms 时剩下的本来就只有
    #     60～80ms，写死 60ms 不能可靠区分（剩 63ms 以内时它也落在容差里）；30ms 时剩 110～130ms，写死的常量过不了。
    #     各行的判定是具名函数（retarget_*_ok），单跑脚本调的是同一份——各抄一遍会走散。
    def retarget_brief(rec):
        return {k: x for k, x in rec.items() if k != "samples"}

    rec, completed, info = run_handoff_meta_retarget(browser, url, watch)
    v = retarget_after_meta_verdict(rec, completed, info)
    report.add("startup ended 后 80ms 再收 META 仍完成交棒（拉远卡隐藏、常驻视频在播），派发那一刻拉远卡不跳位",
               v["rest"] and v["gap0"] >= 4 and v["noJump"], dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in VERDICT_FIELDS})
    report.add("startup ended 后 80ms 再收 META：拉远卡按重规划剩下的时间换一条移动动画，采样到的路线都沿着它、它走完才提交交棒",
               v["movedSmoothly"], dispatch=retarget_brief(rec), completed=completed, samples=len(rec["samples"]),
               **{k: v[k] for k in VERDICT_FIELDS})
    # 反面对照：重规划还在走时仍按「离计划交棒还剩多久」算（这时算出来是 0）——不建新的移动动画、一步跳到落位并立即提交
    # （提交是同步调用的），交棒照常完成；其余都正常，只有「不跳位」「走完才提交」两项为假
    old_retarget_js = replace_required(
        js_source, "else if (handoffDone) ms = Math.max(60, handoffRetargetUntil - elapsed());",
        "else if (handoffDone) ms = undefined;", "交棒重规划期间再来 META 时按离计划交棒的剩余时间算")
    rec, completed, info = run_handoff_meta_retarget(browser, url, watch, old_retarget_js)
    v = retarget_after_meta_verdict(rec, completed, info)
    report.add("反面对照：交棒重规划期间再来 META 时仍按「离计划交棒还剩多久」算（算出 0）：拉远卡一步跳到落位并立即提交，"
               "交棒照常完成，其余都正常，只有「不跳位」「走完才提交」的断言拦得住",
               retarget_old_algorithm_ok(v, rec),
               dispatch=retarget_brief(rec), completed=completed, samples=len(rec["samples"]),
               **{k: v[k] for k in VERDICT_FIELDS})
    # 另一条反面对照：重规划期间另建一条同样时长、同样通向布局盒的移动动画压在上面，让它先到位、中途偏出去 40px 再回来——
    # 派发那一刻不跳、动画的时长（等于剩下的时间）、走完、提交的时刻都正常，同步路线、逐帧路线和「卡上没有别的
    # transform 动画」不过
    detour_js = replace_required(
        js_source, "retargetPull(ms, handoffDone);",
        "retargetPull(ms, handoffDone);\n"
        "      if (handoffDone && !handoffStarted && ms) play(pull, [{ transform: pull.style.transform },\n"
        "        { transform: \"translate(0, 0) scale(1)\", offset: 0.1 }, { transform: \"translate(40px, 0px) scale(1)\", offset: 0.5 },\n"
        "        { transform: \"translate(0, 0) scale(1)\" }], { duration: ms, easing: \"linear\" });", "重规划期间另有一条动画把拉远卡带偏")
    # 场景没造出来（卡上没有带偏的那条动画，或逐帧路线没采到两帧）就再跑一遍，最多四次；只重试场景，不重试断言
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, detour_js)
        v = retarget_after_meta_verdict(rec, completed, info)
        if detour_scenario_built(v):
            break
    report.add("反面对照：交棒重规划期间另有一条同样时长的移动动画把拉远卡带偏（先到位、中途偏出去 40px 再回来）时，"
               "派发那一刻不跳、动画的时长（等于剩下的时间）、走完、提交交棒的时刻都正常，"
               "同步路线、逐帧路线和「卡上没有别的 transform 动画」不过",
               retarget_detour_ok(v, rec), attempts=attempt + 1,
               dispatch=retarget_brief(rec), completed=completed, samples=len(rec["samples"]),
               **{k: v[k] for k in VERDICT_FIELDS})
    # 再一条：同步路线量完之后，下一帧把这条动画取消、把拉远卡直接设到落位，另起一个同样到点的定时器提交交棒——
    # 派发那一刻不跳、同步路线 / 时长 / 提交时刻 / 最后一帧都正常，只有「这条动画正常走完」不过
    cancel_js = replace_required(
        js_source, "retargetPull(ms, handoffDone);",
        "retargetPull(ms, handoffDone);\n"
        "      if (handoffDone && !handoffStarted && ms) {\n"
        "        requestAnimationFrame(() => { pullMoveAnim.cancel(); pull.style.transform = \"translate(0, 0) scale(1)\"; });\n"
        "        setTimeout(() => commitHandoff(), ms + 20);\n"
        "      }", "重规划期间下一帧取消移动动画并直接设到落位")
    rec, completed, info = run_handoff_meta_retarget(browser, url, watch, cancel_js)
    v = retarget_after_meta_verdict(rec, completed, info)
    report.add("反面对照：交棒重规划期间那条移动动画在下一帧被取消、拉远卡被直接设到落位、另起定时器到点提交时，"
               "派发那一刻不跳，同步路线、时长、提交交棒的时刻、最后一帧都正常，只有「这条动画正常走完」不过",
               retarget_cancel_ok(v, rec),
               dispatch=retarget_brief(rec), completed=completed, samples=len(rec["samples"]),
               **{k: v[k] for k in VERDICT_FIELDS})
    # 30ms 时机：原重规划还剩 110～130ms，换的那条动画的时长要等于它（写死的常量在这里过不了）
    rec, completed, info = run_handoff_meta_retarget(browser, url, watch, delay_ms=30)
    v = retarget_after_meta_verdict(rec, completed, info, delay_ms=30)
    report.add("startup ended 后 30ms 再收 META：拉远卡不跳位，按重规划剩下的时间（110～130ms）换一条移动动画，"
               "采样到的路线都沿着它、它走完才提交交棒",
               retarget_30ms_ok(v, rec),
               dispatch=retarget_brief(rec), completed=completed, samples=len(rec["samples"]),
               **{k: v[k] for k in VERDICT_FIELDS})
    # 反面对照：换的那条动画写死 60ms——30ms 时机里不跳位、路线、走完才提交都正常，只有「时长等于剩下的时间」不过
    fixed_js = replace_required(
        js_source, "else if (handoffDone) ms = Math.max(60, handoffRetargetUntil - elapsed());",
        "else if (handoffDone) ms = 60;", "重规划期间换的动画写死 60ms")
    rec, completed, info = run_handoff_meta_retarget(browser, url, watch, fixed_js, delay_ms=30)
    v = retarget_after_meta_verdict(rec, completed, info, delay_ms=30)
    report.add("反面对照：交棒重规划期间换的那条动画写死 60ms（不按剩下的时间）时，ended 后 30ms 那条用例里不跳位、"
               "路线、走完才提交都正常，只有「时长等于剩下的时间」不过",
               retarget_fixed_ok(v, rec),
               dispatch=retarget_brief(rec), completed=completed, samples=len(rec["samples"]),
               **{k: v[k] for k in VERDICT_FIELDS})

    # 18b) 拉远片晚播（放慢到 1.163 倍速，晚 250～350ms 结束）、过了计划交棒 20ms 片子还在播时来 META：这时按「离计划交棒
    #     还剩多久」算出来是 0——拉远卡不跳位，赶在片子播完之前平滑收到新落点，播完照常交棒。
    #     场景没造出来（派发那一刻产品算出的「片子还剩多久」不到 150ms、或离交棒的保险丝不到 60ms，走不了）就再跑一遍，最多四次；
    #     只重试场景，不重试断言。
    # 字段表里不能有 "ok"：report.add 的第二个参数就叫 ok，展开时撞名、整组崩在这一行（有静态预检）
    handoff_ms = int(re.search(r"const HANDOFF = (\d+);", js_source).group(1))
    late_fields = ("rest", "seen", "noJump", "jump", "gap0", "gapOld0", "leftAtDispatch", "shapeOk", "inTime", "scrubOk", "routeOk",
                   "routeUsed", "lifeOk", "others", "homeMoved", "handoffOk", "afterGlide", "noStepJump", "maxRate", "gapAtHide",
                   "finalGap")
    replan_js = replace_required(js_source, "pullVideo.playbackRate = RATE;",
                                 "pullVideo.playbackRate = 1.163;", "拉远晚 300ms")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, replan_js, at_planned=20, late_mode="replan")
        v = late_meta_verdict(rec, completed, info)
        if v["rest"] and v["seen"]:
            break
    report.add("startup 拉远片晚播、过了计划交棒片子还在播时来 META：拉远卡不跳位，赶在片子播完之前平滑收到新落点，"
               "播完照常交棒（交棒在移动走完之后，藏起来那一刻在落位上）",
               v["rest"] and v["seen"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in late_fields})
    # 反面对照：这时仍按「离计划交棒还剩多久」算（算出 0）——一步跳到新落位，播完照常交棒；其余都正常
    late_old_js = replace_required(
        replan_js, "if (ms !== null) retargetPull(ms, handoffDone);",
        "if (ms !== null) retargetPull(handoffStarted || handoffDone ? ms : undefined, handoffDone);",
        "过了计划交棒仍按离计划交棒的剩余时间算")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, late_old_js, at_planned=20, late_mode="replan")
        v = late_meta_verdict(rec, completed, info)
        if v["rest"]:
            break
    report.add("反面对照：拉远片晚播、过了计划交棒来 META 时仍按「离计划交棒还剩多久」算（算出 0）：拉远卡一步跳到新落位，"
               "播完照常交棒，其余都正常，只有「不跳位」「平滑收到新落点」的断言拦得住",
               late_meta_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in late_fields})

    # 18b′) 同样晚播，但 META 来的时候片子只剩 60～140ms（不够走一段）：先不动；播完那一刻由交棒前的复核换一套落点、
    #      160ms 走到位再交棒。反面对照：这时仍一步跳到新落位（不给播完后的交棒重规划留机会）。
    skip_fields = ("rest", "seen", "noJump", "jump", "gap0", "leftAtDispatch", "noMoveAtDispatch", "glideCount", "glideOk", "glideDone",
                   "routeOk", "routeUsed", "handoffAfterGlide", "gapAtHide", "offNewHome", "finalGap", "others")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, replan_js, at_planned=20, late_mode="skipEnded")
        v = late_meta_skip_verdict(rec, completed, info, handoff_ms)
        if v["rest"] and v["seen"]:
            break
    report.add("startup 拉远片晚播、过了计划交棒、片子只剩不到 150ms 时来 META：不够时间平滑收到，先不动；播完那一刻换一套落点、"
               "160ms 走到位再交棒（派发那一刻不跳位、也不建动画）",
               v["rest"] and v["seen"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in skip_fields})
    skip_old_js = replace_required(
        replan_js, "        ms = Number.isFinite(left) && left >= 150 && room >= 60 ? room : null;\n",
        "        ms = Number.isFinite(left) && left >= 150 && room >= 60 ? room : 0;\n", "不够时间时仍一步跳到新落位")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, skip_old_js, at_planned=20, late_mode="skipEnded")
        v = late_meta_skip_verdict(rec, completed, info, handoff_ms)
        if v["rest"]:
            break
    report.add("反面对照：不够时间平滑收到时仍一步跳到新落位（不给播完后的交棒重规划留机会）：派发那一刻跳位、播完那一刻没有 160ms 的"
               "重规划动画，其余都正常，只有「不跳位」「播完那一刻换一套落点」的断言拦得住",
               late_meta_skip_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in skip_fields})

    # 18b″) 同样晚播，但 META 之后主线程被拖长 250ms：移动动画起步晚了，片子播完时它还没走完——等它走完再交棒，
    #      不取消它、卡片不跳位。反面对照：交棒不等它（直接提交会把在途的移动取消、卡片一步跳到新落位）。
    long_js = replace_required(js_source, "pullVideo.playbackRate = RATE;",
                               "pullVideo.playbackRate = 1.15;", "拉远晚 350ms")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, long_js, at_planned=20, late_mode="longFrame",
                                                        stall_after_ms=250)
        v = late_meta_verdict(rec, completed, info)
        if v["rest"] and v["seen"]:
            break
    report.add("startup 拉远片晚播、过了计划交棒来 META 之后主线程被拖长 250ms（移动动画起步晚了，片子播完时它还没走完）："
               "等它走完再交棒，不取消它、卡片不跳位",
               v["rest"] and v["seen"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in late_fields})
    long_old_js = replace_required(
        long_js, '    if (pullMoveAnim && pullMoveAnim.playState === "running") {\n',
        '    if (false) {\n', "交棒不等在途的移动动画")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, long_old_js, at_planned=20, late_mode="longFrame",
                                                        stall_after_ms=250)
        v = late_meta_verdict(rec, completed, info)
        if v["rest"]:
            break
    report.add("反面对照：片子播完时移动动画还在途就交棒（不等它走完）：移动被取消、卡片一步跳到新落位；派发那一刻不跳位、"
               "动画形状和时长都对、布局盒也换成了新落点，只有「移动正常走完、交棒在它走完之后」的断言拦得住",
               late_meta_long_frame_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in late_fields})

    # 18b‴) 拉远片晚播超过交棒的保险丝（放慢到 1.08 倍速）、离保险丝不到 60ms 时来 META：不够时间平滑收到，先不动；
    #      保险丝到点按拉远失败处理，拉远卡溶接到常驻角色此刻的几何上（不带着旧几何溶完）。
    fuse_fields = ("rest", "seen", "noJump", "jump", "gap0", "roomAtDispatch", "noMoveAtDispatch", "fuseJump", "glideCount", "glideOk",
                   "glideDone", "routeOk", "routeUsed", "gapAtHide", "offNewHome", "finalGap", "others")
    fuse_js = replace_required(js_source, "pullVideo.playbackRate = RATE;",
                               "pullVideo.playbackRate = 1.08;", "拉远晚 600ms")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, fuse_js, late_mode="skipFuse")
        v = late_meta_fuse_verdict(rec, completed, info)
        if v["rest"] and v["seen"]:
            break
    report.add("startup 拉远片晚播超过交棒的保险丝、离保险丝不到 60ms 时来 META：不够时间平滑收到，先不动；保险丝到点按拉远失败处理，"
               "拉远卡溶接到常驻角色此刻的几何上（不带着旧几何溶完）",
               v["rest"] and v["seen"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in fuse_fields})
    fuse_old_js = replace_required(
        fuse_js, "        const home = pullHome();\n        const staleHome = !samePullHome(home);\n",
        "        const home = pullLayout;\n        const staleHome = false;\n", "拉远失败时仍溶到旧的几何")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, fuse_old_js, late_mode="skipFuse")
        v = late_meta_fuse_verdict(rec, completed, info)
        if v["rest"]:
            break
    report.add("反面对照：拉远失败时仍溶到旧的几何（不换成常驻角色此刻的落点）：派发和保险丝那一刻都不跳位、之后那条 400ms 的收到落位"
               "动画正常走完、藏起来那一刻和自己的布局盒重合，只有「溶到此刻的落点」的断言拦得住",
               late_meta_fuse_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in fuse_fields})

    # 18c) 拉远中途失败（拉远卡的移动走到一半时片子出错）、溶接的 400ms 里常驻角色换了几何（META）：溶接那条「收到落位」的
    #     动画换一套落点，按它剩下的时间走完——不跳位，也不带着旧的几何溶完。
    #     派发时刻按溶接淡出动画自己的时钟定（走到 delay_ms），不按墙钟；场景没造出来就再跑一遍，最多四次。
    dissolve_fields = ("rest", "noJump", "jump", "gap0", "gapOld0", "shapeOk", "durationOk", "scrubOk", "routeOk", "routeUsed",
                       "lifeOk", "others", "landedOnNewHome", "hiddenAfterGlide", "hideLag", "gapAtHide")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, fail_after=1200, delay_ms=150)
        v = dissolve_meta_verdict(rec, completed, info, 150)
        if v["rest"]:
            break
    report.add("startup 拉远中途失败、溶接期间常驻角色换了几何（META）：拉远卡不跳位，按剩余的溶接时间平滑收到新落点，走完才藏起",
               v["rest"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in dissolve_fields})
    # 反面对照：溶接期间不理 META——拉远卡不跳、却带着旧的几何溶完（离新落点始终 24px）
    dissolve_old_js = replace_required(
        js_source, "!usePull && pullDissolveFade && !pull.hidden) retargetDissolveMove();",
        "false) retargetDissolveMove();", "拉远失败的溶接期间不理 META")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, dissolve_old_js, fail_after=1200, delay_ms=150)
        v = dissolve_meta_verdict(rec, completed, info, 150)
        if v["rest"]:
            break
    report.add("反面对照：拉远失败的溶接期间不理 META 时，拉远卡不跳、却带着旧的几何溶完（离新落点始终 24px）；场景、不跳位、"
               "卡上那条动画正常走完、藏起来时和自己的布局盒重合都照常——拦得住它的是「收到新落点」这一组（布局盒换成新落点、"
               "时长按剩余时间、路线通向新落点）",
               dissolve_meta_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in dissolve_fields})

    # 18c2) 同样，但 META 来的时候溶接的淡出只剩不到 60ms：移动按 60ms 的下限走，拉远卡等它走完才藏起。
    #      派发定在溶接淡出自己走到 375ms（剩不到 25ms）：对照里「不等移动走完就藏」时，藏起来那一刻离落位要差 5px 以上才稳——
    #      剩 40ms 时淡出走完那一帧若晚一帧才处理，移动已经走出八成多，只差 2px。正面那一条同步改，两边只在补丁上不同。
    #      反面对照：淡出不等移动走完就藏——藏起来那一刻卡片离落位还有好几像素。
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, fail_after=1200, delay_ms=375)
        v = dissolve_meta_verdict(rec, completed, info, 375, last_window=True)
        if v["rest"]:
            break
    report.add("startup 拉远中途失败、溶接的淡出只剩不到 60ms 时常驻角色换了几何（META）：移动按 60ms 的下限走，"
               "拉远卡等它走完才藏起（藏起来那一刻在落位上）",
               v["rest"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in dissolve_fields})
    last_old_js = replace_required(
        js_source, "    if (left > realLeft + 1 && !fade.waitsForMove) {\n", "    if (false) {\n", "淡出不等移动走完就藏")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, last_old_js, fail_after=1200, delay_ms=375)
        v = dissolve_meta_verdict(rec, completed, info, 375, last_window=True)
        if v["rest"]:
            break
    report.add("反面对照：溶接的淡出不等移动走完就藏：淡出一走完拉远卡就被藏起，那时它离落位还有好几像素——其余照常（不跳位、"
               "时长 60ms、布局盒换成了新落点），只有「等移动走完才藏」的断言拦得住",
               dissolve_meta_last_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in dissolve_fields})

    # 18d) 交棒在等移动走完时又来 META（常驻角色再换一次几何）：片子已经播完，监听算出来不够时间平滑收到、什么都不做——
    #      提交交棒前复核落点，按交棒淡出的时长收到新落点再交棒。反面对照：提交前不复核（按旧落点交棒，离新落点 24px）。
    #      场景没造出来（第二次派发时交棒已经开始、第一条移动已经走完）就再跑一遍，最多四次；只重试场景，不重试断言。
    second_fields = ("rest", "seen", "rest2", "at2", "home1Ok", "jump2", "secondCount", "secondOk", "scrub2Ok", "scrub2Worst",
                     "route2Used", "route2Ok", "route2Worst", "seen2", "handoffAfterSecond", "gapAtHide", "off2", "box2")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, long_js, at_planned=20, late_mode="longFrame",
                                                        stall_after_ms=250, second_mode="ended", second_ms=20)
        v = second_meta_handoff_verdict(rec, completed, info, handoff_ms)
        if v["rest2"] and v["seen"] and v["seen2"]:
            break
    report.add("startup 交棒在等移动走完时又来 META（常驻角色再换一次几何）：拉远卡不跳位，按交棒淡出的时长收到新落点再交棒"
               "（这条移动只建一条、卡片沿着它走——同步拨到 25% / 50% / 75% 和逐帧采样的位置都对得上；藏起来那一刻在第二次的新落点上）",
               v["rest2"] and v["seen"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in second_fields})
    second_handoff_old_js = replace_required(
        long_js, "    if (!samePullHome(pullHome())) {\n      retargetPull(HANDOFF, commitHandoff);\n      return;\n    }\n",
        "    if (false) {\n      retargetPull(HANDOFF, commitHandoff);\n      return;\n    }\n", "提交交棒前不复核落点")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, second_handoff_old_js, at_planned=20,
                                                        late_mode="longFrame", stall_after_ms=250, second_mode="ended", second_ms=20)
        v = second_meta_handoff_verdict(rec, completed, info, handoff_ms)
        if v["rest2"] and v["seen"]:
            break
    report.add("反面对照：提交交棒前不复核落点时，第二次 META 那一刻不跳位、也不建动画，第一条移动走完就按旧落点交棒——"
               "藏起来那一刻卡片离第二次的新落点还有测试挪的那 24px，只有「复核落点」这一组拦得住",
               second_meta_handoff_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in second_fields})
    # 18d 的反面对照二：第二次的重规划动画中途绕路（起点、终点、时长都对，只有路线不对）。只在提交前复核那一处换掉动画，
    #      别处的重规划照旧。其余照常，只有「同步路线」和「逐帧路线」两条拦得住。
    second_handoff_detour_js = replace_required(
        long_js, "    if (!samePullHome(pullHome())) {\n      retargetPull(HANDOFF, commitHandoff);\n      return;\n    }\n",
        "    if (!samePullHome(pullHome())) {\n"
        "      const home = pullHome(), pinned = pinPullAt(home);\n"
        "      if (pullMoveAnim) pullMoveAnim.cancel();\n"
        "      Object.assign(pull.style, { left: `${home.l}px`, top: `${home.t}px`, width: `${home.w}px`, height: `${home.h}px`,\n"
        "        transform: pinned.transform });\n"
        "      pullLayout = home;\n"
        "      pullMoveAnim = play(pull, [{ transform: pinned.transform },\n"
        "        { transform: `translate(${pinned.x * 0.1}px, ${pinned.y * 0.1}px) scale(${pinned.sx}, ${pinned.sy})`, offset: 0.5 },\n"
        "        { transform: \"translate(0, 0) scale(1)\" }], { duration: HANDOFF, easing: \"ease-in-out\" });\n"
        "      pullMoveAnim.onfinish = () => { if (currentRun(runId) && usePull && !handoffStarted) commitHandoff(); };\n"
        "      return;\n    }\n", "第二次的重规划中途绕路")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, second_handoff_detour_js, at_planned=20,
                                                        late_mode="longFrame", stall_after_ms=250, second_mode="ended", second_ms=20)
        v = second_meta_handoff_verdict(rec, completed, info, handoff_ms)
        if v["rest2"] and v["seen"] and v["seen2"]:
            break
    report.add("反面对照：第二次的重规划动画中途绕路（中点只走到一成）时，不跳位、时长和结局照常、藏起来时也在新落点上——"
               "只有「沿着这条动画走」拦得住（同步拨到 25% / 50% / 75% 和逐帧采样的位置都对不上）",
               second_meta_handoff_detour_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in second_fields})

    # 18e) 溶接的淡出已经走完、卡上那条 60ms 的移动还在走时又来 META：旧移动被取消、换上一条新的 60ms 移动；拉远卡等新的走完才藏。
    #      反面对照：淡出走完后只等当时那条移动（旧的一被取消就藏，那时离第二次的新落点还有 20px 以上）；
    #      换上的那条移动中途绕路（只有路线不对）。
    dissolve2_fields = ("rest", "rest2", "at2", "jump2", "secondCount", "secondOk", "scrub2Ok", "scrub2Worst", "route2Used",
                        "route2Ok", "route2Worst", "seen2", "hiddenAt2", "hiddenAfterSecond", "gapAtHide", "off2", "box2")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, fail_after=1200, delay_ms=375,
                                                        second_mode="dissolveDone")
        v = second_meta_dissolve_verdict(rec, completed, info, 375)
        if v["rest2"] and v["seen2"]:
            break
    report.add("startup 溶接的淡出已经走完、卡上那条 60ms 的移动还在走时又来 META（常驻角色再换一次几何）：旧移动被取消、"
               "换上一条新的 60ms 移动（只建这一条、卡片沿着它走），拉远卡等新的那条走完才藏起（藏起来那一刻在第二次的新落点上）",
               v["rest2"] and v["ok"], attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in dissolve2_fields})
    second_dissolve_old_js = replace_required(
        js_source, "        const wait = () => {\n          const move = pullDissolveMove;\n"
                   "          if (move && move.playState === \"running\") move.finished.then(wait, wait);\n"
                   "          else hideNow();\n        };\n        wait();\n",
        "        const move = pullDissolveMove;\n        const done = () => { if (currentRun(runId)) hide(); };\n"
        "        if (move && move.playState === \"running\") move.finished.then(done, done);\n        else done();\n",
        "淡出走完后只等当时那条移动动画")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, second_dissolve_old_js, fail_after=1200,
                                                        delay_ms=375, second_mode="dissolveDone")
        v = second_meta_dissolve_verdict(rec, completed, info, 375)
        if v["rest2"]:
            break
    report.add("反面对照：淡出走完后只等当时那条移动动画时，第二次 META 一取消旧移动拉远卡就被藏起（那时新换的 60ms 移动还没走完、"
               "卡片离第二次的新落点还有 20px 以上）——其余照常（新换的移动只建一条、布局盒在新落点上），"
               "只有「等新的那条走完才藏」拦得住",
               second_meta_dissolve_old_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in dissolve2_fields})
    # 18e 的反面对照二：淡出走完之后换上的那条 60ms 移动中途绕路（淡出还在走时换的那条照旧——只有 realLeft 为 0 的那一条加中间帧）。
    #      其余照常（等它走完才藏、藏起来时在新落点上），只有「同步路线」和「逐帧路线」两条拦得住。
    second_dissolve_detour_js = replace_required(
        js_source,
        "    pullDissolveMove = play(pull, [\n      { transform: pinned.transform },\n      { transform: \"translate(0, 0) scale(1)\" },\n"
        "    ], { duration: left, easing: \"ease-in-out\" });\n",
        "    pullDissolveMove = play(pull, [\n      { transform: pinned.transform },\n"
        "      ...(realLeft > 0 ? [] : [{ transform: `translate(${pinned.x * 0.1}px, ${pinned.y * 0.1}px) scale(${pinned.sx}, ${pinned.sy})`,"
        " offset: 0.5 }]),\n"
        "      { transform: \"translate(0, 0) scale(1)\" },\n    ], { duration: left, easing: \"ease-in-out\" });\n",
        "淡出走完之后换上的那条移动中途绕路")
    for attempt in range(4):
        rec, completed, info = run_handoff_meta_retarget(browser, url, watch, second_dissolve_detour_js, fail_after=1200,
                                                        delay_ms=375, second_mode="dissolveDone")
        v = second_meta_dissolve_verdict(rec, completed, info, 375)
        if v["rest2"] and v["seen2"]:
            break
    report.add("反面对照：淡出走完之后换上的那条 60ms 移动中途绕路（中点只走到一成）时，不跳位、时长和结局照常、"
               "拉远卡照样等它走完才藏、藏起来时也在新落点上——只有「沿着这条动画走」拦得住"
               "（同步拨到 25% / 50% / 75% 和逐帧采样的位置都对不上）",
               second_meta_dissolve_detour_ok(v, rec), attempts=attempt + 1, dispatch=retarget_brief(rec), completed=completed,
               samples=len(rec["samples"]), **{k: v[k] for k in dissolve2_fields})



def patched_startup_page(browser, url, watch, *, js=None, css=None, meta=None, reduced=False):
    """只在内存里给脚本 / 样式 / 元数据打补丁（不改源文件）开一个新页面，反面对照用。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900},
                                  reduced_motion="reduce" if reduced else "no-preference")
    page = watch.watch(context.new_page())
    if js is not None:
        page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=js))
    if css is not None:
        page.route("**/startup.css", lambda route: route.fulfill(status=200, content_type="text/css", body=css))
    if meta is not None:
        page.route("**/assets/wake.meta.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=meta))
    return context, page


def late_play_controls(browser, url, watch, report):
    """起播守卫与晚播：拉远起手时主线程被拖长、标签页在后台、晚播超过交棒的保险丝，以及「拉远之后」那一组是不是真的演过。
    python3 verify.py --late 只跑这一组（单独运行时走的就是整套里同一段代码，不要另写复刻断言的脚本）；
    不带参数的整套和 --startup 也会跑它。"""
    js_source = (ROOT / "startup.js").read_text(encoding="utf-8")

    def patched_page(**kwargs):
        return patched_startup_page(browser, url, watch, **kwargs)

    def play_delay_run(js, stall=False, stall_ms=45, settle=False, hidden=False, settle_stall=False, css=None):
        """起播记录器（必要时加上拖长主线程 / 模拟后台的 init script）跑一遍启动，等到采样结束，返回记录和拉远排期时刻。
        settle=True 时再等到启动结束，一并返回交棒、欢迎语、结束时刻、拉远片和常驻视频的状态、控制台错误。"""
        context, page = patched_page(js=js, css=css)
        info = {}
        try:
            page.add_init_script(f"({PULL_PLAY_DELAY_RECORDER})()")
            if stall:
                page.add_init_script(f"({stall_on_pull_show(stall_ms)})()")
            if hidden:
                page.add_init_script(f"({FORCE_HIDDEN_AROUND_PULL})()")
            if settle:
                page.add_init_script(f"({POST_PULL_WATCH})()")
            if settle_stall:
                page.add_init_script(f"({STALL_ON_SETTLE_SHOW})()")
            page.goto(url, wait_until="load")
            page.wait_for_function("() => window.__pullPlayDelay.done", timeout=10000, polling="raf")
            rec = page.evaluate("window.__pullPlayDelay")
            info = page.evaluate("""() => ({ pullAt: window.stepStartup.T.pullAt, stalledAt: window.__pullStalled || null,
                                           playDelay: window.stepStartup.PULL_PLAY_DELAY, hiddenAt: window.__hiddenAt || null,
                                           visibleAt: window.__visibleAt || null })""")
            if settle:
                page.wait_for_function("() => !window.stepStartup.running && window.stepStartup.finishedAt",
                                       timeout=40000, polling=500)
                info.update(startup_timing(page))
                info["usePull"] = page.evaluate("window.stepStartup.usePull")
                info["pull"] = page.evaluate("""() => { const v = document.querySelector('#startupPullVideo');
                  return { ended: v.ended, paused: v.paused, hidden: document.querySelector('#startupPull').hidden }; }""")
                info["figure"] = page.evaluate("""() => { const v = document.querySelector('#figureVideo');
                  return { paused: v.paused, t: v.currentTime }; }""")
                info["errors"] = list(watch.all)
                # 「回前台」的时刻在起播之后才记下，要等到启动结束再读
                info.update(page.evaluate("""() => ({ hiddenAt: window.__hiddenAt || null, visibleAt: window.__visibleAt || null,
                  settleStalled: window.__settleStalled || null, T: window.stepStartup.T, post: window.__postPullWatch })"""))
            return rec, info
        finally:
            context.close(); watch.clear()

    # 主线程在拉远起手时被拖长：淡入动画起步晚了，排定的起播时刻卡片还不够实。产品没到 0.85 就逐帧等，
    # 这一条在真实产品上必须成立。
    rec, info = play_delay_run(None, stall=True)
    first_call = rec["playCalls"][0] if rec["playCalls"] else None
    report.add("startup 拉远起手时主线程被拖长 45ms：起播那一刻拉远卡仍不透明度过 0.85（没到就等，等到才播）",
               info["stalledAt"] is not None and abs(info["stalledAt"] - info["pullAt"]) < 60
               and first_call is not None and first_call["pull"] >= PULL_PLAY_THRESHOLD and first_call["pullT"] <= .001
               and pull_play_delay_ok(rec["samples"], info["pullAt"]),
               stalledAt=info["stalledAt"], pullAt=info["pullAt"], playCalls=rec["playCalls"],
               firstMotion=next((x for x in rec["samples"] if x["pullT"] > .001), None))
    # 去掉「没到 0.85 就等」：同一场景下卡片还不够实就起播，必须被 play() 那一刻的同步记录拦下
    no_wait_js = replace_required(
        js_source, "if (!usePull || pull.hidden || Number(getComputedStyle(pull).opacity) >= PULL_PLAY_OPACITY) {",
        "if (true) {", "起播不等卡片够实")
    rec, info = play_delay_run(no_wait_js, stall=True)
    first_call = rec["playCalls"][0] if rec["playCalls"] else None
    report.add("反面对照：主线程被拖长时不等卡片够实就起播，会在不透明度不到 0.85 时调用 play()，被同步记录拦下",
               info["stalledAt"] is not None and first_call is not None and first_call["pullT"] <= .001
               and first_call["pull"] < PULL_PLAY_THRESHOLD,
               stalledAt=info["stalledAt"], firstPlay=first_call,
               firstMotion=next((x for x in rec["samples"] if x["pullT"] > .001), None))

    # 卡得更久：淡入动画起步晚了，保险丝（排定起播后再过 200ms）到点时卡片还不够实。保险丝只管标签页在后台，
    # 前台等到够实为止；晚起播的拉远照常在播完后才交棒，「拉远之后」的一组按迟到量后移；晚播超过交棒的保险丝
    # （400ms）时按拉远失败处理，走溶接。每一条都等到启动结束再判，后面的流程一并验。
    fuse_js = replace_required(js_source, "if (document.hidden) playPullVideo();", "playPullVideo();", "保险丝不分前后台")
    no_bg_js = replace_required(js_source, "if (document.hidden) playPullVideo();", "if (false) playPullVideo();", "后台也不起播")
    long_fuse_js = replace_required(js_source, "const HANDOFF_FUSE = 400;", "const HANDOFF_FUSE = 40000;", "交棒保险丝不触发")

    def late_play_run(js, stall_ms, hidden=False, settle_stall=False, css=None):
        rec, info = play_delay_run(js, stall=stall_ms is not None, stall_ms=stall_ms or 45, settle=True, hidden=hidden,
                                   settle_stall=settle_stall, css=css)
        calls = rec["playCalls"]
        first = calls[0] if calls else None
        pull_ms = info["plannedHandoff"] - info["pullAt"] - info["playDelay"]
        lateness = info["handoff"] - info["plannedHandoff"] if info["handoff"] else None
        stalled = info["stalledAt"] is not None and abs(info["stalledAt"] - info["pullAt"]) < 60
        # 晚播的拉远在播完之后才交棒，「拉远之后」的一组整体后移同样的量
        handoff_ok = (info["usePull"] and info["pull"]["ended"] and first is not None and lateness is not None
                      and info["handoff"] >= first["elapsed"] + pull_ms - 10
                      and abs(info["shift"] - (lateness if lateness > 40 else 0)) <= 1
                      and abs(info["welcome"] - (info["handoff"] + 400)) <= 80
                      and abs(info["end"] - (info["plannedEnd"] + lateness)) <= 120)
        opaque_ok = (first is not None and first["pullT"] <= .001 and first["pull"] >= PULL_PLAY_THRESHOLD
                     and pull_play_delay_ok(rec["samples"], info["pullAt"]))
        window_ok = (info["hiddenAt"] is not None and info["visibleAt"] is not None
                     and abs(info["hiddenAt"] - info["pullAt"]) < 80 and 380 <= info["visibleAt"] - info["pullAt"] <= 600)
        # 起播发生在「后台」那一段里
        in_hidden = window_ok and first is not None and info["hiddenAt"] <= first["elapsed"] <= info["visibleAt"]
        # 按失败处理：不再走真拉远、常驻视频在播、控制台没有报错。拉远卡的 hidden / paused 是启动结束之后才读的，
        # finalState() 会把它们无条件置真，拿它们当证据恒成立——它怎么退场由 dissolve 另外量
        failed = (not info["usePull"] and not info["figure"]["paused"] and info["figure"]["t"] > 0.5 and not info["errors"])
        dissolve = None if info["usePull"] else dissolve_report(info["post"], info["plannedHandoff"])
        fallback = failed and dissolve["ok"]
        real_pull = info["usePull"] and handoff_ok
        post = post_pull_ok(info, real_pull)
        return dict(rec=rec, info=info, first=first, calls=len(calls), played_once=len(calls) == 1, lateness=lateness,
                    stalled=stalled, handoff_ok=handoff_ok, opaque_ok=opaque_ok, in_hidden=in_hidden, failed=failed,
                    dissolve=dissolve, fallback=fallback, post=post)

    def late_play_fields(r):
        info, first = r["info"], r["first"]
        return dict(stalledAt=info["stalledAt"], playedAfterPullAt=first["elapsed"] - info["pullAt"] if first else None,
                    playCalls=r["calls"], firstPlay=first, hiddenAt=info.get("hiddenAt"), visibleAt=info.get("visibleAt"),
                    plannedHandoff=info["plannedHandoff"], handoff=info["handoff"], lateness=r["lateness"], shift=info["shift"],
                    welcome=info["welcome"], end=info["end"], plannedEnd=info["plannedEnd"], usePull=info["usePull"],
                    pullAfterEnd=info["pull"], figure=info["figure"], dissolve=r["dissolve"], errors=info["errors"],
                    post=r["post"])

    r = late_play_run(None, 260)
    report.add("startup 拉远起手时主线程被拖长 260ms：保险丝不抢跑，仍等到拉远卡不透明度过 0.85 才起播，晚播的拉远播完才交棒，"
               "欢迎语、工作台、入场柔光和交棒柔光都照常演、按迟到量后移",
               r["stalled"] and r["handoff_ok"] and r["played_once"] and r["opaque_ok"] and all(r["post"][k] for k in POST_KEYS)
               and r["first"]["elapsed"] - r["info"]["pullAt"] - r["info"]["playDelay"] >= 200, **late_play_fields(r))
    r = late_play_run(fuse_js, 260)
    report.add("反面对照：保险丝不分前后台、主线程被拖长 260ms 时，会在不透明度不到 0.85 时调用 play()，被同步记录拦下"
               "（交棒、后移、只播一次都正常，只有不透明度那一条拦得住）",
               r["stalled"] and r["handoff_ok"] and r["played_once"] and not r["opaque_ok"], **late_play_fields(r))
    r = late_play_run(None, 320)
    report.add("startup 拉远起手时主线程被拖长 320ms（晚播约 310ms，离交棒的保险丝不到 100ms）：仍走真拉远，播完才交棒，"
               "后面的一组照常演、按迟到量后移",
               r["stalled"] and r["handoff_ok"] and r["played_once"] and r["opaque_ok"] and all(r["post"][k] for k in POST_KEYS)
               and 250 <= r["lateness"] <= 380,
               **late_play_fields(r))
    r = late_play_run(None, 260, hidden=True)
    report.add("startup 拉远起手时标签页在后台：由保险丝起播，只调用一次 play()，那时卡片还不够实（后台看不见），"
               "回前台后播完才交棒",
               r["stalled"] and r["handoff_ok"] and r["played_once"] and r["in_hidden"] and r["first"]["pullT"] <= .001
               and r["first"]["pull"] < PULL_PLAY_THRESHOLD and 150 <= r["lateness"] <= 300
               and all(r["post"][k] for k in POST_KEYS), **late_play_fields(r))
    r = late_play_run(no_bg_js, 260, hidden=True)
    report.add("反面对照：后台也不起播时，同样一幕里 play() 只能由守卫在卡片够实之后调用，"
               "被「保险丝起播时卡片还不够实」的断言拦下",
               r["stalled"] and r["handoff_ok"] and r["played_once"] and r["opaque_ok"], **late_play_fields(r))
    r = late_play_run(None, 520)
    report.add("startup 拉远起手时主线程被拖长 520ms（晚播约 510ms，超过交棒的保险丝）：按拉远失败处理——"
               "拉远卡从保险丝到点起在约 400ms 里溶接退场（不透明度从 1 降到 0、逐帧不回升，降完才藏起来）、"
               "常驻视频在播、启动照常结束、控制台没有报错；欢迎语、工作台、入场柔光按原时间线照常演，交棒柔光不闪",
               r["stalled"] and r["played_once"] and r["fallback"] and r["info"]["shift"] == 0
               and abs(r["info"]["end"] - r["info"]["plannedEnd"]) <= 150
               and all(r["post"][k] for k in POST_KEYS), **late_play_fields(r))
    # 入场柔光出现时主线程被占住 200ms：按同步记录判（这条用例证明的是动画和元素的生命周期，不证明它画在屏上的时刻）。
    # 动画晚约 200ms 才起步，元素要等它走完才藏（按定时器藏的版本是下面第一条反面对照）
    settle_timer_js = replace_required(
        js_source, "settleGlowAnim.onfinish = () => { if (currentRun(id)) settle.hidden = true; };",
        "atPost(120, () => { settle.hidden = true; });", "入场柔光改回按定时器藏")
    settle_cut_js = replace_required(
        js_source, "settleGlowAnim.onfinish = () => { if (currentRun(id)) settle.hidden = true; };",
        "atPost(85, () => { settle.hidden = true; });", "入场柔光淡到一半被掐掉")
    r = late_play_run(None, None, settle_stall=True)
    enter = r["info"]["T"]["workbenchIn"][0]

    def settle_shape(row):
        anim = row["post"]["settleAnims"][0] if row["post"]["settleAnims"] else {}
        end = row["post"]["settleShown"][-1][1] if row["post"]["settleShown"] else None
        return anim, end

    report.add("startup 入场柔光出现时主线程被占住 200ms：动画晚约 200ms 才起步，按同步记录判它建了、走完了、"
               "元素一直显示到它淡完（它证明的是动画和元素的生命周期，不证明它画在屏上的时刻），其余照常",
               r["info"]["settleStalled"] is not None and enter - 50 <= r["info"]["settleStalled"] <= enter + 300
               and (r["post"]["settleLate"] or 0) >= 150
               and r["handoff_ok"] and r["played_once"] and r["opaque_ok"] and all(r["post"][k] for k in POST_KEYS),
               settleStalled=r["info"]["settleStalled"], settleSampled=r["post"]["settleSampled"],
               settleAnims=r["post"]["settleAnims"], settleShown=r["post"]["settleShown"], **late_play_fields(r))
    # 入场柔光改回按 120ms 定时器藏，又在它出现时把主线程占住 200ms：动画晚 200ms 才起步、几毫秒后就被藏起来，屏上没有它
    r = late_play_run(settle_timer_js, None, settle_stall=True)
    anim, end = settle_shape(r)
    report.add("反面对照：入场柔光改回按 120ms 定时器藏起来、出现时主线程又被占住 200ms 时，它晚 200ms 才起步、"
               "几毫秒后就被藏起来（屏上没有落过），其余照常，只有入场柔光这一项不过",
               r["info"]["settleStalled"] is not None and enter - 50 <= r["info"]["settleStalled"] <= enter + 300
               and (anim.get("late") or 0) >= 150 and end is not None and end - (anim.get("startedAt") or 0) <= 40
               and r["handoff_ok"] and r["played_once"] and r["opaque_ok"]
               and all(r["post"][k] for k in POST_KEYS if k != "settle") and not r["post"]["settle"],
               settleStalled=r["info"]["settleStalled"], settleAnims=r["post"]["settleAnims"],
               settleShown=r["post"]["settleShown"], **late_play_fields(r))
    # 入场柔光淡到一半被掐掉（改成 85ms 的定时器藏）：活过了峰值、没走完就被藏——只有「显示到淡完」这一条拦得住
    r = late_play_run(settle_cut_js, 260)
    anim, end = settle_shape(r)
    report.add("反面对照：入场柔光淡到一半就被掐掉（改成 85ms 的定时器藏起来）时，它活过了峰值、没走完就被藏，"
               "其余照常，只有「显示到淡完」这一条拦得住",
               all(r["post"][k] for k in POST_KEYS if k != "settle") and not r["post"]["settle"]
               and r["stalled"] and r["handoff_ok"] and r["played_once"] and r["opaque_ok"]
               and end is not None and r["post"]["settlePeak"] is not None and end >= r["post"]["settlePeak"]
               and end < r["post"]["settleEnd"] - 20,
               settleAnims=r["post"]["settleAnims"], settleShown=r["post"]["settleShown"],
               settlePeak=r["post"]["settlePeak"], settleEnd=r["post"]["settleEnd"], **late_play_fields(r))
    # 后段记录自己的两条反面对照：欢迎语的文字晚 9 秒才显影、欢迎语容器不淡入——都只有欢迎语这一项不过
    no_welcome_js = replace_required(
        js_source, "playPost(welcome, [{ opacity: 0 }, { opacity: 1 }], { duration: 220, delay: rel(welcomeAt) });", "void 0;",
        "欢迎语不淡入")
    r = late_play_run(no_welcome_js, 260)
    report.add("反面对照：欢迎语容器不淡入时，后段的记录里只有欢迎语这一项不过",
               r["stalled"] and r["handoff_ok"] and r["post"]["workbench"] and r["post"]["bridge"] and r["post"]["settle"]
               and not r["post"]["welcome"], **late_play_fields(r))
    late_chars_js = replace_required(
        js_source, '], { duration: CHAR_DURATION, delay: rel(delay), easing: "cubic-bezier(.2,.7,.2,1)" });',
        '], { duration: CHAR_DURATION, delay: rel(delay + 9000), easing: "cubic-bezier(.2,.7,.2,1)" });', "欢迎语的文字晚 9 秒才显影")
    r = late_play_run(late_chars_js, 260)
    report.add("反面对照：欢迎语的 15 个字晚 9 秒才显影时，后段的记录里只有欢迎语这一项不过"
               "（终态会把它们一次性摆到位，只记最高不透明度会被冒充）",
               r["stalled"] and r["handoff_ok"] and r["post"]["workbench"] and r["post"]["bridge"] and r["post"]["settle"]
               and not r["post"]["welcome"], **late_play_fields(r))
    # 柔光的判定要的是「恰好一条、走完了的」：建立后立刻取消、时长为 0、被推迟 9 秒、交棒柔光建了又取消、建了两次
    # ——都只有柔光那一项不过
    settle_cancel_js = replace_required(js_source, "settleGlowAnim.onfinish = () => { if (currentRun(id)) settle.hidden = true; };",
                                        "settleGlowAnim.cancel(); " + "settleGlowAnim.onfinish = () => { if (currentRun(id)) settle.hidden = true; };", "入场柔光建立后立刻取消")
    settle_zero_js = replace_required(js_source, '{ duration: 120, easing: "ease-out" });',
                                      '{ duration: 0, easing: "ease-out" });', "入场柔光时长为 0")
    settle_late_js = replace_required(js_source, '{ duration: 120, easing: "ease-out" });',
                                      '{ duration: 120, easing: "ease-out", delay: 9000 });', "入场柔光推迟 9 秒")
    # 在 onfinish 挂上之后再取消：改 play() 那一行的结尾会把返回值变成 undefined，commitHandoff 在排「拉远之后」
    # 之前就抛异常，后移跟着丢——那是补丁自己造出来的另一处毛病，不是这条对照要验的
    bridge_cancel_js = replace_required(js_source, '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" });',
                                        '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" }); bridgeHandoffAnim.cancel();',
                                        "交棒柔光建立后立刻取消")
    bridge_twice_js = replace_required(
        js_source, '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" });',
        '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" });\n'
        '    play(bridge, [{ opacity: 0 }, { opacity: 0.5, offset: 0.25 }, { opacity: 0 }], { duration: BRIDGE, delay: 0 });',
        "交棒柔光建两次")
    for label, js, bad in (
            ("入场柔光建立后立刻被取消（没有走完就不算落过，只看建立记录会把它当成闪过）", settle_cancel_js, "settle"),
            ("入场柔光的时长是 0（建立过、也走完了，屏上却没有落过）", settle_zero_js, "settle"),
            ("入场柔光被推迟 9 秒（建立的时刻对，真正起效的时刻不对）", settle_late_js, "settle"),
            ("交棒柔光建立后立刻被取消（建立过、没走完，屏上不该算它闪过）", bridge_cancel_js, "bridge"),
            ("交棒柔光建了两次（只要求有一条的话会漏）", bridge_twice_js, "bridge")):
        r = late_play_run(js, 260)
        report.add(f"反面对照：{label}，后段的记录里只有{POST_KEYS_NAME[bad]}这一项不过",
                   r["stalled"] and r["handoff_ok"] and r["played_once"] and r["opaque_ok"]
                   and all(r["post"][k] for k in POST_KEYS if k != bad) and not r["post"][bad],
                   **late_play_fields(r))
    # 柔光「画得出来、盖在对的地方、活过了峰值、失败路径上元素不再显示」这几条判据的反面对照
    settle_hide_js = replace_required(js_source, '{ duration: 120, easing: "ease-out" });',
                                      '{ duration: 120, easing: "ease-out" }); settle.hidden = true;', "入场柔光建立后立刻藏起来")
    # 样式补丁是整份样式追加一条：只给一条规则等于把整份样式换掉，布局全乱
    settle_display_css = (ROOT / "startup.css").read_text(encoding="utf-8") + "\n#startupSettle { display: none !important; }\n"
    settle_moved_js = replace_required(js_source, "l: wb.left - 18, t: wb.top - 18,",
                                       "l: wb.left + 282, t: wb.top - 18,", "入场柔光放错位置")
    bridge_early_hide_js = replace_required(
        js_source, '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" });',
        '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" }); setTimeout(() => { bridge.hidden = true; }, 10);',
        "交棒柔光没活到峰值就被藏起来")
    fail_glow_js = replace_required(
        js_source, "    cancelBridge();\n    // 拉远卡还没显示就失败：人像卡退回清晰，后面照旧。",
        "    cancelBridge();\n    scheduleHandoffBridge();\n    // 拉远卡还没显示就失败：人像卡退回清晰，后面照旧。",
        "失败处理里排了一次交棒柔光")
    # 交棒柔光的位置写不进去（DOMRect 没有 l / t / r / b）：元素留在上一次（换镜）的位置，动画对象一切正常
    glow_misplaced_js = replace_required(js_source, "placeGlow(bridge, { l: r.left, t: r.top, r: r.right, b: r.bottom });",
                                         "placeGlow(bridge, figure.getBoundingClientRect());", "交棒柔光的位置写不进去")
    slow_glow_js = replace_required(
        replace_required(js_source, "const BRIDGE = 200;", "const BRIDGE = 250;", "交棒柔光拉长到 250ms"),
        '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" });',
        '], { duration: BRIDGE, delay: 0, easing: "ease-in-out" }); setTimeout(() => { bridge.hidden = true; }, 55);',
        "交棒柔光在到峰值之前被藏起来")
    for label, js, bad, css in (
            ("入场柔光建立后立刻被藏起来（动画照样走完，屏上没有它）", settle_hide_js, "settle", None),
            ("入场柔光向右放错 300px（画得出来、也走完了，但没盖在工作台上）", settle_moved_js, "settle", None),
            ("入场柔光的元素是 display:none（动画对象一切正常，屏上没有它）", None, "settle", settle_display_css),
            ("交棒柔光显示 10ms 就被藏起来（没活到峰值）", bridge_early_hide_js, "bridge", None),
            ("交棒柔光没盖在常驻角色上、留在换镜时的位置（画得出来、也走完了，位置不对）", glow_misplaced_js, "bridge",
             None),
            ("交棒柔光拉长到 250ms（峰值在第 62.5ms）、第 55ms 就被藏起来（按标称的 50ms 算会放过）", slow_glow_js, "bridge",
             None)):
        r = late_play_run(js, 260, css=css)
        report.add(f"反面对照：{label}，后段的记录里只有{POST_KEYS_NAME[bad]}这一项不过",
                   r["stalled"] and r["handoff_ok"] and r["played_once"] and r["opaque_ok"]
                   and all(r["post"][k] for k in POST_KEYS if k != bad) and not r["post"][bad], **late_play_fields(r))
    # 换镜柔光盖满整张人像卡（右下角的生成水印那一角也在它的框里）：画得出来、也走完了，位置不对
    cross_full_js = replace_required(
        js_source, "return { l: r.left, t: r.top, r: r.left + r.width * 0.82, b: r.top + r.height * 0.82 };",
        "return { l: r.left, t: r.top, r: r.right, b: r.bottom };", "换镜柔光盖满人像卡")
    r = late_play_run(cross_full_js, 260)
    report.add("反面对照：换镜柔光盖满整张人像卡（右下角的生成水印那一角也在它的框里）时，它画得出来、也走完了，"
               "其余照常，只有柔光的位置判断拦得住",
               r["stalled"] and r["handoff_ok"] and r["played_once"] and r["opaque_ok"]
               and all(r["post"][k] for k in POST_KEYS if k != "bridge") and not r["post"]["bridge"], **late_play_fields(r))
    r = late_play_run(fail_glow_js, 520)
    report.add("反面对照：失败处理里排了一次交棒柔光（失败路径上本不该闪），后段的记录里只有交棒柔光这一项不过",
               r["stalled"] and r["played_once"] and r["fallback"] and r["info"]["shift"] == 0
               and abs(r["info"]["end"] - r["info"]["plannedEnd"]) <= 150
               and all(r["post"][k] for k in POST_KEYS if k != "bridge") and not r["post"]["bridge"], **late_play_fields(r))
    no_dissolve_js = replace_required(js_source, "const dissolve = leave(400);",
                                      "const dissolve = leave(400); pull.hidden = true;", "失败时不溶接、直接藏起拉远卡")
    r = late_play_run(no_dissolve_js, 520)
    report.add("反面对照：判失败时不溶接、直接把拉远卡藏起来（画面从拉远末帧硬切成常驻角色），其余照常，"
               "只有「溶接退场」的断言拦得住",
               r["stalled"] and r["played_once"] and r["failed"] and not r["dissolve"]["ok"] and r["info"]["shift"] == 0
               and abs(r["info"]["end"] - r["info"]["plannedEnd"]) <= 150
               and all(r["post"][k] for k in POST_KEYS), **late_play_fields(r))
    early_glow_js = replace_required(
        js_source, "    resetIdle();\n    pullFadeAnim = play(pull, [{ opacity: 0 }, { opacity: 1 }], {",
        "    at(T.pullOut[0] - 500, scheduleHandoffBridge);\n    resetIdle();\n"
        "    pullFadeAnim = play(pull, [{ opacity: 0 }, { opacity: 1 }], {", "计划交棒前 500ms 闪一次交棒柔光")
    r = late_play_run(early_glow_js, 520)
    report.add("反面对照：失败路径上、计划交棒前 500ms 闪了一次交棒柔光（在计划交棒前 100ms 之前就结束了），其余照常，"
               "只有「不闪」这一项不过",
               r["stalled"] and r["played_once"] and r["fallback"] and r["info"]["shift"] == 0
               and abs(r["info"]["end"] - r["info"]["plannedEnd"]) <= 150
               and all(r["post"][k] for k in POST_KEYS if k != "bridge") and not r["post"]["bridge"], **late_play_fields(r))
    r = late_play_run(long_fuse_js, 520)
    report.add("反面对照：交棒的保险丝不触发时，晚播 520ms 的拉远不会被判失败（等到播完才交棒），"
               "「按拉远失败处理」的断言必须失败",
               r["stalled"] and r["played_once"] and r["handoff_ok"] and r["lateness"] >= 450 and not r["fallback"],
               **late_play_fields(r))
    glow_pixel_sentinel(browser, url, watch, report)


# 动画一建立就置位的锁存。柔光只显示一百多毫秒，等「元素没被隐藏」这种瞬态条件，长帧跨过整个显示窗口就会一直等到超时；
# 这里同时记下建立那一刻它画不画得出来（没带 hidden、不是 display:none / visibility:hidden、有尺寸）。
GLOW_LATCH = """([id, peak]) => {
  // 记下页面用 setTimeout 排的定时器（只记函数回调的，页面里的定时器都是；只记不拦），页面定住时由 GLOW_FREEZE 一并清掉：
  // 定住之前排下的阶梯点亮、启动收尾
  // 照常触发的话，截图期间画面自己还在变，差分里会混进不是柔光的变化
  const origSet = window.setTimeout, origClear = window.clearTimeout, pending = new Map();
  window.setTimeout = function (fn, ms, ...rest) {
    if (typeof fn !== 'function') return origSet.call(window, fn, ms, ...rest);
    const id = origSet.call(window, (...args) => { pending.delete(id); fn.apply(window, args); }, ms, ...rest);
    pending.set(id, true);
    return id;
  };
  window.clearTimeout = function (id) { pending.delete(id); return origClear.call(window, id); };
  window.__cancelPendingTimers = () => { pending.forEach((_, id) => origClear.call(window, id)); pending.clear(); };
  const animate = Element.prototype.animate;
  window.__glowLatch = null;
  Element.prototype.animate = function (keyframes, options) {
    const anim = animate.call(this, keyframes, options);
    // 同一个元素上先后建过多条柔光动画时（换镜和交棒都在 #startupBridge 上），认峰值对得上的那一条
    if (this.id === id && !window.__glowLatch && Array.isArray(keyframes)
        && keyframes.some((k) => Number(k.opacity) === peak)) {
      const cs = getComputedStyle(this), box = this.getBoundingClientRect();
      window.__glowLatch = { anim, shown: !this.hidden && cs.display !== 'none' && cs.visibility !== 'hidden'
        && box.width > 0 && box.height > 0 };
    }
    return anim;
  };
}"""

# 把页面定住、把一条柔光拨到峰值（对计算样式的不透明度三分搜索出峰值的时刻，见函数内注释）、把元素显示出来：之后不再排定时器和帧回调，
# 定住之前排下、还没触发的定时器一并清掉，动画和视频全停——截图期间画面不变，差分就是柔光。
GLOW_FREEZE = """(args) => {
  window.setTimeout = () => 0;
  window.requestAnimationFrame = () => 0;
  if (window.__cancelPendingTimers) window.__cancelPendingTimers();
  document.getAnimations().forEach((a) => a.pause());
  document.querySelectorAll('video').forEach((v) => v.pause());
  const el = document.getElementById(args.id);
  const atPeak = (k) => Number(k.opacity) === args.peak;
  const anim = (window.__glowLatch && window.__glowLatch.anim)
    || el.getAnimations().find((a) => a.effect.getKeyframes().some(atPeak));
  if (!anim) return null;
  const frame = anim.effect.getKeyframes().find(atPeak);
  if (!frame) return null;
  const timing = anim.effect.getTiming();
  el.hidden = false;
  // 峰值在哪一刻：缓动写在时序层上、作用于整段进度，关键帧的 offset 是缓动之后的位置，按时长 × offset 拨过去，
  // 不透明度只剩峰值的零头。不透明度随时间先升后降，在整段时长上三分搜索，读浏览器自己算出来的不透明度
  const at = (ms) => { anim.currentTime = ms; return Number(getComputedStyle(el).opacity); };
  let lo = 0, hi = Number(timing.delay || 0) + Number(timing.duration);
  for (let i = 0; i < 60 && hi - lo > 0.25; i++) {
    const m1 = lo + (hi - lo) / 3, m2 = hi - (hi - lo) / 3;
    if (at(m1) < at(m2)) lo = m1; else hi = m2;
  }
  anim.currentTime = (lo + hi) / 2;
  const scrub = { peakMs: (lo + hi) / 2, opacity: at((lo + hi) / 2) };
  const box = (node) => { if (!node) return null; const r = node.getBoundingClientRect();
    return { l: r.left, t: r.top, r: r.right, b: r.bottom, w: r.width, h: r.height }; };
  return { shownAtCreation: window.__glowLatch ? window.__glowLatch.shown : null, duration: timing.duration, scrub,
           currentTime: anim.currentTime, rect: box(el),
           figure: box(document.getElementById('figure')), workbench: box(document.getElementById('workbench')),
           face: box(document.getElementById('startupFace')) };
}"""


def glow_peak_shots(browser, url, watch, element_id, peak, tag, js=None, css=None):
    """等这条柔光一建立（锁存置位，不靠「元素正显示着」这种瞬态条件），把页面定住、把它拨到峰值、把元素显示出来，
    截「柔光在峰值」和「柔光关掉」两张图；两次截图之间页面不会变，差分就是柔光在屏上的落点和亮度。页面定住之后启动走不下去，
    这一页用完就关。截图和差分存到 panel/work/pixels/ 下（tag-peak.png、tag-plain.png、tag-compare.png）。"""
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(viewport={"width": VIEWPORT[0], "height": VIEWPORT[1]}, device_scale_factor=1)
    page = watch.watch(context.new_page())
    page.add_init_script(f"({GLOW_LATCH})({json.dumps([element_id, peak])})")
    if js is not None:
        page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=js))
    if css is not None:
        page.route("**/startup.css", lambda route: route.fulfill(status=200, content_type="text/css", body=css))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => Boolean(window.__glowLatch)", timeout=25000, polling="raf")
        info = page.evaluate(GLOW_FREEZE, {"id": element_id, "peak": peak})
        if not info:
            return None
        # 页面定住之前已经排下的定时器拦不住（有的会把元素藏起来）：等它们触发过之后再确认元素显示着，
        # 动画停在峰值上，屏上就是它在峰值时的样子
        time.sleep(0.4)
        page.evaluate("(id) => { document.getElementById(id).hidden = false; }", element_id)
        time.sleep(0.2)
        peak_img = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
        page.evaluate("(id) => { document.getElementById(id).style.setProperty('opacity', '0', 'important'); }", element_id)
        time.sleep(0.4)
        plain_img = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
        info["errors"] = list(watch.all)
    finally:
        context.close()
        watch.clear()
    a, b = np.asarray(peak_img, dtype=np.int16), np.asarray(plain_img, dtype=np.int16)
    peak_img.save(EVIDENCE / f"{tag}-peak.png")
    plain_img.save(EVIDENCE / f"{tag}-plain.png")
    compare = Image.new("RGB", (a.shape[1] * 2 + 8, a.shape[0]), (0, 0, 0))
    compare.paste(peak_img, (0, 0))
    compare.paste(Image.fromarray(np.clip((a - b) * 4, 0, 255).astype(np.uint8)), (a.shape[1] + 8, 0))
    compare.save(EVIDENCE / f"{tag}-compare.png")
    return {"info": info, "lit": (a - b).max(axis=2) > 3, "maxDiff": int((a - b).max()), "absdiff": np.abs(a - b).max(axis=2)}


def glow_lit(shots, zone_key, quiet_key, quiet_box=None):
    """柔光峰值的像素判读：zone_key 是它该照亮的区域（info 里的矩形），quiet_key 是不能被它碰到的区域
    （quiet_box 给了就用它当这块区域，默认取 info[quiet_key]）。
    返回照亮（两张图差 > 3）的像素有多少落在该照亮的区域里、占那块区域的比例、有多少落在柔光自己的矩形之外、
    该照亮区域之外那块区域最大的变化。"""
    info, lit = shots["info"], shots["lit"]
    h, w = lit.shape

    def px(r):
        return int(max(0, r["l"])), int(max(0, r["t"])), int(min(w, np.ceil(r["r"]))), int(min(h, np.ceil(r["b"])))

    zx0, zy0, zx1, zy1 = px(info[zone_key])
    gx0, gy0, gx1, gy1 = px(info["rect"])
    qx0, qy0, qx1, qy1 = px(quiet_box or info[quiet_key])
    zone_lit = int(lit[zy0:zy1, zx0:zx1].sum())
    return {"litInZone": zone_lit, "zoneCover": round(zone_lit / max(1, (zx1 - zx0) * (zy1 - zy0)), 4),
            "litOutsideGlow": int(lit.sum()) - int(lit[gy0:gy1, gx0:gx1].sum()),
            "quietMaxChange": int(shots["absdiff"][qy0:qy1, qx0:qx1].max()) if qx1 > qx0 and qy1 > qy0 else 0,
            "maxDiff": shots["maxDiff"]}


def glow_pixel_sentinel(browser, url, watch, report):
    """柔光的像素哨兵：各跑一遍，把柔光拨到峰值、页面定住，拿「柔光在峰值」和「柔光关掉」的差分看它照亮了哪里——
    交棒柔光要照亮常驻角色、水印所在的右下角不能变；入场柔光要照亮工作台、不能碰到常驻角色；换镜柔光要照亮人像卡里的脸、
    卡片右下角（生成水印那一角）不能变。逐帧采样在长帧下会漏，「真的画出来了」由这里证明，其余晚播用例只按同步记录判。
    各配一条反面对照，对照不过的原因要对得上它声称的那一条：交棒柔光留在换镜位置 → 常驻角色没被照亮；入场柔光挪到
    常驻角色上 → 禁照的那一块变了（工作台靠右仍会照到一小条，只看它判不下）；换镜柔光的元素被样式裁到什么都画不出来 →
    人像卡没有被照亮。"""
    js_source = (ROOT / "startup.js").read_text(encoding="utf-8")
    # 换镜柔光的元素被样式裁到什么都画不出来（不透明度照样到峰值、动画对象一切正常、也走完了）：人像卡没有被照亮
    glow_invisible_css = (ROOT / "startup.css").read_text(encoding="utf-8") + "\n#startupBridge { clip-path: inset(100%); }\n"

    def run(js, element_id, peak, tag, zone, quiet, css=None):
        shots = glow_peak_shots(browser, url, watch, element_id, peak, tag, js=js, css=css)
        if not shots:
            return {"found": False}
        quiet_box = shots["info"][quiet]
        if zone == "face":
            # 生成水印在人像卡右下角（x 68%–100%、y 90%–100%）
            f = shots["info"]["face"]
            quiet_box = {"l": f["l"] + f["w"] * 0.68, "t": f["t"] + f["h"] * 0.9, "r": f["r"], "b": f["b"]}
        if zone == "figure":
            # 水印在画面右下角（x 70%–95%、y 94%–97.5%，这里再放宽一点）
            f = shots["info"]["figure"]
            quiet_box = {"l": f["l"] + f["w"] * 0.68, "t": f["t"] + f["h"] * 0.93, "r": f["l"] + f["w"] * 0.97,
                         "b": f["t"] + f["h"] * 0.985}
        # 禁照的那一块只交给 glow_lit，不写回 info：quiet 多数时候就是 workbench，写回去会把工作台真正的矩形冲掉
        # （报告里的 workbench 字段要是工作台的矩形）
        return {"found": True, **glow_lit(shots, zone, quiet, quiet_box=quiet_box), "info": shots["info"]}

    handoff_misplaced = replace_required(
        js_source, "placeGlow(bridge, { l: r.left, t: r.top, r: r.right, b: r.bottom });",
        "placeGlow(bridge, figure.getBoundingClientRect());", "交棒柔光的位置写不进去")
    settle_misplaced = replace_required(
        js_source,
        "l: wb.left - 18, t: wb.top - 18, r: wb.right + 18,",
        "l: wb.left + 682, t: wb.top - 18, r: wb.right + 718,", "入场柔光整个挪到常驻角色上")
    for label, js, element_id, peak, tag, broken, css in (
            ("交棒柔光在峰值时照亮的是常驻角色，水印所在的右下角亮度不变", None, "startupBridge", 0.5,
             "glow-handoff", False, None),
            ("反面对照：交棒柔光留在换镜位置时，像素哨兵看到常驻角色几乎没有被照亮", handoff_misplaced, "startupBridge", 0.5,
             "glow-handoff-misplaced", True, None),
            ("入场柔光在峰值时照亮的是工作台，没有碰到常驻角色", None, "startupSettle", 0.42, "glow-settle", False, None),
            ("反面对照：入场柔光放到常驻角色上时，像素哨兵看到常驻角色那一块被照亮（它不该碰的地方变了），"
             "只有「不碰常驻角色」这一条拦得住", settle_misplaced, "startupSettle", 0.42, "glow-settle-misplaced", True, None),
            ("换镜柔光在峰值时照亮的是人像卡（它的框是人像卡的左上 82%），卡片右下角（生成水印那一角）亮度不变", None, "startupBridge", 0.32,
             "glow-cross", False, None),
            ("反面对照：换镜柔光的元素被样式裁到什么都画不出来时（动画对象一切正常、也走完了、不透明度照样到峰值），"
             "像素哨兵看到人像卡没有被照亮，只有「照亮了人像卡」这一条拦得住", None, "startupBridge", 0.32, "glow-cross-invisible", True, glow_invisible_css)):
        if element_id == "startupBridge":
            zone, quiet = ("face", "workbench") if peak == 0.32 else ("figure", "workbench")
        else:
            zone, quiet = "workbench", "figure"
        r = run(js, element_id, peak, tag, zone, quiet, css)
        # 画得出来以建立那一刻为准（锁存里记的）；定住时元素藏没藏过不要紧，截图前会把它显示回来、动画拨到峰值
        # 拨到的不透明度必须就是峰值：拨错了位置（没算缓动）量出来的亮度不作数
        clean = (r["found"] and r["info"]["shownAtCreation"] is True and not r["info"]["errors"]
                 and abs(r["info"]["scrub"]["opacity"] - peak) <= 0.01)
        lights = clean and r["zoneCover"] >= 0.05 and r["litOutsideGlow"] <= 0.01 * max(1, r["litInZone"]) \
            and r["quietMaxChange"] <= 2
        if broken:
            # 先要求其余条件正常（找到了动画、建立那一刻画得出来、没有报错、照亮的像素没有落到柔光自己的矩形之外，
            # 该保护的那一块没被碰 / 该照亮的那一块仍被照亮），再看它声称的那一项不过
            outside_ok = r["litOutsideGlow"] <= 0.01 * max(1, r["litInZone"])
            reason = r["zoneCover"] < 0.05 if zone in ("figure", "face") else r["quietMaxChange"] > 10
            others = r["quietMaxChange"] <= 2 if zone in ("figure", "face") else r["zoneCover"] >= 0.05
            ok = clean and outside_ok and others and (not lights) and reason
        else:
            ok = lights
        report.add(f"startup {label}", ok, **{k: v for k, v in r.items() if k != "info"},
                   rect=r["info"]["rect"] if r["found"] else None, figure=r["info"]["figure"] if r["found"] else None,
                   workbench=r["info"]["workbench"] if r["found"] else None,
                   shownAtCreation=r["info"]["shownAtCreation"] if r["found"] else None,
                   scrub=r["info"]["scrub"] if r["found"] else None)


def startup_negative_controls(browser, url, watch, report):
    """每条新断言做一次反面对照：只在内存里给脚本/样式/元数据打补丁，不改源文件。"""
    js_source = (ROOT / "startup.js").read_text(encoding="utf-8")
    css_source = (ROOT / "startup.css").read_text(encoding="utf-8")
    panel_source = (ROOT / "panel.js").read_text(encoding="utf-8")

    def patched_page(*, js=None, css=None, meta=None, reduced=False):
        context = browser.new_context(viewport={"width": 1440, "height": 900},
                                      reduced_motion="reduce" if reduced else "no-preference")
        page = watch.watch(context.new_page())
        if js is not None:
            page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=js))
        if css is not None:
            page.route("**/startup.css", lambda route: route.fulfill(status=200, content_type="text/css", body=css))
        if meta is not None:
            page.route("**/assets/wake.meta.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=meta))
        return context, page

    # 1) 锚点：把元数据换回旧值，独立实测断言必须失败
    old_meta = 'window.stepFaceMeta = {"name":"wake","frame":{"w":960,"h":960,"fps":12,"frames":30},"figure":{"x0":0,"y0":0,"x1":960,"y1":960},"feet":{"x":0.5,"y":0.988},"face":{"x":0.41,"y":0.53,"eyeChin":0.27}};'
    context, page = patched_page(meta=old_meta)
    try:
        page.goto(url + "?startup=0", wait_until="load")
        bad = not face_matches(page.evaluate(STARTUP_PROBE))
        report.add("反面对照：wake 锚点写错会被独立断言拦下", bad,
                   actual=page.evaluate("window.stepFaceMeta.face"))
    finally:
        context.close(); watch.clear()

    # 2) 视频显隐：故意让静态闭眼图一直盖在视频上，像素断言必须失败
    covered_js = replace_required(
        js_source, "faceClosed.hidden = true;\n    faceOpen.hidden = true;",
        "faceClosed.hidden = false;\n    faceOpen.hidden = true;", "静态图盖住 wake")
    context, page = patched_page(js=covered_js)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3000", timeout=10000)
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        info = page.evaluate(STARTUP_PROBE)
        path = SHOTS / "negative-face-covered.png"
        page.screenshot(path=str(path))
        diffs = face_pixel_diffs(page, info, path)
        report.add("反面对照：静态图盖住 wake 会被像素断言拦下",
                   not (diffs["closed"] > 8 and diffs["best"] < 8 and diffs["bestFrame"] in {str(i) for i in range(42, 47)}),
                   diffs=diffs)
    finally:
        context.close(); watch.clear()

    # 3) 保险丝：只去掉 2.3s 未起播检查，保留逐帧停帧入口的未就绪保护。
    no_fuse_js = replace_required(js_source, """      // 请求挂住、加载慢且没有 error 时，不能一直静态闭眼到拉远。
      at(T.eyesOpen[0], () => {
        if (hasWake && faceVideo.currentTime < 0.05) showStills();
      });
""", "", "wake 请求挂起保险丝")
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=no_fuse_js))
    pending = []
    page.route("**/assets/wake.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3000", timeout=10000)
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：去掉保险丝会被请求挂起用例拦下",
                   not (info["faceVideo"]["hidden"] and float(info["faceOpen"]) >= 0.99),
                   faceVideo=info["faceVideo"], faceOpen=info["faceOpen"])
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 3b) showStills 幂等：去掉 hasWake 守卫，迟到 error 会重新创建静态脸淡入。
    non_idempotent_js = replace_required(
        js_source,
        "  function showStills() {\n    if (!running || !hasWake) return;",
        "  function showStills() {\n    if (!running) return;",
        "showStills 幂等守卫回退")
    late_wake = run_late_wake_error_after_still(browser, url, watch, non_idempotent_js)
    report.add("反面对照：showStills 去掉幂等守卫会被静态脸重复淡入断言拦下",
               not late_wake_error_after_still_ok(late_wake), before=late_wake["before"], after=late_wake["after"])

    # 4) 交棒：把交棒拉长到 520ms，两层同显窗口必须超过 220ms
    slow_js = replace_required(js_source, "const HANDOFF = 160;", "const HANDOFF = 520;", "交棒拖长")
    context, page = patched_page(js=slow_js)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=12000)
        page.evaluate("""() => {
          window.__neg = { samples: [], done: false };
          const tick = () => {
            const p = document.querySelector('#startupPull'), f = document.querySelector('#figure');
            window.__neg.samples.push({ t: performance.now() - window.stepStartup.startedAt,
              p: Number(getComputedStyle(p).opacity), f: Number(getComputedStyle(f).opacity) });
            if (p.hidden && Number(getComputedStyle(f).opacity) > .99) { window.__neg.done = true; return; }
            requestAnimationFrame(tick);
          }; requestAnimationFrame(tick);
        }""")
        page.wait_for_function("() => window.__neg.done", timeout=5000)
        samples = page.evaluate("window.__neg.samples")
        vis = [x for x in samples if x["p"] > .2 and x["f"] > .2]
        overlap = vis[-1]["t"] - vis[0]["t"] if vis else 0
        report.add("反面对照：交棒拖长会被 ≤220ms 断言拦下", overlap > 220, overlapMs=round(overlap, 1))
    finally:
        context.close(); watch.clear()

    # 3) 蒙版：把右缘改成硬边，静态与移动态剖面都必须失败
    hard_css = replace_required(css_source, "linear-gradient(to right, #000 88%, transparent)",
                                "linear-gradient(to right, #000 99.9%, transparent)", "蒙版右缘硬边")
    context, page = patched_page(css=hard_css)
    try:
        page.goto(url + "?startup=0", wait_until="load")
        page.evaluate("""() => {
          const back = document.createElement('div'); back.style.cssText = 'position:fixed;inset:0;background:#000;z-index:9;';
          const style = document.createElement('style'); style.textContent = '.startup__pull-frame::before{background:#fff!important;opacity:1!important}.startup__pull video{visibility:hidden}';
          const pull = document.getElementById('startupPull');
          Object.assign(pull.style, { left: '0px', top: '0px', width: '400px', height: '600px', transform: 'none', opacity: '1' });
          document.getElementById('startup').hidden = false; pull.hidden = false;
          document.head.append(style); document.body.append(back);
        }""")
        page.wait_for_timeout(100)
        path = SHOTS / "negative-mask-hard.png"
        page.screenshot(path=str(path), clip={"x": 0, "y": 0, "width": 400, "height": 600})
        image = Image.open(path).convert("L"); px = image.load()
        vals = [px[min(image.width - 1, int(f * image.width)), image.height // 2] for f in (.88, .94, .97, .999)]
        report.add("反面对照：右缘硬边会被羽化剖面拦下", not (vals[0] >= 245 and 90 <= vals[1] <= 170), right=vals)
    finally:
        context.close(); watch.clear()

    # 4) 欢迎语：去掉错峰后，实际动画 delay 集合必须不再满足 55/42/260ms 规则。
    flat_js = replace_required(js_source, "const CHAR_STAGGER = 55;", "const CHAR_STAGGER = 0;", "欢迎语品牌错峰")
    flat_js = replace_required(flat_js, "const LINE_STAGGER = 42;", "const LINE_STAGGER = 0;", "欢迎语副标题错峰")
    flat_js = replace_required(flat_js, "const LINE_DELAY = 260;", "const LINE_DELAY = 0;", "欢迎语副标题延迟")
    context, page = patched_page(js=flat_js)
    try:
        page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
        page.goto(url, wait_until="load")
        delays = welcome_char_delays(page)
        report.add("反面对照：欢迎语不错峰会被实际动画 delay 集合拦下",
                   not welcome_stagger_ok(delays), delays=delays)
    finally:
        context.close(); watch.clear()

    # 品牌字：在内存里退回父元素裁切，逐字亮像素断言必须失败。
    legacy_css = sub_required(css_source, r"/\* 渐变必须.*?\.welcome__brand \.welcome__char \{.*?\}\n",
                              "", "品牌字父元素裁切", flags=re.S)
    legacy_css = replace_required(
        legacy_css, "  filter: drop-shadow(0 0 28px rgba(135, 212, 255, 0.35));",
        "  background: linear-gradient(120deg, #eef7ff 0%, rgb(var(--ice)) 46%, rgb(var(--violet)) 100%);\n"
        "  -webkit-background-clip: text;\n  background-clip: text;\n  color: transparent;\n"
        "  filter: drop-shadow(0 0 28px rgba(135, 212, 255, 0.35));", "品牌字旧样式")
    context, page = patched_page(css=legacy_css)
    try:
        page.goto(url, wait_until="load")
        t = page.evaluate("window.stepStartup.T")
        page.wait_for_function("(x) => performance.now() - window.stepStartup.startedAt >= x",
                               arg=t["welcomeRevealEnd"] + 250, timeout=15000)
        path = EVIDENCE / "welcome-negative-legacy.png"
        page.screenshot(path=str(path))
        pixels = welcome_glyph_pixels(page, path)
        report.add("反面对照：品牌字退回父元素裁切会被逐字像素断言拦下",
                   not welcome_pixels_ok(pixels), counts=pixels["counts"], shot=str(path))
    finally:
        context.close(); watch.clear()

    # 眨眼：去掉暂停后的继续播，淡入过 0.5 时仍停在睁眼帧，闭眼窗断言必须失败。
    no_resume_js = replace_required(js_source, "    at(Math.max(0, resumeAt - elapsed()), resumeWake);\n",
                                    "    void resumeAt;\n", "停帧后继续播")
    context, page = patched_page(js=no_resume_js)
    try:
        page.add_init_script(f"({PULL_FADE_RECORDER})()")
        page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
        page.goto(url, wait_until="load")
        crossing = pull_fade_crossing(page, timeout=8000)
        report.add("反面对照：去掉暂停后继续播会被闭眼帧断言拦下",
                   crossing is not None and not blink_window_ok(crossing), crossing=crossing)
    finally:
        context.close(); watch.clear()

    # 换镜起手锚点：横向/纵向各故意挪 0.02（约 10px），独立嘴部像素断言必须失败。
    for axis, label in (("x", "横向"), ("y", "纵向")):
        shifted = replace_required(
            js_source,
            "    const src = hasWake ? WAKE_FACE : STILL_FACE;\n    const fx = r.left + src.x * r.width;",
            f"    const src = hasWake ? {{ x: WAKE_FACE.x {'+ 0.02' if axis == 'x' else ''}, y: WAKE_FACE.y {'+ 0.02' if axis == 'y' else ''}, eyeChin: WAKE_FACE.eyeChin }} : STILL_FACE;\n    const fx = r.left + src.x * r.width;",
            f"拉远起手锚点{label}偏移")
        context, page = patched_page(js=shifted)
        try:
            page.add_init_script(f"({PULL_FADE_RECORDER})()")
            page.goto(url, wait_until="load")
            crossing = pull_fade_crossing(page, timeout=8000)
            alignment = capture_wake_pull_alignment(page, crossing)
            report.add(f"反面对照：拉远起手锚点{label}挪 0.02 会被嘴部尺度/平移对位拦下",
                       alignment is not None and not alignment_ok(alignment),
                       alignment=alignment, toleranceCss=6, scaleTolerance=.02)
        finally:
            context.close(); watch.clear()

    # 换镜起手尺度：把拉远卡起手放大 1.05 倍，尺度 NCC 必须失败。
    scaled = replace_required(
        js_source, "    const k = Math.min(alignedK, maxK);",
        "    const k = Math.min(alignedK, maxK) * 1.05;", "拉远起手缩放 1.05")
    context, page = patched_page(js=scaled)
    try:
        page.add_init_script(f"({PULL_FADE_RECORDER})()")
        page.goto(url, wait_until="load")
        crossing = pull_fade_crossing(page, timeout=8000)
        alignment = capture_wake_pull_alignment(page, crossing)
        report.add("反面对照：拉远起手放大 1.05 倍会被嘴部尺度 NCC 拦下",
                   alignment is not None and not alignment_ok(alignment)
                   and abs(alignment["bestScale"] - 1) > .02,
                   alignment=alignment, toleranceCss=6, scaleTolerance=.02)
    finally:
        context.close(); watch.clear()

    # wake 停帧后失败：把幂等守卫退回 wakeHeld，三个错误时点都必须被失败语义断言拦下。
    old_failed_guard = replace_required(
        js_source,
        "if (!running || !hasWake || wakeFailedMid) return;\n    const alreadyHeld = wakeHeld;",
        "if (!running || !hasWake || wakeHeld) return;\n    const alreadyHeld = wakeHeld;",
        "wake 停帧后失败守卫回退")
    for stage, label in (("held", "继续播之前"), ("resumed", "继续播之后"), ("closed", "闭眼停住之后")):
        rec = run_wake_failure_case(browser, url, watch, stage, old_failed_guard)
        report.add(f"反面对照：wake {label}出错被 wakeHeld 守卫挡住会被失败语义断言拦下",
                   not wake_failure_case_ok(rec), stage=stage, failed=rec["failed"],
                   final=rec["final"], diffs=rec["diffs"], closedSeeks=rec["closedSeeks"])

    # 虚焦归零：关键帧里的峰值改成 0，模糊半径与梯度能量断言都必须失败。
    no_blur_js = replace_required(js_source, "return face.offsetWidth * 0.031;",
                                  "return 0;", "虚焦峰值归零")
    context, page = patched_page(js=no_blur_js)
    try:
        page.add_init_script(f"({PULL_FADE_RECORDER})()")
        page.goto(url, wait_until="load")
        crossing = pull_fade_crossing(page, timeout=8000)
        pixels = capture_wake_pull_pixels(page, crossing) if crossing else None
        blur_ok = bool(crossing) and crossing["faceBlur"] >= 10 and crossing["pullBlur"] >= 10
        ratio = pixels["gradient"]["ratio"] if pixels else 1
        report.add("反面对照：虚焦峰值归零会被模糊半径与梯度能量断言拦下",
                   crossing is not None and pixels is not None and not blur_ok and ratio > 0.6,
                   crossing=crossing, gradient=pixels["gradient"] if pixels else None)
    finally:
        context.close(); watch.clear()

    # 拉远立即起播：与正向共用采样器和谓词，不透明度超过 0.85 前 currentTime=0 的断言必须失败。
    # 到点那一行排的是带守卫的函数，补丁要绕过守卫直接起播。
    eager_js = replace_required(js_source, "at(PULL_PLAY_DELAY, playPullVideoWhenOpaque);",
                                "playPullVideo();", "拉远立即起播")
    context, page = patched_page(js=eager_js)
    try:
        page.add_init_script(f"({PULL_PLAY_DELAY_RECORDER})()")
        page.goto(url, wait_until="load")
        page.wait_for_function("() => window.__pullPlayDelay.done", timeout=10000, polling="raf")
        rec = page.evaluate("window.__pullPlayDelay")
        samples = rec["samples"]
        pull_at = page.evaluate("window.stepStartup.T.pullAt")
        first = next((x for x in samples if x["pullT"] > .001), None)
        first_call = rec["playCalls"][0] if rec["playCalls"] else None
        report.add("反面对照：拉远立即起播会被起播前 currentTime=0 与 0.85 阈值断言拦下",
                   first_call is not None and first_call["pullT"] <= .001
                   and first_call["pull"] < PULL_PLAY_THRESHOLD
                   and not pull_play_delay_ok(samples, pull_at),
                   firstPlay=first_call, firstMotion=first, samples=len(samples),
                   threshold=PULL_PLAY_THRESHOLD)
    finally:
        context.close(); watch.clear()

    # 停留推近：把终值改成 1，拉远前的 1.02 断言必须失败。
    no_push_js = replace_required(js_source, "const WAKE_PUSH_SCALE = 1.02;",
                                  "const WAKE_PUSH_SCALE = 1.0;", "停帧推近")
    context, page = patched_page(js=no_push_js)
    try:
        page.goto(url, wait_until="load")
        pull_at = page.evaluate("window.stepStartup.T.pullAt")
        page.wait_for_function("(x) => performance.now() - window.stepStartup.startedAt >= x",
                               arg=pull_at - 40, timeout=10000)
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        scale = page.evaluate(STARTUP_PROBE)["faceScale"]
        report.add("反面对照：去掉停留推近会被 1.02 断言拦下", not 1.018 <= scale <= 1.022, scale=scale)
    finally:
        context.close(); watch.clear()

    # 5) 静态停留：拉长到 4.4s，实际动画起止量出的 2.2–3.0s 断言必须失败。
    long_js = replace_required(js_source, "const WELCOME_HOLD = 2600;",
                               "const WELCOME_HOLD = 4400;", "欢迎语停留")
    context, page = patched_page(js=long_js)
    try:
        page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
        page.goto(url, wait_until="load")
        t = page.evaluate("window.stepStartup.T")
        page.wait_for_function("(x) => performance.now() - window.stepStartup.startedAt >= x", arg=t["welcomeIn"][0] + 1500, timeout=15000)
        hold_info = actual_welcome_hold(page)
        hold = hold_info["hold"] if hold_info else -1
        report.add("反面对照：欢迎语停太久会被实际动画停留断言拦下", not 2200 <= hold <= 3000, actual=hold_info)
    finally:
        context.close(); watch.clear()

    # 6) 开场：把人像卡推迟到 0.9s，0.5s 亮度断言必须失败
    late_js = replace_required(js_source, "faceIn: [60, 1200],", "faceIn: [900, 1200],", "开场主体推迟")
    context, page = patched_page(js=late_js)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 500", timeout=5000)
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：开场主体晚会 0.5s 会被亮度断言拦下", float(info["face"]) <= .25,
                   face=info["face"])
    finally:
        context.close(); watch.clear()

    # 7) 减少动态效果：同时去掉 start() 和入口的 reduced 守卫，终态断言必须失败。
    forced_js = replace_required(js_source, "    if (reduced) {\n      finalState();\n      return;\n    }\n",
                                 "", "减少动态效果 start 守卫")
    forced_js = replace_required(forced_js, 'if (reduced || params.get("startup") === "0") finalState();',
                                 'if (params.get("startup") === "0") finalState();', "减少动态效果入口守卫")
    context, page = patched_page(js=forced_js, reduced=True)
    try:
        page.goto(url, wait_until="load")
        info = page.evaluate(REDUCED_PROBE)
        report.add("反面对照：减少动态效果仍跑动画会被终态断言拦下", info["starting"] or not info["startupHidden"],
                   starting=info["starting"], startupHidden=info["startupHidden"])
    finally:
        context.close(); watch.clear()

    # 8) 水印保护区：把跳过按钮挪到右下，水印断言必须失败
    moved_css = replace_required(css_source, "right: 22px;", "right: 2px;", "跳过按钮右移")
    moved_css = replace_required(moved_css, "top: 20px;", "top: 89vh;", "跳过按钮下移")
    context, page = patched_page(css=moved_css)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('#startupFace')).opacity) > .2", timeout=5000)
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：跳过按钮压水印会被拦下", overlaps(info["idleMark"], info["skip"]),
                   mark=info["idleMark"], skip=info["skip"])
    finally:
        context.close(); watch.clear()

    # 10) 开场字标退场：去掉淡出和隐藏定时器，6.2s 不可见断言必须失败
    no_mark_out_js = replace_required(js_source, """    play(mark, [
      { opacity: 1, transform: "translate(-50%, 0)", filter: "blur(0px)" },
      { opacity: 0, transform: "translate(-50%, -8px)", filter: "blur(4px)" },
    ], { duration: MARK_OUT_DURATION, delay: T.pullAt, easing: "cubic-bezier(.4,0,.2,1)" });
    at(T.pullAt + MARK_OUT_DURATION, () => { mark.hidden = true; });
""", "", "字标退场")
    context, page = patched_page(js=no_mark_out_js)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 6200", timeout=12000)
        two_frames(page)
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：去掉字标退场会被 6.2s 不可见断言拦下",
                   not mark_is_hidden(info), mark=info["mark"])
    finally:
        context.close(); watch.clear()

    # 11) 开场字标像素：把其中一个字母设为透明，逐字亮像素断言必须失败
    one_clear_css = css_source + "\n#startupMark .welcome__mask:nth-child(7) .mark__char { opacity: 0 !important; }\n"
    context, page = patched_page(css=one_clear_css)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1700", timeout=8000)
        two_frames(page)
        path = SHOTS / "negative-mark-one-clear.png"
        page.screenshot(path=str(path))
        pixels = mark_glyph_pixels(page, path)
        report.add("反面对照：一个字母透明会被逐字亮像素断言拦下",
                   not mark_pixels_ok(pixels), counts=pixels["counts"], shot=str(path))
    finally:
        context.close(); watch.clear()

    # 12) 停帧目标：故意改到第 47 帧，第 42–46 帧的像素断言必须失败。
    late_hold_js = replace_required(js_source, "const WAKE_HOLD_FRAME = 42;",
                                    "const WAKE_HOLD_FRAME = 47;", "停帧目标")
    context, page = patched_page(js=late_hold_js)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3000", timeout=10000)
        info = page.evaluate(STARTUP_PROBE)
        path = SHOTS / "negative-wake-frame47.png"
        page.screenshot(path=str(path))
        diffs = face_pixel_diffs(page, info, path, range(42, 49))
        best = int(diffs["bestFrame"]) if diffs["bestFrame"] is not None else -1
        report.add("反面对照：停帧改到第 47 帧会被睁眼稳定帧断言拦下", not 42 <= best <= 46,
                   bestFrame=best, diffs=diffs)
    finally:
        context.close(); watch.clear()

    # 13) inert：故意不锁工作台，启动期可访问性断言必须失败。
    no_inert_js = replace_required(js_source, "workbench.inert = true;",
                                   "workbench.inert = false;", "工作台 inert")
    context, page = patched_page(js=no_inert_js)
    try:
        page.goto(url, wait_until="load")
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：启动期不锁工作台会被 inert 断言拦下", not info["workbenchInert"],
                   workbenchInert=info["workbenchInert"])
    finally:
        context.close(); watch.clear()

    # 14) 字距：让字符重新继承外层字距，computed style 断言必须失败。
    inherit_css = replace_required(css_source, "letter-spacing: normal;",
                                   "letter-spacing: inherit;", "字符继承字距")
    context, page = patched_page(css=inherit_css)
    try:
        page.goto(url, wait_until="load")
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：字符双重继承字距会被 computed style 拦下",
                   info["welcomeLetterSpacing"] != "normal" or info["markLetterSpacing"] != "normal",
                   welcome=info["welcomeLetterSpacing"], mark=info["markLetterSpacing"])
    finally:
        context.close(); watch.clear()

    # 15) 工作台错峰：把 70ms 改成 0，实际动画延迟断言必须失败。
    flat_wb_js = replace_required(js_source, "const WB_CHILD_STAGGER = 70;",
                                  "const WB_CHILD_STAGGER = 0;", "工作台错峰")
    context, page = patched_page(js=flat_wb_js)
    try:
        page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
        page.goto(url, wait_until="load")
        anims = workbench_child_animations(page)
        staggered = len(anims) == 7 and all(abs((anims[i + 1]["delay"] - anims[i]["delay"]) - 70) <= 1
                                            for i in range(len(anims) - 1))
        report.add("反面对照：工作台不错峰会被 70ms 动画断言拦下", not staggered, animations=anims)
    finally:
        context.close(); watch.clear()

    # 16) 元数据守卫：恢复直接读 frame.fps，缺 wake 元数据必须抛异常。
    unguarded_js = replace_required(
        js_source,
        "const WAKE_FPS = (window.stepFaceMeta && window.stepFaceMeta.frame && window.stepFaceMeta.frame.fps) || 24;",
        "const WAKE_FPS = window.stepFaceMeta.frame.fps;", "wake 元数据守卫")
    context, page = patched_page(js=unguarded_js)
    page.route("**/assets/wake.meta.js", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        report.add("反面对照：缺 wake 元数据不守卫会被页面异常拦下", bool(watch.page_errors),
                   errors=list(watch.page_errors))
    finally:
        context.close(); watch.clear()

    # 17) 静态立绘占位：故意加载开始就藏图，早跳过用例必须抓到空舞台。
    hidden_still_js = replace_required(
        panel_source, "    residentReady = false;\n    residentStable = false;\n    still.hidden = false;\n    let residentFade = null;",
        "    residentReady = false;\n    residentStable = false;\n    still.hidden = true;\n    let residentFade = null;", "静态立绘占位")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/panel.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=hidden_still_js))
    pending = []
    page.route("**/assets/idle.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=8000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：加载前藏掉静态图会被早跳过角色可见断言拦下",
                   info["stillHidden"] or info["figureVideo"]["hidden"], stillHidden=info["stillHidden"],
                   figureVideo=info["figureVideo"])
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 17b) 常驻视频一帧切换：中间态采样与像素淡入断言都必须失败。
    instant_panel = sub_required(
        panel_source, r"      residentFade = video\.animate\(.*?\n        revealActiveClip\(\);\n      };",
        '      still.hidden = true;\n      video.style.opacity = "1";\n'
        '      residentStillFade = null;\n      residentFade = null;\n'
        '      residentReady = true;\n      residentStable = true;',
        "常驻视频一帧切换", flags=re.S)
    instant = run_resident_fade_samples(browser, url, watch, instant_panel)
    mid = [x for x in instant["samples"] if 0.1 < x["opacity"] < 0.9]
    span = mid[-1]["t"] - mid[0]["t"] if len(mid) >= 2 else 0
    report.add("反面对照：常驻视频一帧切换会被 240ms 线性淡入中间态断言拦下",
               not (len(mid) >= 3 and span >= RESIDENT_FADE_SPAN_MIN), samples=len(mid), spanMs=span)
    instant_pixels = resident_fade_pixel_check(browser, url, watch, instant_panel, tag="negative-resident-instant")
    report.add("反面对照：常驻视频一帧切换会被淡入像素证据拦下",
               not instant_pixels["ok"], reason=instant_pixels.get("reason"), pixels=instant_pixels)

    # 17c) 常驻 ready 不派发：假拉远落点仍按静态立绘，视频几何断言必须失败。
    no_ready_panel = replace_required(
        panel_source,
        '        residentStable = true;\n        dispatchEvent(new CustomEvent("stepcode:meta", { detail: { meta: META, reason: "ready" } }));\n        revealActiveClip();',
        '        residentStable = true;\n        revealActiveClip();',
        "常驻 ready 事件")
    ready_shrink = run_resident_ready_during_shrink(browser, url, watch, no_ready_panel, wait_ready=False)
    card, idle = ready_shrink["info"]["faces"]["before"], ready_shrink["info"]["idleFace"]
    aligned = near(card["x"], idle["x"], 6) and near(card["y"], idle["y"], 6) and 0.97 < idle["eye"] / card["eye"] < 1.03
    report.add("反面对照：常驻 ready 不派发会被假拉远视频几何落点断言拦下",
               not aligned, card=card, idle=idle, displayMeta=ready_shrink["info"]["displayMeta"])

    # 17d) 常驻媒体提前稳定：think 会在 240ms 淡入中显形，稳定/几何断言必须失败。
    early_stable_panel = replace_required(
        panel_source,
        "      residentReady = false;\n      residentStable = false;\n      // 静态图本来就没显示时没有可淡入的底，立即切换并通知启动动画使用视频几何。",
        '      residentReady = true;\n      residentStable = true;\n'
        '      dispatchEvent(new CustomEvent("stepcode:meta", { detail: { meta: META, reason: "ready" } }));\n'
        '      revealActiveClip();\n'
        '      // 静态图本来就没显示时没有可淡入的底，立即切换并通知启动动画使用视频几何。',
        "常驻媒体提前稳定")
    early_stable = run_resident_think_during_fade(browser, url, watch, early_stable_panel)
    report.add("反面对照：常驻媒体提前稳定会被 think 淡入隐藏/几何切换断言拦下",
               not resident_think_fade_ok(early_stable), before=early_stable["before"],
               events=early_stable["events"], samples=len(early_stable["samples"]))

    # 18) 假拉远 usePull：故意保持 true，晚加载的常驻视频会再次被压回首帧。
    sticky_pull_js = replace_required(js_source, "    usePull = false;\n    shrinkStarted = true;",
                                      "    usePull = true;\n    shrinkStarted = true;", "假拉远 usePull")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=sticky_pull_js))
    pending = []
    page.route("**/assets/pull.webm", lambda route: pending.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 7000", timeout=12000)
        fallback = page.evaluate("() => ({ usePull: window.stepStartup.usePull, hidden: document.querySelector('#startupPull').hidden })")
        for route in pending:
            try:
                route.continue_()
            except Exception:
                pass
        page.wait_for_function("() => { const v = document.querySelector('#figureVideo'); return !v.hidden && v.readyState >= 2; }", timeout=8000)
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        idle = page.evaluate(STARTUP_PROBE)["figureVideo"]
        report.add("反面对照：假拉远不清 usePull 会被常驻晚加载用例拦下",
                   fallback["usePull"] or idle["paused"] or idle["t"] < .3, fallback=fallback, idle=idle)
    finally:
        for route in pending:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 18b) 假拉远全身淡入：改回随 hasPull 变化的 T.figureIn[1]，404 路径必须变成 160ms。
    short_figure_js = replace_required(
        js_source, "duration: SHRINK.figureInDuration, delay: SHRINK.figureIn,",
        "duration: T.figureIn[1], delay: SHRINK.figureIn,", "假拉远全身淡入时长")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=short_figure_js))
    page.add_init_script(f"({STARTUP_ANIMATION_RECORDER})()")
    page.route("**/assets/pull.webm", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 6000", timeout=12000)
        durations = page.evaluate("""() => (window.__startupAnimations || [])
          .filter((r) => r.target === 'figure' && r.keyframes.length === 2
            && Number(r.keyframes[0].opacity) === 0 && Number(r.keyframes[1].opacity) === 1)
          .map((r) => r.options.duration)""")
        report.add("反面对照：假拉远全身淡入跟随 hasPull 会被固定 1400ms 断言拦下",
                   durations == [160], durations=durations)
    finally:
        context.close(); watch.clear()

    # 19) wake 重播：故意沿用失败态，重播后视频必须仍然隐藏。
    sticky_wake_js = replace_required(
        js_source, "hasWake = Boolean(window.stepFaceMeta);",
        "hasWake = hasWake && Boolean(window.stepFaceMeta) && !faceVideo.error;", "wake 重播失败态")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=sticky_wake_js))
    block = {"wake": True}
    page.route("**/assets/wake.webm", lambda route: route.abort() if block["wake"] else route.continue_())
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => document.querySelector('#startupFaceVideo').hidden", timeout=8000)
        page.click("#startupSkip")
        block["wake"] = False
        previous = page.evaluate("window.stepStartup.startedAt")
        page.click("#startupReplay")
        page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=3000)
        hidden = page.evaluate("document.querySelector('#startupFaceVideo').hidden")
        report.add("反面对照：wake 失败态跨重播不清会被恢复用例拦下", hidden)
    finally:
        context.close(); watch.clear()

    # 20) 静态假拉远：把起始缩放写死 1.02，无视频路径必须出现跳变。
    hard_shrink_js = replace_required(
        js_source,
        "    faceShrinkAnim = play(face, [\n      { transform: matrix.toString() },\n      { transform: `${base} translate(${dx}px, ${dy}px) scale(${k})` },\n    ], { duration: SHRINK.pull });",
        "    faceShrinkAnim = play(face, [\n      { transform: `${base} scale(${WAKE_PUSH_SCALE})` },\n      { transform: `${base} translate(${dx}px, ${dy}px) scale(${k})` },\n    ], { duration: SHRINK.pull });", "静态假拉远起始缩放")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=hard_shrink_js))
    page.route("**/assets/wake.webm", lambda route: route.abort())
    page.route("**/assets/pull.webm", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        pull_at = page.evaluate("window.stepStartup.T.pullAt")
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=pull_at - 80, timeout=15000)
        before = page.evaluate(STARTUP_PROBE)["faceScale"]
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=pull_at + 80, timeout=5000)
        after = page.evaluate(STARTUP_PROBE)["faceScale"]
        report.add("反面对照：静态假拉远写死 1.02 会被无跳变断言拦下", abs(after - before) >= .002,
                   before=before, after=after)
    finally:
        context.close(); watch.clear()

    # 21) META 重定位：去掉事件监听，常驻视频 6 秒失败后末帧必须对不上静态立绘。
    no_meta_js = sub_required(js_source, r"  addEventListener\(\"stepcode:meta\", \(\) => \{.*?\n  \}, \{ signal: events\.signal \}\);\n",
                              "", "META 事件监听", flags=re.S)
    no_meta_js = replace_required(
        no_meta_js, "    if (!samePullHome(pullHome())) {\n      retargetPull(HANDOFF, commitHandoff);\n      return;\n    }\n",
        "    if (false) {\n      retargetPull(HANDOFF, commitHandoff);\n      return;\n    }\n",
        "交棒前 META 复核")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=no_meta_js))
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 6000", timeout=12000)
        page.evaluate("() => document.querySelector('#figureVideo').dispatchEvent(new Event('error'))")
        page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=10000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        a, b = info["idleFigure"], info["pullFigure"]
        aligned = all(near(a[k], b[k], 2) for k in ("l", "t", "w", "h"))
        report.add("反面对照：META 变化不重定位会被静态立绘末帧对齐断言拦下", not aligned,
                   idle=a, pull=b, usesStill=uses_still_meta(info))
    finally:
        context.close(); watch.clear()

    # 21b) 拉远淡入中失败：把剩余退场时长压成 1ms，必须因“时长不符”失败，而不是只缺中间采样。
    #      基准算不出来（没读到淡入动画）时这一条也算不通过：缺基准的反面对照是恒真的。
    one_ms_js = replace_required(
        js_source, "          const out = leave(Math.max(16, fadeDuration - Math.max(0, fadeProgress)));",
        "          const out = leave(1);", "拉远失败退场压成 1ms")
    rec = run_early_pull_failure(browser, url, watch, one_ms_js, failure_when="fading", failure_offset=40)
    expected = expected_exit_ms(rec)
    actual = rec["hiddenAt"] - rec["errorAt"] if rec.get("hiddenAt") is not None else None
    declared = (rec.get("pullExit") or {}).get("duration")
    report.add("反面对照：拉远失败退场压成 1ms 会因真实基准时长不符被拦下",
               expected is not None and actual is not None and declared is not None
               and abs(declared - expected) > 1 and not early_pull_failure_exit_ok(rec),
               expectedMs=round(expected, 1) if expected is not None else None,
               declaredMs=declared, actualMs=round(actual, 1) if actual is not None else None,
               hiddenAt=rec.get("hiddenAt"), samples=len(rec["samples"]))

    # 21c) 人像卡还完整时失败，却不给它 400ms 的溶接（卡片永远留在屏上）：「采样结束时已走完」必须拦下——
    #      只检查动画对象建没建，这种卡住的情况是空过的。
    stuck_js = replace_required(
        js_source, '          faceOutAnim = play(face, [{ opacity: 1 }, { opacity: 0 }], { duration: 400, easing: "linear" });',
        "          faceOutAnim = null;", "人像卡 400ms 溶接")
    rec = run_early_pull_failure(browser, url, watch, stuck_js, failure_offset=80)
    report.add("反面对照：人像卡不走 400ms 溶接（留在屏上）会被「交叉淡化走完」断言拦下",
               rec.get("hiddenAt") is not None and rec.get("figureFade") is not None
               and rec["before"]["faceOpacity"] >= .99
               and not handover_finished(rec) and rec["samples"][-1]["faceOpacity"] > .5
               and not pull_failure_rescue_ok(rec),
               lastSample=rec["samples"][-1] if rec["samples"] else None, figureFade=rec.get("figureFade"),
               faceOpacityAtFailure=rec["before"]["faceOpacity"])

    # 21d) 人像卡淡出走到一半时仍走「先撤拉远卡、保人像卡」的老路：半途取消人像卡的淡出会让它闪回全不透明
    #      （入场动画还把卡片按在 1），「不闪回」必须拦下。
    keep_face_js = replace_required(
        js_source, "      const faceLeaving = Boolean(faceOutAnim && Number.isFinite(faceOutAnim.currentTime)\n"
                   "        && faceOutAnim.currentTime >= CROSSFADE - FACE_TAIL);",
        "      const faceLeaving = false;", "人像卡退场后由拉远卡溶接")
    rec = run_early_pull_failure(browser, url, watch, keep_face_js, failure_when="face-mid")
    at_failure = rec["before"]["faceOpacity"]
    report.add("反面对照：人像卡淡出中途仍去取消它会闪回全不透明，被不闪回断言拦下",
               at_failure < 0.9 and not pull_failure_dissolve_ok(rec)
               and any(x["faceOpacity"] > at_failure + 0.02 for x in rec["samples"]),
               faceOpacityAtFailure=round(at_failure, 3),
               maxFaceOpacityAfter=max((x["faceOpacity"] for x in rec["samples"]), default=None),
               faceFade=rec.get("faceFade"))

    # 21e) 拉远卡 40ms 快速退场而不是 400ms 溶接：常驻角色才刚起播，角色所在区域会暗下去一截，
    #      「无空窗」和中点亮度的像素证据必须拦下。
    quick_js = replace_required(
        js_source, "        const dissolve = leave(400);",
        '        const dissolve = leave(40);', "拉远卡 400ms 溶接")
    rec = run_early_pull_failure(browser, url, watch, quick_js, failure_when="face-mid", pixels=True,
                                 tag="negative-pull-quick-exit")
    pixel = failure_pixel_ratios(rec)
    report.add("反面对照：拉远卡快速退场（不溶接）会被无空窗与中点亮度的像素证据拦下",
               rec.get("hiddenAt") is not None and rec.get("figureFade") is not None
               and not no_gap(rec) and not failure_midpoint_ok(rec) and not pull_failure_dissolve_ok(rec),
               brightness=pixel, paths=rec.get("pixelPaths"),
               lowest=min(({**rec["before"], "t": rec["errorAt"]}, *rec["samples"]),
                          key=lambda x: max(x["faceOpacity"], 0 if x["hidden"] else x["opacity"], x["figureOpacity"])))

    # 21f) 淡入还没露出可见的一帧时仍按整个淡入时长演退场：卡片是看不见的，救援却要白等 160ms；
    #      「注入失败的任务里撤卡」必须失败。
    shown_js = replace_required(js_source, "        if (!pullInvisible) {", "        if (true) {",
                                "没露面的拉远卡直接撤掉")
    rec = run_early_pull_failure(browser, url, watch, shown_js, failure_when="pending")
    report.add("反面对照：淡入没露面仍演 160ms 退场（救援被推迟）会被同任务撤卡断言拦下",
               pending_case_valid(rec) and rec["hiddenSync"] is False and not pending_pull_failure_ok(rec),
               hiddenSync=rec.get("hiddenSync"),
               hiddenAfterMs=round(rec["hiddenAt"] - rec["errorAt"], 1) if rec.get("hiddenAt") is not None else None,
               fadeClock=rec.get("fadeClock"))

    # 21g) 交棒途中拉远卡 40ms 快速退场：常驻角色才淡到一半，角色所在区域会暗下去一截，
    #      中点亮度的像素证据必须拦下。
    rec = run_early_pull_failure(browser, url, watch, quick_js, failure_when="handover", pixels=True,
                                 tag="negative-handover-quick-exit")
    pixel = failure_pixel_ratios(rec)
    report.add("反面对照：交棒途中拉远卡快速退场会被中点亮度的像素证据拦下",
               abs(rec["before"]["figureOpacity"] - .5) <= .05 and rec.get("hiddenAt") is not None
               and rec.get("figureFade") is not None and not failure_midpoint_ok(rec),
               brightness=pixel, midpointSampled=rec.get("midpointSampled"), paths=rec.get("pixelPaths"))

    # 21h) 收到落位的那条动画不从当前几何起跳（等同取消移动动画后卡片落回起手位置）：
    #      注入失败的那一刻拉远卡跳位，「不跳位」必须拦下。
    jump_js = replace_required(
        js_source, 'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 400 });',
        'pullDissolveMove = play(pull, [{ transform: "translate(-446px, 10px) scale(0.93, 0.96)" },\n'
        '            { transform: "translate(0, 0) scale(1)" }], { duration: 400 });', "溶接的起点取当前几何")
    rec = run_early_pull_failure(browser, url, watch, jump_js, failure_when="handover", tag="negative-pull-jump")
    report.add("反面对照：溶接不从当前几何起跳会让拉远卡在交棒途中跳回起手位置，被不跳位断言拦下",
               rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) <= 2
               and not pull_stays_put(rec)
               and rect_gap(rec["afterRect"], rec["before"]["pullRect"]) > 20
               and rect_gap(rec["samples"][0]["pullRect"], rec["before"]["pullRect"]) > 20
               and pull_failure_dissolve_ok(rec, skip={"stays_put", "on_track"}),
               before=rec["before"]["pullRect"], afterInjection=rec.get("afterRect"),
               firstSample=rec["samples"][0]["pullRect"] if rec["samples"] else None)

    # 21h2) 同样写错的起点，但那条动画延迟 60ms 才起跑：注入的那一刻和第一帧采样都还没跳，
    #       「同步读数不跳位」「第一帧不跳位」都是瞎的，必须由「之后离落位的距离从不更远」拦下。
    delayed_js = replace_required(
        js_source, 'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 400 });',
        'pullDissolveMove = play(pull, [{ transform: "translate(-446px, 10px) scale(0.93, 0.96)" },\n'
        '            { transform: "translate(0, 0) scale(1)" }], { duration: 400, delay: 60 });', "收到落位延迟起跳")
    rec = run_early_pull_failure(browser, url, watch, delayed_js, failure_when="handover", tag="negative-pull-delayed-jump")
    report.add("反面对照：收到落位的动画带延迟、起点写错（下一帧才跳位）会被「离落位的距离从不更远」拦下",
               rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) <= 2
               and pull_stays_put(rec) and not pull_moves_toward_home(rec)
               and not pull_failure_dissolve_ok(rec)
               and pull_failure_dissolve_ok(rec, skip={"toward_home", "on_track"}),
               farthest=round(max(rect_gap(x["pullRect"], rec["before"]["pullBox"]) for x in rec["samples"] if not x["hidden"]), 1),
               firstSample=rec["samples"][0]["pullRect"] if rec["samples"] else None)

    # 21h3) 收到落位的动画延迟 60ms 才起跑、起点比当前几何更靠近落位 20px：向外没跳、速度也不超限
    #       （8ms 帧下 2.5px/ms、16.7ms 帧下 1.2px/ms），单向的「从不更远」和速度上限都拦不住，
    #       必须由「沿着缓动该在的路线」拦下。
    inward_js = replace_required(
        js_source, 'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 400 });',
        'const m = new DOMMatrixReadOnly(pullTransform);\n'
        'pullDissolveMove = play(pull, [{ transform: `translate(${m.e + 20}px, ${m.f}px) scale(${m.a}, ${m.d})` },\n'
        '            { transform: "translate(0, 0) scale(1)" }], { duration: 400, delay: 60 });', "收到落位向内跳")
    rec = run_early_pull_failure(browser, url, watch, inward_js, failure_when="moving", tag="negative-pull-inward-jump")
    settle = settle_report(rec)
    report.add("反面对照：收到落位的动画延迟起跑、起点更靠近落位（向内跳一小段）会被「沿着缓动该在的路线」拦下",
               rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) > 40 and pull_stays_put(rec)
               and pull_moves_toward_home(rec)
               and settle["monotonic"] and settle["drops"] >= 3 and settle["lastOk"] and settle["fastest"] <= 3
               and not settle["onTrack"] and not pull_settles_home(rec)
               and not pull_failure_dissolve_ok(rec)
               and pull_failure_dissolve_ok(rec, skip={"on_track"}),
               settle=settle)

    # 21i) 溶接动画对象在、时长也是 400ms，但不渐变（最后一步才归零）：端点全对，过程断言必须拦下。
    snap_js = replace_required(
        js_source, "        const dissolve = leave(400);",
        '        const dissolve = leave(400, "steps(1, end)");', "拉远卡溶接不渐变")
    rec = run_early_pull_failure(browser, url, watch, snap_js, failure_offset=220)
    report.add("反面对照：拉远卡溶接只有动画对象、不渐变（最后一步归零）会被过程断言拦下",
               rec.get("pullDissolve") is not None and rec.get("hiddenAt") is not None
               and rec["samples"][-1]["figureOpacity"] >= .99 and rec["samples"][-1]["hidden"]
               and not pull_failure_dissolve_ok(rec),
               pullDissolve=rec.get("pullDissolve"),
               visibleOpacity=[round(x["opacity"], 3) for x in rec["samples"] if not x["hidden"]][:10])

    # 21j) 收到落位的那条动画不渐变（最后一帧才瞬移到位）：几何的过程断言必须拦下。
    snap_move_js = replace_required(
        js_source, 'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 400 });',
        'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }],\n'
        '            { duration: 400, easing: "steps(1, end)" });', "收到落位不渐变")
    rec = run_early_pull_failure(browser, url, watch, snap_move_js, failure_when="moving")
    report.add("反面对照：收到落位只有动画对象、最后一帧才瞬移到位，会被几何过程断言拦下",
               rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) > 40 and pull_stays_put(rec)
               and rec.get("pullSettle") is not None and not pull_settles_home(rec),
               gaps=[round(rect_gap(x["pullRect"], rec["before"]["pullBox"]), 1) for x in rec["samples"] if not x["hidden"]][:14])

    # 21k) 溶接分三档跳过去（steps(3, end)）：有多步进展、不反向，但单步跳变过大，平滑断言必须拦下。
    stair_js = replace_required(
        js_source, "        const dissolve = leave(400);",
        '        const dissolve = leave(400, "steps(3, end)");', "拉远卡溶接分档跳变")
    rec = run_early_pull_failure(browser, url, watch, stair_js, failure_offset=220)
    report.add("反面对照：拉远卡溶接分三档跳过去（有多步进展但单步过大）会被平滑断言拦下",
               rec.get("pullDissolve") is not None and rec.get("hiddenAt") is not None
               and rec["samples"][-1]["hidden"] and not pull_failure_dissolve_ok(rec),
               visibleOpacity=[round(x["opacity"], 3) for x in rec["samples"] if not x["hidden"]][:14])

    # 21l) 人像卡还完整的那条路上把「保持峰值虚焦」退回成「退回清晰」：交叉淡化时两张清晰的画叠在一起。
    clear_js = replace_required(js_source, "        faceBlurAnim = deepenDefocus(face, faceBlurAnim);", "        clearFaceDefocus();",
                                "人像卡溶接期间保持虚焦")
    rec = run_early_pull_failure(browser, url, watch, clear_js, failure_offset=100)
    report.add("反面对照：人像卡溶接时退回清晰（和常驻角色叠成两张清晰的画）会被重叠期虚焦断言拦下",
               rec.get("hiddenAt") is not None and rec.get("faceFade") is not None
               and bool(overlap_frames(rec, "faceOpacity")) and not overlap_soft(rec, "faceOpacity", "faceBlur"),
               minFaceBlur=round(min((x["faceBlur"] for x in overlap_frames(rec, "faceOpacity")), default=-1), 2))

    # 21m) 拉远卡还没落位却不加深虚焦：同上，必须被拦下。
    sharp_js = replace_required(js_source, "          pullBlurAnim = deepenDefocus(pull, pullBlurAnim);", "          pullBlurAnim = null;",
                                "拉远卡溶接期间加深虚焦")
    rec = run_early_pull_failure(browser, url, watch, sharp_js, failure_offset=220)
    report.add("反面对照：没落位的拉远卡溶接时是清晰的，会被重叠期虚焦断言拦下",
               rec.get("hiddenAt") is not None and rec.get("pullDissolve") is not None
               and bool(overlap_frames(rec, "opacity")) and not overlap_soft(rec, "opacity", "pullBlur"),
               minPullBlur=round(min((x["pullBlur"] for x in overlap_frames(rec, "opacity")), default=-1), 2))

    # 21n) 收到落位的动画太快（120ms 走完，仍是 ease-in-out，峰值约 4.8px/ms）：只减不增、沿着曲线、最后到位、
    #      注入不跳位，挡它的只能是速度上限。不用分档缓动做这条——分档的曲线认不出来，会被曲线检查一起拦住，
    #      就证明不了速度上限。
    fast_js = replace_required(
        js_source, 'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 400 });',
        'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 120 });',
        "收到落位太快")
    rec = run_early_pull_failure(browser, url, watch, fast_js, failure_when="moving", tag="negative-glide-too-fast")
    settle = settle_report(rec)
    report.add("反面对照：收到落位的动画太快（120ms 走完）会被速度上限拦下",
               rec.get("pullSettle") is not None and pull_stays_put(rec) and not pull_settles_home(rec)
               and settle["monotonic"] and settle["drops"] >= 3 and settle["onTrack"] and settle["lastOk"]
               and settle["fastest"] > 3,
               settle=settle)

    # 21t) 收到落位的动画把缓动写成 cubic-bezier(0.42, 0, 0.58, 1)：和 ease-in-out 是同一条曲线，路线、速度、
    #      最后到位全都合格，只有缓动白名单拦得住；把登记的缓动改回 ease-in-out 再判必须通过。
    bezier_js = replace_required(
        js_source, 'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 400 });',
        'pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }],\n'
        '            { duration: 400, easing: "cubic-bezier(0.42, 0, 0.58, 1)" });', "收到落位用 cubic-bezier")
    rec = run_early_pull_failure(browser, url, watch, bezier_js, failure_when="moving", tag="negative-glide-bezier")
    as_named = {**rec["pullSettle"], "easing": "ease-in-out"} if rec.get("pullSettle") else None
    report.add("反面对照：收到落位的动画缓动写成 cubic-bezier（曲线和 ease-in-out 相同）会被缓动白名单拦下",
               rec.get("pullSettle") is not None and pull_settles_home(rec)
               and not eases_smoothly(rec["pullSettle"]) and not pull_failure_dissolve_ok(rec)
               and pull_failure_dissolve_ok({**rec, "pullSettle": as_named}),
               easing=(rec.get("pullSettle") or {}).get("easing"), settle=settle_report(rec))

    # 21o) 带截图的用例里溶接分八档跳过去（steps(8, end)）：截图占住主线程，采样中间有几百毫秒的空洞，
    #      只看采样分不清——把记录里的缓动函数当成 linear 再判一遍必须通过，证明拦住它的只有缓动检查。
    stair8_js = replace_required(
        js_source, "        const dissolve = leave(400);",
        '        const dissolve = leave(400, "steps(8, end)");', "拉远卡溶接分八档跳变")
    rec = run_early_pull_failure(browser, url, watch, stair8_js, failure_when="face-mid", pixels=True,
                                 tag="negative-stair8-facemid")
    as_linear = ({**rec["pullDissolve"], "easing": "linear",
                  "keyframes": [{**k, "easing": "linear"} for k in rec["pullDissolve"]["keyframes"]]}
                 if rec.get("pullDissolve") else None)
    report.add("反面对照：带截图时拉远卡溶接分八档跳过去（采样里和渐变分不清）会被缓动函数检查拦下",
               rec.get("pullDissolve") is not None and rec.get("hiddenAt") is not None
               and rec["samples"][-1]["hidden"] and not pull_failure_dissolve_ok(rec)
               and not eases_smoothly(rec["pullDissolve"])
               and pull_failure_dissolve_ok({**rec, "pullDissolve": as_linear}),
               easing=(rec.get("pullDissolve") or {}).get("easing"),
               visibleOpacity=[round(x["opacity"], 3) for x in rec["samples"] if not x["hidden"]][:20])

    # 21r) 分档写在关键帧上（全局缓动仍是 linear；分八档，采样里照样有足够多次前进）：只看全局缓动函数的检查
    #      会放行，逐关键帧的检查必须拦下——把关键帧的缓动当成 linear 再判一遍必须通过。
    keyframe_js = replace_required(
        js_source, "        const frames = [{ opacity: currentPullOpacity }, { opacity: 0 }];",
        '        const frames = [{ opacity: currentPullOpacity, easing: "steps(8, end)" }, { opacity: 0 }];',
        "溶接在关键帧上分档")
    rec = run_early_pull_failure(browser, url, watch, keyframe_js, failure_when="face-mid", pixels=True,
                                 tag="negative-keyframe-steps")
    as_linear = ({**rec["pullDissolve"], "keyframes": [{**k, "easing": "linear"} for k in rec["pullDissolve"]["keyframes"]]}
                 if rec.get("pullDissolve") else None)
    report.add("反面对照：分档写在关键帧上（全局缓动是 linear）会被逐关键帧的缓动检查拦下",
               rec.get("pullDissolve") is not None and rec["pullDissolve"].get("easing") in ("linear", None)
               and any(str(k.get("easing") or "").startswith("steps") for k in rec["pullDissolve"]["keyframes"])
               and rec["samples"][-1]["hidden"] and not pull_failure_dissolve_ok(rec)
               and not eases_smoothly(rec["pullDissolve"])
               and pull_failure_dissolve_ok({**rec, "pullDissolve": as_linear}),
               keyframeEasing=[k.get("easing") for k in rec["pullDissolve"]["keyframes"]] if rec.get("pullDissolve") else None,
               visibleOpacity=[round(x["opacity"], 3) for x in rec["samples"] if not x["hidden"]][:20])

    # 21p) 常驻角色的淡入退回「取消原动画再新建」：其余判据都过，只有「建立之前没落回基础样式」拦得住。
    cancel_js = replace_required(
        js_source, "        figureAnim = figureAnim\n"
        "          ? retarget(figureAnim, figure, frames, { duration: 400 })\n"
        "          : play(figure, frames, { duration: 400 });\n",
        "        if (figureAnim) figureAnim.cancel();\n"
        "        play(figure, frames, { duration: 400 });\n", "常驻淡入就地换")
    rec = run_early_pull_failure(browser, url, watch, cancel_js, failure_when="handover", tag="negative-figure-cancel-create")
    report.add("反面对照：常驻角色的淡入先取消原动画再新建（那一瞬间落回全透明）会被「建立之前不落回基础样式」拦下",
               rec.get("figureFade") is not None and rec["before"]["figureOpacity"] >= .45
               and rec["figureFade"].get("opacityBefore") is not None and rec["figureFade"]["opacityBefore"] <= .02
               and handover_finished(rec) and pull_stays_put(rec) and no_gap(rec)
               and not keeps_opacity(rec["figureFade"], rec["before"]["figureOpacity"])
               and not pull_failure_dissolve_ok(rec)
               and pull_failure_dissolve_ok({**rec, "figureFade": {**rec["figureFade"], "opacityBefore": rec["before"]["figureOpacity"]}}),
               figureAtFailure=rec["before"]["figureOpacity"],
               opacityBefore=(rec.get("figureFade") or {}).get("opacityBefore"))

    # 6f) 交棒的淡出已经在跑时失败：叠在拉远卡不透明度最上面的是后建的交棒淡出，溶接必须改它——
    #     拉远卡从当前不透明度起走满 400ms（失败后 150ms 仍看得见），常驻角色从当前不透明度淡入。
    rec = run_early_pull_failure(browser, url, watch, failure_when="handover-late", tag="pull-failure-handover-late")
    late = next((x for x in rec["samples"] if x["t"] - rec["errorAt"] >= 150), None)
    report.add("startup 交棒淡出已经在跑时失败：溶接改的是屏上跟着走的那条，拉远卡走满 400ms、失败后 150ms 仍可见",
               .5 <= rec["before"]["opacity"] <= .98 and rec["before"]["figureOpacity"] >= .7
               and rec["samples"][-1]["hidden"] and abs((rec["hiddenAt"] - rec["errorAt"]) - 400) <= 40
               and late is not None and .3 <= late["opacity"] <= .75
               and pull_failure_dissolve_ok(rec),
               before=rec["before"],
               at150={k: late[k] for k in ("t", "opacity", "figureOpacity")} if late else None,
               pullDissolve=rec.get("pullDissolve"), figureFade=rec.get("figureFade"), errors=rec["errors"])

    # 6g) 常驻角色已经完整现身、拉远卡的交棒淡出走了一半时失败：常驻那条淡入是「1 → 1」的保持动画，
    #     拉远卡照常走满 400ms。
    rec = run_early_pull_failure(browser, url, watch, failure_when="handover-end", tag="pull-failure-handover-end")
    soon = next((x for x in rec["samples"] if x["t"] - rec["errorAt"] >= 100), None)
    report.add("startup 常驻角色已完整现身、交棒淡出走了一半时失败：常驻保持不动，拉远卡走满 400ms",
               rec["before"]["figureOpacity"] >= .99 and .4 <= rec["before"]["opacity"] <= .6
               and rec["samples"][-1]["hidden"] and abs((rec["hiddenAt"] - rec["errorAt"]) - 400) <= 40
               and soon is not None and soon["opacity"] >= .3
               and all(x["figureOpacity"] >= .98 for x in rec["samples"])
               and pull_failure_dissolve_ok(rec),
               before=rec["before"], at100={k: soon[k] for k in ("t", "opacity", "figureOpacity")} if soon else None,
               figureFade=rec.get("figureFade"), pullDissolve=rec.get("pullDissolve"), errors=rec["errors"])

    # 6h) 手机视口（390×844）下人像卡淡出中途失败：溶接、不跳位、退场层虚着走——虚焦峰值随人像卡宽度变小，
    #     下限跟着走。这时移动还没开始，没有「收到落位」的动画，逐边的路线检查不在这条里（在 6j）。
    rec = run_early_pull_failure(browser, url, watch, failure_when="face-mid", tag="pull-failure-phone-face-mid", size=PHONE)
    report.add("startup 手机视口人像卡淡出中途失败：拉远卡 400ms 溶接到常驻角色、不跳位、退场层虚着走",
               rec.get("hiddenAt") is not None and rec["samples"][-1]["hidden"] and pull_failure_dissolve_ok(rec),
               before=rec["before"], pullDissolve=rec.get("pullDissolve"), figureFade=rec.get("figureFade"),
               minPullBlur=round(min((x["pullBlur"] for x in overlap_frames(rec, "opacity")), default=-1), 2),
               floor=round(defocus_floor(rec), 2), errors=rec["errors"])

    # 6i) 手机视口下交棒途中失败：拉远卡不跳位、400ms 溶接与常驻角色同步走完（交棒时移动动画已经取消，
    #     同样没有「收到落位」的动画）。
    rec = run_early_pull_failure(browser, url, watch, failure_when="handover", tag="pull-failure-phone-handover", size=PHONE)
    report.add("startup 手机视口交棒途中失败：拉远卡不跳位、400ms 溶接与常驻角色同步走完",
               abs(rec["before"]["figureOpacity"] - .5) <= .05 and pull_failure_dissolve_ok(rec),
               before=rec["before"], pullDissolve=rec.get("pullDissolve"), figureFade=rec.get("figureFade"),
               errors=rec["errors"])

    # 6j) 手机视口下拉远中途失败：纵向行程两百多像素、横向一百多，四条边各自沿着缓动的路线收到落位。
    #     6h 失败在移动开始之前、6i 失败在交棒途中（移动动画已取消），都没有「收到落位」的动画；
    #     逐边的路线检查在手机上到底跑没跑、跑得对不对，只有这条说了算。
    rec = run_early_pull_failure(browser, url, watch, failure_when="moving", tag="pull-failure-phone-moving", size=PHONE)
    settle = settle_report(rec)
    report.add("startup 手机视口拉远中途失败：拉远卡不跳位、四条边各自沿着缓动收到落位，400ms 后藏起且常驻角色完整现身",
               rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) > 100
               and rec.get("hiddenAt") is not None and rec["samples"][-1]["hidden"]
               and 300 <= rec["hiddenAt"] - rec["errorAt"] <= 480
               and rec.get("pullSettle") is not None
               and pull_stays_put(rec) and settle["onTrack"] and settle["lastOk"] and pull_settles_home(rec)
               and pull_failure_dissolve_ok(rec),
               errorAt=round(rec["errorAt"], 1),
               hiddenAfterMs=round(rec["hiddenAt"] - rec["errorAt"], 1) if rec.get("hiddenAt") is not None else None,
               before=rec["before"], settle=settle, pullSettle=rec.get("pullSettle"), pullDissolve=rec.get("pullDissolve"),
               offsets={k: round(v, 1) for k, v in edge_offsets(rec["before"]["pullRect"], rec["before"]["pullBox"]).items()},
               firstSample={k: rec["samples"][0][k] for k in ("t", "opacity", "pullRect")} if rec["samples"] else None,
               lastVisible=next((x for x in reversed(rec["samples"]) if not x["hidden"]), None), errors=rec["errors"])

    # 21u) 手机视口下同一处向内跳 20px（沿用 21h3 的补丁）：横向的偏移比纵向小得多，只看最大边差时
    #      纵向那一边一直是最大、始终沿着曲线，跳位看不出来；只有逐边的路线检查拦得下。
    rec = run_early_pull_failure(browser, url, watch, inward_js, failure_when="moving",
                                 tag="negative-pull-inward-jump-phone", size=PHONE)
    settle = settle_report(rec)
    report.add("反面对照：手机视口下收到落位的动画向内跳一小段，只有逐边的「沿着缓动该在的路线」拦得下",
               rect_gap(rec["before"]["pullRect"], rec["before"]["pullBox"]) > 100 and pull_stays_put(rec)
               and pull_moves_toward_home(rec)
               and settle["monotonic"] and settle["drops"] >= 3 and settle["lastOk"] and settle["fastest"] <= 3
               and not settle["onTrack"] and not pull_settles_home(rec)
               and not pull_failure_dissolve_ok(rec)
               and pull_failure_dissolve_ok(rec, skip={"on_track"}),
               settle=settle,
               offsets={k: round(v, 1) for k, v in edge_offsets(rec["before"]["pullRect"], rec["before"]["pullBox"]).items()})

    # 21q) 溶接还挂在已经播完的淡入动画上（不接替交棒淡出）：它在底下看不见，拉远卡跟着 160ms 的交棒淡出很快消失。
    #      动画对象、时长、端点全都对，只有「失败后 150ms 仍看得见」拦得住。
    orphan_js = replace_required(js_source, "    pullFadeAnim = out;\n", "", "交棒淡出接替淡入")
    rec = run_early_pull_failure(browser, url, watch, orphan_js, failure_when="handover-late",
                                 tag="negative-dissolve-under-handoff")
    late = next((x for x in rec["samples"] if x["t"] - rec["errorAt"] >= 150), None)
    report.add("反面对照：溶接挂在播完的淡入动画上（屏上跟着走的还是 160ms 的交棒淡出）会被「失败后 150ms 仍可见」拦下",
               .5 <= rec["before"]["opacity"] <= .98 and rec.get("pullDissolve") is not None
               and rec["samples"][-1]["hidden"] and abs((rec["hiddenAt"] - rec["errorAt"]) - 400) <= 40
               and pull_failure_dissolve_ok(rec)
               and late is not None and late["opacity"] < .3,
               before=rec["before"],
               at150={k: late[k] for k in ("t", "opacity", "figureOpacity")} if late else None,
               pullDissolve=rec.get("pullDissolve"), hiddenAfterMs=round(rec["hiddenAt"] - rec["errorAt"], 1))

    # 22) 失败路径柔光：故意不取消交棒柔光，100ms 失败后必须出现晚期闪光。
    # 锚点带上 failPull 独有的上下文：只写 cancelBridge 那一行会落到别的函数里（shrinkPull 里有一模一样的两行）。
    leaky_bridge_js = replace_required(
        js_source, "    cancelBridge();\n    // 拉远卡还没显示就失败",
        "    // 拉远卡还没显示就失败", "失败路径取消柔光")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=leaky_bridge_js))
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=12000)
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= window.stepStartup.T.pullAt + 100", timeout=5000)
        page.evaluate("""() => {
          window.__negBridge = { samples: [], errorAt: performance.now() - window.stepStartup.startedAt };
          document.querySelector('#startupPullVideo').dispatchEvent(new Event('error'));
          const tick = () => {
            const b = document.querySelector('#startupBridge');
            window.__negBridge.samples.push({ t: performance.now() - window.stepStartup.startedAt,
              hidden: b.hidden, opacity: Number(getComputedStyle(b).opacity) });
            if (performance.now() - window.stepStartup.startedAt < window.stepStartup.T.pullOut[0] + 500) requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= window.stepStartup.T.pullOut[0] + 500", timeout=10000)
        rec = page.evaluate("window.__negBridge")
        flashes = [x for x in rec["samples"] if x["t"] > rec["errorAt"] + 60 and (not x["hidden"] or x["opacity"] > .01)]
        report.add("反面对照：失败路径不取消柔光会被晚期闪光断言拦下", bool(flashes), flashes=flashes[:5])
    finally:
        context.close(); watch.clear()

    # 23) 换镜不透明度：让人像卡从头淡出，两层最大不透明度必须跌破 0.95。
    dim_cross_js = replace_required(js_source, "const FACE_TAIL = 60;",
                                    "const FACE_TAIL = 160;", "换镜双重衰减")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=dim_cross_js))
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=12000)
        page.evaluate("""() => {
          window.__negCross = { samples: [], done: false };
          const tick = () => {
            const e = performance.now() - window.stepStartup.startedAt;
            const f = Number(getComputedStyle(document.querySelector('#startupFace')).opacity);
            const p = Number(getComputedStyle(document.querySelector('#startupPull')).opacity);
            if (e >= window.stepStartup.T.pullAt && e <= window.stepStartup.T.pullAt + window.stepStartup.CROSSFADE) {
              window.__negCross.samples.push(Math.max(f, p));
            }
            if (e >= window.stepStartup.T.pullAt + window.stepStartup.CROSSFADE) { window.__negCross.done = true; return; }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        page.wait_for_function("() => window.__negCross.done", timeout=5000)
        samples = page.evaluate("window.__negCross.samples")
        report.add("反面对照：换镜双重衰减会被两层不透明度断言拦下",
                   bool(samples) and min(samples) < .95, minMax=round(min(samples), 3) if samples else None)
    finally:
        context.close(); watch.clear()

    # 24) 交棒 ended：模拟旧设计到点就交棒，并把视频放慢，ended 断言必须失败。
    early_handoff_js = replace_required(js_source, "pullVideo.playbackRate = RATE;",
                                        "pullVideo.playbackRate = 0.5;", "交棒前放慢拉远")
    early_handoff_js = replace_required(
        early_handoff_js, "    if (!pullVideo.ended) {\n      failPull();\n      return;\n    }\n",
        "", "交棒 ended 守卫")
    early_handoff_js = replace_required(
        early_handoff_js, "    if (!currentRun(runId) || !usePull || pull.hidden || !pullVideo.ended || handoffStarted) return;",
        "    if (!currentRun(runId) || !usePull || pull.hidden || handoffStarted) return;", "提交 ended 守卫")
    early_handoff_js = replace_required(
        early_handoff_js, "    at(T.pullOut[0] - T.pullAt, waitForPullEnd);",
        "    at(T.pullOut[0] - T.pullAt, beginHandoff);", "到点直接交棒")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=early_handoff_js))
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=15000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：未 ended 就交棒会被 ended 断言拦下",
                   info["handoffStarted"] and not info["pull"]["ended"], pull=info["pull"])
    finally:
        context.close(); watch.clear()

    # 25) 拉远 object-fit 改回 cover：补丁要作用到真实元素的计算样式上，主像素断言（水印底边位置）必须失败。
    cover_css = replace_required(css_source, "object-fit: fill;", "object-fit: cover;", "拉远 object-fit")
    context, page = patched_page(css=cover_css)
    try:
        page.goto(url, wait_until="load")
        t = page.evaluate("window.stepStartup.T")
        page.wait_for_function("(x) => performance.now() - window.stepStartup.startedAt >= x",
                               arg=t["pullOut"][0] - 150, timeout=15000)
        bounds = capture_pull_content(page, "negative-pull-cover")
        object_fit = page.evaluate("() => getComputedStyle(document.querySelector('#startupPullVideo')).objectFit")
        report.add("反面对照：拉远改回 cover 会被水印底边像素断言拦下（计算样式读到 cover，主像素断言失败）",
                   object_fit == "cover" and not bounds["ok"] and bounds["bboxOk"] and not bounds["markOk"],
                   objectFit=object_fit, bounds=bounds)
    finally:
        context.close(); watch.clear()

    # 26) 静态图尚未解码就置 ready：旧语义会被延迟放行用例拦下。
    early_ready_js = replace_required(
        panel_source,
        "residentReady = false;\n      residentStable = false;\n      still.hidden = false;\n      readyWithStill();",
        "residentReady = true;\n      residentStable = true;\n      still.hidden = false;\n      readyWithStill();",
        "静态图提前就绪")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/panel.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=early_ready_js))
    page.route("**/assets/idle.meta.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=""))
    pending_still = []
    page.route("**/assets/character.webp", lambda route: pending_still.append(route))
    try:
        page.goto(url + "?startup=0", wait_until="domcontentloaded")
        page.wait_for_timeout(400)
        ready = page.evaluate("window.stepStage.residentReady")
        report.add("反面对照：静态图未解码就置 ready 会被延迟放行断言拦下", ready,
                   residentReady=ready, pending=len(pending_still))
    finally:
        for route in pending_still:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 27) 常驻视频挂起时仍按视频 META 落点：末帧会对不上实际显示的静态立绘。
    wrong_meta_js = replace_required(js_source, "stage.displayMeta", "stage.meta", "交棒使用视频 META")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=wrong_meta_js))
    pending_idle = []
    page.route("**/assets/idle.webm", lambda route: pending_idle.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=20000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        a, b = info["idleFigure"], info["pullFigure"]
        aligned = all(near(a[k], b[k], 2) for k in ("l", "t", "w", "h")) \
            and near(a["l"] + a["w"], b["l"] + b["w"], 2)
        report.add("反面对照：常驻挂起时仍按视频 META 落点会被静态立绘对齐断言拦下",
                   not aligned, idle=a, pull=b, usesDisplayedStill=uses_displayed_still_meta(info))
    finally:
        for route in pending_idle:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 32) displayedRect 的 contain 换算：故意改成 max，独立内容矩形与静态落点断言都必须失败。
    wrong_rect_js = replace_required(
        panel_source,
        "const scale = Math.min(r.width / still.naturalWidth, r.height / still.naturalHeight);",
        "const scale = Math.max(r.width / still.naturalWidth, r.height / still.naturalHeight);",
        "displayedRect contain 换算")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/panel.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=wrong_rect_js))
    pending_idle = []
    page.route("**/assets/idle.webm", lambda route: pending_idle.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=20000, polling="raf")
        info = page.evaluate(STARTUP_PROBE)
        a, b = expected_still_figure(info), info["pullFigure"]
        aligned = all(near(a[k], b[k], 2) for k in ("l", "t", "w", "h")) \
            and near(a["l"] + a["w"], b["l"] + b["w"], 2)
        report.add("反面对照：displayedRect contain 换算写错会被独立内容矩形/落点断言拦下",
                   not displayed_still_rect_ok(info) and not aligned,
                   displayRect=info["displayRect"], expectedRect=info["expectedDisplayRect"],
                   errorCss=info["displayRectErrorCss"], idle=a, pull=b)
    finally:
        for route in pending_idle:
            try:
                route.abort()
            except Exception:
                pass
        context.close(); watch.clear()

    # 28) 重播不把焦点移到跳过：会被重播焦点断言拦下。
    no_replay_focus_js = replace_required(
        js_source, "if (running) skip.focus({ preventScroll: true });",
        "if (false) skip.focus({ preventScroll: true });", "重播焦点")
    context, page = patched_page(js=no_replay_focus_js)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=6000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        previous = page.evaluate("window.stepStartup.startedAt")
        page.click("#startupReplay")
        page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=3000, polling="raf")
        active = page.evaluate("document.activeElement.id")
        report.add("反面对照：重播不聚焦跳过会被焦点断言拦下", active != "startupSkip", activeElement=active)
    finally:
        context.close(); watch.clear()

    # 28b) 按钮 Escape：退回旧 guard，重播后焦点在跳过上时 Escape 必须失效。
    blocked_escape_js = replace_required(
        js_source,
        '    if (event.target instanceof Element && event.target.closest("input, textarea")) return;\n'
        '    if (event.target instanceof Element && event.target.closest("button")\n'
        '      && (event.key === "Enter" || event.key === " ")) return;\n',
        '    if (event.target instanceof Element && event.target.closest("input, textarea, button")) return;\n',
        "按钮 Escape 旧 guard")
    context, page = patched_page(js=blocked_escape_js)
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 1000", timeout=8000)
        page.click("#startupSkip")
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=3000, polling="raf")
        previous = page.evaluate("window.stepStartup.startedAt")
        page.click("#startupReplay")
        page.wait_for_function("(old) => window.stepStartup.startedAt > old", arg=previous, timeout=3000, polling="raf")
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)
        info = page.evaluate(STARTUP_PROBE)
        report.add("反面对照：按钮 Escape 被旧 guard 拦下会被跳过断言抓住",
                   info["starting"] and not info["startupHidden"], starting=info["starting"],
                   startupHidden=info["startupHidden"], activeElement=info["activeElement"])
    finally:
        context.close(); watch.clear()

    # 29) 自然结束不归还焦点：启动层隐藏后焦点会掉到 body。
    no_final_focus_js = replace_required(
        js_source,
        "    if (restoreFocus || focusInStartup) {\n"
        "      if (host && host.focusReplay) host.focusReplay(restoreFocus);\n"
        "      else replay.focus({ preventScroll: true });\n"
        "    }\n",
        "    if (restoreFocus) {\n"
        "      if (host && host.focusReplay) host.focusReplay(restoreFocus);\n"
        "      else replay.focus({ preventScroll: true });\n"
        "    }\n",
        "自然结束焦点")
    context, page = patched_page(js=no_final_focus_js)
    try:
        page.goto(url, wait_until="load")
        page.focus("#startupSkip")
        page.evaluate("window.stepStartup.finalState()")
        active = page.evaluate("document.activeElement.id")
        report.add("反面对照：自然结束不归还焦点会被启动层焦点断言拦下",
                   active != "startupReplay", activeElement=active)
    finally:
        context.close(); watch.clear()

    # 30) 拉远晚结束但不后移后续组：欢迎语和结束至少一项必须失败。
    late_js = replace_required(js_source, "pullVideo.playbackRate = RATE;",
                               "pullVideo.playbackRate = 1.1875;", "晚结束反面对照")
    no_shift_js = replace_required(late_js, "if (lateness > 40) schedulePostPull(lateness);",
                                   "if (false) schedulePostPull(lateness);", "不后移后续组")
    timing, errors = run_late_pull(browser, url, watch, no_shift_js)
    report.add("反面对照：拉远晚结束但不后移会被欢迎语/柔光/结束时序断言拦下",
               not late_pull_timing_ok(timing), timing=timing, errors=errors)

    # 31) META 停顿期重规划提前滑动：会被 450ms 停帧断言拦下。
    early_move_js = replace_required(
        js_source, "delay = Math.max(0, moveStart - elapsed());", "delay = 0;", "停顿期重规划")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=early_move_js))
    try:
        page.goto(url, wait_until="load")
        pull_at = page.evaluate("window.stepStartup.T.pullAt")
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=12000)
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                               arg=pull_at + 100, timeout=5000)
        before = page.evaluate("""() => { const r = document.querySelector('#startupPull').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height }; }""")
        page.evaluate("() => dispatchEvent(new CustomEvent('stepcode:meta', { detail: { reason: 'negative' } }))")
        page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                               arg=pull_at + 300, timeout=5000)
        after = page.evaluate("""() => { const r = document.querySelector('#startupPull').getBoundingClientRect();
          return { l:r.left, t:r.top, w:r.width, h:r.height }; }""")
        drift = max(abs(before[k] - after[k]) for k in before)
        report.add("反面对照：META 停顿期重规划提前滑动会被停帧断言拦下",
                   drift > 0.6, drift=round(drift, 3), before=before, after=after)
    finally:
        context.close(); watch.clear()

    # 33) 交棒重规划丢回调：META 监听退回不携带 handoffDone，ended+80ms 用例必须无法完成交棒。
    lost_handoff_js = replace_required(
        js_source, "retargetPull(ms, handoffDone);", "retargetPull();", "交棒重规划丢失回调")
    rec, completed, info = run_handoff_meta_retarget(browser, url, watch, lost_handoff_js)
    report.add("反面对照：交棒重规划不携带回调会被 ended+80ms 用例拦下",
               not completed and 60 <= rec["delta"] <= 120 and not rec["handoffStartedAtDispatch"]
               and not info["pull"]["hidden"], dispatch=rec, completed=completed, pull=info["pull"])

    # 34) 交棒柔光：只隐藏 scheduleHandoffBridge() 里的柔光，实际逐帧可见性断言必须失败。
    hidden_bridge_js = replace_required(
        js_source,
        "    placeGlow(bridge, { l: r.left, t: r.top, r: r.right, b: r.bottom });\n    bridge.hidden = false;",
        "    placeGlow(bridge, { l: r.left, t: r.top, r: r.right, b: r.bottom });\n    bridge.hidden = true;",
        "隐藏交棒柔光")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.route("**/startup.js", lambda route: route.fulfill(
        status=200, content_type="application/javascript", body=hidden_bridge_js))
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=12000)
        page.evaluate("""() => {
          window.__negHandoffBridge = { samples: [], done: false };
          const tick = () => {
            const p = document.querySelector('#startupPull'), f = document.querySelector('#figure');
            const b = document.querySelector('#startupBridge');
            window.__negHandoffBridge.samples.push({ t: performance.now() - window.stepStartup.startedAt,
              pull: Number(getComputedStyle(p).opacity), figure: Number(getComputedStyle(f).opacity),
              hidden: b.hidden, opacity: Number(getComputedStyle(b).opacity) });
            if (p.hidden && Number(getComputedStyle(f).opacity) > .99) {
              window.__negHandoffBridge.done = true; return;
            }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        page.wait_for_function("() => window.__negHandoffBridge.done", timeout=5000, polling="raf")
        samples = page.evaluate("window.__negHandoffBridge.samples")
        handoff_at = page.evaluate("window.stepStartup.handoffAt")
        fade_starts = [x["t"] for x in samples if x["t"] >= handoff_at - 100 and x["pull"] < .999]
        fade_start = min(fade_starts) if fade_starts else None
        window_samples = [x for x in samples if fade_start is not None and abs(x["t"] - fade_start) <= 60]
        overlap = [x for x in samples if fade_start is not None and not x["hidden"] and x["opacity"] >= .2
                   and 0 < x["pull"] < 1 and fade_start <= x["t"] <= fade_start + 160]
        visible = any(not x["hidden"] and x["opacity"] >= .2 for x in window_samples)
        report.add("反面对照：隐藏交棒柔光会被实际交棒窗口逐帧断言拦下",
                   not (visible and bool(overlap)), handoffAt=round(handoff_at, 1),
                   renderedFadeStart=round(fade_start, 1) if fade_start is not None else None,
                   maxOpacity=round(max((x["opacity"] for x in window_samples), default=0), 3),
                   visible=visible, overlapSamples=len(overlap))
    finally:
        context.close(); watch.clear()

    # 9) 交叠亮度：把旧卡淡出拉长到整个交叉淡化，制造双重衰减，录屏曲线必须跌破 85%。
    dim_js = replace_required(js_source, "const FACE_TAIL = 60;",
                              "const FACE_TAIL = 160;", "亮度反面对照淡出")
    dim_js = replace_required(dim_js, 'duration: CROSSFADE, easing: "cubic-bezier(.3,.6,.4,1)"',
                              'duration: CROSSFADE, easing: "linear"', "亮度反面对照缓动")
    dim_js = replace_required(dim_js, "{ opacity: 0.32, offset: 0.45 }",
                              "{ opacity: 0, offset: 0.45 }", "亮度反面对照柔光")
    negative = Report()
    luminance_curve(browser, url, watch, (1440, 900), "negative-luminance", negative, patched_js=dim_js)
    # 按字段认行，不按下标：luminance_curve 先报几何那一行，再报亮度曲线
    row = next(r for r in negative.rows if "steady" in r)
    geometry = next(r for r in negative.rows if "firstPadRow" in r)
    report.add("反面对照：交叠先暗后亮会被亮度曲线拦下", not row["ok"] and geometry["ok"],
               steady=row["steady"], min=row["min"], minRatio=row["minRatio"], curve=row["curve"],
               firstPadRow=geometry["firstPadRow"])

    # 10) 录屏几何。亮度按页面坐标裁人像卡来量，而页面在录屏帧里的缩放不能假设（窗口内容区和视口不一致时页面被缩小：
    #     窗口比视口高、视口比窗口的最小宽度窄都会）。默认窗口下量一遍，再换三种窗口各量一遍，都走 luminance_curve 的完整路径：
    #     a. 量具自检（窗口拉高 → 右侧有灰边；窗口等比放大 → 没有灰边）：按色块量到的缩放换算裁区之后，亮度读数和默认窗口下一致；
    #     b. 灵敏度：同一段「窗口拉高」的录屏，不按缩放换算、直接按页面坐标裁，人像卡停稳那段的亮度明显更低；
    #     c. 窗口压矮时底部灰边压进人像卡，几何那一行必须判不过
    probe_ctx = browser.new_context(no_viewport=True)
    chrome_h = probe_ctx.new_page().evaluate("() => outerHeight - innerHeight")
    probe_ctx.close()
    runs = {}
    for tag, bounds in (("default", None), ("tall", {"width": 1440, "height": 1020}), ("short", {"width": 1440, "height": 760}),
                        ("upscale", {"width": 1600, "height": 996 + chrome_h})):
        rep = Report()
        luminance_curve(browser, url, watch, (1440, 900), f"window-{tag}", rep, window_bounds=bounds)
        runs[tag] = {"geo": next(r for r in rep.rows if "sentinel" in r), "curve": next(r for r in rep.rows if "steady" in r)}
    card = round(min(0.57 * 900, 0.78 * 1440))
    base_geo, base = runs["default"]["geo"], runs["default"]["curve"]
    report.add("录屏几何对照的基线：默认窗口下几何行和亮度行都合格", base_geo["ok"] and base["ok"],
               scale=base_geo.get("scale"), firstPadRow=base_geo["firstPadRow"], crop=base_geo.get("crop"),
               steady=base["steady"], minRatio=base["minRatio"])
    # 「场景造出来了」单独判：窗口尺寸被忽略或被钳制时，对照会退化成默认窗口，读数当然和基线一致——那不算自检通过
    scenes = {
        "tall": lambda g: 0.9 < g.get("scale", 1) < 0.97 and g["rightPad"] > 0 and g["leftPad"] == 0,
        "upscale": lambda g: 0.88 <= g.get("scale", 1) <= 0.92 and g["rightPad"] == 0 and g["leftPad"] == 0,
    }
    for tag, name in (("tall", "拉高（右侧有灰边）"), ("upscale", "等比放大（裁区不碰灰边）")):
        geo, curve = runs[tag]["geo"], runs[tag]["curve"]
        scene = scenes[tag](geo)
        report.add(f"量具自检：窗口{name}时录屏几何照样量得出，亮度读数和默认窗口一致（稳态 4% 以内、最低比值 0.03 以内）",
                   scene and base_geo["ok"] and base["ok"] and geo["ok"] and curve["ok"]
                   and abs(curve["steady"] - base["steady"]) <= base["steady"] * 0.04
                   and abs(curve["minRatio"] - base["minRatio"]) <= 0.03,
                   scene=scene, scale=geo.get("scale"), leftPad=geo["leftPad"], rightPad=geo["rightPad"],
                   firstPadRow=geo["firstPadRow"], crop=geo.get("crop"),
                   steady=curve["steady"], baseSteady=base["steady"], minRatio=curve["minRatio"], baseMinRatio=base["minRatio"])

    def plateau(series):
        """人像卡停稳那一段（页面时钟 4.0–4.8 秒；换镜在 5.2 秒前后）每帧亮度的平均值。对齐方式同 luminance_curve：
        首次明显亮起的那一帧对齐页面时钟 60ms。"""
        pts, means, _ = series
        anchor = pts[int(np.flatnonzero(means > 8)[0])]
        return float(np.mean([float(m) for p, m in zip(pts, means) if 4.0 <= p - anchor + 0.06 <= 4.8]))

    geo = runs["tall"]["geo"]
    mapped = plateau(card_luminance_series(runs["tall"]["curve"]["video"], *geo["crop"]))
    naive = plateau(card_luminance_series(runs["tall"]["curve"]["video"], (1440 - card) // 2, (900 - card) // 2, card))
    report.add("灵敏度对照：窗口拉高的录屏不按量到的缩放换算裁区，量到的人像卡亮度明显偏低（低 3% 以上）",
               mapped > 0 and naive < mapped * 0.97, mapped=round(mapped, 2), naive=round(naive, 2),
               ratio=round(naive / mapped, 4) if mapped else None)
    geo = runs["short"]["geo"]
    scene = abs(geo.get("scale", 0) - 1) <= 0.01 and geo["leftPad"] == 0 and geo["rightPad"] == 0 \
        and geo["firstPadRow"] < (900 - card) // 2 + card
    report.add("反面对照：窗口压矮时底部灰边压进人像卡，几何那一行判不过",
               scene and not geo["ok"] and "压进了底部灰边" in geo["reason"], scene=scene, reason=geo["reason"],
               firstPadRow=geo["firstPadRow"], crop=geo.get("crop"), scale=geo.get("scale"))


def extras(browser, url, watch, report):
    # 减少动态效果：不接视频，直接进终态显示静态图。不带 ?startup=0，测的才是"只开了系统设置"这条分支
    context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    page = watch.watch(context.new_page())
    page.goto(url, wait_until="load")
    page.wait_for_timeout(1000)
    info = page.evaluate(REDUCED_PROBE)
    reduced_ok = ((not info["starting"]) and info["startupHidden"] and info["figureVideoHidden"]
                  and (not info["stillHidden"]) and info["stillWidth"] > 0 and info["pullHidden"]
                  and info["bridgeHidden"] and info["settleHidden"] and info["sweepDisplay"] == "none"
                  and all(c["opacity"] == 1 and c["transform"] == "none" and c["filter"] == "none"
                          for c in info["charStyles"])
                  and info["mark"]["opacity"] == 1 and info["mark"]["ruleScale"] == 1
                  and all(c["opacity"] == 1 and c["transform"] == "none" and c["filter"] == "none"
                          for c in info["mark"]["charStyles"]) and not watch.all)
    report.add("减少动态效果时新动画直接呈现终态并退回静态图", reduced_ok,
               state=info, errors=list(watch.all))
    context.close()
    watch.clear()

    # file:// 直接打开：wake 在停帧前、pull 与 idle 都实际推进过。
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
    page.goto(FILE_URL, wait_until="load")
    page.wait_for_function("() => { const v = document.querySelector('#startupFaceVideo'); return !v.paused && v.currentTime > .3; }", timeout=10000)
    face_file = page.evaluate(STARTUP_PROBE)["faceVideo"]
    page.wait_for_function("() => { const v = document.querySelector('#startupPullVideo'); return !document.querySelector('#startupPull').hidden && !v.paused && v.currentTime > .3; }", timeout=15000)
    pull_file = page.evaluate(STARTUP_PROBE)["pull"]
    page.wait_for_function("() => { const v = document.querySelector('#figureVideo'); return !v.hidden && !v.paused && v.currentTime > .3; }", timeout=15000)
    idle_file = page.evaluate(STARTUP_PROBE)["figureVideo"]
    report.add("file:// 直接打开三个视频都实际在播",
               all(not x["paused"] and x["t"] > .3 and x["w"] > 0 for x in (face_file, pull_file, idle_file)) and not watch.all,
               faceVideo=face_file, figureVideo=idle_file, pull=pull_file, errors=list(watch.all))
    page.close()
    watch.clear()

    # 常驻视频缺失：回落静态立绘。被拦截的资源必然在控制台留一条加载失败，属预期，只看有没有未捕获异常
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.route("**/assets/idle.webm", lambda route: route.abort())
    page.goto(url + "?startup=0", wait_until="load")
    page.wait_for_timeout(2000)
    info = page.evaluate(FALLBACK_PROBE)
    report.add("常驻视频缺失时回落静态立绘",
               info["figureVideoHidden"] and (not info["stillHidden"]) and info["stillWidth"] > 0 and not watch.page_errors,
               state=info, errors=list(watch.page_errors))
    page.close()
    watch.clear()

    # 常驻视频缺失、拉远正常：交棒要对齐的是静态立绘的几何，不能按视频的几何对完再跳一下
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.route("**/assets/idle.webm", lambda route: route.abort())
    page.goto(url, wait_until="load")
    page.wait_for_function("() => window.stepStartup.handoffStarted", timeout=20000)
    info = page.evaluate(STARTUP_PROBE)
    a, b = expected_still_figure(info), info["pullFigure"]
    # 两个包围盒都是从 window.stepStage.meta 算的，META 没换成静态立绘的几何也照样相等，所以要另找依据
    report.add("常驻视频缺失时面板用的几何就是静态立绘的",
               uses_still_meta(info), meta=info["meta"], still=info["stillSize"])
    report.add("常驻视频缺失时拉远末帧对齐的是静态立绘",
               info["figureVideo"]["hidden"] and (not info["stillHidden"]) and displayed_still_rect_ok(info)
               and all(near(a[k], b[k], 2) for k in ("l", "t", "w", "h"))
               and near(a["l"] + a["w"], b["l"] + b["w"], 2) and not watch.page_errors,
               idle=a, pull=b, displayRect=info["displayRect"], expectedRect=info["expectedDisplayRect"],
               errors=list(watch.page_errors))
    page.close()
    watch.clear()

    # 常驻视频和拉远视频都缺失：假拉远（人像卡缩到头部）要落到静态立绘的头上。
    # 卡片还没缩到位就开始淡出了，按时刻取样量不到落点，把"缩小"这条动画拨到终点再量
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.route("**/assets/idle.webm", lambda route: route.abort())
    page.route("**/assets/pull.webm", lambda route: route.abort())
    page.goto(url, wait_until="load")
    timeline = page.evaluate("window.stepStartup.T")
    page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=timeline["pullAt"] + 300, timeout=15000)
    page.evaluate("""() => {
      // 人像卡上只动 transform 的那条动画就是"缩小"（浮现那条还动透明度，退场那条只动透明度）；
      // getKeyframes() 给每个关键帧另外带着 offset / easing / composite / computedOffset 四个字段，不算属性
      const props = (a) => { const k = a.effect.getKeyframes()[0] || {};
        return Object.keys(k).filter((p) => !['easing', 'offset', 'computedOffset', 'composite'].includes(p)).join(); };
      const anim = document.getAnimations().find((a) => a.effect.target.id === 'startupFace' && props(a) === 'transform'
        && a.playState === 'running' && a.effect.getTiming().duration === 3300);
      anim.pause();
      anim.currentTime = anim.effect.getTiming().delay + anim.effect.getTiming().duration;
    }""")
    page.evaluate("() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    info = page.evaluate(STARTUP_PROBE)
    a, b = info["faces"]["before"], info["idleFace"]
    report.add("常驻视频与拉远视频都缺失时假拉远落到静态立绘的头上",
               info["figureVideo"]["hidden"] and (not info["stillHidden"]) and info["pull"]["hidden"]
               and near(a["x"], b["x"], 6) and near(a["y"], b["y"], 6) and 0.97 < b["eye"] / a["eye"] < 1.03
               and not watch.page_errors, card=a, still=b, errors=list(watch.page_errors))
    page.close()
    watch.clear()

    # 拉远视频播到一半失败：拉远卡溶接退场，常驻角色现身。原定在拉远末尾的那次全身淡入不能再触发，
    # 否则已经现身的角色会从透明重新淡入一遍（闪一下）。中途失败用派发 error 事件模拟
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.goto(url, wait_until="load")
    timeline = page.evaluate("window.stepStartup.T")
    page.wait_for_function(
        "() => { const v = document.querySelector('#startupPullVideo'); return !v.paused && v.currentTime > 0.5; }", timeout=15000)
    page.evaluate("() => document.querySelector('#startupPullVideo').dispatchEvent(new Event('error'))")
    page.wait_for_timeout(700)
    info = page.evaluate(STARTUP_PROBE)
    report.add("拉远播到一半失败时拉远卡溶接退场、常驻角色现身",
               info["pull"]["hidden"] and float(info["figure"]) >= 0.99 and not watch.page_errors,
               pull=info["pull"], figure=info["figure"], errors=list(watch.page_errors))
    page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                           arg=timeline["figureIn"][0] + 250, timeout=15000)
    page.evaluate("() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    info = page.evaluate(STARTUP_PROBE)
    report.add("拉远中途失败后全身不再闪一下", float(info["figure"]) >= 0.99, figure=info["figure"])
    page.close()
    watch.clear()

    # 同一个失败落在全身淡入到一半的时候（拉远末尾那 0.3 秒）：拉远卡用 400ms 溶接退场（不是一帧藏起），
    # 常驻角色从当前的样子接着淡入，不能掉回全透明
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.goto(url, wait_until="load")
    try:
        page.wait_for_function(
            "() => { const v = Number(getComputedStyle(document.querySelector('#figure')).opacity); return v > 0.2 && v < 0.6; }",
            timeout=20000, polling="raf")
        ok = True
    except PWTimeout:
        ok = False
    info = page.evaluate("""async () => {
      const fig = document.getElementById('figure'), pull = document.getElementById('startupPull');
      const rect = (el) => { const r = el.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; };
      const before = Number(getComputedStyle(fig).opacity), pullBefore = rect(pull);
      document.querySelector('#startupPullVideo').dispatchEvent(new Event('error'));
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      return { before, after: Number(getComputedStyle(fig).opacity), hidden: pull.hidden,
               pullOpacity: Number(getComputedStyle(pull).opacity),
               pullJump: Math.max(...rect(pull).map((v, i) => Math.abs(v - pullBefore[i]))) };
    }""")
    final = {}
    if ok:
        page.wait_for_function("() => document.getElementById('startupPull').hidden", timeout=3000, polling="raf")
        final = page.evaluate("""() => ({ figure: Number(getComputedStyle(document.getElementById('figure')).opacity),
          hidden: document.getElementById('startupPull').hidden })""")
    report.add("拉远在交棒途中失败时拉远卡溶接退场、全身从当前样子接着淡入",
               ok and not info["hidden"] and info["pullOpacity"] >= .8 and info["pullJump"] <= 2
               and info["after"] >= info["before"] - 0.02
               and final.get("hidden") and final.get("figure", 0) >= .99, **info, final=final)
    page.close()
    watch.clear()

    # 拉远视频第一次是真的加载失败（请求被拦掉，视频元素上留下失败状态，上面派发事件的用例留不下它）：
    # 跳过后重播要重新加载，恢复真拉远。不重新加载的话到点还是没准备好，会走假拉远、拉远卡始终不出现。
    # 倍速也要复查：重新加载会把它重置回 1，而时间线是按 1.25 倍速算的，1 倍速播完之前卡片就淡出了
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    block = {"pull": True}
    page.route("**/assets/pull.webm", lambda route: route.abort() if block["pull"] else route.continue_())
    page.goto(url, wait_until="load")
    page.wait_for_function("() => Boolean(document.querySelector('#startupPullVideo').error)", timeout=10000)
    page.click("#startupSkip")
    block["pull"] = False
    page.click("#startupReplay")
    try:
        page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=9000, polling="raf")
        page.wait_for_function("() => { const v = document.querySelector('#startupPullVideo'); return !v.paused && v.currentTime > 0; }",
                               timeout=3000, polling="raf")
        shown = True
    except PWTimeout:
        shown = False
    info = page.evaluate(STARTUP_PROBE)
    report.add("拉远视频加载失败后重播会重新加载、恢复真拉远",
               shown and info["pull"]["ready"] >= 2 and (not info["pull"]["paused"]) and info["pull"]["rate"] > 1,
               pull=info["pull"], errors=list(watch.page_errors))
    page.close()
    watch.clear()

    # 特写视频缺失：开场用静态特写把睁眼补上，拉远照常从静态特写的脸接过去
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.route("**/assets/wake.webm", lambda route: route.abort())
    page.goto(url, wait_until="load")
    page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 3600", timeout=15000)
    info = page.evaluate(STARTUP_PROBE)
    report.add("特写视频缺失时用静态特写睁眼",
               info["faceVideo"]["hidden"] and float(info["faceOpen"]) >= 0.99 and info["starting"] and not watch.page_errors,
               faceOpen=info["faceOpen"], faceVideo=info["faceVideo"], errors=list(watch.page_errors))
    watch.clear()
    page.wait_for_function("() => !document.querySelector('#startupPull').hidden", timeout=8000)
    info = page.evaluate(STARTUP_PROBE)
    a, b = info["faces"]["before"], info["faces"]["after"]
    report.add("特写视频缺失时拉远从静态特写的脸接过去",
               near(a["x"], b["x"], 6) and near(a["y"], b["y"], 6) and 0.9 < b["eye"] / a["eye"] < 1.1
               and not watch.page_errors, before=a, after=b, errors=list(watch.page_errors))
    page.close()
    watch.clear()

    # 拉远视频缺失：回落成人像卡缩到立绘头部位置。被拦截的资源会在控制台留一条加载失败，属预期
    page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}))
    page.route("**/assets/pull.webm", lambda route: route.abort())
    page.goto(url, wait_until="load")
    timeline = page.evaluate("window.stepStartup.T")
    # 假拉远的第一帧必须接上停留推近的 1.02，不能跳回 1。
    page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                           arg=timeline["pullAt"] - 80, timeout=15000)
    before = page.evaluate(STARTUP_PROBE)["faceScale"]
    page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t",
                           arg=timeline["pullAt"] + 80, timeout=15000)
    after = page.evaluate(STARTUP_PROBE)["faceScale"]
    report.add("拉远视频缺失时假拉远从 1.02 接续、无缩放跳变",
               before >= 1.018 and after >= 1.018 and abs(after - before) < 0.002,
               before=before, after=after)
    # 取人像卡淡出之前的一刻：它应该已经缩小了很多，全身也已经在往里淡入
    page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=timeline["faceOut"][0] - 300, timeout=15000)
    info = page.evaluate(STARTUP_PROBE)
    face_width = info["faceRect"]["r"] - info["faceRect"]["l"]
    start_width = 0.78 * min(info["vh"], info["vw"])
    report.add("拉远视频缺失时回落人像卡缩放",
               info["pull"]["hidden"] and float(info["face"]) > 0.5 and face_width < 0.5 * start_width
               and float(info["figure"]) > 0 and not watch.page_errors,
               pull=info["pull"], face=info["face"], faceWidth=round(face_width, 1), startWidth=round(start_width, 1),
               figure=info["figure"], errors=list(watch.page_errors))
    watch.clear()
    page.wait_for_function("(t) => performance.now() - window.stepStartup.startedAt >= t", arg=timeline["end"] + 800, timeout=30000)
    info = page.evaluate(STARTUP_PROBE)
    report.add("拉远视频缺失时启动仍能进入终态",
               (not info["starting"]) and info["startupHidden"] and info["figure"] == "1.00" and not watch.page_errors,
               row=info, errors=list(watch.page_errors))
    page.close()
    watch.clear()


def fulfill_range(route, data):
    # 本机 http.server 不支持 Range；替身按浏览器的 Range 请求返回 206，currentTime 才可寻址
    value = route.request.headers.get("range", "bytes=0-")
    spec = value.split("=", 1)[-1]
    if spec.startswith("-"):
        start = max(0, len(data) - int(spec[1:] or 0))
        end = len(data) - 1
    else:
        parts = spec.split("-", 1)
        start = int(parts[0] or 0)
        end = int(parts[1]) if len(parts) > 1 and parts[1] else len(data) - 1
    end = min(end, len(data) - 1)
    body = data[start:end + 1]
    route.fulfill(status=206, body=body, headers={
        "Content-Type": "video/webm",
        "Content-Length": str(len(body)),
        "Content-Range": f"bytes {start}-{end}/{len(data)}",
        "Accept-Ranges": "bytes",
    })


def block_state_meta(page):
    """把页面自带的 assets/<状态>.meta.js 换成空脚本。

    真实状态片接进来以后，页面会自己加载这份元数据，把注入的替身盖掉；用替身的几组用例
    （故意错开的面部锚点、带 loop 段的 think）要的是替身，所以把真实元数据换掉。用空脚本
    而不是直接掐掉请求，是为了让「无元数据」那组用例的「控制台没有错误」仍然成立。"""
    for name in ("think", "done", "error"):
        page.route(f"**/assets/{name}.meta.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=""))


def state_page(browser, url, watch, *, meta=True, routes=True, reduced=False, startup=False, block=(), block_idle=False,
               real_meta=False, real_audio=False):
    context = browser.new_context(
        viewport={"width": 1440, "height": 900},
        reduced_motion="reduce" if reduced else "no-preference",
    )
    page = watch.watch(context.new_page(), real_audio=real_audio)
    if real_audio:
        page.add_init_script(f"({AUDIO_RECORDER})()")
    if meta:
        page.add_init_script(STATE_META_INIT)
    if not real_meta:
        block_state_meta(page)
    if routes:
        clip_bytes = STANDIN_CLIP.read_bytes()

        def fulfill_clip(route):
            fulfill_range(route, clip_bytes)

        for name in ("think", "done", "error"):
            if name in block:
                page.route(f"**/assets/{name}.webm", lambda route: route.abort())
            else:
                page.route(f"**/assets/{name}.webm", fulfill_clip)
    if block_idle:
        page.route("**/assets/idle.webm", lambda route: route.abort())
    page.goto(url + ("" if startup else "?startup=0"), wait_until="load")
    return context, page


def wait_clip(page, name, timeout=6000):
    page.wait_for_function("""(name) => {
      const el = document.querySelector(`.stage__clip[data-state="${name}"]`);
      const v = el && el.querySelector('video');
      return el && !el.hidden && Number(getComputedStyle(el).opacity) >= 0.99
        && v && !v.paused && v.readyState >= 2;
    }""", arg=name, timeout=timeout, polling="raf")


def matches_meta(clip):
    """加载进来的片子和页面给它的元数据对得上：画幅、时长（帧数 / 帧率）。
    只能用在真实素材组：替身的元数据照抄了替身片（留档的旧待机片）的画幅和帧数，在替身上恒为真。"""
    v, m = clip["video"], clip["frame"]
    return m is not None and v["w"] == m["w"] and v["h"] == m["h"] and abs(v["duration"] - m["seconds"]) < 0.1


# 状态片层的淡出是 Element.animate 做的。把它在创建那一刻截住、当场量完再暂停：量的是它是从片子的哪一刻开始的、
# 透明度在起点/中点/终点各是多少。按帧去追一条 200ms 的动画，机器一忙就漏采
FADE_RECORDER = """([name, ms]) => {
  if (!window.__fadeRec) {
    const animate = Element.prototype.animate;
    window.__fadeRec = { armed: null, entry: null };
    Element.prototype.animate = function (keyframes, options) {
      const anim = animate.call(this, keyframes, options);
      const rec = window.__fadeRec, want = rec.armed;
      if (want && this.classList.contains('stage__clip') && this.dataset.state === want.name && options
          && options.duration === want.ms && Number(keyframes[keyframes.length - 1].opacity) === 0) {
        rec.armed = null;
        const video = this.querySelector('video');
        const read = (t) => { anim.currentTime = t; return Number(getComputedStyle(this).opacity); };
        rec.entry = { anim, at: video.currentTime, duration: video.duration,
                      samples: [read(0), read(options.duration / 2), read(options.duration)] };
        anim.pause();
        anim.currentTime = 0;
      }
      return anim;
    };
  }
  window.__fadeRec.armed = { name, ms };
  window.__fadeRec.entry = null;
}"""


RESIDENT_FADE_RECORDER = """() => {
  if (window.__residentFadeRecorderInstalled) return;
  window.__residentFadeRecorderInstalled = true;
  window.__residentFadeRec = { entry: null };
  const animate = Element.prototype.animate;
  Element.prototype.animate = function (keyframes, options) {
    const anim = animate.call(this, keyframes, options);
    if (this.id === 'figureVideo' && options && options.duration === 240 && !window.__residentFadeRec.entry) {
      window.__residentFadeRec.entry = { anim, keyframes, options };
      anim.pause();
      anim.currentTime = 0;
    }
    return anim;
  };
}"""


def arm_resident_fade(page):
    page.evaluate(RESIDENT_FADE_RECORDER)


def read_resident_fade(page, timeout=3000):
    try:
        page.wait_for_function("() => Boolean(window.__residentFadeRec && window.__residentFadeRec.entry)",
                               timeout=timeout, polling="raf")
    except PWTimeout:
        return None
    return page.evaluate("() => { const e = window.__residentFadeRec.entry; return { duration: e.options.duration, easing: e.options.easing, keyframes: e.keyframes }; }")


def arm_fade(page, name, ms=200):
    """下一条在这个状态片层上、时长 ms 的淡出，一创建就量完并暂停，等 release_fade 放行。"""
    page.evaluate(FADE_RECORDER, arg=[name, ms])


def read_fade(page, timeout):
    """等那条淡出被截住，返回量到的读数（没等到返回 None）。"""
    try:
        page.wait_for_function("() => Boolean(window.__fadeRec.entry)", timeout=timeout, polling="raf")
    except PWTimeout:
        page.evaluate("() => { window.__fadeRec.armed = null; }")
        return None
    entry = page.evaluate("() => window.__fadeRec.entry")
    return {k: entry[k] for k in ("at", "duration", "samples")}


def release_fade(page):
    """读完把淡出从头放完，页面照常走后面的流程（淡完该做的事在它的 onfinish 里）。"""
    page.evaluate("""() => {
      const e = window.__fadeRec.entry;
      if (e && e.anim && e.anim.playState !== 'idle') { e.anim.currentTime = 0; e.anim.play(); }
    }""")


def fades_out(fade):
    """截住的那条淡出：透明度从看得见一路降到 0。"""
    o = fade and fade["samples"]
    return bool(fade) and o[0] >= 0.9 and o[0] > o[1] > o[2] and o[2] <= 0.05


def enter_once(page, name):
    """进入一次性状态（done / error），返回 setState 的结果；等层出来后记住这片子和进入状态的时刻。"""
    page.evaluate("() => { window.__onceAt = performance.now(); }")
    result = page.evaluate(f"window.stepStage.setState('{name}')")
    wait_clip(page, name)
    page.evaluate(f"() => {{ window.__onceVideo = document.querySelector('.stage__clip[data-state={name}] video'); }}")
    return result


def once_tail(page):
    """回待机那一刻片子的读数：播到哪了、片长、从进入状态过了多久。"""
    return page.evaluate("""() => {
      const v = window.__onceVideo;
      return { t: v.currentTime, duration: v.duration, elapsed: Math.round(performance.now() - window.__onceAt) };
    }""")


def played_to_end(tail):
    """回待机那一刻片子已经在片尾，而且是在片尾之后不久：距进入状态的时间落在
    [max(片长 − 250ms, min(2300ms, 片长)), 片长 + 1000ms] 之内。
    2200ms 的限时返回到点时片子还没到片尾；保险丝要到片长 + 1500ms 才切；播到一半被切走的读数两头都不满足。"""
    played, elapsed = tail["duration"] * 1000, tail["elapsed"]
    return tail["duration"] - tail["t"] <= 0.1 and max(played - 250, min(2300, played)) <= elapsed <= played + 1000


def hold_until_ended(page, timeout=3000):
    """淡出被截住（暂停）期间等视频播到结尾，读那一刻淡出动画和状态还在不在。"""
    try:
        page.wait_for_function("() => window.__onceVideo.ended", timeout=timeout, polling="raf")
    except PWTimeout:
        return None
    return page.evaluate("""() => {
      const e = window.__fadeRec.entry, anim = e && e.anim;
      return anim ? { playState: anim.playState, state: window.stepStage.state } : null;
    }""")


def states(browser, url, watch, report):
    """状态机、状态片对位/循环/回落、启动延后、减少动态效果与演示控件。"""
    watch.clear()
    context, page = state_page(browser, url, watch)
    try:
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 默认 idle、待命、无可见状态片",
                   info["state"] == "idle" and info["dataState"] == "idle"
                   and info["status"] == "待命" and not info["visible"], state=info)
        report.add("state 默认待机按钮 aria-pressed=true",
                   info["buttons"] == [
                       {"state": "idle", "pressed": "true"},
                       {"state": "think", "pressed": "false"},
                       {"state": "done", "pressed": "false"},
                       {"state": "error", "pressed": "false"},
                   ], buttons=info["buttons"])
        repeated = page.evaluate("window.stepStage.setState('idle')")
        report.add("state 重复 setState(idle) 无操作并返回 idle",
                   repeated == "idle" and page.evaluate("window.stepStage.state") == "idle", result=repeated)

        result = page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        clip = info["visible"][0]
        face, base = clip["face"], info["baseFace"]
        report.add("state think 返回 think、状态灯与 data-state 同步",
                   result == "think" and info["state"] == "think" and info["dataState"] == "think"
                   and info["status"] == "思考中", result=result, state=info["state"], status=info["status"])
        report.add("state think 层可见、在播、video.loop=false",
                   clip["state"] == "think" and not clip["video"]["paused"] and not clip["video"]["loop"], clip=clip)
        report.add("state think 替身脸与常驻脸同位同大小",
                   near(face["x"], base["x"], 2) and near(face["y"], base["y"], 2)
                   and 0.98 < face["eye"] / base["eye"] < 1.02, clipFace=face, idleFace=base)
        report.add("state think 常驻视频仍在播",
                   not info["idleVideo"]["hidden"] and not info["idleVideo"]["paused"]
                   and info["idleVideo"]["ready"] >= 2 and info["idleVideo"]["w"] > 0, video=info["idleVideo"])
        report.add("state think 层与画面框完整在视口内",
                   inside(clip["rect"], info["vw"], info["vh"]) and inside(info["figure"], info["vw"], info["vh"]),
                   clip=clip["rect"], figure=info["figure"])
        report.add("state think 阶梯周期切到 3.2s", abs(float(info["stairPeriod"][:-1]) - 3.2) < 0.01,
                   period=info["stairPeriod"])

        page.evaluate("() => { document.querySelector('.stage__clip[data-state=think] video').currentTime = 3.95; }")
        # 回跳应当在跨过 4.0s 的下一帧就发生；只靠「播完再兜底回跳」要 0.7 秒以后才会落到同一位置，
        # 所以等待窗口收到 0.4 秒
        page.wait_for_function("""() => {
          const v = document.querySelector('.stage__clip[data-state=think] video');
          return v.currentTime >= 1 && v.currentTime < 1.5;
        }""", timeout=400, polling="raf")
        report.add("state think 按元数据 loop 回跳", True)

        arm_fade(page, "think", 350)
        result = page.evaluate("window.stepStage.setState('idle')")
        fading = read_fade(page, 1500)
        report.add("state think→idle 层淡出：透明度一路降到 0", fades_out(fading), sample=fading)
        release_fade(page)
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=think]').hidden",
                               timeout=2000, polling="raf")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state idle 淡出 think 层并恢复待命",
                   result == "idle" and info["state"] == "idle" and info["status"] == "待命"
                   and not info["visible"], state=info["state"], status=info["status"])

        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        for name, label in (("done", "完成"), ("error", "出错了")):
            result = enter_once(page, name)
            two_frames(page)
            info = page.evaluate(STATE_PROBE)
            clip = info["visible"][0]
            duration = clip["video"]["duration"]
            report.add(f"state {name} 返回状态、状态灯同步、层在播且不循环",
                       result == name and info["state"] == name and info["dataState"] == name
                       and info["status"] == label and clip["state"] == name
                       and not clip["video"]["paused"] and not clip["video"]["loop"],
                       result=result, status=info["status"], clip=clip)
            arm_fade(page, name)
            fade = read_fade(page, int(duration * 1000) + 700)
            report.add(f"state {name} 播完前 0.2s 内开始淡出",
                       fade is not None and 0 < fade["duration"] - fade["at"] <= 0.35,
                       duration=duration, sample=fade)
            report.add(f"state {name} 淡出：透明度一路降到 0", fades_out(fade), sample=fade)
            # 淡出被截住（暂停）期间视频播到了结尾：进行中的淡出不能被 ended 撤掉，状态要等它走完
            held = hold_until_ended(page)
            report.add(f"state {name} 视频播到片尾时不撤掉进行中的淡出、状态保持",
                       held is not None and held["playState"] == "paused" and held["state"] == name, sample=held)
            release_fade(page)
            page.wait_for_function("() => window.stepStage.state === 'idle'",
                                   timeout=int(duration * 1000) + 700, polling="raf")
            two_frames(page)
            tail = once_tail(page)
            info = page.evaluate(STATE_PROBE)
            report.add(f"state {name} 视频播完自动回 idle、层隐藏、状态灯待命",
                       info["state"] == "idle" and info["status"] == "待命" and not info["visible"], state=info)
            report.add(f"state {name} 回待机那一刻片子已播到片尾", played_to_end(tail), **tail)

        page.evaluate("window.stepStage.setState('think')")
        page.wait_for_timeout(400)
        page.evaluate("window.stepStage.setState('done')")
        page.wait_for_timeout(400)
        page.evaluate("window.stepStage.setState('idle')")
        page.wait_for_function("() => !document.querySelector('.stage__clip:not([hidden])')",
                               timeout=3000, polling="raf")
        info = page.evaluate(STATE_PROBE)
        report.add("state think → done → idle 连续切换无残留层",
                   info["state"] == "idle" and info["dataState"] == "idle" and not info["visible"], state=info)

        watch.clear()
        before = page.evaluate("window.stepStage.state")
        result = page.evaluate("window.stepStage.setState('not-a-state')")
        after = page.evaluate("window.stepStage.state")
        report.add("state 无效名字返回 null、状态不变、无 console error",
                   result is None and before == after == "idle" and not watch.all,
                   result=result, before=before, after=after, errors=list(watch.all))

        page.evaluate("window.dispatchEvent(new CustomEvent('stepcode:state', { detail: { state: 'think' } }))")
        page.wait_for_function("() => window.stepStage.state === 'think'", timeout=2000, polling="raf")
        report.add("state stepcode:state 事件接口生效", True)

        for name in ("idle", "think", "done", "error"):
            page.click(f".wb__state[data-state='{name}']")
            current = page.evaluate("window.stepStage.state")
            pressed = page.get_attribute(f".wb__state[data-state='{name}']", "aria-pressed")
            report.add(f"state 演示按钮 {name} 同步状态与 aria-pressed",
                       current == name and pressed == "true", state=current, pressed=pressed)
        page.evaluate("window.stepStage.setState('idle')")

        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        for w, h in SIZES:
            page.set_viewport_size({"width": w, "height": h})
            two_frames(page)
            info = page.evaluate(STATE_PROBE)
            wb, row, fig = info["workbench"], info["states"], info["figure"]
            clip = info["visible"][0]
            report.add(f"state {w}x{h} 演示状态行不溢出",
                       inside(row, w, h) and row["l"] >= wb["l"] - 0.5 and row["r"] <= wb["r"] + 0.5
                       and row["t"] >= wb["t"] - 0.5 and row["b"] <= wb["b"] + 0.5, row=row, workbench=wb)
            report.add(f"state {w}x{h} 工作台完整在视口内", inside(wb, w, h), workbench=wb)
            report.add(f"state {w}x{h} 角色不压工作台", not overlaps(fig, wb), figure=fig, workbench=wb)
            report.add(f"state {w}x{h} 状态片整幅画面在视口内", inside(clip["rect"], w, h), clip=clip["rect"])
        report.add("state 主用例全程无未捕获异常或非预期控制台错误", not watch.all, errors=list(watch.all))
    finally:
        context.close()
        watch.clear()

    # 启动期间：think/idle 记下，done/error 丢弃
    context, page = state_page(browser, url, watch, startup=True)
    try:
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 2000", timeout=6000)
        result = page.evaluate("window.stepStage.setState('think')")
        info = page.evaluate(STATE_PROBE)
        report.add("state 启动期间 think 返回 null 且 data-state 保持 idle",
                   result is None and info["dataState"] == "idle" and info["status"] == "待命", result=result, state=info)
        page.click("#startupSkip")
        page.wait_for_function("() => window.stepStage.state === 'think'", timeout=3000, polling="raf")
        report.add("state 启动结束后补播记下的 think", True)
    finally:
        context.close()
        watch.clear()

    context, page = state_page(browser, url, watch, startup=True)
    try:
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 2000", timeout=6000)
        result = page.evaluate("window.stepStage.setState('done')")
        page.click("#startupSkip")
        page.wait_for_function("() => !document.documentElement.classList.contains('is-starting')", timeout=3000)
        page.wait_for_timeout(1000)
        info = page.evaluate(STATE_PROBE)
        report.add("state 启动期间 done 丢弃、跳过后仍 idle 且无状态片",
                   result is None and info["state"] == "idle" and info["dataState"] == "idle" and not info["visible"],
                   result=result, state=info)
    finally:
        context.close()
        watch.clear()

    # 启动早跳过 + 立刻切 think：常驻 idle 尚未放行时，状态片不能先出现在空底上
    watch.clear()
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.add_init_script(STATE_META_INIT)
    block_state_meta(page)
    clip_bytes = STANDIN_CLIP.read_bytes()
    page.route("**/assets/think.webm", lambda route: fulfill_range(route, clip_bytes))
    pending_idle = []
    page.route("**/assets/idle.webm", lambda route: pending_idle.append(route))
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("""() => {
          const v = document.querySelector('.stage__clip[data-state=think] video');
          return v && v.readyState >= 2;
        }""", timeout=6000)
        page.wait_for_function("() => performance.now() - window.stepStartup.startedAt >= 2000", timeout=6000)
        for _ in range(40):
            if pending_idle:
                break
            page.wait_for_timeout(50)
        page.click("#startupSkip")
        result = page.evaluate("window.stepStage.setState('think')")
        page.wait_for_timeout(500)
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        think = next((c for c in info["clips"] if c["state"] == "think"), None)
        report.add("state 启动早跳过且常驻视频未就绪时 think 层保持隐藏",
                   result == "think" and think is not None and think["hidden"],
                   result=result, clip=think, pendingIdle=len(pending_idle))
        if pending_idle:
            fulfill_range(pending_idle.pop(0), clip_bytes)
        wait_clip(page, "think")
        report.add("state 常驻视频放行后 think 层补播", True)
    finally:
        context.close()
        watch.clear()

    # 没有元数据：只有代码层反馈
    context, page = state_page(browser, url, watch, meta=False, routes=False)
    try:
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        page.evaluate("window.stepStage.setState('think')")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 无元数据时 think 只改状态灯与 data-state",
                   info["state"] == "think" and info["dataState"] == "think" and info["status"] == "思考中"
                   and info["clipCount"] == 0 and not info["idleVideo"]["paused"] and not watch.all,
                   state=info, errors=list(watch.all))
        # 思考是持续状态：没有片子也保持到外部改状态为止（回待机会让状态灯在任务没结束时显示「待命」）
        page.wait_for_timeout(2600)
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 无元数据时 think 保持为持续状态、不自己回待机",
                   info["state"] == "think" and info["dataState"] == "think" and info["status"] == "思考中"
                   and not info["visible"] and not watch.all, state=info["state"], errors=list(watch.all))
        page.evaluate("window.stepStage.setState('idle')")
        page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=2000, polling="raf")
        report.add("state 无元数据时 setState('idle') 回待机", True)
    finally:
        context.close()
        watch.clear()

    # 有元数据但视频 404：废弃层，控制台加载失败属预期
    context, page = state_page(browser, url, watch, block=("think",))
    try:
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        page.evaluate("window.stepStage.setState('think')")
        page.wait_for_timeout(600)
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 状态片 404 时隐藏废弃、状态灯照常生效、无未捕获异常",
                   info["state"] == "think" and info["status"] == "思考中" and not info["visible"]
                   and not watch.page_errors, state=info, console=list(watch.console), errors=list(watch.page_errors))
        page.wait_for_timeout(2600)
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 思考片 404 后保持思考（持续状态、只留代码层反馈）、不自己回待机",
                   info["state"] == "think" and info["status"] == "思考中" and info["dataState"] == "think"
                   and not info["visible"], state=info)
        page.evaluate("window.stepStage.setState('idle')")
        page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=2000, polling="raf")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 思考片 404 后 setState('idle') 正常回待机",
                   info["state"] == "idle" and info["status"] == "待命", state=info["state"])
    finally:
        context.close()
        watch.clear()

    # 状态片播到一半失败（向视频元素派发 error 事件模拟）：思考保持，一次性状态按「没有素材」2200ms 回待机
    context, page = state_page(browser, url, watch)
    try:
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        page.evaluate("() => document.querySelector('.stage__clip[data-state=think] video').dispatchEvent(new Event('error'))")
        page.wait_for_function("() => !document.querySelector('.stage__clip[data-state=think]')", timeout=2000, polling="raf")
        page.wait_for_timeout(2600)
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 思考片中途失败时废弃该层、保持思考、无未捕获异常",
                   info["state"] == "think" and info["status"] == "思考中" and not info["visible"]
                   and not watch.page_errors, state=info, errors=list(watch.page_errors))
        page.evaluate("window.stepStage.setState('idle')")
        page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=2000, polling="raf")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 思考片中途失败后 setState('idle') 回待机",
                   info["state"] == "idle" and not info["visible"], state=info["state"])

        started = page.evaluate("() => performance.now()")
        page.evaluate("window.stepStage.setState('done')")
        wait_clip(page, "done")
        page.evaluate("() => document.querySelector('.stage__clip[data-state=done] video').dispatchEvent(new Event('error'))")
        page.wait_for_function("() => !document.querySelector('.stage__clip[data-state=done]')", timeout=2000, polling="raf")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 完成片中途失败时废弃该层、状态灯照常、无未捕获异常",
                   info["state"] == "done" and info["status"] == "完成" and not info["visible"]
                   and not watch.page_errors, state=info, errors=list(watch.page_errors))
        page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=3000, polling="raf")
        elapsed = page.evaluate("(s) => Math.round(performance.now() - s)", arg=started)
        # 片子在播，兜底的保险丝要 6 秒以后才到点；只有限时返回生效才会落在 2200ms 附近
        report.add("state 完成片中途失败后按「没有素材」从进入状态算起 2200ms 回 idle", 2000 <= elapsed <= 2900, elapsed=elapsed)
    finally:
        context.close()
        watch.clear()

    # 减少动态效果：不创建状态片，不闪光；一次性状态仍 2200ms 回 idle
    context, page = state_page(browser, url, watch, reduced=True, startup=True)
    try:
        page.wait_for_function("() => document.querySelector('#startup').hidden", timeout=5000)
        page.evaluate("window.stepStage.setState('think')")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 减少动态效果下 think 只更新 UI 且不创建状态片",
                   info["state"] == "think" and info["status"] == "思考中" and info["clipCount"] == 0,
                   state=info)
        started = page.evaluate("() => performance.now()")
        page.evaluate("window.stepStage.setState('done')")
        page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=3000, polling="raf")
        elapsed = page.evaluate("(s) => Math.round(performance.now() - s)", arg=started)
        report.add("state 减少动态效果下 done 仍在 2200ms 后回 idle", 2000 <= elapsed <= 2900, elapsed=elapsed)
    finally:
        context.close()
        watch.clear()

    # 常驻视频回落静态立绘后，状态片按当前 META 重新对位
    context, page = state_page(browser, url, watch, block_idle=True)
    try:
        page.wait_for_function("""() => {
          const v = document.querySelector('#figureVideo');
          const img = document.querySelector('#figure img');
          return v.hidden && !img.hidden && img.naturalWidth > 0;
        }""", timeout=10000)
        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        clip = info["visible"][0]
        face, base = clip["face"], info["baseFace"]
        # 状态片的脸和常驻角色的脸都是从同一份 META 算的，所以另外要求 META 已经换成静态立绘的几何
        report.add("state 常驻视频回落后面板用的几何就是静态立绘的", uses_still_meta(info),
                   meta=info["meta"], still=info["stillSize"])
        report.add("state 常驻视频回落后状态片按静态立绘重新对位",
                   near(face["x"], base["x"], 2) and near(face["y"], base["y"], 2)
                   and 0.98 < face["eye"] / base["eye"] < 1.02 and not watch.page_errors,
                   clipFace=face, idleFace=base, errors=list(watch.page_errors))
    finally:
        context.close()
        watch.clear()

    # 一次性状态的片子来得很晚（进入状态 2.5 秒后才放行）：层先不出现，到了再从头播完才回待机。
    # 保险丝按起播时刻重排过；按进入状态起算的话，片子会在播到 3.7 秒时被切走
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.add_init_script(STATE_META_INIT)
    block_state_meta(page)
    clip_bytes = STANDIN_CLIP.read_bytes()
    for name in ("think", "error"):
        page.route(f"**/assets/{name}.webm", lambda route: fulfill_range(route, clip_bytes))
    pending_done = []

    def hold_done(route):
        pending_done.append(route)

    page.route("**/assets/done.webm", hold_done)
    try:
        page.goto(url + "?startup=0", wait_until="load")
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        page.evaluate("window.stepStage.setState('done')")
        page.wait_for_timeout(2500)
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        report.add("state 完成片还没加载好时状态保持、层不出现",
                   info["state"] == "done" and info["status"] == "完成" and not info["visible"], state=info["state"])
        page.unroute("**/assets/done.webm", hold_done)
        page.route("**/assets/done.webm", lambda route: fulfill_range(route, clip_bytes))
        released = page.evaluate("() => performance.now()")
        for route in pending_done:
            fulfill_range(route, clip_bytes)
        wait_clip(page, "done", timeout=6000)
        page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=8000, polling="raf")
        played = page.evaluate("(t) => Math.round(performance.now() - t)", arg=released)
        # 替身片 56 帧 / 12fps = 4.67 秒，播完前 0.2 秒开始淡出；被保险丝提前切走的话只有 3.7 秒左右
        report.add("state 完成片来得很晚也从头播完再回待机", 4400 <= played <= 5400, played=played,
                   pending=len(pending_done))
    finally:
        context.close()
        watch.clear()

    # 真实思考片：不注入替身、不拦素材，走页面自己的 assets/think.meta.js + think.webm
    context, page = state_page(browser, url, watch, meta=False, routes=False, real_meta=True)
    try:
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        clip = info["visible"][0]
        face, base = clip["face"], info["baseFace"]
        # 真实素材的锚点几乎和待机片一样，这两条对位检查的判别力有限（error 的锚点和待机片完全相同，对位是恒等），
        # 它们是「素材已接入、几何算得出」的哨兵；真正验证对位公式的是上面锚点故意错开的替身组
        report.add("真实 think 片已接入、在播、整条循环",
                   clip["state"] == "think" and matches_meta(clip) and clip["video"]["loop"]
                   and not clip["video"]["paused"], clip=clip)
        # 替身用例的锚点是故意错开的，对位靠补偿；真实 think 片的锚点 y 比待机片低 0.002（1440x900 下约 1.7px），
        # 不补偿会超出 1px 的容差
        report.add("真实 think 片的面部锚点与常驻角色对位（1px 内）",
                   near(face["x"], base["x"], 1) and near(face["y"], base["y"], 1)
                   and 0.98 < face["eye"] / base["eye"] < 1.02, clipFace=face, idleFace=base)
        report.add("真实 think 片整幅画面在视口内", inside(clip["rect"], info["vw"], info["vh"]), clip=clip["rect"])
        page.evaluate("(t) => { document.querySelector('.stage__clip[data-state=think] video').currentTime = t; }",
                      arg=clip["video"]["duration"] - 0.3)
        page.wait_for_function("""() => {
          const v = document.querySelector('.stage__clip[data-state=think] video');
          return !v.paused && v.currentTime < 1.2;
        }""", timeout=2500, polling="raf")
        report.add("真实 think 片播到结尾自动回到开头继续播", True)

        arm_fade(page, "think", 350)
        page.evaluate("window.stepStage.setState('idle')")
        fading = read_fade(page, 1500)
        report.add("真实 think 片 → idle 层淡出：透明度一路降到 0", fades_out(fading), sample=fading)
        release_fade(page)
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=think]').hidden",
                               timeout=2000, polling="raf")
        info = page.evaluate(STATE_PROBE)
        report.add("真实 think 片淡出后回 idle、状态灯待命",
                   info["state"] == "idle" and info["status"] == "待命" and not info["visible"], state=info["state"])

        for name in ("error", "done"):
            enter_once(page, name)
            two_frames(page)
            info = page.evaluate(STATE_PROBE)
            clip = info["visible"][0]
            face, base = clip["face"], info["baseFace"]
            report.add(f"真实 {name} 片已接入、在播、不循环",
                       clip["state"] == name and matches_meta(clip) and not clip["video"]["loop"]
                       and not clip["video"]["paused"], clip=clip)
            same = "（1px 内，锚点相同故为恒等）" if name == "error" else "（1px 内）"
            report.add(f"真实 {name} 片的面部锚点与常驻角色对位" + same,
                       near(face["x"], base["x"], 1) and near(face["y"], base["y"], 1)
                       and 0.98 < face["eye"] / base["eye"] < 1.02, clipFace=face, idleFace=base)
            report.add(f"真实 {name} 片整幅画面在视口内", inside(clip["rect"], info["vw"], info["vh"]), clip=clip["rect"])
            page.wait_for_function("() => window.stepStage.state === 'idle'",
                                   timeout=int(clip["video"]["duration"] * 1000) + 3000, polling="raf")
            two_frames(page)
            tail = once_tail(page)
            info = page.evaluate(STATE_PROBE)
            report.add(f"真实 {name} 片播完自动回 idle、层隐藏、状态灯待命",
                       info["state"] == "idle" and info["status"] == "待命" and not info["visible"], state=info["state"])
            # 「播完自动回」光看回到 idle 是不够的：片子中途出错、限时返回先到，也会回到 idle
            report.add(f"真实 {name} 片是播到片尾才回的 idle", played_to_end(tail), **tail)
        report.add("真实状态片用例全程无未捕获异常或非预期控制台错误", not watch.all, errors=list(watch.all))
    finally:
        context.close()
        watch.clear()

    # file:// 直接打开时真实状态片也要能播（元数据用 <script> 引入就是为了这条路）
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    try:
        page.goto(FILE_URL + "?startup=0", wait_until="load")
        page.wait_for_function(
            "() => { const v = document.querySelector('#figureVideo'); return window.stepStage.residentStable && (v.hidden || v.readyState >= 2); }",
            timeout=15000,
        )
        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        clip = info["visible"][0]
        report.add("file:// 直接打开时真实 think 片在播",
                   clip["state"] == "think" and matches_meta(clip) and not clip["video"]["paused"]
                   and not info["idleVideo"]["paused"] and not watch.all,
                   clip=clip, errors=list(watch.all))
        page.evaluate("window.stepStage.setState('idle')")
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=think]').hidden",
                               timeout=2000, polling="raf")
        page.evaluate("window.stepStage.setState('done')")
        wait_clip(page, "done")
        two_frames(page)
        info = page.evaluate(STATE_PROBE)
        clip = info["visible"][0]
        report.add("file:// 直接打开时真实 done 片在播",
                   clip["state"] == "done" and matches_meta(clip) and not clip["video"]["paused"]
                   and not info["idleVideo"]["paused"] and not watch.all,
                   clip=clip, errors=list(watch.all))
    finally:
        context.close()
        watch.clear()


# ── 状态片上屏的节奏与帧率 ────────────────────────────────────────────────
# 截图和状态断言看不出「画面在不在动」：这一组量的是帧。起因是待机片在播时再直接显示第二条视频（状态片），页面主线程
# 会被浏览器限到 15fps 且回不来（和层在哪、有没有滤镜无关），状态片自己还丢帧。所以状态片的画面走画布，这一组守着：
# 帧率、解码节奏、「状态片的视频元素没有直接显示」、画布上确实是状态片的画面。状态片显示时常驻角色已让位，
# 待机视频的不透明度是 0，不能再把「画面上直接显示着待机片」当作状态片在播的条件。
PACE_FPS_MIN = 45            # 主线程帧率下限（rAF 每秒回调数）：正常 60，被限速时 15
PACE_GAP_MAX_MS = 50         # 最长的一次帧间隔
PACE_DECODED = (15, 21)      # 1.5 秒里解码出的源帧数（12fps → 18）
PACE_PIXEL_TIME = 1.25       # 像素检查停在哪一刻（秒）：思考片播到这一刻就暂停，参照素材里对应的这一帧（和任何一帧待机片都差 25 级以上）
PACE_PIXEL_NEAR = 1          # 按暂停那一刻换算的帧号，和画布上画面对得上的那一帧最多差几帧
PACE_PIXEL_SAME = 4.0        # 同一帧的两种上屏方式（画布 / 视频元素直接显示）在人物内部的平均差上限
PACE_PIXEL_REF = 6.0         # 画布上的画面和素材里这一帧（解码后铺到同一矩形）的平均差上限
PACE_PIXEL_DIFF = 12.0       # 画布上没画（底下是背景，待机视频已让到状态片底下）时，和素材里这一帧的平均差下限
PACE_PIXEL_BLUR = 1.5        # 截图和参照帧比之前两边做的高斯低通（像素）：各自经过的缩放滤波不一样，只比画面内容和颜色，不比边缘
PACE_STEPS = (15, 21)         # 1.5 秒里画面换了几次（12fps → 18）：视频当前帧每个 rAF 画一次（先清空）读回来，和上一帧不同就算换了一次
ZONE_FRAME_NEAR = 1           # 画布上的画面是哪一帧：按暂停时刻换算的帧号和对得上的那一帧最多差几帧
ZONE_OPAQUE_A = 0.5           # 不透明区：画布和素材的透明度平均差上限
ZONE_OPAQUE_RGB = 5.0         # 不透明区：RGB 平均差上限（视频解码出来的和 libvpx 解码出来的本来就差一级多）
ZONE_FRINGE_A = 10.0          # 半透明的边缘：透明度平均差（带符号）的绝对值上限——往旧画面上叠会让它高出一百多
ZONE_FRINGE_PREMUL = 3.0      # 半透明的边缘：预乘颜色的平均差上限（低透明度像素的直色读数不稳，按预乘比）
ZONE_FRINGE_SOLID = 500       # 半透明的边缘里被画成全不透明的像素数上限——往旧画面上叠时是上万个
ZONE_GHOST = 500              # 素材全透明、画布上却有值的像素数上限——不清空时留着以前帧的画面，是两万到五万个

PACING_INIT = r"""() => {
  const scratch = document.createElement('canvas');
  scratch.width = 24; scratch.height = 36;
  window.__pace = { on: false, ts: [], decoded: [], steps: [], sel: '#figureVideo', skipMode: false, skipPhase: false, hash: 0,
    ctx: scratch.getContext('2d', { willReadFrequently: true }) };
  const tick = (ts) => {
    const s = window.__pace;
    if (s.on) {
      s.ts.push(ts);
      const v = document.querySelector(s.sel);
      if (v && v.getVideoPlaybackQuality) s.decoded.push(v.getVideoPlaybackQuality().totalVideoFrames);
      // 视频当前这一帧画到小块 CPU 画布上（先清空，不然是往上叠），读数的哈希和上一量到的不同就算画面换了一次。
      // 同一源帧连着读，读数完全相同；每帧读一次的开销量不出来（主线程仍是 60fps）
      const c = s.ctx;
      c.clearRect(0, 0, 24, 36); c.drawImage(v, 0, 0, 24, 36);
      const d = c.getImageData(0, 0, 24, 36).data;
      let h = 2166136261;
      for (let i = 0; i < d.length; i++) { h ^= d[i]; h = Math.imul(h, 16777619) >>> 0; }
      if (h !== s.hash) {
        const first = !s.hash;
        s.hash = h;
        if (!first) {
          s.skipPhase = !s.skipPhase;
          // skipMode 是量具自检：隔一次换帧才记一次
          if (!(s.skipMode && s.skipPhase)) s.steps.push(ts);
        }
      }
    }
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
  // 此刻真正画在画面上的视频元素：自己和祖先都显示着、透明度不为 0、盒子有面积
  window.__paintedVideos = () => [...document.querySelectorAll('video')].filter((v) => {
    if (v.closest('[hidden]')) return false;
    for (let e = v; e && e.nodeType === 1; e = e.parentElement) {
      const st = getComputedStyle(e);
      if (st.visibility === 'hidden' || st.display === 'none' || Number(st.opacity) === 0) return false;
    }
    const r = v.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }).map((v) => v.id || (v.closest('.stage__clip') || {}).dataset.state);
}"""


def clip_frame_rgba(name, index):
    """素材里第 index 帧（带透明通道），像素检查的参照。"""
    meta = json.loads((ROOT / "assets" / f"{name}.json").read_text(encoding="utf-8"))
    w, h = meta["frame"]["w"], meta["frame"]["h"]
    raw = subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(ROOT / "assets" / f"{name}.webm"),
                          "-vf", f"select=eq(n\\,{index})", "-vsync", "0", "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "rgba", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8)[: w * h * 4].reshape(h, w, 4)


def pacing_page(browser, url, watch, *, css=None, panel_js=None, early=False):
    """真素材、真启动的页面（early=True 用 ?startup=0 直接进终态，反面对照用）。样式和脚本只在内存里替换。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    if css is not None:
        page.route("**/panel.css", lambda route: route.fulfill(status=200, content_type="text/css", body=css))
    if panel_js is not None:
        page.route("**/panel.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=panel_js))
    page.add_init_script(f"({PACING_INIT})()")
    page.goto(url + ("?startup=0" if early else ""), wait_until="load")
    if early:
        page.wait_for_function("() => { const v = document.querySelector('#figureVideo'); return v && v.currentTime > 0.6 && !v.paused; }",
                               timeout=20000)
    else:
        page.wait_for_function("() => window.stepStartup && window.stepStartup.startedAt && !window.stepStartup.running && window.stepStartup.finishedAt > 0",
                               timeout=40000, polling="raf")
    return context, page


def pace_measure(page, sel, ms, skip=False):
    """量 ms 毫秒：主线程每秒多少帧、最长的一次帧间隔、这段时间里 sel 这个视频解码出的源帧数、画面换了几次及最长的一次
    换帧间隔。次数按实际量到的时长（第一帧到最后一帧的 rAF 时间戳之差）折算回 ms 毫秒（decodedRate / stepRate）：帧时长一抖
    窗口就长一截，按原始次数判会误报。skip=True 是量具自检：隔一次换帧才记一次，应当量出「次数减半、间隔翻倍」。"""
    page.evaluate("([sel, skip]) => { const s = window.__pace; s.ts = []; s.decoded = []; s.steps = []; s.hash = 0;"
                  "  s.skipMode = skip; s.skipPhase = false; s.sel = sel; s.on = true; }", [sel, skip])
    page.wait_for_timeout(ms)
    page.evaluate("() => { window.__pace.on = false; }")
    ts, decoded, steps = page.evaluate("() => [window.__pace.ts, window.__pace.decoded, window.__pace.steps]")
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    step_gaps = [b - a for a, b in zip(steps, steps[1:])]
    span = (ts[-1] - ts[0]) if len(ts) > 1 else 0
    decoded_count = decoded[-1] - decoded[0] if len(decoded) > 1 else None
    return {"fps": round(1000 * len(gaps) / sum(gaps), 1) if gaps else 0.0,
            "maxGap": round(max(gaps), 1) if gaps else None, "span": round(span, 1),
            "decoded": decoded_count,
            "decodedRate": round(decoded_count * ms / span, 1) if decoded_count is not None and span > 0 else None,
            "steps": len(steps),
            "stepRate": round(len(steps) * ms / span, 1) if span > 0 else None,
            "stepGapMax": round(max(step_gaps), 1) if step_gaps else None}


def pace_fluid(m):
    """主线程没被限速：帧率够、没有长帧。"""
    return bool(m["fps"] >= PACE_FPS_MIN and m["maxGap"] is not None and m["maxGap"] <= PACE_GAP_MAX_MS)


def pace_decodes(m):
    return m["decodedRate"] is not None and PACE_DECODED[0] <= m["decodedRate"] <= PACE_DECODED[1]


def pace_steps(m):
    """画面按片源节奏在换：折算回 1.5 秒的换帧次数够（成片的连跳会让它掉到 15 以下）。只判次数，不判最长一次的间隔：
    负载高时实测换帧间隔到过 150ms 而次数不少（那一帧只是晚了，没丢），单次连跳的最短间隔（约 150ms）和它分不开。
    stepGapMax 只记录。偶发的一帧连跳次数上看不出来（窗口两头的帧本来就差一帧），这一条拦不住它。"""
    return bool(m["stepRate"] is not None and PACE_STEPS[0] <= m["stepRate"] <= PACE_STEPS[1])


def clip_canvas_pixels(page, name="think"):
    """同一个页面、同一条片子播到 PACE_PIXEL_TIME 停住不动，三种上屏方式各截一张：产品自己的画法（画布）、
    把视频元素临时显示出来（画布藏起来）、画布藏起来（底下是背景，待机视频已让到状态片底下）。只在片子这一帧不透明的像素上比。
    不 seek 去定点：`python3 -m http.server` 不应答 Range 请求，页面自己加载的视频 seekable 只有 [0, 0]，
    currentTime 设成别的时刻会被夹回 0（经 fulfill_range 提供的替身素材和 file:// 不受影响）。所以让片子自己播到
    那一刻，在页面里盯到就暂停；参照帧按暂停后读到的 currentTime 换算，再拿它前后各两帧一起比，按视频元素直接显示的
    那一张认出画面上是哪一帧。三张截图都在待机片暂停之后拍：截视频元素那一张时两条视频同时直接显示，正是会被限速的
    场合，不能让检查自己把页面拖进那个状态；待机片此时已让位，仍把它暂停，避免量具自己改变页面状态。
    返回：停住的时刻和换算出的帧号、最像的那一帧、三种截图相对素材这一帧的平均差、画布对视频元素、画布对「没画」、不透明像素数。"""
    sel = f'.stage__clip[data-state="{name}"]'
    fps = float(json.loads((ROOT / "assets" / f"{name}.json").read_text(encoding="utf-8"))["frame"]["fps"])
    # 在页面里盯着进度、到点就暂停（不受往返延迟影响，免得停到下一帧之后很久）
    page.evaluate("""([sel, until]) => new Promise((resolve) => {
      const v = document.querySelector(sel + ' video');
      const stop = () => { v.pause(); resolve(); };
      if (v.currentTime >= until) { stop(); return; }
      const check = () => { if (v.currentTime >= until) stop(); else requestAnimationFrame(check); };
      requestAnimationFrame(check);
    })""", [sel, PACE_PIXEL_TIME])
    page.wait_for_function("(sel) => { const v = document.querySelector(sel + ' video'); return v.paused && !v.seeking && v.readyState >= 2; }",
                           arg=sel, timeout=5000)
    two_frames(page)
    t = float(page.evaluate("(sel) => document.querySelector(sel + ' video').currentTime", sel))
    index = int(round(t * fps))
    rect = page.evaluate("(sel) => { const r = document.querySelector(sel + ' canvas').getBoundingClientRect();"
                         "  return { l: r.left, t: r.top, w: r.width, h: r.height }; }", sel)
    clip = {"x": rect["l"], "y": rect["t"], "width": rect["w"], "height": rect["h"]}

    def shot():
        return np.asarray(Image.open(io.BytesIO(page.screenshot(clip=clip))).convert("RGB")).astype(np.float64)

    def show(canvas_visible, video_visible):
        page.evaluate("""([sel, c, v]) => {
          document.querySelector(sel + ' canvas').style.visibility = c ? '' : 'hidden';
          document.querySelector(sel + ' video').style.visibility = v ? 'visible' : '';
        }""", [sel, canvas_visible, video_visible])
        two_frames(page)

    shots = {}
    idle = "document.querySelector('#figureVideo')"
    try:
        page.evaluate(f"() => {idle}.pause()")
        page.wait_for_timeout(150)
        shots["canvas"] = shot()
        show(False, True)
        shots["video"] = shot()
        show(False, False)
        shots["blank"] = shot()
        show(True, False)
    finally:
        # 离开时恢复原状：待机片和片子都接着播（片子停在这一帧的话，后面再让它播到某个时刻就会一直等）
        page.evaluate("""([sel, code]) => {
          document.querySelector(sel + ' canvas').style.visibility = '';
          document.querySelector(sel + ' video').style.visibility = '';
          document.querySelector(sel + ' video').play().catch(() => {});
          eval(code).play().catch(() => {});
        }""", [sel, idle])
    size = (shots["canvas"].shape[1], shots["canvas"].shape[0])
    # 换算出的那一帧前后各两帧都解码出来：暂停后读到的 currentTime 和画上那一帧可能差一帧，按画面认
    candidates = [i for i in range(index - 2, index + 3) if i >= 0]
    refs = {i: np.asarray(Image.fromarray(clip_frame_rgba(name, i)).resize(size, Image.BILINEAR)).astype(np.float64)
            for i in candidates}
    if index not in refs:
        raise RuntimeError(f"像素检查停住的时刻不对：{name} 暂停在 {t:.3f} 秒，换算不出第 {index} 帧")

    def diff(a, b, mask):
        return float(np.abs(a[..., :3][mask] - b[..., :3][mask]).mean())

    masks = {i: refs[i][..., 3] >= 251 for i in candidates}

    def calm(arr):
        # 截图和参照帧是三种缩放滤波各自缩出来的（浏览器缩画布纹理、缩视频层，PIL 缩素材帧）：素材比屏上大得多时
        # （882 宽的素材显示在 556 宽的画布上），同一个画面只差缩放方式，边缘上的平均差就有 4～8 级，中位数只有 1；
        # 两边做同一个低通之后对上的帧是 4 级多，隔两帧以上的错帧在 6.5 级以上（相邻一帧 4～6.5，本来就在 ±1 帧的容差里）、
        # 「没画」在一百多级
        return np.asarray(Image.fromarray(arr.clip(0, 255).astype(np.uint8)).filter(
            ImageFilter.GaussianBlur(PACE_PIXEL_BLUR))).astype(np.float64)

    calm_shots = {key: calm(arr) for key, arr in shots.items()}
    calm_refs = {i: calm(arr) for i, arr in refs.items()}
    # 画面上是哪一帧，按视频元素直接显示的那一张认（片子的这一帧在哪儿画都是同一帧；画布上有没有画正是要查的事，
    # 不能拿它当参照）
    best = min(candidates, key=lambda i: diff(calm_shots["video"], calm_refs[i], masks[i]))
    ref, mask = calm_refs[best], masks[best]
    if mask.sum() < 20000:
        raise RuntimeError(f"像素检查的不透明区太小：{name} 第 {best} 帧只有 {int(mask.sum())} 个不透明像素")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    for key, arr in shots.items():
        Image.fromarray(arr.clip(0, 255).astype(np.uint8)).save(EVIDENCE / f"pacing-{name}-{key}.png")
    Image.fromarray(refs[best].clip(0, 255).astype(np.uint8)).save(EVIDENCE / f"pacing-{name}-ref.png")
    calm_canvas, calm_video, calm_blank = calm_shots["canvas"], calm_shots["video"], calm_shots["blank"]

    return {"time": round(t, 4), "index": index, "best": best, "bestDelta": round(diff(calm_canvas, ref, mask), 2),
            "canvasRef": round(diff(calm_canvas, ref, mask), 2), "videoRef": round(diff(calm_video, ref, mask), 2),
            "blankRef": round(diff(calm_blank, ref, mask), 2),
            "canvasVideo": round(diff(calm_canvas, calm_video, mask), 2),
            "canvasBlank": round(diff(calm_canvas, calm_blank, mask), 2), "opaquePixels": int(mask.sum()),
            "blur": PACE_PIXEL_BLUR, "rect": {k: round(v, 1) for k, v in rect.items()}}


def canvas_shows_clip(px):
    """画布上画的是片子播到的这一帧：按暂停那一刻换算出的帧号和画面对得上的那一帧相差不过 PACE_PIXEL_NEAR 帧，
    和素材这一帧对得上，和「没画」对不上。只在片子不透明的像素上比，边缘和透明处它看不见（那两处归
    canvas_frame_zones 管）。"""
    return bool(abs(px["best"] - px["index"]) <= PACE_PIXEL_NEAR and px["canvasRef"] <= PACE_PIXEL_REF
                and px["blankRef"] >= PACE_PIXEL_DIFF)


def canvas_frame_zones(page, name, until):
    """产品自己的画布上的像素对素材解码帧，分三区量：不透明区、半透明的边缘、素材全透明的地方。截图是缩放过的
    （画布 586×880，屏上五百多像素宽），一两个像素宽的边缘比不准，所以直接读画布。片子在页面里播到 until 秒暂停，
    参照帧按暂停后读到的 currentTime 换算，再拿它前后各两帧按不透明区认出画面上是哪一帧。
    画布要是往旧画面上叠（不清空）：边缘的透明度只会越叠越高、最后叠成全不透明，素材全透明的地方留着以前帧的像素。
    返回三区的差和认出的帧号。"""
    sel = f'.stage__clip[data-state="{name}"]'
    reached = page.evaluate("""([sel, until]) => new Promise((resolve) => {
      const v = document.querySelector(sel + ' video');
      const stop = () => { v.pause(); resolve(true); };
      // 片子停着不动就等不到了：4 秒兜底，把「没等到」交给调用方报错
      setTimeout(() => resolve(false), 4000);
      if (v.currentTime >= until) { stop(); return; }
      const check = () => { if (v.currentTime >= until) stop(); else requestAnimationFrame(check); };
      requestAnimationFrame(check);
    })""", [sel, until])
    if not reached:
        raise RuntimeError(f"{name} 这条片子 4 秒内没有播到 {until} 秒（它是不是停着？）")
    page.wait_for_function("(sel) => { const v = document.querySelector(sel + ' video'); return v.paused && !v.seeking && v.readyState >= 2; }",
                           arg=sel, timeout=5000)
    two_frames(page)
    read = page.evaluate("""(sel) => { const layer = document.querySelector(sel);
                         return { t: layer.querySelector('video').currentTime,
                                  png: layer.querySelector('canvas').toDataURL('image/png').split(',')[1] }; }""", sel)
    canvas = np.asarray(Image.open(io.BytesIO(base64.b64decode(read["png"]))).convert("RGBA")).astype(np.float64)
    fps = float(json.loads((ROOT / "assets" / f"{name}.json").read_text(encoding="utf-8"))["frame"]["fps"])
    index = int(round(read["t"] * fps))
    frames = {i: clip_frame_rgba(name, i).astype(np.float64) for i in range(max(0, index - 2), index + 3)}

    def score(f):
        opaque = f[..., 3] >= 251
        return float(np.abs(f[..., :3] - canvas[..., :3])[opaque].mean() + np.abs(f[..., 3] - canvas[..., 3])[opaque].mean())

    best = min(frames, key=lambda i: score(frames[i]))
    f = frames[best]
    src_a, canvas_a = f[..., 3], canvas[..., 3]
    opaque = src_a >= 251
    fringe = (src_a > 0) & (src_a < 251)
    clear = src_a == 0
    premul_src = f[..., :3] * (src_a[..., None] / 255.0)
    premul_canvas = canvas[..., :3] * (canvas_a[..., None] / 255.0)
    return {"time": round(read["t"], 4), "index": index, "best": best,
            "opaqueA": round(float(np.abs(src_a - canvas_a)[opaque].mean()), 3),
            "opaqueRGB": round(float(np.abs(f[..., :3] - canvas[..., :3])[opaque].mean()), 3),
            "fringeA": round(float((canvas_a - src_a)[fringe].mean()), 1),
            "fringePremul": round(float(np.abs(premul_src - premul_canvas)[fringe].mean()), 3),
            "fringeSolid": int((canvas_a[fringe] >= 251).sum()), "fringeN": int(fringe.sum()),
            "ghost": int((canvas_a[clear] > 0).sum()), "clearN": int(clear.sum())}


def canvas_frame_is_clean(z):
    """画布上只有片子的这一帧：不透明区对得上素材，半透明的边缘透明度没有被叠高，素材全透明的地方画布上是空的。"""
    return bool(abs(z["best"] - z["index"]) <= ZONE_FRAME_NEAR and z["opaqueA"] <= ZONE_OPAQUE_A
                and z["opaqueRGB"] <= ZONE_OPAQUE_RGB and abs(z["fringeA"]) <= ZONE_FRINGE_A
                and z["fringePremul"] <= ZONE_FRINGE_PREMUL and z["fringeSolid"] <= ZONE_FRINGE_SOLID
                and z["ghost"] <= ZONE_GHOST)


REVEAL_MATCH = 12.0   # 画布上的画面和某一帧在判别像素上的平均差不超过它就算「是这一帧」（相邻帧之间是 2～5）
REVEAL_CAPTURE = """([state, count]) => {
  const layer = document.querySelector(`.stage__clip[data-state="${state}"]`);
  const video = layer.querySelector('video'), canvas = layer.querySelector('canvas');
  window.__cap = [];
  const t0 = performance.now();
  const step = () => {
    window.__cap.push({ t: Math.round(performance.now() - t0), op: Number(getComputedStyle(layer).opacity),
      ct: video.currentTime, rs: video.readyState, seeking: video.seeking, hidden: layer.hidden,
      png: canvas.toDataURL('image/png').split(',')[1] });
    if (window.__cap.length < count) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
  document.querySelector(`.wb__state[data-state="${state}"]`).click();
}"""


def clip_all_frames(name):
    """素材的全部帧（带透明通道），按帧号排好；一次解码完。"""
    meta = json.loads((ROOT / "assets" / f"{name}.json").read_text(encoding="utf-8"))
    w, h = meta["frame"]["w"], meta["frame"]["h"]
    raw = subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(ROOT / "assets" / f"{name}.webm"),
                          "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "rgba", "-"], capture_output=True, check=True).stdout
    n = len(raw) // (w * h * 4)
    return np.frombuffer(raw, np.uint8)[: n * w * h * 4].reshape(n, h, w, 4)


def canvas_rgba(png_b64):
    return np.asarray(Image.open(io.BytesIO(base64.b64decode(png_b64))).convert("RGBA"))


def reveal_first_frames(page, name, first_ms=1200, count=24):
    """状态片第二次显示的头几帧，画布上是不是上一次显示留下的最后一帧。做法：点一次状态片播 first_ms 毫秒 → 回待机 →
    读画布认出上一次留下的那一帧（素材第几帧）→ 再点一次，从点击那一帧起逐帧读产品画布（toDataURL）、层的不透明度、
    视频的 currentTime / seeking。
    认画面只用「上一次留下的那一帧」和「这一回的头 6 帧」差得开的那些像素（两边都不透明、且两帧相差超过 12 级的像素）：
    画布上是上一回那一帧时它对这些像素的平均差接近 0、是这一回的头几帧时接近 0、两者都不是时两边都很大——不靠 currentTime
    推算（画布上画的是视频已经呈现的那一帧，通常比读到的 currentTime 落后几帧）。
    返回：上一次留下的帧号、逐帧的分类（blank / now / later / stale / unknown）和不透明度、stale 的帧数、其中层已在淡入
    （不透明度 > 0.02）的帧数、now / later 各几帧、最后这一帧是否已经显示出来且是这一回的画面。上一次留下的那一帧认不出来
    （和素材差太多、或离这一回的头几帧太近）时 staleKnown 为假。
    旧帧和「这一回的画面」谁比谁像得多（三倍的余量）就判谁，分不开就记成 unknown；这一回的画面再按最像的是头 6 帧里的
    还是更靠后（第 6 帧之后、比旧帧早）的帧分成 now / later。"""
    sel = f'.stage__clip[data-state="{name}"]'
    fps = float(json.loads((ROOT / "assets" / f"{name}.json").read_text(encoding="utf-8"))["frame"]["fps"])
    page.evaluate("(s) => document.querySelector(`.wb__state[data-state='${s}']`).click()", name)
    page.wait_for_timeout(first_ms)
    page.evaluate("() => document.querySelector(`.wb__state[data-state='idle']`).click()")
    page.wait_for_timeout(700)
    # 等片子停了、层藏了再读画布：暂停之后画布不会再被重画，读到的就是第二次显示开始时它上面留着的东西
    stale = canvas_rgba(page.evaluate("(sel) => document.querySelector(sel + ' canvas').toDataURL('image/png').split(',')[1]", sel))
    stale_ct = float(page.evaluate("(sel) => document.querySelector(sel + ' video').currentTime", sel))
    frames = clip_all_frames(name)
    n = len(frames)
    # 上一次显示留下的那一帧：画布上不透明的像素对素材里最像的那一帧（currentTime 换算出的帧号前后各 6 帧）
    ca = stale[..., 3] >= 251
    guess = min(n - 1, max(0, int(round(stale_ct * fps))))
    best, best_score = None, None
    for k in range(max(0, guess - 6), min(n, guess + 7)):
        m = ca & (frames[k][..., 3] >= 251)
        if m.sum() < 20000:
            continue
        score = float(np.abs(stale[..., :3].astype(np.int16) - frames[k][..., :3].astype(np.int16))[m].mean())
        if best_score is None or score < best_score:
            best, best_score = k, score
    # 判别像素：上一回那一帧和这一回的第 0 帧都不透明、且相差超过 12 级
    both = (stale[..., 3] >= 251) & (frames[0][..., 3] >= 251)
    mask = both & (np.abs(stale[..., :3].astype(np.int16) - frames[0][..., :3].astype(np.int16)).max(axis=2) > 12)
    if best is None or best_score > 6 or best < 6 or int(mask.sum()) < 5000:
        return {"staleFrame": best, "staleScore": None if best_score is None else round(best_score, 2), "staleKnown": False,
                "maskPixels": int(mask.sum()), "frames": [], "staleFrames": None, "staleVisible": None, "later": None,
                "now": None, "unknown": None, "shown": False}

    def score(canvas, k):
        m = mask & (frames[k][..., 3] >= 251)
        if not m.sum():
            return 999.0
        return float(np.abs(canvas[..., :3].astype(np.int16) - frames[k][..., :3].astype(np.int16))[m].mean())

    page.evaluate(REVEAL_CAPTURE, [name, count])
    page.wait_for_function("(n) => window.__cap.length >= n", arg=count, timeout=5000)
    cap = page.evaluate("() => window.__cap")
    # 「更靠后」的帧只算这一回在窗口里播得到的：画布上画的是视频已经呈现的帧，不会比读到的最大 currentTime 更新。
    # reach 是不含在内的上界（候选到 reach − 1 为止）。正反放的素材里旧帧在另一半有一个孪生帧（像素几乎相同），
    # 不设这个上限时旧帧和它分不开，只能记成 unknown
    reach = int(round(max((c["ct"] for c in cap), default=0.0) * fps)) + 1
    page.evaluate("() => document.querySelector(`.wb__state[data-state='idle']`).click()")
    rows = []
    for c in cap:
        im = canvas_rgba(c["png"])
        ds = dn = dl = None          # 三个距离每一帧都先置空：空白帧那一支不算它们，后面统一读
        if int(im[..., 3].max()) == 0:
            kind = "blank"
        else:
            ds = score(im, best)
            dn = min(score(im, k) for k in range(min(6, n)))
            dl = min((score(im, k) for k in range(6, min(best, reach))), default=999.0)
            # 「这一回的画面」= 头 6 帧和「第 6 帧之后、旧帧之前」的帧（窗口被长帧拉长时会出现）里最像的那一帧。
            # 旧帧和这一回的画面谁比谁像得多（三倍的余量）就判谁；分不开——旧帧和后头的某一帧本来就长得像——就是认不出，
            # 不当任何一方的证据。不能先判旧帧再判这一回：后头的某一帧长得像旧帧时会被第一支直接吃成旧帧
            fresh, fresh_kind = min(((dn, "now"), (dl, "later")), key=lambda item: item[0])
            if ds <= REVEAL_MATCH and ds * 3 < fresh:
                kind = "stale"
            elif fresh <= REVEAL_MATCH and fresh * 3 < ds:
                kind = fresh_kind
            else:
                kind = "unknown"
        rows.append({"t": c["t"], "op": round(c["op"], 3), "ct": round(c["ct"], 3), "seeking": c["seeking"], "kind": kind,
                     "dStale": None if ds is None else round(ds, 1), "dNow": None if dn is None else round(dn, 1),
                     "dLater": None if dl is None else round(dl, 1)})
    stale_rows = [r for r in rows if r["kind"] == "stale"]
    return {"staleFrame": best, "staleScore": round(best_score, 2), "staleKnown": True, "maskPixels": int(mask.sum()),
            "frames": rows, "staleFrames": len(stale_rows), "staleVisible": sum(1 for r in stale_rows if r["op"] > 0.02),
            "later": sum(1 for r in rows if r["kind"] == "later"),
            "now": sum(1 for r in rows if r["kind"] == "now"),
            "unknown": sum(1 for r in rows if r["kind"] == "unknown"),
            "shown": bool(rows and rows[-1]["kind"] in ("now", "later") and rows[-1]["op"] > 0.5)}


def state_clip_pacing(browser, url, watch, report):
    """状态片上屏的节奏与帧率。真素材、真启动走一遍：启动后、三个状态里、回待机后、重播后主线程都不被限速；
    状态片按片源的节奏解码；状态片显示时没有状态片的视频元素直接显示（待机视频已让位）；画布上确实是状态片的画面。
    另有四条反面对照（?startup=0 的页面上、内存里替换样式或脚本）：状态片的视频元素也直接显示 → 被限速、
    先显示过状态片（旧样式）再重播 → 重播后仍被限速、不往画布上画 → 像素不对、画布不清空 → 边缘被叠实、透明处有残影。
    像素分两层：屏上截图只在片子不透明的像素上比（证明画布上了屏、是片子的画面），画布本身按不透明 / 半透明边缘 /
    全透明三区对素材（证明边缘没走样、没带进以前帧）——前一层看不见边缘和透明处，画布不清空那阵它照样全绿。
    整套经由 main 跑它；单独调这一个函数走的是同一段代码。"""
    watch.clear()
    panel_css_source = (ROOT / "panel.css").read_text(encoding="utf-8")
    panel_source = (ROOT / "panel.js").read_text(encoding="utf-8")
    painted_css = replace_required(
        panel_css_source, ".stage__clip-video {\n  visibility: hidden;\n}", ".stage__clip-video {\n  visibility: visible;\n}",
        "状态片的视频元素也直接显示")
    # 限速对照要待机片确实显示着；产品现在会让位，所以在内存里同时把让位逻辑退掉。
    no_yield_js = replace_required(
        panel_source, "  const residentShare = (cover) => Math.max(0, 1 - cover);\n", "  const residentShare = () => 1;\n",
        "限速对照去掉常驻让位")
    no_draw_js = replace_required(
        panel_source, "    clip.ctx.drawImage(clip.video, 0, 0, clip.canvas.width, clip.canvas.height);\n", "",
        "状态片不往画布上画")
    no_clear_js = replace_required(panel_source,
                                   "    if (clip.video.readyState < 2 || clip.video.seeking) return;\n"
                                   "    clip.ctx.clearRect(0, 0, clip.canvas.width, clip.canvas.height);\n",
                                   "    if (clip.video.readyState < 2 || clip.video.seeking) return;\n", "逐帧不清空画布")
    # 修之前的样子：显示前不清空画布、seek 期间也往画布上画（逐帧清空还在）
    reveal_stale_js = replace_required(panel_source,
                                       "      clip.ctx.clearRect(0, 0, clip.canvas.width, clip.canvas.height);\n    }\n",
                                       "    }\n", "显示前不清空画布")
    reveal_stale_js = replace_required(reveal_stale_js, "    if (clip.video.readyState < 2 || clip.video.seeking) return;\n",
                                       "    if (clip.video.readyState < 2) return;\n", "seek 期间也往画布上画")

    def click(page, state):
        page.evaluate("(s) => document.querySelector(`.wb__state[data-state='${s}']`).click()", state)

    context, page = pacing_page(browser, url, watch)
    try:
        page.wait_for_timeout(500)
        m = pace_measure(page, "#figureVideo", 1000)
        painted = page.evaluate("() => window.__paintedVideos()")
        report.add("状态片节奏：启动结束后画面上直接显示的视频只有待机片一条，主线程不被限速（rAF 每秒 ≥ 45 帧、最长帧间隔 ≤ 50ms）",
                   pace_fluid(m) and painted == ["figureVideo"], painted=painted, **m)
        for state in ("think", "done", "error"):
            click(page, state)
            page.wait_for_timeout(600)
            sel = f'.stage__clip[data-state="{state}"] video'
            m = pace_measure(page, sel, 1500)
            painted = page.evaluate("() => window.__paintedVideos()")
            idle_opacity = page.evaluate("() => Number(getComputedStyle(document.querySelector('#figureVideo')).opacity)")
            showing = page.evaluate("(s) => !document.querySelector(`.stage__clip[data-state='${s}']`).hidden", state)
            report.add(f"状态片节奏：{state} 显示中主线程不被限速（rAF 每秒 ≥ 45 帧、最长帧间隔 ≤ 50ms）",
                       showing and pace_fluid(m), showing=showing, **m)
            report.add(f"状态片节奏：{state} 的视频按片源节奏解码（折算回 1.5 秒 {PACE_DECODED[0]}～{PACE_DECODED[1]} 帧，12fps）",
                       pace_decodes(m), decoded=m["decoded"], decodedRate=m["decodedRate"])
            report.add(f"状态片节奏：{state} 的画面按片源节奏在换（视频当前帧每个 rAF 画一次：折算回 1.5 秒 {PACE_STEPS[0]}～{PACE_STEPS[1]} 次）",
                       pace_steps(m), steps=m["steps"], stepRate=m["stepRate"], stepGapMax=m["stepGapMax"])
            report.add(f"状态片节奏：{state} 显示时没有状态片的视频元素直接显示（待机视频已让位、不透明度是 0）",
                       showing and all(p == "figureVideo" for p in painted) and idle_opacity == 0,
                       painted=painted, idleOpacity=idle_opacity)
        click(page, "idle")
        page.wait_for_timeout(1200)
        m = pace_measure(page, "#figureVideo", 1500)
        normal_steps = m["stepRate"]
        report.add("状态片节奏：回待机后主线程不被限速、待机片按片源节奏解码和换帧",
                   pace_fluid(m) and pace_decodes(m) and pace_steps(m), **m)
        m = pace_measure(page, "#figureVideo", 1500, skip=True)
        # 自检不能只判「不超过 10」：一次都没记到（量具坏了）也满足。漏记一半应当量出正常那一遍的一半左右
        report.add("量具自检：换帧的量法被人为漏记一半（隔一次换帧才记一次）时，报得出连跳——折算回 1.5 秒只记到 6～10 次，"
                   "且是正常那一遍的一半左右（差 2.5 次以内）",
                   m["stepRate"] is not None and normal_steps is not None and 6 <= m["stepRate"] <= 10
                   and abs(m["stepRate"] - normal_steps / 2) <= 2.5, normalSteps=normal_steps, **m)
        before = page.evaluate("() => ({ run: window.stepStartup.runId, startedAt: window.stepStartup.startedAt })")
        page.evaluate("() => window.stepStartup.start()")
        page.wait_for_function("(b) => window.stepStartup.startedAt !== b && !window.stepStartup.running && window.stepStartup.finishedAt > 0",
                               arg=before["startedAt"], timeout=40000, polling="raf")
        after = page.evaluate("() => ({ run: window.stepStartup.runId, startedAt: window.stepStartup.startedAt })")
        page.wait_for_timeout(700)
        m = pace_measure(page, "#figureVideo", 1000)
        # 世代号在 start() 和 finalState() 里各加一：开始的那一次让上一次运行的回调失效，收尾的那一次让这一次的失效
        replayed = after["run"] > before["run"] and after["startedAt"] > before["startedAt"]
        report.add("状态片节奏：重播一次启动之后主线程不被限速（重播确实发生过：世代号变了、起点更新）",
                   replayed and pace_fluid(m), replayed=replayed, run=[before["run"], after["run"]], **m)
        click(page, "think")
        page.wait_for_timeout(600)
        px = clip_canvas_pixels(page)
        errors = list(watch.all)
        report.add("状态片节奏：画布上的画面是片子播到 1.25 秒停住的那一帧——按暂停时刻换算的帧号和画面对得上的"
                   "那一帧相差不过 1 帧、和素材这一帧对得上（平均差 ≤ 6）、和「没画」对不上（≥ 12）",
                   canvas_shows_clip(px) and not errors, pixels=px, errors=errors)
        report.add("状态片节奏：同一帧走画布和走视频元素直接显示，人物内部的 RGB 平均差 ≤ 4（两边做过同一个低通；"
                   "透明通道和边缘由读画布的三区那条负责）",
                   px["canvasVideo"] <= PACE_PIXEL_SAME, pixels=px)
        # 上面两条只在片子不透明的像素上比。边缘和透明处读画布本身：这两次显示之前思考片和完成片都已经显示过一次
        z = canvas_frame_zones(page, "think", 2.5)
        errors = list(watch.all)
        report.add("状态片画面：思考片第二次显示、播到 2.5 秒时，画布上只有片子的这一帧——不透明区、半透明的边缘、"
                   "素材全透明的地方都和素材对得上（边缘没有被叠实，透明处没有以前帧的残影）",
                   canvas_frame_is_clean(z) and not errors, zones=z, errors=errors)
        click(page, "idle")
        page.wait_for_timeout(700)
        click(page, "done")
        z = canvas_frame_zones(page, "done", 0.6)
        report.add("状态片画面：完成片第二次显示、播到 0.6 秒时，画布上同样只有这一帧（上一次显示留下的画面没有带进来）",
                   canvas_frame_is_clean(z), zones=z)
        # 上面两条量的是显示之后。第二次显示的头几帧单独量：画布上有没有留着上一次显示的最后一帧
        f = reveal_first_frames(page, "think", 3000)
        errors = list(watch.all)
        report.add("状态片画面：思考片第二次显示的头 24 帧里，画布上没有上一次显示留下的最后一帧，每一帧也都认得出是空白或这一回的画面，"
                   "其中出现过这一回头 6 帧的画面（片子确实从头播起）"
                   "（逐帧读画布认画面，不看层的不透明度；显示之前画布已清空，seek 期间不画）",
                   f["staleKnown"] and f["staleFrames"] == 0 and f["unknown"] == 0 and f["shown"] and f["now"] >= 1 and not errors,
                   firstFrames=f, errors=errors)
        f = reveal_first_frames(page, "done", 1200)
        report.add("状态片画面：完成片第二次显示的头 24 帧里同样没有上一次显示留下的最后一帧，每一帧也都认得出，其中出现过这一回头 6 帧的画面",
                   f["staleKnown"] and f["staleFrames"] == 0 and f["unknown"] == 0 and f["shown"] and f["now"] >= 1, firstFrames=f)
    finally:
        context.close()
        watch.clear()

    # 反面对照一：状态片的视频元素也直接显示（旧画法）。待机片在播 → 思考片显示中主线程被限速、画面上有两条视频
    context, page = pacing_page(browser, url, watch, css=painted_css, panel_js=no_yield_js, early=True)
    try:
        click(page, "think")
        page.wait_for_timeout(600)
        m = pace_measure(page, '.stage__clip[data-state="think"] video', 1500)
        painted = page.evaluate("() => window.__paintedVideos()")
        idle_opacity = page.evaluate("() => Number(getComputedStyle(document.querySelector('#figureVideo')).opacity)")
        report.add("反面对照：状态片的视频元素也直接显示时，待机片在播、思考片显示中主线程被限到 15fps 左右、"
                   "画面上有两条视频——「帧率」和「没有状态片视频直接显示」两条拦得住",
                   m["fps"] < PACE_FPS_MIN and len(painted) == 2 and pace_decodes(m) and idle_opacity >= .99,
                   **m, painted=painted, idleOpacity=idle_opacity)
        click(page, "idle")
        page.wait_for_timeout(1200)
        page.evaluate("() => window.stepStartup.start()")
        page.wait_for_function("() => window.stepStartup.startedAt && !window.stepStartup.running && window.stepStartup.finishedAt > 0",
                               timeout=40000, polling="raf")
        page.wait_for_timeout(700)
        m = pace_measure(page, "#figureVideo", 1000)
        report.add("反面对照：显示过一次状态片（旧画法）再重播启动，重播结束后主线程仍被限速——「重播后」那条拦得住",
                   m["fps"] < PACE_FPS_MIN, **m)
    finally:
        context.close()
        watch.clear()

    # 反面对照二：不往画布上画。画布是空的，底下露出待机片——像素那条拦得住
    context, page = pacing_page(browser, url, watch, panel_js=no_draw_js, early=True)
    try:
        click(page, "think")
        page.wait_for_timeout(600)
        m = pace_measure(page, '.stage__clip[data-state="think"] video', 1500)
        painted = page.evaluate("() => window.__paintedVideos()")
        report.add("反面对照：不往画布上画时，帧率、解码节奏、「没有状态片视频直接显示」三条照样过——它们拦不住画布是空的",
                   pace_fluid(m) and pace_decodes(m) and all(p == "figureVideo" for p in painted), painted=painted, **m)
        px = clip_canvas_pixels(page)
        report.add("反面对照：不往画布上画时，画布和「没画」一模一样、和素材这一帧对不上（视频元素自己显示出来是这一帧，"
                   "其余都正常）——像素那条判不过，只有它拦得住",
                   not canvas_shows_clip(px) and px["canvasBlank"] <= 2 and px["canvasRef"] >= PACE_PIXEL_DIFF
                   and px["videoRef"] <= PACE_PIXEL_REF and abs(px["best"] - px["index"]) <= PACE_PIXEL_NEAR, pixels=px)
    finally:
        context.close()
        watch.clear()

    # 反面对照三：画布不清空（往旧画面上叠）。不透明区照样对得上，被叠实的是半透明的边缘，残影留在素材全透明的地方
    context, page = pacing_page(browser, url, watch, panel_js=no_clear_js, early=True)
    try:
        click(page, "think")
        page.wait_for_timeout(600)
        m = pace_measure(page, '.stage__clip[data-state="think"] video', 1500)
        painted = page.evaluate("() => window.__paintedVideos()")
        z = canvas_frame_zones(page, "think", 1.25)
        px = clip_canvas_pixels(page)
        report.add("反面对照：画布不清空时，帧率、解码、换帧、「没有状态片视频直接显示」都照样过，不透明区也和素材对得上——"
                   "只比不透明区的像素判法照样过，这些都拦不住它",
                   pace_fluid(m) and pace_decodes(m) and pace_steps(m) and all(p == "figureVideo" for p in painted) and canvas_shows_clip(px)
                   and abs(z["best"] - z["index"]) <= ZONE_FRAME_NEAR and z["opaqueA"] <= ZONE_OPAQUE_A
                   and z["opaqueRGB"] <= ZONE_OPAQUE_RGB, painted=painted, **m, pixels=px)
        report.add("反面对照：画布不清空时，半透明的边缘被叠成全不透明、素材全透明的地方留着以前帧的残影——"
                   "三区都比的那条判不过，只有它拦得住",
                   not canvas_frame_is_clean(z) and z["fringeSolid"] >= 2000 and z["ghost"] >= 2000, zones=z)
    finally:
        context.close()
        watch.clear()

    # 反面对照四：显示前不清空画布、seek 期间也往画布上画（修之前的样子）。第二次显示的头几帧里画布上是上一次显示的最后一帧
    context, page = pacing_page(browser, url, watch, panel_js=reveal_stale_js, early=True)
    try:
        click(page, "think")
        page.wait_for_timeout(600)
        m = pace_measure(page, '.stage__clip[data-state="think"] video', 1500)
        click(page, "idle")
        page.wait_for_timeout(700)
        f = reveal_first_frames(page, "think", 3000)
        report.add("反面对照：显示前不清空画布、seek 期间也画时，第二次显示的头几帧里画布上是上一次显示留下的最后一帧——"
                   "「头几帧没有旧帧」那条判不过；帧率、换帧和之后的画面都照常，它随后换成这一回的画面"
                   "（那一帧层的不透明度记在 staleVisible：http 下 seek 被夹回 0、下一帧就画上这一回的画面，它多半是 0——"
                   "这条证明的是「画布上留着旧帧」，不是「旧帧在可见时出现」；seek 是真的时旧帧会留到 seek 结束）",
                   f["staleKnown"] and f["staleFrames"] >= 1 and f["shown"] and pace_fluid(m) and pace_steps(m),
                   firstFrames=f, **m)
    finally:
        context.close()
        watch.clear()


# ── 常驻角色让位 ────────────────────────────────────────────────────────────
RESIDENT_YIELD_DIR = SHOTS / "resident-yield"
RESIDENT_OPACITY_TOL = .015
RESIDENT_LEAK_MAX = 600

# 逐帧量各层不透明度、常驻角色不透明度和画布上有没有墨。帧末采样器在自己的 rAF 回调结束后用 MessageChannel
# 再排下一帧：消息任务在 rAF 阶段之后才跑，下一帧因此永远排在产品的 trackResidentOpacity 后面。直接在自己的
# 回调里续排会一直落在产品前面，量到的是上一帧，正好用作量具自检。
RESIDENT_YIELD_INIT = r"""() => {
  window.__yieldSamplers = {};
  window.__startYieldSampler = (name, naive, ms) => {
    const scratch = document.createElement('canvas');
    scratch.width = 24; scratch.height = 36;
    const ctx = scratch.getContext('2d', { willReadFrequently: true });
    const channel = new MessageChannel();
    const rec = { name, naive, samples: [], running: true, clickAt: null, startedAt: performance.now() };
    const sample = (ts, sync = false) => {
      const layers = {};
      for (const el of document.querySelectorAll('.stage__clip')) {
        const canvas = el.querySelector('canvas');
        let inkPixels = 0;
        if (canvas) {
          ctx.clearRect(0, 0, 24, 36);
          ctx.drawImage(canvas, 0, 0, 24, 36);
          const data = ctx.getImageData(0, 0, 24, 36).data;
          for (let i = 3; i < data.length; i += 4) if (data[i] > 0) inkPixels++;
        }
        layers[el.dataset.state] = {
          opacity: el.hidden ? -1 : Number(getComputedStyle(el).opacity), ink: inkPixels > 0, inkPixels,
        };
      }
      const video = document.querySelector('#figureVideo'), still = document.querySelector('#figure img');
      rec.samples.push({ ts, sync, layers,
        video: Number(getComputedStyle(video).opacity), still: Number(getComputedStyle(still).opacity),
        videoHidden: video.hidden, stillHidden: still.hidden, videoPaused: video.paused });
    };
    const tick = (ts) => {
      if (!rec.running) return;
      sample(ts);
      if (performance.now() - rec.startedAt >= ms) { rec.running = false; return; }
      if (naive) requestAnimationFrame(tick);
      else channel.port1.postMessage(0);
    };
    channel.port2.onmessage = () => requestAnimationFrame(tick);
    rec.sample = sample;
    window.__yieldSamplers[name] = rec;
    window.__sampleYieldSampler = (name) => { const rec = window.__yieldSamplers[name]; if (rec) rec.sample(performance.now(), true); };
    requestAnimationFrame(tick);
  };
  window.__stopYieldSampler = (name) => { const rec = window.__yieldSamplers[name]; if (rec) rec.running = false; };
  window.__yieldInk = (state) => {
    const layer = document.querySelector(`.stage__clip[data-state="${state}"]`), canvas = layer && layer.querySelector('canvas');
    if (!canvas) return 0;
    const scratch = document.createElement('canvas'); scratch.width = 24; scratch.height = 36;
    const ctx = scratch.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(canvas, 0, 0, 24, 36);
    const data = ctx.getImageData(0, 0, 24, 36).data;
    let count = 0; for (let i = 3; i < data.length; i += 4) if (data[i] > 0) count++;
    return count;
  };
  // 帧末采样器读第一张有墨的图时，350ms 动画可能已经走过小半帧。另在 drawImage 后排一个微任务，
  // 等产品把 fadeClip / syncResidentOpacity 都走完、但还没到下一帧时记下真正的第一帧不透明度。
  window.__yieldFirstInk = {};
  if (!window.__yieldDrawHook) {
    window.__yieldDrawHook = true;
    const nativeDrawImage = CanvasRenderingContext2D.prototype.drawImage;
    CanvasRenderingContext2D.prototype.drawImage = function (...args) {
      const result = nativeDrawImage.apply(this, args);
      if (this.canvas.classList.contains('stage__clip-canvas')) {
        const state = this.canvas.closest('.stage__clip').dataset.state;
        queueMicrotask(() => {
          if (window.__yieldFirstInk[state]) return;
          const scratch = document.createElement('canvas'); scratch.width = 24; scratch.height = 36;
          const ctx = scratch.getContext('2d', { willReadFrequently: true });
          ctx.drawImage(this.canvas, 0, 0, 24, 36);
          const data = ctx.getImageData(0, 0, 24, 36).data;
          let count = 0; for (let i = 3; i < data.length; i += 4) if (data[i] > 0) count++;
          if (count > 0) {
            const layer = this.canvas.closest('.stage__clip');
            // 此刻各条看得见的层的不透明度：新层有墨的那一刻，在让路的旧层必须还是 1（没有露出样式表底值的那一帧）
            const layers = {};
            for (const el of document.querySelectorAll('.stage__clip')) if (!el.hidden) layers[el.dataset.state] = Number(getComputedStyle(el).opacity);
            window.__yieldFirstInk[state] = { opacity: Number(getComputedStyle(layer).opacity),
              video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity), ts: performance.now(), layers };
          }
        });
      }
      return result;
    };
  }
}"""


def yield_cover(sample):
    """已有墨且没藏起来的各层不透明度之和；相加叠加时常驻角色拿剩下的份额。"""
    return sum(layer["opacity"] for layer in sample["layers"].values()
               if layer["opacity"] >= 0 and layer["ink"])


def yield_product(sample):
    """产品这一帧应当留给常驻角色的不透明度。"""
    return max(0, 1 - yield_cover(sample))


def yield_total(sample):
    """待机视频与已上屏状态层的亮度份额之和；交叉淡化时应当始终是 1。"""
    return sample["video"] + yield_cover(sample)


def yield_gap_max(samples):
    return max((abs(s["video"] - yield_product(s)) for s in samples), default=None)


def yield_total_max(samples):
    return max((abs(yield_total(s) - 1) for s in samples), default=None)


def yield_capture(page, samplers, click_state, ms=900, advance_first_ms=0, hold_seeking_ms=0):
    """同时起一个或两个采样器，再点状态；从点击前采到点击后 ms 毫秒。samplers 是 [[名字, 是否朴素], …]。
    advance_first_ms 只给反面对照用：把首条淡入动画先拨到非零不透明度，让「第一帧没同步」的坏行为落在一帧可见的差上。
    hold_seeking_ms 也只给反面对照用：让画布空一段时间，造出「层先淡、画布还没墨」的窗口。"""
    names = [name for name, _ in samplers]
    page.evaluate("""([samplers, state, ms, advance, holdSeeking]) => {
      window.__yieldFirstInk = {};
      let heldVideo = null;
      if (holdSeeking > 0) {
        heldVideo = document.querySelector(`.stage__clip[data-state='${state}'] video`);
        Object.defineProperty(heldVideo, 'seeking', { get: () => true, configurable: true });
      }
      if (advance > 0) {
        // 反面对照用：第一条状态片淡入动画一建立就拨到非零进度，让「第一帧没同步」落在同一帧可见的差上。
        const nativeAnimate = Element.prototype.animate;
        Element.prototype.animate = function (keyframes, options) {
          const anim = nativeAnimate.call(this, keyframes, options);
          if (this.classList.contains('stage__clip')) anim.currentTime = advance;
          return anim;
        };
      }
      for (const [name, naive] of samplers) window.__startYieldSampler(name, naive, ms);
      const at = performance.now();
      for (const name of samplers.map(([name]) => name)) window.__yieldSamplers[name].clickAt = at;
      document.querySelector(`.wb__state[data-state='${state}']`).click();
      // 点击同步清空画布、开始淡入；在第一个 rAF 前补一笔事件边界采样，保证「点击后、有墨前」不会整段漏采。
      for (const name of samplers.map(([name]) => name)) window.__sampleYieldSampler(name);
      if (heldVideo) setTimeout(() => { delete heldVideo.seeking; }, holdSeeking);
    }""", [samplers, click_state, ms, advance_first_ms, hold_seeking_ms])
    # 采样器自己在页面里按 ms 停；这里只留出往返和帧对齐的余量，不按固定时刻挑某一帧。
    page.wait_for_timeout(ms + 80)
    page.evaluate("(names) => names.forEach((name) => window.__stopYieldSampler(name))", names)
    records = page.evaluate("(names) => Object.fromEntries(names.map((name) => [name, window.__yieldSamplers[name]]))", names)
    first_ink = page.evaluate("(state) => window.__yieldFirstInk[state] || null", click_state)
    for record in records.values():
        record["firstInk"] = first_ink
    return records


def yield_terminal(page, state):
    return page.evaluate("""(state) => {
      const layer = document.querySelector(`.stage__clip[data-state="${state}"]`);
      const video = document.querySelector('#figureVideo');
      return { layer: layer ? Number(getComputedStyle(layer).opacity) : -1,
        video: Number(getComputedStyle(video).opacity), paused: video.paused, videoHidden: video.hidden };
    }""", state)


def resident_leak_pixels(page, state, kind, tag):
    """停住两条片子，截 A / 藏常驻截 B / 恢复截 A′。A−B 大且 A−A′ 小的像素才是常驻角色透过状态片画布漏出来的；
    A−A′ 把页面自己的星点粒子筛掉。kind 为 video 或 still，量的是当前实际显示的那个常驻角色。"""
    RESIDENT_YIELD_DIR.mkdir(parents=True, exist_ok=True)
    selector = "#figureVideo" if kind == "video" else "#figure img"
    before = page.evaluate("""([state, selector]) => {
      const layer = document.querySelector(`.stage__clip[data-state="${state}"]`);
      const resident = document.querySelector(selector), clip = layer.querySelector('video');
      const result = { layerOpacity: Number(getComputedStyle(layer).opacity), residentHidden: resident.hidden,
        residentOpacity: Number(getComputedStyle(resident).opacity),
        residentPaused: resident.tagName === 'VIDEO' ? resident.paused : null, clipPaused: clip.paused };
      if (resident.pause) resident.pause();
      clip.pause();
      return result;
    }""", [state, selector])
    rect = page.evaluate("(selector) => { const r = document.querySelector(selector).getBoundingClientRect(); return { l:r.left, t:r.top, r:r.right, b:r.bottom }; }", selector)
    paths = {}
    try:
        two_frames(page)
        paths["a"] = screenshot(page, f"resident-yield/{tag}-a")
        page.evaluate("(selector) => { document.querySelector(selector).style.visibility = 'hidden'; }", selector)
        two_frames(page)
        paths["b"] = screenshot(page, f"resident-yield/{tag}-b")
        page.evaluate("(selector) => { document.querySelector(selector).style.removeProperty('visibility'); }", selector)
        two_frames(page)
        paths["ap"] = screenshot(page, f"resident-yield/{tag}-ap")
    finally:
        page.evaluate("""([state, selector]) => {
          const resident = document.querySelector(selector), layer = document.querySelector(`.stage__clip[data-state="${state}"]`);
          resident.style.removeProperty('visibility');
          if (resident.tagName === 'VIDEO') resident.play().catch(() => {});
          if (layer) layer.querySelector('video').play().catch(() => {});
        }""", [state, selector])

    def crop(path):
        image = np.asarray(Image.open(path).convert("RGB"))
        x0, y0 = max(0, int(round(rect["l"]))), max(0, int(round(rect["t"])))
        x1, y1 = min(image.shape[1], int(round(rect["r"]))), min(image.shape[0], int(round(rect["b"])))
        return image[y0:y1, x0:x1].astype(np.int16)

    a, b, ap = (crop(paths[key]) for key in ("a", "b", "ap"))
    ab = np.abs(a - b).max(axis=2)
    aa = np.abs(a - ap).max(axis=2)
    leak = int(((ab > 16) & (aa <= 4)).sum())
    noise = int((aa > 16).sum())
    scene = (before["layerOpacity"] >= .99 and not before["residentHidden"]
             and before["residentPaused"] is not True and not before["clipPaused"])
    return {**before, "scene": scene, "leak": leak, "leakOk": scene and leak <= RESIDENT_LEAK_MAX,
            "noise": noise, "rect": rect, "paths": {k: str(v) for k, v in paths.items()}}


def install_yield_raf_freeze(page):
    """把产品后续排的 rAF 都记下来，出错那一刻能停住帧回调，截到同一个任务里读到的坏状态。"""
    page.evaluate("""() => {
      const nativeRAF = requestAnimationFrame.bind(window), nativeCancel = cancelAnimationFrame.bind(window);
      const pending = new Set();
      window.requestAnimationFrame = (cb) => {
        let id;
        id = nativeRAF((ts) => { pending.delete(id); cb.call(window, ts); });
        pending.add(id);
        return id;
      };
      window.cancelAnimationFrame = (id) => { pending.delete(id); nativeCancel(id); };
      window.__freezeYieldRAF = () => {
        const count = pending.size;
        for (const id of pending) nativeCancel(id);
        pending.clear();
        window.requestAnimationFrame = nativeRAF;
        window.cancelAnimationFrame = nativeCancel;
        return count;
      };
    }""")
    two_frames(page)


def dispatch_resident_error(page, freeze=False):
    return page.evaluate("""(freeze) => {
      const video = document.querySelector('#figureVideo'), still = document.querySelector('#figure img');
      const layer = document.querySelector('.stage__clip[data-state=think]');
      video.dispatchEvent(new Event('error'));
      const result = { stillOpacity: Number(getComputedStyle(still).opacity), videoHidden: video.hidden,
        stillHidden: still.hidden, layerExists: Boolean(layer), state: window.stepStage.state };
      if (freeze) result.frozenRaf = window.__freezeYieldRAF();
      return result;
    }""", freeze)


def yield_fadein_analysis(samples, terminal, first_ink=None):
    """第一次或第二次淡入：有墨前层不能先亮，第一帧从 0 起，有墨后份额互补，终态常驻让到 0。"""
    layer_rows = [s for s in samples if "think" in s["layers"]]
    sampled_painted = [s for s in layer_rows if s["layers"]["think"]["ink"]]
    prepaint = [s for s in layer_rows if s["layers"]["think"]["opacity"] >= 0 and not s["layers"]["think"]["ink"]]
    first = sampled_painted[0] if sampled_painted else None
    prepaint_max = max((s["layers"]["think"]["opacity"] for s in prepaint), default=None)
    prepaint_video_min = min((s["video"] for s in prepaint), default=None)
    sampled_first_ink = first["layers"]["think"]["opacity"] if first else None
    first_ink_opacity = first_ink["opacity"] if first_ink else sampled_first_ink
    painted = list(sampled_painted)
    total_samples = list(samples)
    if first_ink:
        # 帧末采样器可能错过真正的第一帧；把微任务探针记下的那一帧补回份额检查。
        probe_sample = {"ts": first_ink["ts"], "video": first_ink["video"],
                        "layers": {"think": {"opacity": first_ink["opacity"], "ink": True}}}
        painted.insert(0, probe_sample)
        total_samples.append(probe_sample)
    painted_gap = yield_gap_max(painted)
    total_max = yield_total_max(total_samples)
    later_total_max = yield_total_max(sampled_painted)
    terminal_ok = terminal["video"] <= .01 and terminal["layer"] >= .99 and not terminal["paused"]
    passed = (bool(prepaint) and bool(painted) and prepaint_max <= .001 and prepaint_video_min == 1
              and first_ink_opacity <= .02 and painted_gap <= RESIDENT_OPACITY_TOL
              and total_max <= RESIDENT_OPACITY_TOL and terminal_ok)
    return {"passed": passed, "prepaintMax": prepaint_max, "prepaintVideoMin": prepaint_video_min,
            "firstInkOpacity": first_ink_opacity, "sampledFirstInkOpacity": sampled_first_ink,
            "firstInkProbe": first_ink, "paintedMaxDiff": painted_gap, "totalMaxDiff": total_max,
            "laterTotalMaxDiff": later_total_max, "terminal": terminal,
            "prepaintFrames": len(prepaint), "paintedFrames": len(sampled_painted)}


def yield_fadeout_analysis(samples):
    """think→idle：可见期间逐帧互补，层藏后常驻回到 1，全程 total 不离 1。"""
    visible = [s for s in samples if s["layers"].get("think", {}).get("opacity", -1) > .01]
    hidden = [s for s in samples if s["layers"].get("think", {}).get("opacity") == -1]
    gap = yield_gap_max(visible)
    total_max = yield_total_max(samples)
    hidden_ok = bool(hidden) and all(s["video"] == 1 for s in hidden)
    return {"passed": bool(visible) and gap <= RESIDENT_OPACITY_TOL and hidden_ok and total_max <= RESIDENT_OPACITY_TOL,
            "visibleMaxDiff": gap, "totalMaxDiff": total_max, "hiddenFrames": len(hidden), "hiddenAllOne": hidden_ok}


def yield_switch_terminal(page):
    return page.evaluate("""() => {
      const think = document.querySelector('.stage__clip[data-state=think]'), done = document.querySelector('.stage__clip[data-state=done]');
      return { thinkHidden: think ? think.hidden : true, doneOpacity: done ? Number(getComputedStyle(done).opacity) : -1,
        video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) };
    }""")


def yield_direct_analysis(samples, terminal, first_ink=None):
    """think→done：新层还没墨时旧层稳住让路；新层有墨的那一刻旧层还是 1、待机是 0（没有露出底值的一帧）；
    两层都有墨时和恒为 1，待机片不插进来。
    「和恒为 1」分不出交叉淡化和「旧层 0 + 新层 0 + 待机 1」：后一种加起来也是 1。所以有墨那一刻另查旧层的不透明度。"""
    prepaint = [s for s in samples if s["layers"].get("done", {}).get("opacity", -1) >= 0
                and not s["layers"].get("done", {}).get("ink")]
    both = [s for s in samples if s["layers"].get("think", {}).get("opacity", -1) >= 0
            and s["layers"].get("done", {}).get("opacity", -1) >= 0
            and s["layers"].get("think", {}).get("ink") and s["layers"].get("done", {}).get("ink")]
    pre_think_min = min((s["layers"]["think"]["opacity"] for s in prepaint), default=None)
    pre_done_max = max((s["layers"]["done"]["opacity"] for s in prepaint), default=None)
    pre_video_max = max((s["video"] for s in prepaint), default=None)
    sum_max = max((abs(s["layers"]["think"]["opacity"] + s["layers"]["done"]["opacity"] - 1) for s in both), default=None)
    both_video_max = max((s["video"] for s in both), default=None)
    total_max = yield_total_max(samples)
    prepaint_ok = (bool(prepaint) and pre_think_min >= .999 and pre_done_max <= .001
                   and pre_video_max <= RESIDENT_OPACITY_TOL)
    terminal_ok = terminal["thinkHidden"] and terminal["doneOpacity"] >= .99 and terminal["video"] <= .01
    # 有墨那一刻（产品在同一个回调里放行旧层之后的微任务里读）：旧层是 1、待机是 0
    ink = first_ink or {}
    ink_think = (ink.get("layers") or {}).get("think", -1)
    ink_done = ink.get("opacity", -1)
    ink_total = abs(ink_think + ink_done + ink["video"] - 1) if ink and ink.get("video") is not None else None
    # 新层从 0 起（第一帧不能突然全显）、旧层还是 1、待机是 0，三样加起来是 1
    ink_ok = (bool(ink) and ink_think >= .999 and 0 <= ink_done <= .02 and ink["video"] <= RESIDENT_OPACITY_TOL
              and ink_total is not None and ink_total <= RESIDENT_OPACITY_TOL)
    passed = (prepaint_ok and ink_ok and bool(both) and sum_max <= RESIDENT_OPACITY_TOL
              and both_video_max <= RESIDENT_OPACITY_TOL and total_max <= RESIDENT_OPACITY_TOL and terminal_ok)
    return {"passed": passed, "prepaintFrames": len(prepaint), "prepaintThinkMin": pre_think_min,
            "prepaintDoneMax": pre_done_max, "prepaintVideoMax": pre_video_max,
            "bothInkFrames": len(both), "bothSumMaxDiff": sum_max, "bothVideoMax": both_video_max,
            "totalMaxDiff": total_max, "terminal": terminal, "firstInkOk": ink_ok, "inkThink": ink_think,
            "inkDone": ink_done, "inkTotal": ink_total, "inkVideo": ink.get("video"), "firstInkProbe": ink or None}


def yield_second_analysis(samples, click_at, first_ink=None):
    """第二次显示：层显示但画布还空时不能先淡入；第一帧的不透明度必须从 0 起。"""
    rows = [s for s in samples if s["ts"] >= click_at]
    prepaint = [s for s in rows if s["layers"].get("think", {}).get("opacity", -1) >= 0
                and not s["layers"].get("think", {}).get("ink")]
    painted = [s for s in rows if s["layers"].get("think", {}).get("ink")]
    pre_max = max((s["layers"]["think"]["opacity"] for s in prepaint), default=None)
    pre_video_min = min((s["video"] for s in prepaint), default=None)
    sampled_first_ink = painted[0]["layers"]["think"]["opacity"] if painted else None
    first_ink_opacity = first_ink["opacity"] if first_ink else sampled_first_ink
    return {"passed": bool(prepaint) and bool(painted) and pre_max <= .001 and pre_video_min == 1 and first_ink_opacity <= .02,
            "prepaintFrames": len(prepaint), "prepaintMax": pre_max, "prepaintVideoMin": pre_video_min,
            "firstInkOpacity": first_ink_opacity, "sampledFirstInkOpacity": sampled_first_ink,
            "firstInkProbe": first_ink, "sceneMade": bool(prepaint)}


def fade_luminance(page, mode, tag, own_mask=None, capture_mask=False):
    """把淡入 / 淡出 / 直接切换的动画暂停并拨到五个进度，量人物内部亮度对线性插值的偏差。
    五张图都只裁待机视频矩形；场景另查端点不透明度，防止动画没拨到、量到的是别的东西。
    这一条量的是叠加的数学（暂停、同步、没有线程间的时差）；真跑起来的画面另有一组（live_crossfade）。"""
    RESIDENT_YIELD_DIR.mkdir(parents=True, exist_ok=True)
    think_sel, done_sel = '.stage__clip[data-state=think]', '.stage__clip[data-state=done]'
    progress = (0.0, .25, .5, .75, 1.0)

    def click(state):
        page.evaluate("(s) => document.querySelector(`.wb__state[data-state='${s}']`).click()", state)

    def wait_running(sel):
        page.wait_for_function("""(sel) => { const a = document.querySelector(sel).getAnimations();
          return a.length && a[a.length - 1].playState === 'running'; }""", arg=sel, timeout=8000, polling="raf")

    def pause_last(sel):
        page.evaluate("""(sel) => { const a = document.querySelector(sel).getAnimations();
          if (!a.length) throw new Error('没有可暂停的动画 ' + sel); a[a.length - 1].pause(); }""", sel)

    def resident_sel():
        return page.evaluate("() => document.querySelector('#figureVideo').hidden ? '#figure img' : '#figureVideo'")

    def pause_with_resident(sel):
        """层和常驻角色的份额动画在同一个任务里一起暂停。单层淡化时常驻角色的份额是一条同时建立的同步动画
        （见 panel.js 的 pairResident）：分两个任务暂停，产品的逐帧核对会在中间那一帧发现两边对不上、把同步动画撤掉。"""
        sels = [sel]
        res = resident_sel()
        if page.evaluate("(sel) => document.querySelector(sel).getAnimations().length > 0", res):
            sels.append(res)
        page.evaluate("""(sels) => { for (const sel of sels) { const a = document.querySelector(sel).getAnimations();
          if (!a.length) throw new Error('没有可暂停的动画 ' + sel); a[a.length - 1].pause(); } }""", sels)
        return sels

    def pause_clip_at(sel, until):
        # 服务不应答 Range，不能 seek 定点；让片子自己播到 until 再暂停，参照帧才和画面同一帧。
        page.evaluate("""([sel, until]) => new Promise((resolve) => {
          const v = document.querySelector(sel + ' video');
          const stop = () => { v.pause(); resolve(); };
          if (v.currentTime >= until) { stop(); return; }
          const tick = () => { if (v.currentTime >= until) stop(); else requestAnimationFrame(tick); };
          requestAnimationFrame(tick);
        })""", [sel, until])
        page.wait_for_function("(sel) => document.querySelector(sel + ' video').paused", arg=sel, timeout=6000, polling="raf")

    if mode == "in":
        click("think")
        wait_running(think_sel)
        page.evaluate("""() => { document.querySelector('#figureVideo').pause();
          document.querySelector('.stage__clip[data-state=think] video').pause(); }""")
        sels = pause_with_resident(think_sel)
        page.wait_for_function("() => window.__yieldInk('think') > 0", timeout=6000, polling="raf")
    elif mode == "out":
        click("think")
        wait_clip(page, "think")
        page.evaluate("""() => { document.querySelector('#figureVideo').pause();
          document.querySelector('.stage__clip[data-state=think] video').pause(); }""")
        click("idle")
        wait_running(think_sel)
        sels = pause_with_resident(think_sel)
        page.wait_for_function("() => window.__yieldInk('think') > 0", timeout=6000, polling="raf")
    elif mode == "switch":
        click("think")
        wait_clip(page, "think")
        page.evaluate("() => document.querySelector('#figureVideo').pause()")
        pause_clip_at(think_sel, 1.0)
        click("done")
        page.wait_for_function("""([a, b]) => { const run = (s) => { const x = document.querySelector(s).getAnimations();
          return x.length && x[x.length - 1].playState === 'running'; }; return run(a) && run(b); }""",
                               arg=[think_sel, done_sel], timeout=8000, polling="raf")
        pause_last(think_sel); pause_last(done_sel)
        pause_clip_at(done_sel, .8)
        page.wait_for_function("() => window.__yieldInk('done') > 0", timeout=6000, polling="raf")
        sels = [think_sel, done_sel]
    else:
        raise ValueError(mode)

    rect = page.evaluate("""() => { const r = document.querySelector('#figureVideo').getBoundingClientRect();
      return { l:r.left, t:r.top, r:r.right, b:r.bottom }; }""")
    clip = {"x": rect["l"], "y": rect["t"], "width": rect["r"] - rect["l"], "height": rect["b"] - rect["t"]}
    shots, ops = {}, {}
    try:
        for p in progress:
            ms = (1 - p) * 350 if mode == "out" else p * 350
            page.evaluate("""([sels, ms]) => { for (const sel of sels) {
              const a = document.querySelector(sel).getAnimations(); a[a.length - 1].currentTime = ms;
            } }""", [sels, ms])
            two_frames(page)
            if mode == "switch":
                ops[p] = page.evaluate("""([a, b]) => ({ think: Number(getComputedStyle(document.querySelector(a)).opacity),
                  done: Number(getComputedStyle(document.querySelector(b)).opacity),
                  video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) })""", [think_sel, done_sel])
            else:
                ops[p] = page.evaluate("""(sel) => ({ layer: Number(getComputedStyle(document.querySelector(sel)).opacity),
                  video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) })""", think_sel)
            shots[p] = np.asarray(Image.open(io.BytesIO(page.screenshot(clip=clip))).convert("RGB")).astype(np.float64)
    finally:
        page.evaluate("""(sels) => {
          for (const sel of sels) { const a = document.querySelector(sel).getAnimations();
            if (a.length) a[a.length - 1].play(); }
          document.querySelector('#figureVideo').play().catch(() => {});
          document.querySelector('.stage__clip[data-state=think] video').play().catch(() => {});
          const done = document.querySelector('.stage__clip[data-state=done] video'); if (done) done.play().catch(() => {});
        }""", sels)

    luminance = {p: .2126 * a[..., 0] + .7152 * a[..., 1] + .0722 * a[..., 2] for p, a in shots.items()}
    body = np.ones(luminance[0.0].shape, dtype=bool)
    for values in luminance.values():
        body &= values > 40
    body_pixels = int(body.sum())
    background = float(np.percentile(luminance[0.0], 8))
    means = {p: float(values[body].mean()) for p, values in luminance.items()} if body_pixels else {p: 0.0 for p in progress}
    denominator = max(means[0.0], means[1.0]) - background
    deviations = {}
    for p in progress:
        # 期望值按实测的层不透明度插值，不按动画进度：缓动不是线性的（p=.25 时层已经过半），两条片子的明暗也不必相同。
        # 三组的第 0 张都是 p=0 那一张：淡入是待机、淡出也是待机（它倒着拨）、直接切换是思考片；权重都朝第 1 张算。
        # 这条只量叠加的数学（亮度随份额线性）：两条片子的平均亮度只差一两级，权重方向写反了它也分不出，
        # 哪一层占多少、往哪边走由逐帧的份额判据负责
        share = ops[p]["done"] if mode == "switch" else ops[p]["layer"]
        linear = (1 - share) * means[0.0] + share * means[1.0]
        deviations[p] = (means[p] - linear) / denominator if denominator > 0 else 999.0
    worst = max(abs(v) for v in deviations.values())
    if mode == "switch":
        endpoints_ok = (abs(ops[0.0]["think"] - 1) <= .02 and abs(ops[0.0]["done"]) <= .02 and abs(ops[0.0]["video"]) <= .02
                        and abs(ops[1.0]["think"]) <= .02 and abs(ops[1.0]["done"] - 1) <= .02 and abs(ops[1.0]["video"]) <= .02)
    else:
        endpoints_ok = (abs(ops[0.0]["layer"]) <= .02 and abs(ops[0.0]["video"] - 1) <= .02
                        and abs(ops[1.0]["layer"] - 1) <= .02 and abs(ops[1.0]["video"]) <= .02)
    scene = body_pixels >= 100000 and endpoints_ok and denominator > 0
    sheet = Image.new("RGB", (shots[0.0].shape[1] * len(progress), shots[0.0].shape[0]), (0, 0, 0))
    for i, p in enumerate(progress):
        sheet.paste(Image.fromarray(shots[p].clip(0, 255).astype(np.uint8)), (i * shots[p].shape[1], 0))
    sheet_path = RESIDENT_YIELD_DIR / f"{tag}.png"
    sheet.save(sheet_path)

    unique_pixels, unique_max_diff, unique_shares = 0, None, {}
    own = None
    if mode == "in":
        own = own_mask if own_mask is not None else (luminance[0.0] > 70) & (luminance[1.0] < background + 6)
        unique_pixels = int(own.sum())
        if unique_pixels >= 1000 and means[0.0] > background:
            base = float(luminance[0.0][own].mean()) - background
            for p in (.25, .5, .75):
                share = (float(luminance[p][own].mean()) - background) / base
                unique_shares[p] = {"share": share, "expected": 1 - ops[p]["layer"], "diff": abs(share - (1 - ops[p]["layer"]))}
            unique_max_diff = max(v["diff"] for v in unique_shares.values())
    unique_ok = mode == "in" and unique_pixels >= 1000 and unique_max_diff is not None and unique_max_diff <= .04
    result = {"passed": scene and worst <= .015, "scene": scene, "deviation": worst,
              "deviationPct": worst * 100, "bodyPixels": body_pixels, "background": background,
              "means": means, "deviations": deviations, "ops": ops, "sheet": str(sheet_path),
              "uniquePixels": unique_pixels, "uniqueMaxDiff": unique_max_diff,
              "uniqueShares": unique_shares, "uniqueOk": unique_ok}
    if capture_mask and own is not None:
        result["_ownMask"] = own
    return result


def yield_frame_guard_analysis(samples, click_at, mode, state):
    """首帧保险的共用判读：第一次显示空画布当场撤；淡出途中点回去则旧画面先回升，再平滑淡出后撤。"""
    rows = [s for s in samples if not s.get("sync") and s["ts"] >= click_at]
    removal = next((i for i, s in enumerate(rows) if "think" not in s["layers"]), None)
    before = rows[:removal] if removal is not None else rows
    after = rows[removal:] if removal is not None else []
    removal_tick = removal + 1 if removal is not None else None
    after_video_min = min((s["video"] for s in after), default=None)
    if mode == "first":
        pre_max = max((s["layers"]["think"]["opacity"] for s in before if "think" in s["layers"]), default=None)
        pre_video_min = min((s["video"] for s in before), default=None)
        passed = (removal_tick is not None and 85 <= removal_tick <= 200 and pre_max is not None
                  and pre_max <= .001 and pre_video_min == 1 and after_video_min == 1 and state == "think")
        return {"passed": passed, "removalTick": removal_tick, "framesBefore": len(before),
                "prepaintMax": pre_max, "prepaintVideoMin": pre_video_min,
                "afterRemovalVideoMin": after_video_min, "state": state}
    if mode != "return":
        raise ValueError(mode)

    start_opacity = before[0]["layers"]["think"]["opacity"] if before else None
    peak_opacity = max((s["layers"]["think"]["opacity"] for s in before if "think" in s["layers"]), default=None)
    peak_index = next((i for i, s in enumerate(before) if s["layers"].get("think", {}).get("opacity") == peak_opacity), None)
    decline = next((i for i in range((peak_index or 0) + 1, len(before))
                    if before[i]["layers"]["think"]["opacity"] < before[i - 1]["layers"]["think"]["opacity"] - 1e-6), None)
    if decline is None and removal is not None:
        decline = removal
    decline_tick = decline + 1 if decline is not None else None
    decline_frames = removal - decline if removal is not None and decline is not None else 0
    decline_rows = before[decline:removal] if removal is not None and decline is not None else []
    if decline_frames >= 2:
        max_drop = max((max(0, a["layers"]["think"]["opacity"] - b["layers"]["think"]["opacity"])
                        for a, b in zip(decline_rows, decline_rows[1:])
                        if a["layers"]["think"]["opacity"] > 0), default=0.0)
    else:
        max_drop = 1.0 if removal is not None and peak_opacity is not None and peak_opacity >= .99 else None
    monotonic = all(b["layers"]["think"]["opacity"] <= a["layers"]["think"]["opacity"] + .001
                    for a, b in zip(decline_rows, decline_rows[1:]))
    total_max = yield_total_max(before)
    visible_no_ink = [s for s in before if s["layers"].get("think", {}).get("opacity", -1) > .05
                      and not s["layers"].get("think", {}).get("ink")]
    timing_ok = decline_tick is not None and 85 <= decline_tick <= 200
    fade_ok = decline_frames >= 10 and max_drop is not None and max_drop <= .1 and monotonic
    passed = (removal_tick is not None and timing_ok and fade_ok and start_opacity is not None
              and peak_opacity is not None and peak_opacity >= .99 and peak_opacity >= start_opacity + .05
              and total_max <= RESIDENT_OPACITY_TOL and not visible_no_ink
              and after_video_min == 1 and state == "think")
    return {"passed": passed, "removalTick": removal_tick, "declineTick": decline_tick,
            "declineFrames": decline_frames, "maxDrop": max_drop, "monotonic": monotonic,
            "timingOk": timing_ok, "fadeOk": fade_ok, "startOpacity": start_opacity,
            "peakOpacity": peak_opacity, "visibleNoInkFrames": len(visible_no_ink),
            "totalMaxDiff": total_max, "afterRemovalVideoMin": after_video_min,
            "videoEnd": rows[-1]["video"] if rows else None, "state": state}


def wait_layer_fading(page, state, lo=0.15, hi=0.85, timeout=1500):
    """等到某条状态层正在淡出、且不透明度落进 [lo, hi]：在帧回调里按层自己的动画时钟等，不按墙钟等固定毫秒。
    机器一忙，固定等待会落在淡出结束之后，场景就造不出来了。返回有没有等到。"""
    return bool(page.evaluate("""([state, lo, hi, timeout]) => new Promise((resolve) => {
      const layer = document.querySelector(`.stage__clip[data-state='${state}']`);
      const t0 = performance.now();
      const tick = () => {
        const running = layer.getAnimations().some((a) => a.playState === 'running');
        const opacity = Number(getComputedStyle(layer).opacity);
        if (running && opacity <= hi && opacity >= lo) { resolve(true); return; }
        if (!running || opacity < lo || layer.hidden || performance.now() - t0 > timeout) { resolve(false); return; }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    })""", [state, lo, hi, timeout]))


def yield_toggle(page):
    """思考片淡出途中点回去：不清空画布，层不能出现「有透明度却没墨」的空帧，份额始终互补。
    这一层上一回的画面还在，重新显示时直接淡入：旧的份额动画在这一刻撤掉，新的建不建看此刻有没有别的淡化在跑，
    常驻角色的内联值必须在这一刻就写成本刻的份额——到下一个帧回调才写的话，这一帧它停在旧值上。
    点回去的时刻按层自己的动画时钟定：在同一个帧回调里看到不透明度落进 0.25～0.75 就点（原先是墙钟等 120ms）。"""
    page.evaluate("() => window.__startYieldSampler('toggle', false, 1300)")
    at_click = page.evaluate("""() => new Promise((resolve) => {
      const layer = document.querySelector('.stage__clip[data-state=think]');
      document.querySelector(".wb__state[data-state='idle']").click();
      const tick = () => {
        const fading = layer.getAnimations().some((a) => a.playState === 'running');
        const opacity = Number(getComputedStyle(layer).opacity);
        if (fading && opacity <= 0.75 && opacity >= 0.25) {
          const scene = { fading, opacity };
          window.__yieldSamplers.toggle.clickAt = performance.now();
          document.querySelector(".wb__state[data-state='think']").click();
          // 点击之后当场补一笔同步采样：帧末采样的时间戳是帧开始时刻，点击若落在一次帧回调之后，那一笔读到的是点击后的状态、
          // 时间戳却早于点击，会被筛掉
          window.__sampleYieldSampler('toggle');
          resolve(scene);
          return;
        }
        if (!fading || opacity < 0.25) { resolve({ fading, opacity, missed: true }); return; }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    })""")
    page.wait_for_timeout(950)
    page.evaluate("() => window.__stopYieldSampler('toggle')")
    samples = page.evaluate("() => window.__yieldSamplers.toggle.samples")
    click_at = page.evaluate("() => window.__yieldSamplers.toggle.clickAt")
    after = [s for s in samples if click_at is not None and s["ts"] >= click_at]
    visible_no_ink = [s for s in samples if s["layers"].get("think", {}).get("opacity", -1) > .05
                      and not s["layers"].get("think", {}).get("ink")]
    total = yield_total_max(samples)
    after_total = yield_total_max(after)
    terminal = yield_terminal(page, "think")
    # 没等到落进 0.25～0.75（长帧把它跳过去了）：missed 为真、也没有点回去，算场景没造出来
    scene = not at_click.get("missed") and at_click["fading"] and .2 <= at_click["opacity"] <= .8
    passed = (scene and not visible_no_ink and total <= RESIDENT_OPACITY_TOL and len(after) >= 2
              and terminal["layer"] >= .99 and terminal["video"] <= .01)
    return {"sceneMade": scene, "visibleNoInkFrames": len(visible_no_ink), "totalMaxDiff": total,
            "afterClickMaxDiff": after_total, "terminal": terminal, "thinkAtClick": at_click,
            "framesAfterClick": len(after), "passed": passed}


def yield_error_at_start(page):
    """第一次淡入刚起步那一刻片子出错：在画出第一帧的那个帧回调里、份额动画刚建好时派发 error（微任务，产品和测试都还没到
    下一帧）。份额动画此刻读作 1、终点是 0；撤层时把它留着的话，它带着常驻角色退到 0 再弹回来。"""
    page.evaluate("() => window.__startYieldSampler('errStart', false, 1500)")
    page.evaluate("""() => {
      const video = document.querySelector('.stage__clip[data-state=think] video');
      const layer = video.closest('.stage__clip'), resident = document.querySelector('#figureVideo');
      const canvas = layer.querySelector('canvas');
      const nativeDrawImage = CanvasRenderingContext2D.prototype.drawImage;
      CanvasRenderingContext2D.prototype.drawImage = function (...args) {
        const result = nativeDrawImage.apply(this, args);
        if (this.canvas === canvas && !window.__errStart) {
          queueMicrotask(() => {
            if (window.__errStart) return;
            window.__errStart = { ts: performance.now(), layerOpacity: Number(getComputedStyle(layer).opacity),
              residentAnimations: resident.getAnimations().filter((a) => a.playState === 'running').length };
            video.dispatchEvent(new Event('error'));
          });
        }
        return result;
      };
      document.querySelector(".wb__state[data-state='think']").click();
    }""")
    page.wait_for_timeout(1400)
    page.evaluate("() => window.__stopYieldSampler('errStart')")
    samples = page.evaluate("() => window.__yieldSamplers.errStart.samples")
    hit = page.evaluate("() => window.__errStart || null")
    state = page.evaluate("() => window.stepStage.state")
    after = [s for s in samples if hit and s["ts"] >= hit["ts"]]
    video_min = min((s["video"] for s in after), default=None)
    comeback = after[-1]["video"] if after else None
    scene = bool(hit) and hit["residentAnimations"] >= 1 and hit["layerOpacity"] <= .02 and len(after) >= 10
    state_held = bool(hit) and state == "think"
    return {"sceneMade": scene, "stateHeld": state_held, "videoMin": video_min, "comeback": comeback,
            "framesAfterError": len(after), "hit": hit, "state": state,
            "passed": scene and state_held and video_min is not None and video_min >= .999}


def review42_variants(panel_source):
    """review42 各条修法的反面对照用的 panel.js（把修法在内存里回退；锚点都是字面量，静态预检查得到）。
    让位组和真实出帧组共用。"""
    # 空层上不建淡出、份额动画只认看得见的层、起点就是终点不建动画：三处一起回退，复现 review42 的 P1-1
    unpainted = replace_required(
        panel_source, "    if (!clip.painted) { clip.layer.hidden = true; syncResidentOpacity(); return; }\n",
        "    if (false) { clip.layer.hidden = true; syncResidentOpacity(); return; }\n", "空层也建淡出")
    unpainted = replace_required(
        unpainted, "    if (Math.abs(target - from) < 0.001) {\n", "    if (false) {\n", "起点就是终点也建动画")
    unpainted = replace_required(
        unpainted,
        "    const running = [...stateClips.values()].filter((c) => !c.layer.hidden && c.painted && fadeOpen(c));\n",
        "    const running = [...stateClips.values()].filter(fadeOpen);\n", "份额动画把空层也算进去")
    # ended 先到：回退成当场隐藏（review42 的 P1-3）
    ended = replace_required(
        panel_source,
        "          // 收尾淡出还没起（长帧把「播完前 0.2 秒」那一帧跳过去了，视频先到了结尾）：补一条 200ms 淡出再回待机，不一帧硬切\n"
        "          clip.ending = true;\n          fadeClip(clip, 0, 200, () => finishOnce(clip));\n",
        "          finishOnce(clip);\n", "ended 先到时当场隐藏")
    # 淡入时不把还在淡出的层并进同一批（review42 的 P2-1）
    no_align = replace_required(
        panel_source,
        "      if (other === clip || other.layer.hidden || !other.painted || !fadeOpen(other) || other.fadeTarget !== 0) continue;\n",
        "      if (true) continue;\n", "淡入时不并批")
    # 切走 / 出错时旧层当场隐藏（review42 的 P1-4：两处「淡出」断言原来拦不住硬切）
    hide = replace_required(
        panel_source, "    fadeClip(clip, 0, duration, () => { clip.layer.hidden = true; });\n",
        "    clip.layer.hidden = true; syncResidentOpacity();\n", "切走时旧层当场隐藏")
    held = replace_required(
        panel_source, "      if (other.heldFor === clip.name) releaseHeld(other);\n",
        "      if (other.heldFor === clip.name) { other.heldFor = null; other.layer.remove(); }\n",
        "出错时让路的旧层当场移除")
    # 层的淡化晚 1ms 才生效：建立它的那一帧层露出的是样式表里的底值（opacity: 0）。浏览器自己不会这样（新动画在建立的那一帧
    # 就按第一个关键帧生效，同步探针量过）；拿它当「露底值」的量具自检——份额判据对「层 0 + 层 0 + 待机 1」是瞎的
    exposure = replace_required(
        panel_source,
        "      [{ opacity: String(from) }, { opacity: String(target) }],\n      { duration, easing: \"ease-out\", fill: \"forwards\" },\n",
        "      [{ opacity: String(from) }, { opacity: String(target) }],\n      { duration, easing: \"ease-out\", fill: \"forwards\", delay: 1 },\n",
        "层的淡化晚 1ms 生效（露底值）")
    # 重播启动时把还在淡出的层当场收起（review42 的 P1-2 建议的修法：会变成硬切）
    collapse = replace_required(
        panel_source,
        "    for (const clip of stateClips.values()) {\n      if (clip.heldFor) releaseHeld(clip);\n"
        "      else if (clip.fadePending) { clip.layer.hidden = true; clip.fadePending = false; }\n    }\n",
        "    for (const clip of stateClips.values()) {\n      cancelAnimationFrame(clip.raf);\n"
        "      clearTimeout(clip.holdTimer); clip.holdTimer = 0; clip.heldFor = null;\n"
        "      if (clip.fade) clip.fade.cancel();\n      clip.video.pause();\n"
        "      clip.layer.hidden = true; clip.shown = false; clip.fadePending = false;\n    }\n",
        "重播启动时把还在淡出的层当场收起")
    return {"空层也建淡出": unpainted,
            "ended 先到时当场隐藏": ended,
            "淡入时不并批": no_align,
            "切走时旧层当场隐藏": hide,
            "出错时让路的旧层当场移除": held,
            "层的淡化晚 1ms 生效（露底值）": exposure,
            "重播启动时把还在淡出的层当场收起": collapse}
def resident_yield(browser, url, watch, report):
    """状态片相加叠加时常驻角色让位：逐帧份额、像素不下陷、泄漏、让路、首帧保险、份额同步动画与十一条反面对照。"""
    watch.clear()
    panel_source = (ROOT / "panel.js").read_text(encoding="utf-8")
    panel_css_source = (ROOT / "panel.css").read_text(encoding="utf-8")
    no_blend_css = replace_required(
        panel_css_source, "  mix-blend-mode: lighter;\n  mix-blend-mode: plus-lighter;\n", "",
        "状态层改回普通叠加")
    no_yield_js = replace_required(
        panel_source, "  const residentShare = (cover) => Math.max(0, 1 - cover);\n", "  const residentShare = () => 1;\n",
        "常驻角色完全不让位")
    early_fade_js = replace_required(
        panel_source, "      clip.fadePending = true;\n", "      fadeClip(clip, 1, 350);\n",
        "淡入不等第一帧")
    no_hold_js = replace_required(
        panel_source, "        && Number(getComputedStyle(clip.layer).opacity) >= 0.999) {\n", "        && false) {\n",
        "直接切换旧层不让路")
    no_fail_sync_js = replace_required(
        panel_source,
        "    // 层是当场撤掉的、不是淡走的：常驻角色要在同一帧里回来，不然会闪一帧没有角色\n    syncResidentOpacity();\n",
        "    // 层是当场撤掉的、不是淡走的：常驻角色要在同一帧里回来，不然会闪一帧没有角色\n",
        "状态片出错撤层不同步常驻角色")
    no_still_sync_js = replace_required(
        panel_source,
        "      // 此刻正显示着状态片的话，由静态立绘接着让到状态片底下\n      syncResidentOpacity();\n",
        "      // 此刻正显示着状态片的话，由静态立绘接着让到状态片底下\n",
        "常驻视频出错后静态立绘不同步")
    no_first_sync_js = replace_required(
        panel_source,
        "      syncResidentOpacity();\n    }\n  }\n\n  function monitorClip",
        "    }\n  }\n\n  function monitorClip",
        "画出第一帧不同步常驻角色")
    # 份额在 fadeClip 里就配上了同步动画，只去掉 drawClip 那一句造不出「第一帧不同步」：同步动画也不建才复现得出
    no_first_sync_js = replace_required(no_first_sync_js, "    pairResident(clip, duration);\n", "",
                                        "画出第一帧不同步常驻角色：份额动画也不建")
    no_frame_guard_js = replace_required(
        panel_source,
        "      if (clip.draws === 0 && ++clip.ticks >= FIRST_FRAME_TICKS) {\n",
        "      if (false) {\n", "没有首帧保险")
    no_timeout_fade_js = replace_required(
        panel_source,
        "          fadeClip(clip, 0, 350, () => failClip(clip));\n          return;\n",
        "", "首帧保险超时当场撤层")
    no_fade_guard_js = replace_required(
        panel_source,
        '        && (!clip.fade || clip.fade.playState === "finished" || clip.fadeTarget === 1)\n', "",
        "淡出刚起步也让路")
    # 量具自检要在「份额靠主线程逐帧写」的页面上做：产品给份额配了同步动画之后，朴素采样读到的也是动画的值，量不出帧滞后
    no_pair_selfcheck_js = replace_required(
        panel_source, "    pairResident(clip, duration);\n", "", "份额不配同步动画（量具自检）")
    # 份额动画还在就不插手，只比此刻的值、不比终点
    no_target_check_js = replace_required(
        panel_source, "residentPair.length && Math.abs(residentTarget - residentShare(coverEnd)) <= 0.001", "residentPair.length",
        "份额动画只比此刻的值、不比终点")
    variants = review42_variants(panel_source)
    def open_page(panel_js=None, css=None):
        context, page = pacing_page(browser, url, watch, css=css, panel_js=panel_js, early=True)
        page.evaluate(f"({RESIDENT_YIELD_INIT})()")
        return context, page

    def click(page, state):
        page.evaluate("(s) => document.querySelector(`.wb__state[data-state='${s}']`).click()", state)

    def wait_hidden(page, state):
        page.wait_for_function("(s) => { const el = document.querySelector(`.stage__clip[data-state='${s}']`); return !el || el.hidden; }",
                               arg=state, timeout=4000, polling="raf")

    def end_fade_case(page):
        """截住 error 的 200ms 收尾淡出并暂停在 1，下一个任务再切 think；量它有没有错误地让路，
        并确认切走之后旧层真的是淡出去的（有中间透明度、不硬切）。"""
        click(page, "error")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=error]')).opacity) >= .999",
                               timeout=6000, polling="raf")
        page.evaluate("""() => {
          window.__endFadeCase = { hit: false, clickAt: null, clickOpacity: null };
          const nativeAnimate = Element.prototype.animate;
          Element.prototype.animate = function (keyframes, options) {
            const anim = nativeAnimate.call(this, keyframes, options);
            if (this.classList.contains('stage__clip') && this.dataset.state === 'error' && options
                && options.duration === 200 && Number(keyframes[0].opacity) === 1
                && Number(keyframes[keyframes.length - 1].opacity) === 0) {
              const rec = window.__endFadeCase;
              rec.hit = true; rec.anim = anim; rec.at = performance.now();
              rec.opacityBefore = Number(getComputedStyle(this).opacity);
              anim.pause();
              setTimeout(() => {
                const thinkVideo = document.querySelector('.stage__clip[data-state=think] video');
                Object.defineProperty(thinkVideo, 'seeking', { get: () => true, configurable: true });
                const error = document.querySelector('.stage__clip[data-state=error]');
                rec.clickOpacity = Number(getComputedStyle(error).opacity);
                rec.clickAt = performance.now();
                const sampler = window.__yieldSamplers.endFade; if (sampler) sampler.clickAt = rec.clickAt;
                document.querySelector(".wb__state[data-state='think']").click();
              }, 0);
            }
            return anim;
          };
        }""")
        page.evaluate("() => window.__startYieldSampler('endFade', false, 8000)")
        try:
            page.wait_for_function("() => window.__endFadeCase.hit && window.__endFadeCase.clickAt !== null",
                                   timeout=8000, polling="raf")
        except PWTimeout:
            page.evaluate("() => window.__stopYieldSampler('endFade')")
            return {"sceneMade": False, "timeout": True, "hit": page.evaluate("() => window.__endFadeCase.hit"),
                    "passed": False, "totalMaxDiff": None, "samples": 0, "errorHidden": None,
                    "errorOpacity": None, "video": None, "clickOpacity": None, "clickAt": None}
        page.wait_for_timeout(400)
        page.evaluate("() => window.__stopYieldSampler('endFade')")
        result = page.evaluate("""() => {
          const error = document.querySelector('.stage__clip[data-state=error]');
          return { errorHidden: error ? error.hidden : true,
            errorOpacity: error ? Number(getComputedStyle(error).opacity) : -1,
            video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
            clickOpacity: window.__endFadeCase.clickOpacity, hit: window.__endFadeCase.hit,
            clickAt: window.__endFadeCase.clickAt };
        }""")
        samples = page.evaluate("() => window.__yieldSamplers.endFade.samples")
        rows = [s for s in samples if not s.get("sync") and s["ts"] >= result["clickAt"]]
        total_max = yield_total_max(rows)
        # 切走之后旧层得真的是淡出去的：只查「最后藏起来了、常驻回来了」的话，当场隐藏也照样通过
        seq = [s["layers"].get("error", {}).get("opacity", -1) for s in rows]
        present = [v for v in seq if v >= 0]
        mid = [v for v in present if .05 < v < .95]
        hard_cut = any(a > .05 and b < 0 for a, b in zip(seq, seq[1:]))
        # 起点由同步读数给（截住淡出那一刻读到的 clickOpacity ≥ .999，见 scene）
        fade_seen = (not hard_cut and len(mid) >= 3 and bool(present) and present[0] > .05
                     and all(b <= a + .001 for a, b in zip(present, present[1:])))
        scene = result["hit"] and result["clickOpacity"] >= .999
        passed = (scene and fade_seen and (result["errorHidden"] or result["errorOpacity"] < .05)
                  and result["video"] >= .6 and total_max <= RESIDENT_OPACITY_TOL)
        return {**result, "sceneMade": scene, "passed": passed, "totalMaxDiff": total_max, "samples": len(rows),
                "fadeSeen": fade_seen, "hardCut": hard_cut, "midFrames": len(mid),
                "opacityStart": present[0] if present else None}

    # 逐帧份额：淡入、稳态泄漏、直接切换、淡出、第二次显示、点回去、重播与当场撤层。
    context, page = open_page()
    try:
        caps = yield_capture(page, [["naive", True], ["end", False]], "think")
        # 产品页面上朴素采样也读不到帧滞后（份额是动画的值，不靠主线程逐帧写）：这里的两个读数只记录，自检在下面单独的页面上
        product_naive_max, product_end_max = yield_gap_max(caps["naive"]["samples"]), yield_gap_max(caps["end"]["samples"])
        fade_in = yield_fadein_analysis(caps["end"]["samples"], yield_terminal(page, "think"), caps["end"].get("firstInk"))
        report.add("常驻让位 2：think 淡入从第一帧的 0 开始，有墨前后份额互补，淡完常驻让到 0",
                   fade_in["passed"], naiveMaxDiff=product_naive_max, endMaxDiff=product_end_max, **fade_in)

        wait_clip(page, "think")
        page.wait_for_timeout(2000)
        leak_think = resident_leak_pixels(page, "think", "video", "think")
        report.add("常驻让位 5：think 稳住后藏起待机视频，屏上泄漏不超过 600 像素",
                   leak_think["leakOk"], **leak_think)

        caps = yield_capture(page, [["end", False]], "done")
        direct = yield_direct_analysis(caps["end"]["samples"], yield_switch_terminal(page), caps["end"].get("firstInk"))
        report.add("常驻让位 7：think→done 直接切换时旧层先让路；新层有墨那一刻旧层还是 1、待机是 0；两层有墨后和恒为 1，待机片不插进来",
                   direct["passed"], **direct)

        wait_clip(page, "done")
        page.wait_for_timeout(300)
        leak_done = resident_leak_pixels(page, "done", "video", "done")
        report.add("常驻让位 5：done 播出前藏起待机视频，屏上泄漏不超过 600 像素",
                   leak_done["leakOk"], **leak_done)

        page.wait_for_function("() => document.documentElement.dataset.state === 'idle'", timeout=8000, polling="raf")
        tail = page.evaluate("""() => ({ video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
          layers: [...document.querySelectorAll('.stage__clip')].map((el) => ({ state: el.dataset.state, hidden: el.hidden })) })""")
        report.add("常驻让位 8：done 播完回 idle 时待机视频为 1、状态层全部隐藏",
                   tail["video"] == 1 and all(layer["hidden"] for layer in tail["layers"]), **tail)

        click(page, "error")
        wait_clip(page, "error")
        page.wait_for_timeout(300)
        leak_error = resident_leak_pixels(page, "error", "video", "error")
        report.add("常驻让位 5：error 播出前藏起待机视频，屏上泄漏不超过 600 像素",
                   leak_error["leakOk"], **leak_error)
        click(page, "idle")
        wait_hidden(page, "error")

        click(page, "think")
        wait_clip(page, "think")
        caps = yield_capture(page, [["end", False]], "idle")
        fade_out = yield_fadeout_analysis(caps["end"]["samples"])
        report.add("常驻让位 6：think→idle 淡出时份额逐帧互补，层藏后待机回到 1，全程 total 不离 1",
                   fade_out["passed"], **fade_out)

        wait_hidden(page, "think")
        two_frames(page)
        caps = yield_capture(page, [["end", False]], "think")
        second = yield_second_analysis(caps["end"]["samples"], caps["end"]["clickAt"], caps["end"].get("firstInk"))
        report.add("常驻让位 9：think 第二次显示时，空画布期间层不亮、常驻为 1，第一帧从 0 起",
                   second["passed"], **second)

        # 淡出途中点回去：不清空画布，层不能出现「有透明度但没墨」的空帧；份额动画换手的那一刻内联值就得是本刻的份额。
        # 场景没造出来（没等到层淡到 0.25～0.75）就重来，最多三次；断言不过不重来
        for attempt in range(3):
            if attempt:
                click(page, "think"); wait_clip(page, "think")
            toggle = yield_toggle(page)
            if toggle["sceneMade"]:
                break
        toggle["attempts"] = attempt + 1
        report.add("常驻让位 10：淡出途中点回 think 不出现有透明度却没墨的帧，份额始终互补（点回去那一帧也是）",
                   toggle["passed"], **toggle)

        replay = page.evaluate("""() => {
          const video = document.querySelector('#figureVideo');
          const before = Number(getComputedStyle(video).opacity);
          window.stepStartup.start();
          return { before, after: Number(getComputedStyle(video).opacity) };
        }""")
        page.wait_for_function("() => window.stepStartup.startedAt && !window.stepStartup.running && window.stepStartup.finishedAt > 0",
                               timeout=40000, polling="raf")
        replay_idle = page.evaluate("""() => ({ state: window.stepStage.state,
          video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) })""")
        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        replay_think = page.evaluate("() => Number(getComputedStyle(document.querySelector('#figureVideo')).opacity)")
        report.add("常驻让位 11：重播启动当场恢复常驻；启动结束保持 idle；再进 think 后常驻让到 0",
                   replay["after"] == 1 and replay_idle["state"] == "idle" and replay_idle["video"] == 1 and replay_think <= .01,
                   immediate=replay, afterStartup=replay_idle, thinkVideoOpacity=replay_think)

        failed = page.evaluate("""() => {
          const layer = document.querySelector('.stage__clip[data-state=think]');
          layer.querySelector('video').dispatchEvent(new Event('error'));
          return { videoOpacity: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
            layerExists: Boolean(document.querySelector('.stage__clip[data-state=think]')), state: window.stepStage.state };
        }""")
        page.wait_for_timeout(1000)
        later = page.evaluate("() => Number(getComputedStyle(document.querySelector('#figureVideo')).opacity)")
        report.add("常驻让位 12：思考片中途出错，同一个任务里待机视频已回到 1、层已撤掉，1 秒后仍为 1",
                   failed["videoOpacity"] == 1 and not failed["layerExists"] and later == 1,
                   immediate=failed, afterOneSecond=later)
    finally:
        context.close()
        watch.clear()

    # 量具自检：份额靠主线程逐帧写的页面上，朴素采样量到明显帧滞后、帧末采样与产品同帧。
    context, page = open_page(no_pair_selfcheck_js)
    try:
        caps = yield_capture(page, [["naive", True], ["end", False]], "think")
        naive_max, end_max = yield_gap_max(caps["naive"]["samples"]), yield_gap_max(caps["end"]["samples"])
        selfcheck = (naive_max is not None and end_max is not None and naive_max >= .03
                     and end_max <= RESIDENT_OPACITY_TOL)
        report.add("常驻让位量具自检：份额靠主线程逐帧写的页面上，朴素采样量到明显帧滞后、帧末采样与产品同帧",
                   selfcheck, naiveMaxDiff=naive_max, endMaxDiff=end_max,
                   naiveSamples=len(caps["naive"]["samples"]), endSamples=len(caps["end"]["samples"]))
    finally:
        context.close(); watch.clear()

    # 三条「不下陷」像素曲线。每条都在自己的页面里暂停视频和动画，五张图之间画面不动。
    pixel_results = {}
    base_own_mask = None
    for mode, tag in (("in", "fade-in"), ("out", "fade-out"), ("switch", "think-done")):
        context, page = open_page()
        try:
            result = fade_luminance(page, mode, tag, capture_mask=(mode == "in"))
            if mode == "in":
                base_own_mask = result.pop("_ownMask", None)
            pixel_results[mode] = result
            report.add(f"常驻让位 3：{tag} 人物内部亮度对线性插值最大偏差不超过 1.5%",
                       result["passed"], **result)
        finally:
            context.close(); watch.clear()
    unique = pixel_results["in"]
    report.add("常驻让位 4：待机片独有的一块按 1 − 层不透明度退掉（p=.25/.5/.75 差 ≤ .04）",
               unique["uniqueOk"], uniquePixels=unique["uniquePixels"],
               uniqueMaxDiff=unique["uniqueMaxDiff"], uniqueShares=unique["uniqueShares"])

    def held_then_error(page):
        """思考稳住 → 把完成片的 seeking 钉死 → 切完成（思考层让路）→ 150ms 后完成片出错 → 逐帧记思考层。"""
        click(page, "think")
        wait_clip(page, "think")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity) >= .999",
                               timeout=3000, polling="raf")
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=done] video').readyState >= 2",
                               timeout=3000, polling="raf")
        page.evaluate("""() => { const v = document.querySelector('.stage__clip[data-state=done] video');
          Object.defineProperty(v, 'seeking', { get: () => true, configurable: true }); }""")
        click(page, "done")
        page.wait_for_timeout(150)
        held = page.evaluate("""() => ({ think: Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity),
          done: Number(getComputedStyle(document.querySelector('.stage__clip[data-state=done]')).opacity),
          video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) })""")
        page.evaluate("() => document.querySelector('.stage__clip[data-state=done] video').dispatchEvent(new Event('error'))")
        rows = page.evaluate("""() => new Promise((resolve) => {
          const t0 = performance.now(), rows = [];
          const tick = () => {
            const layer = document.querySelector('.stage__clip[data-state=think]');
            rows.push({ t: performance.now() - t0, opacity: layer ? Number(getComputedStyle(layer).opacity) : -1,
              hidden: layer ? layer.hidden : true, video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
              state: window.stepStage.state });
            if (!layer || layer.hidden || performance.now() - t0 >= 1500) resolve(rows); else requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        })""")
        return held, rows

    def held_error_verdict(held, rows):
        drop = next((r for r in rows if r["opacity"] < .5), None)
        hidden = next((r for r in rows if r["hidden"]), None)
        tail_rows = rows[rows.index(drop):] if drop else []
        monotonic = all(b["opacity"] <= a["opacity"] + .01 for a, b in zip(tail_rows, tail_rows[1:]))
        final = rows[-1] if rows else {}
        # 旧层得真的是淡出去的：只查「最后藏起来了」的话，当场隐藏也照样通过（层被移除时读数是 -1，drop 落在第一行、
        # 后面的单调性对空集合恒真）
        mid = [r for r in rows if 0 < r["opacity"] < .95]
        hard_cut = any((not a["hidden"]) and b["hidden"] and a["opacity"] > .05 for a, b in zip(rows, rows[1:]))
        # 淡出的起点由同步读数给（出错之前那一刻思考层是 1，见 held_ok）；采样的第一帧只要求还看得见——
        # 出错之后要是一个长帧，淡出已经走了一截，拿「第一帧 ≥ 0.9」当证据会把正确产品判红
        first_visible = bool(rows) and not rows[0]["hidden"] and rows[0]["opacity"] > .05
        held_ok = held["think"] >= .999 and held["done"] <= .001 and held["video"] <= RESIDENT_OPACITY_TOL
        passed = (held_ok and first_visible
                  and drop is not None and 0 < drop["opacity"] < .5 and drop["t"] <= 600
                  and len(mid) >= 5 and not hard_cut and monotonic
                  and hidden is not None and hidden["t"] > drop["t"] and hidden["t"] <= 1500
                  and final.get("video") == 1 and final.get("state") == "done")
        return {"passed": passed, "held": held, "heldOk": held_ok, "firstRowVisible": first_visible,
                "dropAtMs": drop["t"] if drop else None, "dropOpacity": drop["opacity"] if drop else None,
                "hiddenAtMs": hidden["t"] if hidden else None, "monotonic": monotonic, "midFrames": len(mid),
                "hardCut": hard_cut, "final": final, "samples": len(rows)}

    # 完成片第一帧之前出错：旧层在让路，随后照常淡出，页面仍保持 done。
    context, page = open_page()
    try:
        held, rows = held_then_error(page)
        result = held_error_verdict(held, rows)
        report.add("常驻让位 13：完成片第一帧前出错时思考层在让路，随后 600ms 内降到半幅以下、1500ms 内隐藏（是淡出去的，不硬切），状态仍 done",
                   result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 完成片一直画不出第一帧：旧层最多等约 700ms 后自己淡出；放开 seeking 后新层正常淡入。
    context, page = open_page()
    try:
        click(page, "think")
        wait_clip(page, "think")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity) >= .999",
                               timeout=3000, polling="raf")
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=done] video').readyState >= 2",
                               timeout=3000, polling="raf")
        page.evaluate("""() => { const v = document.querySelector('.stage__clip[data-state=done] video');
          Object.defineProperty(v, 'seeking', { get: () => true, configurable: true }); }""")
        caps = yield_capture(page, [["end", False]], "done", ms=1300)
        samples = caps["end"]["samples"]
        drop_index = next((i for i, s in enumerate(samples) if s["layers"].get("think", {}).get("opacity", 1) < .99), None)
        drop = samples[drop_index] if drop_index is not None else None
        before = samples[:drop_index] if drop_index is not None else []
        drop_at = drop["ts"] - caps["end"]["clickAt"] if drop else None
        before_min = min((s["layers"]["think"]["opacity"] for s in before), default=None)
        total_max = yield_total_max(samples)
        hold_ok = drop_at is not None and 600 <= drop_at <= 900 and before_min is not None and before_min >= .999
        page.evaluate("() => { delete document.querySelector('.stage__clip[data-state=done] video').seeking; }")
        released = page.evaluate("() => performance.now()")
        release_ok = False
        terminal = None
        try:
            page.wait_for_function("""() => { const think = document.querySelector('.stage__clip[data-state=think]');
              const done = document.querySelector('.stage__clip[data-state=done]');
              return think && think.hidden && done && !done.hidden && Number(getComputedStyle(done).opacity) >= .99
                && Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) <= .01; }""",
              timeout=1000, polling="raf")
            release_ok = True
        except PWTimeout:
            pass
        terminal = yield_switch_terminal(page)
        elapsed = page.evaluate("(t) => performance.now() - t", released)
        report.add("常驻让位 14：完成片等不到第一帧时，思考层在 600～900ms 后才让路；放开后 1 秒内完成层接替",
                   hold_ok and release_ok and total_max <= RESIDENT_OPACITY_TOL,
                   dropAtMs=drop_at, beforeDropThinkMin=before_min, totalMaxDiff=total_max,
                   releaseElapsedMs=elapsed, releaseOk=release_ok, terminal=terminal)
    finally:
        context.close(); watch.clear()

    # 常驻视频在思考状态下出错，静态立绘接替让位。
    context, page = open_page()
    try:
        install_yield_raf_freeze(page)
        click(page, "think")
        wait_clip(page, "think")
        # 等淡入那条份额动画走完再出错：它走完时会再核对一次份额，帧回调冻住了也拦不住，同帧让位的读数会被它改对
        page.wait_for_function("""() => { const v = document.querySelector('#figureVideo'),
          layer = document.querySelector('.stage__clip[data-state=think]');
          return Number(getComputedStyle(layer).opacity) >= .999 && v.getAnimations().length === 0; }""", timeout=4000, polling="raf")
        failed = dispatch_resident_error(page, freeze=True)
        leak = resident_leak_pixels(page, "think", "still", "resident-error-still")
        page.evaluate("window.stepStage.setState('idle')")
        wait_hidden(page, "think")
        two_frames(page)
        restored = page.evaluate("() => Number(getComputedStyle(document.querySelector('#figure img')).opacity)")
        report.add("常驻让位 15：常驻视频在思考中出错，静态立绘同帧接替让位；藏起它无泄漏；回 idle 后恢复 1",
                   failed["stillOpacity"] <= .01 and failed["videoHidden"] and not failed["stillHidden"]
                   and leak["leakOk"] and restored == 1,
                   immediate=failed, leak=leak, restoredIdleOpacity=restored)
    finally:
        context.close(); watch.clear()

    # 16：第一次显示就 seek 卡住，首帧保险撤层；撤层前不能淡入、不能让常驻。
    context, page = open_page()
    try:
        page.evaluate("""() => { const v = document.querySelector('.stage__clip[data-state=think] video');
          Object.defineProperty(v, 'seeking', { get: () => true, configurable: true }); }""")
        caps = yield_capture(page, [["end", False]], "think", ms=2500)
        state = page.evaluate("() => window.stepStage.state")
        guard = yield_frame_guard_analysis(caps["end"]["samples"], caps["end"]["clickAt"], "first", state)
        report.add("常驻让位 16：第一次显示迟迟画不出画面时，85～200 个帧回调内撤层；撤层前不淡入、常驻保持 1",
                   guard["passed"], **guard)
    finally:
        context.close(); watch.clear()

    def return_guard(page):
        """思考稳住 → 切 idle → 等它淡出到 0.15～0.85（按层自己的动画时钟）→ 把 seeking 钉死 → 点回 think → 采样 2.5 秒。
        场景没造出来（没等进那个窗口）就撤掉钉子重来，最多三次；断言不过不重来。"""
        mid = False
        for attempt in range(3):
            click(page, "think")
            page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity) >= .999",
                                   timeout=4000, polling="raf")
            click(page, "idle")
            mid = wait_layer_fading(page, "think", .15, .85)
            if mid:
                break
            page.evaluate("() => { delete document.querySelector('.stage__clip[data-state=think] video').seeking; }")
        page.evaluate("""() => { const v = document.querySelector('.stage__clip[data-state=think] video');
          Object.defineProperty(v, 'seeking', { get: () => true, configurable: true }); }""")
        caps = yield_capture(page, [["end", False]], "think", ms=2500)
        state = page.evaluate("() => window.stepStage.state")
        guard = yield_frame_guard_analysis(caps["end"]["samples"], caps["end"]["clickAt"], "return", state)
        return {**guard, "sceneMade": mid, "attempts": attempt + 1, "passed": mid and guard["passed"]}

    # 17：淡出途中点回来时 seek 卡住，旧画面先回升，再用 350ms 平滑淡出后撤层。
    context, page = open_page()
    try:
        guard = return_guard(page)
        report.add("常驻让位 17：淡出途中点回去且 seek 卡住时，旧画面先回升，再平滑淡出后撤层（无硬切）",
                   guard["passed"], **guard)
    finally:
        context.close(); watch.clear()

    # 18：一次性片收尾淡出刚起步时切走，不能让路；旧层自己淡出，待机接进来。
    context, page = open_page()
    try:
        end_fade = end_fade_case(page)
        report.add("常驻让位 18：一次性片收尾淡出刚起步时切走不让路，400ms 内旧层退场、待机接回，全程 total 不离 1",
                   end_fade["passed"], **end_fade)
    finally:
        context.close(); watch.clear()

    # 19：第一次淡入刚起步那一刻片子出错。份额动画此刻读作 1、终点是 0：只比此刻的值会把它留下，常驻角色被它带着退到看不见再弹回。
    context, page = open_page()
    try:
        start_error = yield_error_at_start(page)
        report.add("常驻让位 19：淡入刚起步那一刻片子出错，常驻角色当场回到 1 并一直保持（不跟着撤掉的层的份额动画退下去）",
                   start_error["passed"], **start_error)
    finally:
        context.close(); watch.clear()

    # 状态层上每建一条淡化，当场（旧动画已经取消、新动画刚建立）读层的计算样式
    EXPOSURE_HOOK = """() => { window.__exposure = []; const nativeAnimate = Element.prototype.animate;
      Element.prototype.animate = function (keyframes, options) {
        const anim = nativeAnimate.call(this, keyframes, options);
        if (this.classList && this.classList.contains('stage__clip')) window.__exposure.push({ who: this.dataset.state,
          from: Number(keyframes[0].opacity), to: Number(keyframes[keyframes.length - 1].opacity),
          computedAfter: Number(getComputedStyle(this).opacity) });
        return anim;
      }; }"""

    def wait_think_stable(page, timeout=4000):
        """思考层稳稳显示着：层的不透明度到了 1，常驻角色上没有还在走的份额动画。"""
        page.wait_for_function("""() => { const v = document.querySelector('#figureVideo'),
          layer = document.querySelector('.stage__clip[data-state=think]');
          return Number(getComputedStyle(layer).opacity) >= .999 && v.getAnimations().length === 0; }""", timeout=timeout, polling="raf")

    # 20：同一任务里连着切 done → idle（done 还没出帧就被切走）：空层不建淡出，思考层的份额动画不被挤掉。
    def unpainted_switch(page):
        click(page, "think"); wait_clip(page, "think")
        wait_think_stable(page)
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=done] video').readyState >= 2",
                               timeout=3000, polling="raf")
        immediate = page.evaluate("""() => {
          window.stepStage.setState('done'); window.stepStage.setState('idle');
          const done = document.querySelector('.stage__clip[data-state=done]');
          const think = document.querySelector('.stage__clip[data-state=think]');
          const video = document.querySelector('#figureVideo');
          return { doneHidden: done.hidden, doneAnimations: done.getAnimations().length,
            thinkAnimations: think.getAnimations().filter((a) => a.playState === 'running').length,
            thinkOpacity: Number(getComputedStyle(think).opacity),
            residentAnimations: video.getAnimations().filter((a) => a.playState === 'running').length,
            state: window.stepStage.state };
        }""")
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=think]').hidden", timeout=2000, polling="raf")
        two_frames(page)
        tail = page.evaluate("""() => ({ video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
          doneHidden: document.querySelector('.stage__clip[data-state=done]').hidden, state: window.stepStage.state })""")
        scene = immediate["state"] == "idle" and immediate["thinkAnimations"] == 1 and immediate["thinkOpacity"] >= .999
        passed = (scene and immediate["doneHidden"] and immediate["doneAnimations"] == 0 and immediate["residentAnimations"] == 1
                  and tail["video"] == 1 and tail["doneHidden"] and tail["state"] == "idle")
        return {"sceneMade": scene, "immediate": immediate, "tail": tail, "passed": passed}

    context, page = open_page()
    try:
        result = unpainted_switch(page)
        report.add("常驻让位 20：同一任务里连着切 done → idle（done 还没出帧就被切走）时，空层不建淡出、思考层的份额动画不被挤掉",
                   result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 21：一次性片播到结尾、收尾淡出还没起就收到 ended（长帧把「播完前 0.2 秒」那一帧跳过去了）：补一条 200ms 淡出再回待机。
    def ended_early(page):
        click(page, "done")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=done]')).opacity) >= .999",
                               timeout=6000, polling="raf")
        page.evaluate("""() => { const v = document.querySelector('.stage__clip[data-state=done] video');
          v.pause(); window.__endedRec = { fades: [], at: null }; }""")
        page.evaluate("() => window.__startYieldSampler('ended', false, 1200)")
        armed = page.evaluate("""() => {
          const layer = document.querySelector('.stage__clip[data-state=done]');
          const nativeAnimate = Element.prototype.animate;
          Element.prototype.animate = function (keyframes, options) {
            const anim = nativeAnimate.call(this, keyframes, options);
            if (this === layer) {
              if (window.__endedRec.at === null) window.__endedRec.at = performance.now();
              window.__endedRec.fades.push({ duration: options.duration, easing: options.easing,
                from: Number(keyframes[0].opacity), to: Number(keyframes[keyframes.length - 1].opacity) });
            }
            return anim;
          };
          layer.querySelector('video').dispatchEvent(new Event('ended'));
          return { fades: window.__endedRec.fades.slice(), hiddenNow: layer.hidden, state: window.stepStage.state,
            opacity: Number(getComputedStyle(layer).opacity), at: window.__endedRec.at };
        }""")
        page.wait_for_function("() => document.documentElement.dataset.state === 'idle'", timeout=2000, polling="raf")
        page.evaluate("() => window.__stopYieldSampler('ended')")
        samples = page.evaluate("() => window.__yieldSamplers.ended.samples")
        seq = [s["layers"].get("done", {}).get("opacity", -1) for s in samples]
        present = [v for v in seq if v >= 0]
        mid = [v for v in present if .05 < v < .95]
        hard_cut = any(a > .05 and b < 0 for a, b in zip(seq, seq[1:]))
        hidden_ts = next((s["ts"] for s in samples if s["layers"].get("done", {}).get("opacity", -1) < 0), None)
        fade_ok = (len(armed["fades"]) == 1 and armed["fades"][0]["duration"] == 200 and armed["fades"][0]["to"] == 0
                   and armed["fades"][0]["from"] >= .99 and armed["fades"][0]["easing"] == "ease-out")
        scene = armed["state"] == "done" and not armed["hiddenNow"] and armed["opacity"] >= .99
        # 起点由同步读数给（派发 ended 的同一段脚本里读到的 opacity ≥ .99，见 scene）
        passed = (scene and fade_ok and not hard_cut and len(mid) >= 5 and bool(present) and present[0] > .05
                  and all(b <= a + .001 for a, b in zip(present, present[1:]))
                  and hidden_ts is not None and armed["at"] is not None and hidden_ts - armed["at"] >= 150)
        return {"sceneMade": scene, "immediate": armed, "fadeOk": fade_ok, "hardCut": hard_cut, "midFrames": len(mid),
                "opacityStart": present[0] if present else None,
                "hiddenAfterMs": None if hidden_ts is None or armed["at"] is None else round(hidden_ts - armed["at"]),
                "passed": passed}

    context, page = open_page()
    try:
        result = ended_early(page)
        report.add("常驻让位 21：一次性片播到结尾、收尾淡出还没起就收到 ended 时，补一条 200ms 淡出再回待机（不硬切）",
                   result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 22：淡出途中点「重播启动」并立刻跳过：那条淡出走完（不硬切），层和常驻份额始终互补，状态是 idle。
    # （review42 的 P1-2 建议改成「重播时把还在淡出的层当场收起」——那样跳过时会硬切，和「不要硬切」相悖，不采纳；这条把现状钉住。）
    def replay_during_fade(page):
        click(page, "think"); wait_clip(page, "think")
        wait_think_stable(page)
        page.evaluate("() => window.__startYieldSampler('replay', false, 1500)")
        # 重播和跳过之间要隔一个微任务检查点：重播启动时收起状态层的逻辑挂在 class 变化的观察器上（微任务），
        # 同一段脚本里连着重播和跳过的话它根本不会跑，场景是空的。这里等自己的观察器收到通知再点跳过——
        # 它比产品的观察器晚注册、后跑，产品的那段已经走完；中间不出帧，淡出还没起步，两个读数都是同步的
        rec = page.evaluate("""async () => {
          const layer = document.querySelector('.stage__clip[data-state=think]');
          const seen = new Promise((resolve) => new MutationObserver((records, obs) => { obs.disconnect(); resolve(true); })
            .observe(document.documentElement, { attributes: true, attributeFilter: ['class'] }));
          document.querySelector(".wb__state[data-state='idle']").click();
          // 点重播之前的事实：思考层还看得见、状态已经是 idle（淡出从这一刻起算）
          const before = { hidden: layer.hidden, opacity: Number(getComputedStyle(layer).opacity), state: window.stepStage.state };
          window.stepStartup.start();
          const observerRan = await Promise.race([seen, new Promise((resolve) => setTimeout(() => resolve(false), 2000))]);
          const immediate = { hidden: layer.hidden, opacity: Number(getComputedStyle(layer).opacity),
            state: window.stepStage.state };
          document.querySelector('#startupSkip').click();
          return { before, immediate, observerRan };
        }""")
        before, immediate = rec["before"], rec["immediate"]
        page.wait_for_timeout(900)
        page.evaluate("() => window.__stopYieldSampler('replay')")
        samples = page.evaluate("() => window.__yieldSamplers.replay.samples")
        seq = [s["layers"].get("think", {}).get("opacity", -1) for s in samples]
        present = [v for v in seq if v >= 0]
        mid = [v for v in present if .05 < v < .95]
        hard_cut = any(a > .05 and b < 0 for a, b in zip(seq, seq[1:]))
        total = yield_total_max(samples)
        end = page.evaluate("""() => ({ state: window.stepStage.state,
          thinkHidden: document.querySelector('.stage__clip[data-state=think]').hidden,
          video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
          startupFinished: Boolean(window.stepStartup.finishedAt), startupRunning: Boolean(window.stepStartup.running) })""")
        # 场景 = 点重播之前淡出已经起算、观察器确实跑过；产品预期（跳过那一刻层还看得见）单独一项
        scene = (rec["observerRan"] and before["state"] == "idle" and not before["hidden"] and before["opacity"] >= .9)
        still_fading = not immediate["hidden"] and immediate["opacity"] >= .9 and immediate["state"] == "idle"
        passed = (scene and still_fading and not hard_cut and len(mid) >= 5 and bool(present)
                  and all(b <= a + .001 for a, b in zip(present, present[1:]))
                  and total <= RESIDENT_OPACITY_TOL and end["state"] == "idle" and end["thinkHidden"]
                  and end["video"] == 1 and end["startupFinished"] and not end["startupRunning"])
        return {"sceneMade": scene, "before": before, "stillFadingAtSkip": still_fading, "immediate": immediate,
                "observerRan": rec["observerRan"], "hardCut": hard_cut, "midFrames": len(mid), "totalMaxDiff": total,
                "end": end, "passed": passed}

    context, page = open_page()
    try:
        result = replay_during_fade(page)
        report.add("常驻让位 22：淡出途中点「重播启动」并立刻跳过时，那条淡出走完（不硬切），层和常驻份额始终互补，状态是 idle",
                   result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 23：思考层还在淡出时切到完成：完成层画出第一帧时把思考层的淡出并进同一批重起，常驻份额仍是一条同步动画。
    def staggered_switch(page):
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=done] video').readyState >= 2",
                               timeout=3000, polling="raf")
        mid_fade = False
        for attempt in range(3):  # 没等到落进 0.2～0.8（长帧把它跳过去了）就重来；断言不过不重来
            click(page, "think"); wait_clip(page, "think")
            wait_think_stable(page)
            page.evaluate("() => window.stepStage.setState('idle')")
            mid_fade = wait_layer_fading(page, "think", .2, .8)
            if mid_fade:
                break
            page.wait_for_function("() => document.querySelector('.stage__clip[data-state=think]').hidden",
                                   timeout=3000, polling="raf")
        page.evaluate("""() => {
          window.__batchRec = { anims: [] };
          window.__taskSeq = 0; window.__taskBump = false;
          const nativeAnimate = Element.prototype.animate;
          Element.prototype.animate = function (keyframes, options) {
            const anim = nativeAnimate.call(this, keyframes, options);
            const who = this.id === 'figureVideo' ? 'resident' : (this.classList && this.classList.contains('stage__clip'))
              ? this.dataset.state : 'other';
            if (who !== 'other') {
              // 任务号：同一个任务里建的动画共用一个号（本任务末尾的微任务里加一）。比时间戳可靠：高刷新率下相隔 10ms 的两次建立
              // 中间可能已经出过帧
              if (!window.__taskBump) { window.__taskBump = true;
                queueMicrotask(() => { window.__taskBump = false; window.__taskSeq += 1; }); }
              window.__batchRec.anims.push({ who, from: Number(keyframes[0].opacity), to: Number(keyframes[keyframes.length - 1].opacity),
                duration: options.duration, easing: options.easing, at: performance.now(), task: window.__taskSeq });
            }
            return anim;
          };
          window.stepStage.setState('done');
        }""")
        try:
            page.wait_for_function("() => window.__batchRec.anims.some((a) => a.who === 'done')", timeout=3000, polling="raf")
        except PWTimeout:
            return {"sceneMade": False, "timeout": True, "passed": False, "midFade": mid_fade, "attempts": attempt + 1,
                    "anims": page.evaluate("() => window.__batchRec.anims"), "residentAnimations": 0,
                    "thinkAnimations": 0, "end": None}
        page.wait_for_function("""() => { const think = document.querySelector('.stage__clip[data-state=think]');
          const done = document.querySelector('.stage__clip[data-state=done]');
          return think.hidden && !done.hidden && Number(getComputedStyle(done).opacity) >= .999; }""", timeout=3000, polling="raf")
        two_frames(page)
        anims = page.evaluate("() => window.__batchRec.anims")
        end = page.evaluate("""() => ({ video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
          thinkHidden: document.querySelector('.stage__clip[data-state=think]').hidden, state: window.stepStage.state })""")
        done_anim = next((a for a in anims if a["who"] == "done"), None)
        # 完成层淡入那一个任务里建立的才算：重起之前思考层自己那条淡出（和它配的份额动画）不算。
        # 同一个任务里份额动画可能建了两条（并批时先按思考层配一条、完成层淡入再配一条，前一条当场就撤了，从不显示）——最后一条才是留在屏上的
        batch = [a for a in anims if done_anim is not None and a["task"] == done_anim["task"]
                 and abs(a["at"] - done_anim["at"]) <= 50]
        think_batch = [a for a in batch if a["who"] == "think"]
        resident_batch = [a for a in batch if a["who"] == "resident"]
        same_task = done_anim is not None and len([a for a in batch if a["who"] == "done"]) == 1
        scene = mid_fade and done_anim is not None
        last = resident_batch[-1] if resident_batch else None
        passed = (scene and same_task and len(think_batch) == 1 and last is not None
                  and 0 < think_batch[0]["from"] < .95 and think_batch[0]["to"] == 0
                  and think_batch[0]["duration"] == 350 and think_batch[0]["easing"] == "ease-out"
                  and done_anim["from"] == 0 and done_anim["to"] == 1
                  and done_anim["duration"] == 350 and done_anim["easing"] == "ease-out"
                  and last["duration"] == 350 and last["easing"] == "ease-out" and last["to"] == 0
                  and abs(last["from"] - (1 - think_batch[0]["from"])) <= .002
                  and end["thinkHidden"] and end["video"] <= .01 and end["state"] == "done")
        return {"sceneMade": scene, "midFade": mid_fade, "attempts": attempt + 1, "anims": anims, "batchAnimations": len(batch),
                "thinkAnimations": len(think_batch), "residentAnimations": len(resident_batch),
                "sameTask": same_task, "end": end, "passed": passed}

    context, page = open_page()
    try:
        result = staggered_switch(page)
        report.add("常驻让位 23：思考层还在淡出时切到完成，完成层画出第一帧时把思考层的淡出并进同一批重起，常驻份额仍是一条同步动画",
                   result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 24：完成片从头播到回待机：层的不透明度到 1 之后只降不升；这一段里建立的每一条淡化，建立那一刻层的计算样式等于它的第一个关键帧。
    # 层在样式表里的底值是 0；帧回调里「取消旧动画 + 新建」时新动画在建立的那一帧就按第一个关键帧生效（同步探针量过），不露底值。
    # 逐帧的份额判据对「层 0 + 层 0 + 待机 1」是瞎的（加起来正好是 1），所以这里直接量层自己。
    def ending_exposure(page):
        page.evaluate(EXPOSURE_HOOK)
        page.evaluate("() => window.__startYieldSampler('ending', false, 7000)")
        click(page, "done")
        page.wait_for_function("() => document.documentElement.dataset.state === 'idle'", timeout=9000, polling="raf")
        page.evaluate("() => window.__stopYieldSampler('ending')")
        samples = page.evaluate("() => window.__yieldSamplers.ending.samples")
        creations = page.evaluate("() => window.__exposure")
        seq = [s["layers"].get("done", {}).get("opacity", -1) for s in samples if not s.get("sync")]
        seq = [v for v in seq if v >= 0]
        stable = [i for i, v in enumerate(seq) if v >= .999]
        drop = next((i for i in range(1, len(seq)) if stable and i > stable[0] and seq[i] < .999), None)
        tail = seq[drop:] if drop is not None else []
        monotone = all(b <= a + .003 for a, b in zip(tail, tail[1:]))
        mid = [v for v in tail if .05 < v < .95]
        exposed = [c for c in creations if abs(c["computedAfter"] - c["from"]) > .001]
        scene = len(stable) >= 10 and drop is not None and len(mid) >= 8 and len(creations) >= 2
        passed = scene and not exposed and monotone
        return {"sceneMade": scene, "monotone": monotone, "stableFrames": len(stable), "midFrames": len(mid),
                "creations": creations, "exposed": exposed, "samples": len(seq), "passed": passed}

    context, page = open_page()
    try:
        result = ending_exposure(page)
        report.add("常驻让位 24：完成片播到回待机，层到 1 之后只降不升；每一条淡化建立的那一刻层就是它的起点（不露样式表里的底值）",
                   result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 反面对照一：拿掉相加混合。份额公式照样成立，但人物内部会变暗。
    context, page = open_page(css=no_blend_css)
    try:
        dark = fade_luminance(page, "in", "negative-no-blend")
        click(page, "idle"); wait_hidden(page, "think")
        caps = yield_capture(page, [["end", False]], "think")
        dark_fadein = yield_fadein_analysis(caps["end"]["samples"], yield_terminal(page, "think"), caps["end"].get("firstInk"))
        caps = yield_capture(page, [["end", False]], "idle")
        dark_fadeout = yield_fadeout_analysis(caps["end"]["samples"])
        click(page, "think"); wait_clip(page, "think")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity) >= .999",
                               timeout=3000, polling="raf")
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=done] video').readyState >= 2",
                               timeout=3000, polling="raf")
        caps = yield_capture(page, [["end", False]], "done")
        dark_direct = yield_direct_analysis(caps["end"]["samples"], yield_switch_terminal(page), caps["end"].get("firstInk"))
        opacity_ok = dark_fadein["passed"] and dark_fadeout["passed"] and dark_direct["passed"]
        report.add("反面对照：普通叠加把人物压暗的场景造出来了", dark["scene"], deviationPct=dark["deviationPct"], bodyPixels=dark["bodyPixels"])
        report.add("反面对照：只有人物亮度不下陷判据拦住普通叠加，淡入/淡出/直接切换的份额判据照常通过",
                   dark["scene"] and dark["deviation"] >= .10 and opacity_ok,
                   criterionOk=dark["passed"], deviationPct=dark["deviationPct"], opacityCriteriaOk=opacity_ok,
                   fadein=dark_fadein, fadeout=dark_fadeout, direct=dark_direct)
    finally:
        context.close(); watch.clear()

    # 反面对照二：常驻角色完全不让位。稳态泄漏和待机片独有块都必须失败。
    context, page = open_page(no_yield_js)
    try:
        curve = fade_luminance(page, "in", "negative-no-yield", own_mask=base_own_mask)
        wait_clip(page, "think")
        page.wait_for_timeout(500)
        leak = resident_leak_pixels(page, "think", "video", "negative-no-yield")
        report.add("反面对照：常驻角色完全不让位的场景造出来了", leak["scene"], leak=leak, uniquePixels=curve["uniquePixels"])
        report.add("反面对照：稳态泄漏和待机片独有块两条拦住完全不让位",
                   leak["scene"] and leak["leak"] >= 3000 and not curve["uniqueOk"],
                   leakCriterionOk=leak["leakOk"], uniqueCriterionOk=curve["uniqueOk"],
                   leak=leak, uniquePixels=curve["uniquePixels"], uniqueMaxDiff=curve["uniqueMaxDiff"])
    finally:
        context.close(); watch.clear()

    # 反面对照三：淡入不等第一帧。第一次和第二次显示的有墨前条件都失败，终态与互补仍成立。
    context, page = open_page(early_fade_js)
    try:
        caps = yield_capture(page, [["end", False]], "think", hold_seeking_ms=250)
        first = yield_fadein_analysis(caps["end"]["samples"], yield_terminal(page, "think"), caps["end"].get("firstInk"))
        click(page, "idle"); wait_hidden(page, "think")
        caps = yield_capture(page, [["end", False]], "think", hold_seeking_ms=250)
        second = yield_second_analysis(caps["end"]["samples"], caps["end"]["clickAt"], caps["end"].get("firstInk"))
        claimed = (first["prepaintMax"] > .001 or first["firstInkOpacity"] > .02
                   or second["prepaintMax"] > .001 or second["firstInkOpacity"] > .02)
        normal = (first["terminal"]["video"] <= .01 and first["terminal"]["layer"] >= .99
                  and first["totalMaxDiff"] <= RESIDENT_OPACITY_TOL and second["sceneMade"])
        report.add("反面对照：画布还空着就开始淡入的场景造出来了", claimed, first=first, second=second)
        report.add("反面对照：只有有墨前层不亮和第一帧从 0 起两条拦住提前淡入",
                   claimed and normal and not (first["passed"] and second["passed"]),
                   criterionOk=first["passed"] and second["passed"], first=first, second=second)
    finally:
        context.close(); watch.clear()

    # 反面对照四：直接切换时旧层不让路。新层还没墨的窗口里思考层先淡、待机片插进来。
    context, page = open_page(no_hold_js)
    try:
        click(page, "think"); wait_clip(page, "think")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity) >= .999",
                               timeout=3000, polling="raf")
        caps = yield_capture(page, [["end", False]], "done", hold_seeking_ms=250)
        direct = yield_direct_analysis(caps["end"]["samples"], yield_switch_terminal(page), caps["end"].get("firstInk"))
        pre_bad = direct["prepaintThinkMin"] < .999 or direct["prepaintVideoMax"] > RESIDENT_OPACITY_TOL
        rest_ok = (direct["totalMaxDiff"] <= RESIDENT_OPACITY_TOL and direct["terminal"]["thinkHidden"]
                   and direct["terminal"]["doneOpacity"] >= .99)
        report.add("反面对照：旧层不让路、待机片插进来的场景造出来了", direct["prepaintFrames"] > 0 and pre_bad, direct=direct)
        report.add("反面对照：只有新层有墨前旧层稳住和待机不插入两条拦住不让路补丁",
                   direct["prepaintFrames"] > 0 and pre_bad and rest_ok,
                   criterionOk=direct["passed"], direct=direct)
    finally:
        context.close(); watch.clear()

    # 反面对照五：状态片出错撤层时不同步，层已经没了但常驻还要等下一帧才回来。
    context, page = open_page(no_fail_sync_js)
    try:
        click(page, "think"); wait_clip(page, "think")
        failed = page.evaluate("""() => {
          document.querySelector('.stage__clip[data-state=think] video').dispatchEvent(new Event('error'));
          return { videoOpacity: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
            layerExists: Boolean(document.querySelector('.stage__clip[data-state=think]')), state: window.stepStage.state };
        }""")
        page.wait_for_timeout(1000)
        later = page.evaluate("() => Number(getComputedStyle(document.querySelector('#figureVideo')).opacity)")
        scene = not failed["layerExists"] and failed["state"] == "think" and later == 1
        criterion_ok = failed["videoOpacity"] == 1
        report.add("反面对照：状态片撤层后常驻晚一帧回来的场景造出来了", scene, immediate=failed, afterOneSecond=later)
        report.add("反面对照：只有出错同帧恢复判据拦住撤层不同步的补丁",
                   scene and not criterion_ok, criterionOk=criterion_ok, immediate=failed, afterOneSecond=later)
    finally:
        context.close(); watch.clear()

    # 反面对照六：常驻视频出错后静态立绘以 1 露在状态片底下。
    context, page = open_page(no_still_sync_js)
    try:
        install_yield_raf_freeze(page)
        click(page, "think"); wait_clip(page, "think")
        # 同上：等份额动画走完，出错之后没有别处会再核对，撤层不同步的坏状态才留得住
        page.wait_for_function("""() => { const v = document.querySelector('#figureVideo'),
          layer = document.querySelector('.stage__clip[data-state=think]');
          return Number(getComputedStyle(layer).opacity) >= .999 && v.getAnimations().length === 0; }""", timeout=4000, polling="raf")
        failed = dispatch_resident_error(page, freeze=True)
        leak = resident_leak_pixels(page, "think", "still", "negative-no-still-sync")
        scene = failed["stillOpacity"] == 1 and failed["videoHidden"] and not failed["stillHidden"] and leak["scene"]
        criterion_ok = failed["stillOpacity"] <= .01 and leak["leakOk"]
        report.add("反面对照：静态立绘以 1 露在状态片底下的场景造出来了", scene, immediate=failed, leak=leak)
        report.add("反面对照：只有静态立绘同帧让位与泄漏判据拦住视频出错后不同步的补丁",
                   scene and not criterion_ok and leak["leak"] >= 3000, criterionOk=criterion_ok, immediate=failed, leak=leak)
    finally:
        context.close(); watch.clear()

    # 反面对照七：画出第一帧那一帧不同步。把第一条淡入动画拨到 80ms，层已明显 >0 但常驻还没跟上。
    context, page = open_page(no_first_sync_js)
    try:
        caps = yield_capture(page, [["end", False]], "think", advance_first_ms=80)
        first = yield_fadein_analysis(caps["end"]["samples"], yield_terminal(page, "think"), caps["end"].get("firstInk"))
        rest_ok = (first["laterTotalMaxDiff"] <= RESIDENT_OPACITY_TOL and first["terminal"]["video"] <= .01
                   and first["terminal"]["layer"] >= .99 and first["prepaintMax"] <= .001)
        report.add("反面对照：第一帧层已上色但常驻还没同步的场景造出来了",
                   first["totalMaxDiff"] > RESIDENT_OPACITY_TOL and rest_ok, first=first, advancedFirstFrameMs=80)
        report.add("反面对照：只有淡入全程 total 判据拦住第一帧不同步的补丁（逐帧写和份额动画都没跟上）",
                   first["totalMaxDiff"] > RESIDENT_OPACITY_TOL and rest_ok and selfcheck,
                   criterionOk=first["passed"], first=first, advancedFirstFrameMs=80,
                   positiveSelfcheck={"naiveMaxDiff": naive_max, "endMaxDiff": end_max, "ok": selfcheck})
    finally:
        context.close(); watch.clear()

    # 反面对照：没有首帧保险。第一次显示一直停在等着淡入，层不撤、常驻不让。
    context, page = open_page(no_frame_guard_js)
    try:
        page.evaluate("""() => { const v = document.querySelector('.stage__clip[data-state=think] video');
          Object.defineProperty(v, 'seeking', { get: () => true, configurable: true }); }""")
        caps = yield_capture(page, [["end", False]], "think", ms=2500)
        state = page.evaluate("() => window.stepStage.state")
        guard = yield_frame_guard_analysis(caps["end"]["samples"], caps["end"]["clickAt"], "first", state)
        scene = (guard["removalTick"] is None and guard["prepaintMax"] is not None
                 and guard["prepaintMax"] <= .001 and guard["prepaintVideoMin"] == 1 and state == "think")
        report.add("反面对照：没有首帧保险时第一次显示一直等着淡入的场景造出来了", scene, **guard)
        report.add("反面对照：只有首帧撤层判据拦住没有保险的补丁",
                   scene and not guard["passed"], criterionOk=guard["passed"], **guard)
    finally:
        context.close(); watch.clear()

    # 反面对照：没有首帧保险。淡出途中点回来停在旧画面上，层回到 1、常驻一直让着。
    context, page = open_page(no_frame_guard_js)
    try:
        guard = return_guard(page)
        scene = (guard["sceneMade"] and guard["removalTick"] is None and guard["peakOpacity"] is not None
                 and guard["peakOpacity"] >= .99 and guard["videoEnd"] is not None
                 and guard["videoEnd"] <= RESIDENT_OPACITY_TOL and guard["visibleNoInkFrames"] == 0
                 and guard["state"] == "think")
        report.add("反面对照：没有首帧保险时点回去停在旧画面上的场景造出来了", scene, **guard)
        report.add("反面对照：只有点回去的首帧撤层判据拦住没有保险的补丁",
                   scene and not guard["passed"], criterionOk=guard["passed"], **guard)
    finally:
        context.close(); watch.clear()

    # 反面对照：超时当场撤层。开始下降的时刻仍对，但淡出帧数和最大降幅不过。
    context, page = open_page(no_timeout_fade_js)
    try:
        guard = return_guard(page)
        scene = (guard["sceneMade"] and guard["removalTick"] is not None and guard["peakOpacity"] is not None
                 and guard["peakOpacity"] >= .99 and guard["state"] == "think")
        report.add("反面对照：首帧保险超时当场撤层的场景造出来了", scene, **guard)
        report.add("反面对照：只有淡出帧数和相邻降幅拦住超时当场撤层",
                   scene and guard["timingOk"] and not guard["fadeOk"] and not guard["passed"],
                   criterionOk=guard["passed"], **guard)
    finally:
        context.close(); watch.clear()

    # 反面对照十：淡出刚起步也让路。被暂停的 error 淡出继续占着 1，待机片插不进来。
    context, page = open_page(no_fade_guard_js)
    try:
        end_fade = end_fade_case(page)
        bad = (end_fade["sceneMade"] and end_fade["errorHidden"] is False and end_fade["errorOpacity"] is not None
               and end_fade["errorOpacity"] >= .999 and end_fade["video"] is not None
               and end_fade["video"] <= RESIDENT_OPACITY_TOL)
        report.add("反面对照：收尾淡出刚起步也让路的场景造出来了", bad, endFade=end_fade)
        report.add("反面对照：只有收尾淡出切走判据拦住淡出刚起步也让路的补丁",
                   bad and not end_fade["passed"], criterionOk=end_fade["passed"], endFade=end_fade)
    finally:
        context.close(); watch.clear()

    # 反面对照十一：份额动画还在就只比此刻的值。淡入刚起步那一刻撤层，份额动画被留下，常驻角色退到 0 再弹回。
    context, page = open_page(no_target_check_js)
    try:
        kept = yield_error_at_start(page)
        # 留下的那条份额动画把常驻角色带到 0（这一帧之后层都藏了，逐帧核对也停了），走完才弹回 1
        dipped = (kept["videoMin"] is not None and kept["videoMin"] <= .05 and kept["comeback"] is not None
                  and kept["comeback"] >= .999)
        report.add("反面对照：淡入刚起步时撤层、份额动画被留下，常驻角色退到 0 再弹回的场景造出来了",
                   kept["sceneMade"] and kept["stateHeld"] and dipped, errorAtStart=kept)
        report.add("反面对照：只有「出错后常驻保持 1」拦住份额动画不比终点的补丁",
                   kept["sceneMade"] and kept["stateHeld"] and dipped and not kept["passed"],
                   criterionOk=kept["passed"], errorAtStart=kept)
    finally:
        context.close(); watch.clear()

    # 反面对照十二：空层上建了一条 0→0 淡出，把思考层刚配好的份额动画挤掉（review42 的 P1-1）。
    context, page = open_page(variants["空层也建淡出"])
    try:
        result = unpainted_switch(page)
        bad = (result["sceneMade"] and not result["immediate"]["doneHidden"] and result["immediate"]["doneAnimations"] == 1
               and result["immediate"]["residentAnimations"] == 0
               and result["tail"]["video"] == 1 and result["tail"]["doneHidden"] and result["tail"]["state"] == "idle")
        report.add("反面对照：空层上建了一条 0→0 淡出、思考层的份额动画被挤掉的场景造出来了", bad, **result)
        report.add("反面对照：只有「空层不建淡出、份额动画不被挤掉」拦住它（其余照常：思考层淡完、待机回到 1）",
                   bad and not result["passed"], criterionOk=result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 反面对照十三：ended 先到时当场隐藏（review42 的 P1-3）。
    context, page = open_page(variants["ended 先到时当场隐藏"])
    try:
        result = ended_early(page)
        bad = (not result["immediate"]["fades"] and result["immediate"]["hiddenNow"] and result["immediate"]["state"] == "idle")
        report.add("反面对照：ended 先到时层被当场隐藏、状态当场回到待机的场景造出来了", bad, **result)
        report.add("反面对照：只有「补一条 200ms 淡出再回待机」拦住当场隐藏", bad and not result["passed"],
                   criterionOk=result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 反面对照十四：收尾淡出切走时旧层当场隐藏（review42 的 P1-4：原来只看最终状态，硬切也照样通过）。
    context, page = open_page(variants["切走时旧层当场隐藏"])
    try:
        end_fade = end_fade_case(page)
        bad = (end_fade["sceneMade"] and end_fade["errorHidden"] is True and end_fade["video"] is not None
               and end_fade["video"] >= .6 and end_fade["totalMaxDiff"] is not None
               and end_fade["totalMaxDiff"] <= RESIDENT_OPACITY_TOL and end_fade.get("fadeSeen") is False)
        report.add("反面对照：收尾淡出切走时旧层当场隐藏的场景造出来了", bad, endFade=end_fade)
        report.add("反面对照：只有「旧层是淡出去的」拦住当场隐藏（藏起来了、常驻回来了、total 不离 1 都照常）",
                   bad and not end_fade["passed"], criterionOk=end_fade["passed"], endFade=end_fade)
    finally:
        context.close(); watch.clear()

    # 反面对照十五：完成片第一帧前出错时，让路的思考层被当场移除（review42 的 P1-4：原来 drop 落在第一行、单调性对空集合恒真）。
    context, page = open_page(variants["出错时让路的旧层当场移除"])
    try:
        held, rows = held_then_error(page)
        result = held_error_verdict(held, rows)
        bad = (result["heldOk"] and not result["firstRowVisible"] and result["monotonic"]
               and result["hiddenAtMs"] is not None and result["hiddenAtMs"] <= 1500
               and result["final"].get("video") == 1 and result["final"].get("state") == "done")
        report.add("反面对照：完成片第一帧前出错时让路的思考层被当场移除的场景造出来了", bad, **result)
        report.add("反面对照：只有「旧层是淡出去的」拦住当场移除（让路、单调、最终隐藏和状态都照常）",
                   bad and not result["passed"], criterionOk=result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 反面对照十六：错峰淡出时两条层各淡各的，常驻份额没有同步动画（review42 的 P2-1）。
    context, page = open_page(variants["淡入时不并批"])
    try:
        result = staggered_switch(page)
        bad = (result["sceneMade"] and not result.get("timeout") and result["thinkAnimations"] == 0
               and result["residentAnimations"] == 0 and result["end"] is not None
               and result["end"]["thinkHidden"] and result["end"]["video"] <= .01 and result["end"]["state"] == "done")
        report.add("反面对照：错峰淡出时两条层各淡各的、常驻份额没有同步动画的场景造出来了", bad, **result)
        report.add("反面对照：只有「并进同一批、份额仍是一条同步动画」拦住它（其余照常：两条层各自淡完）",
                   bad and not result["passed"], criterionOk=result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 反面对照十七：重播启动时把还在淡出的层当场收起（review42 的 P1-2 建议的修法）：跳过那一刻旧层被硬切。
    context, page = open_page(variants["重播启动时把还在淡出的层当场收起"])
    try:
        result = replay_during_fade(page)
        bad = (result["sceneMade"] and result["immediate"]["hidden"] and result["midFrames"] == 0
               and result["end"]["state"] == "idle" and result["end"]["thinkHidden"] and result["end"]["video"] == 1)
        report.add("反面对照：重播启动时还在淡出的层被当场收起、跳过那一刻硬切的场景造出来了", bad, **result)
        report.add("反面对照：只有「那条淡出走完」拦住当场收起（其余照常：状态是 idle、层藏起、待机回到 1）",
                   bad and not result["passed"], criterionOk=result["passed"], **result)
    finally:
        context.close(); watch.clear()

    # 反面对照十八：新层有墨的那一刻旧层露出样式表里的底值（层 0 + 层 0 + 待机 1，加起来正好是 1）。
    # 逐帧的份额判据分不出它，「有墨那一刻旧层是 1」拦得住。
    context, page = open_page(variants["层的淡化晚 1ms 生效（露底值）"])
    try:
        click(page, "think"); wait_clip(page, "think")
        page.wait_for_function("() => Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity) >= .999",
                               timeout=3000, polling="raf")
        caps = yield_capture(page, [["end", False]], "done")
        direct = yield_direct_analysis(caps["end"]["samples"], yield_switch_terminal(page), caps["end"].get("firstInk"))
        ink = caps["end"].get("firstInk") or {}
        bad = (ink.get("layers", {}).get("think", -1) <= .001 and ink.get("video", 0) >= .999)
        rest_ok = (direct["prepaintFrames"] > 0 and direct["prepaintThinkMin"] >= .999
                   and direct["terminal"]["thinkHidden"] and direct["terminal"]["doneOpacity"] >= .99)
        report.add("反面对照：新层有墨那一刻旧层露出底值（0）、待机补到 1 的场景造出来了", bad,
                   firstInk=ink, prepaintFrames=direct["prepaintFrames"], restOk=rest_ok)
        report.add("反面对照：只有「有墨那一刻旧层还是 1」拦得住露底值的那一帧（有墨前的让路和终态照常）",
                   bad and rest_ok and not direct["passed"] and not direct["firstInkOk"],
                   criterionOk=direct["passed"], restOk=rest_ok, direct=direct)
    finally:
        context.close(); watch.clear()

    # 反面对照十九：收尾淡出起步那一帧层露出底值（层 0 + 待机 0，角色黑一帧）。
    context, page = open_page(variants["层的淡化晚 1ms 生效（露底值）"])
    try:
        result = ending_exposure(page)
        bad = result["sceneMade"] and bool(result["exposed"])
        report.add("反面对照：收尾淡出起步那一刻层露出底值的场景造出来了", bad, **result)
        report.add("反面对照：只有「淡化建立的那一刻层就是它的起点」和「到 1 之后只降不升」拦得住露底值",
                   bad and not result["passed"], criterionOk=result["passed"], **result)
    finally:
        context.close(); watch.clear()


# ── 真实出帧里的交叉淡化 ─────────────────────────────────────────────────────
# 逐帧读份额读的是主线程的值；把动画暂停再截图，两边是同步的。这两样都看不见「合成器正要画的那一帧」：层的不透明度是
# 合成器动画，常驻角色的份额要是靠主线程逐帧写，只在主线程来得及的帧上对得上；主线程来不及的帧上（一帧超过一个刷新
# 周期）合成器照常走层的动画，主线程写进去的份额还停在上一帧的值——实测份额偏差到 0.12、人物内部残差 21 级（淡入时
# 亮一截、淡出时暗一截），而逐帧读份额照样互补；不忙的时候也偶发整段晚一帧（偏差 0.065）。这一组什么都不暂停：按合成器真实的出帧抓屏（CDP screencast，PNG、每帧带
# 合成器的时间戳），两条片子冻住（两端的画面不变），淡化中每一帧都该落在两张端点画面的连线上；另在主线程每帧忙等
# 22ms 的页面上再量一遍
LIVE_RESIDUAL_MAX = 2.0    # 人物内部一帧画面到连线的均方根残差（RGB 三通道，0～255）：份额差 0.06 时约 9.7
LIVE_SHARE_TOL = 0.03      # 画出来的份额之和（待机 + 各层）偏离 1 的上限
LIVE_FRAMES_MIN = 10       # 淡化中段（连线上的位置 0.05～0.95）至少采到几帧：60fps × 350ms 约 21 帧
LIVE_BUSY_MS = 22          # 主线程每帧开头忙等这么久：加上页面自己的活，一帧超过 60Hz 的一个刷新周期（16.7ms）
LIVE_RESTART_STEP = 0.10   # 错峰重起前后，画面在旧连线（思考 → 待机）上的位置最多差这么多：淡出中段一帧（16.7ms）走 0.05
LIVE_BUSY_JS = """(ms) => {
  // 排在页面自己的帧回调前面（先注册）：每一帧先忙等，页面写下的份额要等这一帧末尾才提交给合成器
  const tick = () => { const until = performance.now() + ms; while (performance.now() < until) {} requestAnimationFrame(tick); };
  requestAnimationFrame(tick);
}"""
LIVE_DIR = SHOTS / "live-crossfade"
LIVE_FREEZE_JS = r"""() => {
  // 两条片子冻住：play 不再生效，淡化期间两端的画面不变
  window.__nativePlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () {
    if (this.id === 'figureVideo' || this.classList.contains('stage__clip-video')) return Promise.resolve();
    return window.__nativePlay.call(this);
  };
}"""
LIVE_THAW_JS = r"""() => { HTMLMediaElement.prototype.play = window.__nativePlay; }"""
LIVE_CREATIONS_JS = r"""() => {
  // 状态层上每建一条淡化记一笔（谁、起点、终点、时刻）；完成层淡入建立的那一刻另记思考层的不透明度（错峰切换的起点画面要用）
  window.__creations = [];
  const nativeAnimate = Element.prototype.animate;
  Element.prototype.animate = function (keyframes, options) {
    const anim = nativeAnimate.call(this, keyframes, options);
    if (this.classList && this.classList.contains('stage__clip')) {
      const rec = { who: this.dataset.state, from: Number(keyframes[0].opacity),
        to: Number(keyframes[keyframes.length - 1].opacity), at: performance.now() };
      if (rec.who === 'done' && rec.to === 1) {
        const think = document.querySelector('.stage__clip[data-state=think]');
        rec.thinkNow = think.hidden ? -1 : Number(getComputedStyle(think).opacity);
      }
      window.__creations.push(rec);
    }
    return anim;
  };
}"""
LIVE_CLICK_JS = """(s) => { const t = performance.now(); document.querySelector(`.wb__state[data-state='${s}']`).click(); return t; }"""
# 同一个任务里连着切「完成 → 待机」：完成片还没出帧就被切走
LIVE_DOUBLE_JS = """() => { const t = performance.now(); window.stepStage.setState('done'); window.stepStage.setState('idle'); return t; }"""
# 思考层淡出途中（不透明度落到 0.6 以下的那一刻）切到完成：两条层的淡化起点错开
LIVE_STAGGER_JS = r"""() => new Promise((resolve) => {
  const layer = document.querySelector('.stage__clip[data-state=think]');
  window.__creations = [];
  const tIdle = performance.now();
  document.querySelector(".wb__state[data-state='idle']").click();
  const tick = () => {
    const opacity = layer.hidden ? -1 : Number(getComputedStyle(layer).opacity);
    if (opacity >= 0 && opacity <= 0.6) {
      document.querySelector(".wb__state[data-state='done']").click();
      resolve({ tIdle, tDone: performance.now(), opacity, missed: false });
      return;
    }
    if (opacity < 0.2) { resolve({ tIdle, missed: true, opacity }); return; }
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
})"""


def live_erode(mask, times=2):
    """往里收几个像素：两条片子在轮廓边缘都是半透明的，不收的话量到的是边缘而不是人物内部。"""
    m = mask.copy()
    for _ in range(times):
        n = m.copy()
        n[1:, :] &= m[:-1, :]
        n[:-1, :] &= m[1:, :]
        n[:, 1:] &= m[:, :-1]
        n[:, :-1] &= m[:, 1:]
        m = n
    return m


def live_fit(frame, start, end, mask):
    """一帧画面在「起点画面 → 终点画面」这条线段上的位置 a、到线段的均方根残差、画出来的份额之和偏离 1 多少。
    只在 mask（两条片子都不透明的人物内部）上算，RGB 三通道一起算。份额和按画面在起点画面方向上的投影估：
    投影 = 1 − a + a·ρ + 偏差（ρ 是终点画面和起点画面在 mask 上的亮度比），相加叠加、两边互补时偏差是 0。
    它量得出的是份额偏差里不落在「起点 → 终点」那条线上的部分：两张端点画面只差一个亮度时，份额偏差会并进连线位置 a 里、
    读成 0（那是淡化时刻的偏移，不是亮度走样）；一般的两张画面按 1 − 共线程度 衰减，由调用方的自检盯着共线程度。"""
    f, s, e = frame[mask], start[mask], end[mask]
    d = e - s
    a = float(((f - s) * d).sum() / max(float((d * d).sum()), 1e-9))
    residual = float(np.sqrt(((f - s - a * d) ** 2).mean()))
    ss = max(float((s * s).sum()), 1e-9)
    rho = float((e * s).sum() / ss)
    share = float((f * s).sum() / ss)
    return a, residual, share - 1 - a * (rho - 1)


def live_crossfade(browser, url, watch, report):
    """真实出帧里的交叉淡化（真素材、?startup=0、两条片子冻住、脚底闪光关掉）：待机 ↔ 思考的淡入淡出、
    思考 ↔ 完成的直接切换，中段每一帧都落在两张端点画面的连线上，画出来的份额之和是 1；主线程每帧忙等 22ms
    （一帧超过一个刷新周期）时照样，思考层淡出途中切到完成（两条层错开起淡、并进同一批）和同一个任务里连着切
    完成 → 待机 也照样。另有量具自检和四条反面对照（份额不配同步动画 / 错峰不并批 / 空层也建淡出，都是份额靠主线程
    逐帧写、主线程又来不及：场景造得出来；头一条另有逐帧读份额的判据照常通过）。"""
    watch.clear()
    panel_source = (ROOT / "panel.js").read_text(encoding="utf-8")
    no_pair_js = replace_required(panel_source, "    pairResident(clip, duration);\n", "", "份额不配同步动画")
    idle_meta = json.loads((ROOT / "assets" / "idle.json").read_text(encoding="utf-8"))
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    # 进「完成」「出错」时脚底闪一次光，盖在人物下摆上：它和交叉淡化无关，不关掉的话残差里混进它的亮度
    no_flash_css = (ROOT / "panel.css").read_text(encoding="utf-8") + "\n#stateFlash { display: none !important; }\n"

    def open(panel_js=None, busy_ms=0):
        context, page = pacing_page(browser, url, watch, css=no_flash_css, panel_js=panel_js, early=True)
        # 出帧是窗口内容区的大小，不是视口的大小（默认窗口比 1440×900 矮八十多像素，人物的下摆拍不到）：
        # 把窗口设成 视口宽 ×（视口高 + 窗口边框高），出帧才是整幅视口的 1:1，和页面坐标对得上
        probe = browser.new_context(no_viewport=True)
        chrome_h = probe.new_page().evaluate("() => outerHeight - innerHeight")
        probe.close()
        window = context.new_cdp_session(page)
        window.send("Browser.setWindowBounds", {"windowId": window.send("Browser.getWindowForTarget")["windowId"],
                                                "bounds": {"width": 1440, "height": 900 + chrome_h}})
        page.wait_for_timeout(300)
        page.evaluate(f"({RESIDENT_YIELD_INIT})()")
        page.evaluate(LIVE_FREEZE_JS)
        page.evaluate(LIVE_CREATIONS_JS)
        page.evaluate("() => document.querySelector('#figureVideo').pause()")
        if busy_ms:
            page.evaluate(LIVE_BUSY_JS, busy_ms)
        holder = {"frames": []}
        cdp = context.new_cdp_session(page)

        def on_frame(event):
            holder["frames"].append((float(event["metadata"]["timestamp"]), event["data"]))
            # 先应答再解码：合成器收到应答才发下一帧，在回调里解码会丢帧
            cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})

        cdp.on("Page.screencastFrame", on_frame)
        cdp.send("Page.startScreencast", {"format": "png", "maxWidth": 1440, "maxHeight": 900, "everyNthFrame": 1})
        return context, page, cdp, holder

    def grid_of(page):
        rect = page.evaluate("""() => { const r = document.querySelector('#figureVideo').getBoundingClientRect();
          return { l: r.left, t: r.top, r: r.right, b: r.bottom }; }""")
        return (int(round(rect["t"])), int(round(rect["l"])), int(round(rect["b"])), int(round(rect["r"])))

    def mask_resident(page, grid):
        """待机片此刻这一帧完全不透明的像素（素材里对应那一帧的透明度，铺到画面框上）。只取完全不透明的：
        差一两级透明的像素会透出身后的东西（进「完成」「出错」时脚底闪一下光、阶梯的脉冲），量的就不是交叉淡化。"""
        t = float(page.evaluate("() => document.querySelector('#figureVideo').currentTime"))
        index = min(idle_meta["frame"]["frames"] - 1, int(round(t * idle_meta["frame"]["fps"])))
        alpha = Image.fromarray(clip_frame_rgba("idle", index)[..., 3])
        y0, x0, y1, x1 = grid
        return np.asarray(alpha.resize((x1 - x0, y1 - y0), Image.BILINEAR)) >= 255

    def mask_clip(page, grid, name):
        """状态片此刻画布上不透明的像素（产品画布自己的透明通道），按它在屏上的位置落到同一个网格上。"""
        info = page.evaluate("""([name, sel]) => { const c = document.querySelector(`.stage__clip[data-state='${name}'] canvas`);
          const r = c.getBoundingClientRect(), f = document.querySelector(sel).getBoundingClientRect();
          return { png: c.toDataURL('image/png').split(',')[1], l: r.left - f.left, t: r.top - f.top, w: r.width, h: r.height }; }""",
                             [name, "#figureVideo"])
        alpha = Image.fromarray(np.asarray(Image.open(io.BytesIO(base64.b64decode(info["png"]))).convert("RGBA"))[..., 3])
        y0, x0, y1, x1 = grid
        full = np.zeros((y1 - y0, x1 - x0), np.uint8)
        left, top = max(0, int(round(info["l"]))), max(0, int(round(info["t"])))
        right = min(x1 - x0, left + max(1, int(round(info["w"]))))
        bottom = min(y1 - y0, top + max(1, int(round(info["h"]))))
        full[top:bottom, left:right] = np.asarray(alpha.resize((right - left, bottom - top), Image.BILINEAR))
        return full >= 255

    def shots_since(holder, origin, grid, marker=0):
        """合成器出帧里角色画面框的像素；时间换成相对 marker（performance.now() 时钟上的时刻）的毫秒。
        按时间戳排好序：CDP 送帧偶尔乱序（量到过 214ms 的那一帧排在 197ms 前面），判「单调」时会被误杀。"""
        y0, x0, y1, x1 = grid
        shots = []
        for ts, data in sorted(holder["frames"], key=lambda item: item[0]):
            im = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
            if im.size != (1440, 900):
                # 不缩放去凑：缩放过的画面和页面坐标对不上，掩码会落到背景上
                raise RuntimeError(f"出帧不是整幅视口的 1:1：{im.size[0]}×{im.size[1]}（窗口没设对？）")
            shots.append((ts * 1000 - (origin + marker), np.asarray(im)[y0:y1, x0:x1].astype(np.float32)))
        return shots

    def run_step(page, holder, origin, grid, state=None, action=None, lead=420, settle=950):
        """先收 lead 毫秒稳态帧，再点一个状态（或执行 action，它返回触发时刻），收 settle 毫秒。返回 (相对触发的毫秒, 像素)。"""
        holder["frames"].clear()
        page.wait_for_timeout(lead)
        marker = page.evaluate(action if action is not None else LIVE_CLICK_JS, state)
        page.wait_for_timeout(settle)
        return marker, shots_since(holder, origin, grid, marker)

    def analyse(shots, mask, tag, start=None, end=None, lo=-60, hi=650):
        """起点画面 = 窗口起点（lo，默认是点击前 60ms）之前的帧，终点画面 = 窗口终点（hi，默认点击后 650ms）之后的帧；
        两头之间的每一帧都去比——包括连线位置不到 0.05 和过了 0.95 的：层被撤掉一帧、人物暗一帧这类毛病就落在两头。
        窗口按点击算：状态片画出第一帧要是很晚（缓动走到 0.97 要 300ms，所以晚过约 340ms），窗口里最后一帧就到不了
        0.97，判的是「场景没造出来」，不会放过。start / end 可以由调用方给（错峰切换的起点画面是拼出来的）。"""
        pre = [f for t, f in shots if t < lo]
        post = [f for t, f in shots if t > hi]
        mask = live_erode(mask)
        if (start is None or end is None) and (len(pre) < 5 or len(post) < 5):
            return {"scene": False, "maskPixels": int(mask.sum()), "preFrames": len(pre), "postFrames": len(post),
                    "midFrames": 0, "coreFrames": 0, "maxResidual": None, "maxShareError": None, "frames": []}, None
        if start is None:
            start, end = np.mean(pre, axis=0), np.mean(post, axis=0)
        mid = [(t, f) for t, f in shots if lo <= t < hi]
        rows, fits = [], []
        for t, f in mid:
            a, residual, share = live_fit(f, start, end, mask)
            fits.append((f, a))
            rows.append({"ms": round(t), "a": round(a, 3), "residual": round(residual, 2), "share": round(share, 4)})
        core = [i for i, r in enumerate(rows) if 0.05 <= r["a"] <= 0.95]
        monotone = all(b["a"] >= a["a"] - 0.04 for a, b in zip(rows, rows[1:]))
        scene = (int(mask.sum()) >= 50000 and len(core) >= LIVE_FRAMES_MIN and monotone and bool(rows)
                 and min((r["a"] for r in rows[:3]), default=1.0) <= 0.3 and rows[-1]["a"] >= 0.97)
        # 判据按窗口里的每一帧算；core 只用来判「淡化中段采够了帧」
        worst_res = max((r["residual"] for r in rows), default=None)
        worst_share = max((abs(r["share"]) for r in rows), default=None)
        first_move = next((r["ms"] for r in rows if r["a"] > 0.05), None)
        if core:
            # 证据：起点、终点、份额偏差最大的那一帧，和它到连线的残差（×8）
            i = max(core, key=lambda k: abs(rows[k]["share"]))
            f, a = fits[i]
            Image.fromarray(start.astype(np.uint8)).save(LIVE_DIR / f"{tag}-1-start.png")
            Image.fromarray(end.astype(np.uint8)).save(LIVE_DIR / f"{tag}-2-end.png")
            Image.fromarray(f.astype(np.uint8)).save(LIVE_DIR / f"{tag}-3-worst.png")
            gap = np.abs(f - (start + a * (end - start))) * 8
            Image.fromarray(np.minimum(gap * mask[..., None], 255).astype(np.uint8)).save(LIVE_DIR / f"{tag}-4-gap-x8.png")
        return {"scene": scene, "maskPixels": int(mask.sum()), "preFrames": len(pre), "postFrames": len(post),
                "midFrames": len(rows), "coreFrames": len(core), "monotone": monotone, "firstMoveMs": first_move,
                "maxResidual": None if worst_res is None else round(worst_res, 2),
                "maxShareError": None if worst_share is None else round(worst_share, 4), "frames": rows}, (start, end, mask)

    def live_ok(result):
        return bool(result["scene"] and result["maxResidual"] is not None
                    and result["maxResidual"] <= LIVE_RESIDUAL_MAX and result["maxShareError"] <= LIVE_SHARE_TOL)

    def broken(result):
        return bool(result["maxResidual"] is not None
                    and (result["maxResidual"] > LIVE_RESIDUAL_MAX or result["maxShareError"] > LIVE_SHARE_TOL))

    def control_scene(result):
        """反面对照的「场景造出来了」：帧采够了、两头都到了。不要求连线位置单调——份额停在上一帧的页面上，
        按画面反推的连线位置本来就会抖（产品的行才要求单调）。"""
        rows = result["frames"]
        return bool(result["maskPixels"] >= 50000 and result["coreFrames"] >= LIVE_FRAMES_MIN and rows
                    and rows[-1]["a"] >= 0.97 and min((r["a"] for r in rows[:3]), default=1.0) <= 0.3)

    steps = (("待机 → 思考（淡入）", "think"), ("思考 → 待机（淡出）", "idle"), ("待机 → 思考（第二次淡入）", "think"),
             ("思考 → 完成（直接切换）", "done"), ("完成 → 思考（直接切换）", "think"), ("思考 → 待机（第二次淡出）", "idle"))

    def mask_of(page, grid, which):
        return mask_resident(page, grid) if which == "resident" else mask_clip(page, grid, which)

    def sequence(page, holder, origin, grid, plan, prefix=""):
        """按顺序点过去。返回 ({标签: 读数}, 第一段的起点画面、终点画面和掩码)。"""
        out, current, first = {}, "resident", None
        for item in plan:
            label, state = item[0], item[1]
            action = item[2] if len(item) > 2 else None  # 不点按钮、改在页面里执行的一段动作（它返回触发时刻）
            assert label not in out, f"标签重复，后一段会盖掉前一段的读数：{label}"
            before = mask_of(page, grid, current)
            _, shots = run_step(page, holder, origin, grid, state, action)
            after = mask_of(page, grid, "resident" if state == "idle" else state)
            out[label], ref = analyse(shots, before & after, prefix + label.split("（")[0].replace(" → ", "-"))
            current = "resident" if state == "idle" else state
            if first is None:
                first = ref
        return out, first

    double_label = "思考 → 完成 → 待机（同一任务里连切）"
    think_stable_js = """() => { const v = document.querySelector('#figureVideo'), layer = document.querySelector('.stage__clip[data-state=think]');
      return Number(getComputedStyle(layer).opacity) >= .999 && v.getAnimations().length === 0; }"""

    def staggered(page, holder, origin, grid, prefix=""):
        """思考层淡出途中（不透明度落到 0.6 以下那一刻）切到完成。产品在完成层画出第一帧时把思考层的淡出并进同一批重起：
        从那一刻起，每一帧都该落在「起步那一刻的画面 → 完成画面」的连线上。只比三张画面都不透明的人物内部。
        起步画面 = (1 − a0)·待机 + a0·思考，a0 是重起那一刻思考层的不透明度（动画记录里读）；它不当连续性的标准——
        重起之前最后一帧、重起之后第一帧各自在旧的连线（思考 → 待机）上的位置都从画面量，两者相差不超过一帧的进度才算没有跳
        （产品要是把思考层从 0 重起，第一帧就成了纯待机，位置差出半个画面，拦得住）。
        重起是主线程提交给合成器的：提交到之前最多两帧画面还在旧的连线上继续走——它们要落在旧连线上、位置只往前走、不越过重起点太多。"""
        holder["frames"].clear()
        page.wait_for_timeout(500)
        idle_pic = np.mean([f for _, f in shots_since(holder, origin, grid)], axis=0)
        mask_idle = mask_resident(page, grid)
        info = {"missed": True}
        for attempt in range(3):  # 没等到落进窗口（长帧把 0.2～0.6 跳过去了）就重来；断言不过不重来
            page.evaluate(LIVE_CLICK_JS, "think")
            page.wait_for_function(think_stable_js, timeout=8000, polling="raf")
            holder["frames"].clear()
            page.wait_for_timeout(500)
            think_pic = np.mean([f for _, f in shots_since(holder, origin, grid)], axis=0)
            mask_think = mask_clip(page, grid, "think")
            holder["frames"].clear()
            info = page.evaluate(LIVE_STAGGER_JS)
            if not info["missed"]:
                break
            page.wait_for_function("() => document.querySelector('.stage__clip[data-state=think]').hidden",
                                   timeout=4000, polling="raf")
        page.wait_for_timeout(950)
        creations = page.evaluate("() => window.__creations")
        restart = next((c for c in reversed(creations) if c["who"] == "done" and c["to"] == 1), None)
        made = (not info["missed"]) and restart is not None and restart.get("thinkNow", -1) >= 0
        if not made:
            return {"result": {"scene": False}, "made": False, "missed": bool(info["missed"]), "switch": info,
                    "attempts": attempt + 1, "creations": creations}
        shots = shots_since(holder, origin, grid, restart["at"])
        done_shots = [f for t, f in shots if t > 500]
        if len(done_shots) < 5:
            return {"result": {"scene": False}, "made": False, "missed": False, "switch": info, "creations": creations,
                    "postFrames": len(done_shots)}
        done_pic = np.mean(done_shots, axis=0)
        mask_done = mask_clip(page, grid, "done")
        a0 = restart["thinkNow"]
        mask = mask_idle & mask_think & mask_done
        start0 = (1 - a0) * idle_pic + a0 * think_pic
        window = [(t, f) for t, f in shots if 0 <= t < 420]
        made = made and len(window) >= 15
        fits_new = [live_fit(f, start0, done_pic, mask) for _, f in window]
        fits_old = [live_fit(f, think_pic, idle_pic, mask) for _, f in window]   # 旧线：思考 → 待机
        # 定「从哪一帧算起」只认末尾连着落在新连线上的一段，中间离开连线的帧照样判
        on_new = [r <= LIVE_RESIDUAL_MAX and abs(sh) <= LIVE_SHARE_TOL for _, r, sh in fits_new]
        k0 = len(window)
        while k0 > 0 and on_new[k0 - 1]:
            k0 -= 1
        # 重起之前最后一帧在旧连线上的位置（0 是思考、1 是待机）
        earlier = [(t, f) for t, f in shots if -80 <= t < 0]
        x_before = live_fit(earlier[-1][1], think_pic, idle_pic, mask)[0] if earlier else None
        xs = [fits_old[i][0] for i in range(k0)]
        x_first = fits_old[k0][0] if k0 < len(window) else None
        step = None if x_before is None or x_first is None else abs(x_first - x_before)
        slack = LIVE_RESTART_STEP / 5
        pre_ok = (bool(window) and k0 < len(window) and k0 <= 2 and window[k0][0] <= 60
                  and all(fits_old[i][1] <= LIVE_RESIDUAL_MAX for i in range(k0))
                  and all(b >= a - slack for a, b in zip(xs, xs[1:]))
                  and all(x_before is None or x >= x_before - slack for x in xs)
                  and all(x_first is None or x <= x_first + LIVE_RESTART_STEP for x in xs)
                  and step is not None and step <= LIVE_RESTART_STEP)
        base = window[k0][0] if pre_ok else 0.0
        result, _ = analyse([(t - base, f) for t, f in window[k0:]] if pre_ok else window, mask, prefix + "错峰",
                            start=start0, end=done_pic, lo=0, hi=420 - base)
        if not pre_ok:
            result["scene"] = False
        return {"result": result, "made": made, "missed": False, "a0": a0, "switch": info, "attempts": attempt + 1,
                "preCommitFrames": k0, "preCommitOk": pre_ok, "preCommitPositions": xs,
                "preCommitOldLineMaxResidual": max((fits_old[i][1] for i in range(k0)), default=None),
                "restartStep": None if step is None else round(step, 4), "positionBefore": x_before, "positionAfter": x_first,
                "applyLagMs": base, "restartLagMs": round(restart["at"] - info["tDone"], 1), "creations": len(creations)}

    fade_in_label, fade_out_label = steps[0][0], steps[1][0]
    reference = None

    def fresh(panel_js=None, busy_ms=0):
        context, page, cdp, holder = open(panel_js, busy_ms)
        grid = grid_of(page)
        return context, page, cdp, holder, grid, page.evaluate("() => performance.timeOrigin")

    # 主线程不忙：六种切换
    context, page, cdp, holder, grid, origin = fresh()
    try:
        results, reference = sequence(page, holder, origin, grid, steps)
        for label, _ in steps:
            result = results[label]
            report.add(f"真实出帧：{label}——不暂停任何动画，按合成器出帧抓屏，淡化中每一帧都落在两张端点画面的连线上"
                       f"（人物内部残差 ≤ {LIVE_RESIDUAL_MAX:g} 级），画出来的份额之和偏离 1 不超过 {LIVE_SHARE_TOL:g}"
                       "（沿起点画面方向估）",
                       live_ok(result), **result)
        report.add("真实出帧：全程控制台 0 报错", not watch.all, errors=list(watch.all))
    finally:
        cdp.send("Page.stopScreencast")
        context.close(); watch.clear()

    # 量具自检：拿第一段的起点和终点画面，人为合成「干净的混合」「份额多 0.06」「份额少 0.06」三帧，用同一个拟合去量
    if reference is not None:
        start, end, mask = reference
        clean, over, under = (live_fit(0.5 * start + 0.5 * end + bias * start, start, end, mask) for bias in (0, 0.06, -0.06))
        selfcheck = {"cleanResidual": round(clean[1], 2), "cleanShare": round(clean[2], 4),
                     "overResidual": round(over[1], 2), "overShare": round(over[2], 4),
                     "underResidual": round(under[1], 2), "underShare": round(under[2], 4), "maskPixels": int(mask.sum())}
        # 份额偏差是沿起点画面方向估的：两张端点画面要是只差一个亮度（几乎在同一条线上），份额多了多少会并进连线位置里、
        # 量不出来。记下两者的共线程度，太共线这套量法就不作数
        s, e = start[mask], end[mask]
        d = e - s
        collinear = float((s * d).sum() ** 2 / max(float((s * s).sum()) * float((d * d).sum()), 1e-9))
        selfcheck["collinearity"] = round(collinear, 4)
        report.add("量具自检：两张端点画面对半混合时残差 ≤ 0.5、份额偏差 ≤ 0.01；份额人为多 / 少 0.06 时残差 ≥ 3、"
                   "份额偏差读出 ±0.05 以上——这套量法量得出 6% 的份额差；两张端点画面不共线（共线程度 ≤ 0.25，"
                   "再高的话份额偏差会被并进连线位置里）",
                   selfcheck["cleanResidual"] <= 0.5 and abs(selfcheck["cleanShare"]) <= 0.01
                   and selfcheck["overResidual"] >= 3 and selfcheck["overShare"] >= 0.05
                   and selfcheck["underResidual"] >= 3 and selfcheck["underShare"] <= -0.05 and collinear <= 0.25, **selfcheck)

    # 主线程来不及：每帧开头忙等 22ms，一帧超过一个刷新周期。份额跟着同一条时间线上的动画走，不靠主线程每一帧来得及
    context, page, cdp, holder, grid, origin = fresh(busy_ms=LIVE_BUSY_MS)
    try:
        loaded, _ = sequence(page, holder, origin, grid, steps[:2], prefix="busy-")
        report.add(f"真实出帧：主线程每帧开头忙等 {LIVE_BUSY_MS}ms（一帧超过一个刷新周期）时，待机 → 思考、思考 → 待机"
                   f"照样每一帧都落在连线上（残差 ≤ {LIVE_RESIDUAL_MAX:g} 级），份额之和偏离 1 不超过 {LIVE_SHARE_TOL:g}",
                   all(live_ok(r) for r in loaded.values()), busyMs=LIVE_BUSY_MS,
                   fadeIn=loaded[fade_in_label], fadeOut=loaded[fade_out_label])
        # 错峰：思考层淡出途中切到完成。两条层的淡化起点不同，产品把它们并进同一批重起，份额仍是一条同步动画
        stag = staggered(page, holder, origin, grid, "busy-")
        report.add(f"真实出帧：主线程每帧开头忙等 {LIVE_BUSY_MS}ms 时，思考层淡出途中切到完成（两条层错开起淡、并进同一批重起），"
                   f"重起那一刻起每一帧都落在「起步画面 → 完成画面」的连线上（残差 ≤ {LIVE_RESIDUAL_MAX:g} 级），"
                   f"份额之和偏离 1 不超过 {LIVE_SHARE_TOL:g}",
                   live_ok(stag["result"]) and not stag["missed"], **stag)
        page.evaluate("() => window.stepStage.setState('idle')")
        page.wait_for_function("() => document.querySelector('.stage__clip[data-state=done]').hidden", timeout=4000, polling="raf")
        again, _ = sequence(page, holder, origin, grid, [("待机 → 思考（忙时的第三次淡入）", "think"),
                                                         (double_label, "idle", LIVE_DOUBLE_JS)], prefix="busy-")
        report.add(f"真实出帧：主线程每帧开头忙等 {LIVE_BUSY_MS}ms 时，同一个任务里连着切 完成 → 待机（完成片还没出帧就被切走），"
                   f"思考层的淡出照样每一帧都落在连线上（残差 ≤ {LIVE_RESIDUAL_MAX:g} 级），份额之和偏离 1 不超过 {LIVE_SHARE_TOL:g}",
                   live_ok(again[double_label]), busyMs=LIVE_BUSY_MS, fadeOut=again[double_label])
    finally:
        cdp.send("Page.stopScreencast")
        context.close(); watch.clear()

    # 反面对照：份额靠主线程逐帧写，主线程又来不及。真实出帧里人物亮一截 / 暗一截；逐帧读份额读的是主线程的值，照样互补。
    # 同一个页面不忙时也量一段，只记录、不断言：主线程来得及的那一帧逐帧写是准的，来不来得及随机器当下的时序变
    # （量过 20 段：15 段精确，5 段整段晚一帧）——「不忙就准」当不了判据，能确定造出来的是主线程每一帧都来不及
    context, page, cdp, holder, grid, origin = fresh(no_pair_js)
    try:
        calm, _ = sequence(page, holder, origin, grid, steps[:2], prefix="calm-")
        page.evaluate(LIVE_BUSY_JS, LIVE_BUSY_MS)
        live, _ = sequence(page, holder, origin, grid, steps[:2], prefix="control-")
        scene = all(control_scene(r) for r in live.values())
        bad = all(broken(r) for r in live.values())
        report.add(f"反面对照：份额靠主线程逐帧写、主线程又来不及（每帧忙等 {LIVE_BUSY_MS}ms）时，真实出帧里人物内部离开连线的场景造出来了"
                   "（同一页面不忙时的读数只记录：主线程来得及就准、来不及就偏）",
                   scene and bad, busyMs=LIVE_BUSY_MS, fadeIn=live[fade_in_label], fadeOut=live[fade_out_label],
                   calmFadeIn=calm[fade_in_label], calmFadeOut=calm[fade_out_label])
        cdp.send("Page.stopScreencast")
        # 逐帧读份额那两条要的是自然播放的页面（终态要求待机片在播）：先把 play 放开、让待机片接着播；主线程照样忙
        page.evaluate(LIVE_THAW_JS)
        page.evaluate("() => document.querySelector('#figureVideo').play()")
        page.wait_for_timeout(400)
        caps = yield_capture(page, [["end", False]], "think")
        fade_in = yield_fadein_analysis(caps["end"]["samples"], yield_terminal(page, "think"), caps["end"].get("firstInk"))
        caps = yield_capture(page, [["end", False]], "idle")
        fade_out = yield_fadeout_analysis(caps["end"]["samples"])
        report.add("反面对照：只有真实出帧的判据拦得住「主线程来不及时份额停在上一帧」——同一个页面上逐帧读份额的淡入、淡出两条照样通过",
                   scene and bad and fade_in["passed"] and fade_out["passed"],
                   liveOk=scene and not bad, fadeInPassed=fade_in["passed"], fadeOutPassed=fade_out["passed"],
                   fadeIn=fade_in, fadeOut=fade_out)
    finally:
        context.close(); watch.clear()

    # 反面对照：淡入时不把还在淡出的层并进同一批（两条层各淡各的，份额退回逐帧写），主线程又来不及。
    variants = review42_variants(panel_source)
    context, page, cdp, holder, grid, origin = fresh(variants["淡入时不并批"], busy_ms=LIVE_BUSY_MS)
    try:
        stag = staggered(page, holder, origin, grid, "control-stagger-")
        report.add(f"反面对照：错峰的两条层各淡各的、份额靠主线程逐帧写，主线程又来不及（每帧忙等 {LIVE_BUSY_MS}ms）时，"
                   "重起之后的出帧离开连线的场景造出来了",
                   stag["made"] and control_scene(stag["result"]) and broken(stag["result"]), **stag)
    finally:
        cdp.send("Page.stopScreencast")
        context.close(); watch.clear()

    # 反面对照：空层上也建一条淡出，把思考层刚配好的份额动画挤掉；主线程又来不及。
    context, page, cdp, holder, grid, origin = fresh(variants["空层也建淡出"], busy_ms=LIVE_BUSY_MS)
    try:
        page.evaluate(LIVE_CLICK_JS, "think")
        page.wait_for_function(think_stable_js, timeout=8000, polling="raf")
        loaded, _ = sequence(page, holder, origin, grid, [(double_label, "idle", LIVE_DOUBLE_JS)], prefix="control-double-")
        result = loaded[double_label]
        report.add("反面对照：同一个任务里连着切 完成 → 待机，空层的淡出把份额动画挤掉、份额靠主线程逐帧写，主线程又来不及时，"
                   f"出帧离开连线的场景造出来了", control_scene(result) and broken(result), busyMs=LIVE_BUSY_MS, fadeOut=result)
    finally:
        cdp.send("Page.stopScreencast")
        context.close(); watch.clear()


def audio(browser, url, watch, report):
    """正式配音：真实 Audio 的预加载/跨源/播放结局、状态触发、开机时机与全部停声入口。
    无关检查组由 Watcher 把 play 换成空 Promise；本组显式 real_audio=True，默认整套也会调用同一段。"""
    watch.clear()

    # file://：三条音频都从 panel/ 旁边的 audio/ 读，且不能设置 crossOrigin。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page(), real_audio=True)
    page.add_init_script(f"({AUDIO_RECORDER})()")
    try:
        page.goto(FILE_URL + "?startup=0", wait_until="load")
        page.wait_for_function("() => window.stepVoice && window.__audioInstances.length === 3", timeout=10000)
        info = page.evaluate(AUDIO_SNAPSHOT)
        srcs = [a["src"].split("?", 1)[0] for a in info["audios"]]
        file_ok = (len(srcs) == 3
                   and all(any(src.endswith("/audio/" + name + ".wav") for src in srcs)
                           for name in ("startup", "done", "error"))
                   and all(a["crossOrigin"] is None and a["preload"] == "auto" for a in info["audios"]))
        report.add("配音：file:// 下缓存 startup/done/error 三条 Audio，preload=auto 且不设置 crossOrigin",
                   file_ok, audios=info["audios"])
    finally:
        context.close()
        watch.clear()

    # http(s)：真实播放与状态机触发。先点一次待机按钮，给本页一个真实的用户激活。
    context, page = state_page(browser, url, watch, real_audio=True)
    try:
        page.wait_for_function("() => window.stepVoice && window.__audioInstances.length === 3", timeout=10000)
        page.click(".wb__state[data-state='idle']")
        readonly = page.evaluate("""() => ['current', 'lastPlayed', 'lastResult'].every((name) => {
          const d = Object.getOwnPropertyDescriptor(window.stepVoice, name);
          return Boolean(d && typeof d.get === 'function' && !d.set);
        })""")
        initial = page.evaluate(AUDIO_SNAPSHOT)
        http_ok = (readonly and len(initial["audios"]) == 3
                   and all(a["crossOrigin"] == "anonymous" and a["preload"] == "auto" for a in initial["audios"]))
        report.add("配音：http(s) 下三条 Audio 预加载并设 anonymous；current/lastPlayed/lastResult 是只读 getter",
                   http_ok, readonly=readonly, audios=initial["audios"])

        page.evaluate("window.stepStage.setState('done')")
        done = page.evaluate(AUDIO_SNAPSHOT)
        done_audio = next(a for a in done["audios"] if a["src"].endswith("/done.wav"))
        report.add("配音：done 状态真正被接受时立即播放，state/current/lastPlayed 同步",
                   done["state"] == "done" and done["current"] == "done" and done["lastPlayed"] == "done"
                   and done["lastResult"] == "playing" and not done_audio["paused"], state=done)
        page.wait_for_function("() => window.stepVoice.lastResult === 'ended'", timeout=5000, polling="raf")
        ended = page.evaluate(AUDIO_SNAPSHOT)
        report.add("配音：音频自然播完记录 ended 并清空 current，不抛出未处理拒绝",
                   ended["current"] is None and ended["lastPlayed"] == "done" and not ended["unhandled"], state=ended)
        page.evaluate("window.stepStartup.finalState()")
        after_ended_final = page.evaluate(AUDIO_SNAPSHOT)
        report.add("配音：没有当前音时 finalState 不把 ended 覆盖成 stopped",
                   after_ended_final["current"] is None and after_ended_final["lastResult"] == "ended",
                   state=after_ended_final)

        page.evaluate("window.stepStage.setState('error')")
        error = page.evaluate(AUDIO_SNAPSHOT)
        page.evaluate("window.stepStage.setState('think')")
        think = page.evaluate(AUDIO_SNAPSHOT)
        report.add("配音：error 触发；切到 think 时停掉 error 旧音，think 自己不发声",
                   error["state"] == "error" and error["current"] == "error" and error["lastPlayed"] == "error"
                   and think["state"] == "think" and think["current"] is None and think["lastResult"] == "stopped",
                   error=error, think=think)

        page.evaluate("window.stepStage.setState('error')")
        page.evaluate("window.stepStage.setState('idle')")
        idle = page.evaluate(AUDIO_SNAPSHOT)
        report.add("配音：切到 idle 时停掉 error 旧音，idle 自己不发声",
                   idle["state"] == "idle" and idle["current"] is None and idle["lastResult"] == "stopped", state=idle)

        page.evaluate("""() => {
          window.stepStage.setState('done');
          window.stepStage.setState('error');
        }""")
        rapid = page.evaluate(AUDIO_SNAPSHOT)
        rapid_done = next(a for a in rapid["audios"] if a["src"].endswith("/done.wav"))
        report.add("配音：done → error 快速切换时旧音先停，只保留新音",
                   rapid["state"] == "error" and rapid["current"] == "error" and rapid_done["paused"], state=rapid)

        # 自动播放被拒：状态仍然接受，Promise 被控制器接住，没有 unhandledrejection。
        page.evaluate("window.stepStage.setState('idle')")
        page.evaluate("""() => {
          window.__unhandledRejections = [];
          const original = HTMLMediaElement.prototype.play;
          window.__restoreAudioPlay = () => { HTMLMediaElement.prototype.play = original; };
          HTMLMediaElement.prototype.play = function (...args) {
            if (/\\.wav(?:\\?|$)/.test(this.src)) {
              return Promise.reject(new DOMException('blocked by audio test', 'NotAllowedError'));
            }
            return original.apply(this, args);
          };
        }""")
        page.evaluate("window.stepStage.setState('done')")
        page.wait_for_function("() => window.stepVoice.lastResult === 'blocked'", timeout=3000, polling="raf")
        blocked = page.evaluate(AUDIO_SNAPSHOT)
        report.add("配音：play 被 NotAllowedError 拒绝时记录 blocked，状态仍正常且无未处理拒绝",
                   blocked["state"] == "done" and blocked["current"] is None and blocked["lastPlayed"] == "done"
                   and not blocked["unhandled"], state=blocked)
        page.evaluate("window.__restoreAudioPlay()")
        page.evaluate("window.stepStage.setState('idle')")

        page.evaluate("window.stepVoice.play('error')")
        page.evaluate("window.stepStartup.finalState()")
        after_final = page.evaluate(AUDIO_SNAPSHOT)
        page.evaluate("window.stepVoice.play('done')")
        page.evaluate("window.stepStartup.start()")
        after_start = page.evaluate(AUDIO_SNAPSHOT)
        page.evaluate("window.stepStartup.finalState()")
        page.evaluate("window.stepVoice.play('error')")
        page.evaluate("window.stepStage.dispose()")
        after_dispose = page.evaluate(AUDIO_SNAPSHOT)
        stopped = [after_final, after_start, after_dispose]
        report.add("配音：finalState、重播 start、stepStage.dispose 都停声并记录 stopped",
                   all(s["current"] is None and s["lastResult"] == "stopped" for s in stopped)
                   and all(a["paused"] for a in after_dispose["audios"]),
                   finalState=after_final, start=after_start, dispose=after_dispose)
    finally:
        context.close()
        watch.clear()

    # 状态片缺失不能让配音尝试跟着消失。
    context, page = state_page(browser, url, watch, block=("done",), real_audio=True)
    try:
        page.wait_for_function("() => window.stepVoice && window.__audioInstances.length === 3", timeout=10000)
        page.click(".wb__state[data-state='idle']")
        page.evaluate("""() => {
          window.__missingClipPlay = null;
          const play = window.stepVoice.play.bind(window.stepVoice);
          window.stepVoice.play = (name) => { window.__missingClipPlay = name; return play(name); };
          window.stepStage.setState('done');
        }""")
        missing = page.evaluate(AUDIO_SNAPSHOT)
        attempted = page.evaluate("window.__missingClipPlay")
        report.add("配音：done 状态片缺失时仍尝试配音，状态层照常进入 done",
                   attempted == "done" and missing["state"] == "done" and missing["lastPlayed"] == "done",
                   attempted=attempted, state=missing)
    finally:
        context.close()
        watch.clear()

    # 开机配音：等到欢迎语真正起手，不按页面加载或某个早先点击猜时间。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page(), real_audio=True)
    page.add_init_script(f"({AUDIO_RECORDER})()")
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => window.stepStartup && window.stepStartup.startedAt && window.stepVoice", timeout=10000)
        page.evaluate("""() => {
          window.__voiceCalls = [];
          const voice = window.stepVoice;
          const play = voice.play.bind(voice);
          voice.play = (name) => {
            const at = performance.now() - window.stepStartup.startedAt;
            const result = play(name);
            window.__voiceCalls.push({ name, at, welcomeAt: window.stepStartup.welcomeAt });
            return result;
          };
        }""")
        page.mouse.click(5, 5)
        page.wait_for_function("() => window.__voiceCalls.some((c) => c.name === 'startup')",
                               timeout=15000, polling="raf")
        call = page.evaluate("() => window.__voiceCalls.find((c) => c.name === 'startup')")
        started = page.evaluate(AUDIO_SNAPSHOT)
        report.add("配音：startup 在欢迎语实际起手时刻触发（与 welcomeAt 同源，容差 250ms）",
                   abs(call["at"] - call["welcomeAt"]) <= 250 and started["lastResult"] in ("playing", "blocked"),
                   call=call, state=started)
        page.evaluate("window.stepStartup.finalState()")
        stopped = page.evaluate(AUDIO_SNAPSHOT)
        startup_audio = next(a for a in stopped["audios"] if a["src"].endswith("/startup.wav"))
        report.add("配音：开机配音触发后 finalState 停声",
                   stopped["current"] is None and stopped["lastResult"] == "stopped" and startup_audio["paused"],
                   state=stopped)
    finally:
        context.close()
        watch.clear()


def main():
    args = sys.argv[1:]
    url = next((a for a in args if not a.startswith("--")), DEFAULT_URL)
    report = Report()
    watch = Watcher()
    crashed = False
    # 反面对照的补丁目标先对一遍源码（纯静态）：有失效的就不用起浏览器了
    misses = unhit_patch_targets()
    if misses:
        print("反面对照的补丁目标没有按预期次数命中源码：\n  " + "\n  ".join(misses), file=sys.stderr)
        sys.exit(1)
    # 这个检查自己也要能失败：给它一段带悬空引用的源码，必须正好报出那一个（lambda 的参数和 __file__ 不算）
    probe = undefined_names("print(POST_KEYS)\nf = lambda cell: cell + 1\nprint(__file__)\n"
                            "def g():\n    global FOO\n    print(FOO)\n")
    if probe != [("FOO", 6), ("POST_KEYS", 1)]:
        print(f"静态预检自己不对：拿带悬空引用的样例试，应该正好报出 FOO 和 POST_KEYS，实际 {probe}", file=sys.stderr)
        sys.exit(1)
    dangling = undefined_names((ROOT / "verify.py").read_text(encoding="utf-8"))
    if dangling:
        print("verify.py 里有引用了但整个文件里没有定义的名字（多半是搬动代码时删掉了一行）：\n  "
              + "\n  ".join(f"{name}（第一处引用在第 {ln} 行）" for name, ln in dangling), file=sys.stderr)
        sys.exit(1)
    probe = fields_with_ok('a_fields = ("rest", "ok")\nb = ("ok",)\nc_fields = ["ok", "rest"]\n')
    if probe != [("a_fields", 1), ("c_fields", 3)]:
        print(f"静态预检自己不对：拿字段表里带 ok 的样例试，应该正好报出 a_fields 和 c_fields，实际 {probe}", file=sys.stderr)
        sys.exit(1)
    collide = fields_with_ok((ROOT / "verify.py").read_text(encoding="utf-8"))
    if collide:
        print("verify.py 里的字段表含 \"ok\"（report.add 的第二个参数就叫 ok，展开会撞名、整组崩在那一行）：\n  "
              + "\n  ".join(f"{name}（第 {ln} 行）" for name, ln in collide), file=sys.stderr)
        sys.exit(1)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = watch.watch(browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2))
        try:
            if "--late" in args:
                page.close()
                late_play_controls(browser, url, watch, report)
            elif "--audio" in args:
                page.close()
                audio(browser, url, watch, report)
            elif "--startup" in args:
                mask_profile(browser, url, report, "startup")
                startup(page, url, watch, report)
                page.close()
                startup_motion_extras(browser, url, watch, report)
                startup_mark(browser, url, watch, report)
                startup_combinations(browser, url, watch, report)
                late_play_controls(browser, url, watch, report)
                startup_negative_controls(browser, url, watch, report)
            else:
                mask_profile(browser, url, report, "startup")
                mask_profile(browser, FILE_URL, report, "file")
                asset_watermark(report)
                layout(page, url, watch, report)
                startup(page, url, watch, report)
                page.close()
                startup_mark(browser, url, watch, report)
                startup_motion_extras(browser, url, watch, report)
                extras(browser, url, watch, report)
                startup_combinations(browser, url, watch, report)
                late_play_controls(browser, url, watch, report)
                startup_negative_controls(browser, url, watch, report)
                states(browser, url, watch, report)
                audio(browser, url, watch, report)
                state_clip_pacing(browser, url, watch, report)
                resident_yield(browser, url, watch, report)
                live_crossfade(browser, url, watch, report)
        except Exception:
            # 脚本自己出错也要把已经跑完的结果打出来，再以非零状态退出
            crashed = True
            traceback.print_exc()
        browser.close()

    for row in report.rows:
        print(json.dumps(row, ensure_ascii=False))
    failed = report.failed
    print(f"\n{len(report.rows) - len(failed)}/{len(report.rows)} 项通过")
    if failed:
        print("未通过：", "；".join(row["check"] for row in failed))
    if failed or crashed:
        sys.exit(1)


if __name__ == "__main__":
    main()
