"""从产品入口验证 C1 的来源、片段、证据和可见范围。"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_core_compat import application
from linkeemem.core import Core
from linkeemem.core.store import Store


def note(text: str) -> dict:
    return {"type": "note", "timestamp": "2026-04-20T08:00:00+08:00", "data": {"text": text}}


class CoreIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "memory/storage/shared/core.db"
        self.app = self.enterContext(application(self.root, "core"))

    def call(self, tool: str, **args) -> dict:
        return self.app.call_tool(tool, args)

    def item(self, mid: str) -> dict:
        return self.call("memory_get", id=mid)["item"]

    def tearDown(self) -> None:
        self.assertEqual(list(self.root.rglob("memory.db")), [])

    def test_partial_rejection_reference_and_archived_evidence(self) -> None:
        row = note("需要每周报告。验证码 431782")
        reply = self.call("records_ingest", records=[row, {}, row, note("确认每周报告")])
        self.assertEqual((reply["written"], reply["duplicates"], reply["rejected"][0]["index"]), (2, 1, 1))
        first, again, second = reply["ids"]
        self.assertEqual(first, again)
        self.assertNotIn("431782", self.item(first)["content"])
        self.assertEqual(self.item(first)["sourceType"], "note")
        mid = self.call("memory_save", content="周五写报告", evidence=[first])["id"]
        repeated = self.call("memory_save", content="周五写报告",
                             evidence=[{"source_kind": "record", "source_ref": second}])
        self.assertTrue(repeated["deduplicated"])
        self.assertEqual(repeated["id"], mid)
        self.assertEqual([r["source_ref"] for r in self.item(mid)["evidence"]], [first, second])
        with self.assertRaisesRegex(ValueError, "归档"):
            self.call("memory_forget", id=first, hard=True)
        self.call("memory_forget", id=first)
        self.assertEqual(self.item(first)["status"], "archived")
        self.assertEqual([r["source_ref"] for r in self.item(mid)["evidence"]], [second])
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.call("memory_save", content="周五写报告", evidence=[first])
        self.call("memory_forget", id=second)
        self.assertEqual(self.item(mid)["evidence"], [])
        self.assertTrue(Core(self.path).get(mid).metadata["no_evidence"])
        with Store(self.path).read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE withdrawn_at<>''").fetchone()[0], 2)

    def test_only_rejections_dont_create_a_database_and_failed_batch_is_atomic(self) -> None:
        result = self.call("records_ingest", records=[{}, note("")])
        self.assertEqual(len(result["rejected"]), 2)
        self.assertFalse(self.path.exists())
        ref, = self.call("records_ingest", records=[note("会议纪要")])["ids"]
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.call("memory_save_batch", evidence=[ref], items=[
                {"content": "第一条"}, {"content": "第二条", "evidence": ["seg_missing"]},
            ])
        with Store(self.path).read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 0)
        saved = self.call("memory_save_batch", items=[
            {"content": "周报用表格", "subject": "周报格式", "evidence": [ref]},
            {"content": "周报用纯文本", "subject": "周报格式"},
        ])
        one, two = saved["ids"]
        self.assertEqual(saved["changes"][0]["conflicts"], [one])
        self.assertIn("确认", saved["note"])
        self.assertEqual(self.item(one)["conflictGroup"], self.item(two)["conflictGroup"])
        self.assertEqual(self.item(one)["subject"], "周报格式")
        self.assertEqual(self.item(one)["evidence"][0]["source_ref"], ref)
        self.assertEqual(self.item(two)["evidence"], [])

    def test_explicit_subject_correction_and_scope(self) -> None:
        args = {"subject": "周报格式", "kind": "preference", "person": "lin"}
        mid = self.call("memory_save", content="周报用表格", occurredAt="2026-04-01", **args)["id"]
        ref, = self.call("records_ingest", records=[note("周报格式改成纯文本")], person="lin")["ids"]
        new = self.call("memory_save", content="周报用纯文本", evidence=[ref], **args)
        self.assertEqual(new["superseded"], mid)
        self.assertEqual(self.item(mid)["supersededBy"], new["id"])
        self.assertEqual(self.item(new["id"])["supersedes"], mid)
        self.assertEqual(self.item(new["id"])["occurredAt"], "2026-04-20T00:00:00+00:00")
        for override in ({"person": "chen"}, {"project": "other"}, {"profile": "elsewhere"}, {"layer": "team"}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "evidence"):
                self.call("memory_save", **{**args, **override}, content="输入", evidence=[ref])

    def test_history_and_raw_turns_do_not_become_memories_or_trigger_background_jobs(self) -> None:
        messages = [{"role": "user", "content": "相同原话"}, {"role": "assistant", "content": "相同原话"}]
        saved = self.call("memory_import_conversation", messages=messages, sessionKey="hist")
        repeat = self.call("memory_import_conversation", messages=messages, sessionKey="hist")
        self.assertEqual((saved["saved"], repeat["deduplicated"]), (2, 2))
        self.assertEqual(repeat["ids"], saved["ids"])
        self.assertEqual(len(set(saved["ids"])), 2)
        with patch.dict(os.environ, LINKEE_RAW_TURNS="memory"):
            # 沉淀入口只落用户原话片段，重复提交同一句不再写入；未配置模型时返回待作答提示，不写记忆。
            for expected in (1, 0):
                answer = self.call("evolution_ingest", sessionKey="active", messages=messages)
                self.assertEqual(answer["persisted"], expected)
                if answer["triggered"]:
                    self.assertTrue(answer.get("needsModel"))
            self.assertEqual(self.app.memory.save_user_turns(agent_id="a", session_key="raw", messages=messages), 1)
        with Store(self.path).read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM segments").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0], 3)

    def test_segment_content_cannot_be_changed_and_full_text_uses_redacted_text(self) -> None:
        ref, = self.call("records_ingest", records=[note("仓库验货 验证码 657812")])["ids"]
        with self.assertRaises(sqlite3.IntegrityError):
            with Store(self.path).write() as db:
                db.execute("UPDATE segments SET text='改写' WHERE id=?", (ref,))
        with Store(self.path).read() as db:
            for term, expected in (("验货", 1), ("657812", 0)):
                count = db.execute("SELECT count(*) FROM segments_fts WHERE segments_fts MATCH ?", (term,))
                self.assertEqual(count.fetchone()[0], expected)
        self.assertNotIn("657812", self.item(ref)["content"])
