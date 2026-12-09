"""全息角色舱布局、回落/可访问性与接入契约。"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout

from verify_core import (
    EXPECTED_GROUPS, LAYOUT_PROBE, PROJECT, ROOT, SHOTS, SIZES, Report, Watcher, built_conf,
    built_script, element_pixels, inside, open_settled, overlaps, project_source, replace_required,
    route_patches, screenshot, source, temp_dir, trash_path, wait_stage,
)


def layout_once(browser, url, watch, size, patches=None):
    context, page = open_settled(browser, url, watch, viewport={"width": size[0], "height": size[1]}, patches=patches)
    try:
        page.wait_for_timeout(350)
        info = page.evaluate(LAYOUT_PROBE)
        screenshot(page, f"layout/{size[0]}x{size[1]}")
        return info
    finally:
        context.close()
        watch.clear()


def layout_verdict(info):
    w, h = info["vw"], info["vh"]
    decorative_overlap = [d for d in info["decorative"] if overlaps(d["rect"], info["watermark"])]
    return {
        "overflow": not info["overflowX"] and not info["overflowY"],
        "mediaInside": inside(info["media"], w, h) and inside(info["content"], w, h),
        "noWorkbenchOverlap": not overlaps(info["figure"], info["workbench"]),
        "watermarkInside": inside(info["watermark"], w, h),
        "creditClear": not overlaps(info["credit"], info["watermark"]),
        "decorativeClear": not decorative_overlap,
        "videoPlaying": (not info["figureVideo"]["hidden"] and not info["figureVideo"]["paused"]
                         and info["figureVideo"]["ready"] >= 2 and info["figureVideo"]["w"] > 0),
        "stillHidden": info["stillHidden"],
        "sceneNodes": info["stairs"] == 7 and info["stars"] and info["holo"],
        "pointerThrough": info["stagePointer"] == "none" and info["figurePointer"] == "none",
    }


def holo_pod_layout(browser, url, watch: Watcher, report: Report):
    watch.clear()
    infos = {size: layout_once(browser, url, watch, size) for size in SIZES}
    verdicts = {f"{w}x{h}": layout_verdict(info) for (w, h), info in infos.items()}
    labels = {
        "overflow": "三档视口无横向或纵向溢出",
        "mediaInside": "角色舱与实际媒体内容完整在视口内",
        "noWorkbenchOverlap": "角色舱不压工作台",
        "watermarkInside": "真实媒体矩形里的水印区完整在视口内",
        "creditClear": "署名不压水印",
        "decorativeClear": "全息标签、侧轨、跳过按钮不遮水印",
        "videoPlaying": "常驻视频在三档视口都在播",
        "stillHidden": "常驻视频稳定后静态立绘让位",
        "sceneNodes": "阶梯、星点与全息舱装饰节点齐全",
        "pointerThrough": "舞台与角色舱指针穿透，不截走宿主输入",
    }
    for key, label in labels.items():
        report.add(f"holo_pod_layout {label}", all(v[key] for v in verdicts.values()),
                   viewports=verdicts)

    phone = infos[(390, 844)]
    narrow = (phone["railsHidden"] and phone["figure"]["t"] >= phone["workbench"]["b"] - .5
              and phone["content"]["r"] <= phone["vw"] + .5)
    report.add("holo_pod_layout 390px 窄屏角色舱退让到工作台下方、隐藏侧轨且不越界", narrow, info=phone)

    context, page = open_settled(browser, url, watch, viewport={"width": 390, "height": 844})
    try:
        page.click(".wb__state[data-state='think']")
        state = page.evaluate("window.stepStage.state")
        hit = page.evaluate("""() => {
          const r = document.querySelector('#figure').getBoundingClientRect();
          const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return el ? (el.id || el.className || el.tagName) : null;
        }""")
        pointer_ok = state == "think" and not str(hit).startswith("stage") and "figure" not in str(hit)
        report.add("holo_pod_layout 窄屏状态按钮可点，角色舱所在位置不拦截指针", pointer_ok,
                   state=state, hit=hit)
    finally:
        context.close()
        watch.clear()

    # 反面对照：把全息标签移到右下。水印被遮，但视口、工作台和视频仍然正常。
    css = source("panel.css")
    moved = replace_required(css, "  left: 2%;\n  bottom: 2.4%;",
                             "  left: auto;\n  right: 2%;\n  bottom: 2.4%;", "全息标签移到水印上")
    baseline = layout_verdict(infos[(1440, 900)])
    control_info = layout_once(browser, url, watch, (1440, 900), {"panel.css": moved})
    control = layout_verdict(control_info)
    report.add("反面对照：全息标签移到右下会遮水印，其余布局与视频断言仍正常",
               baseline["decorativeClear"] and not control["decorativeClear"]
               and control["overflow"] and control["mediaInside"] and control["noWorkbenchOverlap"]
               and control["videoPlaying"],
               baseline=baseline, control=control, info=control_info)


def natural_page(browser, url, watch, *, block=(), hold=(), patches=None, reduced=False, extra_init=None):
    context = browser.new_context(viewport={"width": 1440, "height": 900},
                                  reduced_motion="reduce" if reduced else "no-preference")
    page = watch.watch(context.new_page())
    if extra_init:
        page.add_init_script(extra_init)
    route_patches(page, patches)
    for name in block:
        page.route(f"**/assets/{name}.webm", lambda route: route.abort())
    for name in hold:
        # 让请求保持未就绪，上下文关闭时由浏览器取消；不靠固定等待模拟慢加载。
        page.route(f"**/assets/{name}.webm", lambda route: None)
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function("() => window.stepStartup && window.stepVoice", timeout=10000, polling="raf")
    return context, page


def wait_finished(page, timeout=35000):
    page.wait_for_function("() => window.stepStartup.finishedAt > 0 && !window.stepStartup.running",
                           timeout=timeout, polling="raf")


def final_facts(page):
    return page.evaluate("""() => ({
      running: window.stepStartup.running, finishedAt: window.stepStartup.finishedAt,
      startupHidden: document.querySelector('#startup').hidden,
      starting: document.documentElement.classList.contains('is-starting'),
      inert: document.querySelector('#workbench').inert,
      figureOpacity: Number(getComputedStyle(document.querySelector('#figure')).opacity),
      usePull: window.stepStartup.usePull,
      state: window.stepStage.state,
    })""")


def final_ok(info):
    return (not info["running"] and info["finishedAt"] > 0 and info["startupHidden"]
            and not info["starting"] and not info["inert"] and info["figureOpacity"] >= .99)


def wake_fallback_probe(browser, url, watch, *, mode="missing", patches=None):
    """wake 缺失或请求挂起时，静态睁眼脸必须真正画出亮像素。"""
    context, page = natural_page(
        browser, url, watch, patches=patches,
        block=("wake",) if mode == "missing" else (),
        hold=("wake",) if mode == "pending" else (),
    )
    try:
        page.wait_for_function("() => window.stepStartup.protocolStep === 4", timeout=30000, polling="raf")
        page.wait_for_function("""() => {
          const face = document.querySelector('#startupFace');
          const open = document.querySelector('#startupFaceOpen');
          return !face.hidden && !open.hidden && open.complete && open.naturalWidth > 0
            && Number(getComputedStyle(face).opacity) > .5;
        }""", timeout=5000, polling="raf")
        pixels = element_pixels(page, "#startupFaceOpen", f"resilience/wake-{mode}-open", threshold=70)
        media = page.evaluate("""() => {
          const video = document.querySelector('#startupFaceVideo');
          const open = document.querySelector('#startupFaceOpen');
          const style = getComputedStyle(open);
          return { videoHidden: video.hidden, videoError: Boolean(video.error), videoReady: video.readyState,
                   openShown: !open.hidden, openComplete: open.complete, openWidth: open.naturalWidth,
                   openOpacity: Number(style.opacity), openVisibility: style.visibility, openDisplay: style.display };
        }""")
        page.evaluate("window.stepStartup.finalState()")
        final = final_facts(page)
        guards = [final_ok(final), media["videoHidden"], media["openShown"],
                  media["openComplete"] and media["openWidth"] > 0]
        visible = (media["openOpacity"] >= .99 and media["openVisibility"] != "hidden"
                   and media["openDisplay"] != "none")
        return {"target": pixels["ok"] and visible, "guards": guards, "pixels": pixels, "media": media, "final": final}
    finally:
        context.close()
        watch.clear()


def media_reload_probe(browser, url, watch, kind, patches=None):
    """首次请求全部 abort，重播时放行；wake/pull 必须重新请求并恢复播放。"""
    pattern = f"**/assets/{kind}.webm"
    selector = "#startupFaceVideo" if kind == "wake" else "#startupPullVideo"
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    route_patches(page, patches)
    allow = False
    request_count = 0

    def handle_route(route):
        nonlocal request_count
        request_count += 1
        if allow:
            route.continue_()
        else:
            route.abort()

    page.route(pattern, handle_route)
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_function("() => window.stepStartup && window.stepVoice", timeout=10000, polling="raf")
        page.wait_for_function(f"() => Boolean(document.querySelector('{selector}').error)",
                               timeout=10000, polling="raf")
        first_error = page.evaluate(f"""() => {{
          const video = document.querySelector('{selector}');
          return {{ error: Boolean(video.error), readyState: video.readyState }};
        }}""")
        before = page.evaluate("() => ({ runId: window.stepStartup.runId, protocolStep: window.stepStartup.protocolStep })")
        allow = True
        request_seen = False
        after_start = None
        try:
            with page.expect_request(pattern, timeout=5000):
                after_start = page.evaluate("""() => {
                  window.stepStartup.start();
                  return { runId: window.stepStartup.runId, protocolStep: window.stepStartup.protocolStep,
                           milestones: window.stepStartup.milestones.length };
                }""")
            request_seen = True
        except PWTimeout:
            pass
        reset_ok = (after_start["runId"] == before["runId"] + 1 and after_start["protocolStep"] == -1
                    and after_start["milestones"] == 0)
        playback_ok = False
        if request_seen:
            page.wait_for_function("() => window.stepStartup.protocolStep === 0", timeout=10000, polling="raf")
            page.click("#startupGrant")
            if kind == "wake":
                ready = """() => {
                  const video = document.querySelector('#startupFaceVideo');
                  return window.stepStartup.protocolStep === 4 && !video.hidden && !video.error
                    && video.readyState >= 2 && !video.paused && video.currentTime > 0;
                }"""
            else:
                ready = """() => {
                  const video = document.querySelector('#startupPullVideo');
                  return window.stepStartup.usePull && !document.querySelector('#startupPull').hidden
                    && !video.error && video.readyState >= 2 && !video.paused && video.currentTime > 0;
                }"""
            try:
                page.wait_for_function(ready, timeout=30000, polling="raf")
                playback_ok = True
            except PWTimeout:
                playback_ok = False
        media = page.evaluate(f"""() => {{
          const video = document.querySelector('{selector}');
          return {{ error: Boolean(video.error), readyState: video.readyState, hidden: video.hidden,
                   paused: video.paused, currentTime: video.currentTime, width: video.videoWidth,
                   usePull: window.stepStartup.usePull }};
        }}""")
        page.evaluate("window.stepStartup.finalState()")
        final = final_facts(page)
        return {"target": request_seen and playback_ok, "requestSeen": request_seen,
                "requestCount": request_count, "playbackOk": playback_ok, "resetOk": reset_ok,
                "guards": [first_error["error"], reset_ok, final_ok(final)],
                "firstError": first_error, "media": media, "final": final}
    finally:
        context.close()
        watch.clear()


def failure_reveal_probe(browser, url, watch, patches=None):
    context, page = natural_page(browser, url, watch, patches=patches)
    try:
        page.wait_for_function("() => window.stepStartup.milestones.some((m) => m.name === 'reveal')",
                               timeout=30000, polling="raf")
        page.evaluate("() => document.querySelector('#startupPullVideo').dispatchEvent(new Event('error'))")
        page.wait_for_timeout(80)
        saw = page.evaluate("""() => document.querySelector('#figure').getAnimations().some((a) =>
          Number(a.effect.getTiming().duration) === 720)""")
        wait_finished(page)
        final = final_facts(page)
        page.click(".wb__state[data-state='think']")
        interactive = page.evaluate("window.stepStage.state") == "think"
        return {"target": saw, "guards": [final_ok(final), interactive], "final": final}
    finally:
        context.close()
        watch.clear()


def resident_failure_probe(browser, url, watch, patches=None):
    context, page = open_settled(browser, url, watch, patches=patches)
    try:
        page.evaluate("() => document.querySelector('#figureVideo').dispatchEvent(new Event('error'))")
        page.wait_for_function("() => document.querySelector('#figure img').hidden === false", timeout=3000, polling="raf")
        info = page.evaluate("""() => ({
          meta: { w: window.stepStage.meta.frame.w, h: window.stepStage.meta.frame.h },
          stillHidden: document.querySelector('#figure img').hidden,
          videoHidden: document.querySelector('#figureVideo').hidden,
          state: window.stepStage.state,
        })""")
        page.click(".wb__state[data-state='think']")
        info["interactive"] = page.evaluate("window.stepStage.state") == "think"
        return {"target": info["meta"] == {"w": 1076, "h": 1631} and info["stillHidden"] is False,
                "guards": [info["videoHidden"], info["interactive"]], "info": info}
    finally:
        context.close()
        watch.clear()


def reduced_probe(browser, url, watch, patches=None):
    context, page = natural_page(browser, url, watch, patches=patches, reduced=True)
    try:
        page.wait_for_timeout(400)
        info = page.evaluate("""() => ({
          running: window.stepStartup.running, startupHidden: document.querySelector('#startup').hidden,
          starting: document.documentElement.classList.contains('is-starting'),
          videoHidden: document.querySelector('#figureVideo').hidden,
          stillHidden: document.querySelector('#figure img').hidden,
          clips: document.querySelectorAll('.stage__clip').length,
          flashHidden: document.querySelector('#stateFlash').hidden,
        })""")
        return {"target": not info["running"] and info["startupHidden"] and not info["starting"]
                and info["videoHidden"] and not info["stillHidden"] and info["clips"] == 0 and info["flashHidden"],
                "guards": [info["stillHidden"] is False], "info": info}
    finally:
        context.close()
        watch.clear()


def file_audio_probe(browser, watch, panel_source):
    """在 panel/work/ 下造一个一次性 file:// 副本，验证补丁后的真实 file:// 音频行为。"""
    root = temp_dir("file-control-")
    panel_dir = root / "panel"
    panel_dir.mkdir()
    context = None
    try:
        (panel_dir / "assets").symlink_to(ROOT / "assets", target_is_directory=True)
        (root / "audio").symlink_to(PROJECT / "audio", target_is_directory=True)
        for name in ("panel.css", "startup.css", "startup.js"):
            (panel_dir / name).symlink_to(ROOT / name)
        index = source("index.html").replace('src="panel.js"', 'src="panel-control.js"')
        (panel_dir / "index.html").write_text(index, encoding="utf-8")
        (panel_dir / "panel-control.js").write_text(panel_source, encoding="utf-8")
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = watch.watch(context.new_page(), real_audio=True)
        page.add_init_script("""(() => {
          window.__audioInstances = [];
          const NativeAudio = window.Audio;
          window.Audio = class extends NativeAudio { constructor(...a) { super(...a); window.__audioInstances.push(this); } };
        })()""")
        page.goto((panel_dir / "index.html").as_uri(), wait_until="load")
        page.wait_for_function("() => window.__audioInstances.length === 6", timeout=10000)
        page.wait_for_timeout(500)
        page.evaluate("window.stepStartup.finalState()")
        page.wait_for_function("() => window.stepStage && window.stepStage.residentStable",
                               timeout=10000, polling="raf")
        info = page.evaluate("""() => ({
          audios: window.__audioInstances.map((a) => ({ src: a.src, error: Boolean(a.error), ready: a.readyState, crossOrigin: a.crossOrigin })),
          startupHidden: document.querySelector('#startup').hidden,
          residentStable: window.stepStage.residentStable,
          videoPlaying: !document.querySelector('#figureVideo').paused,
          stillHidden: document.querySelector('#figure img').hidden,
        })""")
        return {"target": all(not a["error"] for a in info["audios"]),
                "guards": [info["startupHidden"], info["residentStable"]], "info": info}
    finally:
        if context is not None:
            context.close()
        trash_path(root)
        watch.clear()


def resilience_a11y(browser, url, watch: Watcher, report: Report, *, startup_only=False):
    watch.clear()
    errors = []

    # 1. file:// 直接打开。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    try:
        page.goto((ROOT / "index.html").as_uri(), wait_until="load")
        wait_stage(page)
        page.evaluate("window.stepStartup.finalState()")
        info = final_facts(page)
        file_ok = final_ok(info) and page.evaluate("!document.querySelector('#figureVideo').paused")
        report.add("resilience file:// 直接打开可完成启动并播放常驻视频", file_ok, info=info)
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    # 2. 减少动态效果。
    context, page = open_settled(browser, url, watch, reduced=True)
    try:
        info = page.evaluate("""() => ({
          running: window.stepStartup.running, startupHidden: document.querySelector('#startup').hidden,
          starting: document.documentElement.classList.contains('is-starting'),
          videoHidden: document.querySelector('#figureVideo').hidden,
          stillHidden: document.querySelector('#figure img').hidden,
          clips: document.querySelectorAll('.stage__clip').length,
          flashHidden: document.querySelector('#stateFlash').hidden,
        })""")
        report.add("resilience 减少动态效果直接保持静态终态，不建状态片或闪光",
                   not info["running"] and info["startupHidden"] and not info["starting"]
                   and info["videoHidden"] and not info["stillHidden"] and info["clips"] == 0 and info["flashHidden"],
                   info=info)
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    # 3. 常驻素材缺失。
    context, page = open_settled(browser, url, watch, block=("idle",))
    try:
        info = page.evaluate("""() => ({
          videoHidden: document.querySelector('#figureVideo').hidden,
          stillHidden: document.querySelector('#figure img').hidden,
          meta: { w: window.stepStage.meta.frame.w, h: window.stepStage.meta.frame.h },
        })""")
        report.add("resilience 常驻视频缺失时静态立绘接替并换回静态几何",
                   info["videoHidden"] and not info["stillHidden"] and info["meta"] == {"w": 1076, "h": 1631}, info=info)
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    # 4. 启动媒体缺失。
    context, page = natural_page(browser, url, watch, block=("wake", "pull"))
    try:
        wait_finished(page)
        info = final_facts(page)
        report.add("resilience wake/pull 缺失时安全假揭幕并自然结束", final_ok(info) and not info["usePull"], info=info)
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    # 4b. wake 缺失或一直未就绪时，静态睁眼脸必须真正显示，而不是只改 hidden。
    wake_missing = wake_fallback_probe(browser, url, watch, mode="missing")
    wake_pending = wake_fallback_probe(browser, url, watch, mode="pending")
    report.add("resilience wake 缺失或未就绪时静态睁眼脸有真实亮像素",
               wake_missing["target"] and wake_pending["target"],
               missing=wake_missing, pending=wake_pending)

    # 4c. 首次加载失败后重播，必须重新请求并恢复视频路径。
    wake_reload = media_reload_probe(browser, url, watch, "wake")
    pull_reload = media_reload_probe(browser, url, watch, "pull")
    report.add("resilience wake 首次加载失败后重播重新请求并恢复视频路径",
               wake_reload["target"], **wake_reload)
    report.add("resilience pull 首次加载失败后重播重新请求并恢复视频路径",
               pull_reload["target"], **pull_reload)

    # 5. 拉远中途错误。
    context, page = natural_page(browser, url, watch)
    try:
        page.wait_for_function("() => window.stepStartup.milestones.some((m) => m.name === 'reveal')",
                               timeout=30000, polling="raf")
        page.evaluate("() => document.querySelector('#startupPullVideo').dispatchEvent(new Event('error'))")
        wait_finished(page)
        info = final_facts(page)
        page.click(".wb__state[data-state='think']")
        interactive = page.evaluate("window.stepStage.state") == "think"
        report.add("resilience 拉远中途错误时故障揭幕、自然结束且失败后可交互",
                   final_ok(info) and not info["usePull"] and interactive, info=info)
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    # 6. 键盘与焦点。
    context, page = natural_page(browser, url, watch)
    try:
        page.wait_for_function("() => window.stepStartup.protocolStep === 0", timeout=10000, polling="raf")
        page.evaluate("""() => {
          const input = document.querySelector('.wb__input input');
          input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
          input.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
        }""")
        held = page.evaluate("window.stepStartup.running")
        page.focus("#startupSkip")
        page.keyboard.press("Escape")
        skipped = page.evaluate("""() => ({ hidden: document.querySelector('#startup').hidden,
          focus: document.activeElement && document.activeElement.id })""")
        page.evaluate("window.stepStartup.start()")
        page.wait_for_function("() => window.stepStartup.protocolStep === 0", timeout=10000, polling="raf")
        page.focus("#startupGrant")
        page.keyboard.press("Enter")
        granted = page.evaluate("window.stepStartup.authorized")
        report.add("resilience 输入框 Enter/Space 不跳过，Escape 跳过并移焦点，授权按钮 Enter 正常工作",
                   held and skipped["hidden"] and skipped["focus"] == "startupReplay" and granted,
                   held=held, skipped=skipped, granted=granted)
        page.evaluate("window.stepStartup.finalState()")
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    # 7. 隐藏看门狗：不重复 hostcheck 的两条 50 秒用例，只复核源码契约。
    board = project_source("integration/embed/board.js")
    guard_start = board.index("function guard()")
    guard_source = board[guard_start:board.index("guardTimer = setInterval", guard_start)]
    watchdog = ("performance.now()" in guard_source and "now - coverSince >= 20000" in guard_source
                and "now - stuckSince >= 45000" in guard_source and "document.hidden" not in guard_source
                and "visibilityState" not in guard_source)
    report.add("resilience 隐藏看门狗按墙钟计时（源码契约；50 秒 hostcheck 未重复运行）", watchdog,
               hostcheckRerun=False)

    # 8. 控制台与未处理拒绝。
    report.add("resilience 所有回落页面控制台 0 错误、无未处理拒绝", not errors, errors=errors)

    # 9. 失败后可交互。
    context, page = open_settled(browser, url, watch, block=("idle",))
    try:
        page.click(".wb__state[data-state='think']")
        state = page.evaluate("window.stepStage.state")
        page.focus(".wb__input input")
        page.fill(".wb__input input", "验证输入")
        value = page.input_value(".wb__input input")
        report.add("resilience 常驻素材失败后状态按钮与输入框仍可操作",
                   state == "think" and value == "验证输入", state=state, value=value)
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    # 10. 可访问性契约。
    context, page = natural_page(browser, url, watch)
    try:
        page.wait_for_function("() => window.stepStartup.protocolStep === 0", timeout=10000, polling="raf")
        a11y = page.evaluate("""() => ({
          skipLabel: document.querySelector('#startupSkip').getAttribute('aria-label'),
          skipAriaHidden: Boolean(document.querySelector('#startupSkip').closest('[aria-hidden="true"]')),
          live: document.querySelector('#protocolLog').getAttribute('aria-live'),
          grantType: document.querySelector('#startupGrant').getAttribute('type'),
          replayText: document.querySelector('#startupReplay').textContent.trim(),
          inert: document.querySelector('#workbench').inert,
        })""")
        report.add("resilience 跳过按钮可访问、协议日志 live、按钮类型正确且启动期工作台 inert",
                   a11y["skipLabel"] == "跳过启动动画" and not a11y["skipAriaHidden"]
                   and a11y["live"] == "polite" and a11y["grantType"] == "button"
                   and "重播启动" in a11y["replayText"] and a11y["inert"], info=a11y)
        page.evaluate("window.stepStartup.finalState()")
        errors.extend(e for e in watch.all if "Failed to load resource" not in e)
    finally:
        context.close(); watch.clear()

    if startup_only:
        return

    # 反面对照：静态睁眼脸被强制透明。wake 缺失仍安全结束，只有像素断言失败。
    startup = source("startup.js")
    startup_css_source = source("startup.css")
    hidden_face = replace_required(
        startup_css_source,
        ".startup__bridge {\n",
        ".startup__face .face-open { opacity: 0 !important; }\n\n.startup__bridge {\n",
        "静态睁眼脸强制透明",
    )
    baseline = wake_missing
    control = wake_fallback_probe(browser, url, watch, mode="missing", patches={"startup.css": hidden_face})
    report.add("反面对照：静态睁眼脸被强制透明时像素断言失败，wake 缺失仍安全结束",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 反面对照：失败后的 load 被拦截。复位与终态正常，只有重新请求/播放目标失败。
    no_reload = replace_required(
        startup,
        '  addEventListener("resize", () => {\n    if (!running) return;\n    const id = runId;',
        '''  const nativeMediaLoad = HTMLMediaElement.prototype.load;
  HTMLMediaElement.prototype.load = function (...args) {
    if ((this.id === "startupFaceVideo" || this.id === "startupPullVideo") && this.error) return;
    return nativeMediaLoad.apply(this, args);
  };

  addEventListener("resize", () => {
    if (!running) return;
    const id = runId;''',
        "首次失败后重播不重新加载",
    )
    wake_control = media_reload_probe(browser, url, watch, "wake", {"startup.js": no_reload})
    pull_control = media_reload_probe(browser, url, watch, "pull", {"startup.js": no_reload})
    report.add("反面对照：拦截失败媒体的 load 后重播不再恢复视频，但复位与终态仍正常",
               wake_reload["target"] and pull_reload["target"] and not wake_control["target"]
               and not pull_control["target"] and all(wake_control["guards"]) and all(pull_control["guards"]),
               wake=wake_control, pull=pull_control)

    # 反面对照：故障揭幕不建角色淡入。终态与交互仍正常，只有故障动画目标失败。
    no_reveal = replace_required(
        startup,
        "    animate(figure, [\n      { opacity: 0, filter: \"blur(10px)\" },\n      { opacity: 1, filter: \"blur(0px)\" },\n    ], { duration: 720, easing: \"cubic-bezier(.2,.7,.2,1)\" });",
        "    // 反面对照：不建角色淡入",
        "故障揭幕不建角色淡入",
    )
    baseline = failure_reveal_probe(browser, url, watch)
    control = failure_reveal_probe(browser, url, watch, {"startup.js": no_reveal})
    report.add("反面对照：故障揭幕不建角色淡入时目标失败，终态与交互仍正常",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 反面对照：常驻视频出错后不换静态几何。
    panel = source("panel.js")
    no_meta = replace_required(panel, "      META = STILL_META;", "      META = { ...META };", "常驻失败不换静态几何")
    baseline = resident_failure_probe(browser, url, watch)
    control = resident_failure_probe(browser, url, watch, {"panel.js": no_meta})
    report.add("反面对照：常驻失败不换静态几何时回落断言失败，静态图与交互仍正常",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 反面对照：reduce 分支失效。
    no_reduce = replace_required(startup, "    if (reduced) {\n      finalState();\n      return;\n    }",
                                 "    if (false) {\n      finalState();\n      return;\n    }", "reduce 分支失效")
    baseline = reduced_probe(browser, url, watch)
    control = reduced_probe(browser, url, watch, {"startup.js": no_reduce})
    report.add("反面对照：reduce 分支失效时静态终态断言失败，静态图仍可见",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 反面对照：file:// 也强制 anonymous，真实 file:// 副本中音频会跨域失败。
    file_patch = replace_required(panel, "if (/^https?:$/.test(location.protocol)) audio.crossOrigin = \"anonymous\";",
                                  "audio.crossOrigin = \"anonymous\";", "file:// 强制 anonymous")
    baseline = file_audio_probe(browser, watch, panel)
    control = file_audio_probe(browser, watch, file_patch)
    report.add("反面对照：file:// 强制 anonymous 时音频加载失败，启动终态与常驻角色仍正常",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)


def integration_contract(report: Report):
    # 1. 构建。
    try:
        script, conf = built_script(), built_conf()
        node = subprocess.run(["/opt/homebrew/bin/node", "--check", "-"], input=script, text=True, capture_output=True)
        ok = bool(script) and node.returncode == 0 and conf["voiceBase"].endswith("/audio/")
        detail = {"bytes": len(script.encode()), "nodeStderr": node.stderr.strip(), "voiceBase": conf["voiceBase"]}
    except Exception as exc:
        ok, detail = False, {"error": str(exc)}
    report.add("integration 构建产物非空、JavaScript 语法通过且 voiceBase 指向 audio/", ok, **detail)

    # 2. 切片标记。
    html = conf["html"]
    markers = all(token in html for token in ('id="stage"', 'id="startup"', 'class="credit"'))
    root_created = 'stepchan-root' in project_source("integration/embed/board.js")
    no_demo = 'class="wb__log"' not in html and 'id="workbench"' not in html
    replay_once = html.count('id="startupReplay"') == 1
    report.add("integration 切片保留舞台/启动/署名，排除演示工作台且重播按钮恰好一个",
               markers and root_created and no_demo and replay_once,
               markers=markers, rootCreated=root_created, noDemoWorkbench=no_demo,
               replayCount=html.count('id="startupReplay"'))

    # 3. meta schema。
    expected = {"stepFigureMeta", "stepFaceMeta", "stepPullMeta", "stepThinkMeta", "stepDoneMeta", "stepErrorMeta"}
    metas = conf["metas"]
    schema_ok = set(metas) == expected and all(
        isinstance(m.get("frame"), dict) and isinstance(m.get("figure"), dict)
        and {"w", "h", "fps", "frames"} <= set(m["frame"]) for m in metas.values())
    loop_ok = metas["stepFigureMeta"].get("loopMode") == "pingpong" and metas["stepThinkMeta"].get("loopMode") == "pingpong"
    report.add("integration 六份元数据 schema 完整，idle/think 标明 pingpong", schema_ok and loop_ok,
               names=sorted(metas), loopModes={k: v.get("loopMode") for k, v in metas.items()})

    # 4. 无相对资产。
    relative = []
    for label, text in (("html", conf["html"]), ("css", conf["css"]), ("panelJs", conf["panelJs"]), ("startupJs", conf["startupJs"])):
        if re.search(r'(?:src|href)="assets/', text) or re.search(r'url\([\'\"]?assets/', text) or "`assets/" in text:
            relative.append(label)
    report.add("integration 注入 HTML/CSS/JS 不残留相对 assets/ 地址", not relative, relative=relative)

    # 5. CSS 作用域。
    css = conf["css"]
    unscoped = re.findall(r"(?:^|\n)\s*(?:html|body)(?:\s*[{,])", css)
    scoped = "#stepchan-root" in css and ".is-starting #stepchan-root" in css
    report.add("integration 原型 CSS 全部收进 #stepchan-root，宿主基础选择器被剔除",
               scoped and not unscoped, scoped=scoped, unscoped=unscoped[:10])

    # 6. 占位符一次。
    board_js = project_source("integration/embed/board.js")
    count = board_js.count("__STEPCHAN_CONF__")
    report.add("integration __STEPCHAN_CONF__ 在模板中恰好一次且构建后无残留",
               count == 1 and "__STEPCHAN_CONF__" not in script, count=count)

    # 7. 公开 API。
    panel_js, startup_js = conf["panelJs"], conf["startupJs"]
    api_ok = all(token in panel_js for token in ("window.stepStage =", "setState", "displayMeta", "displayRect", "dispose"))
    api_ok = api_ok and all(token in startup_js for token in ("window.stepStartup =", "protocolStep", "milestones", "voiceAt", "dispose"))
    api_ok = api_ok and all(token in panel_js for token in ("window.stepVoice =", "lastPlayed", "lastResult"))
    api_ok = api_ok and "window.__stepChan" in board_js
    report.add("integration stepStage/stepStartup/stepVoice/__stepChan 公开 API 齐全", api_ok)

    # 8. teardown 清单。
    teardown_tokens = ("data-stepchan-cover", "inert", "is-starting", "theme", "--stepchan-chat-w", "--stepchan-gap-left")
    board_ok = all(token in board_js for token in teardown_tokens)
    dispose_ok = all(token in panel_js for token in ("events.abort()", "cancelAnimationFrame", "resident.pause()"))
    startup_dispose = all(token in startup_js for token in ("events.abort()", "clearTimers()", "cancelAnimations()", "resetMedia()"))
    report.add("integration teardown 归还黑幕/inert/主题/布局，三层 dispose 停帧停监听停媒体",
               board_ok and dispose_ok and startup_dispose,
               board=board_ok, stage=dispose_ok, startup=startup_dispose)
