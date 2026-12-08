"""「宿主替身」的取材（手动跑）：起一个不注入背景板的 StepCode，把它主界面的结构骨架和样式取出来，
存成一张静态页面 panel/work/hostmock/index.html。之后在无头浏览器里往这张页面注入同一份背景板就能截图，
不用每次都起真的 StepCode，也不依赖屏幕亮着、窗口没被挡。

    /usr/bin/python3 -B integration/tests/host_snapshot.py

- 带出去的只有「长什么样」：所有文字在页面里就换成等长的占位字，图片换成灰块，链接目标、事件属性、
  一切像标识符的自定义属性都去掉；脚本、外链、内嵌框架整个摘掉。会话内容一个字都不出页面。
- 取完用 Browser.close 关掉；没关掉再按记下的子进程发 SIGTERM（cdp.py 的 terminate 会先核对命令行）。
- 落盘后自己再查一遍：正文里除了占位字不该有别的字符；页面地址、令牌不打印。
"""

from __future__ import annotations

import html as html_lib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))

from integration.stepchan import cdp  # noqa: E402
from integration.stepchan import launcher as launcher_module  # noqa: E402

OUT_DIR = PROJECT / "panel" / "work" / "hostmock"
OUT_FILE = OUT_DIR / "index.html"
TOKEN_RE = re.compile(r"#token=[^\s\"'#]*")

# 在页面里做的两步，各是一次求值。样式直接读样式表原文（同源的外链用 fetch 取，内联的直接读文本；
# 一条条规则再拼成字符串对大样式表太慢，第一次取就是这么超时的）
CSS_JS = r"""
(async () => {
  const css = [];
  const stats = { fetched: 0, inlined: 0, adopted: 0, skipped: 0 };
  for (const sheet of document.styleSheets) {
    if (sheet.href) {
      try { const r = await fetch(sheet.href); if (r.ok) { css.push(await r.text()); stats.fetched++; continue; } } catch (e) { void e; }
      stats.skipped++; continue;
    }
    try { css.push([...sheet.cssRules].map((rule) => rule.cssText).join("\n")); stats.inlined++; } catch (e) { stats.skipped++; }
  }
  for (const sheet of document.adoptedStyleSheets || []) {
    try { css.push([...sheet.cssRules].map((rule) => rule.cssText).join("\n")); stats.adopted++; } catch (e) { stats.skipped++; }
  }
  return { css: css.join("\n"), stats };
})()
"""

# 「脱敏后的骨架」：只返回字符串和几个计数，别的一概不带
SNAPSHOT_JS = r"""
(() => {
  const started = performance.now();
  const root = document.documentElement.cloneNode(true);
  // 注释节点先删（TreeWalker 不碰它们）
  const comments = document.createTreeWalker(root, NodeFilter.SHOW_COMMENT);
  for (let node = comments.nextNode(); node; node = comments.nextNode()) node.remove();
  // 脚本、样式、外链、内嵌框架、媒体整个摘掉
  for (const el of [...root.querySelectorAll(
    "script, style, link, base, noscript, template, meta[http-equiv], iframe, object, embed, audio, video, source, track, picture, image"
  )]) el.remove();

  const PLACEHOLDER_IMAGE = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"><rect width="16" height="16" rx="4" fill="#6b7280"/></svg>');
  const KEEP = new Set(["class", "id", "style", "lang", "dir", "hidden", "inert", "tabindex", "role",
    "type", "rel", "name", "for", "checked", "disabled", "readonly", "required", "multiple", "selected",
    "open", "contenteditable", "spellcheck", "autocomplete", "colspan", "rowspan", "width", "height", "viewBox",
    "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "d", "cx", "cy", "r", "rx", "ry",
    "x", "y", "x1", "y1", "x2", "y2", "points", "transform", "offset", "stop-color", "stop-opacity", "xmlns",
    "aria-hidden", "aria-expanded", "aria-selected", "aria-pressed", "aria-disabled", "aria-modal", "aria-checked",
    "aria-haspopup", "aria-valuenow", "aria-orientation", "aria-live", "aria-busy", "aria-describedby", "aria-labelledby", "aria-controls"]);
  const PLACEHOLDER_TEXT = new Set(["aria-label", "alt", "placeholder", "value", "label"]);
  const LOOKS_LIKE_ID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;

  const swapText = (text) => text
    .replace(/[^\x00-\x7f\s]/g, "字")   // 非 ASCII 字符（中文、假名、emoji、全角标点……）→ 等量的「字」
    .replace(/[A-Za-z]/g, "x")            // 字母 → 等量的 x
    .replace(/[0-9]/g, "0");              // 数字 → 等量的 0

  // 文字：保留空白结构，非空白字符逐个换成占位字（长度不变，排版才对得上）
  let texts = 0;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) { node.nodeValue = swapText(node.nodeValue); texts++; }

  let elements = 0;
  for (const el of [...root.querySelectorAll("*")]) {
    elements++;
    for (const attr of [...el.attributes]) {
      const name = attr.name;
      if (name === "src") { attr.value = PLACEHOLDER_IMAGE; continue; }        // 图片/图标位换成灰块，盒子大小不变
      if (name === "href" || name === "xlink:href") {                         // 链接目标只留页面内的锚点；SVG 的填充引用是页面内的，留着
        if (/^#/.test(attr.value)) continue;
        el.removeAttribute(name); continue;
      }
      if (name.startsWith("data-")) {
        const value = attr.value || "";
        if (value === "" || (value.length <= 24 && /^[A-Za-z0-9_.:-]+$/.test(value))) continue;   // 样式开关留着；像标识符的（长、带 UUID）去掉
        el.removeAttribute(name); continue;
      }
      if (name.startsWith("on") || name === "srcset" || name === "srcdoc" || name === "poster" || name === "data"
        || name === "action" || name === "formaction" || name === "ping" || name === "integrity" || name === "nonce") {
        el.removeAttribute(name); continue;
      }
      if (!KEEP.has(name)) { el.removeAttribute(name); continue; }
      if (PLACEHOLDER_TEXT.has(name)) { attr.value = "占位"; continue; }
      if (name === "id") { attr.value = attr.value.replace(LOOKS_LIKE_ID, "00000000-0000-0000-0000-000000000000"); continue; }
      if (name === "style" && /url\(|data:|@import/i.test(attr.value)) { el.removeAttribute(name); continue; }
      if (name === "type" && el.tagName === "INPUT" && !/^(checkbox|radio|text|button|submit|password|file|search|email|number)$/.test(attr.value)) {
        attr.value = "text"; continue;
      }
    }
    if (el.tagName === "TEXTAREA") el.textContent = "";
  }

  return { html: "<!doctype html>\n" + root.outerHTML, elements, texts, ms: Math.round(performance.now() - started) };
})()
"""


def say(message) -> None:
    print("{} {}".format(time.strftime("%H:%M:%S"), TOKEN_RE.sub("#token=<hidden>", str(message))), flush=True)


def stepcode_running() -> bool:
    return subprocess.run(["/usr/bin/pgrep", "-x", "StepCode"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def check_leak(page_html: str) -> int:
    """落盘前自查：标签之间的正文，去掉 ASCII 标点后只该剩占位字和空白。返回可疑片段的个数（不打印片段本身）。"""
    body = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", page_html, flags=re.S)
    body = html_lib.unescape(re.sub(r"<[^>]+>", "\n", body))
    suspicious = 0
    for chunk in re.split(r"\s+", body):
        core = re.sub(r"[\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e]", "", chunk)  # ASCII 标点和符号
        if core and core != "占位" and not re.fullmatch(r"[字x0]+", core):
            suspicious += 1
    return suspicious


def main() -> int:
    if stepcode_running():
        sys.exit("StepCode 正开着：不动它。请先退出 StepCode 再取骨架。")
    env = dict(os.environ)
    env[launcher_module.SHELL_ENV_FLAG] = "1"
    browser = cdp.PipeBrowser()
    browser.launch(
        [launcher_module.DEFAULT_EXE],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    say("StepCode 已不带注入启动 pid={}".format(browser.pid))
    try:
        page = browser.find_page(launcher_module.PAGE_URL_PREFIX, timeout=40)
        session = browser.attach(page["targetId"])
        deadline = time.monotonic() + 40
        ready = None
        while time.monotonic() < deadline:
            try:
                ready = browser.evaluate(
                    session,
                    "(() => document.readyState === 'complete' && !!document.querySelector('#composer')"
                    " && !!document.querySelector('.main > #stream') && !!document.querySelector('.app > .sidebar'))()",
                    timeout=3.0,
                )
            except Exception:
                ready = None
            if ready:
                break
            time.sleep(0.5)
        if not ready:
            say("40 秒内没等到主界面：不取了")
            return 1
        time.sleep(3.0)  # 让它把首屏排完
        size = browser.evaluate(
            session,
            "(() => { let rules = 0; for (const sheet of document.styleSheets) { try { rules += sheet.cssRules.length; } catch (e) { rules -= 1; } }"
            " return { elements: document.getElementsByTagName('*').length, sheets: document.styleSheets.length,"
            " adopted: (document.adoptedStyleSheets || []).length, rules, bodyChars: document.body.innerText.length }; })()",
            timeout=10.0,
        )
        say("主界面规模（只读计数）：元素 {} 个，样式表 {} 份（代码里构造的 {} 份），规则 {} 条，正文 {} 个字符".format(
            size["elements"], size["sheets"], size["adopted"], size["rules"], size["bodyChars"]))

        css = browser.evaluate(session, CSS_JS, timeout=30.0)
        say("样式：外链取到 {} 份，内联 {} 份，构造的 {} 份，没取到 {} 份；共 {} KB".format(
            css["stats"]["fetched"], css["stats"]["inlined"], css["stats"]["adopted"], css["stats"]["skipped"],
            len(css["css"].encode("utf-8")) // 1024))
        result = browser.evaluate(session, SNAPSHOT_JS, timeout=30.0)
        say("骨架：元素 {} 个，文字节点 {} 个，用时 {} 毫秒".format(result["elements"], result["texts"], result["ms"]))

        # 样式并进骨架的 <head> 最前面（原来文档里样式表的先后顺序已经合进这一份里）
        sheet = "<style>" + css["css"].replace("</style", "<\\/style") + "</style>"
        head_at = result["html"].find("<head")
        head_end = result["html"].find(">", head_at) + 1 if head_at >= 0 else -1
        page_html = result["html"] if head_end < 0 else result["html"][:head_end] + sheet + result["html"][head_end:]
        suspicious = check_leak(page_html)
        if suspicious:
            say("**自查没过**：正文里有 {} 段不是占位字的内容——不落盘".format(suspicious))
            return 1
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        OUT_FILE.write_text(page_html, encoding="utf-8")
        say("已存 {}：{} KB".format(OUT_FILE.relative_to(PROJECT), len(page_html.encode("utf-8")) // 1024))
        return 0
    finally:
        try:
            browser.close(timeout=5.0)
        except Exception:
            pass
        try:
            browser.wait(timeout=25)
        except subprocess.TimeoutExpired:
            say("Browser.close 之后 StepCode 还在，按记下的子进程发 SIGTERM")
            browser.terminate()
            try:
                browser.wait(timeout=20)
            except subprocess.TimeoutExpired:
                say("**StepCode 仍在运行**（pid {}），请手动退出".format(browser.pid))


if __name__ == "__main__":
    sys.exit(main())
