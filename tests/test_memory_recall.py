"""Keyword recall in the memory store: Chinese terms, top_k, relevance threshold, filters, migration."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.engine.capabilities.memory.search_text import (
    content_key,
    index_terms,
    normalize_content,
    query_terms,
)


def run(coro):
    return asyncio.run(coro)


class SearchTextTests(unittest.TestCase):
    def test_chinese_is_split_into_characters_and_pairs(self):
        self.assertEqual(index_terms("每周三健身"), "每 周 三 健 身 每周 周三 三健 健身")
        self.assertEqual(query_terms("周三健身"), ["周三", "三健", "健身"])
        self.assertEqual(query_terms("茶"), ["茶"])

    def test_latin_words_and_mixed_text(self):
        self.assertEqual(query_terms("Q3 销售 PPT"), ["q3", "ppt", "销售"])
        self.assertEqual(query_terms("！？"), [])

    def test_exact_key_ignores_case_spacing_and_trailing_punctuation(self):
        self.assertEqual(normalize_content("  发布前  先跑迁移。 "), "发布前 先跑迁移")
        self.assertEqual(content_key("Deploy Now."), content_key("deploy  now"))
        self.assertEqual(content_key("   "), "")


class StoreRecallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self._tmp.name) / "memory.db"
        self.store = SQLiteMemoryStore(db_path=self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def save(self, content, *, person="张三", layer="member", kind="fact", scope="profile"):
        return run(self.store.save(content, scope=scope, profile="shared", kind=kind,
                                   metadata={"person": person, "layer": layer}))

    def recall(self, query, **kwargs):
        kwargs.setdefault("profile", "shared")
        return run(self.store.recall(query, **kwargs))

    def test_chinese_question_finds_the_memory(self):
        self.save("王五每周三下午去健身房")
        self.save("李四喜欢喝绿茶")
        hits = self.recall("王五什么时候去健身")
        self.assertEqual([hit.content for hit in hits], ["王五每周三下午去健身房"])
        self.assertGreater(hits[0].score, 0)

    def test_unrelated_queries_return_nothing(self):
        self.save("王五每周三下午去健身房")
        self.assertEqual(self.recall("完全无关的查询"), [])
        self.assertEqual(self.recall("！？"), [])

    def test_a_single_common_pair_is_not_enough(self):
        self.save("李四说了什么")
        self.save("张三改用 B 方案")
        hits = self.recall("张三现在用什么方案")
        self.assertEqual([hit.content for hit in hits], ["张三改用 B 方案"])

    def test_coverage_threshold_can_be_lowered(self):
        self.save("李四说了什么")
        with mock.patch.dict(os.environ, {"LINKEE_RECALL_MIN_COVERAGE": "0"}):
            self.assertEqual(len(self.recall("张三现在用什么方案")), 1)

    def test_top_k_is_honoured_beyond_four(self):
        for i in range(16):
            self.save(f"项目 {i} 的发布决定")
        self.assertEqual(len(self.recall("项目发布", top_k=10)), 10)
        self.assertEqual(len(self.recall("项目发布", top_k=3)), 3)

    def test_top_k_up_to_one_hundred_is_honoured(self):
        for i in range(120):
            self.save(f"项目 {i} 的发布决定")
        self.assertEqual(len(self.recall("项目发布", top_k=100)), 100)
        self.assertEqual(len(self.recall("项目发布", top_k=100, person="张三", layer="member")), 100)

    def test_per_scope_caps_still_apply_when_given(self):
        for i in range(6):
            self.save(f"项目 {i} 的发布决定")
        self.assertEqual(len(self.recall("项目发布", top_k=10, per_scope={"profile": 2})), 2)

    def test_person_and_layer_filter_before_top_k(self):
        for i in range(8):
            self.save(f"项目 {i} 的发布决定", person="李四")
        self.save("项目 A 的发布决定", person="张三")
        self.save("项目 B 的发布决定", person="张三", layer="team")
        mine = self.recall("项目发布", top_k=3, person="张三", layer="member")
        self.assertEqual([hit.content for hit in mine], ["项目 A 的发布决定"])
        team = self.recall("项目发布", top_k=3, layer="team")
        self.assertEqual([hit.content for hit in team], ["项目 B 的发布决定"])

    def test_visibility_scope_runs_before_top_k(self):
        for i in range(25):
            self.save(f"项目 {i} 的发布决定", person="张三")
        for i in range(25):
            self.save(f"项目 {i} 的发布决定", person="李四")
        team = self.save("项目组的发布决定", person="王五", layer="team")
        # 李四's memories are newer. Taken first, they would leave no place for 张三's.
        mine = self.recall("项目发布", top_k=20, member_persons=["张三"], include_team=True)
        self.assertEqual(len(mine), 20)
        self.assertNotIn("李四", {hit.metadata["person"] for hit in mine})
        everything = self.recall("项目发布", top_k=60, member_persons=["张三"], include_team=True)
        self.assertEqual(len(everything), 26)
        self.assertIn(team, [hit.id for hit in everything])
        personal = self.recall("项目发布", top_k=60, member_persons=["张三"])
        self.assertEqual((len(personal), {hit.metadata["person"] for hit in personal}), (25, {"张三"}))
        self.assertEqual(self.recall("项目发布", top_k=60, member_persons=[]), [])
        only_team = self.recall("项目发布", top_k=60, member_persons=[], include_team=True)
        self.assertEqual([hit.id for hit in only_team], [team])
        both = self.recall("项目发布", top_k=120, member_persons=["张三", "李四"], include_team=True)
        self.assertEqual(len(both), 51)
        still_mine = self.recall("项目发布", top_k=60, member_persons=["张三", "李四"], person="张三", layer="member")
        self.assertEqual(len(still_mine), 25)

    def test_layer_approved_in_metadata_is_copied_to_the_column(self):
        # Approving an experience used to rewrite only the metadata.
        item_id = self.save("部署前先检查环境", person="李四", kind="experience")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "UPDATE memory_v2 SET metadata=? WHERE id=?",
                (json.dumps({"person": "李四", "layer": "team", "status": "approved"}), item_id),
            )
        reopened = SQLiteMemoryStore(db_path=self.path)
        team = run(reopened.recall("检查环境", profile="shared", layer="team"))
        self.assertEqual([hit.id for hit in team], [item_id])
        mine = run(reopened.recall("检查环境", profile="shared", member_persons=["张三"], include_team=True))
        self.assertEqual([hit.id for hit in mine], [item_id])

    def test_more_complete_matches_rank_first(self):
        self.save("发布")
        self.save("发布前先跑数据库迁移")
        hits = self.recall("发布前跑迁移")
        self.assertEqual(hits[0].content, "发布前先跑数据库迁移")
        self.assertGreaterEqual(hits[0].score, hits[-1].score)

    def test_equal_scores_put_the_newest_first(self):
        old = self.save("张三喜欢 A 方案")
        time.sleep(0.01)
        new = self.save("张三喜欢 A 方案")
        self.assertEqual([hit.id for hit in self.recall("张三喜欢 A 方案")], [new, old])

    def test_exact_lookup_matches_normalized_content_only(self):
        kept = self.save("发布前先跑迁移。", kind="decision")
        self.save("发布前先跑数据库迁移", kind="decision")
        hits = self.recall("  发布前先跑迁移 ", exact=True, kinds=["decision"], person="张三", layer="member")
        self.assertEqual([hit.id for hit in hits], [kept])
        self.assertEqual(self.recall("发布前先跑迁移", exact=True, person="李四"), [])

    def test_archived_and_deleted_memories_are_not_recalled(self):
        archived = self.save("王五每周三下午去健身房")
        deleted = self.save("王五周六游泳")
        run(self.store.forget(archived))
        run(self.store.forget(deleted, hard=True))
        self.assertEqual(self.recall("王五健身游泳"), [])
        self.assertEqual(self.recall("王五每周三下午去健身房", exact=True), [])
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("INSERT INTO memory_fts(memory_fts) VALUES ('integrity-check')")

    def test_recall_works_without_fts5(self):
        self.save("王五每周三下午去健身房")
        self.save("李四说了什么")
        self.store._fts = False
        self.assertEqual([hit.content for hit in self.recall("王五什么时候去健身")], ["王五每周三下午去健身房"])
        self.assertEqual(self.recall("完全无关的查询"), [])

    def test_recall_records_match_source_and_usage_count(self):
        saved = self.save("王五每周三下午去健身房")
        first = self.recall("王五健身")
        self.assertEqual(first[0].match_source, "keyword")
        exact = self.recall("王五每周三下午去健身房", exact=True)
        self.assertEqual(exact[0].match_source, "exact")
        loaded = run(self.store.get(saved))
        self.assertEqual(loaded.recall_count, 2)
        self.assertIsNotNone(loaded.last_recalled_at)

    def test_recall_results_carry_the_same_counters_as_get(self):
        # Each call reports the counters as they stood before its own hits were counted.
        saved = self.save("王五每周三下午去健身房")
        for earlier in range(3):
            before = run(self.store.get(saved))
            hits = self.recall("王五健身")
            self.assertEqual((hits[0].recall_count, hits[0].last_recalled_at), (before.recall_count, before.last_recalled_at))
            self.assertEqual(run(self.store.get(saved)).recall_count, earlier + 1)
        exact = self.recall("王五每周三下午去健身房", exact=True)
        self.assertEqual(exact[0].recall_count, 3)
        self.store._fts = False  # the scan without the FTS5 index returns the same columns
        hits = self.recall("王五健身")
        self.assertEqual((hits[0].recall_count, hits[0].match_source), (4, "keyword"))


class MigrationTests(unittest.TestCase):
    def test_an_old_database_is_upgraded_and_searchable(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "memory.db"
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute(
                    "CREATE TABLE memory_v2 (id TEXT PRIMARY KEY, scope TEXT NOT NULL, profile TEXT, session_id TEXT, "
                    "kind TEXT NOT NULL DEFAULT 'fact', status TEXT NOT NULL DEFAULT 'active', content TEXT NOT NULL, "
                    "metadata TEXT, embedding BLOB, created_at REAL NOT NULL, updated_at REAL NOT NULL, archived_at REAL)"
                )
                conn.execute(
                    "INSERT INTO memory_v2 VALUES ('old-1','profile','shared',NULL,'fact','active',?,?,NULL,1,1,NULL)",
                    ("王五每周三下午去健身房", json.dumps({"agent": "WorkBuddy", "person": "王五"})),
                )
                conn.execute(
                    "INSERT INTO memory_v2 VALUES ('old-2','profile','shared',NULL,'fact','active',?,?,NULL,2,2,NULL)",
                    ("团队周二发布", json.dumps({"layer": "team"})),
                )
            store = SQLiteMemoryStore(db_path=path)
            hits = run(store.recall("王五健身", profile="shared", person="王五", layer="member"))
            self.assertEqual([hit.id for hit in hits], ["old-1"])
            self.assertEqual([hit.id for hit in run(store.recall("周二发布", profile="shared", layer="team"))], ["old-2"])
            # Opening again changes nothing and keeps the index consistent.
            again = SQLiteMemoryStore(db_path=path)
            self.assertEqual(len(run(again.recall("王五健身", profile="shared"))), 1)
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("INSERT INTO memory_fts(memory_fts) VALUES ('integrity-check')")
                missing = conn.execute("SELECT count(*) FROM memory_v2 WHERE terms IS NULL").fetchone()[0]
            self.assertEqual(missing, 0)


if __name__ == "__main__":
    unittest.main()
