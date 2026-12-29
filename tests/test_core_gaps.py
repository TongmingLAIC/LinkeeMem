"""核心模式的 fold 建议、事件卡、召回计数和管理页面适配。全部使用临时库和假模型。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from linkeemem.core import Core, MemoryDraft  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "legacy_v0" / "data" / "memory" / "storage" / "shared"


def record(text: str, n: int = 1, **extra) -> dict:
    return {"type": "conversation", "id": f"c-{n}", "timestamp": f"2026-12-16T08:0{n}:00+00:00",
            "data": {"role": "user", "content": text}, **extra}


def sms(n: int, text: str, key: str = "JD7701") -> dict:
    return {"type": "sms", "id": f"s-{n}", "timestamp": 1700000000000 + n * 1000,
            "data": {"sender": "shop", "text": text},
            "anchors": [{"kind": "order_id", "value": key, "quality": 0.9}]}


class FakeLLM:
    configured = True

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)

    def complete_schema(self, prompt, schema, max_tokens=3000):
        return self.replies.pop(0)


class CoreGapTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.path = self.root / "storage" / "alpha" / "core.db"
        self.core = Core(self.path)

    def sql(self, query: str, args=()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, args).fetchall()
            db.commit()
            return rows

    # ---- 召回计数 ----

    def test_recall_counts_increment_and_show_in_hits_and_review(self) -> None:
        self.core.ingest([record("周报使用 Word", 1)], person="甲", project="望舒", session_key="s1")
        mid, _ = self.core.remember(MemoryDraft("周报使用 Word", kind="preference", person="甲", project="望舒"),
                                    deduplicate=False)
        filters = {"include_team": True, "member_persons": ["甲"]}
        page = self.core.recall("周报", filters, 4000, top_k=5)
        hit = next(m for m in page["memories"] if m["id"] == mid)
        self.assertEqual((hit["recallCount"], hit["lastRecalledAt"]), (0, ""))
        self.assertEqual(self.core.note_recalled([mid], now=1000), 1)
        self.assertEqual(self.core.note_recalled([mid], now=2000), 1)
        hit = next(m for m in self.core.recall("周报", filters, 4000, top_k=5)["memories"] if m["id"] == mid)
        self.assertEqual(hit["recallCount"], 2)
        self.assertEqual(hit["lastRecalledAt"], "1970-01-01T00:33:20+00:00")
        # 归档后不再计数。
        self.core.archive_memory(mid, "manual")
        self.assertEqual(self.core.note_recalled([mid]), 0)

    def test_review_rule_uses_last_recalled_at_before_recorded_at(self) -> None:
        old = "2020-01-01T00:00:00+00:00"
        mid, _ = self.core.remember(MemoryDraft("团队周报模板用 Word", kind="workflow", layer="team", person="team",
                                                project="望舒", occurred_at=old), deduplicate=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE memories SET recorded_at=? WHERE id=?", (old, mid))
        # 很久以前写入但最近被召回：不再进待复核。
        now = time.time()
        self.core.note_recalled([mid], now=now - 10)
        result = self.core.tidy_run(now=now)
        self.assertNotIn("review", result["counts"])
        # 超过 180 天没有召回和证据时才提出。
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE memories SET last_recalled_at='' WHERE id=?", (mid,))
        result = self.core.tidy_run(now=now)
        self.assertEqual(result["counts"].get("review"), 1)

    # ---- 分批整理 ----

    def test_tidy_run_scans_in_short_batches_and_resumes_across_transactions(self) -> None:
        from linkeemem.core import api as core_api
        from linkeemem.core import consolidate

        now = time.time()
        stamp = "2026-12-16T08:00:00+00:00"
        drafts = [MemoryDraft(f"条目{i}的独立说明", kind="fact", person="甲", project="望舒", occurred_at=stamp)
                  for i in range(core_api.TIDY_BATCH + 25)]
        self.core.remember_many(drafts)
        for _ in range(2):
            self.core.remember(MemoryDraft("跨批重复的说明", kind="fact", person="甲", project="望舒",
                                           occurred_at="2026-12-16T09:00:00+00:00"), deduplicate=False)
        # 第一批只扫 TIDY_BATCH 行，事务提交时游标已落库。
        with self.core.write() as db:
            first = consolidate.run(db, now=now, limit=core_api.TIDY_BATCH, finish=False)
        self.assertFalse(first["done"])
        self.assertGreater(first["cursor"], 0)
        self.assertEqual(self.sql("SELECT value FROM schema_meta WHERE key='tidy_cursor'")[0]["value"], str(first["cursor"]))
        # 批与批之间另起写事务不等前一批：说明写锁已释放。
        self.core.remember(MemoryDraft("批间新增", kind="fact", person="乙", project="望舒"), deduplicate=False)
        # 整轮 tidy_run 续完剩余批次，跨批的重复仍被自动合并，最后游标回到起点。
        result = self.core.tidy_run(now=now)
        self.assertEqual(result["counts"].get("duplicate"), 1)
        self.assertGreaterEqual(result["autoApplied"], 1)
        self.assertEqual(self.sql("SELECT value FROM schema_meta WHERE key='tidy_cursor'")[0]["value"], "0")
        # 再跑一轮不会重复开单或重复合并。
        again = self.core.tidy_run(now=now)
        self.assertEqual(again["counts"].get("duplicate"), None)

    # ---- fold 建议 ----

    def test_fold_suggests_segment_of_session_with_distilled_memory_and_undo(self) -> None:
        self.core.ingest([record("以后周报都用 Word 写", 1)], person="甲", project="望舒", session_key="s1")
        segment = self.sql("SELECT id FROM segments")[0]["id"]
        # 同会话的流程记忆（不是证据引用）触发折叠建议。
        self.core.remember(MemoryDraft("周报使用 Word", kind="preference", person="甲", project="望舒",
                                       session_id="s1"), deduplicate=False)
        result = self.core.tidy_run(now=time.time())
        self.assertEqual(result["counts"].get("fold"), 1)
        proposal = self.core.tidy_list(kind="fold")["items"][0]
        self.assertEqual(proposal["targets"], [segment])
        detail = self.core.tidy_detail(proposal["id"])
        self.assertEqual(detail["items"][0]["content"], "以后周报都用 Word 写")
        applied = self.core.tidy_decide(proposal["id"], "apply", actor="甲", person="甲")
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(self.core.segment(segment)["status"], "archived")
        undone = self.core.tidy_decide(proposal["id"], "undo", actor="甲", person="甲")
        self.assertEqual(undone["status"], "undone")
        self.assertEqual(self.core.segment(segment)["status"], "active")
        # 已处理过的建议不能再次应用，整理也不会重复提出。
        self.assertEqual(self.core.tidy_run(now=time.time())["counts"].get("fold"), None)

    def test_fold_skips_cited_segments_and_auto_applies_when_enabled(self) -> None:
        self.core.ingest([record("周报使用 Word", 1), record("周报周五提交", 2)], person="甲", project="望舒",
                         session_key="s1")
        cited, other = (r["id"] for r in self.sql("SELECT id FROM segments ORDER BY rowid"))
        self.core.remember(MemoryDraft("周报使用 Word", kind="preference", person="甲", project="望舒",
                                       session_id="s1", evidence=(cited,)), deduplicate=False)
        result = self.core.tidy_run(now=time.time())
        targets = [p["targets"][0] for p in self.core.tidy_list(kind="fold")["items"]]
        self.assertEqual(targets, [other])
        # 设了 tidy.auto_fold 才自动归档。
        self.core.tidy_decide(self.core.tidy_list(kind="fold")["items"][0]["id"], "dismiss", actor="system")
        self.core.ingest([record("周报使用 Word 写法二", 3)], person="乙", project="望舒", session_key="s2")
        segment = self.sql("SELECT s.id FROM segments s JOIN sources src ON src.id=s.source_id "
                           "WHERE src.person='乙'")[0]["id"]
        self.core.remember(MemoryDraft("周报使用 Word", kind="skill", person="乙", project="望舒",
                                       session_id="s2"), deduplicate=False)
        result = self.core.tidy_run(now=time.time(), options={"tidy.auto_fold": True})
        self.assertEqual(result["counts"].get("fold"), 1)
        self.assertEqual(result["autoApplied"], 1)
        self.assertEqual(self.core.segment(segment)["status"], "archived")

    def test_fold_needs_same_session_preference_or_procedure(self) -> None:
        self.core.ingest([record("随便聊聊", 1)], person="甲", project="望舒", session_key="s1")
        self.core.remember(MemoryDraft("这是一条事实", kind="fact", person="甲", project="望舒",
                                       session_id="s1"), deduplicate=False)
        self.assertEqual(self.core.tidy_run(now=time.time())["counts"].get("fold"), None)
        self.core.remember(MemoryDraft("别的会话的偏好", kind="preference", person="甲", project="望舒",
                                       session_id="other"), deduplicate=False)
        self.assertEqual(self.core.tidy_run(now=time.time())["counts"].get("fold"), None)

    # ---- 事件卡 ----

    def test_event_card_generation_read_and_stale_members(self) -> None:
        from linkeemem.event_cards import run_core

        self.core.ingest([sms(1, "订单 JD7701 支付 268 元，第1次通知"), sms(2, "订单 JD7701 支付 268 元，第2次通知")],
                         person="甲", project="望舒")
        filters = {"include_team": True, "member_persons": ["甲"]}
        before = self.core.event_read(filters, key="JD7701")["events"][0]
        self.assertNotIn("card", before)
        good = json.dumps({"cards": [{"event": "e1", "title": "到账回执", "summary": "订单JD7701支付268元",
                                      "evidence": ["r1"]}]}, ensure_ascii=False)
        bad = json.dumps({"cards": [{"event": "e1", "title": "到账回执", "summary": "订单JD7701支付999元",
                                     "evidence": ["r1"]}]}, ensure_ascii=False)
        # 数字对不上原文的卡被拒绝，不保存。
        self.assertEqual(run_core(self.core, FakeLLM([bad]))[0]["status"], "rejected")
        self.assertNotIn("card", self.core.event_read(filters, key="JD7701")["events"][0])
        # 未配置模型时不生成。
        silent = FakeLLM([])
        silent.configured = False
        self.assertEqual(run_core(self.core, silent), [])
        self.assertEqual(run_core(self.core, FakeLLM([good]))[0]["status"], "done")
        event = self.core.event_read(filters, key="JD7701")["events"][0]
        self.assertEqual(event["card"]["title"], "到账回执")
        self.assertEqual(event["card"]["summary"], "订单JD7701支付268元")
        card = self.core.get(event["card"]["id"])
        self.assertEqual((card.kind, card.public_kind, card.origin), ("episode", "episode", "model"))
        self.assertEqual(self.core.evidence(card.id), [before["members"][0]["id"]])
        # 成员变化后旧卡不再返回，并重新进入待生成列表。
        self.core.ingest([sms(3, "订单 JD7701 支付 268 元，第3次通知")], person="甲", project="望舒")
        changed = self.core.event_read(filters, key="JD7701")["events"][0]
        self.assertNotIn("card", changed)
        self.assertEqual(len(self.core.event_card_targets()), 1)
        # 生成时成员已经变化：保存被拒绝。
        self.assertEqual(self.core.save_event_card(before["id"], {"title": "到账回执", "summary": "支付268元"},
                                                   [before["members"][0]["id"]], member_ids=[m["id"] for m in before["members"]]), "")

    def test_event_card_request_for_host_model(self) -> None:
        from linkeemem.core import events as core_events

        self.core.ingest([sms(1, "订单 JD7701 支付 268 元，第1次通知"), sms(2, "订单 JD7701 支付 268 元，第2次通知")],
                         person="甲", project="望舒")
        event = self.core.event_read({"include_team": True, "member_persons": ["甲"]}, key="JD7701")["events"][0]
        request = core_events.card_request(event["members"])
        self.assertTrue(request["needsModel"])
        self.assertEqual(request["evidenceIds"], {f"r{i}": m["id"] for i, m in enumerate(event["members"], 1)})
        self.assertIn("e1", request["schema"]["properties"]["cards"]["items"]["properties"]["event"]["enum"])
        self.assertEqual(core_events.card_request([]), {})

    # ---- 管理页面适配 ----

    def test_admin_data_and_views_read_and_write_core_library(self) -> None:
        from linkeemem import admin_core, admin_data, admin_views
        from linkeemem.core import docs

        self.enterContext(patch.dict(os.environ, {"LINKEE_DATA_ROOT": str(self.root)}))
        self.core.ingest([record("周报使用 Word", 1)], person="甲", project="望舒", session_key="s1")
        mid, _ = self.core.remember(MemoryDraft("周报使用 Word", kind="preference", person="甲", project="望舒"),
                                    deduplicate=False)
        self.assertTrue(admin_core.is_core("alpha"))
        self.core.note_recalled([mid], now=1000)
        listed = admin_data.list_memories("alpha")
        self.assertEqual([(item["id"], item["kind"], item["recallCount"]) for item in listed],
                         [(mid, "preference", 1)])
        self.assertEqual(admin_data.list_memories("alpha", kind="preference")[0]["id"], mid)
        self.assertEqual(admin_data.list_memories("alpha", kind="workflow"), [])
        self.assertEqual(admin_data.list_memories("alpha", query="不存在"), [])
        detail = admin_data.get_memory("alpha", mid)
        self.assertEqual((detail["content"], detail["recallCount"], detail["project"]),
                         ("周报使用 Word", 1, "望舒"))
        self.assertEqual(admin_data.update_memory("alpha", mid, "周报使用 Word 或 Markdown")["content"],
                         "周报使用 Word 或 Markdown")
        self.assertTrue(admin_data.pin_memory("alpha", mid, True)["pinned"])
        self.assertTrue(admin_data.get_memory("alpha", mid)["pinned"])
        self.assertEqual(admin_data.set_memory_status("alpha", mid, "archived")["recordStatus"], "archived")
        self.assertEqual(admin_data.list_memories("alpha", state="archived")[0]["id"], mid)
        self.assertEqual(admin_data.set_memory_status("alpha", mid, "active")["recordStatus"], "active")
        self.assertTrue(admin_data.delete_memory("alpha", mid)["deleted"])
        self.assertRaises(ValueError, admin_data.get_memory, "alpha", mid)

        # 文档、数据表、图谱和总览从 core.db 读。
        docs.add_text(self.core, "报销需要在每月五号前提交。", "报销制度.md", person="team", layer="team")
        docs.import_records(self.core, "tbl_报销", [{"姓名": "张三", "金额": 500}], person="team", layer="team")
        docs.upsert_triples(self.core, [{"subject": "周报", "relation": "使用", "object": "Word"}],
                            person="team", layer="team")

        class Store:
            def list_shortcuts(self, agent, limit):
                return []

        class Server:
            profile = "alpha"
            evolution = type("Evolution", (), {"store": Store()})()

        overview = admin_views.read(Server(), "/admin/overview", "alpha", None, True)
        self.assertGreaterEqual(overview["memories"]["total"], 1)
        self.assertEqual(overview["counts"]["kbDocuments"], 1)
        self.assertEqual(overview["counts"]["tables"], 1)
        self.assertEqual(overview["counts"]["graphNodes"], 2)
        kb = admin_views.read(Server(), "/admin/kb", "alpha", None, True)
        self.assertEqual((kb["documentCount"], kb["chunks"], kb["indexStatus"]), (1, 1, "ready"))
        db = admin_views.read(Server(), "/admin/db", "alpha", None, True)
        self.assertEqual([t["name"] for t in db["tables"]], ["tbl_报销"])
        graph = admin_views.read(Server(), "/admin/graph", "alpha", {"q": ["周"]}, True)
        self.assertEqual(graph["entities"][0]["id"], "周报")
        self.assertEqual(graph["relations"], {"使用": 1})
        around = admin_views.read(Server(), "/admin/graph", "alpha", {"entity": ["周报"]}, True)
        self.assertEqual(around["around"]["center"]["label"], "周报")
        full = admin_views.read(Server(), "/admin/graph", "alpha", {"full": ["1"]}, True)
        self.assertEqual(full["graph"]["nodes"][0]["id"] in {"周报", "Word"}, True)

    def test_migrate_core_copies_recall_count(self) -> None:
        import migrate_core

        folder = self.root / "shared"
        shutil.copytree(FIXTURE, folder)
        for sidecar in folder.glob("memory.db-*"):
            sidecar.unlink()
        legacy = folder / "memory.db"
        with closing(sqlite3.connect(legacy)) as db, db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(memory_v2)")}
            if "recall_count" not in columns:
                db.execute("ALTER TABLE memory_v2 ADD COLUMN recall_count INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE memory_v2 ADD COLUMN last_recalled_at REAL")
            target = db.execute("SELECT id FROM memory_v2 WHERE status='active' ORDER BY id LIMIT 1").fetchone()[0]
            db.execute("UPDATE memory_v2 SET recall_count=3, last_recalled_at=1000 WHERE id=?", (target,))
        report = migrate_core.migrate_library(folder)
        self.assertTrue(report["ok"], report)
        with closing(sqlite3.connect(folder / "core.db")) as db:
            row = db.execute("SELECT recall_count, last_recalled_at FROM memories WHERE id=?", (target,)).fetchone()
        self.assertEqual(row[0], 3)
        self.assertTrue(row[1].startswith("1970-01-01T00:16:40"))


if __name__ == "__main__":
    unittest.main()
