"""各类工具的阶段计时保留返回行为、并发上下文与失败语义。"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem import request_trace as tracing
from test_device_awareness import isolated_env, make_server


class PhaseTimingTests(unittest.TestCase):
    def test_all_tool_families_have_common_and_business_phases(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith(("LINKEE_", "SKILL_EVOLUTION_"))}
        from linkeemem.engine.capabilities.embedding.factory import UnavailableEmbedding

        env.update({"LINKEE__RETRIEVAL__STRATEGY": "hybrid", "LINKEE_SLOW_MS": "0"})
        with mock.patch.dict(os.environ, env, clear=True), isolated_env({"LINKEE_REQUEST_TIMING": "1"}) as root, \
                mock.patch("linkeemem.engine.runtime.build_memory_embedding", return_value=None), \
                mock.patch("linkeemem.engine.runtime.build_plane_embedding", return_value=UnavailableEmbedding("offline test")):
            app = make_server(root)
            try:
                def call(name, arguments, expected):
                    result = app.call_tool(name, arguments, "phase-test")
                    row = tracing.query("shared", {"tool": [name]})["items"][0]
                    detail = tracing.query("shared", {"trace_id": [row["trace_id"]]})
                    names = {item["name"] for item in detail["spans"]}
                    self.assertTrue({"trace.initialize", "request.prepare", "device.resolve", *expected} <= names, (name, names))
                    self.assertEqual(row["status"], "success", name)
                    self.assertAlmostEqual(detail["covered_ms"] + detail["uncovered_ms"], row["duration_ms"])
                    self.assertLessEqual(detail["covered_ms"], row["duration_ms"])
                    self.assertNotIn("phase-private-content", json.dumps(detail))
                    return result

                saved = call("memory_save", {"content": "phase-private-content"}, {"memory.save", "db.write_transaction", "db.connect", "hooks.after"})
                call("memory_recall", {"query": "phase-private-content"}, {"memory.recall", "memory.keyword_search", "db.query"})
                call("memory_get", {"id": saved["id"]}, {"memory.get", "memory.store_get"})
                call("memory_forget", {"id": saved["id"]}, {"memory.forget", "memory.store_forget"})
                operation = call("operation_begin", {"mode": "write", "pin_workspace": False}, {"tool.catalogue", "tool.forward"})
                op = {"operation_id": operation["operation_id"]}
                call("kb_add_text", {**op, "text": "phase-private-content", "source": "phases.md"}, {"kb.import_text", "kb.index_write"})
                call("kb_search", {**op, "query": "phase-private-content"}, {"kb.search", "kb.keyword_search"})
                call("db_import_records", {**op, "table": "phase_items", "records": [{"name": "phase-private-content"}]}, {"db.prepare_records", "db.import_rows"})
                call("db_query_sql", {**op, "sql": "SELECT name FROM phase_items"}, {"db.query_sql", "db.validate_sql", "db.execute_sql"})
                call("graph_search_entities", {**op, "query": "phase-private-content"}, {"graph.load", "graph.search"})
                call("skill_list", op, {"skill.catalogue", "skill.list"})
                call("operation_close", op, {"tool.forward", "operation"})
                shortcut = call("shortcut_create", {"description": "phase-private-content"}, {"shortcut.create", "evolution.lock_wait"})
                call("shortcut_list", {}, {"shortcut.list", "evolution.lock_wait"})
                call("dream_status", {}, {"evolution.config_read"})
                call("evolution_ingest", {"sessionKey": "phases", "messages": [{"role": "user", "content": "phase-private-content"}]},
                     {"evolution.normalize", "evolution.check_skip", "memory.save_turns", "evolution.config_read", "evolution.ingest"})
            finally:
                app.evolution.close()

    def test_timed_sync_async_errors_and_background_isolation(self):
        @tracing.timed("test.sync")
        def sync(value: int) -> int:
            return value + 1

        @tracing.timed("test.async")
        async def asynchronous(value: int) -> int:
            await asyncio.sleep(0)
            return sync(value)

        @tracing.timed("test.failure")
        def fail():
            raise ValueError("phase-private-content")

        self.assertTrue(inspect.iscoroutinefunction(asynchronous))
        self.assertEqual(str(inspect.signature(sync)), "(value: 'int') -> 'int'")
        self.assertEqual(sync(1), 2)
        with isolated_env({"LINKEE_REQUEST_TIMING": "1"}):
            with tracing.request("test", "shared", "test") as trace:
                self.assertEqual(asyncio.run(asynchronous(1)), 2)
                background = threading.Thread(target=lambda: sync(4))
                background.start()
                background.join()
                with self.assertRaises(ValueError):
                    fail()
            detail = tracing.query("shared", {"trace_id": [trace.trace_id]})
            rows = [item for item in detail["spans"] if item["name"].startswith("test.")]
            self.assertEqual([item["name"] for item in rows], ["test.async", "test.sync", "test.failure"])
            self.assertEqual(rows[-1]["error_type"], "ValueError")
            self.assertEqual(rows[1]["parent_span_id"], rows[0]["span_id"])
            self.assertNotIn("phase-private-content", json.dumps(detail))
            self.assertIsNone(tracing.current_trace.get())

    def test_nested_parallel_coverage_and_storage_event(self):
        spans = [dict(offset_ms=1, duration_ms=6), dict(offset_ms=2, duration_ms=2),
                 dict(offset_ms=5, duration_ms=4), dict(offset_ms=11, duration_ms=5)]
        self.assertEqual(tracing.coverage(12, spans), {"covered_ms": 9, "uncovered_ms": 3})
        self.assertEqual(tracing.coverage(None, []), {"covered_ms": 0, "uncovered_ms": 0})
        with isolated_env({"LINKEE_REQUEST_TIMING": "1"}):
            with tracing.request("test", "shared", "test") as trace:
                with tracing.span("parent"):
                    tracing.completed_event("audit_append", 0.01)
            rows = tracing.query("shared", {"trace_id": [trace.trace_id]})["spans"]
            parent = next(row for row in rows if row["name"] == "parent")
            event = next(row for row in rows if row["name"] == "audit_append")
            self.assertEqual(event["parent_span_id"], parent["span_id"])
            self.assertGreaterEqual(event["offset_ms"], 0)

    def test_record_lock_conflict_retries_but_other_errors_do_not(self):
        import sqlite3
        error = sqlite3.OperationalError("busy")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with isolated_env({"LINKEE_REQUEST_TIMING": "1"}):
            original = tracing.database
            calls = []
            def database():
                calls.append(1)
                if len(calls) == 1:
                    raise error
                return original()
            with mock.patch.object(tracing, "database", side_effect=database), tracing.request("test", "shared", "test"):
                pass
            self.assertEqual(tracing.query("shared", {})["total"], 1)
            self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
