"""只给本机页面用的只读静态文件服务。

限制与坑：
- 只绑定 127.0.0.1 的随机端口；随机前缀不是鉴权，不能把这个服务暴露到局域网或公网。
- 只提供 root 内的普通文件，拒绝 ..、越界符号链接、目录和不存在的路径；不列目录、不记访问日志。
- 视频 seek 需要单段 Range；多段或格式不合法的 Range 按规范退回 200 全量。
- StepCode 页面与素材端口不同，而且视频要画进 canvas 读像素，因此所有响应都带 CORS *。
- MIME 自己查表，不用 mimetypes：系统库对 .webm / .js 的答案不稳定。
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import unquote, urlsplit


_MIME_TYPES = {
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".wav": "audio/wav",
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".woff2": "font/woff2",
}

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)", re.IGNORECASE)


def _parse_range(value: str, size: int) -> Optional[Tuple[int, int]]:
    """返回含首含尾的区间；None 表示 Range 不合格，(-1, -1) 表示越界。"""
    match = _RANGE_RE.fullmatch(value.strip())
    if match is None:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    # 位数超过 4000 的数字串（新版 Python 的 int() 上限是 4300 位，再长会抛 ValueError）当不合格的 Range：退回整份
    if len(first) > 4000 or len(last) > 4000:
        return None
    if first:
        start = int(first)
        if start >= size:
            return -1, -1
        if last:
            end = int(last)
            if end < start:
                return None
        else:
            end = size - 1
        return start, min(end, size - 1)
    suffix = int(last)
    if suffix <= 0:
        return None
    if size == 0:
        return -1, -1
    return max(0, size - suffix), size - 1


class _LocalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def __init__(self, address: Tuple[str, int], root: Path, prefix: str) -> None:
        self.asset_root = root
        self.asset_prefix = prefix
        super().__init__(address, _AssetHandler)


class _AssetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "StepChanAssets/1.0"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:
        # 这是注入启动器的本地服务，不把页面请求写进终端或日志。
        return

    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "public, max-age=3600")
        super().end_headers()

    def handle(self) -> None:
        # 浏览器可能 seek 到一半就关 socket；这不属于服务故障，不打印 traceback。
        try:
            super().handle()
        except OSError as exc:
            if exc.errno in (errno.EPIPE, errno.ECONNRESET, errno.ECONNABORTED, errno.ENOTCONN):
                self.close_connection = True
                return
            raise

    def _empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _method_not_allowed(self) -> None:
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = _method_not_allowed
    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_CONNECT = _method_not_allowed
    do_TRACE = _method_not_allowed

    def do_OPTIONS(self) -> None:
        try:
            decoded = unquote(urlsplit(self.path).path, errors="strict")
        except (UnicodeError, ValueError):
            self._empty(404)
            return
        marker = "/{}/".format(self.server.asset_prefix)
        if not decoded.startswith(marker):
            self._empty(404)
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        self._serve(send_body=True)

    def do_HEAD(self) -> None:
        self._serve(send_body=False)

    def _resolve_file(self) -> Optional[Path]:
        try:
            raw_path = urlsplit(self.path).path
            decoded = unquote(raw_path, errors="strict")
        except (UnicodeError, ValueError):
            return None
        marker = "/{}/".format(self.server.asset_prefix)
        if not decoded.startswith(marker):
            return None
        relative = decoded[len(marker):]
        # 双斜杠会让 Path 把绝对路径拼到 root 上；NUL 则在系统调用层才报错，都提前挡掉。
        if not relative or relative.startswith("/") or "\x00" in relative:
            return None
        if any(part == ".." for part in relative.split("/")):
            return None
        try:
            candidate = (self.server.asset_root / relative).resolve(strict=True)
            candidate.relative_to(self.server.asset_root)
            mode = candidate.stat().st_mode
        except (OSError, ValueError, RuntimeError):
            return None
        if not stat.S_ISREG(mode):
            return None
        return candidate

    def _serve(self, send_body: bool) -> None:
        candidate = self._resolve_file()
        if candidate is None:
            self._empty(404)
            return
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(candidate, flags)
        except OSError:
            self._empty(404)
            return
        try:
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode):
                self._empty(404)
                return
            size = file_stat.st_size
            range_value = self.headers.get("Range")
            if range_value is None:
                status = 200
                start, end = 0, size - 1
            else:
                parsed = _parse_range(range_value, size)
                if parsed == (-1, -1):
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */{}".format(size))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parsed is None:
                    status = 200
                    start, end = 0, size - 1
                else:
                    status = 206
                    start, end = parsed
            length = max(0, end - start + 1)
            self.send_response(status)
            self.send_header("Content-Type", _MIME_TYPES.get(candidate.suffix.lower(), "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", "bytes {}-{}/{}".format(start, end, size))
            self.end_headers()
            if not send_body or length == 0:
                return
            os.lseek(fd, start, os.SEEK_SET)
            remaining = length
            while remaining > 0:
                chunk = os.read(fd, min(1 << 16, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        finally:
            os.close(fd)


class AssetServer:
    """root 的只读 HTTP 服务；start() 后可用 origin / url() 访问。"""

    def __init__(self, root: os.PathLike, prefix: Optional[str] = None) -> None:
        self.root = Path(root).expanduser().resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError(str(self.root))
        if prefix is None:
            prefix = secrets.token_hex(16)
        if not isinstance(prefix, str) or re.fullmatch(r"[0-9a-fA-F]+", prefix) is None:
            raise ValueError("prefix 必须是非空十六进制路径段")
        self.prefix = prefix
        self.origin = ""
        self._httpd: Optional[_LocalHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "AssetServer":
        if self._httpd is not None:
            return self
        httpd = _LocalHTTPServer(("127.0.0.1", 0), self.root, self.prefix)
        thread = threading.Thread(
            target=httpd.serve_forever,
            name="stepchan-assets-{}".format(httpd.server_port),
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            httpd.server_close()
            raise
        self._httpd = httpd
        self._thread = thread
        self.origin = "http://127.0.0.1:{}".format(httpd.server_port)
        return self

    def url(self, rel: str) -> str:
        if not self.origin:
            raise RuntimeError("AssetServer 尚未 start")
        return "{}/{}/{}".format(self.origin, self.prefix, rel)

    def stop(self) -> None:
        httpd = self._httpd
        if httpd is None:
            return
        self._httpd = None
        httpd.shutdown()
        httpd.server_close()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
            if thread.is_alive():
                raise RuntimeError("素材服务线程未能停止")
