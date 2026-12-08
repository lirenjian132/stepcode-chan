"""启动入口与 App 生成器的无副作用测试。"""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import unittest
import uuid
from pathlib import Path


_WORK_ROOT = Path(__file__).resolve().parent / ".work"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ENTRY_SCRIPT = _PROJECT_ROOT / "integration" / "bin" / "stepchan"
_GENERATOR = _PROJECT_ROOT / "integration" / "tools" / "make_app.py"
_APP_NAME = "StepCode 娘"
_APP_DIR_NAME = _APP_NAME + ".app"
_TRASH = "/opt/homebrew/bin/trash"


def trash_path(path: Path) -> None:
    if path.exists() or path.is_symlink():
        subprocess.run(
            [_TRASH, str(path)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


class EntryTests(unittest.TestCase):
    def setUp(self) -> None:
        _WORK_ROOT.mkdir(parents=True, exist_ok=True)
        self.case = _WORK_ROOT / ("entry-" + uuid.uuid4().hex)
        self.case.mkdir(parents=True)

    def tearDown(self) -> None:
        trash_path(self.case)

    def run_generator(self, out_dir: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["/usr/bin/python3", "-B", str(_GENERATOR), "--out", str(out_dir)],
            cwd=str(_PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )

    def assert_generator_ok(self, result: subprocess.CompletedProcess) -> None:
        self.assertEqual(
            result.returncode,
            0,
            "生成器失败：\nstdout:\n{}\nstderr:\n{}".format(
                result.stdout, result.stderr
            ),
        )

    def snapshot_app(self, app_dir: Path):
        return {
            str(path.relative_to(app_dir)): (
                path.read_bytes(),
                stat.S_IMODE(path.stat().st_mode),
            )
            for path in app_dir.rglob("*")
            if path.is_file()
        }

    def test_命令行入口从其他目录运行帮助并返回零(self):
        result = subprocess.run(
            [str(_ENTRY_SCRIPT), "--help"],
            cwd=str(self.case),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--no-inject", result.stdout)

    def test_生成器写出键值正确且可执行的应用包(self):
        out_dir = self.case / "输出 目录"
        self.assert_generator_ok(self.run_generator(out_dir))
        app_dir = out_dir / _APP_DIR_NAME

        with (app_dir / "Contents" / "Info.plist").open("rb") as handle:
            info = plistlib.load(handle)

        expected = {
            "CFBundleName": _APP_NAME,
            "CFBundleDisplayName": _APP_NAME,
            "CFBundleIdentifier": "local.stepchan.launcher",
            "CFBundleExecutable": _APP_NAME,
            "CFBundlePackageType": "APPL",
            "CFBundleVersion": "0.1.0",
            "CFBundleShortVersionString": "0.1.0",
            "LSUIElement": True,
            "NSHighResolutionCapable": True,
        }
        for key, value in expected.items():
            self.assertEqual(info.get(key), value, key)

        executable = app_dir / "Contents" / "MacOS" / _APP_NAME
        self.assertTrue(executable.is_file())
        self.assertTrue(os.access(executable, os.X_OK))
        self.assertEqual(stat.S_IMODE(executable.stat().st_mode), 0o755)

        source = executable.read_text(encoding="utf-8")
        lines = source.splitlines()
        self.assertEqual(lines[0], "#!/bin/bash")
        self.assertEqual(
            lines[1],
            'export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:$PATH"',
        )
        exec_lines = [line for line in lines if line.startswith("exec ")]
        self.assertEqual(len(exec_lines), 1)
        self.assertIn(str(_ENTRY_SCRIPT), exec_lines[0])
        self.assertIn('"$@"', exec_lines[0])
        self.assertTrue(Path(_ENTRY_SCRIPT).is_absolute())

    def test_连续生成两次不报错且结果一致(self):
        out_dir = self.case / "dist"
        first = self.run_generator(out_dir)
        self.assert_generator_ok(first)
        app_dir = out_dir / _APP_DIR_NAME
        first_snapshot = self.snapshot_app(app_dir)

        second = self.run_generator(out_dir)
        self.assert_generator_ok(second)
        second_snapshot = self.snapshot_app(app_dir)

        self.assertEqual(first_snapshot, second_snapshot)


if __name__ == "__main__":
    unittest.main()
