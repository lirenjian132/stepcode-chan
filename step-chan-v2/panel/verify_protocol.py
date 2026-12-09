"""五步访问协议、启动运动与协议反面对照。"""
from __future__ import annotations

import base64
import io
import time

import numpy as np
from PIL import Image
from playwright.sync_api import TimeoutError as PWTimeout

from verify_core import (
    PROTOCOL_PROBE, Report, Watcher, element_pixels, live_erode, live_fit, open_settled,
    replace_required, route_patches, screencast, screenshot, source, two_frames,
)


BRIDGE_RECORDER = """() => {
  window.__bridgeTiming = { animations: [], shownAt: null, hiddenAt: null, initialHidden: null };
  const nativeAnimate = Element.prototype.animate;
  Element.prototype.animate = function (frames, options) {
    const anim = nativeAnimate.call(this, frames, options);
    if (this.id === 'startupBridge') {
      const record = {
        createdAt: performance.now(), duration: Number(options && options.duration),
        finishedAt: null, cancelledAt: null, progress: null,
      };
      window.__bridgeTiming.animations.push(record);
      anim.addEventListener('finish', () => {
        record.finishedAt = performance.now();
        record.progress = anim.effect.getComputedTiming().progress;
      });
      anim.addEventListener('cancel', () => { record.cancelledAt = performance.now(); });
    }
    return anim;
  };
  addEventListener('DOMContentLoaded', () => {
    const bridge = document.querySelector('#startupBridge');
    if (!bridge) return;
    window.__bridgeTiming.initialHidden = bridge.hidden;
    new MutationObserver(() => {
      if (!bridge.hidden && window.__bridgeTiming.shownAt === null) {
        window.__bridgeTiming.shownAt = performance.now();
      }
      if (bridge.hidden && window.__bridgeTiming.shownAt !== null && window.__bridgeTiming.hiddenAt === null) {
        window.__bridgeTiming.hiddenAt = performance.now();
      }
    }).observe(bridge, { attributes: true, attributeFilter: ['hidden'] });
  }, { once: true });
}"""


def new_startup_page(browser, url, watch: Watcher, *, patches=None, reduced=False, extra_init=None):
    context = browser.new_context(viewport={"width": 1440, "height": 900},
                                  reduced_motion="reduce" if reduced else "no-preference")
    page = watch.watch(context.new_page())
    if extra_init:
        page.add_init_script(f"({extra_init})()")
    route_patches(page, patches)
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function("() => window.stepStartup && window.stepStartup.startedAt", timeout=10000, polling="raf")
    return context, page


def wait_step(page, index, timeout=12000):
    page.wait_for_function("(i) => window.stepStartup.protocolStep === i", arg=index, timeout=timeout, polling="raf")


def wait_finished(page, timeout=35000):
    page.wait_for_function("() => window.stepStartup.finishedAt > 0 && !window.stepStartup.running",
                           timeout=timeout, polling="raf")
    return page.evaluate(PROTOCOL_PROBE)


def milestone(info, name, **fields):
    return next((m for m in info["milestones"] if m["name"] == name
                 and all(m.get(k) == v for k, v in fields.items())), None)


def sequence_ok(info):
    steps = [m for m in info["milestones"] if m["name"] == "step"]
    if [m.get("index") for m in steps] != [0, 1, 2, 3, 4]:
        return False
    names = [m["name"] for m in info["milestones"]]
    required = ["authorized", "voice", "reveal", "handoff", "welcome", "workbench", "finished"]
    positions = [names.index(name) if name in names else -1 for name in required]
    return all(p >= 0 for p in positions) and positions == sorted(positions)


def final_ok(info):
    return (not info["running"] and info["startupHidden"] and not info["starting"]
            and not info["workbenchInert"] and info["voidOpacity"] <= .01
            and info["figureOpacity"] >= .99 and info["workbenchOpacity"] >= .99)


def voice_gate_ok(info):
    at = info["voiceAt"]
    auth = milestone(info, "authorized")
    voice1 = milestone(info, "voice", file="startup-1")
    voice2 = milestone(info, "voice", file="startup-2")
    voice3 = milestone(info, "voice", file="startup-3")
    step1 = milestone(info, "step", index=1)
    step4 = milestone(info, "step", index=4)
    reveal = milestone(info, "reveal")
    handoff = milestone(info, "handoff")
    if not all((auth, voice1, voice2, voice3, step1, step4, reveal, handoff)):
        return False
    t = info.get("T") or {}
    voice3_ms = 3112.083
    return (auth["at"] <= at.get("startup-1", -1) < step1["at"]
            and at.get("startup-2", -1) < step4["at"]
            and at.get("startup-3", -1) < reveal["at"] < handoff["at"]
            and handoff["at"] >= at.get("startup-3", 0) + voice3_ms - 80)


def unauthorized_probe(browser, url, watch, patches=None):
    context, page = new_startup_page(browser, url, watch, patches=patches)
    try:
        wait_step(page, 0)
        page.wait_for_timeout(650)
        info = page.evaluate(PROTOCOL_PROBE)
        held = info["protocolStep"] == 0 and not info["authorized"]
        guards = [info["starting"], info["workbenchInert"], info["phase"] == "protocol"]
        page.evaluate("window.stepStartup.finalState()")
        final = page.evaluate(PROTOCOL_PROBE)
        return {"target": held, "guards": guards + [final_ok(final)], "info": info, "final": final}
    finally:
        context.close()
        watch.clear()


def ghost_probe(browser, url, watch, patches=None):
    context, page = new_startup_page(browser, url, watch, patches=patches)
    try:
        wait_step(page, 0)
        page.evaluate("window.stepStartup.finalState()")
        before = page.evaluate(PROTOCOL_PROBE)
        page.wait_for_timeout(2600)
        after = page.evaluate(PROTOCOL_PROBE)
        stable = before["milestones"] == after["milestones"] and before["runId"] == after["runId"]
        return {"target": stable, "guards": [final_ok(before)], "before": before, "after": after}
    finally:
        context.close()
        watch.clear()


def replay_probe(browser, url, watch, patches=None):
    context, page = new_startup_page(browser, url, watch, patches=patches)
    try:
        wait_step(page, 0)
        before = page.evaluate(PROTOCOL_PROBE)
        page.evaluate("window.stepStartup.start()")
        after = page.evaluate(PROTOCOL_PROBE)
        reset = after["runId"] == before["runId"] + 1 and after["milestones"] == [] and not after["authorized"]
        page.evaluate("window.stepStartup.finalState()")
        final = page.evaluate(PROTOCOL_PROBE)
        return {"target": reset, "guards": [final_ok(final), after["startedAt"] >= before["startedAt"]],
                "before": before, "after": after, "final": final}
    finally:
        context.close()
        watch.clear()


def granted_replay_probe(browser, url, watch, patches=None):
    context, page = new_startup_page(browser, url, watch, patches=patches)
    try:
        wait_step(page, 0)
        initial = page.evaluate(PROTOCOL_PROBE)
        page.click("#startupGrant")
        page.wait_for_function("() => window.stepStartup.milestones.some((m) => m.name === 'authorized')",
                               timeout=3000, polling="raf")
        granted = page.evaluate(PROTOCOL_PROBE)
        page.click("#startupSkip")
        skipped = page.evaluate(PROTOCOL_PROBE)
        page.click("#startupReplay")
        after = page.evaluate(PROTOCOL_PROBE)
        reset_ok = (after["runId"] == skipped["runId"] + 1 and after["milestones"] == []
                    and not after["authorized"] and after["protocolStep"] == -1)
        text_ok = after["grantText"] == "授予访问权限" and after["grantCode"] == "GRANT ACCESS"
        page.evaluate("window.stepStartup.finalState()")
        final = page.evaluate(PROTOCOL_PROBE)
        guards = [final_ok(final), reset_ok, skipped["startupHidden"],
                  initial["grantText"] == "授予访问权限" and initial["grantCode"] == "GRANT ACCESS",
                  granted["authorized"] and granted["grantText"] == "权限已授予"
                  and granted["grantCode"] == "ACCESS GRANTED"]
        return {"target": reset_ok and text_ok, "resetOk": reset_ok, "textOk": text_ok,
                "guards": guards, "initial": initial, "granted": granted,
                "skipped": skipped, "after": after, "final": final}
    finally:
        context.close()
        watch.clear()


def bridge_glow_probe(browser, url, watch, patches=None):
    context, page = new_startup_page(browser, url, watch, patches=patches, extra_init=BRIDGE_RECORDER)
    try:
        wait_step(page, 0)
        page.click("#startupGrant")
        page.wait_for_function("""() => {
          const timing = window.__bridgeTiming;
          return timing && timing.shownAt !== null && timing.hiddenAt !== null
            && timing.animations.some((a) => a.finishedAt !== null || a.cancelledAt !== null);
        }""", timeout=30000, polling="raf")
        timing = page.evaluate("() => window.__bridgeTiming")
        page.evaluate("window.stepStartup.finalState()")
        final = page.evaluate(PROTOCOL_PROBE)
        records = timing["animations"]
        record = records[0] if len(records) == 1 else {}
        animation_ok = (len(records) == 1 and record.get("duration") == 220
                        and record.get("finishedAt") is not None and record.get("cancelledAt") is None
                        and (record.get("progress") or 0) >= .999)
        lifecycle_ok = (timing["shownAt"] is not None and timing["hiddenAt"] is not None
                        and timing["shownAt"] <= timing["hiddenAt"])
        target = bool(animation_ok and lifecycle_ok and record["finishedAt"] <= timing["hiddenAt"] + 1)
        return {"target": target, "animationOk": animation_ok, "lifecycleOk": lifecycle_ok,
                "guards": [final_ok(final)], "timing": timing, "final": final}
    finally:
        context.close()
        watch.clear()


def protocol(browser, url, watch: Watcher, report: Report):
    watch.clear()

    # 1. 初始协议态。
    context, page = new_startup_page(browser, url, watch)
    try:
        wait_step(page, 0)
        initial = page.evaluate(PROTOCOL_PROBE)
        ok = (initial["protocolStep"] == 0 and initial["number"] == "01 / 05"
              and initial["title"] == "需要访问许可" and initial["code"] == "AUTHORIZATION"
              and not initial["grantHidden"] and not initial["authorized"]
              and initial["steps"][0]["active"] and not any(s["done"] for s in initial["steps"]))
        report.add("protocol 初始为第 1 步「需要访问许可」，授权按钮可见且未授权", ok, info=initial)
    finally:
        context.close()
        watch.clear()

    # 2/3/7/10/12. 一次自然运行同时取五步顺序、真实像素、终态、黑幕生命周期和语音门控。
    context, page = new_startup_page(browser, url, watch)
    try:
        page.wait_for_function("() => window.stepStartup && window.stepStartup.startedAt", timeout=10000)
        page.evaluate("window.stepStartup.start()")
        page.wait_for_function("() => window.stepStartup.T && document.querySelector('#startup').dataset.phase === 'boot'",
                               timeout=3000, polling="raf")
        page.wait_for_timeout(280)
        mark_pixels = element_pixels(page, "#startupMark", "protocol/mark", threshold=70)
        wait_step(page, 0)
        protocol_pixels = element_pixels(page, "#startupProtocol", "protocol/step-1", threshold=70)
        during = page.evaluate(PROTOCOL_PROBE)
        page.click("#startupGrant")
        page.wait_for_function("() => window.stepStartup.welcomeAt > 0", timeout=30000, polling="raf")
        page.wait_for_timeout(260)
        welcome_pixels = element_pixels(page, "#startupWelcome", "protocol/welcome", threshold=70)
        natural = wait_finished(page)
        natural["T"] = page.evaluate("() => ({ ...window.stepStartup.T })")

        report.add("protocol 五步严格按 0→1→2→3→4 推进，授权、语音、揭幕、欢迎、工作台、交棒、结束里程碑齐全且有序",
                   sequence_ok(natural), milestones=natural["milestones"])
        report.add("protocol 新字标、协议文案与欢迎语都有真实亮像素",
                   mark_pixels["ok"] and protocol_pixels["ok"] and welcome_pixels["ok"],
                   mark=mark_pixels, protocol=protocol_pixels, welcome=welcome_pixels)
        report.add("protocol 自然终态撤黑幕、显示角色与工作台并解除 inert", final_ok(natural), info=natural)
        lifecycle = (during["starting"] and during["workbenchInert"] and during["voidOpacity"] >= .99
                     and during["figureOpacity"] <= .01 and during["workbenchOpacity"] <= .01
                     and not natural["starting"] and not natural["workbenchInert"]
                     and natural["voidOpacity"] <= .01 and natural["figureOpacity"] >= .99)
        report.add("protocol 启动期 inert/黑幕/角色隐藏生命周期完整，结束后全部还原", lifecycle,
                   during=during, after=natural)
        report.add("protocol 语音门控与晚到事件顺序正确，交棒不早于第三句结束", voice_gate_ok(natural),
                   voiceAt=natural["voiceAt"], milestones=natural["milestones"], T=natural["T"])
    finally:
        context.close()
        watch.clear()

    # 4. 未授权不推进。
    context, page = new_startup_page(browser, url, watch)
    try:
        wait_step(page, 0)
        page.wait_for_timeout(650)
        info = page.evaluate(PROTOCOL_PROBE)
        ok = info["protocolStep"] == 0 and not info["authorized"] and len(info["milestones"]) == 1
        report.add("protocol 授权窗口内未操作时停在第 1 步，不提前推进", ok, info=info)
    finally:
        context.close()
        watch.clear()

    # 5. 授权只发生一次。
    context, page = new_startup_page(browser, url, watch)
    try:
        wait_step(page, 0)
        page.evaluate("""() => {
          const b = document.querySelector('#startupGrant');
          b.click(); b.click(); b.click();
          dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
          dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
        }""")
        page.wait_for_function("() => window.stepStartup.milestones.some((m) => m.name === 'authorized')",
                               timeout=3000, polling="raf")
        info = page.evaluate(PROTOCOL_PROBE)
        count = sum(m["name"] == "authorized" for m in info["milestones"])
        report.add("protocol 按钮连点与 Enter/Space 重复授权只记录一次", count == 1 and info["authorized"],
                   count=count, info=info)
        page.evaluate("window.stepStartup.finalState()")
    finally:
        context.close()
        watch.clear()

    # 6/11. 跳过、重播、结束都作废旧定时器；结束后没有幽灵推进。
    context, page = new_startup_page(browser, url, watch)
    try:
        wait_step(page, 0)
        page.click("#startupSkip")
        skipped = page.evaluate(PROTOCOL_PROBE)
        page.wait_for_timeout(2600)
        after_skip = page.evaluate(PROTOCOL_PROBE)
        skip_stable = skipped["milestones"] == after_skip["milestones"] and skipped["runId"] == after_skip["runId"]
        page.click("#startupReplay")
        replayed = page.evaluate(PROTOCOL_PROBE)
        reset = (replayed["runId"] == skipped["runId"] + 1 and replayed["milestones"] == []
                 and not replayed["authorized"] and replayed["protocolStep"] == -1)
        wait_step(page, 0)
        page.evaluate("window.stepStartup.finalState()")
        ended = page.evaluate(PROTOCOL_PROBE)
        page.wait_for_timeout(2500)
        after_end = page.evaluate(PROTOCOL_PROBE)
        no_ghost = ended["milestones"] == after_end["milestones"] and ended["runId"] == after_end["runId"]
        report.add("protocol 跳过、重播与结束作废旧定时器，runId 复位",
                   skip_stable and reset,
                   skipped=skipped, afterSkip=after_skip, replayed=replayed)
        report.add("protocol 结束后没有幽灵定时器继续推进", no_ghost,
                   ended=ended, afterEnd=after_end)
    finally:
        context.close()
        watch.clear()

    # 8. 键盘与焦点。
    context, page = new_startup_page(browser, url, watch)
    try:
        wait_step(page, 0)
        page.focus("#startupSkip")
        page.keyboard.press("Escape")
        escaped = page.evaluate(PROTOCOL_PROBE)
        focus_ok = escaped["startupHidden"] and escaped["activeElement"] == "startupReplay"
        page.evaluate("window.stepStartup.start()")
        wait_step(page, 0)
        page.evaluate("""() => {
          const input = document.querySelector('.wb__input input');
          input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
          input.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
        }""")
        input_hold = page.evaluate(PROTOCOL_PROBE)
        # 规格要求输入框内按键不跳过；当前实现若在这里失败，应由产品侧修复。
        input_ok = input_hold["running"] and not input_hold["startupHidden"]
        page.focus("#startupGrant")
        page.keyboard.press("Enter")
        granted = page.evaluate(PROTOCOL_PROBE)
        button_ok = granted["running"] and granted["authorized"] and not granted["startupHidden"]
        report.add("protocol 跳过焦点落到重播按钮，输入框按键不误杀，按钮 Enter 只授权不跳过",
                   focus_ok and input_ok and button_ok,
                   escaped=escaped, inputHold=input_hold, granted=granted)
        page.evaluate("window.stepStartup.finalState()")
    finally:
        context.close()
        watch.clear()

    # 9. start() 的同步复位读数。
    context, page = new_startup_page(browser, url, watch)
    try:
        wait_step(page, 0)
        before = page.evaluate(PROTOCOL_PROBE)
        after = page.evaluate("() => { window.stepStartup.start(); return window.stepStartup && Object.fromEntries(["
                              "'runId','startedAt','running','protocolStep','authorized','milestones'].map"
                              "(k => [k, k === 'milestones' ? window.stepStartup[k].slice() : window.stepStartup[k]])); }")
        # Object.fromEntries 的简写在上面刻意保持普通对象，避免把 getter 复制成一次性快照。
        ok = (after["runId"] == before["runId"] + 1 and after["milestones"] == []
              and not after["authorized"] and after["protocolStep"] == -1 and after["running"]
              and after["startedAt"] >= before["startedAt"])
        report.add("protocol start() 同步递增 runId、清空里程碑并复位授权状态", ok, before=before, after=after)
        page.evaluate("window.stepStartup.finalState()")
    finally:
        context.close()
        watch.clear()

    # 授权后再重播，第 1 步按钮必须同时恢复文案和未授权状态。
    replay_grant = granted_replay_probe(browser, url, watch)
    report.add("protocol 授权后重播恢复「授予访问权限 / GRANT ACCESS」且 authorized=false",
               replay_grant["target"], **replay_grant)

    # 反面对照：把 2.2 秒授权等待改成立即继续。目标「未授权不推进」必须失败，启动期黑幕与终态仍正常。
    startup = source("startup.js")
    auto = replace_required(
        startup,
        "      await Promise.race([new Promise((resolve) => { grantResolver = resolve; }), delay(T.authorize)]);",
        "      await delay(0);",
        "授权等待改为立即继续",
    )
    baseline = unauthorized_probe(browser, url, watch)
    control = unauthorized_probe(browser, url, watch, {"startup.js": auto})
    report.add("反面对照：取消 2.2 秒授权等待会未授权推进，但启动期黑幕与终态仍正常",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 反面对照：currentRun 不再核对世代，跳过后的旧协程继续写里程碑。
    ghost = replace_required(
        startup,
        "  function currentRun(id) {\n    return running && !disposed && id === runId;\n  }",
        "  function currentRun(id) {\n    return !disposed;\n  }",
        "当前世代检查失效",
    )
    baseline = ghost_probe(browser, url, watch)
    control = ghost_probe(browser, url, watch, {"startup.js": ghost})
    report.add("反面对照：世代检查失效后旧定时器产生幽灵推进，终态本身仍可建立",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 反面对照：重播不清里程碑。只有复位目标失败，runId 与终态仍正常。
    replay = replace_required(startup, "    milestones = [];", "    milestones = milestones.slice();", "重播不清里程碑")
    baseline = replay_probe(browser, url, watch)
    control = replay_probe(browser, url, watch, {"startup.js": replay})
    report.add("反面对照：重播保留旧里程碑时复位断言失败，runId 与终态仍正常",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 反面对照：只在重播监听器里恢复成已授权文案，授权状态与复位逻辑保持正常。
    replay_copy = replace_required(
        startup,
        '  replay.addEventListener("click", () => {\n    start();\n    if (running) skip.focus({ preventScroll: true });\n  }, { signal: events.signal });',
        '  replay.addEventListener("click", () => {\n    start();\n    grantButton.querySelector("span").textContent = "权限已授予";\n    grantButton.querySelector("small").textContent = "ACCESS GRANTED";\n    if (running) skip.focus({ preventScroll: true });\n  }, { signal: events.signal });',
        "重播后授权按钮文案不恢复",
    )
    baseline = granted_replay_probe(browser, url, watch)
    control = granted_replay_probe(browser, url, watch, {"startup.js": replay_copy})
    report.add("反面对照：重播后按钮文案停在已授权状态时只有文案断言失败，授权复位与终态仍正常",
               baseline["target"] and not control["target"] and not control["textOk"]
               and control["resetOk"] and all(control["guards"]),
               baseline=baseline, control=control)

    # 交棒柔光必须走完 220ms；用动画 finish 与 hidden 变更的同页记录判定，不按墙钟追帧。
    bridge = bridge_glow_probe(browser, url, watch)
    report.add("protocol 交棒柔光 220ms 动画完整淡出后才隐藏", bridge["target"], **bridge)
    early_bridge = replace_required(
        startup,
        '  addEventListener("resize", () => {\n    if (!running) return;\n    const id = runId;',
        '''  new MutationObserver(() => {
    if (!bridge.hidden && running) {
      delay(HANDOFF).then(() => { if (currentRun(runId)) bridge.hidden = true; });
    }
  }).observe(bridge, { attributes: true, attributeFilter: ["hidden"] });

  addEventListener("resize", () => {
    if (!running) return;
    const id = runId;''',
        "交棒柔光按交棒本体时长提前隐藏",
    )
    baseline = bridge
    control = bridge_glow_probe(browser, url, watch, {"startup.js": early_bridge})
    report.add("反面对照：交棒柔光提前隐藏时动画仍走完，只有隐藏时机断言失败",
               baseline["target"] and not control["target"] and control["animationOk"]
               and control["lifecycleOk"] and all(control["guards"]),
               baseline=baseline, control=control)


def protocol_late(browser, url, watch: Watcher, report: Report):
    """--late：授权与晚到事件的最小子集，不复活旧拉远时间线。"""
    watch.clear()
    context, page = new_startup_page(browser, url, watch)
    try:
        wait_step(page, 0)
        page.wait_for_timeout(500)
        initial = page.evaluate(PROTOCOL_PROBE)
        report.add("late 授权前仍停在第 1 步", initial["protocolStep"] == 0 and not initial["authorized"], info=initial)
        page.click("#startupGrant")
        page.wait_for_function("() => window.stepStartup.milestones.some((m) => m.name === 'authorized')",
                               timeout=3000, polling="raf")
        authorized = page.evaluate(PROTOCOL_PROBE)
        report.add("late 手动授权只记录一次", sum(m["name"] == "authorized" for m in authorized["milestones"]) == 1,
                   info=authorized)
        final = wait_finished(page)
        final["T"] = page.evaluate("() => ({ ...window.stepStartup.T })")
        report.add("late 第三句语音结束后才交棒，欢迎与工作台里程碑完整", voice_gate_ok(final) and sequence_ok(final),
                   info=final)
    finally:
        context.close()
        watch.clear()


MOTION_RECORDER = """() => {
  window.__motionSamples = [];
  let stopped = false;
  const read = (ts) => {
    if (stopped) return;
    const api = window.stepStartup;
    if (api && api.finishedAt) { stopped = true; return; }
    const op = (sel) => Number(getComputedStyle(document.querySelector(sel)).opacity);
    const progress = document.querySelector('#protocolProgress');
    window.__motionSamples.push({ ts, phase: document.querySelector('#startup').dataset.phase,
      startup: op('#startup'), figure: op('#figure'), workbench: op('#workbench'),
      face: op('#startupFace'), pull: op('#startupPull'), welcome: op('#startupWelcome'),
      progress: progress ? parseFloat(getComputedStyle(progress).width) : 0,
      runId: api ? api.runId : -1 });
    requestAnimationFrame(read);
  };
  requestAnimationFrame(read);
}"""

LIVE_BUSY_INIT = """(ms) => {
  window.__busy = true;
  const tick = () => {
    if (!window.__busy) return;
    const until = performance.now() + ms;
    while (performance.now() < until) {}
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}"""

# 扫描光带是角色媒体之上的独立装饰，不属于状态层交叉淡化；它扫过同一矩形时会把时间残差混进端点连线测量。
COMPOSITOR_STILL_CSS = ".holo__scan{display:none!important}"


def motion_samples_ok(samples):
    if not samples:
        return {"ok": False, "reason": "no samples"}
    startup = [s["startup"] for s in samples]
    figure = [s["figure"] for s in samples]
    workbench = [s["workbench"] for s in samples]
    progress_samples = [s for s in samples if s["phase"] not in ("boot", "scan")]
    progress = [s["progress"] for s in progress_samples]
    monotone = all(b >= a - .02 for a, b in zip(figure, figure[1:]))
    monotone = monotone and all(b >= a - .02 for a, b in zip(workbench, workbench[1:]))
    monotone = monotone and all(b >= a - .02 for a, b in zip(progress, progress[1:]))
    startup_monotone = all(b <= a + .02 for a, b in zip(startup, startup[1:]))
    coverage = min(max(s["startup"], s["figure"], s["workbench"]) for s in samples)
    return {"ok": monotone and startup_monotone and coverage >= .05,
            "monotone": monotone, "startupMonotone": startup_monotone,
            "minCoverage": round(coverage, 4), "samples": len(samples)}


def screencast_motion_ok(frames):
    if len(frames) < 10:
        return {"ok": False, "reason": "frames too few", "frames": len(frames)}
    arrays = [np.asarray(Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB").resize((360, 225))).astype(np.float32)
              for _, data in frames]
    means = [float(a.mean()) for a in arrays]
    mad = [float(np.abs(b - a).mean()) for a, b in zip(arrays, arrays[1:])]
    return {"ok": min(means) > 2 and max(mad) < 35,
            "frames": len(arrays), "minMean": round(min(means), 3), "maxMad": round(max(mad), 3)}


def workbench_pixel_diff(page):
    before = screenshot(page, "motion/workbench-visible")
    rect = page.evaluate("() => { const r = document.querySelector('#workbench').getBoundingClientRect(); return {l:r.left,t:r.top,r:r.right,b:r.bottom}; }")
    page.evaluate("() => { document.querySelector('#workbench').style.visibility = 'hidden'; }")
    two_frames(page)
    after = screenshot(page, "motion/workbench-hidden")
    page.evaluate("() => { document.querySelector('#workbench').style.removeProperty('visibility'); }")
    a = np.asarray(Image.open(before).convert("RGB")).astype(np.int16)
    b = np.asarray(Image.open(after).convert("RGB")).astype(np.int16)
    x0, y0 = max(0, int(rect["l"])), max(0, int(rect["t"]))
    x1, y1 = min(a.shape[1], int(rect["r"])), min(a.shape[0], int(rect["b"]))
    changed = int((np.abs(a[y0:y1, x0:x1] - b[y0:y1, x0:x1]).max(axis=2) > 8).sum())
    return {"changed": changed, "ok": changed > 1000, "rect": rect,
            "paths": [str(before), str(after)]}


def compositor_probe(browser, url, watch, *, patches=None, busy_ms=0):
    """真实出帧：冻住端点，量待机↔思考淡出每一帧是否落在端点连线上。"""
    extra_init = None
    if busy_ms:
        extra_init = f"({LIVE_BUSY_INIT})({busy_ms})"
    context, page = open_settled(browser, url, watch, patches=patches, extra_init=extra_init)
    cdp = None
    try:
        # 只量状态层与常驻角色的真实合成；持续移动的全息扫描光带留在画面里会污染端点连线残差。
        page.add_style_tag(content=COMPOSITOR_STILL_CSS)
        # 出帧要是整幅 1440×900；默认 Chrome 内容区比视口矮，先补工具栏高度。
        probe_context = browser.new_context(no_viewport=True)
        probe_page = probe_context.new_page()
        chrome_h = probe_page.evaluate("() => outerHeight - innerHeight")
        probe_context.close()
        window = context.new_cdp_session(page)
        window_id = window.send("Browser.getWindowForTarget")["windowId"]
        window.send("Browser.setWindowBounds", {"windowId": window_id,
                                                "bounds": {"width": 1440, "height": 900 + chrome_h}})
        page.wait_for_timeout(250)
        page.evaluate("window.stepStage.setState('think')")
        page.wait_for_function("""() => {
          const el = document.querySelector('.stage__clip[data-state=think]');
          return el && !el.hidden && Number(getComputedStyle(el).opacity) >= .999;
        }""", timeout=8000, polling="raf")
        page.evaluate("""() => {
          document.querySelector('#figureVideo').pause();
          document.querySelector('.stage__clip[data-state=think] video').pause();
        }""")
        info = page.evaluate("""() => {
          const canvasOf = (source, w, h) => {
            const c = document.createElement('canvas'); c.width = w; c.height = h;
            c.getContext('2d').drawImage(source, 0, 0, w, h);
            return c.toDataURL('image/png').split(',')[1];
          };
          const v = document.querySelector('#figureVideo');
          const think = document.querySelector('.stage__clip[data-state=think] canvas');
          const r = v.getBoundingClientRect();
          return { resident: canvasOf(v, v.videoWidth, v.videoHeight), think: think.toDataURL('image/png').split(',')[1],
            rect: { l:r.left, t:r.top, r:r.right, b:r.bottom } };
        }""")
        holder = []
        cdp = context.new_cdp_session(page)

        def on_frame(event):
            holder.append((float(event["metadata"]["timestamp"]), event["data"]))
            cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})

        cdp.on("Page.screencastFrame", on_frame)
        cdp.send("Page.startScreencast", {"format": "png", "maxWidth": 1440, "maxHeight": 900, "everyNthFrame": 1})
        page.wait_for_timeout(300)
        click_at = page.evaluate("""() => {
          const at = performance.now(); document.querySelector(".wb__state[data-state='idle']").click(); return at;
        }""")
        origin = page.evaluate("() => performance.timeOrigin")
        page.wait_for_timeout(950)
        cdp.send("Page.stopScreencast")
        frames = sorted(holder, key=lambda item: item[0])
        r = info["rect"]
        x0, y0 = int(round(r["l"])), int(round(r["t"]))
        x1, y1 = int(round(r["r"])), int(round(r["b"]))
        shots = []
        for ts, data in frames:
            image = np.asarray(Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB"))
            if image.shape[:2] != (900, 1440):
                raise RuntimeError(f"合成器出帧不是 1440×900：{image.shape[1]}×{image.shape[0]}")
            shots.append((ts * 1000 - (origin + click_at), image[y0:y1, x0:x1].astype(np.float32)))
        pre = [f for t, f in shots if t < -20]
        post = [f for t, f in shots if t > 700]
        if len(pre) < 3 or len(post) < 3:
            return {"ok": False, "reason": "endpoint frames too few", "pre": len(pre), "post": len(post)}
        start, end = np.mean(pre, axis=0), np.mean(post, axis=0)
        alpha_a = np.asarray(Image.open(io.BytesIO(base64.b64decode(info["resident"]))).convert("RGBA").getchannel("A").resize((x1 - x0, y1 - y0), Image.BILINEAR)) >= 255
        alpha_b = np.asarray(Image.open(io.BytesIO(base64.b64decode(info["think"]))).convert("RGBA").getchannel("A").resize((x1 - x0, y1 - y0), Image.BILINEAR)) >= 255
        mask = live_erode(alpha_a & alpha_b)
        rows = []
        for t, frame in shots:
            if -20 <= t < 700:
                a, residual, share = live_fit(frame, start, end, mask)
                rows.append({"ms": round(t), "a": round(a, 4), "residual": round(residual, 3), "share": round(share, 4)})
        core = [row for row in rows if .05 <= row["a"] <= .95]
        max_res = max((row["residual"] for row in rows), default=None)
        max_share = max((abs(row["share"]) for row in rows), default=None)
        monotone = all(b["a"] >= a["a"] - .04 for a, b in zip(rows, rows[1:]))
        scene = bool(mask.sum() > 1000 and len(core) >= 8 and rows and rows[-1]["a"] >= .97
                     and min((row["a"] for row in rows[:3]), default=1) <= .3)
        result = {"ok": scene and monotone and max_res is not None and max_res <= 3 and max_share <= .03,
                  "scene": scene, "monotone": monotone, "maskPixels": int(mask.sum()),
                  "coreFrames": len(core), "maxResidual": max_res, "maxShareError": max_share, "frames": rows}
        if mask.any():
            clean = live_fit(.5 * start + .5 * end, start, end, mask)
            over = live_fit(.5 * start + .5 * end + .06 * start, start, end, mask)
            under = live_fit(.5 * start + .5 * end - .06 * start, start, end, mask)
            s, e = start[mask], end[mask]
            d = e - s
            collinear = float((s * d).sum() ** 2 / max(float((s * s).sum()) * float((d * d).sum()), 1e-9))
            result["selfcheck"] = {"cleanResidual": round(clean[1], 3), "cleanShare": round(clean[2], 4),
                                   "overResidual": round(over[1], 3), "overShare": round(over[2], 4),
                                   "underResidual": round(under[1], 3), "underShare": round(under[2], 4),
                                   "collinearity": round(collinear, 4)}
            result["selfcheck"]["ok"] = (clean[1] <= .5 and abs(clean[2]) <= .01 and over[1] >= 3
                                         and over[2] >= .05 and under[1] >= 3 and under[2] <= -.05 and collinear <= .25)
        return result
    finally:
        if cdp is not None:
            try:
                cdp.send("Page.stopScreencast")
            except Exception:
                pass
        context.close()
        watch.clear()


def control_share_guard(page):
    """反面对照里证明主线程逐帧读数仍然互补；只有合成器出帧判据拦得住失去同步。"""
    from verify_state import RESIDENT_YIELD_INIT, wait_clip, yield_capture, yield_fadeout_analysis
    page.evaluate(RESIDENT_YIELD_INIT)
    page.evaluate("""() => {
      document.querySelector('#figureVideo').play().catch(() => {});
      window.stepStage.setState('think');
    }""")
    wait_clip(page, "think")
    records = yield_capture(page, [["end", False]], "idle")
    analysis = yield_fadeout_analysis(records["end"]["samples"])
    page.evaluate("() => { window.__busy = false; }")
    return analysis


def motion(browser, url, watch: Watcher, report: Report):
    watch.clear()
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page())
    page.add_init_script(f"({MOTION_RECORDER})()")
    try:
        page.goto(url, wait_until="load")
        page.wait_for_function("() => window.stepStartup && window.stepStartup.startedAt", timeout=10000)
        page.evaluate("window.stepStartup.start()")
        page.wait_for_function("() => document.querySelector('#startup').dataset.phase === 'boot'", timeout=3000, polling="raf")
        page.wait_for_timeout(280)
        mark_pixels = element_pixels(page, "#startupMark", "motion/mark", threshold=70)
        wait_step(page, 0)
        step1_pixels = element_pixels(page, "#startupProtocol", "motion/protocol-1", threshold=70)
        step1_title = page.evaluate("document.querySelector('#protocolTitle').textContent.trim()")
        wait_step(page, 2)
        step3_pixels = element_pixels(page, "#startupProtocol", "motion/protocol-3", threshold=70)
        step3_title = page.evaluate("document.querySelector('#protocolTitle').textContent.trim()")
        page.wait_for_function("() => window.stepStartup.milestones.some((m) => m.name === 'reveal')",
                               timeout=30000, polling="raf")
        page.wait_for_timeout(650)
        frames = screencast(page, context, duration_ms=6000, every_nth=2, max_width=720, max_height=450)
        wait_finished(page)
        motion_info = motion_samples_ok(page.evaluate("() => window.__motionSamples"))
        frame_info = screencast_motion_ok(frames)
        report.add("motion 揭幕后合成器出帧无黑屏或透明间隙", frame_info.get("minMean", 0) > 2,
                   **{k: v for k, v in frame_info.items() if k != "ok"})
        report.add("motion 揭幕后无意外硬切（相邻出帧差低于阈值）", frame_info.get("maxMad", 999) < 35,
                   **{k: v for k, v in frame_info.items() if k != "ok"})
        report.add("motion 角色/工作台/协议进度单调，启动层只淡出不回跳，全程至少一层可见",
                   motion_info["ok"], **{k: v for k, v in motion_info.items() if k != "ok"})
        report.add("motion 新开场字标有真实亮像素", mark_pixels["ok"],
                   **{k: v for k, v in mark_pixels.items() if k != "ok"})
        report.add("motion 第 1/3 步协议文案都有真实亮像素且内容确实切换",
                   step1_pixels["ok"] and step3_pixels["ok"] and step1_title != step3_title,
                   step1=step1_pixels, step3=step3_pixels, titles=[step1_title, step3_title])
        children = page.evaluate("""() => [...document.querySelectorAll('#workbench .wb__head, #workbench .wb__states, #workbench .wb__log .msg, #workbench .wb__input')]
          .map((el) => Number(getComputedStyle(el).opacity))""")
        pixel_diff = workbench_pixel_diff(page)
        report.add("motion 工作台 7 个子块全部显影，且截图差分证明工作台真实画出",
                   len(children) == 7 and all(o >= .99 for o in children) and pixel_diff["ok"],
                   children=children, pixels=pixel_diff)
    finally:
        context.close()
        watch.clear()

    # 故障过渡复用同一探针，避免另写一套会走散的断言。
    from verify_integration import failure_reveal_probe
    failure = failure_reveal_probe(browser, url, watch)
    report.add("motion 拉远故障时角色淡入揭幕，终态与交互保持", failure["target"] and all(failure["guards"]), **failure)

    # 合成器出帧与量具自检。
    live = compositor_probe(browser, url, watch)
    report.add("motion 真实出帧交叉淡化每一帧落在端点连线上，份额互补且量具自检通过",
               live["ok"] and live.get("selfcheck", {}).get("ok", False),
               **{k: v for k, v in live.items() if k != "ok"})

    # 反面对照：去掉份额同步动画，并在页面自己的帧回调之前每帧忙等 22ms。
    panel = source("panel.js")
    no_pair = replace_required(panel, "    pairResident(clip, duration);\n", "", "份额不配同步动画")
    baseline = compositor_probe(browser, url, watch, busy_ms=22)
    context, page = open_settled(browser, url, watch, patches={"panel.js": no_pair},
                                 extra_init=f"({LIVE_BUSY_INIT})(22)")
    try:
        # 先在同一页上量主线程读数：它应仍然互补。
        guard = control_share_guard(page)
        # 再开一个同样繁忙的页面量合成器出帧。
        control = compositor_probe(browser, url, watch, patches={"panel.js": no_pair}, busy_ms=22)
        report.add("反面对照：份额失去同步且主线程每帧忙等 22ms 时，出帧离开连线，但逐帧份额读数仍互补",
                   baseline["ok"] and control.get("scene") and control.get("maxResidual", 0) > 3 and guard["passed"],
                   baseline=baseline, control=control, mainThreadGuard=guard)
    finally:
        context.close()
        watch.clear()
