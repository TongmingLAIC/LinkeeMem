"""memory_save_batch：一次事务、一次向量化写入多条记忆。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.engine.capabilities.memory.tools import build_memory_tools
from linkeemem.memory_port import MAX_BATCH_ITEMS
from test_linkeemem import ReceiptPlane, build


class CountingEmbedder:
    """Records every embed_texts call so batching is observable."""

    name = "counting"

    def __init__(self, *, fail=False):
        self.calls: list[list[str]] = []
        self.fail = fail

    async def embed_texts(self, texts):
        if self.fail:
            raise RuntimeError("embedding service down")
        self.calls.append(list(texts))
        return [[float(len(text))] for text in texts]

    async def embed_query(self, query):
        return [float(len(query))]

    async def aclose(self):
        pass


def run(coro):
    return asyncio.run(coro)


class StoreBatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self._tmp.name) / "memory.db"
        self.embedder = CountingEmbedder()
        self.store = SQLiteMemoryStore(db_path=self.path, embedding=self.embedder)

    def tearDown(self):
        self._tmp.cleanup()

    def rows(self, count):
        return [(f"第 {i} 批次条目内容", "summary", {"tags": ["批量"]}) for i in range(count)]

    def test_the_whole_batch_is_one_embedding_call(self):
        ids = run(self.store.save_many(self.rows(40), scope="profile", profile="shared"))
        self.assertEqual(len(ids), 40)
        self.assertEqual([len(texts) for texts in self.embedder.calls], [40])
        status = run(self.store.vector_status())
        self.assertEqual((status["withVector"], status["missing"]), (40, 0))

    def test_batch_rows_are_recallable(self):
        run(self.store.save_many(
            [("用户每天早上七点在滨江公园晨跑", "fact", None),
             ("团队的发布流程是先迁移再上线", "decision", None)],
            scope="profile", profile="shared",
        ))
        hits = run(self.store.recall("晨跑", profile="shared"))
        self.assertTrue(any("滨江公园" in str(hit.content) for hit in hits))

    def test_embedding_failure_leaves_the_batch_keyword_only(self):
        self.store = SQLiteMemoryStore(db_path=self.path, embedding=CountingEmbedder(fail=True))
        ids = run(self.store.save_many(self.rows(5), scope="profile", profile="shared"))
        self.assertEqual(len(ids), 5)
        status = run(self.store.vector_status())
        self.assertEqual((status["withVector"], status["missing"]), (0, 5))
        hits = run(self.store.recall("批次条目", profile="shared"))
        self.assertEqual(len(hits), 5)

    def test_scope_rules_match_single_save(self):
        with self.assertRaises(Exception):
            run(self.store.save_many(self.rows(1), scope="profile", profile=None))
        with self.assertRaises(Exception):
            run(self.store.save_many(self.rows(1), scope="session", profile="shared"))


class RecordingService:
    """Stands in for the memory service: records the rows save_many got."""

    def __init__(self):
        self.batches: list[tuple[list, dict]] = []

    async def save_many(self, rows, **options):
        self.batches.append((list(rows), options))
        return [f"b-{index}" for index in range(len(rows))]


class EngineToolTests(unittest.TestCase):
    def test_items_map_to_rows_with_defaults_and_blanks_skipped(self):
        memory = RecordingService()
        spec = next(tool for tool in build_memory_tools(memory) if tool.name == "memory_save_batch")
        result = asyncio.run(spec.handler(
            [
                {"content": "第一条", "kind": "decision", "metadata": {"who": "甲"}},
                {"content": "  "},
                {"content": "第二条"},
                {"content": "", "kind": "fact"},
            ],
            scope="profile", profile="shared",
        ))
        rows, options = memory.batches[0]
        self.assertEqual(rows, [("第一条", "decision", {"who": "甲"}), ("第二条", "fact", None)])
        self.assertEqual((options["scope"], options["profile"]), ("profile", "shared"))
        self.assertEqual(result, {"ids": ["b-0", "b-1"], "count": 2, "scope": "profile"})

    def test_the_schema_offers_items_and_shared_defaults(self):
        memory = RecordingService()
        spec = next(tool for tool in build_memory_tools(memory) if tool.name == "memory_save_batch")
        self.assertEqual(spec.input_schema["required"], ["items"])
        self.assertIn("kind", spec.input_schema["properties"])
        self.assertEqual(spec.metadata["surface"], "memory")


class BatchPlane(ReceiptPlane):
    """ReceiptPlane that answers a batch write like the real storage engine."""

    def call(self, name, arguments):
        if name == "lk_memory_save_batch":
            self.calls.append((name, dict(arguments)))
            items = arguments.get("items") or []
            ids = [f"batch-{len(self.saved) + 1 + index}" for index in range(len(items))]
            for item, item_id in zip(items, ids):
                self.saved.append({
                    "id": item_id,
                    "content": item.get("content"),
                    "score": 0.9,
                    "scope": arguments.get("scope"),
                    "kind": item.get("kind"),
                    "metadata": item.get("metadata") or {},
                    "created_at": str(1_700_000_000 + len(self.saved) * 60),
                })
            return {
                "receipt_id": "rb",
                "profile": arguments.get("profile"),
                "results": [{"surface": "memory", "operation": "memory_save_batch", "status": "stored",
                             "details": {"ids": ids, "count": len(ids), "scope": arguments.get("scope")}}],
            }
        return super().call(name, arguments)


class ServerBatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.plane = BatchPlane()
        self.server, _ = build(self._tmp.name, plane=self.plane)

    def tearDown(self):
        self.server.evolution.store.close()
        self._tmp.cleanup()

    def batch(self, **arguments):
        return self.server.call_tool("memory_save_batch", arguments)

    def batch_calls(self):
        return [arguments for name, arguments in self.plane.calls if name == "lk_memory_save_batch"]

    def test_one_storage_call_stamps_every_item(self):
        answer = self.batch(items=[{"content": f"条目 {i}"} for i in range(5)],
                            kind="summary", sessionKey="s-1")
        self.assertEqual((answer["count"], len(answer["ids"])), (5, 5))
        self.assertEqual(len(self.batch_calls()), 1)
        sent = self.batch_calls()[0]["items"]
        self.assertEqual([item["kind"] for item in sent], ["summary"] * 5)
        self.assertTrue(all(item["metadata"].get("sessionKey") == "s-1" for item in sent))
        self.assertTrue(all(item["metadata"].get("source") == "linkeemem" for item in sent))

    def test_an_item_can_carry_its_own_kind(self):
        answer = self.batch(items=[{"content": "甲", "kind": "decision"}, {"content": "乙"}])
        sent = self.batch_calls()[0]["items"]
        self.assertEqual([item["kind"] for item in sent], ["decision", "fact"])
        self.assertEqual(answer["count"], 2)

    def test_blank_and_broken_items_are_skipped_and_counted(self):
        answer = self.batch(items=[{"content": "保留"}, {"content": " "}, {"nope": 1}, "字符串"])
        self.assertEqual((answer["count"], answer["skipped"]), (1, 3))
        self.assertEqual(self.batch_calls()[0]["items"][0]["content"], "保留")

    def test_long_content_is_clamped_and_said_so(self):
        answer = self.batch(items=[{"content": "长" * 5000}])
        self.assertEqual(len(self.batch_calls()[0]["items"][0]["content"]), 4000)
        self.assertIn("截断到 4000 字", answer["note"])

    def test_more_than_the_ceiling_is_clamped_and_said_so(self):
        answer = self.batch(items=[{"content": f"条目 {i}"} for i in range(MAX_BATCH_ITEMS + 5)])
        self.assertEqual((answer["count"], answer["skipped"]), (MAX_BATCH_ITEMS, 5))
        self.assertIn("未写入", answer["note"])

    def test_nothing_to_write_is_an_error(self):
        with self.assertRaises(ValueError):
            self.batch(items=[])
        with self.assertRaises(ValueError):
            self.batch(items=[{"content": " "}])

    def test_a_member_is_told_when_the_batch_goes_to_their_own_layer(self):
        # The default roles do not offer the batch tool; a token can allow it through its scopes.
        from linkeemem.auth import AccessStore, AuthContext, current_access, current_auth

        with tempfile.TemporaryDirectory() as directory:
            current_access.set(AccessStore.open(Path(directory) / "policy.json"))
            current_auth.set(AuthContext("alpha", "zhangsan", "member", "cursor", frozenset({"memory_save_batch"}), "test"))
            try:
                answer = self.batch(items=[{"content": "周会改到周四"}], layer="team")
            finally:
                current_auth.set(None)
                current_access.set(None)
        self.assertEqual(answer["count"], 1)
        stamped = self.batch_calls()[-1]["items"][0]["metadata"]
        self.assertEqual((stamped["layer"], stamped["person"]), ("member", "zhangsan"))
        self.assertIn("layer=team 没有生效", answer["note"])
        self.assertIn("团队层由团队管理员写入", answer["note"])

    def test_the_tool_is_listed(self):
        names = [tool["name"] for tool in self.server.tool_definitions()]
        self.assertIn("memory_save_batch", names)


if __name__ == "__main__":
    unittest.main()
