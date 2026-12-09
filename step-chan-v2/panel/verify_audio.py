"""正式配音：六条 Audio、协议门控、状态触发、停声与自动播放拒绝。"""
from __future__ import annotations

import json
import re
import wave

from verify_core import (
    AUDIO_RECORDER, AUDIO_SNAPSHOT, FILE_URL, PROJECT, Report, Watcher, open_settled,
    replace_required, route_patches, source, wait_stage,
)

STARTUP_VOICE_RECORDER = """() => {
  window.__voiceCalls = [];
  let voice = null;
  Object.defineProperty(window, 'stepVoice', {
    configurable: true,
    get() { return voice; },
    set(value) {
      voice = value;
      const play = value.play.bind(value);
      value.play = (name) => {
        const result = play(name);
        const startedAt = window.stepStartup ? window.stepStartup.startedAt : performance.now();
        window.__voiceCalls.push({ name, at: performance.now() - startedAt });
        return result;
      };
    },
  });
}"""


def startup_audio_page(browser, url, watch: Watcher, patches=None):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page(), real_audio=True)
    page.add_init_script(f"({AUDIO_RECORDER})()")
    page.add_init_script(f"({STARTUP_VOICE_RECORDER})()")
    route_patches(page, patches)
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function("() => window.stepStartup && window.stepVoice && window.__audioInstances.length === 6",
                           timeout=10000, polling="raf")
    return context, page


def wait_audio_playing(page, name, timeout=5000):
    page.wait_for_function(
        """name => {
          const audio = window.__audioInstances.find((item) => item.src.endsWith('/' + name + '.wav'));
          return audio && !audio.paused && audio.readyState >= 2 && audio.currentTime > .03;
        }""",
        arg=name,
        timeout=timeout,
        polling="raf",
    )


def startup_sequence_audio():
    """静态核对三条开机序列 WAV，不启动浏览器，也不依赖 ffmpeg。"""
    names = ["startup-1", "startup-2", "startup-3"]
    files = [f"startup-sequence/{name}.wav" for name in names]
    try:
        manifest = json.loads((PROJECT / "audio" / "manifest.json").read_text(encoding="utf-8"))
        startup = source("startup.js")
        match = re.search(r"\bvoice:\s*\[([^\]]+)\]", startup)
        expected_ms = [float(value.strip()) for value in match.group(1).split(",")] if match else []
        entries = manifest.get("startupSequence", [])
        manifest_ok = (manifest.get("sampleRate") == 24000 and manifest.get("channels") == 1
                       and [entry.get("name") for entry in entries] == names
                       and [entry.get("file") for entry in entries] == files and len(expected_ms) == 3)
        rows = []
        for index, (name, filename) in enumerate(zip(names, files)):
            row = {"name": name, "file": filename, "expectedMs": expected_ms[index] if index < len(expected_ms) else None}
            try:
                with wave.open(str(PROJECT / "audio" / filename), "rb") as wav:
                    row.update(sampleRate=wav.getframerate(), channels=wav.getnchannels(),
                               frames=wav.getnframes(), durationMs=round(wav.getnframes() / wav.getframerate() * 1000, 3))
                row["formatOk"] = row["sampleRate"] == 24000 and row["channels"] == 1
                row["durationOk"] = (row["expectedMs"] is not None
                                     and abs(row["durationMs"] - row["expectedMs"]) <= 30)
                row["ok"] = bool(manifest_ok and row["formatOk"] and row["durationOk"])
            except Exception as exc:
                row.update(formatOk=False, durationOk=False, ok=False, error=str(exc))
            rows.append(row)
        return {"manifestOk": manifest_ok, "expectedMs": expected_ms, "rows": rows,
                "ok": manifest_ok and len(rows) == 3 and all(row["ok"] for row in rows)}
    except Exception as exc:
        return {"manifestOk": False, "expectedMs": [], "rows": [], "ok": False, "error": str(exc)}


def skip_stop_probe(browser, url, watch, patches=None):
    context, page = startup_audio_page(browser, url, watch, patches=patches)
    try:
        page.wait_for_function("() => window.stepStartup.protocolStep === 0", timeout=10000, polling="raf")
        page.click("#startupGrant")
        page.wait_for_function("() => window.stepVoice.current === 'startup'", timeout=5000, polling="raf")
        page.click("#startupSkip")
        snap = page.evaluate(AUDIO_SNAPSHOT)
        stopped = snap["current"] is None and snap["lastResult"] == "stopped"
        guards = [page.evaluate("() => document.querySelector('#startup').hidden"),
                  page.evaluate("() => !document.querySelector('#workbench').inert"),
                  not snap["unhandled"]]
        return {"target": stopped, "guards": guards, "snapshot": snap}
    finally:
        context.close()
        watch.clear()


def audio(browser, url, watch: Watcher, report: Report):
    watch.clear()

    # 0. 三条开机序列素材的格式与时长先静态核对，避免浏览器里只听到声音却漏掉规格漂移。
    sequence = startup_sequence_audio()
    report.add("audio startup-sequence manifest 声明三条 24kHz 单声道 WAV 且顺序与 T.voice 对齐",
               sequence["manifestOk"], expectedMs=sequence["expectedMs"], error=sequence.get("error"))
    for row in sequence["rows"]:
        report.add(f"audio {row['name']} WAV 为 24kHz 单声道且时长与 startup.js T.voice 一致",
                   row["ok"], **{key: value for key, value in row.items() if key != "ok"})

    # 1. file:// 六条预加载，不设 crossOrigin。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page(), real_audio=True)
    page.add_init_script(f"({AUDIO_RECORDER})()")
    try:
        page.goto(FILE_URL, wait_until="load")
        page.wait_for_function("() => window.stepVoice && window.__audioInstances.length === 6", timeout=10000)
        info = page.evaluate(AUDIO_SNAPSHOT)
        srcs = [a["src"].split("?", 1)[0] for a in info["audios"]]
        expected = ("startup.wav", "startup-sequence/startup-1.wav", "startup-sequence/startup-2.wav",
                    "startup-sequence/startup-3.wav", "done.wav", "error.wav")
        ok = (len(srcs) == 6 and all(any(src.endswith("/audio/" + name) for src in srcs) for name in expected)
              and all(a["crossOrigin"] is None and a["preload"] == "auto" for a in info["audios"]))
        report.add("audio file:// 下六条 Audio 全部预加载，preload=auto 且不设 crossOrigin", ok, audios=info["audios"])
        page.evaluate("window.stepStartup.finalState()")
    finally:
        context.close()
        watch.clear()

    # 2. http(s) 六条预加载与只读公开读数。
    context, page = open_settled(browser, url, watch, real_audio=True, extra_init=f"({AUDIO_RECORDER})()")
    try:
        page.wait_for_function("() => window.__audioInstances.length === 6", timeout=10000)
        page.click(".wb__state[data-state='idle']")
        readonly = page.evaluate("""() => ['current', 'lastPlayed', 'lastResult'].every((name) => {
          const d = Object.getOwnPropertyDescriptor(window.stepVoice, name);
          return Boolean(d && typeof d.get === 'function' && !d.set);
        })""")
        info = page.evaluate(AUDIO_SNAPSHOT)
        ok = readonly and len(info["audios"]) == 6 and all(
            a["crossOrigin"] == "anonymous" and a["preload"] == "auto" for a in info["audios"])
        report.add("audio http(s) 下六条 Audio 预加载并设 anonymous，公开读数为只读 getter", ok,
                   readonly=readonly, audios=info["audios"])

        # 4. done/error 状态触发。
        page.evaluate("window.stepStage.setState('done')")
        done = page.evaluate(AUDIO_SNAPSHOT)
        wait_audio_playing(page, "done")
        page.evaluate("window.stepStage.setState('idle')")
        page.evaluate("window.stepStage.setState('error')")
        error = page.evaluate(AUDIO_SNAPSHOT)
        wait_audio_playing(page, "error")
        done_audio = next(a for a in done["audios"] if a["src"].endswith("/done.wav"))
        error_audio = next(a for a in error["audios"] if a["src"].endswith("/error.wav"))
        report.add("audio done/error 状态被接受时立即播放对应配音",
                   done["state"] == "done" and done["current"] == "done" and done["lastPlayed"] == "done"
                   and not done_audio["paused"] and error["state"] == "error" and error["current"] == "error"
                   and error["lastPlayed"] == "error" and not error_audio["paused"],
                   done=done, error=error)

        # 5. 自然 ended。先确认真实起播，避免快速连切触发 Chrome 的 AbortError。
        page.evaluate("window.stepStage.setState('idle')")
        page.evaluate("window.stepStage.setState('done')")
        wait_audio_playing(page, "done")
        page.wait_for_function("() => window.stepVoice.current === null && window.stepVoice.lastResult === 'ended'",
                               timeout=10000, polling="raf")
        ended = page.evaluate(AUDIO_SNAPSHOT)
        report.add("audio 配音自然播完记录 ended、清空 current 且无未处理拒绝",
                   ended["current"] is None and ended["lastPlayed"] == "done" and not ended["unhandled"], state=ended)

        # 6. NotAllowedError 静默。
        page.evaluate("window.stepStage.setState('idle')")
        page.evaluate("""() => {
          window.__unhandledRejections = [];
          const original = HTMLMediaElement.prototype.play;
          window.__restoreAudioPlay = () => { HTMLMediaElement.prototype.play = original; };
          HTMLMediaElement.prototype.play = function (...args) {
            if (/\\.wav(?:\\?|$)/.test(this.src)) return Promise.reject(new DOMException('blocked by audio test', 'NotAllowedError'));
            return original.apply(this, args);
          };
        }""")
        page.evaluate("window.stepStage.setState('done')")
        page.wait_for_function("() => window.stepVoice.lastResult === 'blocked'", timeout=3000, polling="raf")
        blocked = page.evaluate(AUDIO_SNAPSHOT)
        report.add("audio NotAllowedError 被记录为 blocked，状态仍接受且无未处理拒绝",
                   blocked["state"] == "done" and blocked["current"] is None and blocked["lastPlayed"] == "done"
                   and not blocked["unhandled"], state=blocked)
        page.evaluate("window.__restoreAudioPlay()")
        page.evaluate("window.stepStage.setState('idle')")

        # 7. 快速切换旧音先停。
        page.evaluate("""() => {
          window.stepStage.setState('done');
          window.stepStage.setState('error');
        }""")
        rapid = page.evaluate(AUDIO_SNAPSHOT)
        rapid_done = next(a for a in rapid["audios"] if a["src"].endswith("/done.wav"))
        report.add("audio done→error 快速切换时旧音先停，只保留新音",
                   rapid["state"] == "error" and rapid["current"] == "error" and rapid_done["paused"], state=rapid)

        # 7b. finalState/start/dispose 停声。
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
        report.add("audio finalState、重播 start、stepStage.dispose 都停声",
                   all(s["current"] is None and s["lastResult"] == "stopped" for s in (after_final, after_start, after_dispose))
                   and all(a["paused"] for a in after_dispose["audios"]),
                   finalState=after_final, start=after_start, dispose=after_dispose)
    finally:
        context.close()
        watch.clear()

    # 3. 开机协议三句配音与 lastPlayed 映射。
    context, page = startup_audio_page(browser, url, watch)
    try:
        page.wait_for_function("() => window.stepStartup.protocolStep === 0", timeout=10000, polling="raf")
        page.click("#startupGrant")
        page.wait_for_function("() => window.__voiceCalls.some((c) => c.name === 'startup-3')", timeout=20000, polling="raf")
        calls = page.evaluate("() => window.__voiceCalls.slice()")
        snap = page.evaluate(AUDIO_SNAPSHOT)
        names = [c["name"] for c in calls]
        ok = names[:3] == ["startup-1", "startup-2", "startup-3"] and snap["lastPlayed"] == "startup"
        report.add("audio 五步协议按顺序触发 startup-1/2/3，lastPlayed 对外统一映射为 startup",
                   ok, calls=calls, state=snap)
        page.evaluate("window.stepStartup.finalState()")
    finally:
        context.close()
        watch.clear()

    # 8. 缺视觉素材仍尝试配音。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = watch.watch(context.new_page(), real_audio=True)
    page.add_init_script(f"({AUDIO_RECORDER})()")
    page.route("**/assets/done.webm", lambda route: route.abort())
    try:
        page.goto(url, wait_until="load")
        wait_stage(page)
        page.evaluate("window.stepStartup.finalState()")
        page.click(".wb__state[data-state='idle']")
        page.evaluate("""() => {
          window.__missingClipPlay = null;
          const play = window.stepVoice.play.bind(window.stepVoice);
          window.stepVoice.play = (name) => { window.__missingClipPlay = name; return play(name); };
          window.stepStage.setState('done');
        }""")
        snap = page.evaluate(AUDIO_SNAPSHOT)
        attempted = page.evaluate("window.__missingClipPlay")
        report.add("audio done 视觉素材缺失时仍尝试配音，状态层照常进入 done",
                   attempted == "done" and snap["state"] == "done" and snap["lastPlayed"] == "done",
                   attempted=attempted, state=snap)
    finally:
        context.close()
        watch.clear()

    # 反面对照：finalState 不停声。跳过后的终态与交互仍正常，只有停声断言失败。
    startup = source("startup.js")
    no_stop = replace_required(
        startup,
        "    if (pullFailResolver) pullFailResolver();\n    if (window.stepVoice) window.stepVoice.stop();\n    Sfx.dispose();",
        "    if (pullFailResolver) pullFailResolver();\n    Sfx.dispose();",
        "finalState 不停声",
    )
    baseline = skip_stop_probe(browser, url, watch)
    control = skip_stop_probe(browser, url, watch, {"startup.js": no_stop})
    report.add("反面对照：finalState 不停声时跳过停声断言失败，黑幕撤除与交互仍正常",
               baseline["target"] and not control["target"] and all(control["guards"]),
               baseline=baseline, control=control)
