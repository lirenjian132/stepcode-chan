"""「宿主替身」上的行为检查（手动跑）：不起 StepCode，在无头浏览器里往 host_snapshot.py 取来的界面骨架注入背景板，
看页面里的引导脚本在宿主「不听话」时守不守得住。

    /usr/bin/python3 -B integration/tests/hostcheck.py            # 全部
    /usr/bin/python3 -B integration/tests/hostcheck.py --quick    # 跳过两条要各等 50 秒的看门狗用例

每条正向用例都配一个反面对照：把要验的那一处在内存里改坏（拼进另一份注入脚本），同一个场景必须判不过；
补丁打不上（锚点不存在或出现多次）直接报错，不算通过。
产物只落在 panel/work/hostcheck/ 下。
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))

from integration.stepchan import assets, board  # noqa: E402

MOCK = PROJECT / "panel" / "work" / "hostmock" / "index.html"
OUT_ROOT = PROJECT / "panel" / "work" / "hostcheck"
VIEWPORT = {"width": 1141, "height": 729}

FAILURES = []
PATCHES = []


def say(message) -> None:
    print("{} {}".format(time.strftime("%H:%M:%S"), message), flush=True)


def check(ok, label, detail="") -> bool:
    say("{} {}{}".format("通过" if ok else "**不通过**", label, "" if detail == "" else "（{}）".format(detail)))
    if not ok:
        FAILURES.append(label)
    return ok


def broken(script: str, old: str, new: str, anchor: str) -> str:
    """把修复在内存里回退：old 必须在脚本里恰好出现一次，否则这个对照不成立。"""
    if script.count(old) != 1:
        raise SystemExit("反面对照的补丁锚点「{}」在 board.js 里出现 {} 次（应为 1 次）".format(anchor, script.count(old)))
    PATCHES.append(anchor)
    return script.replace(old, new)


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="宿主替身上的行为检查")
    parser.add_argument("--quick", action="store_true", help="跳过两条各要等 50 秒的看门狗用例")
    args = parser.parse_args(argv)
    if not MOCK.is_file():
        sys.exit("还没有界面骨架：先跑 integration/tests/host_snapshot.py")
    # 主题用例固定从用户的原生浅色开始；真实骨架取到时的主题不该让反面对照变成恒真。
    mock_html = re.sub(r'(<html\b[^>]*\bdata-theme=")[^"]*(")', r'\g<1>light\2',
                       MOCK.read_text(encoding="utf-8"), count=1)

    out_dir = OUT_ROOT / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True)
    server = assets.AssetServer(PROJECT).start()
    try:
        base = board.build_init_script(PROJECT, server.url("panel/"), host="127.0.0.1")
        mock_url = server.url("panel/work/hostmock/index.html")
        synthetic_url = "http://127.0.0.1:8765/__synthetic__"
        synthetic_html = (
            "<!doctype html><html><head><meta charset=\"utf-8\"><style>body{margin:0;background:#fff;color:#111;"
            "font:16px sans-serif}</style></head><body><div id=\"root\"><p style=\"padding:40px\">宿主自己的内容</p></div></body></html>"
        )
        from playwright.sync_api import sync_playwright

        def open(browser, script, url=mock_url, pre=""):
            context = browser.new_context(viewport=VIEWPORT)
            # 两段之间要有分号：前一段以表达式结尾，不加分号会被解析成「调用它的返回值」
            context.add_init_script(script=(pre + ";\n" + script) if pre else script)
            page = context.new_page()
            if url == mock_url:
                page.route(mock_url, lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=mock_html))
            elif url == synthetic_url:
                page.route(synthetic_url, lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=synthetic_html))
            page.goto(url, wait_until="load")
            return context, page

        def mounted(page):
            page.wait_for_function("() => window.__stepChan && (window.__stepChan.ready || window.__stepChan.error)", timeout=20000)
            return page.evaluate("({ ready: window.__stepChan.ready, error: window.__stepChan.error })")

        def theme(page):
            return page.evaluate("document.documentElement.dataset.theme")

        def wait_theme(page, value, timeout=2.0):
            try:
                page.wait_for_function("(v) => document.documentElement.dataset.theme === v", arg=value, timeout=int(timeout * 1000))
                return True
            except Exception:
                return False

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            # ---- 主题：宿主写回浅色就当场改回深色；拆掉时还回宿主最近写的值 ----
            def theme_light_then_teardown(page):
                state = mounted(page)
                if not state["ready"]:
                    return {"ready": False}
                resets = page.evaluate("window.__stepChan.themeResets")
                page.evaluate("document.documentElement.dataset.theme = 'light'; true")
                wait_theme(page, "dark")
                forced = page.evaluate("window.__stepChan.themeResets") - resets
                page.evaluate("window.__stepChan.shutdown('hostcheck'); true")
                return {"ready": True, "forced": forced, "after": theme(page)}

            context, page = open(browser, base)
            r = theme_light_then_teardown(page)
            context.close()
            check(r.get("ready") and r.get("forced") == 1 and r.get("after") == "light",
                  "宿主写回浅色 → 当场改回深色；拆掉后还回浅色", str(r))

            def theme_dark_then_teardown(page):
                state = mounted(page)
                if not state["ready"]:
                    return {"ready": False}
                # 宿主在设置里把主题改成了深色（和背景板强制的值一样）：拆掉时要还回深色，不是挂载时的浅色
                page.evaluate("document.documentElement.dataset.theme = 'dark'; true")
                time.sleep(0.2)
                page.evaluate("window.__stepChan.shutdown('hostcheck'); true")
                return {"ready": True, "after": theme(page)}

            context, page = open(browser, base)
            r = theme_dark_then_teardown(page)
            context.close()
            check(r.get("ready") and r.get("after") == "dark",
                  "宿主自己选了深色 → 拆掉后仍是深色（不是挂载时的旧值）", str(r))
            context, page = open(browser, broken(base, "        if (hostWrote) themeWanted = html.dataset.theme;\n", "", "主题：记宿主写的值"))
            r = theme_dark_then_teardown(page)
            context.close()
            check(r.get("ready") and r.get("after") != "dark",
                  "反面对照：不再记宿主写的值 → 拆掉后还回旧值", str(r))

            # ---- 主题：宿主对着写（它也在观察 data-theme 并同步回去）→ 背景板让步，页面不被拖死 ----
            mirror = """(() => {
              let n = 0;
              window.__hostWrites = () => n;
              new MutationObserver(() => {
                if (document.documentElement.dataset.theme === 'dark' && n < 12) { n += 1; document.documentElement.dataset.theme = 'light'; }
              }).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
            })()"""

            def theme_fight(page):
                state = mounted(page)
                if not state["ready"]:
                    return {"ready": False}
                page.evaluate(mirror + "; true")
                # 观察器是刚挂上的：挂上时主题已经是深色，不会为过去的那次赋值触发；先由宿主主动写回浅色，才进入「对着写」的循环
                page.evaluate("document.documentElement.dataset.theme = 'light'; true")
                try:
                    page.wait_for_function("() => window.__stepChan.runtimeErrors.some((t) => t.indexOf('theme:') === 0)", timeout=3000)
                except Exception:
                    pass
                return {"ready": True, "theme": theme(page), "resets": page.evaluate("window.__stepChan.themeResets"),
                        "hostWrites": page.evaluate("window.__hostWrites()"),
                        "yielded": page.evaluate("window.__stepChan.runtimeErrors.some((t) => t.indexOf('theme:') === 0)")}

            context, page = open(browser, base)
            r = theme_fight(page)
            context.close()
            check(r.get("ready") and r.get("yielded") and r.get("theme") == "light" and r.get("resets") <= 8,
                  "宿主对着写 12 次 → 背景板改回 8 次后让步，宿主的主题说了算", str(r))
            context, page = open(browser, broken(base, "    if (themeForces.length > 8) {", "    if (false) {", "主题：让步"))
            r = theme_fight(page)
            context.close()
            check(r.get("ready") and (not r.get("yielded")) and r.get("resets") > 8,
                  "反面对照：不让步 → 宿主写 12 次、背景板跟着改 13 次", str(r))

            # ---- 拆背景板：宿主页面上不留我们的东西 ----
            def teardown_leftovers(page):
                state = mounted(page)
                if not state["ready"]:
                    return {"ready": False}
                page.wait_for_function("() => !document.documentElement.classList.contains('is-starting')", timeout=40000)
                page.evaluate("window.__stepChan.shutdown('hostcheck'); true")
                time.sleep(0.1)
                errors_before = page.evaluate("window.__stepChan.runtimeErrors.length")
                page.evaluate("window.dispatchEvent(new ErrorEvent('error', { message: '宿主自己的报错' })); true")
                return {"ready": True, "left": page.evaluate("""() => ({
                  globals: ['stepHost', 'stepStage', 'stepStartup', 'stepVoice', 'StepChanVoice',
                            'stepFigureMeta', 'stepFaceMeta', 'stepPullMeta', 'stepThinkMeta', 'stepDoneMeta',
                            'stepErrorMeta', 'StepChanLayout'].filter((n) => typeof window[n] !== 'undefined'),
                  nodes: document.querySelectorAll('#stepchan-root, #stepchan-style, #stepchan-cover-style, [data-stepchan], .stepchan-scrim, video').length,
                  cover: document.documentElement.hasAttribute('data-stepchan-cover'),
                  starting: document.documentElement.classList.contains('is-starting'),
                  inert: document.getElementById('root').inert,
                  opacity: getComputedStyle(document.getElementById('root')).opacity,
                  errorsGrew: window.__stepChan.runtimeErrors.length - %d,
                })""" % errors_before)}

            context, page = open(browser, base)
            r = teardown_leftovers(page)
            context.close()
            left = r.get("left") or {}
            clean = (r.get("ready") and not left.get("globals") and left.get("nodes") == 0 and not left.get("cover")
                     and not left.get("starting") and not left.get("inert") and left.get("opacity") == "1" and left.get("errorsGrew") == 0)
            check(clean, "拆掉后宿主页面上没有背景板留下的全局名、节点、监听", str(r))
            context, page = open(browser, broken(base, "      pageEvents.abort();\n", "", "拆除：摘监听")
                                 .replace("      for (const name of Object.keys(CONF.metas)) delete window[name];\n", "")
                                 .replace("      delete window.StepChanLayout;\n", ""))
            r = teardown_leftovers(page)
            context.close()
            left = r.get("left") or {}
            check(r.get("ready") and (left.get("globals") or left.get("errorsGrew")),
                  "反面对照：不摘监听、不清全局名 → 宿主页面上留着东西", str(r))

            # ---- 挂不了（宿主的界面还不完整）→ 黑幕当场撤掉 ----
            steal_body = """(() => {
              // 宿主的 #root 出现时，body 还没完整：把它挪到 <html> 下面并摘掉 body——模拟「挂不了」
              const doc = document;
              new MutationObserver(() => {
                const root = doc.getElementById('root');
                if (root && doc.body) { doc.documentElement.appendChild(root); doc.body.remove(); }
              }).observe(doc, { childList: true, subtree: true });
            })()"""

            def cover_after_failed_mount(page):
                state = mounted(page)
                return {"error": state["error"], "cover": page.evaluate("document.documentElement.hasAttribute('data-stepchan-cover')"),
                        "style": page.evaluate("!!document.getElementById('stepchan-cover-style')")}

            context, page = open(browser, base, url=synthetic_url, pre=steal_body)
            r = cover_after_failed_mount(page)
            context.close()
            check(str(r.get("error", "")).startswith("mount:") and not r.get("cover") and not r.get("style"),
                  "挂不了（body 不在）→ 报错并当场撤掉黑幕", str(r))
            context, page = open(browser, broken(base, '      state.error = "mount: 宿主界面还不完整（body=" + !!body + "）";\n      dropCover();\n',
                                                 '      state.error = "mount: 宿主界面还不完整（body=" + !!body + "）";\n', "挂载早退：撤黑幕"),
                                 url=synthetic_url, pre=steal_body)
            r = cover_after_failed_mount(page)
            context.close()
            check(r.get("cover") or r.get("style"),
                  "反面对照：早退不撤黑幕 → 黑幕留着", str(r))

            # ---- 看门狗：窗口不可见时也按墙钟计时（各要等约 50 秒）----
            if not args.quick:
                hidden = """Object.defineProperty(document, 'visibilityState', { get: () => 'hidden', configurable: true });
Object.defineProperty(document, 'hidden', { get: () => true, configurable: true });"""

                def stuck_startup(page):
                    state = mounted(page)
                    if not state["ready"]:
                        return {"ready": False}
                    # 开机动画一直不结束（宿主界面一直被压着）：模拟「卡住」
                    page.evaluate("window.__stuck = setInterval(() => document.documentElement.classList.add('is-starting'), 30); true")
                    try:
                        page.wait_for_function("() => window.__stepChan.error === 'watchdog: startup stuck'", timeout=52000)
                        torn = True
                    except Exception:
                        torn = False
                    page.evaluate("clearInterval(window.__stuck); true")
                    return {"ready": True, "torn": torn,
                            "starting": page.evaluate("document.documentElement.classList.contains('is-starting')"),
                            "inert": page.evaluate("document.getElementById('root').inert")}

                context, page = open(browser, base, pre=hidden)
                r = stuck_startup(page)
                context.close()
                check(r.get("ready") and r.get("torn") and not r.get("inert"),
                      "窗口不可见、开机动画卡住 → 45 秒后页面自己拆掉背景板", str(r))
                context, page = open(browser, broken(base, "    if (!html) return;\n    const now = performance.now();",
                                                     "    if (!html || doc.visibilityState !== 'visible') return;\n    const now = performance.now();",
                                                     "看门狗：不可见时不计时"),
                                 pre=hidden)
                r = stuck_startup(page)
                context.close()
                check(r.get("ready") and not r.get("torn"),
                      "反面对照：窗口不可见时不计时 → 52 秒后还没拆", str(r))

            browser.close()
    finally:
        server.stop()
    say("反面对照用到的补丁锚点：{}".format("、".join(PATCHES)))
    say("截图/取证目录：{}".format(out_dir))
    if FAILURES:
        say("**不通过 {} 项**：{}".format(len(FAILURES), "；".join(FAILURES)))
        return 1
    say("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
