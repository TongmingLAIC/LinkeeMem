"""从应用入口验证新核心召回、预算、交接以及旧版返回形状。"""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from test_c1_tools import note
from test_core_compat import application
from linkeemem.core import Core
from linkeemem.core.store import Store


class RecallToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "memory/storage/shared/core.db"
        self.app = self.enterContext(application(self.root, "core"))

    def call(self, tool: str, **args) -> dict:
        return self.app.call_tool(tool, args)

    def search(self, query: str, **args) -> dict:
        page = self.call("memory_recall", query=query, **args)
        self.assertEqual(page["results"], page["memories"] + page["segments"])
        self.assertEqual(page["count"], len(page["results"]))
        self.assertEqual(page["count"], sum(page["quota"].values()))
        self.assertLessEqual(page["count"], page["topK"])
        size = sum(len(item["content"]) for item in page["results"])
        size += sum(len(q["quote"]) for m in page["memories"] for q in m.get("evidence", []))
        self.assertEqual(page["chars"], size)
        self.assertLessEqual(size, page["budget"])
        self.assertNotIn("_quotes", json.dumps(page))
        return page

    def tearDown(self) -> None:
        self.assertFalse(list(self.root.rglob("memory.db")))

    def test_empty_and_invalid_queries_do_not_create_database(self) -> None:
        self.assertFalse(self.search("南园")["results"])
        self.assertFalse(self.call("memory_brief")["results"])
        with self.assertRaisesRegex(ValueError, "query"):
            self.search(" ")
        for bounds in (["2026-03-02", "2026-03-01"], ["今天"], "昨天"):
            with self.subTest(bounds=bounds), self.assertRaisesRegex(ValueError, "between"):
                self.search("南园", between=bounds)
        self.assertFalse(self.path.exists())

    def test_evidence_and_records_share_the_same_budget(self) -> None:
        sid, = self.call("records_ingest", records=[note("周报记录 " + "清单" * 200)])["ids"]
        mid = self.call("memory_save", content="周报用表格", evidence=[sid])["id"]
        page = self.search("周报")
        self.assertEqual([row["id"] for row in page["results"]], [mid, sid])
        result = page["memories"][0]
        self.assertEqual(result["evidenceIds"], [sid])
        quote, = result["evidence"]
        self.assertEqual(quote["source_ref"], sid)
        self.assertEqual(len(quote["quote"]), 200)
        self.assertTrue(quote["truncated"])
        page = self.search("周报记录", include=["evidence"], budget=10)
        self.assertEqual(page["chars"], 10)
        self.assertEqual(page["memories"][0]["id"], mid)
        self.assertFalse(page["segments"])
        self.assertTrue(page["hasMore"])
        page = self.search("周报", include=["memory"])
        self.assertNotIn("evidence", page["memories"][0])
        self.assertEqual(self.search("周报", include=["records"])["results"][0]["id"], sid)
        self.call("memory_forget", id=sid)
        page = self.search("周报")
        self.assertFalse(page["segments"])
        self.assertFalse(page["memories"][0]["evidenceIds"])

    def test_explicit_time_bounds_are_inclusive_and_use_utc(self) -> None:
        ref, = self.call("records_ingest", records=[note("北湖签收")])["ids"]
        ts = "2026-04-20T00:00:00Z"
        mid = self.call("memory_save", content="北湖签收完成", occurredAt=ts)["id"]
        self.call("memory_save", content="北湖签收复查", occurredAt="2026-04-20T00:00:01Z")
        interval = [ts, 1776643200000]
        self.assertEqual([r["id"] for r in self.search("北湖", between=interval)["results"]], [mid, ref])
        self.assertFalse(self.call("records_search", query="北湖", source_type="chat")["results"])
        self.assertEqual(self.call("records_search", query="北湖", source_type=["note"],
                                   between=interval)["results"][0]["id"], ref)

    def test_same_batch_same_time_and_newer_batch_wins_equal_scores(self) -> None:
        ids = self.call("memory_save_batch", items=[{"content": "北湖会议甲"}, {"content": "北湖会议乙"}])["ids"]
        with Store(self.path).read() as db:
            self.assertEqual(db.execute("SELECT count(DISTINCT recorded_at) FROM memories").fetchone()[0], 1)
        last = self.call("memory_save", content="北湖会议丙")["id"]
        self.assertEqual([r["id"] for r in self.search("北湖会议")["memories"]], [last, *ids])

    def test_budget_preserves_matching_passages_and_original_offsets(self) -> None:
        texts = ["无关记录。\n" * 100 + f"白鹭设备交接 {i}\n" + "其他内容。\n" * 80 for i in range(6)]
        ids = self.call("memory_save_batch", items=[{"content": text} for text in texts])["ids"]
        original = dict(zip(ids, texts, strict=True))
        page = self.search("白鹭设备", budget=1000)
        self.assertEqual(page["count"], 5)
        self.assertEqual(page["chars"], 1000)
        for hit in page["results"]:
            self.assertTrue(hit["truncated"])
            self.assertIn("白鹭设备", hit["content"])
            start = hit["offset"]
            self.assertEqual(original[hit["id"]][start:start + len(hit["content"])], hit["content"])
        full = self.search("白鹭设备", budget=50000)
        self.assertEqual(full["count"], 6)
        self.assertFalse(any(m.get("truncated") for m in full["memories"]))

    def test_bad_counts_and_switches_have_notes(self) -> None:
        self.call("memory_save", content="南园交接")
        page = self.search("南园", budget=-1, top_k=False, include="all", rerank=1, expand=True)
        self.assertEqual((page["chars"], page["budget"], page["topK"]), (1, 1, 8))
        for key in ("budget", "include", "top_k", "rerank", "expand"):
            self.assertIn(key, page["note"])
        self.assertTrue(page["hasMore"])
        self.assertEqual(self.search("南园", budget=100000)["budget"], 50000)
        self.assertFalse(self.search("南园", include=["events"])["results"])

    def test_sessions_and_projects_are_isolated(self) -> None:
        args = dict(project="A", session_key="week")
        first = self.call("session_checkpoint", note="南园等待复查", **args)
        next_one = self.call("session_checkpoint", note="南园交接完成", **args)
        self.assertEqual(next_one["replaced"], first["id"])
        self.call("memory_save", kind="preference", content="南园需要表格", project="A")
        brief = self.call("memory_brief", **args)
        self.assertEqual(set(brief["sections"]), {"team", "member", "session"})
        self.assertEqual(brief["sections"]["session"]["items"][0]["id"], next_one["id"])
        self.assertFalse(self.call("memory_brief", project="B", session_key="week")["results"])
        self.assertFalse(self.call("memory_brief", project="B", session_key="week")["sections"]["session"]["items"])
        self.assertFalse(self.search("南园", project="B")["results"])
        self.assertFalse(self.search("南园", profile="new")["results"])
        self.assertEqual(len(self.search("南园", **args)["results"]), 2)

    def test_team_caps_do_not_apply_to_explicit_team_query(self) -> None:
        self.call("memory_save", content="北湖会议本人")
        for i in range(4):
            self.call("memory_save", content=f"北湖会议团队 {i}", layer="team")
        page = self.search("北湖会议", budget=18, top_k=4)
        self.assertIn("member", {m["layer"] for m in page["results"]})
        self.assertLessEqual(sum(len(m["content"]) for m in page["results"] if m["layer"] == "team"), 9)
        self.assertEqual(self.search("北湖会议", layer="team", top_k=4)["quota"], {"team": 4, "member": 0})

    def test_vector_failure_keeps_keyword_search_and_rolls_back_failed_batch(self) -> None:
        class Broken:
            def embed_texts(self, texts):
                raise RuntimeError("unavailable")

        with patch("linkeemem.segment_embedding.segment_provider", return_value=nullcontext(Broken())):
            mid = self.call("memory_save", content="南园需要表格")["id"]
            page = self.search("南园")
            self.assertIn("向量", page["note"])
            self.assertEqual(page["results"][0]["id"], mid)
            with self.assertRaisesRegex(ValueError, "evidence"):
                self.call("memory_save_batch", items=[{"content": "南园备份"},
                                                      {"content": "南园复核", "evidence": ["seg_missing"]}])
        self.assertEqual([h["id"] for h in self.app.memory.recall_query(query="南园").hits], [mid])
        self.assertEqual(Core(self.path).recall("南园")["count"], 1)
