"""核心后台整理、冲突单、保留期、离职、按主题删除和共享审批。所有库都在临时目录中。"""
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


class FakeProvider:
    name = "fake"
    model = "v1"

    def __init__(self, vectors: dict[str, list[float]] | None = None):
        self.vectors = vectors or {}

    @property
    def dimension(self) -> int:
        return 2

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self.vectors.get(text, [0.0, 1.0]) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return [0.0, 1.0]


def _record(content: str, timestamp: str = "2026-12-16T08:00:00+00:00") -> dict:
    return {"type": "conversation", "timestamp": timestamp,
            "data": {"role": "user", "content": content}}


class CoreLifecycleTests(unittest.TestCase):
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

    def test_tidy_merges_exact_member_duplicates_and_moves_evidence(self) -> None:
        self.core.ingest([_record("周报使用 Word")], person="甲", project="望舒")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        first = MemoryDraft("周报使用 Word", kind="preference", person="甲", project="望舒", evidence=(segment,))
        a, _ = self.core.remember(first, deduplicate=False)
        b, _ = self.core.remember(MemoryDraft("周报使用 Word", kind="preference", person="甲", project="望舒"),
                                  deduplicate=False)
        result = self.core.tidy_run(now=time.time())
        self.assertEqual(result["counts"].get("duplicate"), 1)
        self.assertEqual(result["autoApplied"], 1)
        kept, archived = self.core.get(a), self.core.get(b)
        self.assertEqual((kept.status, archived.status), ("active", "archived"))
        self.assertEqual(archived.metadata.get("archivedBy"), "tidy")
        self.assertEqual(self.core.evidence(kept.id), [segment])
        self.assertEqual(self.core.evidence(archived.id), [])
        self.assertTrue(self.core.tidy_status()["lastRunAt"])

    def test_near_duplicate_uses_vectors_and_auto_merges_member_only(self) -> None:
        provider = FakeProvider({"周报使用 Word": [1.0, 0.0], "周报使用Word": [1.0, 0.0]})
        a = self.core.remember_detailed(
            MemoryDraft("周报使用 Word", kind="preference", person="甲", project="望舒",
                        occurred_at="2026-12-16"), provider=provider)[0]
        b = self.core.remember_detailed(
            MemoryDraft("周报使用Word", kind="preference", person="甲", project="望舒",
                        occurred_at="2026-12-16"), provider=provider)[0]
        self.core.tidy_run(now=time.time())
        statuses = {self.core.get(a).status, self.core.get(b).status}
        self.assertEqual(statuses, {"active", "archived"})
        # 团队层不自动合并，只开单。
        c = self.core.remember_detailed(
            MemoryDraft("团队周报使用 Word", kind="preference", layer="team", person="team", project="望舒",
                        occurred_at="2026-12-16"), provider=provider)[0]
        d = self.core.remember_detailed(
            MemoryDraft("团队周报使用Word", kind="preference", layer="team", person="team", project="望舒",
                        occurred_at="2026-12-16"), provider=provider)[0]
        self.core.tidy_run(now=time.time())
        self.assertEqual((self.core.get(c).status, self.core.get(d).status), ("active", "active"))
        proposals = self.core.tidy_list(kind="near_duplicate")["items"]
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["layer"], "team")

    def test_conflict_on_write_pick_notice_and_undo(self) -> None:
        a, _ = self.core.remember(MemoryDraft("报销上限为 500 元", kind="fact", subject="报销上限", person="甲",
                                              project="望舒", occurred_at="2026-12-16"))
        b, _ = self.core.remember(MemoryDraft("报销上限为 800 元", kind="fact", subject="报销上限", person="甲",
                                              project="望舒", occurred_at="2026-12-16"))
        opened = self.core.detect_conflicts(b)
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["with"], a)
        self.assertTrue(self.core.get(a).conflict_group)
        self.assertEqual(self.core.get(a).conflict_group, self.core.get(b).conflict_group)
        pid = opened[0]["id"]
        result = self.core.tidy_decide(pid, "pick", actor="甲", person="甲", winner=a)
        self.assertEqual(result["status"], "applied")
        self.assertEqual((self.core.get(a).status, self.core.get(b).status), ("active", "archived"))
        self.assertEqual(self.core.get(b).metadata.get("supersededBy"), a)
        self.assertEqual(self.core.get(a).conflict_group, "")
        notices = self.core.tidy_notices("甲")
        self.assertEqual(len(notices), 1)
        self.assertEqual(self.core.tidy_notices("甲"), [])
        undo = self.core.tidy_decide(pid, "undo", actor="甲", person="甲")
        self.assertEqual(undo["status"], "undone")
        self.assertEqual((self.core.get(a).status, self.core.get(b).status), ("active", "active"))
        reopened = self.core.tidy_list(kind="conflict", status="open")["items"]
        self.assertEqual(len(reopened), 1)
        self.assertEqual(self.core.get(a).conflict_group, reopened[0]["id"])

    def test_conflict_merge_creates_agent_memory_with_evidence(self) -> None:
        self.core.ingest([_record("报销上限是 500 元")], person="甲", project="望舒")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        a, _ = self.core.remember(MemoryDraft("报销上限为 500 元", kind="fact", subject="报销上限", person="甲",
                                              project="望舒", occurred_at="2026-12-16", evidence=(segment,)))
        b, _ = self.core.remember(MemoryDraft("报销上限为 800 元", kind="fact", subject="报销上限", person="甲",
                                              project="望舒", occurred_at="2026-12-16"))
        pid = self.core.detect_conflicts(b)[0]["id"]
        merged = self.core.tidy_decide(pid, "merge", actor="甲", person="甲", content="报销上限为 800 元")
        new_id = merged["id"]
        item = self.core.get(new_id)
        self.assertEqual((item.status, item.origin, item.text), ("active", "agent", "报销上限为 800 元"))
        self.assertEqual(item.metadata["mergedFrom"], sorted([a, b]))
        self.assertEqual(self.core.evidence(new_id), [segment])
        self.assertEqual((self.core.get(a).status, self.core.get(b).status), ("archived", "archived"))

    def test_review_proposal_for_old_team_rule_and_keep(self) -> None:
        mid, _ = self.core.remember(MemoryDraft("报销要主管签字", kind="workflow", layer="team", person="team",
                                                project="望舒"))
        self.core.tidy_run(now=time.time() + 181 * 86400)
        proposals = self.core.tidy_list(kind="review")["items"]
        self.assertEqual([p["targets"] for p in proposals], [[mid]])
        self.assertEqual(self.core.get(mid).metadata.get("review_state"), "needs_review")
        self.core.tidy_decide(proposals[0]["id"], "keep", actor="admin")
        self.assertNotIn("review_state", self.core.get(mid).metadata)
        self.assertEqual(self.core.get(mid).status, "active")

    def test_retention_archives_expired_segment_and_purges_after_30_days(self) -> None:
        self.core.ingest([_record("临时对话")], person="甲", project="望舒",
                         retention={"retention.conversation_days": 1})
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        mid, _ = self.core.remember(MemoryDraft("临时对话的结论", person="甲", project="望舒", evidence=(segment,)))
        now = time.time() + 2 * 86400
        result = self.core.tidy_run(now=now)
        self.assertGreaterEqual(result["counts"].get("expired", 0), 1)
        row = self.sql("SELECT status, archived_by FROM segments WHERE id=?", (segment,))[0]
        self.assertEqual((row["status"], row["archived_by"]), ("archived", "retention"))
        self.assertTrue(self.core.get(mid).metadata.get("no_evidence"))  # 直接写的记忆保留，等复核
        reviews = self.core.tidy_list(kind="review")["items"]
        self.assertTrue(any(p["targets"] == [mid] for p in reviews))
        self.core.sweep(now=now + 31 * 86400)
        self.assertEqual(self.sql("SELECT id FROM segments WHERE id=?", (segment,)), [])

    def test_withdraw_source_and_model_memory_archived(self) -> None:
        self.core.ingest([_record("系统里的一条记录")], person="甲", project="望舒")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        source = self.sql("SELECT source_id FROM segments WHERE id=?", (segment,))[0]["source_id"]
        mid, _ = self.core.remember(MemoryDraft("提炼结论", person="甲", project="望舒", evidence=(segment,)))
        self.sql("UPDATE memories SET origin='model', source_tier='model' WHERE id=?", (mid,))
        result = self.core.withdraw_source(source)
        self.assertEqual((result["withdrawn"], result["archived"]), (1, 1))
        self.assertEqual(self.core.get(mid).status, "archived")
        self.assertEqual(self.core.get(mid).metadata.get("archivedBy"), "source_withdrawn")

    def test_depart_export_transfer_and_purge(self) -> None:
        self.core.ingest([_record("甲负责的项目笔记")], person="甲", project="望舒")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        member, _ = self.core.remember(MemoryDraft("甲的偏好", kind="preference", person="甲", project="望舒",
                                                   evidence=(segment,)))
        team, _ = self.core.remember(MemoryDraft("团队事实", kind="fact", layer="team", person="team",
                                                 project="望舒", evidence=()))
        self.sql("INSERT INTO evidence(memory_id, segment_id, method, created_at) VALUES (?, ?, 'agent', '')",
                 (team, segment))
        departed = self.core.depart("甲")
        self.assertEqual(departed["person"], "甲")
        self.assertGreaterEqual(departed["archived"], 2)
        self.assertEqual(self.core.get(member).status, "archived")
        self.assertIn("甲", self.core.get(team).metadata["departedSources"])
        exported = self.core.export_departure("甲")
        types = [json.loads(line)["type"] for line in exported.splitlines()]
        self.assertEqual(sorted(types), ["memory", "record"])
        moved = self.core.transfer_departure("甲", "乙")
        self.assertEqual(moved["transferred"], 2)
        self.assertEqual(self.core.get(member).person, "乙")
        self.assertEqual(self.core.get(member).status, "active")
        self.assertEqual(self.core.get(member).metadata.get("transferredFrom"), "甲")
        with self.assertRaises(ValueError):
            self.core.export_departure("甲")
        extra, _ = self.core.remember(MemoryDraft("甲的新笔记", person="甲", project="望舒"))
        self.core.depart("甲")
        purged = self.core.purge_departure("甲")
        self.assertEqual(purged["purged"], 1)
        self.assertIsNone(self.core.get(extra))

    def test_forget_topic_preview_and_confirm(self) -> None:
        self.core.ingest([_record("报销流程需要发票")], person="甲", project="望舒")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        mid, _ = self.core.remember(MemoryDraft("报销需要发票", person="甲", project="望舒", evidence=(segment,)))
        other, _ = self.core.remember(MemoryDraft("周报用 Markdown", kind="preference", person="甲", project="望舒"))
        preview = self.core.forget_topic("甲", "报销")
        ids = [item["id"] for item in preview["items"]]
        self.assertIn(mid, ids)
        self.assertIn(segment, ids)
        self.assertNotIn(other, ids)
        with self.assertRaises(ValueError):
            self.core.forget_topic("甲", "报销", dry_run=False, confirm_token="bad", ids=[mid])
        done = self.core.forget_topic("甲", "报销", dry_run=False, confirm_token=preview["confirm_token"], ids=[mid])
        self.assertEqual(done["archived"], 1)
        self.assertEqual(self.core.get(mid).status, "archived")
        self.assertEqual(self.core.get(mid).metadata.get("archivedBy"), "topic_forget")

    def test_share_requires_approval_then_publishes_team_copy(self) -> None:
        self.core.ingest([_record("周报用 Word")], person="甲", project="望舒")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        mid, _ = self.core.remember(MemoryDraft("周报用 Word", kind="preference", person="甲", project="望舒",
                                                evidence=(segment,)))
        pending = self.core.share("甲", mid, "分享给团队", options={"share.require_approval": True})
        self.assertEqual(pending["status"], "pending")
        listed = self.core.shares()
        self.assertEqual([s["id"] for s in listed], [pending["proposal"]])
        done = self.core.decide_share(pending["proposal"], True, "admin")
        self.assertEqual(done["status"], "shared")
        team = self.core.get(done["teamId"])
        self.assertEqual((team.layer, team.person, team.metadata["source"]), ("team", "team", "share"))
        copied = self.core.evidence(done["teamId"])
        self.assertEqual(len(copied), 1)
        self.assertNotEqual(copied[0], segment)
        self.assertEqual(self.core.segment(copied[0])["text"], self.core.segment(segment)["text"])
        self.assertEqual(self.core.get(mid).metadata.get("shareStatus"), "approved")

    def test_archive_restore_memory_and_guard_departure(self) -> None:
        mid, _ = self.core.remember(MemoryDraft("可恢复", person="甲", project="望舒"))
        self.assertTrue(self.core.archive_memory(mid))
        self.assertEqual(self.core.get(mid).status, "archived")
        self.assertTrue(self.core.restore_memory(mid))
        self.assertEqual(self.core.get(mid).status, "active")
        self.core.depart("甲")
        self.assertFalse(self.core.restore_memory(mid))


if __name__ == "__main__":
    unittest.main()
