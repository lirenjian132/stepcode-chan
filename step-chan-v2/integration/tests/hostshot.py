"""「宿主替身」截图（手动跑）：在无头浏览器里打开 host_snapshot.py 取来的 StepCode 界面骨架，
注入和真机同一份背景板脚本，把开机动画的分镜、常驻布局、三个状态、拆背景板各截一张。

    /usr/bin/python3 -B integration/tests/host_snapshot.py     # 先取骨架（要起真的 StepCode）
    /usr/bin/python3 -B integration/tests/hostshot.py          # 之后随时截图，不起 StepCode、不依赖屏幕亮着
    /usr/bin/python3 -B integration/tests/hostshot.py --targets 9600,9900,10200 --only-storyboard   # 只看某一段：自己指定时刻（毫秒）

- 骨架里只有结构和样式，文字全是占位字；它不会动（没有 StepCode 的代码），所以弹层、下拉这类要宿主自己动起来的
  画面不在这里验，得回到真机（e2e_stepcode.py）。
- 素材走启动器自己的 AssetServer（支持 Range，视频可寻址），和真机一致；地址都是本机回环。
- 产物只落在 panel/work/hostshots/ 下。
"""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))

from integration.stepchan import assets, board  # noqa: E402
from integration.tests.e2e_stepcode import (  # noqa: E402
    FACTS_JS,
    brief,
    startup_protocol_issues,
    storyboard_targets,
)

MOCK = PROJECT / "panel" / "work" / "hostmock" / "index.html"
OUT_ROOT = PROJECT / "panel" / "work" / "hostshots"
ANIM_JS = "(() => { const s = window.stepStartup; return s && s.startedAt ? Math.round(performance.now() - s.startedAt) : null; })()"
OVER_JS = "(() => { const s = window.stepStartup; return s ? (!s.running && !document.documentElement.classList.contains('is-starting')) : null; })()"
VIEWPORT = {"width": 1141, "height": 729}  # 这台机器上 StepCode 的逻辑视口（144% 缩放）


def say(message) -> None:
    print("{} {}".format(time.strftime("%H:%M:%S"), message), flush=True)


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="在宿主替身上给背景板截图")
    parser.add_argument("--targets", default="", help="只看某一段时自己指定动画时刻（毫秒，逗号分隔）；默认从第一次开机的 milestones 派生")
    parser.add_argument("--only-storyboard", action="store_true", help="分镜截完就收，不做常驻、状态、重播、拆背景板")
    args = parser.parse_args(argv)
    targets = tuple(int(part) for part in args.targets.split(",") if part.strip()) or None
    if not MOCK.is_file():
        sys.exit("还没有界面骨架：先跑 integration/tests/host_snapshot.py")
    out_dir = OUT_ROOT / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True)
    server = assets.AssetServer(PROJECT).start()
    try:
        script = board.build_init_script(PROJECT, server.url("panel/"), host="127.0.0.1")
        url = server.url("panel/work/hostmock/index.html")
        from playwright.sync_api import sync_playwright

        errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport=VIEWPORT, device_scale_factor=2)
            context.add_init_script(script=script)
            page = context.new_page()
            # 截图走 CDP：动画跑着的时候 Playwright 自带的那套一张要半秒（等字体、再编码两倍的图），分镜会漂到后面的时刻去
            cdp_session = context.new_cdp_session(page)
            page.on("pageerror", lambda exc: errors.append("pageerror: {}".format(str(exc)[:200])))
            page.on("console", lambda msg: errors.append("console.{}: {}".format(msg.type, msg.text[:200])) if msg.type == "error" else None)
            page.goto(url, wait_until="load")

            def anim():
                return page.evaluate(ANIM_JS)

            def wait_anim(target, limit=40.0):
                deadline = time.monotonic() + limit
                while time.monotonic() < deadline:
                    value = anim()
                    if value is not None and value >= target:
                        return value
                    time.sleep(0.01)
                return None

            def shot(label):
                before = anim()
                path = out_dir / "{}.png".format(label)
                data = cdp_session.send("Page.captureScreenshot", {"format": "png"})
                path.write_bytes(base64.b64decode(data["data"]))
                return before, anim(), path.name

            def facts():
                return page.evaluate(FACTS_JS)

            page.wait_for_function("() => window.__stepChan && (window.__stepChan.ready || window.__stepChan.error)", timeout=20000)
            f = facts()
            say("挂载：{} error={}".format(brief(f), f["chan"]["error"]))
            rows = []
            exit_code = 0
            if targets is None:
                # 第一遍只用于校准：语音门控会让每次开机的实际时长不同，分镜时刻必须从这一次的 milestones 读。
                page.wait_for_function("() => {}".format(OVER_JS), timeout=60000)
                f = facts()
                startup = f.get("startup") or {}
                issues = startup_protocol_issues(startup)
                if issues:
                    say("**不通过** 第一次开机协议里程碑：{}".format("；".join(issues)))
                    exit_code = 1
                else:
                    try:
                        specs = storyboard_targets(startup)
                    except ValueError as exc:
                        say("**不通过** 从第一次开机里程碑派生分镜：{}".format(exc))
                        exit_code = 1
                    else:
                        say("从第一次开机里程碑派生 {} 张分镜：{}".format(
                            len(specs), [(item["label"], item["at"]) for item in specs]))
                        for index, spec in enumerate(specs, 1):
                            page.click("#startupReplay")
                            page.wait_for_function("() => window.stepStartup && window.stepStartup.running", timeout=4000)
                            if wait_anim(spec["at"]) is None:
                                say("**不通过** 重播没走到里程碑 {}（{}ms）".format(spec["label"], spec["at"]))
                                exit_code = 1
                                break
                            before, after, name = shot("sb-{:02d}-{}-{:05d}ms".format(index, spec["label"], spec["at"]))
                            rows.append({
                                "label": spec["label"], "name": spec["name"], "at": spec["at"],
                                "before": before, "after": after, "shot": name,
                            })
                            page.keyboard.press("Escape")
                            page.wait_for_function("() => {}".format(OVER_JS), timeout=8000)
                            time.sleep(0.25)
            else:
                # 显式 --targets 保留原来「第一遍直接按毫秒截」的用法，不依赖里程碑派生。
                for target in targets:
                    if wait_anim(target) is None:
                        say("**不通过** 动画没走到 {}ms".format(target))
                        exit_code = 1
                        break
                    before, after, name = shot("sb-{:05d}ms".format(target))
                    rows.append({
                        "label": "explicit-{}ms".format(target), "name": "explicit", "at": target,
                        "before": before, "after": after, "shot": name,
                    })
            for row in rows:
                say("  分镜：{} {}ms，截图前 {}ms、后 {}ms，{}".format(
                    row["label"], row["at"], row["before"], row["after"], row["shot"]))

            if args.only_storyboard:
                if exit_code == 0:
                    page.wait_for_function("() => {}".format(OVER_JS), timeout=40000)
            else:
                page.wait_for_function("() => {}".format(OVER_JS), timeout=40000)
                time.sleep(1.6)  # 等工作台入场、纱淡入走完
                f = facts()
                say("常驻：{}".format(brief(f)))
                say("  画面框={} 视频={} 全息舱外框={} 人物={} 水印={} 署名={} 对话列={}".format(
                    f["figure"], f["figureVideo"], f["holoFrame"], f["person"], f["watermark"], f["credit"], f["streamInner"]))
                say("  最前面的应用无从谈起（无头）；页面可见性={}；帧回调={}".format(f["visibility"], f["raf"]))
                shot("09-resident")

                page.evaluate("window.stepStage.setState('think'); true")
                time.sleep(1.0)
                f = facts(); shot("10-think")
                say("  思考：state={} clips={}".format(f["state"], [(c["hidden"], c["opacity"], c["video"]["paused"], c["video"]["t"]) for c in f["clips"]]))
                page.evaluate("window.stepStage.setState('done'); true")
                time.sleep(0.9)
                f = facts(); shot("11-done")
                say("  完成：state={} clips={}".format(f["state"], [(c["hidden"], c["opacity"], c["video"]["paused"], c["video"]["t"]) for c in f["clips"]]))
                page.wait_for_function("() => document.getElementById('stepchan-root').dataset.state === 'idle'", timeout=10000)
                page.evaluate("window.stepStage.setState('error'); true")
                time.sleep(0.9)
                f = facts(); shot("12-error")
                say("  出错：state={}".format(f["state"]))
                page.wait_for_function("() => document.getElementById('stepchan-root').dataset.state === 'idle'", timeout=10000)

                # 点重播：按钮在宿主的卡片左下角，要能点得到（署名那一片 pointer-events 是开着的）。
                # 这张也不写死毫秒，等这一次重播真的产生第一步里程碑再截。
                if exit_code == 0:
                    page.click("#startupReplay")
                    page.wait_for_function(
                        "() => window.stepStartup && window.stepStartup.running && "
                        "window.stepStartup.milestones.some((m) => m.name === 'step')",
                        timeout=10000,
                    )
                    shot("13-replay")
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => {}".format(OVER_JS), timeout=8000)
                    time.sleep(0.8)
                else:
                    say("跳过里程碑重播截图：首次开机协议校验未通过")

                page.evaluate("window.__stepChan.shutdown('hostshot: 手动拆'); true")
                time.sleep(0.6)
                f = facts(); shot("14-after-shutdown")
                say("拆后：theme={} stepchan={} 根不透明度={} inert={}".format(f["theme"], f["stepchan"], f["rootOpacity"], f["rootInert"]))
            browser.close()
    finally:
        server.stop()
    say("页面错误：{}".format(errors[:10] or "无"))
    say("截图目录：{}".format(out_dir))
    (out_dir / "storyboard.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
