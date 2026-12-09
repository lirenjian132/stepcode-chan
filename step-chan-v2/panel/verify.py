"""深色技术档案 + 五步访问协议 + 全息角色舱验证入口。

用法：
    python3 verify.py                 # 全部九组
    python3 verify.py --startup       # protocol + motion + resilience 启动子集
    python3 verify.py --audio         # 只跑音频
    python3 verify.py --late          # 授权与晚到事件子集
    python3 verify.py --preflight     # 只跑静态预检与 board 构建
    python3 verify.py --list          # 列组与静态断言点
    python3 verify.py [url]

截图与一次性取证只落 panel/work/。任一断言失败或脚本异常都以非零状态退出。
"""
from __future__ import annotations

import ast
import json
import sys
import traceback
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_core import DEFAULT_URL, MODULE_FILES, ROOT, Report, Watcher, preflight
from verify_assets import assets
from verify_protocol import motion, protocol, protocol_late
from verify_state import states
from verify_audio import audio
from verify_integration import holo_pod_layout, integration_contract, resilience_a11y


GROUPS = (
    ("preflight", "静态预检与构建"),
    ("assets", "素材、水印与循环结构"),
    ("protocol", "五步访问协议"),
    ("motion", "启动运动与合成器出帧"),
    ("holo_pod_layout", "全息角色舱布局"),
    ("states", "状态层与交叉淡化"),
    ("audio", "正式配音"),
    ("resilience_a11y", "回落与可访问性"),
    ("integration_contract", "接入契约"),
)


def assertion_sites():
    """统计静态 report.add 调用点与反面对照条数，供 --list 和交付报告使用。"""
    total, negatives = 0, 0
    per_file = {}
    for filename in MODULE_FILES:
        path = ROOT / filename
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        count, neg = 0, 0
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add" and node.args):
                continue
            label = node.args[0]
            if isinstance(label, ast.Constant) and isinstance(label.value, str):
                count += 1
                neg += label.value.startswith("反面对照：")
        per_file[filename] = {"assertions": count, "negativeControls": neg}
        total += count
        negatives += neg
    return {"total": total, "negativeControls": negatives, "files": per_file}


def print_rows(report):
    for row in report.rows:
        print(json.dumps(row, ensure_ascii=False))
    failed = report.failed
    print(f"\n{len(report.rows) - len(failed)}/{len(report.rows)} 项通过")
    if failed:
        print("未通过：", "；".join(row["check"] for row in failed))


def main():
    args = sys.argv[1:]
    url = next((arg for arg in args if not arg.startswith("--")), DEFAULT_URL)
    report = Report()
    watch = Watcher()
    crashed = False
    group_names = tuple(name for name, _ in GROUPS)

    preflight(report, group_names)
    if "--list" in args:
        counts = assertion_sites()
        print("组：", ", ".join(group_names))
        print(json.dumps(counts, ensure_ascii=False, indent=2))
        print_rows(report)
        sys.exit(1 if report.failed else 0)
    if report.failed:
        print_rows(report)
        sys.exit(1)
    if "--preflight" in args:
        print_rows(report)
        sys.exit(0)

    selected = []
    if "--audio" in args:
        selected.append(("audio", lambda browser: audio(browser, url, watch, report)))
    elif "--late" in args:
        selected.append(("late", lambda browser: protocol_late(browser, url, watch, report)))
    elif "--startup" in args:
        selected.extend([
            ("protocol", lambda browser: protocol(browser, url, watch, report)),
            ("motion", lambda browser: motion(browser, url, watch, report)),
            ("resilience_a11y", lambda browser: resilience_a11y(browser, url, watch, report, startup_only=True)),
        ])
    else:
        selected.extend([
            ("assets", lambda browser: assets(report)),
            ("protocol", lambda browser: protocol(browser, url, watch, report)),
            ("motion", lambda browser: motion(browser, url, watch, report)),
            ("holo_pod_layout", lambda browser: holo_pod_layout(browser, url, watch, report)),
            ("states", lambda browser: states(browser, url, watch, report)),
            ("audio", lambda browser: audio(browser, url, watch, report)),
            ("resilience_a11y", lambda browser: resilience_a11y(browser, url, watch, report)),
            ("integration_contract", lambda browser: integration_contract(report)),
        ])

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        try:
            for name, run in selected:
                try:
                    if name == "assets":
                        run(browser)
                    elif name == "integration_contract":
                        run(browser)
                    else:
                        run(browser)
                except Exception:
                    crashed = True
                    traceback.print_exc()
                    break
        finally:
            browser.close()

    print_rows(report)
    if crashed or report.failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
