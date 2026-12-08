#!/usr/bin/python3
"""生成可由访达双击的 StepCode 娘启动 App。"""

from __future__ import annotations

import argparse
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path


APP_NAME = "StepCode 娘"
APP_DIR_NAME = APP_NAME + ".app"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENTRY_SCRIPT = PROJECT_ROOT / "integration" / "bin" / "stepchan"
TRASH = "/opt/homebrew/bin/trash"


def _trash_existing_app(app_dir: Path) -> None:
    """旧产物只移入废纸篓；不使用任何直接删除接口。"""
    if not (app_dir.exists() or app_dir.is_symlink()):
        return
    subprocess.run(
        [TRASH, str(app_dir)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def build_app(out_dir: Path) -> Path:
    """在 out_dir 下生成 App，并返回应用包路径。"""
    out_dir = out_dir.expanduser().resolve()
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError("输出目录已存在，但不是目录：{}".format(out_dir))

    entry_script = ENTRY_SCRIPT.resolve()
    if not entry_script.is_file():
        raise FileNotFoundError("找不到启动入口：{}".format(entry_script))

    app_dir = out_dir / APP_DIR_NAME
    _trash_existing_app(app_dir)

    contents_dir = app_dir / "Contents"
    macos_dir = contents_dir / "MacOS"
    macos_dir.mkdir(parents=True)

    info = {
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleIdentifier": "local.stepchan.launcher",
        "CFBundleExecutable": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "0.1.0",
        "CFBundleShortVersionString": "0.1.0",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
    }
    with (contents_dir / "Info.plist").open("wb") as handle:
        plistlib.dump(info, handle, fmt=plistlib.FMT_XML, sort_keys=False)

    executable = macos_dir / APP_NAME
    executable.write_text(
        "#!/bin/bash\n"
        'export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:$PATH"\n'
        'exec {} "$@"\n'.format(shlex.quote(str(entry_script))),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return app_dir


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生成 StepCode 娘启动 App")
    parser.add_argument(
        "--out",
        default=str(PROJECT_ROOT / "dist"),
        help="输出目录（默认：项目根目录下的 dist）",
    )
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        app_dir = build_app(Path(args.out))
    except Exception as exc:
        print("生成 App 失败：{}".format(exc), file=sys.stderr)
        return 1
    print("已生成：{}".format(app_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
