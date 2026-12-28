"""P2 的资料引文、成员共享、开放冲突和轨迹重复入队。"""
import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from test_device_awareness import isolated_env, make_server
from test_linkeemem import ScriptedLLM
from linkeemem.admin_data import memory_database
from linkeemem.evidence import enrich_hits, migrate_evidence, quote_locator
from linkeemem.memory_port import current_recall_scope
from linkeemem.proposals import decide_share, share
from linkeemem.settings_store import set_library_settings


class EvidenceTests(unittest.TestCase):
    def test_backfill_is_idempotent_and_preserves_raw_memories(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE memory_v2(id TEXT,metadata TEXT,created_at REAL,status TEXT)")
            meta = json.dumps({"dreamMaterialId": "doc", "sources": ["a", "a", "b"]})
            db.execute("INSERT INTO memory_v2 VALUES ('m',?,123,'active')", (meta,))
            before = db.execute("SELECT * FROM memory_v2").fetchall()
            migrate_evidence(db)
            migrate_evidence(db)
            self.assertEqual(db.execute("SELECT * FROM memory_v2").fetchall(), before)
            self.assertCountEqual(db.execute("SELECT source_kind,source_ref FROM memory_evidence").fetchall(),
                                  [("memory", "a"), ("memory", "b"), ("material", "doc")])

    def test_verified_quote_keeps_original_offsets_and_rejects_fabrication(self):
        original = "开头。为方便工作人员报账，  每个项目的月度预算统一降低至五百元。"
        quote = original[3:].replace("  ", "")
        self.assertEqual(quote_locator(original, quote), f"3:{len(original)}")
        self.assertIsNone(quote_locator(original, quote.replace("五百", "六百")))
        self.assertIsNone(quote_locator(original, "月度预算"))
        output = json.dumps({"items": [{"content": "预算降到600元", "kind": "decision", "quote": quote},
                                      {"content": "各项目预算降到五百元", "kind": "decision", "quote": quote},
                                      {"content": "预算降到六百元", "kind": "decision", "quote": quote.replace("五百", "六百")}]})
        with isolated_env() as root:
            app = make_server(root, llm=ScriptedLLM([output]))
            try:
                app.evolution.note_material(source="kb_add_text", content=original)
                self.assertEqual(app.evolution.dream_once()["materials"][0]["saved"], 1)
                with closing(sqlite3.connect(memory_database("shared"))) as db:
                    rows = db.execute("SELECT source_kind,locator,method FROM memory_evidence").fetchall()
                self.assertEqual(rows, [("material", f"3:{len(original)}", "model")])
            finally:
                app.evolution.close()

    def test_approval_is_atomic_private_evidence_is_filtered_and_withdrawn(self):
        with isolated_env() as root:
            app = make_server(root)
            try:
                set_library_settings("shared", {"team.publish": "review"})
                original = app.call_tool("memory_save", {"content": "项目负责人负责验收", "person": "alice"})["id"]
                self.assertRaises(ValueError, share, "shared", "bob", original)
                request = share("shared", "alice", original)
                self.assertEqual(share("shared", "alice", original), request)
                with closing(sqlite3.connect(memory_database("shared"))) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM memory_v2 WHERE layer='team'").fetchone()[0], 0)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    replies = list(pool.map(lambda _: decide_share("shared", request["proposal"], True), range(2)))
                self.assertEqual(replies[0]["teamId"], replies[1]["teamId"])
                team_hit = {"id": replies[0]["teamId"]}
                token = current_recall_scope.set({"member_persons": ["bob"], "include_team": True})
                try:
                    enrich_hits("shared", [team_hit], include_evidence=True)
                    self.assertEqual(team_hit["evidence"], [])
                finally:
                    current_recall_scope.reset(token)
                enrich_hits("shared", [team_hit], include_evidence=True)
                self.assertEqual([r["source_ref"] for r in team_hit["evidence"]], [original])
                app.memory.forget(original, hard=True)
                with closing(sqlite3.connect(memory_database("shared"))) as db:
                    self.assertIsNotNone(db.execute("SELECT withdrawn_at FROM memory_evidence").fetchone()[0])
            finally:
                app.evolution.close()

    def test_keyword_conflicts_for_negation_and_field_value_are_returned(self):
        cases = [("项目资料允许导出备份", "项目资料禁止导出生产账本及敏感信息", "negation"),
                 ("仓储预算500元", "仓储预算700元用于新增耗材和运输", "value")]
        with isolated_env() as root:
            app = make_server(root)
            try:
                for old, new, trigger in cases:
                    a = app.call_tool("memory_save", {"content": old})
                    b = app.call_tool("memory_save", {"content": new})
                    self.assertIn(a["id"], [c["with"] for c in b.get("conflicts", [])], (old, b))
                    hit = {"id": b["id"]}
                    enrich_hits("shared", [hit])
                    self.assertEqual(hit["conflict"]["other"], a["id"])
                    with closing(sqlite3.connect(memory_database("shared"))) as db:
                        payload = db.execute("SELECT payload FROM tidy_proposals WHERE id=?", (hit["conflict"]["id"],)).fetchone()
                    self.assertEqual(json.loads(payload[0])["trigger"], trigger)
            finally:
                app.evolution.close()

    def test_ingest_of_same_trajectory_from_two_sources_queues_one_round(self):
        from unittest.mock import patch
        with isolated_env() as root:
            app = make_server(root, llm=ScriptedLLM([]))
            try:
                args = {"session_key": "s", "agent_id": "alice", "messages": [
                    {"role": "user", "content": "整理完这批资料以后把核验情况发给我。"},
                    {"role": "assistant", "content": "已按清单逐条核验并整理成报告。"}]}
                with patch.object(app.memory, "save_user_turns", return_value=0):
                    app.evolution.ingest(**args, source="trajectory")
                    second = app.evolution.ingest(**args)
                self.assertTrue(second["duplicate"])
                self.assertEqual(second["rounds"], 1)
            finally:
                app.evolution.close()

    def test_checkpoint_replaces_only_the_same_owner_and_project(self):
        from linkeemem.handoff import checkpoint, latest
        with isolated_env():
            old = checkpoint("shared", "alice", "conversation", "已完成清单校对", project="north")["id"]
            checkpoint("shared", "bob", "conversation", "另一人的内容", project="north")
            saved = checkpoint("shared", "alice", "conversation", "等下一版报告",
                               [{"kind": "task", "text": "补附录"}], project="north")
            self.assertEqual(saved["replaced"], old)
            self.assertEqual(latest("shared", "alice", "conversation", "north")[0]["id"], saved["id"])
            self.assertEqual(latest("shared", "alice", "conversation", "south"), [])
            self.assertEqual(latest("shared", "bob", "conversation", "north")[0]["content"], "另一人的内容")
            with closing(sqlite3.connect(memory_database("shared"))) as db:
                self.assertEqual(db.execute("SELECT status FROM records WHERE id=?", (old,)).fetchone()[0], "archived")
                self.assertEqual(db.execute("SELECT count(*) FROM memory_v2").fetchone()[0], 0)
