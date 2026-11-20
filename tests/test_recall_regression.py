"""Fixed Chinese recall cases. A change that makes any of these fail changes what users see.

The library below looks like a small team's shared memory. Each case names
the memory that must come back (in the top 3 unless stated) or says the
query must return nothing. Keyword cases run without an embedding model;
paraphrase cases use the concept embedder from test_hybrid_recall.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_hybrid_recall import FakeEmbedder  # noqa: E402

from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore  # noqa: E402

# key: (content, person, layer, kind, occurredAt)
LIBRARY = {
    "gym": ("王五每周三下午去健身房", "王五", "member", "fact", None),
    "tea": ("李四喜欢喝绿茶，不喝咖啡", "李四", "member", "preference", None),
    "plan_a": ("张三决定先用 A 方案做原型", "张三", "member", "decision", "2026-09-01"),
    "plan_b": ("张三改用 B 方案，A 方案性能不够", "张三", "member", "decision", "2026-10-15"),
    "release": ("发布前先跑数据库迁移，再切流量", "张三", "team", "workflow", None),
    "oncall": ("周末值班轮到李四，电话 138 开头那个", "李四", "member", "fact", None),
    "deploy": ("测试环境部署脚本在 scripts/deploy.sh", "王五", "member", "fact", None),
    "meeting": ("每周一上午十点开站会", "张三", "team", "fact", None),
    "q3": ("Q3 销售目标是 1200 万", "李四", "team", "fact", None),
    "hangzhou": ("张三上周三去杭州出差，见了客户", "张三", "member", "fact", "2026-11-11"),
    "review": ("代码评审至少要两个人通过", "王五", "team", "workflow", None),
    "allergy": ("王五对花生过敏，团建点餐要注意", "王五", "member", "preference", None),
}

KEYWORD_CASES = [
    ("王五什么时候去健身", "gym"),
    ("李四喜欢喝什么", "tea"),
    ("发布前要做什么", "release"),
    ("周末谁值班", "oncall"),
    ("部署脚本在哪", "deploy"),
    ("站会几点开", "meeting"),
    ("Q3 销售目标", "q3"),
    ("张三去杭州做什么", "hangzhou"),
    ("代码评审要几个人", "review"),
    ("谁对花生过敏", "allergy"),
]

EMPTY_CASES = ["明天天气怎么样", "量子计算的原理", "！？", "   "]


def run(coro):
    return asyncio.run(coro)


class RecallRegressionTests(unittest.TestCase):
    embedder = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = SQLiteMemoryStore(db_path=Path(self._tmp.name) / "memory.db", embedding=self.embedder)
        self.ids = {}
        for key, (content, person, layer, kind, occurred) in LIBRARY.items():
            metadata = {"person": person, "layer": layer}
            if occurred:
                metadata["occurredAt"] = occurred
            self.ids[key] = run(self.store.save(content, scope="profile", profile="shared", kind=kind, metadata=metadata))
        self.names = {item_id: key for key, item_id in self.ids.items()}

    def tearDown(self):
        self._tmp.cleanup()

    def recall(self, query, **kwargs):
        kwargs.setdefault("profile", "shared")
        kwargs.setdefault("top_k", 8)
        return [self.names[hit.id] for hit in run(self.store.recall(query, **kwargs))]

    def test_keyword_questions_find_their_memory(self):
        for query, expected in KEYWORD_CASES:
            with self.subTest(query=query):
                self.assertIn(expected, self.recall(query)[:3])

    def test_unrelated_queries_return_nothing(self):
        for query in EMPTY_CASES:
            with self.subTest(query=query):
                self.assertEqual(self.recall(query), [])

    def test_the_later_decision_comes_first(self):
        found = self.recall("张三用什么方案")
        self.assertEqual(found[:2], ["plan_b", "plan_a"])

    def test_person_and_layer_filters(self):
        self.assertEqual(self.recall("方案", person="张三", layer="member")[:2], ["plan_b", "plan_a"])
        self.assertNotIn("release", self.recall("发布前跑迁移", layer="member"))
        self.assertEqual(self.recall("发布前跑迁移", layer="team")[:1], ["release"])
        self.assertEqual(self.recall("李四", person="王五"), [])

    def test_top_k_limits_results(self):
        self.assertLessEqual(len(self.recall("张三", top_k=2)), 2)

    def test_exact_duplicate_lookup(self):
        self.assertEqual(self.recall("每周一上午十点开站会。", exact=True), ["meeting"])
        self.assertEqual(self.recall("每周一上午十点开会", exact=True), [])


class HybridRecallRegressionTests(RecallRegressionTests):
    """The same cases with vectors on, plus rewordings that keywords alone miss."""

    embedder = FakeEmbedder()

    def test_reworded_questions_find_their_memory(self):
        for query, expected in [("李四爱喝什么茶", "tea"), ("王五平时去哪运动", "gym")]:
            with self.subTest(query=query):
                self.assertIn(expected, self.recall(query)[:3])


if __name__ == "__main__":
    unittest.main()
