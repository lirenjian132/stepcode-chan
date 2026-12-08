"""AssetServer 的单元测试：只访问 127.0.0.1 随机端口，不走系统代理。"""

from __future__ import annotations

import http.client
import os
import subprocess
import unittest
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from integration.stepchan import assets as assets_module
from integration.stepchan.assets import AssetServer


WORK = Path(__file__).resolve().parent / ".work"
TRASH = "/opt/homebrew/bin/trash"


def trash_path(path: Path) -> None:
    if path.exists() or path.is_symlink():
        subprocess.run([TRASH, str(path)], check=True, stdout=subprocess.DEVNULL)




class RangeParsingTests(unittest.TestCase):
    def test_超长数字串的_Range_按不合格处理(self):
        # 新版 Python 的 int() 对超长十进制串会抛 ValueError；位数离谱的 Range 一律退回整份，行为和版本无关
        digits = "9" * 5000
        self.assertIsNone(assets_module._parse_range("bytes=0-" + digits, 100))
        self.assertIsNone(assets_module._parse_range("bytes=" + digits + "-1", 100))
        self.assertIsNone(assets_module._parse_range("bytes=-" + digits, 100))

    def test_常规_Range_不变(self):
        self.assertEqual(assets_module._parse_range("bytes=0-49", 100), (0, 49))
        self.assertEqual(assets_module._parse_range("bytes=50-", 100), (50, 99))
        self.assertEqual(assets_module._parse_range("bytes=-20", 100), (80, 99))
        self.assertEqual(assets_module._parse_range("bytes=100-", 100), (-1, -1))
        self.assertIsNone(assets_module._parse_range("bytes=5-1", 100))
        self.assertIsNone(assets_module._parse_range("bytes=-", 100))
        self.assertIsNone(assets_module._parse_range("items=0-9", 100))
        self.assertEqual(assets_module._parse_range("bytes=0-99999999999999999999", 100), (0, 99))

class AssetServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        WORK.mkdir(parents=True, exist_ok=True)
        cls.work = WORK / ("assets-{}-{}".format(os.getpid(), uuid.uuid4().hex))
        cls.root = cls.work / "public"
        cls.root.mkdir(parents=True)
        cls.prefix = "abc123"
        cls.files = {
            "clip.webm": (b"0123456789", "video/webm"),
            "movie.mp4": (b"mp4", "video/mp4"),
            "voice.wav": (b"wav", "audio/wav"),
            "vector.webp": (b"webp", "image/webp"),
            "pic.png": (b"png", "image/png"),
            "photo.jpg": (b"jpg", "image/jpeg"),
            "photo.jpeg": (b"jpeg", "image/jpeg"),
            "script.js": (b"js", "text/javascript; charset=utf-8"),
            "module.mjs": (b"mjs", "text/javascript; charset=utf-8"),
            "style.css": (b"css", "text/css; charset=utf-8"),
            "data.json": (b"{}", "application/json; charset=utf-8"),
            "page.html": (b"<p>ok</p>", "text/html; charset=utf-8"),
            "font.woff2": (b"font", "font/woff2"),
            "unknown.bin": (b"bin", "application/octet-stream"),
        }
        for rel, (content, _mime) in cls.files.items():
            (cls.root / rel).write_bytes(content)
        (cls.root / "large.bin").write_bytes(b"x" * (256 * 1024))
        (cls.root / "folder").mkdir()
        (cls.root / "folder" / "inside.txt").write_bytes(b"inside")
        (cls.work / "outside.txt").write_bytes(b"outside")
        (cls.root / "escape.txt").symlink_to(cls.work / "outside.txt")
        (cls.root / "inside-link.webm").symlink_to(cls.root / "clip.webm")
        cls.opener = build_opener(ProxyHandler({}))

    @classmethod
    def tearDownClass(cls) -> None:
        trash_path(cls.work)

    def setUp(self) -> None:
        self.server = AssetServer(self.root, prefix=self.prefix).start()

    def tearDown(self) -> None:
        self.server.stop()

    def request(self, path: str, method: str = "GET", headers=None):
        request = Request(self.server.origin + path, method=method, headers=headers or {})
        try:
            response = self.opener.open(request, timeout=3.0)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, response.read()

    def test_get_mime_cors_cache_and_accept_ranges(self) -> None:
        for rel, (content, mime) in self.files.items():
            with self.subTest(rel=rel):
                status, headers, body = self.request("/{}/{}".format(self.prefix, rel))
                self.assertEqual(status, 200)
                self.assertEqual(body, content)
                self.assertEqual(headers["Content-Type"], mime)
                self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
                self.assertEqual(headers["Cache-Control"], "public, max-age=3600")
                self.assertEqual(headers["Accept-Ranges"], "bytes")
                self.assertEqual(int(headers["Content-Length"]), len(content))

    def test_single_ranges(self) -> None:
        cases = [
            ("bytes=2-5", b"2345", "bytes 2-5/10", 4),
            ("bytes=7-", b"789", "bytes 7-9/10", 3),
            ("bytes=-3", b"789", "bytes 7-9/10", 3),
            ("bytes=8-99", b"89", "bytes 8-9/10", 2),
        ]
        for value, expected, content_range, length in cases:
            with self.subTest(value=value):
                status, headers, body = self.request(
                    "/{}/clip.webm".format(self.prefix), headers={"Range": value}
                )
                self.assertEqual(status, 206)
                self.assertEqual(body, expected)
                self.assertEqual(headers["Content-Range"], content_range)
                self.assertEqual(int(headers["Content-Length"]), length)
                self.assertEqual(headers["Accept-Ranges"], "bytes")
                self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    def test_multipart_and_invalid_ranges_fall_back_to_full_200(self) -> None:
        for value in ("bytes=0-1,4-5", "bytes=5-3", "bytes=-0", "bytes=abc"):
            with self.subTest(value=value):
                status, headers, body = self.request(
                    "/{}/clip.webm".format(self.prefix), headers={"Range": value}
                )
                self.assertEqual(status, 200)
                self.assertEqual(body, b"0123456789")
                self.assertIsNone(headers["Content-Range"])
                self.assertEqual(int(headers["Content-Length"]), 10)

    def test_out_of_bounds_range_returns_416(self) -> None:
        for value in ("bytes=10-", "bytes=99-100"):
            with self.subTest(value=value):
                status, headers, body = self.request(
                    "/{}/clip.webm".format(self.prefix), headers={"Range": value}
                )
                self.assertEqual(status, 416)
                self.assertEqual(body, b"")
                self.assertEqual(headers["Content-Range"], "bytes */10")
                self.assertEqual(int(headers["Content-Length"]), 0)
                self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    def test_wrong_prefix_and_traversal_are_404(self) -> None:
        paths = [
            "/other/clip.webm",
            "/clip.webm",
            "/{}/../outside.txt".format(self.prefix),
            "/{}/%2e%2e/outside.txt".format(self.prefix),
            "/{}/escape.txt".format(self.prefix),
            "/{}/folder".format(self.prefix),
            "/{}/missing.webm".format(self.prefix),
        ]
        for path in paths:
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertEqual(body, b"")
                self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    def test_symlink_inside_root_is_allowed(self) -> None:
        status, _headers, body = self.request("/{}/inside-link.webm".format(self.prefix))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"0123456789")

    def test_head_has_headers_but_no_body(self) -> None:
        status, headers, body = self.request("/{}/clip.webm".format(self.prefix), method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(int(headers["Content-Length"]), 10)
        self.assertEqual(headers["Content-Type"], "video/webm")

    def test_options_preflight_and_wrong_prefix(self) -> None:
        status, headers, body = self.request("/{}/clip.webm".format(self.prefix), method="OPTIONS")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertEqual(headers["Access-Control-Allow-Methods"], "GET, HEAD, OPTIONS")
        self.assertEqual(headers["Access-Control-Allow-Headers"], "Range, Content-Type")
        status, _headers, _body = self.request("/wrong/clip.webm", method="OPTIONS")
        self.assertEqual(status, 404)

    def test_unsupported_method_is_405(self) -> None:
        status, headers, body = self.request("/{}/clip.webm".format(self.prefix), method="POST")
        self.assertEqual(status, 405)
        self.assertEqual(body, b"")
        self.assertEqual(headers["Allow"], "GET, HEAD, OPTIONS")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    def test_url_join_and_generated_prefix(self) -> None:
        self.assertEqual(
            self.server.url("video/clip.webm"),
            "{}/{}/video/clip.webm".format(self.server.origin, self.prefix),
        )
        first = AssetServer(self.root)
        second = AssetServer(self.root)
        self.assertRegex(first.prefix, r"^[0-9a-f]+$")
        self.assertRegex(second.prefix, r"^[0-9a-f]+$")
        self.assertNotEqual(first.prefix, second.prefix)
        self.assertGreater(urlsplit(self.server.origin).port, 0)

    def test_client_disconnect_does_not_break_server(self) -> None:
        parts = urlsplit(self.server.origin)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=3.0)
        try:
            connection.request("GET", "/{}/large.bin".format(self.prefix))
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read(1)
        finally:
            connection.close()
        status, _headers, body = self.request("/{}/clip.webm".format(self.prefix))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"0123456789")

    def test_stop_closes_listening_socket(self) -> None:
        origin = self.server.origin
        self.server.stop()
        self.server.stop()
        with self.assertRaises(URLError):
            self.opener.open(origin + "/{}/clip.webm".format(self.prefix), timeout=1.0)


if __name__ == "__main__":
    unittest.main()
