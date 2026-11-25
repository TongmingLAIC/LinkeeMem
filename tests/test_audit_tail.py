"""审计日志链尾读取：固定窗口取尾、半行残留、窗口不足时回退全扫。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.hooks.audit import (
    _load_tail_hash,
    verify_audit_log,
)
from linkeemem.engine.capabilities.hooks import audit as audit_module


def append(hook, *, args=None):
    record = {
        "ts": "2026-01-01T00:00:00+00:00",
        "tool": "memory_save",
        "args": args if args is not None else {"content": "x"},
        "decision": "allow",
        "result": {"hash": None, "size": 0},
    }
    asyncio.run(hook._append(record))


def fresh_hook(path):
    return audit_module.AuditLogHook(path)


class TailLoadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "audit.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def test_small_file_returns_the_last_hash(self):
        hook = fresh_hook(self.path)
        for index in range(3):
            append(hook, args={"content": f"记录 {index}"})
        self.assertEqual(_load_tail_hash(self.path), hook._prev_hash)
        ok, bad, total = verify_audit_log(self.path)
        self.assertEqual((ok, bad, total), (True, None, 3))

    def test_a_new_hook_resumes_the_chain_without_rereading_everything(self):
        first = fresh_hook(self.path)
        for index in range(3):
            append(first, args={"content": f"记录 {index}"})
        second = fresh_hook(self.path)
        append(second, args={"content": "重启后的记录"})
        # The chain verifies end to end, so the second hook must have resumed
        # from the first hook's last hash rather than starting a new chain.
        ok, bad, total = verify_audit_log(self.path)
        self.assertEqual((ok, bad, total), (True, None, 4))

    def test_windowed_read_finds_the_last_complete_line(self):
        hook = fresh_hook(self.path)
        for index in range(6):
            append(hook, args={"content": f"记录编号 {index}", "pad": "填充" * 20})
        # Shrink the window below the file size so the tail read must seek.
        with mock.patch.object(audit_module, "_TAIL_WINDOW_BYTES", 900):
            self.assertEqual(_load_tail_hash(self.path), hook._prev_hash)

    def test_window_without_a_complete_line_falls_back_to_a_full_scan(self):
        hook = fresh_hook(self.path)
        for index in range(4):
            append(hook, args={"content": f"记录编号 {index}", "pad": "填充" * 40})
        # One line is larger than the window: only a full scan can find the tail.
        with mock.patch.object(audit_module, "_TAIL_WINDOW_BYTES", 80):
            self.assertEqual(_load_tail_hash(self.path), hook._prev_hash)

    def test_a_torn_final_line_is_ignored(self):
        hook = fresh_hook(self.path)
        for index in range(2):
            append(hook, args={"content": f"记录 {index}"})
        with self.path.open("ab") as fh:
            fh.write(b'{"ts": "2026-01-01T00:0')  # crash mid-write, no newline
        self.assertEqual(_load_tail_hash(self.path), hook._prev_hash)

    def test_a_file_larger_than_the_real_window(self):
        hook = fresh_hook(self.path)
        for index in range(400):
            append(hook, args={"content": f"记录 {index}", "pad": "很长的填充内容" * 170})
        self.assertGreater(self.path.stat().st_size, audit_module._TAIL_WINDOW_BYTES)
        self.assertEqual(_load_tail_hash(self.path), hook._prev_hash)
        ok, _, total = verify_audit_log(self.path)
        self.assertEqual((ok, total), (True, 400))

    def test_missing_or_empty_file_has_no_tail(self):
        self.assertIsNone(_load_tail_hash(self.path))
        self.path.write_text("", encoding="utf-8")
        self.assertIsNone(_load_tail_hash(self.path))


if __name__ == "__main__":
    unittest.main()
