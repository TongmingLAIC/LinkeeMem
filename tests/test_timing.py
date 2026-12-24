"""Per-call timing: phases recorded, slow calls flagged, memory content never logged."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine import mcp as engine_mcp
from linkeemem.engine.timing import DEFAULT_SLOW_MS, CallTimer, result_size, slow_threshold_ms


class TimerTests(unittest.TestCase):
    def test_threshold_defaults_and_can_be_changed_or_disabled(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LINKEE_SLOW_MS", None)
            self.assertEqual(slow_threshold_ms(), DEFAULT_SLOW_MS)
        with mock.patch.dict(os.environ, {"LINKEE_SLOW_MS": "250"}):
            self.assertEqual(slow_threshold_ms(), 250.0)
        with mock.patch.dict(os.environ, {"LINKEE_SLOW_MS": "abc"}):
            self.assertEqual(slow_threshold_ms(), DEFAULT_SLOW_MS)
        with mock.patch.dict(os.environ, {"LINKEE_SLOW_MS": "0"}):
            self.assertFalse(CallTimer("memory_save").finish()["slow"])

    def test_slow_calls_go_to_stderr_and_every_call_to_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timing.jsonl"
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"LINKEE_TIMING_FILE": str(path), "LINKEE_SLOW_MS": "0.001"}), \
                    redirect_stderr(stderr):
                timer = CallTimer("memory_recall")
                with timer.phase("call"):
                    sum(range(10000))
                timer.note(items=3)
                entry = timer.finish()
            self.assertTrue(entry["slow"])
            self.assertIn("[linkeemem slow]", stderr.getvalue())
            logged = json.loads(path.read_text(encoding="utf-8").strip())
            self.assertEqual(logged["tool"], "memory_recall")
            self.assertEqual(logged["items"], 3)
            self.assertIn("call", logged["phases_ms"])

    def test_fast_calls_print_nothing(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"LINKEE_SLOW_MS": "100000"}), redirect_stderr(stderr):
            os.environ.pop("LINKEE_TIMING_FILE", None)
            CallTimer("memory_get").finish()
        self.assertEqual(stderr.getvalue(), "")

    def test_result_size_counts_listed_items(self):
        self.assertEqual(result_size({"results": [1, 2]}), 2)
        self.assertEqual(result_size({"rows": []}), 0)
        self.assertIsNone(result_size({"id": "x"}))
        self.assertIsNone(result_size(None))


class EngineTimingTests(unittest.TestCase):
    def test_engine_calls_are_timed_without_logging_content(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "timing.jsonl"
            env = {
                "LINKEE_CORE": "legacy",
                "LINKEE_DATA_ROOT": str(Path(tmp) / "memory"),
                "SKILL_EVOLUTION_DATA_DIR": str(Path(tmp) / "evolution"),
                "LINKEE_TIMING_FILE": str(path),
                "LINKEE_SLOW_MS": "0",
            }
            with mock.patch.dict(os.environ, env):
                from linkeemem.server import build_app
                app = build_app()
                try:
                    app.call_tool("memory_save", {"content": "只属于张三的秘密内容", "person": "张三"}, "timing-test")
                    with self.assertRaises(Exception):
                        asyncio.run(engine_mcp.execute("lk_no_such_tool", {}))
                finally:
                    app.evolution.store.close()
            text = path.read_text(encoding="utf-8")
            rows = [json.loads(line) for line in text.splitlines()]
            # Storage-layer events (report_event) share the file; call rows carry "tool".
            calls = [row for row in rows if "tool" in row]
            saves = [row for row in calls if row["tool"] == "memory_save"]
            self.assertTrue(saves)
            self.assertTrue(saves[-1]["ok"])
            self.assertEqual(saves[-1]["surface"], "memory")
            self.assertTrue({"setup", "operation", "assemble", "call", "close"} <= set(saves[-1]["phases_ms"]))
            failed = [row for row in calls if row["tool"] == "no_such_tool"]
            self.assertEqual(failed[-1]["error"], "ValueError")
            self.assertFalse(failed[-1]["ok"])
            self.assertNotIn("秘密内容", text)


if __name__ == "__main__":
    unittest.main()
