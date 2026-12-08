"""通过 Chromium 远程调试管道说话，不开网络端口。

限制与坑：
- 只实现启动方需要的 CDP 子集；不自动开启 Target.setDiscoverTargets，页面由 find_page 轮询。
- 子进程固定从 fd 3 读、往 fd 4 写，消息是 UTF-8 JSON 加一个 NUL。
- 不能在 preexec_fn 里 dup2：Python 3.9 会在 preexec_fn 之后关闭多余描述符，刚摆好的 fd 4 会消失。
  因此保留管道端原号，用 pass_fds 传进外层 /bin/sh，由 shell 先复制到两个空闲高号，再摆成 3/4，
  最后 exec 目标程序（pid 不变）。临时号动态避让，不能照抄 21/20：管道端本身可能正好占用它们。
- Electron 不保证有 Browser.getWindowForTarget，Emulation.setDeviceMetricsOverride 也可能无效；
  Browser.close 可能没有应答，close() 因此只做尽力发送。
- 本模块不会自动调用 Runtime.evaluate 里的函数；调用方须自己提供完整表达式，或用 call_function。
"""

from __future__ import annotations

import copy
import errno
import json
import os
import subprocess
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple


# 没被取走的 CDP 事件最多留多少条（超出丢最旧的）
_MAX_EVENTS = 2000


class CdpError(Exception):
    """CDP 对端返回的 error，或页面表达式抛出的异常。"""

    def __init__(self, code: Optional[int], message: Any, data: Any = None) -> None:
        self.code = code
        self.message = str(message)
        self.data = data
        label = "CDP 异常" if code is None else "CDP error {}".format(code)
        super().__init__("{}: {}".format(label, self.message))


class PipeBrowser:
    """一个子进程对应一条 CDP 管道；可多线程发命令，读线程统一分发。"""

    def __init__(self) -> None:
        self.pid: Optional[int] = None
        self._proc: Optional[subprocess.Popen] = None
        self._executable = ""
        self._read_fd: Optional[int] = None
        self._write_fd: Optional[int] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._condition = threading.Condition()
        self._write_lock = threading.Lock()
        self._next_id = 0
        self._pending_ids = set()
        self._responses: Dict[Any, Dict[str, Any]] = {}
        self._events: List[Dict[str, Any]] = []
        self._eof = False
        self._read_error: Optional[OSError] = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @staticmethod
    def _ensure_std_fds() -> None:
        """0 / 1 / 2 哪个是关着的就补成 /dev/null。

        os.pipe() 从最小的空闲号开始发：0 号关着时管道的读端就落在 0 上，接着 subprocess 启动子进程前
        把 /dev/null 盖到 0 号，调试管道的一端就没了——子进程立刻读到 EOF，浏览器起一下就退。"""
        for fd in (0, 1, 2):
            try:
                os.fstat(fd)
                continue
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
            opened = os.open(os.devnull, os.O_RDWR)
            if opened != fd:
                os.dup2(opened, fd)
                os.close(opened)

    @staticmethod
    def _free_temp_fds(protected: Iterable[int]) -> Tuple[int, int]:
        """挑两个空闲高号；protected 里的管道端原号绝不能当临时号。"""
        protected_set = set(protected)
        found: List[int] = []
        candidate = 21
        while len(found) < 2:
            try:
                os.fstat(candidate)
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
                if candidate not in protected_set:
                    found.append(candidate)
            candidate += 1
            if candidate > 1000000:
                raise RuntimeError("找不到可用的管道临时描述符")
        return found[0], found[1]

    def launch(
        self,
        argv: Iterable[Any],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[Any] = None,
        stdout: Any = None,
        stderr: Any = None,
        extra_args: Optional[Iterable[Any]] = None,
    ) -> "PipeBrowser":
        """启动 argv，并把 --remote-debugging-pipe 放在整个命令行的最后。"""
        if self._proc is not None:
            raise RuntimeError("同一个 PipeBrowser 只能 launch 一次")
        command = [os.fspath(item) for item in argv]
        if not command:
            raise ValueError("argv 不能为空")
        command.extend(os.fspath(item) for item in (extra_args or ()))
        command.append("--remote-debugging-pipe")

        self._ensure_std_fds()
        to_child_r, to_child_w = os.pipe()      # 父写 → 子读
        from_child_r, from_child_w = os.pipe()  # 子写 → 父读
        opened = [to_child_r, to_child_w, from_child_r, from_child_w]
        try:
            temp_read, temp_write = self._free_temp_fds((to_child_r, from_child_w))
            # 先在高号留副本，再摆 3/4；原号若已是 3 或 4 则不关，否则关掉。
            # 不能把临时号写死：例如 from_child_w 正好是 21 时，先做 21<&另一端会把待复制的写端盖掉。
            script = (
                "exec {tr}<&{cr} {tw}>&{cw}\n"
                "exec 3<&{tr} 4>&{tw}\n"
                "exec {tr}<&- {tw}>&-\n"
                '[ "{cr}" != 3 ] && [ "{cr}" != 4 ] && exec {cr}<&-\n'
                '[ "{cw}" != 3 ] && [ "{cw}" != 4 ] && exec {cw}>&-\n'
                'exec "$0" "$@"\n'
            ).format(tr=temp_read, tw=temp_write, cr=to_child_r, cw=from_child_w)
            proc = subprocess.Popen(
                ["/bin/sh", "-c", script, command[0]] + command[1:],
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                env=env,
                cwd=cwd,
                pass_fds=tuple(sorted(set((to_child_r, from_child_w)))),
                close_fds=True,
            )
        except BaseException:
            for fd in opened:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise

        # 父进程只保留读端与写端；子进程那份由 shell 搬好后已关闭。
        for fd in (to_child_r, from_child_w):
            try:
                os.close(fd)
            except OSError:
                pass
        self._proc = proc
        self.pid = proc.pid
        self._executable = command[0]
        self._read_fd = from_child_r
        self._write_fd = to_child_w
        self._reader_thread = threading.Thread(
            target=self._reader, name="cdp-pipe-reader-{}".format(proc.pid), daemon=True
        )
        self._reader_thread.start()
        return self

    def _reader(self) -> None:
        """按 NUL 分帧；坏帧跳过，应答按 id 分发，其余进事件表。"""
        assert self._read_fd is not None
        buffer = b""
        while True:
            try:
                chunk = os.read(self._read_fd, 1 << 16)
            except OSError as exc:
                self._finish_read(exc)
                return
            if not chunk:
                self._finish_read(None)
                return
            buffer += chunk
            while True:
                # 没找到帧尾就是这一帧还没到齐：整段留在 buffer 里等下一块。
                # （partition 在没找到分隔符时，第三个返回值是空的——接回 buffer 会把已经读到的前半帧丢掉）
                raw, separator, rest = buffer.partition(b"\0")
                if not separator:
                    break
                buffer = rest
                try:
                    message = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message:
                    message_id = message.get("id")
                    try:
                        hash(message_id)
                    except TypeError:
                        continue
                    with self._condition:
                        # 超时后迟到的应答直接丢弃，避免无界积累。
                        if message_id in self._pending_ids:
                            self._responses[message_id] = message
                            self._condition.notify_all()
                else:
                    with self._condition:
                        self._events.append(message)
                        # 没人取的事件不能一直堆着（调用方开了 Page.enable / Runtime.enable 之后，每次导航、
                        # 每条控制台消息都进这张表）：超上限就丢最旧的
                        if len(self._events) > _MAX_EVENTS:
                            del self._events[: len(self._events) - _MAX_EVENTS]
                        self._condition.notify_all()

    def _finish_read(self, error: Optional[OSError]) -> None:
        with self._condition:
            self._eof = True
            self._read_error = error
            self._condition.notify_all()

    def _broken_pipe(self) -> BrokenPipeError:
        if self._read_error is not None:
            return BrokenPipeError("CDP 管道读取失败: {}".format(self._read_error))
        return BrokenPipeError("CDP 管道已关闭")

    def _send(self, method: str, params: Optional[Dict[str, Any]], session: Optional[str]) -> int:
        if params is not None and not isinstance(params, dict):
            raise TypeError("params 必须是字典或 None")
        with self._condition:
            if self._eof:
                raise self._broken_pipe()
            if self._write_fd is None:
                raise BrokenPipeError("CDP 管道尚未启动")
            self._next_id += 1
            message_id = self._next_id
            self._pending_ids.add(message_id)
        message: Dict[str, Any] = {
            "id": message_id,
            "method": method,
            "params": {} if params is None else params,
        }
        if session is not None:
            message["sessionId"] = session
        try:
            payload = json.dumps(message, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\0"
            with self._write_lock:
                assert self._write_fd is not None
                view = memoryview(payload)
                while view:
                    written = os.write(self._write_fd, view)
                    if written <= 0:
                        raise BrokenPipeError("CDP 管道写入返回 0 字节")
                    view = view[written:]
        except BaseException as exc:
            with self._condition:
                self._pending_ids.discard(message_id)
            if isinstance(exc, OSError) and exc.errno in (errno.EPIPE, errno.EBADF):
                raise BrokenPipeError("CDP 管道写入失败: {}".format(exc)) from exc
            raise
        return message_id

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        session: Optional[str] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        """发一条命令并返回 result；协议错误、超时、断管分别抛对应异常。"""
        message_id = self._send(method, params, session)
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            while message_id not in self._responses:
                if self._eof:
                    self._pending_ids.discard(message_id)
                    raise self._broken_pipe()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._pending_ids.discard(message_id)
                    raise TimeoutError("CDP 命令超时: {}".format(method))
                self._condition.wait(remaining)
            response = self._responses.pop(message_id)
            self._pending_ids.discard(message_id)

        error = response.get("error")
        if error is not None:
            if isinstance(error, dict):
                raise CdpError(error.get("code"), error.get("message", error), error.get("data"))
            raise CdpError(None, error)
        result = response.get("result", {})
        if result is None:
            result = {}
        if not isinstance(result, dict):
            raise CdpError(-32603, "CDP 应答的 result 不是对象", result)
        return result

    def events(self, method: Optional[str] = None) -> List[Dict[str, Any]]:
        """返回事件深拷贝，调用方改返回值不会污染内部记录。

        每次调用都要把记录整个复制一遍、复制期间读线程拿不到锁：记录里有录屏帧这种大块头时，
        高频调用会把读线程饿死（后面的命令跟着超时）。要持续消费事件用 take_events()。"""
        with self._condition:
            selected = self._events if method is None else [e for e in self._events if e.get("method") == method]
            return copy.deepcopy(selected)

    def take_events(self, method: Optional[str] = None) -> List[Dict[str, Any]]:
        """取走并返回已收到的事件（从记录里移除，不拷贝）：记录不会越积越多。"""
        with self._condition:
            if method is None:
                taken, self._events = self._events, []
                return taken
            taken = [e for e in self._events if e.get("method") == method]
            self._events = [e for e in self._events if e.get("method") != method]
            return taken

    def wait_event(self, method: str, timeout: float = 10.0) -> Dict[str, Any]:
        """返回已收到或接下来收到的第一条匹配事件。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            while True:
                for event in self._events:
                    if event.get("method") == method:
                        return copy.deepcopy(event)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("等待 CDP 事件超时: {}".format(method))
                self._condition.wait(remaining)

    def find_page(self, url_prefix: str, timeout: float = 60.0) -> Dict[str, Any]:
        """轮询 Target.getTargets，返回第一个地址匹配的 page targetInfo。

        刚启动那几秒浏览器进程可能忙得顾不上回话：单次查询超时不算失败，接着问，直到总时限。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待页面超时: {}".format(url_prefix))
            try:
                result = self.call("Target.getTargets", timeout=min(5.0, remaining))
            except TimeoutError:
                result = {}
            targets = result.get("targetInfos", [])
            if isinstance(targets, list):
                for target in targets:
                    if not isinstance(target, dict) or target.get("type") != "page":
                        continue
                    url = target.get("url")
                    if isinstance(url, str) and url.startswith(url_prefix):
                        return dict(target)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待页面超时: {}".format(url_prefix))
            time.sleep(min(0.1, remaining))

    def attach(self, target_id: str) -> str:
        result = self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise CdpError(-32603, "CDP 应答缺少 sessionId", result)
        return session_id

    def evaluate(
        self,
        session: str,
        expression: str,
        timeout: float = 20.0,
        await_promise: bool = True,
    ) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            session=session,
            timeout=timeout,
        )
        exception = result.get("exceptionDetails")
        if exception:
            details = exception if isinstance(exception, dict) else {"text": str(exception)}
            remote = details.get("exception")
            description = remote.get("description") if isinstance(remote, dict) else None
            if not description:
                description = details.get("text") or "页面表达式抛出异常"
            raise CdpError(None, description, details)
        remote_result = result.get("result", {})
        if not isinstance(remote_result, dict):
            raise CdpError(-32603, "Runtime.evaluate 的 result 不是对象", result)
        return remote_result.get("value")

    def call_function(
        self, session: str, function_source: str, *args: Any, timeout: float = 20.0
    ) -> Any:
        """把 function_source 当函数、args 逐个作为它的参数去调用（不是把参数装成一个数组传进去）。"""
        if not isinstance(function_source, str):
            raise TypeError("function_source 必须是函数源码字符串")
        encoded_args = ",".join(
            json.dumps(arg, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            for arg in args
        )
        expression = "({})({})".format(function_source, encoded_args)
        return self.evaluate(session, expression, timeout=timeout)

    def wait(self, timeout: Optional[float] = None) -> int:
        if self._proc is None:
            raise RuntimeError("PipeBrowser 尚未 launch")
        return self._proc.wait(timeout=timeout)

    def close(self, timeout: float = 5.0) -> None:
        """尽力发 Browser.close；Electron 可能退出但不回包，这里不把这点当失败。"""
        if self._proc is None:
            return
        try:
            self.call("Browser.close", timeout=timeout)
        except (CdpError, TimeoutError, BrokenPipeError, OSError):
            pass

    def terminate(self) -> None:
        """仅当记录的子进程仍活着、且 ps 命令行仍含启动路径时才发 SIGTERM。"""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            checked = subprocess.run(
                ["/bin/ps", "-p", str(proc.pid), "-o", "command="],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("无法核对子进程命令行，未发送 SIGTERM") from exc
        command_line = checked.stdout.strip()
        if self._executable and self._executable in command_line:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
