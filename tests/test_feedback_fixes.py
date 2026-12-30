"""对外反馈的四条问题回归：跨时间冲突单、按主题遗忘匹配、来源登记清理、时间过滤与关键词覆盖率。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, MemoryDraft


class FeedbackFixTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "虚构团队" / "core.db"
        self.core = Core(self.path)

    def sql(self, query: str, args=()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, args).fetchall()
            db.commit()
            return rows

    def test_contradiction_said_at_different_times_opens_conflict_ticket(self) -> None:
        first, _ = self.core.remember(MemoryDraft(
            "报销上限是 500 元", kind="fact", person="甲", project="望舒",
            subject="报销上限", occurred_at="2026-01-05"))
        second, _ = self.core.remember(MemoryDraft(
            "报销上限是 800 元", kind="fact", person="甲", project="望舒",
            subject="报销上限", occurred_at="2026-06-05"))
        opened = self.core.detect_conflicts(second)
        self.assertTrue(opened, "不同时间的矛盾说法也应开冲突单")
        self.assertEqual(self.core.get(first).status, "active")
        tickets = self.core.tidy_list(kind="conflict")["items"]
        self.assertTrue(any(second in t["targets"] and first in t["targets"] for t in tickets))

    def test_forget_topic_matches_long_sentence_and_source_session_name(self) -> None:
        self.core.ingest([
            {"type": "conversation", "timestamp": "2026-12-16T08:00:00+00:00",
             "data": {"role": "user", "content": "报销要附发票"}},
            {"type": "conversation", "timestamp": "2026-12-16T08:01:00+00:00",
             "data": {"role": "assistant", "content": "好的，报销单记得盖章"}},
        ], person="甲", project="望舒")
        # 换一个来源，会话键里带来访者名字，正文里没有这个名字。
        self.core.ingest([
            {"type": "conversation", "timestamp": "2026-12-17T08:00:00+00:00",
             "data": {"role": "user", "content": "下周见"}},
        ], person="甲", project="望舒", session_key="来访张三")
        preview = self.core.forget_topic("甲", "张三")
        ids = {item["id"] for item in preview["items"]}
        texts = [item["text"] for item in preview["items"]]
        self.assertTrue(any("下周见" in t for t in texts), "会话键里带名字的来源应被匹配")
        self.assertGreaterEqual(len(ids), 1)

    def test_forget_topic_long_query_matches_single_keyword_segment(self) -> None:
        self.core.ingest([
            {"type": "conversation", "timestamp": "2026-12-16T08:00:00+00:00",
             "data": {"role": "assistant", "content": "报销单需要盖章"}},
        ], person="甲", project="望舒", session_key="理赔会话")
        preview = self.core.forget_topic("甲", "张三的报销单怎么填")
        texts = [item["text"] for item in preview["items"]]
        self.assertTrue(any("报销单需要盖章" in t for t in texts))

    def test_purge_removes_sources_that_have_no_segments_left(self) -> None:
        self.core.ingest([
            {"type": "conversation", "timestamp": "2026-12-16T08:00:00+00:00",
             "data": {"role": "user", "content": "系统里的一条记录"}},
        ], person="甲", project="望舒", session_key="会话含来访者李四")
        source = self.sql("SELECT id FROM sources")[0]["id"]
        result = self.core.withdraw_source(source, hard=True)
        self.assertEqual(result["withdrawn"], 1)
        self.assertEqual(self.sql("SELECT id FROM sources WHERE id=?", (source,)), [])

    def test_sweep_purge_also_drops_source_registration(self) -> None:
        now = 100.0
        self.core.ingest([
            {"type": "conversation", "timestamp": "2026-12-16T08:00:00+00:00",
             "data": {"role": "user", "content": "保留期到期的记录"}},
        ], person="甲", project="望舒", session_key="会话含来访者王五")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        source = self.sql("SELECT source_id FROM segments WHERE id=?", (segment,))[0]["source_id"]
        with self.core.write() as db:
            from linkeemem.core.lifecycle import archive_segment
            archive_segment(db, segment, "retention", now)
        self.core.sweep(now=now + 31 * 86400)
        self.assertEqual(self.sql("SELECT id FROM segments WHERE id=?", (segment,)), [])
        self.assertEqual(self.sql("SELECT id FROM sources WHERE id=?", (source,)), [])

    def test_time_window_keeps_long_lived_facts_but_filters_time_bound_ones(self) -> None:
        self.core.remember(MemoryDraft("报销需要发票，周报用 Word", kind="preference", person="甲",
                                       project="望舒", occurred_at="2025-01-01"))
        self.core.remember(MemoryDraft("这季度报销用电子发票", kind="decision", person="甲",
                                       project="望舒", occurred_at="2025-01-01"))
        window = ("2026-06-01T00:00:00+00:00", "2026-06-07T00:00:00+00:00")
        page = self.core.recall("报销", {"between": window, "include": ["memory"], "projects": ["望舒"]})
        texts = [hit["content"] for hit in page["memories"]]
        self.assertTrue(any("报销需要发票" in t for t in texts), "长期有效的偏好不应被时间窗筛掉")
        self.assertFalse(any("电子发票" in t for t in texts), "有时效的决定仍按发生时间过滤")

    def test_single_keyword_in_long_sentence_is_not_diluted_below_threshold(self) -> None:
        self.core.remember(MemoryDraft("报销单需要附发票", kind="fact", person="甲", project="望舒"))
        page = self.core.recall("张三的报销单怎么填", {"include": ["memory"], "projects": ["望舒"]})
        self.assertTrue(any("报销单需要附发票" in hit["content"] for hit in page["memories"]))


if __name__ == "__main__":
    unittest.main()
