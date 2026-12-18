"""Explicit enterprise operations use real storage with persistent JWT ownership."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.auth import (
    ADMIN_MANAGEMENT_TOOLS, AccessStore, AuthContext, ROLE_SCOPES, current_access, current_auth,
    generate_keypair, load_gate, sign_rs256,
)
from linkeemem.engine.config import DataSettings
from linkeemem.engine.operations import OperationStore
from linkeemem.http_transport import HttpTransport
from linkeemem.memory_port import EnginePlane
from test_linkeemem import build
from test_mcp_regressions import EmbeddingsHandler


def identity(person="alice", workspace="alpha", client="desktop", role="member", scopes=None, jti="first"):
    return AuthContext(workspace, person, role, client,
                       ROLE_SCOPES[role] if scopes is None else frozenset(scopes), jti)


class OperationOwnershipTests(unittest.TestCase):
    def setUp(self):
        # The engine keeps some SQLite and vector-index handles open on Windows until the
        # objects are collected; leftover files in a throw-away directory are harmless there.
        self.directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.directory.cleanup)
        self.auth_token = current_auth.set(None)
        self.addCleanup(current_auth.reset, self.auth_token)
        self.settings = DataSettings()
        self.settings.data.base_dir = Path(self.directory.name)
        self.settings.data.profile = "alpha"

    def test_owner_persists_and_same_identity_can_renew_its_token(self):
        current_auth.set(identity())
        first = OperationStore(self.settings).begin(mode="write")
        current_auth.set(identity(jti="renewed"))
        reopened = OperationStore(self.settings)
        _ctx, revision, mode = reopened.load(first["operation_id"])
        self.assertEqual((revision, mode), (None, "write"))
        reopened.close(first["operation_id"])
        with self.assertRaisesRegex(ValueError, "Unknown operation"):
            reopened.load(first["operation_id"])

    def test_other_person_client_admin_and_unauthenticated_access_cannot_borrow_or_close(self):
        current_auth.set(identity())
        store = OperationStore(self.settings)
        operation = store.begin(mode="write")["operation_id"]
        for caller in (identity(person="bob"), identity(client="phone"),
                       identity(person="boss", role="admin"), None):
            with self.subTest(caller=caller):
                current_auth.set(caller)
                with self.assertRaises(PermissionError):
                    store.load(operation)
                with self.assertRaises(PermissionError):
                    store.close(operation)
        current_auth.set(identity())
        self.assertEqual(store.load(operation)[2], "write")
        store.close(operation)

    def test_workspace_is_checked_before_creating_any_storage(self):
        current_auth.set(identity(workspace="beta"))
        with self.assertRaises(PermissionError):
            OperationStore(self.settings)
        self.assertFalse(self.settings.data.storage_dir.exists())

    def test_concurrent_callers_keep_separate_operation_owners(self):
        ready = threading.Barrier(2)
        operations = {}
        def exercise(person, other):
            token = current_auth.set(identity(person=person))
            try:
                store = OperationStore(self.settings)
                operation = store.begin()["operation_id"]
                operations[person] = operation
                ready.wait(timeout=10)
                self.assertEqual(store.load(operation)[2], "read")
                with self.assertRaises(PermissionError):
                    store.load(operations[other])
                with self.assertRaises(PermissionError):
                    store.close(operations[other])
                # Neither operation is closed until both callers tested access.
                ready.wait(timeout=10)
                store.close(operation)
            finally:
                current_auth.reset(token)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(exercise, "alice", "bob")
            b = pool.submit(exercise, "bob", "alice")
            a.result(timeout=15)
            b.result(timeout=15)

    def test_rejected_caller_cannot_renew_or_release_the_owners_snapshot_lease(self):
        current_auth.set(identity())
        store = OperationStore(self.settings)
        operation = store.begin(lease="fixture-lease")["operation_id"]
        current_auth.set(identity(person="bob"))
        with patch("linkeemem.engine.workspace.Workspace.renew_lease") as renew, \
             patch("linkeemem.engine.workspace.Workspace.release_lease") as release:
            with self.assertRaises(PermissionError):
                store.load(operation)
            with self.assertRaises(PermissionError):
                store.close(operation)
            renew.assert_not_called()
            release.assert_not_called()
            current_auth.set(identity())
            store.close(operation)
            release.assert_called_once_with("fixture-lease")

    def test_expired_operation_and_its_skills_are_reclaimed(self):
        store = OperationStore(self.settings)
        expired = store.begin()["operation_id"]
        live = store.begin()["operation_id"]
        with store.connect() as db:
            db.execute("UPDATE operations SET created_at=? WHERE id=?", (time.time() - 1801, expired))
            db.execute("INSERT INTO skills VALUES (?, 'old', '{}')", (expired,))
        reopened = OperationStore(self.settings)
        with self.assertRaises(ValueError):
            reopened.load(expired)
        self.assertEqual(reopened.load(live)[2], "read")
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM skills").fetchone()[0], 0)

    def test_legacy_schema_remains_personal_only_and_is_migrated_without_rebinding(self):
        path = self.settings.data.storage_dir / "operations.sqlite3"
        path.parent.mkdir(parents=True)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE operations (id TEXT PRIMARY KEY, session TEXT NOT NULL, revision TEXT, mode TEXT NOT NULL)")
            db.execute("INSERT INTO operations VALUES ('old', 'old-session', NULL, 'read')")
        store = OperationStore(self.settings)
        self.assertEqual(store.load("old")[0].session_id, "old-session")
        current_auth.set(identity())
        with self.assertRaises(PermissionError):
            store.load("old")
        with self.assertRaises(PermissionError):
            store.close("old")
        current_auth.set(None)
        store.close("old")


class EnterpriseOperationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # A deterministic local endpoint tests storage plumbing, not model quality.
        cls.endpoint = ThreadingHTTPServer(("127.0.0.1", 0), EmbeddingsHandler)
        cls.thread = threading.Thread(target=cls.endpoint.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.endpoint.shutdown()
        cls.endpoint.server_close()
        cls.thread.join()

    def setUp(self):
        # The engine keeps some SQLite and vector-index handles open on Windows until the
        # objects are collected; leftover files in a throw-away directory are harmless there.
        self.directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LINKEE", "SKILL_EVOLUTION"))}
        env.update({
            "LINKEE_PROFILE": "shared", "LINKEE_DATA_ROOT": str(self.root / "memory"),
            "SKILL_EVOLUTION_DATA_DIR": str(self.root / "evolution"),
            "LINKEE__DB__DIALECT": "sqlite", "LINKEE__DB__DSN": "",
            "LINKEE__EMBEDDING__PROVIDER": "openai_compatible",
            "LINKEE__EMBEDDING__API_BASE": f"http://127.0.0.1:{self.endpoint.server_port}/v1",
            "LINKEE__EMBEDDING__API_KEY": "", "LINKEE__EMBEDDING__MODEL": "operation-test",
            "LINKEE__EMBEDDING__DIMENSION": "3", "LINKEE__RETRIEVAL__STRATEGY": "simple",
            "ANONYMIZED_TELEMETRY": "False",
        })
        self.environment = patch.dict(os.environ, env, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.auth_token = current_auth.set(None)
        self.addCleanup(current_auth.reset, self.auth_token)
        access_token = current_access.set(AccessStore.open(self.root / "policy.json"))
        self.addCleanup(current_access.reset, access_token)
        self.server, _ = build(self.root / "evolution", plane=EnginePlane())
        self.addCleanup(self.server.evolution.store.close)
        self.profile = self.root / "memory/data/profiles/alpha"
        self.uploads = self.profile / "uploads"
        self.uploads.mkdir(parents=True)
        current_auth.set(identity())

    def raw(self, name, **arguments):
        return self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": arguments}})["result"]

    def call(self, name, **arguments):
        result = self.raw(name, **arguments)
        self.assertFalse(result.get("isError"), (name, result))
        data = result["structuredContent"]
        for receipt in data.get("results", []):
            self.assertNotEqual(receipt.get("status"), "failed", receipt)
        return data

    def denied(self, name, message, **arguments):
        result = self.raw(name, **arguments)
        self.assertTrue(result.get("isError"), result)
        self.assertIn(message, result["content"][0]["text"])

    def begin(self, mode="read", **arguments):
        return self.call("operation_begin", mode=mode, pin_workspace=False, **arguments)["operation_id"]

    def test_operation_tools_are_exposed_for_all_default_roles_but_not_explicitly_restricted_scopes(self):
        for role in ROLE_SCOPES:
            current_auth.set(identity(role=role))
            tools = {tool["name"]: tool for tool in self.server.tool_definitions()}
            self.assertIn("operation_begin", tools)
            self.assertIn("operation_close", tools)
            for name in ("kb_search", "db_query_sql", "graph_neighbors"):
                if name in tools:
                    self.assertIn("operation_id", tools[name]["inputSchema"]["required"])
        current_auth.set(identity(scopes={"memory_recall"}))
        self.assertNotIn("operation_begin", {tool["name"] for tool in self.server.tool_definitions()})
        self.denied("operation_begin", "PermissionError", mode="read", pin_workspace=False)

    def test_all_twelve_business_tools_work_with_explicit_operations(self):
        write = self.begin("write")
        note = self.uploads / "launch.md"
        note.write_text("launch-sentinel release checklist", encoding="utf-8")
        self.call("kb_add_text", operation_id=write, text="launch-sentinel policy", source="policy.md")
        self.call("kb_add_file", operation_id=write, path=str(note))
        self.call("kb_add_path", operation_id=write, path=str(note))
        self.call("db_import_records", operation_id=write, table="launch_data", records=[{"value": 42}])
        csv = self.uploads / "extras.csv"
        csv.write_text("name,value\nExtra,7\n")
        self.call("db_import_path", operation_id=write, path=str(csv))
        self.call("graph_upsert_triples", operation_id=write,
                  triples=[{"subject": "Alice", "relation": "works_on", "object": "Launch"}])
        self.call("operation_close", operation_id=write)
        read = self.begin()
        self.assertIn("launch-sentinel", json.dumps(self.call("kb_search", operation_id=read, query="launch-sentinel")))
        self.assertIn("launch_data", json.dumps(self.call("db_list_tables", operation_id=read)))
        self.assertIn("42", json.dumps(self.call("db_query_sql", operation_id=read, sql="SELECT value FROM launch_data")))
        self.assertIn("Alice", json.dumps(self.call("graph_search_entities", operation_id=read, query="Alice")))
        self.assertIn("Launch", json.dumps(self.call("graph_neighbors", operation_id=read, entity="Alice")))
        self.assertIn("Launch", json.dumps(self.call("graph_traverse", operation_id=read, start="Alice")))
        self.call("operation_close", operation_id=read)

    def test_graph_queries_do_not_say_where_the_server_keeps_its_files(self):
        current_auth.set(identity(role="admin"))
        write = self.begin("write")
        self.call("graph_upsert_triples", operation_id=write,
                  triples=[{"subject": "Alice", "relation": "works_on", "object": "Launch", "source": "https://example.org/launch"}])
        self.call("operation_close", operation_id=write)
        for role in ("member", "admin", "team_bot"):
            with self.subTest(role=role):
                current_auth.set(identity(role=role))
                read = self.begin()
                result = json.dumps([self.call("graph_neighbors", operation_id=read, entity="Alice"),
                                     self.call("graph_traverse", operation_id=read, start="Alice")])
                self.call("operation_close", operation_id=read)
                self.assertIn("works_on", result)
                # 证据还在（编号和版本都带着），只是不说引擎把它存在服务器的哪个目录下。
                self.assertIn("assertion:", result)
                self.assertNotIn(self.root.name, result)

    def test_catalogue_reads_reach_members_and_bots_and_importers_only_get_their_own_writes(self):
        write = self.begin("write")
        self.call("graph_upsert_triples", operation_id=write,
                  triples=[{"subject": "Alice", "relation": "works_on", "object": "Launch"}])
        self.call("db_import_records", operation_id=write, table="launch_data", records=[{"value": 42}])
        self.call("operation_close", operation_id=write)
        for role in ("member", "admin", "team_bot"):
            with self.subTest(role=role):
                current_auth.set(identity(role=role))
                listed = {tool["name"] for tool in self.server.tool_definitions()}
                for name in ("graph_schema", "db_describe_table", "kb_count", "kb_list_documents"):
                    self.assertIn(name, listed)
                read = self.begin()
                schema = self.call("graph_schema", operation_id=read)
                self.assertEqual((schema["nodes"], schema["edges"], schema["relations"]), (2, 1, {"works_on": 1}))
                self.assertIn("value", json.dumps(self.call("db_describe_table", operation_id=read, table="launch_data")))
                self.call("kb_count", operation_id=read)
                self.call("kb_list_documents", operation_id=read)
                if role != "team_bot":
                    self.assertIn("skill_list", listed)
                    self.call("skill_list", operation_id=read)
                self.call("operation_close", operation_id=read)
        current_auth.set(identity(role="ingestor"))
        self.assertNotIn("graph_schema", {tool["name"] for tool in self.server.tool_definitions()})
        write = self.begin("write")
        self.denied("graph_schema", "无权调用", operation_id=write)
        self.call("operation_close", operation_id=write)
        # 导入角色可以批量写入；指定别人的名字或团队层都不生效，仍然记在本人名下。
        saved = self.call("memory_save_batch", items=[{"content": "launch batch note"}], person="boss", layer="team")
        self.assertEqual(saved["skipped"], 0)
        self.assertIn("layer=team 没有生效", saved["note"])
        self.assertIn("person=boss 没有生效", saved["note"])
        current_auth.set(identity(role="member"))
        self.assertIn("launch batch note", json.dumps(self.call("memory_recall", query="launch batch note")))
        current_auth.set(identity(role="team_bot"))
        self.assertNotIn("launch batch note", json.dumps(self.call("memory_recall", query="launch batch note")))

    def test_explicit_lifecycle_and_business_permissions_are_still_required(self):
        self.denied("db_list_tables", "operation_id")
        read = self.begin()
        self.denied("db_import_records", "reads only", operation_id=read, table="blocked", records=[{"n": 1}])
        self.call("operation_close", operation_id=read)
        self.denied("db_list_tables", "Unknown operation", operation_id=read)
        current_auth.set(identity(scopes={"operation_begin", "operation_close", "db_list_tables"}))
        write = self.begin("write")
        self.denied("db_import_records", "无权调用", operation_id=write, table="blocked", records=[{"n": 1}])
        self.call("operation_close", operation_id=write)

    def test_other_members_clients_and_workspaces_cannot_use_or_close_an_operation(self):
        operation = self.begin()
        for caller in (identity(person="bob"), identity(client="phone"),
                       identity(person="boss", role="admin"), identity(workspace="beta")):
            with self.subTest(caller=caller):
                current_auth.set(caller)
                self.denied("db_list_tables", "Error", operation_id=operation, profile="alpha")
                self.denied("operation_close", "Error", operation_id=operation, profile="alpha")
        current_auth.set(identity(jti="new-token"))
        self.call("db_list_tables", operation_id=operation, profile="beta")
        self.call("operation_close", operation_id=operation)

    def test_role_modes_and_role_downgrade_cannot_turn_a_bot_into_a_writer(self):
        write = self.begin("write")
        current_auth.set(identity(role="team_bot"))
        self.denied("operation_begin", "不允许创建", mode="write")
        self.denied("db_list_tables", "only permits read", operation_id=write)
        self.call("operation_close", operation_id=write)
        read = self.begin()
        self.call("db_list_tables", operation_id=read)
        self.call("operation_close", operation_id=read)
        current_auth.set(identity(role="ingestor"))
        self.denied("operation_begin", "不允许创建", mode="read", pin_workspace=False)
        write = self.begin("write")
        self.denied("db_list_tables", "无权调用", operation_id=write)
        self.call("operation_close", operation_id=write)

    def test_personal_explicit_operations_and_internal_memory_lifecycle_remain_usable(self):
        saved = self.call("memory_save", content="launch personal note")
        found = self.call("memory_recall", query="launch personal note")
        self.assertIn(saved["id"], json.dumps(found))
        current_auth.set(None)
        operation = self.begin()
        self.call("db_list_tables", operation_id=operation)
        self.call("operation_close", operation_id=operation)

    def test_pinned_operation_keeps_its_revision_across_later_publications(self):
        current_auth.set(identity(role="admin", scopes=ROLE_SCOPES["admin"] | {"workspace_publish"}))
        folder = self.uploads / "snapshot"
        folder.mkdir()
        csv = folder / "items.csv"
        csv.write_text("label,value\nAlpha,42\n")
        write = self.begin("write")
        self.call("workspace_publish", operation_id=write, path=str(folder), surfaces=["db"])
        first = self.call("operation_begin", mode="read", pin_workspace=True)
        csv.write_text("label,value\nAlpha,99\n")
        self.call("workspace_publish", operation_id=write, path=str(folder), surfaces=["db"])
        second = self.call("operation_begin", mode="read", pin_workspace=True)
        self.assertNotEqual(first["revision"], second["revision"])
        for opened, expected in ((first, "42"), (second, "99")):
            tables = self.call("db_list_tables", operation_id=opened["operation_id"])["tables"]
            self.assertEqual(len(tables), 1, tables)
            table = tables[0].replace('"', '""')
            result = self.call("db_query_sql", operation_id=opened["operation_id"], sql=f'SELECT value FROM "{table}"')
            self.assertEqual(str(result["rows"][0][0]), expected)
            self.call("operation_close", operation_id=opened["operation_id"])
        self.call("operation_close", operation_id=write)

    def test_team_admins_manage_versions_builds_and_skills_by_default(self):
        current_auth.set(identity(role="admin"))
        listed = {tool["name"] for tool in self.server.tool_definitions()}
        for name in ADMIN_MANAGEMENT_TOOLS:
            self.assertIn(name, listed)
        # 沉淀时机是整个进程的设置：管理员也不行，scopes 里写了名字都不列出来。
        current_auth.set(identity(role="admin", scopes={"*", "dream_configure"}))
        self.assertNotIn("dream_configure", {tool["name"] for tool in self.server.tool_definitions()})
        self.denied("dream_configure", "全站沉淀时机", enabled=False)
        current_auth.set(identity(role="admin"))
        # 这些工具都要在显式的 operation 里调。
        self.denied("workspace_history", "operation_id")

        # 技能库：直接写进团队的技能库，本团队的成员随后读得到。返回里不带服务器上的路径。
        # 技能工具自己有 name 参数，和 call() 的第一个参数重名，这里直接走 server.handle。
        def call_tool(tool_name, arguments):
            result = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": tool_name, "arguments": arguments}})["result"]
            self.assertFalse(result.get("isError"), (tool_name, result))
            return result["structuredContent"]

        write = self.begin("write")
        upserted = call_tool("skill_upsert", {"operation_id": write, "name": "launch-check", "description": "Launch checklist",
                                              "body": "Run the launch checklist before release."})
        details = upserted["results"][0]["details"]
        self.assertEqual((details["name"], details["created"]), ("launch-check", True))
        self.assertNotIn("path", json.dumps(upserted))
        self.call("operation_close", operation_id=write)
        current_auth.set(identity(role="member"))
        read = self.begin()
        found = call_tool("skill_get", {"operation_id": read, "name": "launch-check"})
        listed = json.dumps(call_tool("skill_list", {"operation_id": read}))
        self.call("operation_close", operation_id=read)
        self.assertIn("Run the launch checklist before release.", found["body"])
        self.assertNotIn("path", found)
        self.assertIn("launch-check", listed)
        self.assertNotIn("path", listed)

        # 默认只留最新一个版本，先把保留策略放宽，下两面发布的版本才都留得住。
        current_auth.set(identity(role="admin"))
        write = self.begin("write")
        self.assertEqual(self.call("workspace_retention", operation_id=write, mode="recent", keep_last=3),
                         {"mode": "recent", "keep_last": 3})
        self.call("operation_close", operation_id=write)

        # 发布版本和开始构建要读服务器上的目录，团队入口不提供；这里显式授权，只为造出要管理的东西。
        folder = self.uploads / "snapshot"
        folder.mkdir()
        csv = folder / "items.csv"
        csv.write_text("label,value\nAlpha,1\n")
        current_auth.set(identity(role="admin", scopes=ROLE_SCOPES["admin"] | {"workspace_publish", "build_start"}))
        write = self.begin("write")
        self.call("workspace_publish", operation_id=write, path=str(folder), surfaces=["db"])
        csv.write_text("label,value\nAlpha,2\n")
        self.call("workspace_publish", operation_id=write, path=str(folder), surfaces=["db"])
        build = self.call("build_start", operation_id=write, path=str(folder))["build_id"]
        self.call("operation_close", operation_id=write)
        current_auth.set(identity(role="admin"))

        def history():
            read = self.begin()
            value = self.call("workspace_history", operation_id=read)
            self.call("operation_close", operation_id=read)
            return value

        first, second = [v["revision"] for v in history()["versions"] if v["state"] == "PUBLISHED"][::-1]
        write = self.begin("write")
        self.assertEqual(self.call("workspace_protect", operation_id=write, revision=second),
                         {"revision": second, "protected": True})
        self.assertEqual(self.call("workspace_rollback", operation_id=write, revision=first)["previous_revision"], second)
        # 迁移要换原生的向量库和表格引擎，这里配的是 sqlite：引擎说明差在哪，不是权限问题。
        self.denied("workspace_migrate", "Configure db.dialect=dolt", operation_id=write)
        self.call("operation_close", operation_id=write)
        current = history()
        self.assertEqual(current["current_revision"], first)
        self.assertEqual(current["retention"], {"mode": "recent", "keep_last": 3})
        write = self.begin("write")
        preview = self.call("workspace_gc", operation_id=write, dry_run=True)
        self.call("operation_close", operation_id=write)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(set(preview["retained_revisions"]), {first, second})
        self.assertEqual(preview["pruned_revisions"], [])

        read = self.begin()
        state = self.call("build_status", operation_id=read, build_id=build)
        self.call("operation_close", operation_id=read)
        self.assertEqual(state["status"], "BUILDING")
        self.assertNotIn("workspace", state)
        write = self.begin("write")
        self.assertEqual(self.call("build_freeze", operation_id=write, build_id=build)["status"], "FROZEN")
        self.call("operation_close", operation_id=write)
        read = self.begin()
        verified = self.call("build_verify", operation_id=read, build_id=build)
        self.call("operation_close", operation_id=read)
        self.assertTrue(verified["ok"], verified)

        # 另一个团队的管理员动的是自己团队的库，上面写的东西一样都看不到。
        current_auth.set(identity(workspace="beta", role="admin"))
        read = self.begin()
        other = self.call("workspace_history", operation_id=read)
        self.assertFalse(call_tool("skill_get", {"operation_id": read, "name": "launch-check"})["found"])
        self.call("operation_close", operation_id=read)
        self.assertEqual(other["versions"], [])
        self.assertNotEqual(other["retention"], {"mode": "recent", "keep_last": 3})
        current_auth.set(identity(role="admin"))
        self.assertEqual(history()["retention"], {"mode": "recent", "keep_last": 3})

        # 其他角色默认没有这些工具。
        for role in ("member", "team_bot", "ingestor"):
            with self.subTest(role=role):
                current_auth.set(identity(role=role))
                offered = {tool["name"] for tool in self.server.tool_definitions()}
                self.assertEqual(ADMIN_MANAGEMENT_TOOLS & offered, set())
                self.denied("workspace_history", "无权调用", operation_id="any")

    def test_real_jwt_http_requests_preserve_operation_ownership_across_calls(self):
        private, _pem, public = generate_keypair()
        gate = load_gate({"LINKEE_AUTH_PUBLIC_KEY": public,
                          "LINKEE_ADMIN_TOKEN": "test-admin-token-0123456789",
                          "LINKEE_AUTH_STORE": str(self.root / "http-policy.json")})
        transport = HttpTransport(self.server, "", set(), gate=gate)
        def token(person):
            now = int(time.time())
            return sign_rs256(private, {"sub": person, "ws": "alpha", "role": "member",
                                        "client": "desktop", "jti": person, "iat": now, "exp": now + 3600})
        def post(payload, jwt, session=""):
            body = json.dumps(payload).encode()
            headers = {"Authorization": "Bearer " + jwt, "Content-Type": "application/json",
                       "Accept": "application/json", "Content-Length": str(len(body))}
            if session:
                headers["Mcp-Session-Id"] = session
            response = transport.handle("POST", "/mcp", headers, body)
            self.assertEqual(response.status, 200, response.body)
            return response, json.loads(response.body)
        alice, bob = token("alice"), token("bob")
        opened, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "desktop", "version": "1"}}}, alice)
        session = opened.headers["Mcp-Session-Id"]
        def tool(name, arguments, jwt=alice):
            return post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": name, "arguments": arguments}}, jwt, session)[1]["result"]
        result = tool("operation_begin", {"mode": "read", "pin_workspace": False})
        self.assertFalse(result.get("isError"), result)
        operation = result["structuredContent"]["operation_id"]
        self.assertFalse(tool("db_list_tables", {"operation_id": operation}).get("isError"))
        self.assertTrue(tool("db_list_tables", {"operation_id": operation}, bob).get("isError"))
        self.assertTrue(tool("operation_close", {"operation_id": operation}, bob).get("isError"))
        self.assertFalse(tool("operation_close", {"operation_id": operation}).get("isError"))


if __name__ == "__main__":
    unittest.main()
