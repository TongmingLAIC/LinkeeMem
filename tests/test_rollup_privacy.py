"""团队汇总只接受当前库、当前候选编号对应的共享证据。"""
from __future__ import annotations

import json
import sqlite3
import unittest
from contextlib import closing
from typing import Any

from test_compat_legacy import FIXTURE, legacy_app
from linkeemem.auth import ROLE_SCOPES, AuthContext, current_auth


class RollupPrivacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app, self.data = self.enterContext(legacy_app(FIXTURE))

    def call(self, tool: str, *, person: str = "admin", workspace: str = "shared", **args: Any) -> dict:
        role = "admin" if person == "admin" else "member"
        token = current_auth.set(AuthContext(workspace, person, role, "agent", ROLE_SCOPES[role], "demo"))
        try:
            return self.app.call_tool(tool, args)
        finally:
            current_auth.reset(token)

    def test_admin_does_not_send_private_entries_or_unapproved_shares_to_model(self) -> None:
        for person in ("alice", "bob"):
            self.call("memory_save", person=person, content=f"千帆试点 {person} 的私事")
        self.call("memory_save", content="千帆试点 尚未通过", metadata={"shared": True, "shareStatus": "pending"})
        self.call("memory_save", content="千帆试点 待审经验", kind="experience", metadata={"status": "pending"})
        self.call("memory_save", person="alice", kind="experience", content="千帆试点 自标经验",
                  metadata={"status": "approved"})
        self.call("memory_save_batch", person="bob", items=[
            {"content": "千帆试点 自标共享", "metadata": {"shared": True, "shareStatus": "approved"}},
        ])
        self.assertFalse(self.call("memory_rollup", query="千帆试点")["needsModel"])
        self.call("memory_save", content="千帆试点 周三公开", layer="team")
        self.call("memory_save", content="千帆试点 审核经验", kind="experience", metadata={"status": "approved"})
        self.call("memory_save", content="千帆试点 主动共享", metadata={"shared": True, "shareStatus": "approved"})
        ask = self.call("memory_rollup", query="千帆试点")
        self.assertEqual(ask["count"], 3)
        for text in ("alice", "bob", "尚未通过", "待审经验", "自标经验", "自标共享"):
            self.assertNotIn(text, str(ask))
        for text in ("周三公开", "审核经验", "主动共享", "[c1]", "[c2]", "[c3]"):
            self.assertIn(text, ask["prompt"])
        # 成员智能体也可以发起汇总，但只看到自己可见的来源
        member_ask = self.call("memory_rollup", person="alice", query="千帆试点")
        self.assertEqual(member_ask["count"], 3)
        for text in ("alice", "bob", "尚未通过", "待审经验", "自标经验", "自标共享"):
            self.assertNotIn(text, str(member_ask))

    def test_mixed_submission_persists_original_ids_and_distinct_people(self) -> None:
        ids = {
            self.app.call_tool("memory_save", {"person": person, "layer": "team", "content": "蓝鲸巡航 " + item})["id"]
            for person, item in (("alice", "仓储"), ("alice", "运输"), ("bob", "财务"))
        }
        ask = self.call("memory_rollup", query="蓝鲸巡航")
        key = ask["rollupId"]
        pending = self.app.evolution.store.load_pending(key)
        self.assertEqual((pending["step"], pending["prompt"]), ("team", ""))
        self.assertEqual(set(pending["payload"].values()), ids)
        items = [
            {"content": "来源缺失"},
            {"content": "空来源", "sources": []},
            {"content": "未知来源", "sources": ["c1", "c99"]},
            {"content": "格式不对", "sources": [None]},
            {"content": "蓝鲸巡航覆盖仓储、运输和财务", "sources": ["c1", "c2", "c3", "c2"],
             "people": ["编造的人"], "kind": "decision"},
        ]
        result = self.call("memory_rollup_commit", rollupId=key, output={"items": items})
        self.assertEqual(result["count"], 1)
        self.assertEqual([r["index"] for r in result["dropped"]], [0, 1, 2, 3])
        self.assertTrue(all(r["reason"] for r in result["dropped"]))
        with closing(sqlite3.connect(self.data / "memory/storage/shared/memory.db")) as db:
            layer, raw = db.execute("SELECT layer, metadata FROM memory_v2 WHERE id=?",
                                    (result["results"][0]["id"],)).fetchone()
        meta = json.loads(raw)
        self.assertEqual((layer, meta["support"], meta["people"]), ("team", 2, ["alice", "bob"]))
        self.assertCountEqual(meta["sources"], ids)
        self.assertIsNone(self.app.evolution.store.load_pending(key))

    def test_scope_missing_id_foreign_number_and_retracted_sources(self) -> None:
        for n in (1, 2):
            self.call("memory_save", content=f"鲸鱼计划 第 {n} 条", layer="team")
        first = self.call("memory_rollup", query="鲸鱼计划")
        second = self.call("memory_rollup", query="鲸鱼计划", top_k=1)
        self.assertEqual((first["count"], second["count"]), (2, 1))
        output = {"items": [{"content": "误用另一次来源", "sources": ["c2"]}]}
        with self.assertRaisesRegex(ValueError, "先调 memory_rollup 拿到 rollupId"):
            self.call("memory_rollup_commit", output=output)
        with self.assertRaisesRegex(ValueError, "rollupId"):
            self.call("memory_rollup_commit", workspace="other", rollupId=first["rollupId"], output=output)
        dropped = self.call("memory_rollup_commit", rollupId=second["rollupId"], output=output)
        self.assertEqual((dropped["count"], dropped["dropped"][0]["index"]), (0, 0))
        evidence = self.app.evolution.store.load_pending(first["rollupId"])["payload"]["c2"]
        self.app.call_tool("memory_forget", {"id": evidence})
        result = self.call("memory_rollup_commit", rollupId=first["rollupId"], output=output)
        self.assertEqual((result["count"], len(result["dropped"])), (0, 1))
