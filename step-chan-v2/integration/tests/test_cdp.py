"""PipeBrowser 的单元测试：假 CDP 对端跑在管道上，不启动任何浏览器。"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

from integration.stepchan import cdp as cdp_module
from integration.stepchan.cdp import CdpError, PipeBrowser


WORK = Path(__file__).resolve().parent / ".work"
TRASH = "/opt/homebrew/bin/trash"


FAKE_SOURCE = r'''
import errno
import fcntl
import json
import os
import sys
import time

inbuf = b""


def write_raw(data):
    view = memoryview(data)
    while view:
        written = os.write(4, view)
        if written <= 0:
            raise BrokenPipeError("short write")
        view = view[written:]


def send(message):
    write_raw(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\0")


def read_message():
    global inbuf
    while True:
        chunk = os.read(3, 65536)
        if not chunk:
            return None
        inbuf += chunk
        while b"\0" in inbuf:
            raw, inbuf = inbuf.split(b"\0", 1)
            return json.loads(raw)


def respond(message_id, result=None, error=None, session=None):
    if result is not None:
        result = dict(result)
        if session is not None:
            result["sessionId"] = session
    response = {"id": message_id}
    if result is not None:
        response["result"] = result
    if error is not None:
        response["error"] = error
    send(response)


# 不靠 os.listdir("/dev/fd")：它在部分平台会 dup 目录 fd，量到的是探针自己开出来的描述符。
# fcntl 只查询，不新增 fd；继承下来的应严格只有 0～4。
fds = []
for candidate in range(1024):
    try:
        fcntl.fcntl(candidate, fcntl.F_GETFD)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            continue
        raise
    fds.append(candidate)
send({"method": "Test.fds", "params": {
    "fds": fds,
    "pid": os.getpid(),
    "argv": sys.argv[1:],
}})
# 两条合法事件之间夹一条坏帧，读线程必须跳过它而不是退出。
write_raw("{不是json".encode("utf-8") + b"\0")
send({"method": "Runtime.consoleAPICalled", "params": {
    "type": "log",
    "args": [{"type": "string", "value": "fake-ready"}],
}})

TARGETS = [
    {"targetId": "shell", "type": "page", "url": "data:text/html,shell", "title": "shell"},
    {"targetId": "main", "type": "page", "url": "http://127.0.0.1:3000/#token=test", "title": "main"},
    {"targetId": "worker", "type": "service_worker", "url": "http://127.0.0.1:3000/sw.js", "title": "worker"},
]

while True:
    message = read_message()
    if message is None:
        break
    method = message.get("method")
    params = message.get("params") or {}
    session = message.get("sessionId")
    message_id = message.get("id")
    if method == "Target.getTargets":
        respond(message_id, {"targetInfos": TARGETS}, session=session)
    elif method == "Target.attachToTarget":
        respond(message_id, {"sessionId": "session-test", "flatten": params.get("flatten")}, session=session)
    elif method == "Runtime.evaluate":
        expression = params.get("expression", "")
        if "throw new Error" in expression:
            respond(message_id, {"exceptionDetails": {
                "text": "Uncaught",
                "exception": {"description": "Error: boom"},
            }}, session=session)
        else:
            respond(message_id, {"result": {"value": {"echo": params}}}, session=session)
    elif method == "Echo":
        respond(message_id, {"params": params}, session=session)
    elif method == "Fail":
        respond(message_id, error={"code": -32001, "message": "fake failure"}, session=session)
    elif method == "Big":
        # 一条大应答，分成小块、隔几毫秒写一块：这一帧要跨多次读取才到齐
        frame = (b'{"id":' + str(message_id).encode("ascii") + b',"result":{"value":"' + b"x" * params["size"] + b'"}}\0')
        for at in range(0, len(frame), 1000):
            write_raw(frame[at:at + 1000])
            time.sleep(0.002)
    elif method == "Split":
        # 同一次写入里：一条完整的应答后面跟着半条事件，剩下的一半过一会儿才来
        first = b'{"id":' + str(message_id).encode("ascii") + b',"result":{"ok":true}}\0'
        event = b'{"method":"Split.half","params":{"pad":"' + b"y" * 200000 + b'"}}\0'
        write_raw(first + event[:70000])
        time.sleep(0.05)
        write_raw(event[70000:])
    elif method == "Flood":
        for n in range(params["count"]):
            send({"method": "Flood.n", "params": {"n": n}})
        respond(message_id, {"done": params["count"]}, session=session)
    elif method == "Browser.close":
        respond(message_id, {}, session=session)
        time.sleep(0.02)
        break
    elif method == "Exit":
        respond(message_id, {}, session=session)
        break
    else:
        respond(message_id, error={"code": -32601, "message": "unknown method"}, session=session)
'''


def trash_path(path: Path) -> None:
    if path.exists() or path.is_symlink():
        subprocess.run([TRASH, str(path)], check=True, stdout=subprocess.DEVNULL)


class PipeBrowserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clients = []

    def tearDown(self) -> None:
        for client in list(reversed(self.clients)):
            self._stop_client(client)

    def _launch(self, stderr=subprocess.PIPE) -> PipeBrowser:
        client = PipeBrowser()
        self.clients.append(client)
        client.launch(
            [sys.executable, "-I", "-S", "-B", "-u", "-c", FAKE_SOURCE, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
        return client

    def _stop_client(self, client: PipeBrowser) -> None:
        if client in self.clients:
            self.clients.remove(client)
        if client._proc is None:
            return
        try:
            client.close()
            try:
                client.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                client.terminate()
                client.wait(timeout=5.0)
        finally:
            proc = client._proc
            if proc is not None and proc.stderr is not None:
                try:
                    if proc.poll() is not None:
                        data = proc.stderr.read()
                        if data:
                            sys.stderr.write(data.decode("utf-8", errors="replace"))
                finally:
                    proc.stderr.close()

    def test_launch_call_and_startup_events(self) -> None:
        client = self._launch()
        result = client.call("Echo", {"hello": "world"})
        self.assertEqual(result["params"], {"hello": "world"})
        first = client.wait_event("Test.fds", timeout=2.0)
        second = client.wait_event("Runtime.consoleAPICalled", timeout=2.0)
        self.assertEqual(first["params"]["fds"], [0, 1, 2, 3, 4])
        self.assertEqual(first["params"]["argv"][-1], "--remote-debugging-pipe")
        self.assertEqual(second["params"]["args"][0]["value"], "fake-ready")
        self.assertEqual(len(client.events()), 2)
        self.assertEqual(len(client.events("Runtime.consoleAPICalled")), 1)
        self.assertEqual(client.events("Test.fds"), [first])

    def test_take_events_removes_only_the_asked_kind(self) -> None:
        client = self._launch()
        client.wait_event("Test.fds", timeout=2.0)
        client.wait_event("Runtime.consoleAPICalled", timeout=2.0)

        taken = client.take_events("Runtime.consoleAPICalled")

        self.assertEqual([event["method"] for event in taken], ["Runtime.consoleAPICalled"])
        self.assertEqual(client.events("Runtime.consoleAPICalled"), [])
        self.assertEqual(len(client.events()), 1)
        self.assertEqual(client.take_events()[0]["method"], "Test.fds")
        self.assertEqual(client.events(), [])

    def test_frame_split_across_reads_is_assembled(self) -> None:
        # 回传的结果一大（截图、录屏帧、大段文本），这一帧就要跨多次读取才到齐：不能丢
        client = self._launch()
        result = client.call("Big", {"size": 300000}, timeout=5.0)
        self.assertEqual(len(result["value"]), 300000)
        # 这帧收全之后管道照常是通的
        self.assertEqual(client.call("Echo", {"n": 1})["params"], {"n": 1})

    def test_partial_frame_after_a_complete_one_is_kept(self) -> None:
        # 同一次读取里：一条完整的后面跟着半条，后半截要留着等下一块拼上
        client = self._launch()
        self.assertEqual(client.call("Split", {}, timeout=5.0), {"ok": True})
        event = client.wait_event("Split.half", timeout=5.0)
        self.assertEqual(len(event["params"]["pad"]), 200000)

    def test_launch_with_closed_standard_fds_still_works(self) -> None:
        # 启动器自己的 0 / 1 / 2 都关着时（守护化封装、测试桩）：os.pipe() 会把管道端发到 0 号上，
        # 不先补上就会被子进程的 /dev/null 盖掉——浏览器读到 EOF 起一下就退。放到子进程里跑，不动测试进程自己的标准流。
        WORK.mkdir(parents=True, exist_ok=True)
        result_path = WORK / ("closed-std-{}.txt".format(uuid.uuid4().hex))
        self.addCleanup(trash_path, result_path)
        child = r"""
import json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
from integration.stepchan import cdp
os.close(0)
os.close(1)
os.close(2)
browser = cdp.PipeBrowser()
browser.launch([sys.executable, "-I", "-S", "-B", "-u", "-c", sys.argv[2], "serve"],
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    value = browser.call("Echo", {"hello": "world"}, timeout=5.0)["params"]
    browser.close()
    browser.wait(timeout=5)
    outcome = {"ok": True, "value": value}
except Exception as exc:
    outcome = {"ok": False, "error": repr(exc)[:200]}
with open(sys.argv[3], "w", encoding="utf-8") as handle:
    handle.write(json.dumps(outcome))
"""
        project_root = Path(__file__).resolve().parents[2]
        proc = subprocess.run(
            [sys.executable, "-B", "-c", child, str(project_root), FAKE_SOURCE, str(result_path)],
            cwd=str(project_root), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40,
        )
        self.assertTrue(result_path.is_file(), "子进程没写出结果：{}".format(proc.stderr.decode("utf-8", "replace")[-300:]))
        outcome = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["value"], {"hello": "world"})

    def test_event_list_is_capped(self) -> None:
        # 没人取的事件不能无限堆着：超上限丢最旧的，新的都在
        client = self._launch()
        self.assertEqual(client.call("Flood", {"count": 2600}, timeout=10.0), {"done": 2600})
        events = client.events()
        self.assertEqual(len(events), cdp_module._MAX_EVENTS)
        # 开头的两条启动事件和最早的 600 条洪峰事件被丢掉，剩下的从第 600 条起
        self.assertEqual(events[0]["params"]["n"], 2600 - cdp_module._MAX_EVENTS)
        self.assertEqual(events[-1]["params"]["n"], 2599)

    def test_wait_event_timeout(self) -> None:
        client = self._launch()
        client.wait_event("Test.fds", timeout=2.0)
        with self.assertRaises(TimeoutError):
            client.wait_event("Never.happens", timeout=0.1)

    def test_find_page_filters_type_and_prefix(self) -> None:
        client = self._launch()
        target = client.find_page("http://127.0.0.1", timeout=2.0)
        self.assertEqual(target["targetId"], "main")
        with self.assertRaises(TimeoutError):
            client.find_page("http://127.0.0.1:9999", timeout=0.1)

    def test_find_page_survives_a_slow_query(self) -> None:
        # 刚启动的浏览器可能几秒钟不回一条查询：单次超时不算等不到页面
        client = self._launch()
        real_call = client.call
        slow = {"left": 1}

        def flaky(method, params=None, session=None, timeout=20.0):
            if method == "Target.getTargets" and slow["left"] > 0:
                slow["left"] -= 1
                raise TimeoutError("CDP 命令超时: Target.getTargets")
            return real_call(method, params, session=session, timeout=timeout)

        with mock.patch.object(client, "call", side_effect=flaky):
            target = client.find_page("http://127.0.0.1", timeout=3.0)
        self.assertEqual(target["targetId"], "main")

    def test_attach_session_is_sent_on_later_commands(self) -> None:
        client = self._launch()
        target = client.find_page("http://127.0.0.1", timeout=2.0)
        session = client.attach(target["targetId"])
        self.assertEqual(session, "session-test")
        echoed = client.call("Echo", {"n": 1}, session=session)
        self.assertEqual(echoed["sessionId"], session)

    def test_evaluate_and_exception_details(self) -> None:
        client = self._launch()
        session = client.attach("main")
        value = client.evaluate(session, "1 + 2")
        self.assertEqual(value["echo"]["expression"], "1 + 2")
        self.assertTrue(value["echo"]["returnByValue"])
        self.assertTrue(value["echo"]["awaitPromise"])
        with self.assertRaises(CdpError) as caught:
            client.evaluate(session, "throw new Error('boom')")
        self.assertIn("Error: boom", caught.exception.message)

    def test_call_function_builds_expression(self) -> None:
        client = self._launch()
        session = client.attach("main")
        value = client.call_function(session, "(a, b) => a + b", 2, 3)
        self.assertEqual(value["echo"]["expression"], "((a, b) => a + b)(2,3)")
        # 一个参数时也不能装成数组传进去（状态名传过去必须还是那个字符串）
        value = client.call_function(session, "(s) => s", "think")
        self.assertEqual(value["echo"]["expression"], "((s) => s)(\"think\")")

    def test_error_object_becomes_cdp_error(self) -> None:
        client = self._launch()
        with self.assertRaises(CdpError) as caught:
            client.call("Fail")
        self.assertEqual(caught.exception.code, -32001)
        self.assertEqual(caught.exception.message, "fake failure")

    def test_close_then_wait_returns_zero(self) -> None:
        client = self._launch()
        client.close()
        self.assertEqual(client.wait(timeout=5.0), 0)
        self.assertFalse(client.running)

    def test_broken_pipe_after_peer_exits(self) -> None:
        client = self._launch()
        client.call("Exit")
        self.assertEqual(client.wait(timeout=5.0), 0)
        with self.assertRaises(BrokenPipeError):
            client.call("Echo", {})

    def test_fd_layout_when_pipe_ends_are_20_and_21(self) -> None:
        # 占满 3～19，使 os.pipe() 恰好返回 (20, 21)。这正好复现写死临时号 21/20 时会盖掉写端的坑。
        placeholders = []
        source = os.open(os.devnull, os.O_RDONLY)
        placeholders.append(source)
        seen_pipes = []
        real_pipe = os.pipe
        try:
            for fd in range(3, 20):
                try:
                    os.fstat(fd)
                except OSError as exc:
                    if exc.errno != errno.EBADF:
                        raise
                    placeholders.append(os.dup2(source, fd))
            def recording_pipe():
                pair = real_pipe()
                seen_pipes.append(pair)
                return pair
            with mock.patch("integration.stepchan.cdp.os.pipe", side_effect=recording_pipe):
                client = self._launch()
        finally:
            for fd in placeholders:
                os.close(fd)
        self.assertEqual(seen_pipes[0], (20, 21))
        event = client.wait_event("Test.fds", timeout=2.0)
        self.assertEqual(event["params"]["fds"], [0, 1, 2, 3, 4])
        self.assertEqual(client.call("Echo", {"fd": "ok"})["params"], {"fd": "ok"})

    @unittest.skipUnless(os.environ.get("STEPCHAN_TEST_CHROME") == "1", "设置 STEPCHAN_TEST_CHROME=1 才跑真 Chrome")
    def test_real_headless_chrome(self) -> None:
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if chrome is None and mac_chrome.is_file():
            chrome = str(mac_chrome)
        if chrome is None:
            self.skipTest("找不到 Google Chrome")
        WORK.mkdir(parents=True, exist_ok=True)
        profile = WORK / ("chrome-{}-{}".format(os.getpid(), uuid.uuid4().hex))
        profile.mkdir()
        self.addCleanup(trash_path, profile)
        client = PipeBrowser()
        self.addCleanup(self._stop_client, client)
        client.launch(
            [
                chrome,
                "--headless=new",
                "--user-data-dir={}".format(profile),
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        target = client.find_page("about:blank", timeout=15.0)
        session = client.attach(target["targetId"])
        self.assertEqual(client.evaluate(session, "1 + 2"), 3)
        self.assertEqual(client.call_function(session, "(a, b) => a + b", 4, 5), 9)
        self.assertEqual(client.call_function(session, "(s) => typeof s + ':' + s", "think"), "string:think")


if __name__ == "__main__":
    unittest.main()
