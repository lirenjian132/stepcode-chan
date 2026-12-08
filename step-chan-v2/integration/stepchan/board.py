"""把 panel/ 里验证过的原型拼成一份「注入脚本」，启动器在 StepCode 页面的文档开始时执行它。

不落盘、不生成第二份源码：每次启动都现读 panel/ 下的 index.html、panel.css、startup.css、panel.js、startup.js 和素材元数据，
所以注入的永远是当前验证过的那一版。拼装时做四件事：
  1. 样式作用域化：panel.css / startup.css 原本是对整个页面写的（有 html、body、:root、* 这类选择器），
     直接塞进 StepCode 会改掉它的页面。这里把每条规则的 选择器前面加上 #stepchan-root（宿主适配后写状态的节点），
     html/body 的基础规则丢掉，@keyframes 这类原样保留；
  2. 素材地址改绝对：原型里写的是相对地址 assets/…，在 StepCode 的页面下会打到它自己的服务上；
  3. 页面片段：从 index.html 里只取舞台、启动层、署名三块，不带演示用的工作台；署名行里补一个重播按钮；
  4. 把原型的两个脚本、布局公式、样式、片段和元数据装进 embed/board.js（引导脚本）的配置里。

失败都是抛异常（文件缺了、片段标记找不到、元数据不是 JSON）：由启动器接住——不注入，StepCode 照常启动。"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT_ID = "stepchan-root"
ROOT_SELECTOR = "#" + ROOT_ID   # 作用域化时加在选择器前面的容器
BOARD_VERSION = "0.1.0"
# 原型的全局名 → 素材元数据文件（index.html 里就是按这几行 <script> 引入的）
METAS = {
    "stepFigureMeta": "idle.meta.js",
    "stepFaceMeta": "wake.meta.js",
    "stepPullMeta": "pull.meta.js",
    "stepThinkMeta": "think.meta.js",
    "stepDoneMeta": "done.meta.js",
    "stepErrorMeta": "error.meta.js",
}
# @ 规则分三类：里面还是样式规则的（递归处理）、原样抄的、其余按错误处理
NESTED_AT = ("@media", "@supports", "@container", "@layer", "@scope")
VERBATIM_AT = ("@keyframes", "@-webkit-keyframes", "@font-face", "@property", "@charset", "@import", "@namespace")


class BoardBuildError(RuntimeError):
    """拼装失败：信息里带是哪一步、哪个文件。"""


def _skip_trivia(text: str, start: int) -> int:
    """跳过空白和 /* */ 注释，返回下一个有效字符的位置。"""
    i = start
    n = len(text)
    while i < n:
        if text[i].isspace():
            i += 1
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            break
    return i


def _next_brace(text: str, start: int) -> int:
    """从 start 起找下一个有效字符是 { 或 } 的位置（跳过字符串和注释；括号里的花括号不算），找不到返回 -1。"""
    i = start
    n = len(text)
    parens = 0
    while i < n:
        c = text[i]
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in "\"'":
            i += 1
            while i < n and text[i] != c:
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if c in "([":
            parens += 1
        elif c in ")]":
            parens -= 1
        elif parens == 0 and c in "{}":
            return i
        i += 1
    return -1


def _match_brace(text: str, open_pos: int) -> int:
    """open_pos 处是一个 {，返回和它配对的 } 的位置（里面的字符串、注释、括号里的花括号不算），配不上返回 -1。"""
    depth = 0
    i = open_pos
    while i >= 0:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i = _next_brace(text, i + 1)
    return -1


def _split_selectors(selector: str) -> list:
    """按顶层逗号拆选择器（:is()、:not() 里的逗号不算）。"""
    parts = []
    last = 0
    parens = 0
    i = 0
    while i < len(selector):
        c = selector[i]
        if c in "([":
            parens += 1
        elif c in ")]":
            parens -= 1
        elif c == "," and parens == 0:
            parts.append(selector[last:i])
            last = i + 1
        i += 1
    parts.append(selector[last:])
    return [p.strip() for p in parts]


def _scope_selector(selector: str, root: str):
    """一条选择器 → 加了作用域的版本；返回 None 表示这条丢掉（html / body 的基础规则）。"""
    if selector == "*" or selector.startswith("*:") or selector.startswith("*["):
        return f"{root} {selector}"
    head = re.match(r"^(:root|html|body)\b(.*)$", selector, re.S)
    if head:
        what, rest = head.group(1), head.group(2).strip()
        if what == ":root":
            # :root[data-state="think"] .stair → #stepchan-root[data-state="think"] .stair：带属性 / 伪类的写法要紧贴着写，
            # 中间加空格就成了「root 里随便哪个带 data-state 的后代」
            if not rest:
                return root
            attached = rest[0] in "[.:#"
            return f"{root}{rest if attached else ' ' + rest}"
        if what == "html":
            # html[data-state="think"] .stair → #stepchan-root[data-state="think"] .stair（状态由宿主适配写在 root 上）
            if rest.startswith("["):
                return f"{root}{rest}"
            return None
        return None
    if selector.startswith(".is-starting"):
        # .is-starting .stage__void → .is-starting #stepchan-root .stage__void（is-starting 在宿主的 <html> 上，是 root 的祖先）
        rest = selector[len(".is-starting"):].strip()
        return f".is-starting {root}{(' ' + rest) if rest else ''}"
    return f"{root} {selector}"


def _process_rules(text: str, root: str, source: str, depth: int) -> tuple:
    """处理一段「规则序列」：每条规则要么是 @ 规则，要么是「选择器 { 声明 }」。
    返回 (输出, 结束位置)。规则之间的空白和注释不保留（丢掉的规则不留空行）。"""
    out = []
    i = 0
    n = len(text)
    while True:
        s = _skip_trivia(text, i)
        if s >= n:
            return "".join(out), n
        brace = _next_brace(text, s)
        if brace < 0:
            raise BoardBuildError(f"{source}：有规则缺左花括号，附近是「{text[s:s + 40]!r}」")
        if text[brace] == "}":
            if depth == 0:
                raise BoardBuildError(f"{source}：多出一个右花括号，附近是「{text[s:s + 40]!r}」")
            return "".join(out), brace
        prelude = text[s:brace]
        end = _match_brace(text, brace)
        if end < 0:
            raise BoardBuildError(f"{source}：规则「{prelude[:60]!r}」没有闭合")
        body = text[brace + 1:end]
        head = prelude[_skip_trivia(prelude, 0):]
        if head.startswith("@"):
            name = head.split(None, 1)[0].lower()
            if name in NESTED_AT:
                inner, consumed = _process_rules(body, root, source, depth + 1)
                if consumed != len(body):
                    raise BoardBuildError(f"{source}：{name} 块里多出一个右花括号")
                out.append(f"\n{prelude} {{{inner}}}")
            elif head.lower().startswith(VERBATIM_AT):
                out.append(f"\n{prelude} {{{body}}}")
            else:
                raise BoardBuildError(f"{source}：不认识的 @ 规则「{head[:30]}」")
        else:
            scoped = [x for x in (_scope_selector(sel, root) for sel in _split_selectors(head)) if x]
            # 整条都是 html / body 的基础规则就丢掉（那是原型给自己页面写的，不能带到宿主页面上）
            if scoped:
                out.append(f"\n{', '.join(scoped)} {{{body}}}")
        i = end + 1


def scope_css(css: str, root: str = ROOT_SELECTOR, source: str = "样式") -> str:
    """把一份样式表的作用域收到 root 之下。花括号配不上、@ 规则不认识，都抛 BoardBuildError。"""
    return _process_rules(css, root, source, 0)[0]


def _between(text: str, start_marker: str, end_marker: str, name: str) -> str:
    a = text.find(start_marker)
    if a < 0:
        raise BoardBuildError(f"index.html 里找不到{name}的起点标记 {start_marker!r}")
    b = text.find(end_marker, a)
    if b < 0:
        raise BoardBuildError(f"index.html 里找不到{name}的终点标记 {end_marker!r}")
    return text[a:b].rstrip()


def build_fragment(index_html: str, base: str) -> str:
    """从 index.html 里取舞台、启动层、署名三块；素材地址改绝对；署名行里补重播按钮。"""
    stage = _between(index_html, '<div class="stage stage--unlit"', "<!-- UI 层：工作台 -->", "舞台")
    startup = _between(index_html, "<!-- 启动动画层 -->", "<!-- 许可证名字", "启动层")
    credit_match = re.search(r'<p class="credit">.*?</p>', index_html, re.S)
    if not credit_match:
        raise BoardBuildError("index.html 里找不到署名行 <p class=\"credit\">")
    replay = '<button class="credit__replay" id="startupReplay" type="button" title="重播开机动画">↻ 开机动画</button>'
    credit = credit_match.group(0).replace("</p>", replay + "</p>")
    fragment = stage + "\n" + startup + "\n" + credit
    return re.sub(r'src="assets/', f'src="{base}assets/', fragment)


def _absolute_assets_css(css: str, base: str) -> str:
    return re.sub(r'url\(\s*([\'\"]?)assets/', lambda m: f"url({m.group(1)}{base}assets/", css)


def _absolute_assets_js(js: str, base: str) -> str:
    # 原型里只有模板字符串一种写法：`assets/${…}.webm`
    return js.replace("`assets/", "`" + base + "assets/")


def _read_meta(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    match = re.search(r"=\s*(\{.*\})\s*;?\s*$", text, re.S)
    if not match:
        raise BoardBuildError(f"素材元数据不是「window.xxx = {{…}};」的形式：{path}")
    try:
        return json.loads(match.group(1))
    except ValueError as exc:
        raise BoardBuildError(f"素材元数据不是合法 JSON：{path}（{exc}）") from exc


def build_conf(project_root: Path, base_url: str, host: str = "127.0.0.1") -> dict:
    """project_root 是 step-chan-v2/；base_url 是素材服务下面 panel/ 这一段的地址（以 / 结尾）。"""
    panel = project_root / "panel"
    embed = project_root / "integration" / "embed"
    if not base_url.endswith("/"):
        base_url += "/"
    # 素材服务以项目根目录为根：panel/ 的地址去掉末段后换成 audio/。
    voice_base = base_url[:-len("panel/")] + "audio/" if base_url.endswith("panel/") else base_url + "audio/"
    try:
        index_html = (panel / "index.html").read_text(encoding="utf-8")
        panel_css = (panel / "panel.css").read_text(encoding="utf-8")
        startup_css = (panel / "startup.css").read_text(encoding="utf-8")
        panel_js = (panel / "panel.js").read_text(encoding="utf-8")
        startup_js = (panel / "startup.js").read_text(encoding="utf-8")
        board_css = (embed / "board.css").read_text(encoding="utf-8")
        board_js = (embed / "board.js").read_text(encoding="utf-8")
        layout_js = (embed / "layout.js").read_text(encoding="utf-8")
        metas = {name: _read_meta(panel / "assets" / file) for name, file in METAS.items()}
    except OSError as exc:
        raise BoardBuildError(f"读不到原型的源文件：{exc}") from exc
    css = "\n".join([
        "/* ---- panel.css（作用域化）---- */", scope_css(_absolute_assets_css(panel_css, base_url), ROOT_SELECTOR, "panel.css"),
        "/* ---- startup.css（作用域化）---- */", scope_css(_absolute_assets_css(startup_css, base_url), ROOT_SELECTOR, "startup.css"),
        "/* ---- 接入样式 ---- */", board_css,
    ])
    return {
        "version": BOARD_VERSION,
        "host": host,
        "voiceBase": voice_base,
        "css": css,
        "html": build_fragment(index_html, base_url),
        "layoutJs": layout_js,
        "panelJs": _absolute_assets_js(panel_js, base_url),
        "startupJs": _absolute_assets_js(startup_js, base_url),
        "metas": metas,
    }


def build_init_script(project_root: Path, base_url: str, host: str = "127.0.0.1") -> str:
    """注入脚本全文。配置用 JSON 的写法嵌进 board.js（JSON 是 JavaScript 的子集）。"""
    conf = build_conf(project_root, base_url, host)
    board_js = (project_root / "integration" / "embed" / "board.js").read_text(encoding="utf-8")
    if board_js.count("__STEPCHAN_CONF__") != 1:
        raise BoardBuildError("embed/board.js 里 __STEPCHAN_CONF__ 应当恰好出现一次")
    # ensure_ascii=False 保留中文注释；</script> 之类的序列在这里不是 HTML 上下文，不用转义
    return board_js.replace("__STEPCHAN_CONF__", json.dumps(conf, ensure_ascii=False))
