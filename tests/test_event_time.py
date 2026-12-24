"""Event time (occurredAt) and conversation import, against the real storage engine."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore, _occurred
from linkeemem.memory_port import event_time
from linkeemem.server import TOOLS, build_app


class EventTimeParsingTests(unittest.TestCase):
    def test_accepted_forms_are_normalized_to_utc(self):
        self.assertEqual(event_time("2023-05-08"), "2023-05-08T00:00:00+00:00")
        self.assertEqual(event_time("2023-05-08T13:56:00+08:00"), "2023-05-08T05:56:00+00:00")
        self.assertEqual(event_time("2023-05-08T05:56:00Z"), "2023-05-08T05:56:00+00:00")
        self.assertEqual(event_time(1683525360), "2023-05-08T05:56:00+00:00")
        self.assertEqual(event_time(""), "")
        self.assertEqual(event_time(None), "")

    def test_bad_values_are_rejected(self):
        for bad in ("上周三", "8 May 2023", True, 0, -5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                event_time(bad)

    def test_store_reads_metadata_and_falls_back_to_write_time(self):
        self.assertEqual(_occurred({"occurredAt": "2023-05-08T05:56:00+00:00"}, 9.0), 1683525360.0)
        self.assertEqual(_occurred({"occurredAt": 1683525360}, 9.0), 1683525360.0)
        self.assertEqual(_occurred({"occurredAt": "not a time"}, 9.0), 9.0)
        self.assertEqual(_occurred({}, 9.0), 9.0)


class EngineEventTimeTests(unittest.TestCase):
    def setUp(self):
        # The engine may keep SQLite handles open on Windows; leftover temp files are harmless.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "LINKEE_CORE": "legacy",
            "LINKEE_DATA_ROOT": str(root / "memory"),
            "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution"),
        })
        self._env.start()
        os.environ.pop("LINKEE_MEMORY_DEDUP", None)
        self.app = build_app()

    def tearDown(self):
        self.app.evolution.store.close()
        self._env.stop()
        self._tmp.cleanup()

    def call(self, name, arguments):
        return self.app.call_tool(name, arguments, "event-test")

    def recall(self, query, **extra):
        return self.call("memory_recall", {"query": query, **extra})["results"]

    def test_saved_event_time_is_returned_by_recall_and_get(self):
        saved = self.call("memory_save", {
            "content": "张三上周三去了杭州出差", "person": "张三", "occurredAt": "2026-11-11T09:00:00+08:00",
        })
        self.assertEqual(saved["occurredAt"], "2026-11-11T01:00:00+00:00")
        hit = self.recall("张三杭州出差")[0]
        self.assertEqual(hit["occurredAt"], "2026-11-11T01:00:00+00:00")
        self.assertNotEqual(hit["createdAt"], hit["occurredAt"])
        item = self.call("memory_get", {"id": saved["id"]})["item"]
        self.assertEqual(item["occurredAt"], "2026-11-11T01:00:00+00:00")

    def test_without_event_time_both_times_are_the_write_time(self):
        self.call("memory_save", {"content": "张三喜欢 A 方案", "person": "张三"})
        hit = self.recall("张三喜欢 A 方案")[0]
        self.assertTrue(hit["createdAt"])
        self.assertEqual(hit["occurredAt"], hit["createdAt"])

    def test_equal_relevance_puts_the_later_event_first_even_if_written_earlier(self):
        later = self.call("memory_save", {"content": "张三喜欢用 C 方案", "person": "张三", "occurredAt": "2026-10-01"})
        earlier = self.call("memory_save", {"content": "张三喜欢用 A 方案", "person": "张三", "occurredAt": "2026-03-01"})
        self.assertEqual([hit["id"] for hit in self.recall("张三")[:2]], [later["id"], earlier["id"]])

    def test_bad_event_time_is_rejected_and_nothing_is_written(self):
        with self.assertRaises(ValueError):
            self.call("memory_save", {"content": "张三去了北京", "person": "张三", "occurredAt": "上周"})
        self.assertEqual(self.recall("张三北京"), [])

    def test_same_line_at_different_times_is_kept_and_same_time_is_deduplicated(self):
        first = self.call("memory_save", {"content": "王五去了健身房", "person": "王五", "occurredAt": "2026-11-01"})
        other_day = self.call("memory_save", {"content": "王五去了健身房", "person": "王五", "occurredAt": "2026-11-08"})
        same_day = self.call("memory_save", {"content": "王五去了健身房。", "person": "王五", "occurredAt": "2026-11-08"})
        self.assertNotEqual(first["id"], other_day["id"])
        self.assertEqual(same_day["id"], other_day["id"])
        self.assertTrue(same_day["deduplicated"])
        # Without an explicit time, duplicates are still caught as before.
        plain = self.call("memory_save", {"content": "王五喜欢游泳", "person": "王五"})
        again = self.call("memory_save", {"content": "王五喜欢游泳", "person": "王五"})
        self.assertEqual(again["id"], plain["id"])

    def test_import_conversation_stores_each_turn_with_speaker_and_time(self):
        result = self.call("memory_import_conversation", {
            "sessionKey": "s1",
            "occurredAt": "2023-05-08T13:56:00+08:00",
            "messages": [
                {"speaker": "Caroline", "content": "我昨天去了 LGBTQ 支持小组"},
                {"speaker": "Melanie", "content": "听起来很棒"},
                {"role": "user", "content": "  "},
                {"speaker": "Caroline", "content": "下个月我要去看画展", "occurredAt": "2023-05-08T14:10:00+08:00"},
            ],
        })
        self.assertEqual((result["saved"], result["deduplicated"], len(result["ids"])), (3, 0, 3))
        hit = self.recall("Caroline 支持小组")[0]
        self.assertEqual(hit["content"], "Caroline：我昨天去了 LGBTQ 支持小组")
        self.assertEqual(hit["occurredAt"], "2023-05-08T05:56:00+00:00")
        self.assertEqual(hit["sessionKey"], "s1")
        self.assertEqual(self.recall("画展")[0]["occurredAt"], "2023-05-08T06:10:00+00:00")
        # Importing the same conversation again stores nothing new.
        again = self.call("memory_import_conversation", {
            "sessionKey": "s1",
            "occurredAt": "2023-05-08T13:56:00+08:00",
            "messages": [{"speaker": "Melanie", "content": "听起来很棒"}],
        })
        self.assertEqual((again["saved"], again["deduplicated"]), (0, 1))
        self.assertEqual(again["ids"][0], result["ids"][1])

    def test_import_checks_every_turn_before_writing(self):
        with self.assertRaises(ValueError):
            self.call("memory_import_conversation", {"messages": [
                {"speaker": "A", "content": "第一句话很正常"},
                {"speaker": "B", "content": "第二句时间写错", "occurredAt": "昨天"},
            ]})
        self.assertEqual(self.recall("第一句话很正常"), [])
        for bad in ([], [{"content": " "}], ["不是对象"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call("memory_import_conversation", {"messages": bad})
        with self.assertRaises(ValueError):
            self.call("memory_import_conversation", {"messages": [{"content": f"第{i}句"} for i in range(101)]})

    def test_import_does_not_start_experience_generation(self):
        evolution = self.app.evolution
        with mock.patch.object(evolution, "ingest") as ingest, \
                mock.patch.object(evolution, "run_now") as run_now, \
                mock.patch.object(evolution, "note_material") as note:
            self.call("memory_import_conversation", {
                "messages": [{"role": "user", "content": f"第 {i} 轮问题"} for i in range(8)],
            })
        ingest.assert_not_called()
        run_now.assert_not_called()
        note.assert_not_called()

    def test_tool_is_listed_with_its_schema(self):
        schema = TOOLS["memory_import_conversation"]["inputSchema"]
        self.assertEqual(schema["required"], ["messages"])
        self.assertIn("occurredAt", TOOLS["memory_save"]["inputSchema"]["properties"])


class EventTimeMigrationTests(unittest.TestCase):
    def test_old_rows_get_their_write_time_or_metadata_time(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "memory.db"
            SQLiteMemoryStore(db_path=path)
            with closing(sqlite3.connect(path)) as conn, conn:
                # The index on the column must go first; a database this old
                # predates both the column and the partial backfill index.
                conn.execute("DROP INDEX IF EXISTS idx_mem2_occurred_null")
                conn.execute("ALTER TABLE memory_v2 DROP COLUMN occurred_at")
                conn.execute(
                    "INSERT INTO memory_v2 (id, scope, profile, kind, status, content, metadata, created_at, updated_at) "
                    "VALUES ('a','profile','shared','fact','active','张三去了杭州',?,100,100)",
                    (json.dumps({"person": "张三"}),),
                )
                conn.execute(
                    "INSERT INTO memory_v2 (id, scope, profile, kind, status, content, metadata, created_at, updated_at) "
                    "VALUES ('b','profile','shared','fact','active','张三去了北京',?,200,200)",
                    (json.dumps({"person": "张三", "occurredAt": "2023-05-08T05:56:00+00:00"}),),
                )
            store = SQLiteMemoryStore(db_path=path)
            items = {item.id: item for item in asyncio.run(store.recall("张三去了", profile="shared"))}
            self.assertEqual(float(items["a"].occurred_at), 100.0)
            self.assertEqual(float(items["b"].occurred_at), 1683525360.0)
            self.assertEqual(float(items["b"].created_at), 200.0)


if __name__ == "__main__":
    unittest.main()
