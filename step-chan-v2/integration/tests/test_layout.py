"""layout.js 的单元测试：一次交给 Node 计算全部用例，再在 Python 中断言。"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
LAYOUT_JS = PROJECT_ROOT / "integration/embed/layout.js"
NODE = Path("/opt/homebrew/bin/node")

HIDDEN = {"show": False, "figH": 0, "figW": 0, "chatW": None}
RESULT_KEYS = {"show", "figH", "figW", "chatW"}

# 期望值按任务里给的手算结果逐项写死，不在测试里复刻产品公式。
CASES = (
    ("height_limited", [889, 729, 0.5], {"show": True, "figH": 642, "figW": 321, "chatW": 518}),
    ("width_limited", [700, 1000, 0.5], {"show": True, "figH": 420, "figW": 210, "chatW": 440}),
    ("chat_capped", [1348, 1000, 0.5], {"show": True, "figH": 880, "figW": 440, "chatW": 720}),
    ("exact_minimum", [640, 729, 0.5], {"show": True, "figH": 300, "figW": 150, "chatW": 440}),
    ("one_pixel_too_narrow", [639, 729, 0.5], HIDDEN),
    (
        "lowered_minimum",
        [639, 729, 0.5, {"figMinH": 100}],
        {"show": True, "figH": 298, "figW": 149, "chatW": 440},
    ),
    (
        "lowered_chat_cap",
        [1348, 1000, 0.5, {"chatMax": 600}],
        {"show": True, "figH": 880, "figW": 440, "chatW": 600},
    ),
    ("zero_width", [0, 729, 0.5], HIDDEN),
    ("negative_height", [889, -1, 0.5], HIDDEN),
    ("zero_aspect", [889, 729, 0], HIDDEN),
    ("nan_width", ["NaN", 729, 0.5], HIDDEN),
)

CONSTANTS = {
    "CHAT_MIN": 440,
    "CHAT_MAX": 720,
    "GAP_LEFT": 32,
    "GAP_MID": 10,
    "GAP_RIGHT": 8,
    "FIG_VH": 0.88,
    "FIG_MIN_H": 300,
}

NODE_SCRIPT = r"""
const layout = require(process.argv[1]);
const cases = [
  { name: "height_limited", args: [889, 729, 0.5] },
  { name: "width_limited", args: [700, 1000, 0.5] },
  { name: "chat_capped", args: [1348, 1000, 0.5] },
  { name: "exact_minimum", args: [640, 729, 0.5] },
  { name: "one_pixel_too_narrow", args: [639, 729, 0.5] },
  { name: "lowered_minimum", args: [639, 729, 0.5, { figMinH: 100 }] },
  { name: "lowered_chat_cap", args: [1348, 1000, 0.5, { chatMax: 600 }] },
  { name: "zero_width", args: [0, 729, 0.5] },
  { name: "negative_height", args: [889, -1, 0.5] },
  { name: "zero_aspect", args: [889, 729, 0] },
  { name: "nan_width", args: [NaN, 729, 0.5] },
];
const results = cases.map(({ name, args }) => ({
  name,
  value: layout.compute(...args),
}));
process.stdout.write(JSON.stringify({
  exportKeys: Object.keys(layout).sort(),
  computeType: typeof layout.compute,
  constants: {
    CHAT_MIN: layout.CHAT_MIN,
    CHAT_MAX: layout.CHAT_MAX,
    GAP_LEFT: layout.GAP_LEFT,
    GAP_MID: layout.GAP_MID,
    GAP_RIGHT: layout.GAP_RIGHT,
    FIG_VH: layout.FIG_VH,
    FIG_MIN_H: layout.FIG_MIN_H,
  },
  results,
}));
"""


class LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not NODE.is_file():
            raise unittest.SkipTest("找不到 /opt/homebrew/bin/node")
        result = subprocess.run(
            [str(NODE), "-e", NODE_SCRIPT, str(LAYOUT_JS)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                "Node 计算 layout.js 失败：\n{}{}".format(result.stdout, result.stderr)
            )
        cls.payload = json.loads(result.stdout)

    def test_hand_calculated_cases(self) -> None:
        results = {item["name"]: item["value"] for item in self.payload["results"]}
        self.assertEqual(set(results), {name for name, _args, _expected in CASES})
        for name, _args, expected in CASES:
            with self.subTest(case=name):
                self.assertEqual(results[name], expected)

    def test_every_result_has_exactly_the_public_keys(self) -> None:
        for item in self.payload["results"]:
            with self.subTest(case=item["name"]):
                self.assertEqual(set(item["value"]), RESULT_KEYS)

    def test_node_export_has_compute_and_all_constants(self) -> None:
        self.assertEqual(self.payload["computeType"], "function")
        self.assertIn("compute", self.payload["exportKeys"])
        for name, expected in CONSTANTS.items():
            with self.subTest(constant=name):
                self.assertIn(name, self.payload["exportKeys"])
                self.assertEqual(self.payload["constants"][name], expected)


if __name__ == "__main__":
    unittest.main()
