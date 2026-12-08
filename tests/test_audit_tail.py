"""审计日志：链尾读取（固定窗口取尾、半行残留、窗口不足时回退全扫），以及请求正文默认不进日志。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.hooks.audit import (
    _HASH_HEX_LEN,
    _body_summary,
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


def logged(hook, args):
    """Run one call through the hook the way the data plane does and return its audit record."""
    context = types.SimpleNamespace(trace_id="trace-1", session_id="session-1", profile="shared")
    asyncio.run(hook.post_tool_use(context, "lk_memory_save", args, {"id": "m1"}, None))
    lines = [line for line in hook._path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return json.loads(lines[-1])


class BodySummaryTests(unittest.TestCase):
    """请求正文默认不写进审计日志：只记长度和哈希。删掉一条记忆后，这里不留它的正文。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "audit.jsonl"
        self.hook = fresh_hook(self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_body_is_kept_as_its_length_and_hash(self):
        record = logged(
            self.hook,
            {"operation_id": "op-1", "profile": "shared", "content": "我对花生过敏", "kind": "preference"},
        )
        self.assertEqual(
            record["args"]["content"],
            {"redacted": True, "chars": 6, "sha256": audit_module._short_hash("我对花生过敏")},
        )
        # Everything that is not a body is logged as before.
        self.assertEqual(record["args"]["kind"], "preference")
        self.assertEqual(record["args"]["operation_id"], "op-1")
        self.assertNotIn("花生", self.path.read_text(encoding="utf-8"))
        self.assertEqual(verify_audit_log(self.path), (True, None, 1))

    def test_lists_of_content_are_summarized_as_a_whole(self):
        text = "发布前必须先在测试环境验证数据库迁移"
        record = logged(
            self.hook,
            {
                "items": [{"content": text, "kind": "decision"}],
                "records": [{"table": "os_operations", "row": {"person": "张三"}}],
                "triples": [{"subject": "张三", "relation": "uses_printer", "object": "HP"}],
                "messages": [{"role": "user", "content": text}],
                "output": '{"items":[{"content":"' + text + '"}]}',
                "table": "os_operations",
            },
        )
        for key in ("items", "records", "triples", "messages", "output"):
            self.assertEqual(record["args"][key]["redacted"], True, key)
            self.assertIsInstance(record["args"][key], dict, key)
        self.assertEqual(record["args"]["items"], _body_summary([{"content": text, "kind": "decision"}]))
        self.assertEqual(record["args"]["table"], "os_operations")
        self.assertNotIn("张三", self.path.read_text(encoding="utf-8"))

    def test_a_long_string_under_any_other_key_is_treated_as_a_body(self):
        long_text = "很长的内容" * 200
        record = logged(self.hook, {"path": "D:/data/notes/a.md", "note": "短", "comment": long_text})
        self.assertEqual(record["args"]["path"], "D:/data/notes/a.md")
        self.assertEqual(record["args"]["note"], "短")
        self.assertEqual(record["args"]["comment"], _body_summary(long_text))

    def test_full_mode_logs_bodies_but_still_hides_secrets(self):
        with mock.patch.dict(os.environ, {"LINKEE_AUDIT_CONTENT": "full"}):
            record = logged(
                self.hook,
                {"content": "我对花生过敏", "api_key": "sk-should-not-appear-anywhere", "kind": "preference"},
            )
        self.assertEqual(record["args"]["content"], "我对花生过敏")
        self.assertEqual(record["args"]["api_key"], "[REDACTED]")
        self.assertNotIn("sk-should-not", self.path.read_text(encoding="utf-8"))
        self.assertEqual(verify_audit_log(self.path), (True, None, 1))

    def test_an_absent_body_stays_absent_and_the_hash_is_short(self):
        record = logged(self.hook, {"content": None})
        self.assertIsNone(record["args"]["content"])
        self.assertEqual(len(_body_summary("x")["sha256"]), _HASH_HEX_LEN)

    def test_mixed_records_still_form_one_chain(self):
        append(self.hook, args={"content": "写在前面的记录"})
        logged(self.hook, {"content": "后来的一条", "kind": "fact"})
        ok, bad, total = verify_audit_log(self.path)
        self.assertEqual((ok, bad, total), (True, None, 2))


if __name__ == "__main__":
    unittest.main()
