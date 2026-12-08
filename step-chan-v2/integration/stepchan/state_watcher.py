"""从 StepCode 会话日志推断角色背景板需要的智能体状态。

数据来源是 ``~/.stepcode/agent/sessions/<工作区slug>/<时间>_<uuid>.jsonl``。
本模块只认 ``type="custom"``、``customType="step.turn"`` 的记录，用
``turnId`` 配对 ``start`` / ``end``；其它日志行不参与状态判断，也不保存正文。

规则概要：
- 任意非子智能体会话里有未关闭的 turn 时，状态为 ``think``；
- ``completed`` 发 ``done``，``error`` 发 ``error``，``aborted`` 只让轮次结束；
- 同一轮 poll 的多个结束事件只发一次终态，``error`` 优先于 ``done``；
- 没有活跃 turn 且本轮 poll 没发过 ``done`` / ``error`` 时，发 ``idle``；
- 文件安静超过 ``stale_turn`` 后，未结束的 turn 不再算活跃，但迟到的 ``end``
  仍会按结果发 ``done`` / ``error``；
- 第一次 poll 时已经在的文件是历史：只读尾部、只认出还开着的 turn，不给已经
  结束的轮次补发 ``done`` / ``error``；之后新出现的文件是新会话，从头按新事件读
  （一轮的 start 和 end 落在同两次 poll 之间时，依次发 ``think`` 和它的结果）。

已知盲区：
- 日志里没有“等待审批”这类中间态，只能把整个未结束 turn 都算作思考中；
- 日志按整条消息落盘，不是流式；轮询只能看到已经完整写入的行；
- 文件名带 ``_subagent-`` 的子智能体会话不驱动状态；
- 首次读取只取文件尾部，若开头已被截掉且看不到 ``start``，可能无法判断是否
  仍有一轮，此时按没有活跃 turn 处理并在 ``snapshot()`` 中标记 ``uncertain``；
- 文件被截断、替换或删除时，旧 turn 视为中断；迟到的独立 ``end`` 仍会发结果。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


_DEFAULT_INITIAL_BYTES = 2 * 1024 * 1024
_EVENT_HISTORY_LIMIT = 20
_TERMINAL_OUTCOMES = {"completed": "done", "error": "error"}


@dataclass
class _FileState:
    path: str
    dev: int
    ino: int
    size: int
    mtime_ns: int
    mtime: float
    offset: int = 0
    pending: bytes = b""
    open_turns: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    stale_turns: Set[str] = field(default_factory=set)
    finished_turns: Set[str] = field(default_factory=set)
    uncertain: bool = False
    uncertain_reason: Optional[str] = None
    last_events: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class _KnownFile:
    """只保存旧文件的身份和大小，不读内容，也不参与状态判断。"""

    dev: int
    ino: int
    size: int
    mtime_ns: int


@dataclass
class _Event:
    kind: str
    path: str
    turn_id: str
    at: float
    line_index: int
    outcome: Optional[str] = None
    start_info: Optional[Dict[str, Any]] = None


class StateWatcher:
    """轮询 StepCode 会话目录，并把日志变化翻译成角色状态变化。"""

    def __init__(
        self,
        sessions_root,
        interval: float = 0.15,
        recent_window: float = 600.0,
        stale_turn: float = 900.0,
        clock: Callable[[], float] = time.time,
        on_change: Optional[Callable[[str], None]] = None,
        initial_bytes: int = _DEFAULT_INITIAL_BYTES,
    ):
        self._sessions_root = os.path.abspath(
            os.path.expanduser(os.fspath(sessions_root))
        )
        self._interval = float(interval)
        self._recent_window = float(recent_window)
        self._stale_turn = float(stale_turn)
        self._initial_bytes = int(initial_bytes)
        self._clock = clock
        self._on_change = on_change

        if not math.isfinite(self._interval) or self._interval <= 0:
            raise ValueError("interval 必须是大于 0 的有限秒数")
        if not math.isfinite(self._recent_window) or self._recent_window < 0:
            raise ValueError("recent_window 必须是非负的有限秒数")
        if not math.isfinite(self._stale_turn) or self._stale_turn < 0:
            raise ValueError("stale_turn 必须是非负的有限秒数")
        if self._initial_bytes <= 0:
            raise ValueError("initial_bytes 必须是大于 0 的字节数")
        if not callable(self._clock):
            raise TypeError("clock 必须可调用")
        if self._on_change is not None and not callable(self._on_change):
            raise TypeError("on_change 必须可调用或为 None")

        self._lock = threading.RLock()
        # poll 之间串行化，保证回调顺序和 poll 返回值顺序一致；状态读取只取 _lock。
        self._poll_lock = threading.RLock()
        self._files: Dict[str, _FileState] = {}
        self._known: Dict[str, _KnownFile] = {}
        # 第一次 poll 扫到的文件是启动前的历史；之后才出现的文件按新会话读。
        self._primed = False
        self._state = "idle"
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def start(self) -> None:
        """启动后台轮询；重复调用不会重复起线程。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event = threading.Event()
            self._thread = threading.Thread(
                target=self._run,
                name="stepchan-state-watcher",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """停止后台轮询并等待线程退出。"""
        with self._lock:
            thread = self._thread
            if thread is None:
                return
            self._stop_event.set()

        # 回调里可能主动调用 stop()；线程不能 join 自己。线程是守护线程，卡在读目录（网络卷）上也不等它
        if thread is not threading.current_thread():
            thread.join(timeout=5.0)

        with self._lock:
            if self._thread is thread:
                self._thread = None
                self._stop_event = threading.Event()

    def poll(self) -> List[str]:
        """推进一次，返回自上次 poll 以来的状态变化。"""
        with self._poll_lock:
            with self._lock:
                changes = self._poll_locked()

            # 回调放在状态锁外，避免用户回调慢时堵住 snapshot()/state。
            if self._on_change is not None:
                for change in changes:
                    try:
                        self._on_change(change)
                    except Exception:
                        # 一个回调失败不该杀死后台轮询线程。
                        pass
            return changes

    def snapshot(self) -> Dict[str, Any]:
        """返回可 JSON 序列化的诊断信息，不含对话正文。"""
        with self._lock:
            files: Dict[str, Dict[str, Any]] = {}
            for path, file_state in sorted(self._files.items()):
                files[path] = {
                    "size": file_state.size,
                    "mtime": file_state.mtime,
                    "offset": file_state.offset,
                    "pending_bytes": len(file_state.pending),
                    "open_turns": {
                        turn_id: dict(info)
                        for turn_id, info in sorted(file_state.open_turns.items())
                    },
                    "stale_turns": sorted(file_state.stale_turns),
                    "uncertain": file_state.uncertain,
                    "uncertain_reason": file_state.uncertain_reason,
                    "last_events": [dict(event) for event in file_state.last_events],
                }
            return {
                "state": self._state,
                "sessions_root": self._sessions_root,
                "files": files,
            }

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self.poll()
            self._stop_event.wait(self._interval)

    def _poll_locked(self) -> List[str]:
        now = float(self._clock())
        had_active_before = self._has_open_turns()
        scanned = self._scan_files()
        events: List[_Event] = []

        # 文件消失按中断处理；是否要发 idle 由本轮最终是否有活跃 turn 决定。
        for path in list(self._files):
            if path not in scanned:
                del self._files[path]

        for path, stat_result in sorted(scanned.items()):
            file_state = self._files.get(path)
            known = self._known.get(path)
            is_recent = now - stat_result.st_mtime <= self._recent_window

            if not is_recent:
                # 旧文件只保留轻量元数据；以后突然追加时才能从旧大小开始读。
                if file_state is not None:
                    del self._files[path]
                continue

            if file_state is None:
                if (
                    known is not None
                    and self._same_file(known, stat_result)
                    and stat_result.st_size > known.size
                ):
                    # 很久没动的老文件突然追加：历史内容不读，只读新增字节。
                    file_state = self._new_file_state(path, stat_result, known.size)
                    self._files[path] = file_state
                    events.extend(
                        self._read_chunk(
                            file_state,
                            stat_result,
                            known.size,
                            initial=False,
                            skipped_history=True,
                        )
                    )
                elif (
                    known is None
                    and self._primed
                    and stat_result.st_size <= self._initial_bytes
                ):
                    # 上一次 poll 时还没有的会话文件：里面的轮次都是启动之后新发生的，
                    # 从头按新事件读（一轮的 start 和 end 可能一起落在两次 poll 之间）。
                    file_state = self._new_file_state(path, stat_result, 0)
                    self._files[path] = file_state
                    new_events = self._read_chunk(
                        file_state,
                        stat_result,
                        0,
                        initial=False,
                    )
                    if now - stat_result.st_mtime > self._stale_turn:
                        self._expire_file_turns(file_state)
                        new_events = []
                    events.extend(new_events)
                else:
                    # 启动时就在的近期文件（或一次冒出来一大坨的）：只读尾部，避免扫
                    # 10MB 历史；里面的历史轮次不当成新事件。
                    file_state = self._new_file_state(path, stat_result, 0)
                    self._files[path] = file_state
                    start_offset = max(0, stat_result.st_size - self._initial_bytes)
                    new_events = self._read_chunk(
                        file_state,
                        stat_result,
                        start_offset,
                        initial=True,
                    )
                    if now - stat_result.st_mtime > self._stale_turn:
                        self._expire_file_turns(file_state)
                        new_events = []
                    events.extend(new_events)
                self._stamp_file(file_state, stat_result)
                continue

            if not self._same_file(file_state, stat_result) or stat_result.st_size < file_state.offset:
                # 替换或截断：旧 turn 作废，新内容按首次读取只取尾部。
                del self._files[path]
                file_state = self._new_file_state(path, stat_result, 0)
                self._files[path] = file_state
                start_offset = max(0, stat_result.st_size - self._initial_bytes)
                new_events = self._read_chunk(
                    file_state,
                    stat_result,
                    start_offset,
                    initial=True,
                )
                if now - stat_result.st_mtime > self._stale_turn:
                    self._expire_file_turns(file_state)
                    new_events = []
                events.extend(new_events)
            else:
                self._stamp_file(file_state, stat_result)
                if stat_result.st_size > file_state.offset:
                    events.extend(
                        self._read_chunk(
                            file_state,
                            stat_result,
                            file_state.offset,
                            initial=False,
                        )
                    )

        # 删除的文件不再保留元数据；其余文件即使超出 recent_window 也保留大小，
        # 这是实现“老文件追加只读新增字节”所必需的最小信息。
        self._known = {
            path: _KnownFile(
                dev=stat_result.st_dev,
                ino=stat_result.st_ino,
                size=stat_result.st_size,
                mtime_ns=stat_result.st_mtime_ns,
            )
            for path, stat_result in scanned.items()
        }

        # 初次发现的开轮先建立 think 状态；新增事件再按日志时间排序。
        events.sort(
            key=lambda event: (
                0 if event.kind == "discovered" else 1,
                event.at,
                event.path,
                event.line_index,
            )
        )
        changes = self._apply_events(events, now, had_active_before)
        self._primed = True
        return changes

    def _scan_files(self) -> Dict[str, os.stat_result]:
        found: Dict[str, os.stat_result] = {}
        try:
            with os.scandir(self._sessions_root) as workspaces:
                for workspace in workspaces:
                    try:
                        if not workspace.is_dir(follow_symlinks=False):
                            continue
                        with os.scandir(workspace.path) as entries:
                            for entry in entries:
                                name = entry.name
                                if (
                                    not name.endswith(".jsonl")
                                    or "_subagent-" in name
                                ):
                                    continue
                                try:
                                    if not entry.is_file(follow_symlinks=False):
                                        continue
                                    found[os.path.abspath(entry.path)] = entry.stat(
                                        follow_symlinks=False
                                    )
                                except OSError:
                                    # 扫描和读取之间文件可能被轮转或删除。
                                    continue
                    except OSError:
                        continue
        except OSError:
            # 根目录暂时不存在时按空目录处理；已跟踪文件会走删除/失效逻辑。
            pass
        return found

    @staticmethod
    def _same_file(file_state, stat_result: os.stat_result) -> bool:
        return (
            file_state.dev == stat_result.st_dev
            and file_state.ino == stat_result.st_ino
        )

    @staticmethod
    def _new_file_state(
        path: str, stat_result: os.stat_result, offset: int
    ) -> _FileState:
        return _FileState(
            path=path,
            dev=stat_result.st_dev,
            ino=stat_result.st_ino,
            size=stat_result.st_size,
            mtime_ns=stat_result.st_mtime_ns,
            mtime=stat_result.st_mtime,
            offset=offset,
        )

    @staticmethod
    def _stamp_file(file_state: _FileState, stat_result: os.stat_result) -> None:
        file_state.size = stat_result.st_size
        file_state.mtime_ns = stat_result.st_mtime_ns
        file_state.mtime = stat_result.st_mtime

    def _read_chunk(
        self,
        file_state: _FileState,
        stat_result: os.stat_result,
        start_offset: int,
        initial: bool,
        skipped_history: bool = False,
    ) -> List[_Event]:
        try:
            with open(file_state.path, "rb") as handle:
                handle.seek(start_offset)
                raw = handle.read()
        except OSError:
            return []

        file_state.offset = start_offset + len(raw)
        dropped_partial = False

        if initial:
            if start_offset > 0:
                first_newline = raw.find(b"\n")
                if first_newline < 0:
                    # 尾部只有半行，且行首已经不在读取范围内，无法补全。
                    dropped_partial = True
                    raw = b""
                else:
                    # 从中间开始的第一行按不完整处理，直接丢掉。
                    raw = raw[first_newline + 1 :]
            file_state.pending = b""
        else:
            raw = file_state.pending + raw

        parts = raw.split(b"\n")
        complete_lines = parts[:-1]
        file_state.pending = parts[-1] if parts else b""

        events: List[_Event] = []
        if initial:
            return self._replay_initial_tail(
                file_state,
                complete_lines,
                start_offset,
                dropped_partial,
            )

        saw_start = False
        saw_end = False
        last_relevant: Optional[str] = None
        for line_index, line in enumerate(complete_lines):
            kind, payload = self._decode_line(line)
            if kind == "turn":
                event = self._event_from_payload(
                    payload, file_state.path, line_index
                )
                assert event is not None
                self._remember_event(file_state, payload)
                events.append(event)
                last_relevant = payload["phase"]
                if payload["phase"] == "start":
                    saw_start = True
                    file_state.uncertain = False
                    file_state.uncertain_reason = None
                else:
                    saw_end = True
            elif kind in ("other", "bad_turn"):
                last_relevant = kind

        if saw_end and last_relevant == "end":
            file_state.uncertain = False
            file_state.uncertain_reason = None

        # 从旧文件追加处开始时，如果只看到其它行，说明轮次起点可能在历史里。
        if skipped_history and not saw_start and last_relevant != "end":
            file_state.uncertain = True
            file_state.uncertain_reason = (
                "从旧文件追加处开始，未找到 start，无法确认之前的轮次"
            )
        return events

    def _replay_initial_tail(
        self,
        file_state: _FileState,
        lines: List[bytes],
        start_offset: int,
        dropped_partial: bool,
    ) -> List[_Event]:
        open_turns: Dict[str, Dict[str, Any]] = {}
        finished_turns: Set[str] = set()
        discovered: List[_Event] = []
        saw_start = False
        last_relevant: Optional[str] = None

        for line_index, line in enumerate(lines):
            kind, payload = self._decode_line(line)
            if kind == "turn":
                assert payload is not None
                self._remember_event(file_state, payload)
                turn_id = payload["turnId"]
                last_relevant = payload["phase"]
                if payload["phase"] == "start":
                    saw_start = True
                    finished_turns.discard(turn_id)
                    info = self._start_info(payload)
                    open_turns[turn_id] = info
                    discovered.append(
                        _Event(
                            kind="discovered",
                            path=file_state.path,
                            turn_id=turn_id,
                            at=payload["at"],
                            line_index=line_index,
                            start_info=info,
                        )
                    )
                else:
                    open_turns.pop(turn_id, None)
                    finished_turns.add(turn_id)
            elif kind in ("other", "bad_turn"):
                last_relevant = kind

        file_state.open_turns = open_turns
        file_state.finished_turns = finished_turns

        # 初始尾部可能刚好从一轮中间开始；看不到 start 又不是以 end 收尾时，
        # 不能假装知道它开着还是关着，只记录诊断信息。
        if start_offset > 0 and not saw_start:
            if last_relevant != "end" or dropped_partial:
                file_state.uncertain = True
                file_state.uncertain_reason = (
                    "初始尾部未找到 start，最后状态无法确认是否仍有一轮"
                )

        # 初始读取只重建当前开着哪些 turn，不把历史 done/error 当成新事件。
        # 但首屏如果已经有活跃 turn，需要让画面立刻进入 think。
        if file_state.uncertain:
            return []
        return [
            event
            for event in discovered
            if event.turn_id in file_state.open_turns
        ]

    def _apply_events(
        self,
        events: List[_Event],
        now: float,
        had_active_before: bool,
    ) -> List[str]:
        changes: List[str] = []
        saw_active = had_active_before
        terminal_index: Optional[int] = None
        terminal_value = ""

        for event in events:
            file_state = self._files.get(event.path)
            if file_state is None:
                continue

            if event.kind == "discovered":
                if event.turn_id in file_state.open_turns:
                    saw_active = True
                    if self._state == "idle":
                        self._state = "think"
                        changes.append("think")
                continue

            if event.kind == "start":
                file_state.stale_turns.discard(event.turn_id)
                file_state.finished_turns.discard(event.turn_id)
                if event.turn_id not in file_state.open_turns:
                    file_state.open_turns[event.turn_id] = (
                        event.start_info or {"at": event.at}
                    )
                saw_active = True
                if self._state == "idle":
                    self._state = "think"
                    changes.append("think")
                continue

            # end：即使 start 没被看见（例如 stale 后的迟到 end），也按 end 发结果。
            file_state.open_turns.pop(event.turn_id, None)
            file_state.stale_turns.discard(event.turn_id)
            if event.turn_id in file_state.finished_turns:
                continue
            file_state.finished_turns.add(event.turn_id)

            if event.outcome in _TERMINAL_OUTCOMES:
                if terminal_index is None:
                    # 先占位置，后面的 error 可以把前面的 done 升级成 error。
                    terminal_index = len(changes)
                    changes.append("")
                    terminal_value = _TERMINAL_OUTCOMES[event.outcome]
                elif event.outcome == "error":
                    terminal_value = "error"

            self._state = "think" if self._has_open_turns() else "idle"

        # stale 只看文件最近一次追加时间；任何新增行都会重置这个计时。
        for file_state in self._files.values():
            if (
                file_state.open_turns
                and now - file_state.mtime > self._stale_turn
            ):
                self._expire_file_turns(file_state)

        if self._has_open_turns():
            self._state = "think"
        else:
            self._state = "idle"
            if saw_active and terminal_index is None:
                changes.append("idle")

        if terminal_index is not None:
            changes[terminal_index] = terminal_value
        return changes

    def _has_open_turns(self) -> bool:
        return any(file_state.open_turns for file_state in self._files.values())

    @staticmethod
    def _expire_file_turns(file_state: _FileState) -> None:
        file_state.stale_turns.update(file_state.open_turns)
        file_state.open_turns.clear()

    @staticmethod
    def _decode_line(line: bytes) -> Tuple[str, Optional[Dict[str, Any]]]:
        if not line.strip():
            return "blank", None
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            return "bad", None
        # 只有提到 step.turn 的行才解开 JSON：别的行（对话正文、工具输出）连解析都不做
        if "step.turn" not in text:
            return "other", None
        try:
            record = json.loads(text)
        except (ValueError, RecursionError):
            return "bad", None

        if not isinstance(record, dict):
            return "other", None
        if (
            record.get("type") != "custom"
            or record.get("customType") != "step.turn"
        ):
            return "other", None

        data = record.get("data")
        if not isinstance(data, dict):
            return "bad_turn", None

        turn_id = data.get("turnId")
        phase = data.get("phase")
        at = data.get("at")
        if not isinstance(turn_id, str) or not turn_id:
            return "bad_turn", None
        if phase not in ("start", "end"):
            return "bad_turn", None
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            return "bad_turn", None
        try:
            at_value = float(at)
        except (OverflowError, ValueError):
            return "bad_turn", None
        if not math.isfinite(at_value):
            return "bad_turn", None

        payload: Dict[str, Any] = {
            "turnId": turn_id,
            "phase": phase,
            "at": at_value,
        }
        if phase == "end":
            outcome = data.get("outcome")
            if not isinstance(outcome, str) or (
                outcome not in _TERMINAL_OUTCOMES and outcome != "aborted"
            ):
                return "bad_turn", None
            payload["outcome"] = outcome
        else:
            trigger = data.get("trigger")
            if isinstance(trigger, str):
                payload["trigger"] = trigger
            user_entry_id = data.get("userEntryId")
            if isinstance(user_entry_id, (str, int, float)) and not isinstance(
                user_entry_id, bool
            ):
                payload["userEntryId"] = user_entry_id
        return "turn", payload

    @staticmethod
    def _event_from_payload(
        payload: Dict[str, Any], path: str, line_index: int
    ) -> _Event:
        if payload["phase"] == "start":
            return _Event(
                kind="start",
                path=path,
                turn_id=payload["turnId"],
                at=payload["at"],
                line_index=line_index,
                start_info=StateWatcher._start_info(payload),
            )
        return _Event(
            kind="end",
            path=path,
            turn_id=payload["turnId"],
            at=payload["at"],
            line_index=line_index,
            outcome=payload["outcome"],
        )

    @staticmethod
    def _start_info(payload: Dict[str, Any]) -> Dict[str, Any]:
        info: Dict[str, Any] = {"at": payload["at"]}
        if "trigger" in payload:
            info["trigger"] = payload["trigger"]
        if "userEntryId" in payload:
            info["userEntryId"] = payload["userEntryId"]
        return info

    @staticmethod
    def _remember_event(file_state: _FileState, payload: Dict[str, Any]) -> None:
        event = {
            "turnId": payload["turnId"],
            "phase": payload["phase"],
            "at": payload["at"],
        }
        if "outcome" in payload:
            event["outcome"] = payload["outcome"]
        file_state.last_events.append(event)
        if len(file_state.last_events) > _EVENT_HISTORY_LIMIT:
            del file_state.last_events[:-_EVENT_HISTORY_LIMIT]
