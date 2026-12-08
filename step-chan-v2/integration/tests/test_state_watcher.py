"""StateWatcher 的单元测试；所有会话文件都只放在 tests/.work 下。"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

from integration.stepchan import state_watcher as state_watcher_module
from integration.stepchan.state_watcher import StateWatcher


_WORK_ROOT = Path(__file__).resolve().parent / ".work"
_TRASH = "/opt/homebrew/bin/trash"


class FakeClock:
    def __init__(self, value=1000.0):
        self.value = float(value)

    def __call__(self):
        return self.value


def start_record(turn_id="turn-1", at=1_700_000_000_000):
    return {
        "type": "custom",
        "customType": "step.turn",
        "data": {
            "version": 1,
            "turnId": turn_id,
            "phase": "start",
            "at": at,
            "userEntryId": "entry-1",
            "trigger": "user",
        },
        "id": "record-1",
        "parentId": None,
        "timestamp": "2026-01-01T00:00:00.000Z",
    }


def end_record(turn_id="turn-1", outcome="completed", at=1_700_000_000_001):
    return {
        "type": "custom",
        "customType": "step.turn",
        "data": {
            "version": 1,
            "turnId": turn_id,
            "phase": "end",
            "at": at,
            "outcome": outcome,
        },
        "id": "record-2",
        "parentId": None,
        "timestamp": "2026-01-01T00:00:01.000Z",
    }


def encode_records(records):
    return b"".join(
        json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        + b"\n"
        for record in records
    )


class DecodeLineTests(unittest.TestCase):
    def test_不带_step_turn_标记的行不解析(self):
        # 对话正文、工具输出那些行连 JSON 都不解开：json.loads 被换成一个一调用就报错的桩
        lines = [
            b'{"type":"user","text":"hello"}',
            b"not json at all",
            b"[1, 2, 3]",
            b"",
            b"   ",
        ]
        with mock.patch.object(state_watcher_module.json, "loads", side_effect=AssertionError("不该解析")):
            kinds = [StateWatcher._decode_line(line)[0] for line in lines]
        self.assertEqual(kinds, ["other", "other", "other", "blank", "blank"])

    def test_带标记的行照常解析(self):
        record = {"type": "custom", "customType": "step.turn",
                  "data": {"turnId": "t1", "phase": "start", "at": 1, "trigger": "user"}}
        kind, payload = StateWatcher._decode_line(json.dumps(record).encode("utf-8"))
        self.assertEqual(kind, "turn")
        self.assertEqual(payload["turnId"], "t1")
        self.assertEqual(payload["phase"], "start")
        self.assertEqual(StateWatcher._decode_line(b'{"customType": "step.turn", broken')[0], "bad")
        self.assertEqual(StateWatcher._decode_line(b'\xff\xfe "step.turn"')[0], "bad")


class StateWatcherTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.root = _WORK_ROOT / ("case-" + uuid.uuid4().hex)
        self.root.mkdir(parents=True, exist_ok=True)
        self.watchers = []

    def tearDown(self):
        for watcher in reversed(self.watchers):
            watcher.stop()
        if self.root.exists():
            subprocess.run(
                [_TRASH, str(self.root)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

    def make_watcher(self, **kwargs):
        kwargs.setdefault("clock", self.clock)
        watcher = StateWatcher(self.root, **kwargs)
        self.watchers.append(watcher)
        return watcher

    def write_raw(self, relative_path, data, mtime=None):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.set_mtime(path, mtime)
        return path

    def write_records(self, relative_path, records, mtime=None):
        return self.write_raw(relative_path, encode_records(records), mtime)

    def append_raw(self, path, data, mtime=None):
        with path.open("ab") as handle:
            handle.write(data)
        self.set_mtime(path, mtime)

    def append_records(self, path, records, mtime=None):
        self.append_raw(path, encode_records(records), mtime)

    def set_mtime(self, path, mtime):
        value = self.clock.value if mtime is None else float(mtime)
        os.utime(path, (value, value))

    def file_snapshot(self, watcher, path):
        return watcher.snapshot()["files"][str(path)]

    def test_start_means_think_and_snapshot_tracks_turn(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()

        self.assertEqual(watcher.poll(), ["think"])
        self.assertEqual(watcher.state, "think")
        snapshot = self.file_snapshot(watcher, path)
        self.assertIn("turn-1", snapshot["open_turns"])
        self.assertEqual(snapshot["last_events"][0]["phase"], "start")
        self.assertFalse(snapshot["uncertain"])

    def test_completed_emits_done_without_idle(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.append_records(path, [end_record(outcome="completed")])

        self.assertEqual(watcher.poll(), ["done"])
        self.assertEqual(watcher.state, "idle")
        self.assertEqual(watcher.poll(), [])

    def test_error_emits_error(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.append_records(path, [end_record(outcome="error")])

        self.assertEqual(watcher.poll(), ["error"])
        self.assertEqual(watcher.state, "idle")

    def test_aborted_emits_idle(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.append_records(path, [end_record(outcome="aborted")])

        self.assertEqual(watcher.poll(), ["idle"])
        self.assertEqual(watcher.state, "idle")

    def test_fast_round_emits_think_then_done(self):
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), [])
        path = self.write_records("workspace-a/session.jsonl", [])

        self.append_records(
            path,
            [start_record(), end_record(outcome="completed")],
        )

        self.assertEqual(watcher.poll(), ["think", "done"])
        self.assertEqual(watcher.state, "idle")
        self.assertEqual(watcher.poll(), [])

    def test_fast_aborted_round_emits_think_then_idle(self):
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), [])
        path = self.write_records("workspace-a/session.jsonl", [])

        self.append_records(
            path,
            [start_record(), end_record(outcome="aborted")],
        )

        self.assertEqual(watcher.poll(), ["think", "idle"])

    def test_file_present_before_first_poll_with_closed_round_is_history(self):
        # 启动时就在的文件里已经结束的轮次不补发结果（对照：启动后才出现的文件按新事件读）
        self.write_records(
            "workspace-a/session.jsonl",
            [start_record(), end_record(outcome="completed")],
        )
        watcher = self.make_watcher()

        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.state, "idle")

    def test_new_file_with_several_rounds_emits_in_log_order(self):
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), [])

        self.write_records(
            "workspace-a/session.jsonl",
            [
                start_record("turn-1", at=1_700_000_000_000),
                end_record("turn-1", outcome="error", at=1_700_000_000_001),
                start_record("turn-2", at=1_700_000_000_002),
            ],
        )

        self.assertEqual(watcher.poll(), ["think", "error", "think"])
        self.assertEqual(watcher.state, "think")

    def test_new_file_larger_than_initial_bytes_is_treated_as_history(self):
        # 轮询停了很久之后才一次冒出来的大文件不按新事件读（否则会把早就结束的轮次补发一遍）
        padding = [
            {"type": "other", "pad": "x" * 200} for _ in range(8)
        ]
        watcher = self.make_watcher(initial_bytes=1024)
        self.assertEqual(watcher.poll(), [])

        self.write_records(
            "workspace-a/session.jsonl",
            padding + [start_record(), end_record(outcome="completed")],
        )

        self.assertGreater(os.path.getsize(self.root / "workspace-a/session.jsonl"), 1024)
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.state, "idle")

    def test_done_then_new_start_in_one_poll_keeps_order(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.append_records(
            path,
            [
                end_record(outcome="completed", at=1_700_000_000_001),
                start_record("turn-2", at=1_700_000_000_002),
            ],
        )

        self.assertEqual(watcher.poll(), ["done", "think"])
        self.assertEqual(watcher.state, "think")

    def test_multiple_sessions_share_one_think_and_no_duplicate_think(self):
        path_a = self.write_records(
            "workspace-a/session.jsonl", [start_record("turn-a")]
        )
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        path_b = self.write_records(
            "workspace-b/session.jsonl", [start_record("turn-b")]
        )
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.state, "think")

        self.append_records(path_a, [end_record("turn-a", "completed")])
        self.assertEqual(watcher.poll(), ["done"])
        self.assertEqual(watcher.state, "think")

        # 上一轮 poll 发过 done，但这一轮只有 aborted，所以最后一轮关闭仍发 idle。
        self.append_records(path_b, [end_record("turn-b", "aborted")])
        self.assertEqual(watcher.poll(), ["idle"])
        self.assertEqual(watcher.state, "idle")

    def test_multiple_closes_error_wins_and_is_emitted_once(self):
        path_a = self.write_records(
            "workspace-a/session.jsonl", [start_record("turn-a")]
        )
        path_b = self.write_records(
            "workspace-b/session.jsonl", [start_record("turn-b")]
        )
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.append_records(path_a, [end_record("turn-a", "completed")])
        self.append_records(path_b, [end_record("turn-b", "error")])

        self.assertEqual(watcher.poll(), ["error"])
        self.assertEqual(watcher.state, "idle")
        self.assertEqual(watcher.poll(), [])

    def test_completed_and_aborted_closes_emit_only_done(self):
        path_a = self.write_records(
            "workspace-a/session.jsonl", [start_record("turn-a")]
        )
        path_b = self.write_records(
            "workspace-b/session.jsonl", [start_record("turn-b")]
        )
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.append_records(path_a, [end_record("turn-a", "completed")])
        self.append_records(path_b, [end_record("turn-b", "aborted")])

        self.assertEqual(watcher.poll(), ["done"])
        self.assertEqual(watcher.state, "idle")

    def test_duplicate_end_is_ignored(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.append_records(
            path,
            [end_record(outcome="completed"), end_record(outcome="completed")],
        )

        self.assertEqual(watcher.poll(), ["done"])

    def test_stale_turn_expires_and_late_end_still_emits_done(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher(stale_turn=10.0)
        self.assertEqual(watcher.poll(), ["think"])

        self.clock.value += 11.0
        self.assertEqual(watcher.poll(), ["idle"])
        snapshot = self.file_snapshot(watcher, path)
        self.assertEqual(snapshot["open_turns"], {})
        self.assertEqual(snapshot["stale_turns"], ["turn-1"])

        self.append_records(
            path,
            [end_record(outcome="completed")],
            mtime=self.clock.value,
        )
        self.assertEqual(watcher.poll(), ["done"])
        self.assertEqual(watcher.state, "idle")

    def test_any_append_resets_stale_timer(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher(stale_turn=10.0)
        self.assertEqual(watcher.poll(), ["think"])

        self.clock.value += 5.0
        self.append_raw(
            path,
            b'{"type":"message","message":"still working"}\n',
            mtime=self.clock.value,
        )
        self.clock.value += 6.0
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.state, "think")

        self.clock.value += 5.0
        self.assertEqual(watcher.poll(), ["idle"])

    def test_stale_turn_does_not_idle_while_another_turn_is_active(self):
        path_a = self.write_records(
            "workspace-a/session.jsonl", [start_record("turn-a")]
        )
        path_b = self.write_records(
            "workspace-b/session.jsonl", [start_record("turn-b")]
        )
        watcher = self.make_watcher(stale_turn=10.0)
        self.assertEqual(watcher.poll(), ["think"])

        self.clock.value += 11.0
        self.append_raw(
            path_b,
            b'{"type":"step.activity"}\n',
            mtime=self.clock.value,
        )

        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.state, "think")
        self.assertEqual(
            self.file_snapshot(watcher, path_a)["stale_turns"], ["turn-a"]
        )

        self.append_records(path_b, [end_record("turn-b", "aborted")])
        self.assertEqual(watcher.poll(), ["idle"])

    def test_old_file_append_reads_only_new_bytes(self):
        path = self.write_records(
            "workspace-a/session.jsonl",
            [start_record("old-turn")],
            mtime=0.0,
        )
        watcher = self.make_watcher(recent_window=5.0)
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.snapshot()["files"], {})

        self.append_records(
            path,
            [start_record("new-turn")],
            mtime=self.clock.value,
        )

        self.assertEqual(watcher.poll(), ["think"])
        snapshot = self.file_snapshot(watcher, path)
        self.assertEqual(list(snapshot["open_turns"]), ["new-turn"])

    def test_old_file_late_end_emits_without_old_start(self):
        path = self.write_records(
            "workspace-a/session.jsonl",
            [start_record("old-turn")],
            mtime=0.0,
        )
        watcher = self.make_watcher(recent_window=5.0)
        self.assertEqual(watcher.poll(), [])

        self.append_records(
            path,
            [end_record("old-turn", "completed")],
            mtime=self.clock.value,
        )

        self.assertEqual(watcher.poll(), ["done"])
        self.assertEqual(watcher.state, "idle")

    def test_initial_read_only_reads_tail_and_ignores_old_closed_turn(self):
        old_closed = encode_records(
            [start_record("old-start"), end_record("old-start", "completed")]
        )
        filler = b"x" * 4096 + b"\n"
        new_start = encode_records([start_record("new-turn")])
        path = self.write_raw(
            "workspace-a/session.jsonl",
            old_closed + filler + new_start,
        )
        watcher = self.make_watcher(initial_bytes=1024)
        reads = []

        class RecordingReader:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                self.handle.close()

            def seek(self, offset):
                return self.handle.seek(offset)

            def read(self):
                data = self.handle.read()
                reads.append(len(data))
                return data

        real_open = open

        def recording_open(*args, **kwargs):
            return RecordingReader(real_open(*args, **kwargs))

        with mock.patch.object(
            state_watcher_module,
            "open",
            recording_open,
            create=True,
        ):
            self.assertEqual(watcher.poll(), ["think"])

        self.assertEqual(reads, [1024])
        snapshot = self.file_snapshot(watcher, path)
        self.assertEqual(list(snapshot["open_turns"]), ["new-turn"])
        self.assertNotIn("old-start", snapshot["open_turns"])

    def test_initial_tail_without_start_marks_uncertain_and_stays_idle(self):
        old_start = encode_records([start_record("old-turn")])
        filler = b"x" * 2048 + b"\n"
        message = b'{"type":"message","message":"do not copy this body"}\n'
        path = self.write_raw(
            "workspace-a/session.jsonl",
            old_start + filler + message,
        )
        watcher = self.make_watcher(initial_bytes=512)

        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.state, "idle")
        snapshot = self.file_snapshot(watcher, path)
        self.assertTrue(snapshot["uncertain"])
        self.assertEqual(snapshot["open_turns"], {})
        self.assertNotIn("do not copy this body", json.dumps(snapshot))

    def test_initial_tail_ending_with_end_is_not_uncertain(self):
        old_start = encode_records([start_record("old-turn")])
        filler = b"x" * 2048 + b"\n"
        old_end = encode_records([end_record("old-turn", "completed")])
        path = self.write_raw(
            "workspace-a/session.jsonl",
            old_start + filler + old_end,
        )
        watcher = self.make_watcher(initial_bytes=512)

        self.assertEqual(watcher.poll(), [])
        snapshot = self.file_snapshot(watcher, path)
        self.assertFalse(snapshot["uncertain"])
        self.assertEqual(snapshot["open_turns"], {})

    def test_bad_lines_are_skipped_and_partial_line_waits(self):
        start_bytes = encode_records([start_record()])
        end_bytes = encode_records([end_record(outcome="completed")])
        split_at = len(end_bytes) // 2
        path = self.write_raw(
            "workspace-a/session.jsonl",
            start_bytes
            + b"this is not json\n"
            + b'{"type":"custom","customType":"step.turn","data":{}}\n'
            + end_bytes[:split_at],
        )
        watcher = self.make_watcher()

        self.assertEqual(watcher.poll(), ["think"])
        self.assertGreater(self.file_snapshot(watcher, path)["pending_bytes"], 0)
        self.assertEqual(watcher.poll(), [])

        self.append_raw(path, end_bytes[split_at:])
        self.assertEqual(watcher.poll(), ["done"])

    def test_subagent_files_are_ignored(self):
        self.write_records(
            "workspace-a/session_subagent-child.jsonl",
            [start_record("child-turn")],
        )
        watcher = self.make_watcher()

        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.snapshot()["files"], {})

    def test_truncation_resets_offset_and_invalidates_old_turn(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        self.write_raw(
            "workspace-a/session.jsonl",
            b'{"type":"message","message":"new file body"}\n',
        )
        self.assertEqual(watcher.poll(), ["idle"])
        snapshot = self.file_snapshot(watcher, path)
        self.assertEqual(snapshot["offset"], snapshot["size"])
        self.assertEqual(snapshot["open_turns"], {})

        self.append_records(path, [start_record("turn-after-truncate")])
        self.assertEqual(watcher.poll(), ["think"])

    def test_deleted_file_invalidates_open_turn(self):
        path = self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher()
        self.assertEqual(watcher.poll(), ["think"])

        subprocess.run(
            [_TRASH, str(path)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        self.assertEqual(watcher.poll(), ["idle"])
        self.assertEqual(watcher.snapshot()["files"], {})

    def test_recent_window_excludes_old_file(self):
        self.write_records(
            "workspace-a/session.jsonl",
            [start_record()],
            mtime=self.clock.value - 11.0,
        )
        watcher = self.make_watcher(recent_window=10.0)

        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.snapshot()["files"], {})

    def test_file_outside_recent_window_is_removed_and_emits_idle(self):
        self.write_records("workspace-a/session.jsonl", [start_record()])
        watcher = self.make_watcher(recent_window=5.0)
        self.assertEqual(watcher.poll(), ["think"])

        self.clock.value += 6.0
        self.assertEqual(watcher.poll(), ["idle"])
        self.assertEqual(watcher.snapshot()["files"], {})

    def test_initial_open_turn_already_stale_does_not_flash_think(self):
        self.write_records(
            "workspace-a/session.jsonl",
            [start_record()],
            mtime=self.clock.value - 100.0,
        )
        watcher = self.make_watcher(recent_window=200.0, stale_turn=10.0)

        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.state, "idle")

    def test_thread_start_stop_invokes_callback_once(self):
        self.write_records("workspace-a/session.jsonl", [start_record()])
        changes = []
        callback_seen = threading.Event()

        def on_change(state):
            changes.append(state)
            callback_seen.set()

        watcher = self.make_watcher(interval=0.001, on_change=on_change)
        watcher.start()
        first_thread = watcher._thread
        watcher.start()
        self.assertIs(watcher._thread, first_thread)

        self.assertTrue(callback_seen.wait(1.0))
        watcher.stop()
        self.assertIsNotNone(first_thread)
        self.assertFalse(first_thread.is_alive())
        self.assertEqual(changes, ["think"])


if __name__ == "__main__":
    unittest.main()
