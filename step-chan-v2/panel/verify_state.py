"""状态层：状态机、让位份额、首帧守卫、直接切换与像素交叉淡化。"""
from __future__ import annotations

import base64
import io

import numpy as np
from PIL import Image
from playwright.sync_api import TimeoutError as PWTimeout

from verify_core import (
    SETTLED_INIT, SHOTS, Report, Watcher, live_erode, replace_required, route_patches,
    screenshot, source, two_frames, wait_stage,
)

STANDIN_CLIP = SHOTS.parent / "assets" / "idle-v1.webm"
RESIDENT_OPACITY_TOL = .015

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


def fulfill_range(route, data):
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
        "Content-Type": "video/webm", "Content-Length": str(len(body)),
        "Content-Range": f"bytes {start}-{end}/{len(data)}", "Accept-Ranges": "bytes",
    })


def state_page(browser, url, watch: Watcher, *, patches=None, block=(), block_idle=False, reduced=False):
    context = browser.new_context(viewport={"width": 1440, "height": 900},
                                  reduced_motion="reduce" if reduced else "no-preference")
    page = watch.watch(context.new_page())
    page.add_init_script(f"({SETTLED_INIT})()")
    page.add_init_script(STATE_META_INIT)
    route_patches(page, patches)
    for name in ("think", "done", "error"):
        page.route(f"**/assets/{name}.meta.js", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=""))
    clip_bytes = STANDIN_CLIP.read_bytes()
    for name in ("think", "done", "error"):
        if name in block:
            page.route(f"**/assets/{name}.webm", lambda route: route.abort())
        else:
            def handler(route, request, data=clip_bytes):
                fulfill_range(route, data)
            page.route(f"**/assets/{name}.webm", handler)
    if block_idle:
        page.route("**/assets/idle.webm", lambda route: route.abort())
    page.goto(url, wait_until="load")
    wait_stage(page)
    return context, page


def wait_clip(page, name, timeout=6000):
    page.wait_for_function("""(name) => {
      const el = document.querySelector(`.stage__clip[data-state="${name}"]`);
      const v = el && el.querySelector('video');
      return el && !el.hidden && Number(getComputedStyle(el).opacity) >= .99
        && v && !v.paused && v.readyState >= 2;
    }""", arg=name, timeout=timeout, polling="raf")


def wait_hidden(page, name, timeout=5000):
    page.wait_for_function("(name) => { const el = document.querySelector(`.stage__clip[data-state='${name}']`); return !el || el.hidden; }",
                           arg=name, timeout=timeout, polling="raf")


RESIDENT_YIELD_INIT = r"""() => {
  window.__yieldSamplers = {};
  window.__startYieldSampler = (name, naive, ms) => {
    const scratch = document.createElement('canvas'); scratch.width = 24; scratch.height = 36;
    const ctx = scratch.getContext('2d', { willReadFrequently: true });
    const channel = new MessageChannel();
    const rec = { name, naive, samples: [], running: true, clickAt: null, startedAt: performance.now() };
    const sample = (ts, sync = false) => {
      const layers = {};
      for (const el of document.querySelectorAll('.stage__clip')) {
        const canvas = el.querySelector('canvas'); let inkPixels = 0;
        if (canvas) {
          ctx.clearRect(0, 0, 24, 36); ctx.drawImage(canvas, 0, 0, 24, 36);
          const data = ctx.getImageData(0, 0, 24, 36).data;
          for (let i = 3; i < data.length; i += 4) if (data[i] > 0) inkPixels++;
        }
        layers[el.dataset.state] = { opacity: el.hidden ? -1 : Number(getComputedStyle(el).opacity),
          ink: inkPixels > 0, inkPixels };
      }
      const video = document.querySelector('#figureVideo'), still = document.querySelector('#figure img');
      rec.samples.push({ ts, sync, layers, video: Number(getComputedStyle(video).opacity),
        still: Number(getComputedStyle(still).opacity), videoHidden: video.hidden,
        stillHidden: still.hidden, videoPaused: video.paused });
    };
    const tick = (ts) => {
      if (!rec.running) return;
      sample(ts);
      if (performance.now() - rec.startedAt >= ms) { rec.running = false; return; }
      if (naive) requestAnimationFrame(tick); else channel.port1.postMessage(0);
    };
    channel.port2.onmessage = () => requestAnimationFrame(tick);
    rec.sample = sample;
    window.__yieldSamplers[name] = rec;
    window.__sampleYieldSampler = (name) => { const rec = window.__yieldSamplers[name]; if (rec) rec.sample(performance.now(), true); };
    requestAnimationFrame(tick);
  };
  window.__stopYieldSampler = (name) => { const rec = window.__yieldSamplers[name]; if (rec) rec.running = false; };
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
            const layer = this.canvas.closest('.stage__clip'), layers = {};
            for (const el of document.querySelectorAll('.stage__clip')) if (!el.hidden) layers[el.dataset.state] = Number(getComputedStyle(el).opacity);
            window.__yieldFirstInk[state] = { opacity: Number(getComputedStyle(layer).opacity),
              video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
              ts: performance.now(), layers };
          }
        });
      }
      return result;
    };
  }
}"""


def yield_cover(sample):
    return sum(layer["opacity"] for layer in sample["layers"].values() if layer["opacity"] >= 0 and layer["ink"])


def yield_product(sample):
    return max(0, 1 - yield_cover(sample))


def yield_total(sample):
    return sample["video"] + yield_cover(sample)


def yield_gap_max(samples):
    return max((abs(s["video"] - yield_product(s)) for s in samples), default=None)


def yield_total_max(samples):
    return max((abs(yield_total(s) - 1) for s in samples), default=None)


def yield_capture(page, samplers, click_state, ms=900):
    names = [name for name, _ in samplers]
    page.evaluate("""([samplers, state, ms]) => {
      window.__yieldFirstInk = {};
      for (const [name, naive] of samplers) window.__startYieldSampler(name, naive, ms);
      const at = performance.now();
      for (const [name] of samplers) window.__yieldSamplers[name].clickAt = at;
      document.querySelector(`.wb__state[data-state='${state}']`).click();
      for (const [name] of samplers) window.__sampleYieldSampler(name);
    }""", [samplers, click_state, ms])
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


def yield_fadein_analysis(samples, terminal, first_ink=None):
    layer_rows = [s for s in samples if "think" in s["layers"]]
    sampled_painted = [s for s in layer_rows if s["layers"]["think"]["ink"]]
    prepaint = [s for s in layer_rows if s["layers"]["think"]["opacity"] >= 0 and not s["layers"]["think"]["ink"]]
    prepaint_max = max((s["layers"]["think"]["opacity"] for s in prepaint), default=None)
    prepaint_video_min = min((s["video"] for s in prepaint), default=None)
    sampled_first = sampled_painted[0]["layers"]["think"]["opacity"] if sampled_painted else None
    first_opacity = first_ink["opacity"] if first_ink else sampled_first
    painted = list(sampled_painted)
    total_samples = list(samples)
    if first_ink:
        probe = {"ts": first_ink["ts"], "video": first_ink["video"],
                 "layers": {"think": {"opacity": first_ink["opacity"], "ink": True}}}
        painted.insert(0, probe); total_samples.append(probe)
    terminal_ok = terminal["video"] <= .01 and terminal["layer"] >= .99 and not terminal["paused"]
    return {"passed": bool(prepaint) and bool(painted) and prepaint_max <= .001 and prepaint_video_min == 1
            and first_opacity <= .02 and yield_gap_max(painted) <= RESIDENT_OPACITY_TOL
            and yield_total_max(total_samples) <= RESIDENT_OPACITY_TOL and terminal_ok,
            "prepaintMax": prepaint_max, "prepaintVideoMin": prepaint_video_min,
            "firstInkOpacity": first_opacity, "paintedMaxDiff": yield_gap_max(painted),
            "totalMaxDiff": yield_total_max(total_samples), "terminal": terminal,
            "prepaintFrames": len(prepaint), "paintedFrames": len(sampled_painted)}


def yield_fadeout_analysis(samples):
    visible = [s for s in samples if s["layers"].get("think", {}).get("opacity", -1) > .01]
    hidden = [s for s in samples if s["layers"].get("think", {}).get("opacity") == -1]
    hidden_ok = bool(hidden) and all(s["video"] == 1 for s in hidden)
    return {"passed": bool(visible) and yield_gap_max(visible) <= RESIDENT_OPACITY_TOL and hidden_ok
            and yield_total_max(samples) <= RESIDENT_OPACITY_TOL,
            "visibleMaxDiff": yield_gap_max(visible), "totalMaxDiff": yield_total_max(samples),
            "hiddenFrames": len(hidden), "hiddenAllOne": hidden_ok}


def yield_switch_terminal(page):
    return page.evaluate("""() => {
      const think = document.querySelector('.stage__clip[data-state=think]');
      const done = document.querySelector('.stage__clip[data-state=done]');
      return { thinkHidden: think ? think.hidden : true,
        doneOpacity: done ? Number(getComputedStyle(done).opacity) : -1,
        video: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) };
    }""")


def yield_direct_analysis(samples, terminal, first_ink=None):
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
    prepaint_ok = bool(prepaint) and pre_think_min >= 1 - RESIDENT_OPACITY_TOL and pre_done_max <= .001 and pre_video_max <= RESIDENT_OPACITY_TOL
    terminal_ok = terminal["thinkHidden"] and terminal["doneOpacity"] >= .99 and terminal["video"] <= .01
    ink = first_ink or {}
    ink_think = (ink.get("layers") or {}).get("think", -1)
    ink_done = ink.get("opacity", -1)
    ink_total = abs(ink_think + ink_done + ink["video"] - 1) if ink and ink.get("video") is not None else None
    ink_ok = bool(ink) and ink_think >= 1 - RESIDENT_OPACITY_TOL and 0 <= ink_done <= .02 and ink["video"] <= RESIDENT_OPACITY_TOL and ink_total <= RESIDENT_OPACITY_TOL
    return {"passed": prepaint_ok and ink_ok and bool(both) and sum_max <= RESIDENT_OPACITY_TOL
            and both_video_max <= RESIDENT_OPACITY_TOL and yield_total_max(samples) <= RESIDENT_OPACITY_TOL and terminal_ok,
            "prepaintFrames": len(prepaint), "prepaintThinkMin": pre_think_min,
            "prepaintDoneMax": pre_done_max, "prepaintVideoMax": pre_video_max,
            "bothInkFrames": len(both), "bothSumMaxDiff": sum_max, "bothVideoMax": both_video_max,
            "totalMaxDiff": yield_total_max(samples), "terminal": terminal, "firstInkOk": ink_ok,
            "inkThink": ink_think, "inkDone": ink_done, "inkTotal": ink_total, "inkVideo": ink.get("video")}


def once_tail_case(page, name):
    page.evaluate(f"window.stepStage.setState('{name}')")
    wait_clip(page, name)
    page.evaluate("""(name) => {
      const v = document.querySelector(`.stage__clip[data-state="${name}"] video`);
      window.__onceTail = { endedAt: null, at: performance.now() };
      v.addEventListener('ended', () => { window.__onceTail.endedAt = performance.now(); }, { once: true });
      v.currentTime = Math.max(0, v.duration - .28);
    }""", name)
    page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=6000, polling="raf")
    tail = page.evaluate("""(name) => {
      const v = document.querySelector(`.stage__clip[data-state="${name}"] video`);
      return { t: v.currentTime, duration: v.duration, ended: v.ended,
        endedAt: window.__onceTail.endedAt, at: window.__onceTail.at, now: performance.now() };
    }""", name)
    return {"ok": tail["endedAt"] is not None and tail["t"] >= tail["duration"] - .12
            and tail["now"] >= tail["endedAt"] and tail["now"] - tail["endedAt"] <= 1200, **tail}


def midpoint_case(browser, url, watch, patches=None):
    context, page = state_page(browser, url, watch, patches=patches)
    try:
        page.evaluate(RESIDENT_YIELD_INIT)
        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        page.evaluate("document.querySelector('#figureVideo').pause()")
        info = page.evaluate("""() => {
          document.querySelector(".wb__state[data-state='idle']").click();
          const anims = document.getAnimations().filter((a) => {
            const t = a.effect && a.effect.target;
            return t && (t.classList.contains('stage__clip') || t.id === 'figureVideo' || t.tagName === 'IMG');
          }).filter((a) => Number(a.effect.getTiming().duration) === 350);
          for (const a of anims) a.pause();
          window.__midAnims = anims;
          const c = document.querySelector('.stage__clip[data-state=think] canvas');
          const v = document.querySelector('#figureVideo');
          const r = v.getBoundingClientRect();
          const cr = c.getBoundingClientRect();
          const resident = document.createElement('canvas');
          resident.width = v.videoWidth; resident.height = v.videoHeight;
          resident.getContext('2d').drawImage(v, 0, 0, resident.width, resident.height);
          return { anims: anims.length, png: c.toDataURL('image/png').split(',')[1],
            resident: resident.toDataURL('image/png').split(',')[1],
            rect: { l:r.left, t:r.top, r:r.right, b:r.bottom },
            clipRect: { l:cr.left, t:cr.top, r:cr.right, b:cr.bottom } };
        }""")
        paths = []
        opacities = []
        for index, progress in enumerate((0, .5, 1)):
            page.evaluate("(p) => { for (const a of window.__midAnims) a.currentTime = 350 * p; }", progress)
            two_frames(page)
            opacities.append(page.evaluate("""() => ({
              clip: Number(getComputedStyle(document.querySelector('.stage__clip[data-state=think]')).opacity),
              resident: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity),
            })"""))
            paths.append(screenshot(page, f"state/midpoint-{index}"))
        arrays = [np.asarray(Image.open(path).convert("RGB")) for path in paths]
        r = info["rect"]
        x0, y0 = max(0, int(round(r["l"]))), max(0, int(round(r["t"])))
        x1, y1 = min(arrays[0].shape[1], int(round(r["r"]))), min(arrays[0].shape[0], int(round(r["b"])))
        a, m, b = [image[y0:y1, x0:x1].astype(np.float32) for image in arrays]
        alpha = Image.open(io.BytesIO(base64.b64decode(info["png"]))).convert("RGBA").getchannel("A")
        # 状态层按元数据缩放、偏移在常驻媒体内，不一定铺满整个视频矩形；alpha 必须贴回真实 clip rect。
        clip = info["clipRect"]
        cx0, cy0 = int(round(clip["l"])), int(round(clip["t"]))
        cx1, cy1 = int(round(clip["r"])), int(round(clip["b"]))
        clip_alpha = np.asarray(alpha.resize((cx1 - cx0, cy1 - cy0), Image.BILINEAR)) >= 255
        mask = np.zeros(a.shape[:2], dtype=bool)
        mx0, my0 = max(0, cx0 - x0), max(0, cy0 - y0)
        mx1, my1 = min(a.shape[1], cx1 - x0), min(a.shape[0], cy1 - y0)
        sx0, sy0 = mx0 - (cx0 - x0), my0 - (cy0 - y0)
        if mx1 > mx0 and my1 > my0:
            mask[my0:my1, mx0:mx1] = clip_alpha[sy0:sy0 + my1 - my0, sx0:sx0 + mx1 - mx0]
        resident_alpha = Image.open(io.BytesIO(base64.b64decode(info["resident"]))).convert("RGBA").getchannel("A")
        resident_alpha = np.asarray(resident_alpha.resize((x1 - x0, y1 - y0), Image.BILINEAR)) >= 255
        mask = live_erode(mask & resident_alpha)
        # 产品淡化使用 ease-out，时间中点不等于份额中点；按这一帧真实的不透明度做线性插值。
        mid = opacities[1]
        expected = mid["clip"] * a + mid["resident"] * b
        error = float(np.abs(m - expected)[mask].mean()) if mask.any() else None
        return {"target": bool(mask.sum() > 1000 and error is not None and error <= 8),
                "error": error, "maskPixels": int(mask.sum()), "anims": info["anims"],
                "opacities": opacities, "paths": [str(p) for p in paths]}
    finally:
        context.close()
        watch.clear()


def first_frame_case(browser, url, watch, patches=None):
    context, page = state_page(browser, url, watch, patches=patches)
    try:
        page.evaluate(RESIDENT_YIELD_INIT)
        records = yield_capture(page, [["end", False]], "think")
        analysis = yield_fadein_analysis(records["end"]["samples"], yield_terminal(page, "think"), records["end"].get("firstInk"))
        return {"target": analysis["passed"], "analysis": analysis}
    finally:
        context.close()
        watch.clear()


def share_case(browser, url, watch, patches=None):
    context, page = state_page(browser, url, watch, patches=patches)
    try:
        page.evaluate(RESIDENT_YIELD_INIT)
        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        records = yield_capture(page, [["end", False]], "idle")
        analysis = yield_fadeout_analysis(records["end"]["samples"])
        return {"target": analysis["passed"], "analysis": analysis}
    finally:
        context.close()
        watch.clear()


def states(browser, url, watch: Watcher, report: Report):
    watch.clear()
    context, page = state_page(browser, url, watch)
    try:
        page.evaluate(RESIDENT_YIELD_INIT)
        initial = page.evaluate("""() => ({
          state: window.stepStage.state, dataState: document.documentElement.dataset.state,
          status: document.querySelector('.wb__status-text').textContent.trim(),
          visible: [...document.querySelectorAll('.stage__clip')].filter((el) => !el.hidden && Number(getComputedStyle(el).opacity) > .01).length,
          buttons: [...document.querySelectorAll('.wb__state')].map((b) => [b.dataset.state, b.getAttribute('aria-pressed')]),
        })""")
        report.add("state 默认 idle、状态灯待命、无可见状态片",
                   initial["state"] == "idle" and initial["dataState"] == "idle"
                   and initial["status"] == "待命" and initial["visible"] == 0, info=initial)
        invalid = page.evaluate("window.stepStage.setState('not-a-state')")
        after_invalid = page.evaluate("window.stepStage.state")
        report.add("state 无效状态名返回 null 且不改变状态", invalid is None and after_invalid == "idle",
                   result=invalid, state=after_invalid)

        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        before = page.evaluate("() => document.querySelector('.stage__clip[data-state=think] video').currentTime")
        page.evaluate("""() => {
          const v = document.querySelector('.stage__clip[data-state=think] video');
          const loop = window.stepThinkMeta.loop;
          window.__thinkLoopProof = { sawEnd: false, wrapped: false };
          v.currentTime = Math.max(0, loop.end - .15);
          const tick = () => {
            if (v.currentTime >= loop.end - .08) window.__thinkLoopProof.sawEnd = true;
            if (window.__thinkLoopProof.sawEnd && v.currentTime <= loop.start + .35) {
              window.__thinkLoopProof.wrapped = true;
              return;
            }
            requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        }""")
        try:
            page.wait_for_function("() => window.__thinkLoopProof.wrapped", timeout=3000, polling="raf")
            looped = True
        except PWTimeout:
            looped = False
        think = page.evaluate("""() => ({ state: window.stepStage.state,
          t: document.querySelector('.stage__clip[data-state=think] video').currentTime,
          hidden: document.querySelector('.stage__clip[data-state=think]').hidden })""")
        loop = page.evaluate("() => window.stepThinkMeta.loop")
        report.add("state think 按 loop 段循环并持续到外部改状态",
                   looped and think["state"] == "think" and not think["hidden"]
                   and loop["start"] - .05 <= think["t"] <= loop["start"] + .5,
                   before=before, after=think, looped=looped)

        done_tail = once_tail_case(page, "done")
        error_tail = once_tail_case(page, "error")
        report.add("state done/error 都播到 ended 后才开始收尾并回 idle",
                   done_tail["ok"] and error_tail["ok"], done=done_tail, error=error_tail)

        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        page.evaluate("window.stepStage.setState('done')")
        wait_clip(page, "done")
        page.evaluate("window.stepStage.setState('idle')")
        wait_hidden(page, "done")
        wait_hidden(page, "think")
        residual = page.evaluate("""() => [...document.querySelectorAll('.stage__clip')]
          .filter((el) => !el.hidden && Number(getComputedStyle(el).opacity) > .01).length""")
        report.add("state 连续切换无残留可见层", residual == 0, residual=residual)

        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        records = yield_capture(page, [["end", False]], "idle")
        fadeout = yield_fadeout_analysis(records["end"]["samples"])
        report.add("state 淡出期间常驻角色与状态层份额逐帧互补，藏层后常驻回到 1", fadeout["passed"], analysis=fadeout)

        page.evaluate("window.stepStage.setState('think')")
        wait_clip(page, "think")
        records = yield_capture(page, [["end", False]], "done", ms=1000)
        direct = yield_direct_analysis(records["end"]["samples"], yield_switch_terminal(page), records["end"].get("firstInk"))
        report.add("state 直接切换时旧层让路，新层有墨瞬间从 0 起且待机不插入", direct["passed"], analysis=direct)

        page.evaluate("window.stepStage.setState('idle')")
        wait_hidden(page, "done")
        page.evaluate("""() => {
          window.stepStage.setState('done');
          const v = document.querySelector('.stage__clip[data-state=done] video');
          if (v) v.dispatchEvent(new Event('error'));
        }""")
        failed = page.evaluate("""() => ({ state: window.stepStage.state,
          layer: Boolean(document.querySelector('.stage__clip[data-state=done]')),
          resident: Number(getComputedStyle(document.querySelector('#figureVideo')).opacity) })""")
        page.wait_for_function("() => window.stepStage.state === 'idle'", timeout=5000, polling="raf")
        report.add("state 首帧前失败当场撤层、常驻恢复 1，一次性状态按无素材时限回 idle",
                   failed["state"] == "done" and not failed["layer"] and failed["resident"] >= .999,
                   immediate=failed)
    finally:
        context.close()
        watch.clear()

    # 两条独立场景：首帧前不亮、交叉淡化中点像素。
    first = first_frame_case(browser, url, watch)
    report.add("state 首帧前层不亮、常驻为 1，第一帧从 0 起且份额同步", first["target"], **first)
    midpoint = midpoint_case(browser, url, watch)
    report.add("state 交叉淡化中点人物内部像素符合线性插值（不是普通盖层）", midpoint["target"], **midpoint)

    # 反面对照：把 plus-lighter 改成 normal。份额读数仍互补，只有中点像素变暗。
    css = source("panel.css")
    overlay = replace_required(css, "  mix-blend-mode: plus-lighter;", "  mix-blend-mode: normal;", "状态层改普通叠加")
    control_mid = midpoint_case(browser, url, watch, {"panel.css": overlay})
    control_share = share_case(browser, url, watch, {"panel.css": overlay})
    control_first = first_frame_case(browser, url, watch, {"panel.css": overlay})
    report.add("反面对照：状态层改普通叠加时份额仍互补、首帧守卫仍正常，只有中点像素断言失败",
               midpoint["target"] and not control_mid["target"] and control_share["target"] and control_first["target"],
               baseline=midpoint, controlMidpoint=control_mid, controlShare=control_share, controlFirst=control_first)

    # 反面对照：还没画第一帧就开始淡入。只有首帧前不亮这条失败。
    panel = source("panel.js")
    bright = replace_required(panel, "      clip.fadePending = true;",
                              "      fadeInWithOthers(clip);\n      clip.fadePending = true;", "首帧前开始淡入")
    # 真实素材首帧来得太快，空层淡化可能一帧都没被采到；短暂延迟首墨，让反面对照可观察且仍能随后恢复正常份额。
    bright = replace_required(bright, "  function drawClip(clip) {\n",
                              "  function drawClip(clip) {\n"
                              "    if (!clip.__verifyFirstInkAt) clip.__verifyFirstInkAt = performance.now() + 120;\n"
                              "    if (performance.now() < clip.__verifyFirstInkAt) return;\n", "首墨前保持空层可采样")
    control = first_frame_case(browser, url, watch, {"panel.js": bright})
    control_share = share_case(browser, url, watch, {"panel.js": bright})
    report.add("反面对照：首帧前开始淡入时首帧守卫失败，后续份额互补仍正常",
               first["target"] and not control["target"] and control_share["target"],
               baseline=first, control=control, controlShare=control_share)
