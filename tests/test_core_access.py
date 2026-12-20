"""核心模式使用同一套团队鉴权、项目授权与管理员读取审计。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from test_device_awareness import mcp_call, mcp_init
from test_materials import team
from test_memory_brief import handshake, listed, post

from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.server import TOOLS, build_app


class CoreAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {
            "LINKEE_CORE": "core", "PYTHON_DOTENV_DISABLED": "1",
            "LINKEE_DEFAULT_TOOL_PROFILE": "compact", "LINKEE_TOOL_PROFILE": "compact",
            "LINKEE_TIDY": "1", "LINKEE_BRIEF_IN_INSTRUCTIONS": "1",
        }))
        self.enterContext(patch("test_materials.make_server", side_effect=lambda *a, **kw: build_app()))
        world = self.enterContext(team())
        self.addCleanup(world.server.close)
        self.transport = world.transport
        self.owner, self.other, self.admin = world.member, world.issue("lisi"), world.admin
        self.sessions = {}
        self.storage = world.root / "memory" / "storage"
        self.db = self.storage / "alpha" / "core.db"

    def session(self, token: str) -> str:
        if token not in self.sessions:
            self.sessions[token] = mcp_init(self.transport, token, {"name": "C0", "version": "1"})
        return self.sessions[token]

    def call(self, token: str, name: str, **args) -> dict:
        return mcp_call(self.transport, token, self.session(token), name, args)

    def denied(self, token: str, name: str, **args) -> None:
        result = post(self.transport, token, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }, self.session(token))["result"]
        self.assertTrue(result.get("isError"), result)

    def test_team_catalogue_and_handshake_are_limited_to_available_operations(self) -> None:
        self.assertIn("新核心", handshake(self.transport, self.owner)["instructions"])
        tools = listed(self.transport, self.owner, self.session(self.owner))
        self.assertEqual({t["name"] for t in tools},
                         {"memory_save", "memory_save_batch", "memory_get", "memory_forget",
                          "memory_import_conversation", "records_ingest", "evolution_ingest"})
        for term in ("memory_recall", "memory_forget_topic", "summary", "evolution_continue"):
            self.assertNotIn(term, json.dumps(tools))
        save = next(t for t in tools if t["name"] == "memory_save")
        self.assertIn("evidence", save["inputSchema"]["properties"])
        self.assertIn("subject", save["inputSchema"]["properties"])
        self.assertNotIn("subject", TOOLS["memory_save"]["inputSchema"]["properties"])
        self.assertIn("evidence", TOOLS["memory_save"]["inputSchema"]["properties"])
        self.assertEqual(self.transport.handle("GET", "/admin/memories", {}, b"").status, 404)
        self.assertFalse(self.db.exists())

    def test_team_owner_and_admin_audit_for_single_and_batch_writes(self) -> None:
        claims = dict(profile="elsewhere", person="lisi", layer="team")
        entry = {"content": "私有记忆", "metadata": {**claims, "project": "private"}}
        one = self.call(self.owner, "memory_save", **claims, **entry)
        batch = self.call(self.owner, "memory_save_batch", **claims, items=[entry])
        for mid in (one["id"], batch["ids"][0]):
            item = self.call(self.owner, "memory_get", id=mid)["item"]
            self.assertEqual((item["person"], item["layer"], item["project"]), ("zhangsan", "member", ""))
            self.denied(self.other, "memory_get", id=mid)
            self.denied(self.other, "memory_forget", id=mid)
            self.denied(self.other, "memory_save", content="改写", supersedes=mid)
            self.assertEqual(self.call(self.admin, "memory_get", id=mid)["item"]["content"], "私有记忆")
        log = self.db.with_name("audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("admin.read_private", log)
        self.assertNotIn("私有记忆", log)
        self.assertFalse((self.storage / "elsewhere").exists())
        self.assertFalse(self.db.with_name("memory.db").exists())
        result = self.call(self.owner, "memory_forget", id=one["id"], hard=True)
        self.assertFalse(result["results"][0]["details"]["hard"])
        self.assertEqual(self.call(self.owner, "memory_get", id=one["id"])["item"]["status"], "archived")

    def test_revoking_project_membership_blocks_read_replace_and_delete(self) -> None:
        policy = self.transport.gate.store
        policy.set_projects("alpha", {"A": {"members": ["zhangsan"]}})
        mid = self.call(self.owner, "memory_save", content="记录 A", project="A")["id"]
        self.assertEqual(self.call(self.owner, "memory_get", id=mid)["item"]["project"], "A")
        policy.set_projects("alpha", {"A": {"members": ["lisi"]}})
        self.denied(self.owner, "memory_get", id=mid)
        self.denied(self.owner, "memory_forget", id=mid)
        self.denied(self.owner, "memory_save", content="修改", project="A", supersedes=mid)
        self.assertEqual(self.call(self.admin, "memory_get", id=mid)["item"]["status"], "active")

    def test_health_checks_do_not_create_databases_and_newer_versions_are_read_only(self) -> None:
        def health() -> dict:
            return json.loads(self.transport.handle("GET", "/health", {}, b"").body)

        self.assertEqual(health()["memory_mode"], "core")
        self.assertEqual(health()["core_version"], 2)
        self.assertFalse(self.db.exists())
        mid = self.call(self.owner, "memory_save", content="可读取")["id"]
        with self.assertRaisesRegex(ValueError, "core.db"):
            SQLiteMemoryStore(db_path=self.db.with_name("memory.db"))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE schema_meta SET value='99' WHERE key='core_version'")
        self.assertEqual(health()["read_only_libraries"], ["alpha"])
        self.denied(self.owner, "memory_save", content="不能写")
        self.denied(self.owner, "memory_forget", id=mid)
        self.assertEqual(self.call(self.owner, "memory_get", id=mid)["item"]["content"], "可读取")
        self.assertFalse(self.db.with_name("memory.db").exists())

    def test_invalid_setting_rejected_at_startup_and_no_live_switch(self) -> None:
        with patch.dict(os.environ, {"LINKEE_CORE": "typo"}):
            with self.assertRaisesRegex(ValueError, "LINKEE_CORE"):
                build_app()
            self.call(self.owner, "memory_save", content="运行中的实例仍使用新核心")
        self.assertTrue(self.db.exists())
        self.assertFalse(self.db.with_name("memory.db").exists())

    def test_team_segment_ids_cannot_bypass_scope_or_project_checks(self) -> None:
        policy = self.transport.gate.store
        policy.set_projects("alpha", {"A": {"members": ["zhangsan"]}})
        row = {"type": "note", "data": {"text": "项目原话"}, "timestamp": "2026-01-02"}
        ref, = self.call(self.owner, "records_ingest", person="lisi", profile="other",
                         project="A", records=[row])["ids"]
        item = self.call(self.owner, "memory_get", id=ref)["item"]
        self.assertEqual((item["person"], item["project"]), ("zhangsan", "A"))
        self.denied(self.other, "memory_get", id=ref)
        self.denied(self.other, "memory_forget", id=ref)
        self.denied(self.other, "memory_save", content="引用他人", project="A", evidence=[ref])
        self.denied(self.owner, "memory_save", content="跨项目引用", evidence=[ref])
        mid = self.call(self.owner, "memory_save", content="我的结论", project="A", evidence=[ref])["id"]
        self.assertEqual(self.call(self.owner, "memory_get", id=mid)["item"]["evidence"][0]["source_ref"], ref)
        policy.set_projects("alpha", {"A": {"members": ["lisi"]}})
        self.denied(self.owner, "memory_get", id=ref)
        self.denied(self.owner, "memory_forget", id=ref)
        self.denied(self.other, "memory_get", id=ref)
        self.assertEqual(self.call(self.admin, "memory_get", id=ref)["item"]["content"], "项目原话")
        self.assertFalse((self.storage / "other").exists())
        self.assertFalse(self.db.with_name("memory.db").exists())

    def test_legacy_store_refuses_a_renamed_core_database(self) -> None:
        self.call(self.owner, "memory_save", content="核对模式")
        renamed = self.storage / "renamed" / "memory.db"
        renamed.parent.mkdir()
        shutil.copyfile(self.db, renamed)
        for path in (self.db, renamed):
            with self.subTest(path=path):
                before = path.read_bytes()
                with self.assertRaisesRegex(ValueError, "core.db|legacy"):
                    SQLiteMemoryStore(db_path=path)
                self.assertEqual(before, path.read_bytes())
