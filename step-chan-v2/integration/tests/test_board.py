"""board.py 的单元测试。

样式结构检查使用本文件里的独立小型解析器，不调用 board.py 的内部解析函数，
避免用被测实现自己的解释来证明被测实现正确。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
import uuid
from collections import Counter
from pathlib import Path

from integration.stepchan import board
from integration.stepchan.board import (
    BoardBuildError,
    build_conf,
    build_fragment,
    build_init_script,
    scope_css,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORK = Path(__file__).resolve().parent / ".work"
TRASH = "/opt/homebrew/bin/trash"
NODE = Path("/opt/homebrew/bin/node")
BASE_URL = "http://127.0.0.1:49152/abcdef/panel/"
ROOT = "#stepchan-root"

EXPECTED_METAS = {
    "stepFigureMeta": "idle.meta.js",
    "stepFaceMeta": "wake.meta.js",
    "stepPullMeta": "pull.meta.js",
    "stepThinkMeta": "think.meta.js",
    "stepDoneMeta": "done.meta.js",
    "stepErrorMeta": "error.meta.js",
}

MINI_PROJECT_FILES = (
    "panel/index.html",
    "panel/panel.css",
    "panel/startup.css",
    "panel/panel.js",
    "panel/startup.js",
    "integration/embed/board.js",
    "integration/embed/board.css",
    "integration/embed/layout.js",
) + tuple("panel/assets/" + name for name in EXPECTED_METAS.values())

NESTED_AT = {"@media", "@supports", "@container", "@layer", "@scope"}
KEYFRAMES_AT = {"@keyframes", "@-webkit-keyframes"}


def trash_path(path: Path) -> None:
    """测试产物只移入废纸篓，不直接删除。"""
    if path.exists() or path.is_symlink():
        subprocess.run(
            [TRASH, str(path)],
            check=True,
            stdout=subprocess.DEVNULL,
        )


# ---- 独立 CSS 结构解析器 ------------------------------------------------


def _skip_comment(text: str, i: int) -> int:
    end = text.find("*/", i + 2)
    if end < 0:
        raise ValueError("CSS 注释没有闭合")
    return end + 2


def _skip_string(text: str, i: int) -> int:
    quote = text[i]
    i += 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == quote:
            return i + 1
        else:
            i += 1
    raise ValueError("CSS 字符串没有闭合")


def _skip_trivia(text: str, i: int) -> int:
    while i < len(text):
        if text[i].isspace():
            i += 1
        elif text.startswith("/*", i):
            i = _skip_comment(text, i)
        else:
            break
    return i


def _find_top_level(text: str, start: int, targets: str) -> int:
    """找括号 / 方括号之外的字符；字符串和注释里的内容不算。"""
    i = start
    round_depth = 0
    square_depth = 0
    while i < len(text):
        if text.startswith("/*", i):
            i = _skip_comment(text, i)
            continue
        char = text[i]
        if char in "\"'":
            i = _skip_string(text, i)
            continue
        if char == "(":
            round_depth += 1
        elif char == ")":
            round_depth -= 1
        elif char == "[":
            square_depth += 1
        elif char == "]":
            square_depth -= 1
        elif round_depth == 0 and square_depth == 0 and char in targets:
            return i
        if round_depth < 0 or square_depth < 0:
            raise ValueError("CSS 括号配平失败")
        i += 1
    return -1


def _matching_brace(text: str, open_pos: int) -> int:
    """配对花括号；字符串、注释、圆括号和方括号里的花括号不算结构。"""
    i = open_pos
    depth = 0
    round_depth = 0
    square_depth = 0
    while i < len(text):
        if text.startswith("/*", i):
            i = _skip_comment(text, i)
            continue
        char = text[i]
        if char in "\"'":
            i = _skip_string(text, i)
            continue
        if char == "(":
            round_depth += 1
        elif char == ")":
            round_depth -= 1
        elif char == "[":
            square_depth += 1
        elif char == "]":
            square_depth -= 1
        elif round_depth == 0 and square_depth == 0:
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return i
        if round_depth < 0 or square_depth < 0:
            raise ValueError("CSS 括号配平失败")
        i += 1
    raise ValueError("CSS 花括号没有闭合")


def _parse_css(text: str) -> list[dict]:
    """把样式表解析成规则 / @ 规则节点；声明块保留原始子串。"""
    nodes: list[dict] = []
    i = 0
    while True:
        i = _skip_trivia(text, i)
        if i >= len(text):
            return nodes
        if text[i] == "}":
            raise ValueError("CSS 多出一个右花括号")

        boundary = _find_top_level(text, i, "{;")
        if boundary < 0:
            raise ValueError("CSS 规则缺少花括号")
        prelude = text[i:boundary].strip()
        if text[boundary] == ";":
            if not prelude.startswith("@"):
                raise ValueError("普通规则不该以分号结束")
            nodes.append({"kind": "at_statement", "prelude": prelude})
            i = boundary + 1
            continue

        end = _matching_brace(text, boundary)
        body = text[boundary + 1:end]
        nodes.append({
            "kind": "at" if prelude.startswith("@") else "rule",
            "prelude": prelude,
            "body": body,
        })
        i = end + 1


def _at_name(prelude: str) -> str:
    match = re.match(r"^(@[^\s{(;]+)", prelude)
    if not match:
        raise ValueError("无法识别 @ 规则名")
    return match.group(1).lower()


def _split_selectors(prelude: str) -> list[str]:
    """只拆顶层逗号；:is()、:not()、属性选择器和字符串里的逗号不拆。"""
    parts: list[str] = []
    last = 0
    depth = 0
    i = 0
    while i < len(prelude):
        if prelude.startswith("/*", i):
            i = _skip_comment(prelude, i)
            continue
        char = prelude[i]
        if char in "\"'":
            i = _skip_string(prelude, i)
            continue
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(prelude[last:i].strip())
            last = i + 1
        if depth < 0:
            raise ValueError("选择器括号配平失败")
        i += 1
    parts.append(prelude[last:].strip())
    return parts


def _ordinary_rules(nodes: list[dict]):
    """只遍历普通规则；@keyframes 的帧选择器不是页面选择器。"""
    for node in nodes:
        if node["kind"] == "rule":
            yield node
        elif node["kind"] == "at" and _at_name(node["prelude"]) in NESTED_AT:
            yield from _ordinary_rules(_parse_css(node["body"]))


def _is_pure_html_body(prelude: str) -> bool:
    selectors = _split_selectors(prelude)
    return bool(selectors) and all(item.lower() in {"html", "body"} for item in selectors)


def _declaration_bodies(nodes: list[dict]):
    """收集声明块；纯 html / body 基础规则按规格排除。"""
    for node in nodes:
        if node["kind"] == "rule":
            if not _is_pure_html_body(node["prelude"]):
                yield node["body"]
        elif node["kind"] == "at":
            name = _at_name(node["prelude"])
            if name in NESTED_AT:
                yield from _declaration_bodies(_parse_css(node["body"]))
            elif name in KEYFRAMES_AT:
                # 整份 keyframes 内容在另一条断言里逐字比较。
                continue
            else:
                # @property、@font-face 等块本身也是声明块。
                yield node["body"]


def _keyframes(nodes: list[dict]):
    for node in nodes:
        if node["kind"] != "at":
            continue
        name = _at_name(node["prelude"])
        if name in KEYFRAMES_AT:
            parts = node["prelude"].split(None, 1)
            animation_name = parts[1].strip() if len(parts) == 2 else ""
            yield animation_name, node["body"]
        elif name in NESTED_AT:
            yield from _keyframes(_parse_css(node["body"]))


def _brace_balance(text: str) -> int:
    """返回结构花括号净深度；配平失败直接报错。"""
    i = 0
    depth = 0
    round_depth = 0
    square_depth = 0
    while i < len(text):
        if text.startswith("/*", i):
            i = _skip_comment(text, i)
            continue
        char = text[i]
        if char in "\"'":
            i = _skip_string(text, i)
            continue
        if char == "(":
            round_depth += 1
        elif char == ")":
            round_depth -= 1
        elif char == "[":
            square_depth += 1
        elif char == "]":
            square_depth -= 1
        elif round_depth == 0 and square_depth == 0:
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
        if round_depth < 0 or square_depth < 0 or depth < 0:
            raise ValueError("CSS 结构字符配平失败")
        i += 1
    if depth != 0:
        raise ValueError("CSS 花括号没有配平")
    return depth


class WorkDirTestCase(unittest.TestCase):
    """每个用例的临时文件都落在 .work 下，并由 tearDown 移入废纸篓。"""

    def setUp(self) -> None:
        WORK.mkdir(parents=True, exist_ok=True)
        self.work = WORK / ("board-{}-{}".format(os.getpid(), uuid.uuid4().hex))
        self.work.mkdir()

    def tearDown(self) -> None:
        trash_path(self.work)


class ScopeCssTests(WorkDirTestCase):
    def test_real_stylesheets_scope_every_ordinary_selector(self) -> None:
        for relative in ("panel/panel.css", "panel/startup.css"):
            with self.subTest(file=relative):
                source = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
                output = scope_css(source, source=relative)
                self.assertEqual(_brace_balance(source), 0)
                self.assertEqual(_brace_balance(output), 0)

                rules = list(_ordinary_rules(_parse_css(output)))
                self.assertTrue(rules, relative)
                for rule in rules:
                    for selector in _split_selectors(rule["prelude"]):
                        self.assertTrue(
                            selector.startswith(ROOT)
                            or selector.startswith(".is-starting " + ROOT),
                            "{} 中未作用域化的选择器：{!r}".format(relative, selector),
                        )
                        self.assertIsNone(
                            re.match(r"^(?:html|body|:root)\b", selector),
                            "{} 中残留裸选择器：{!r}".format(relative, selector),
                        )

    def test_real_stylesheets_preserve_declarations_and_keyframes(self) -> None:
        for relative in ("panel/panel.css", "panel/startup.css"):
            with self.subTest(file=relative):
                source = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
                output = scope_css(source, source=relative)
                source_nodes = _parse_css(source)
                output_nodes = _parse_css(output)

                source_bodies = list(_declaration_bodies(source_nodes))
                output_bodies = list(_declaration_bodies(output_nodes))
                self.assertEqual(
                    Counter(source_bodies),
                    Counter(output_bodies),
                    "{} 的声明块被增删或改动".format(relative),
                )

                source_keyframes = list(_keyframes(source_nodes))
                output_keyframes = list(_keyframes(output_nodes))
                self.assertCountEqual(source_keyframes, output_keyframes, relative)
                self.assertEqual(
                    {name for name, _body in source_keyframes},
                    {name for name, _body in output_keyframes},
                    relative,
                )

                chinese_comments = [
                    comment
                    for body in source_bodies
                    for comment in re.findall(r"/\*.*?\*/", body, re.S)
                    if re.search(r"[\u4e00-\u9fff]", comment)
                ]
                self.assertTrue(chinese_comments, "{} 里应至少有规则内中文注释".format(relative))
                output_text = "\n".join(output_bodies)
                for comment in chinese_comments:
                    self.assertIn(comment, output_text)

    def test_small_samples_have_the_specified_scoping(self) -> None:
        cases = (
            (":root { --a: 1; }", "#stepchan-root { --a: 1; }"),
            (
                ':root[data-state="think"] .x { a: b; }',
                '#stepchan-root[data-state="think"] .x { a: b; }',
            ),
            (
                'html[data-state="think"] .stair { a: b; }',
                '#stepchan-root[data-state="think"] .stair { a: b; }',
            ),
            ("html { margin: 0; }", ""),
            ("body { margin: 0; }", ""),
            ("html, body { margin: 0; }", ""),
            (
                "*, *::before { box-sizing: border-box; }",
                "#stepchan-root *, #stepchan-root *::before { box-sizing: border-box; }",
            ),
            (
                ".is-starting .workbench { opacity: 0; }",
                ".is-starting #stepchan-root .workbench { opacity: 0; }",
            ),
            (".a, html { color: red; }", "#stepchan-root .a { color: red; }"),
            (
                ':is(.a, .b) .c { color: red; }',
                '#stepchan-root :is(.a, .b) .c { color: red; }',
            ),
            (
                '.x { /* 中文注释 */ color: red; }',
                '#stepchan-root .x { /* 中文注释 */ color: red; }',
            ),
        )
        for css, expected in cases:
            with self.subTest(css=css):
                self.assertEqual(scope_css(css, source="小样例").strip(), expected)

    def test_declaration_values_do_not_confuse_css_structure(self) -> None:
        css = """
            .a { content: "{"; }
            .b { grid-template-columns: repeat(3, [a] 1fr); }
            .c { background: url("data:image/png;base64,AA=="); }
        """
        expected = "\n".join((
            '#stepchan-root .a { content: "{"; }',
            "#stepchan-root .b { grid-template-columns: repeat(3, [a] 1fr); }",
            '#stepchan-root .c { background: url("data:image/png;base64,AA=="); }',
        ))
        output = scope_css(css, source="声明值样例").strip()
        self.assertEqual(output, expected)
        self.assertEqual(_brace_balance(output), 0)
        self.assertEqual(len(list(_ordinary_rules(_parse_css(output)))), 3)

    def test_media_condition_is_kept_and_inner_rule_is_scoped(self) -> None:
        output = scope_css(
            "@media (max-width: 760px) { .x { a: b; } }",
            source="媒体查询样例",
        )
        nodes = _parse_css(output)
        self.assertEqual(len(nodes), 1)
        media = nodes[0]
        self.assertEqual(media["kind"], "at")
        self.assertEqual(_at_name(media["prelude"]), "@media")
        self.assertEqual(media["prelude"], "@media (max-width: 760px)")
        inner = list(_ordinary_rules([media]))
        self.assertEqual(len(inner), 1)
        self.assertEqual(inner[0]["prelude"], "#stepchan-root .x")
        self.assertEqual(inner[0]["body"].strip(), "a: b;")

    def test_invalid_css_reports_the_supplied_source(self) -> None:
        cases = (
            (".x { color: red;", "缺右花括号"),
            (".x { color: red; }}", "多右花括号"),
            ("@unknown {}", "未知 @ 规则"),
        )
        for css, label in cases:
            with self.subTest(case=label):
                with self.assertRaises(BoardBuildError) as caught:
                    scope_css(css, source="测试样式")
                self.assertIn("测试样式", str(caught.exception))


class BuildFragmentTests(WorkDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.index_html = (PROJECT_ROOT / "panel/index.html").read_text(encoding="utf-8")
        self.fragment = build_fragment(self.index_html, BASE_URL)

    def test_fragment_contains_only_the_board_markup(self) -> None:
        for expected in (
            'class="stage stage--unlit"',
            'id="startup"',
            'id="startupSkip"',
            'class="credit"',
        ):
            self.assertIn(expected, self.fragment)
        for forbidden in (
            'id="workbench"',
            'class="workbench"',
            "wb__",
            "<main",
            "<script",
            'id="replay"',
        ):
            self.assertNotIn(forbidden, self.fragment)

        self.assertEqual(self.fragment.count('id="startupReplay"'), 1)
        credit = re.search(r'<p class="credit">.*?</p>', self.fragment, re.S)
        self.assertIsNotNone(credit)
        self.assertIn('id="startupReplay"', credit.group(0))

    def test_fragment_rewrites_every_src_to_the_supplied_base(self) -> None:
        sources = re.findall(r'\bsrc="([^"]*)"', self.fragment)
        self.assertTrue(sources)
        for source in sources:
            self.assertTrue(source.startswith(BASE_URL), source)
        self.assertNotIn('src="assets/', self.fragment)


class BuildConfTests(WorkDirTestCase):
    def test_public_constants_and_error_type(self) -> None:
        self.assertEqual(board.ROOT_ID, "stepchan-root")
        self.assertEqual(board.ROOT_SELECTOR, ROOT)
        self.assertIsInstance(board.BOARD_VERSION, str)
        self.assertTrue(board.BOARD_VERSION)
        self.assertEqual(board.METAS, EXPECTED_METAS)
        self.assertTrue(issubclass(BoardBuildError, RuntimeError))

    def test_conf_schema_and_metadata_match_independent_reads(self) -> None:
        conf = build_conf(PROJECT_ROOT, BASE_URL)
        self.assertEqual(
            set(conf),
            {"version", "host", "voiceBase", "css", "html", "layoutJs", "panelJs", "startupJs", "metas"},
        )
        self.assertEqual(set(conf["metas"]), set(EXPECTED_METAS))
        self.assertEqual(conf["version"], board.BOARD_VERSION)
        self.assertEqual(conf["host"], "127.0.0.1")
        self.assertEqual(conf["voiceBase"], "http://127.0.0.1:49152/abcdef/audio/")
        for key in ("css", "html", "layoutJs", "panelJs", "startupJs"):
            self.assertIsInstance(conf[key], str, key)

        expected_metas = {}
        for name, filename in EXPECTED_METAS.items():
            path = PROJECT_ROOT / "panel/assets" / filename
            text = path.read_text(encoding="utf-8")
            match = re.search(
                r"window\.[A-Za-z_$][\w$]*\s*=\s*(\{.*\})\s*;?\s*$",
                text,
                re.S,
            )
            self.assertIsNotNone(match, str(path))
            expected_metas[name] = json.loads(match.group(1))
            self.assertIsInstance(conf["metas"][name], dict, name)
        self.assertEqual(conf["metas"], expected_metas)

    def test_voice_base_is_normalized_outside_panel(self) -> None:
        conf = build_conf(PROJECT_ROOT, BASE_URL.rstrip("/"))
        self.assertEqual(conf["voiceBase"], "http://127.0.0.1:49152/abcdef/audio/")

    def test_asset_urls_have_no_relative_assets_left(self) -> None:
        conf = build_conf(PROJECT_ROOT, BASE_URL)
        self.assertNotIn("`assets/", conf["panelJs"])
        self.assertNotIn("`assets/", conf["startupJs"])
        for token in ('url("assets/', "url(assets/", "url('assets/"):
            self.assertNotIn(token, conf["css"])
        self.assertNotIn('src="assets/', conf["html"])


class BuildInitScriptTests(WorkDirTestCase):
    def test_init_script_embeds_conf_and_keeps_board_first_line(self) -> None:
        conf = build_conf(PROJECT_ROOT, BASE_URL)
        board_js = (PROJECT_ROOT / "integration/embed/board.js").read_text(encoding="utf-8")
        script = build_init_script(PROJECT_ROOT, BASE_URL)

        self.assertNotIn("__STEPCHAN_CONF__", script)
        self.assertTrue(script.startswith(board_js.splitlines()[0]))
        voice_marker = "window.StepChanVoice = { base: CONF.voiceBase, enabled: Boolean(CONF.voiceBase) };"
        self.assertIn(voice_marker, script)
        self.assertLess(script.index(voice_marker), script.index("runScript(CONF.panelJs"))
        self.assertIn("delete window.StepChanVoice;", script)
        match = re.search(r"(?m)^  const CONF = (.*);$", script)
        self.assertIsNotNone(match, "注入脚本里找不到 const CONF 行")
        self.assertEqual(json.loads(match.group(1)), conf)

    def test_init_script_passes_node_syntax_check(self) -> None:
        if not NODE.is_file():
            self.skipTest("找不到 /opt/homebrew/bin/node")
        script = build_init_script(PROJECT_ROOT, BASE_URL)
        init_js = self.work / "init.js"
        init_js.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [str(NODE), "--check", str(init_js)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            "node --check 失败：\n{}{}".format(result.stdout, result.stderr),
        )


class BuildFailureTests(WorkDirTestCase):
    def _make_mini_project(self, name: str) -> Path:
        root = self.work / name
        for relative in MINI_PROJECT_FILES:
            source = PROJECT_ROOT / relative
            size = source.stat().st_size
            self.assertLessEqual(size, 128 * 1024, "{} 不应复制进小型测试项目".format(source))
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read_bytes())
        return root

    def test_board_placeholder_must_appear_exactly_once(self) -> None:
        for count in (0, 2):
            with self.subTest(count=count):
                root = self._make_mini_project("placeholder-{}".format(count))
                path = root / "integration/embed/board.js"
                text = path.read_text(encoding="utf-8")
                # 先清掉源文件里的所有占位符，再精确放回 0 个或 2 个；
                # 直接逐个替换会在源文件已有两个占位符时造出四个。
                text = re.sub(r"__STEPCHAN_CONF__", "", text)
                if count:
                    text, replacements = re.subn(
                        r"(?m)^(\s*const CONF\s*=\s*);",
                        r"\1" + "__STEPCHAN_CONF__" * count + ";",
                        text,
                        count=1,
                    )
                    self.assertEqual(replacements, 1, "小型项目里找不到 const CONF 行")
                self.assertEqual(text.count("__STEPCHAN_CONF__"), count)
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(BoardBuildError) as caught:
                    build_init_script(root, BASE_URL)
                message = str(caught.exception)
                self.assertIn("board.js", message)
                self.assertIn("__STEPCHAN_CONF__", message)

    def test_invalid_metadata_json_reports_the_meta_file(self) -> None:
        root = self._make_mini_project("invalid-meta")
        path = root / "panel/assets/think.meta.js"
        path.write_text('window.stepThinkMeta = {"frame": };\n', encoding="utf-8")
        with self.assertRaises(BoardBuildError) as caught:
            build_conf(root, BASE_URL)
        message = str(caught.exception)
        self.assertIn("think.meta.js", message)
        self.assertIn("合法 JSON", message)

    def test_missing_fragment_markers_report_index_and_direction(self) -> None:
        cases = (
            (
                "start",
                '<div class="stage stage--unlit"',
                '<div class="stage"',
                "起点标记",
            ),
            (
                "end",
                "<!-- UI 层：工作台 -->",
                "<!-- 工作台标记已移除 -->",
                "终点标记",
            ),
        )
        for name, old, new, expected in cases:
            with self.subTest(marker=name):
                root = self._make_mini_project("missing-marker-{}".format(name))
                path = root / "panel/index.html"
                text = path.read_text(encoding="utf-8")
                self.assertIn(old, text)
                path.write_text(text.replace(old, new, 1), encoding="utf-8")
                with self.assertRaises(BoardBuildError) as caught:
                    build_conf(root, BASE_URL)
                message = str(caught.exception)
                self.assertIn("index.html", message)
                self.assertIn(expected, message)

    def test_unbalanced_panel_css_reports_the_file(self) -> None:
        root = self._make_mini_project("unbalanced-css")
        path = root / "panel/panel.css"
        path.write_text(".broken { color: red;\n", encoding="utf-8")
        with self.assertRaises(BoardBuildError) as caught:
            build_conf(root, BASE_URL)
        message = str(caught.exception)
        self.assertIn("panel.css", message)
        self.assertIn("闭合", message)


if __name__ == "__main__":
    unittest.main()
