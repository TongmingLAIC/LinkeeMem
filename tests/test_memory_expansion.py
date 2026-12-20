"""二次召回的词项、排序和外部可见范围。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_device_awareness import isolated_env, make_server
from test_hybrid_recall import FakeEmbedder
from linkeemem.engine.capabilities.memory.expansion import expansion_query, fuse_expanded
from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.engine.core.protocols import MemoryItem


def ranked(*names: str) -> list[tuple[float, MemoryItem]]:
    return [(1.0, MemoryItem(id=name, content=name, score=1.0)) for name in names]


class ExpansionTests(unittest.TestCase):
    def test_only_new_entities_from_relevant_lines(self) -> None:
        lines = ["Orchid is based in London.\nMaple was founded by Zoë Parker.",
                 "Maple was founded by Zoë Parker.", "Eagle is based in Texas."]
        self.assertEqual(expansion_query("Who founded Maple?", lines), "Zoë Parker")
        self.assertFalse(expansion_query("who founded MAPLE?", ["Maple"]))
        self.assertEqual(expansion_query("林海计划", ["林海计划的负责人是王小明。"]), "王小明")
        self.assertEqual(expansion_query("林海计划", ["林静负责林海计划。"]), "林静")
        self.assertEqual(expansion_query("林海计划", ["这个工作交给「白鲸科技」。"]), "白鲸科技")

    def test_limit_and_deduplication(self) -> None:
        passages = ["青松由「甲方」「乙方」「甲方」负责", "青松由「丙方」跟进", "青松由「丁方」跟进"]
        self.assertEqual(expansion_query("青松", passages), "甲方 乙方 丙方")

    def test_second_rank_has_half_weight_without_duplicate_hits(self) -> None:
        first, second = ranked("one", "both"), ranked("extra", "both")
        result = fuse_expanded(first, second)
        self.assertEqual([item.id for _, item in result], ["both", "one", "extra"])
        values = {item.id: score for score, item in result}
        self.assertAlmostEqual(values["extra"] * 2, values["one"], places=3)
        for score, item in result:
            self.assertEqual(score, item.score)
            self.assertLessEqual(score, 1)
        self.assertEqual(first[0][1].score, 1.0)

    def test_retrieval_can_introduce_evidence_when_the_first_page_is_full(self) -> None:
        first = ranked(*(str(i) for i in range(20)))
        merged = fuse_expanded(first, ranked("other", "related"))
        self.assertEqual(merged[0][1].id, "0")
        self.assertIn("other", [item.id for _, item in merged[:8]])

    def test_derived_entities_are_never_forwarded_to_embeddings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            embedding = FakeEmbedder()
            store = SQLiteMemoryStore(db_path=Path(directory) / "memory.db", embedding=embedding)
            try:
                for text in ("林海项目由「晨星科技」负责。", "晨星科技坐落在杭州。"):
                    asyncio.run(store.save(text, profile="demo", scope="profile"))
                with patch.object(embedding, "embed_query", wraps=embedding.embed_query) as model:
                    result = asyncio.run(store.recall("林海项目", profile="demo", expansion_seeds=3))
                    model.assert_awaited_once_with("林海项目")
                self.assertEqual(len(result), 2)
                with patch.object(store, "_by_keywords", wraps=store._by_keywords) as keyword:
                    asyncio.run(store.recall("林海项目", profile="demo", exact=True, expansion_seeds=3))
                    keyword.assert_not_called()
            finally:
                asyncio.run(store.aclose())

    def test_only_the_original_query_reaches_the_audit_log(self) -> None:
        with isolated_env({"LINKEE_AUDIT_CONTENT": ""}) as root:
            server = make_server(root)
            try:
                for text in ("白鹭项目由「绿松石科技」负责。", "绿松石科技总部在苏州。"):
                    server.call_tool("memory_save", {"content": text})
                page = server.call_tool("memory_recall", {"query": "白鹭项目", "expand": 1})
                self.assertEqual(page["count"], 2)
            finally:
                server.close()
                server.evolution.close()
            log = (root / "memory/storage/shared/audit.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("绿松石科技", log)
            rows = [json.loads(line) for line in log.splitlines() if line]
            self.assertEqual([r["args"]["query"] for r in rows
                              if r["tool"] == "memory_recall" and not r["args"].get("exact")], ["白鹭项目"])

    def test_team_overflow_is_deferred_after_fusion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteMemoryStore(db_path=Path(directory) / "memory.db")
            try:
                for text, layer in (("林海项目由「晨星科技」负责。", "team"), ("晨星科技总部在杭州。", "team"),
                                    ("晨星科技的会议在周三。", "member")):
                    asyncio.run(store.save(text, profile="demo", scope="profile", metadata={"layer": layer}))
                hits = asyncio.run(store.recall("林海项目", profile="demo", top_k=2, expansion_seeds=2, team_cap=1))
                self.assertEqual([item.metadata["layer"] for item in hits], ["team", "member"])
            finally:
                asyncio.run(store.aclose())


if __name__ == "__main__":
    unittest.main()
