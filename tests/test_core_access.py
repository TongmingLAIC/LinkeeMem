"""核心模式使用同一套团队鉴权、项目授权与管理员读取审计。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import unittest
import uuid
from contextlib import closing
from unittest.mock import patch

from test_device_awareness import ADMIN_TOKEN, isolated_env, mcp_call, mcp_init
from test_memory_brief import handshake, listed, post

from linkeemem.auth import AccessGate, AccessStore, generate_keypair, sign_rs256
from linkeemem.engine.capabilities.hooks.audit import verify_audit_log
from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.http_transport import HttpTransport
from linkeemem.server import TOOLS, build_app


class CoreAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.key, _, cls.pem = generate_keypair()

    def issue(self, person: str, **claims) -> str:
        now = int(time.time())
        return sign_rs256(self.key, {
            "sub": person, "ws": "alpha", "role": "member", "client": "test",
            "jti": uuid.uuid4().hex, "iat": now, "exp": now + 3600, **claims,
        })

    def setUp(self) -> None:
        root = self.enterContext(isolated_env({
            "LINKEE_AUTH_PUBLIC_KEY": self.pem, "LINKEE_ADMIN_TOKEN": ADMIN_TOKEN,
        }))
        self.enterContext(patch.dict(os.environ, {
            "LINKEE_CORE": "core", "PYTHON_DOTENV_DISABLED": "1",
            "LINKEE_DEFAULT_TOOL_PROFILE": "compact", "LINKEE_TOOL_PROFILE": "compact",
            "LINKEE_TIDY": "1", "LINKEE_BRIEF_IN_INSTRUCTIONS": "1",
        }))
        gate = AccessGate(self.key.public_key(), ADMIN_TOKEN, AccessStore.open(root / "policy.json"))
        server = build_app()
        self.addCleanup(server.evolution.close)
        self.addCleanup(server.close)
        self.transport = HttpTransport(server, "", gate=gate)
        self.owner, self.other = self.issue("zhangsan"), self.issue("lisi")
        self.admin = self.issue("boss", role="admin")
        self.sessions = {}
        self.storage = root / "memory" / "storage"
        self.db = self.storage / "alpha" / "core.db"

    def session(self, token: str) -> str:
        if token not in self.sessions:
            self.sessions[token] = mcp_init(self.transport, token, {"name": "C2", "version": "1"})
        return self.sessions[token]

    def test_core_tidy_conflict_share_departure_tools_and_admin_routes(self) -> None:
        def request(method: str, route: str, data: dict | None = None, token: str = ADMIN_TOKEN, status: int = 200):
            body = b"" if data is None else json.dumps(data).encode()
            result = self.transport.handle(method, route, {
                "Authorization": "Bearer " + token, "Content-Length": str(len(body)),
                "Content-Type": "application/json",
            }, body)
            self.assertEqual(result.status, status, result.body)
            return result

        def data(method: str, route: str, payload: dict | None = None, token: str = ADMIN_TOKEN) -> dict:
            return json.loads(request(method, route, payload, token).body)

        self.assertEqual(data("GET", "/admin/status")["memoryMode"], "core")
        self.assertEqual(data("GET", "/admin/overview?workspace=alpha")["memories"]["total"], 0)
        self.assertEqual(data("GET", "/admin/memories?workspace=alpha")["items"], [])
        first = self.call(self.owner, "memory_save", content="报销上限为 500 元", subject="报销上限",
                          occurredAt="2026-12-16T08:00:00+08:00")
        second = self.call(self.owner, "memory_save", content="报销上限为 800 元", subject="报销上限",
                           occurredAt="2026-12-16T08:00:00+08:00")
        self.assertTrue(second.get("conflicts"), second)
        listed_conflicts = self.call(self.owner, "conflict_list")
        self.assertEqual(len(listed_conflicts["items"]), 1)
        proposal = listed_conflicts["items"][0]
        self.assertEqual(proposal["kind"], "conflict")
        resolved = self.call(self.owner, "conflict_resolve", id=proposal["id"], action="pick", winner=first["id"])
        self.assertEqual(resolved["status"], "applied")
        self.assertEqual(self.call(self.owner, "conflict_list")["items"], [])

        shared = self.call(self.owner, "memory_share", id=first["id"], note="团队共用")
        self.assertEqual(shared["status"], "pending")
        pending = data("GET", "/admin/shares?workspace=alpha")["shares"]
        self.assertEqual([s["id"] for s in pending], [shared["proposal"]])
        approved = data("POST", "/admin/shares/approve", {"workspace": "alpha", "id": shared["proposal"]})
        self.assertEqual(approved["status"], "shared")

        topic = self.call(self.owner, "memory_save", content="报销单需要发票", subject="报销单据",
                          occurredAt="2026-12-17T08:00:00+08:00")
        preview = self.call(self.owner, "memory_forget_topic", query="报销单")
        ids = [item["id"] for item in preview["items"]]
        self.assertIn(topic["id"], ids)
        forgotten = self.call(self.owner, "memory_forget_topic", query="报销单", dry_run=False,
                              confirm_token=preview["confirm_token"], ids=[topic["id"]])
        self.assertEqual(forgotten["archived"], 1)

        self.assertEqual(data("GET", "/admin/tidy/status?workspace=alpha")["running"], False)
        self.assertIn("items", data("GET", "/admin/tidy/proposals?workspace=alpha"))
        self.assertIn("groups", data("GET", "/admin/conflicts/stats?workspace=alpha"))
        self.assertEqual(data("POST", "/admin/tidy/run", {"workspace": "alpha"})["queued"], True)
        departed = data("POST", "/admin/departures", {"workspace": "alpha", "person": "zhangsan"})
        self.assertEqual(departed["person"], "zhangsan")
        export = request("GET", "/admin/departures/export?workspace=alpha&person=zhangsan")
        self.assertIn(b"zhangsan", export.body)
        listed = data("GET", "/admin/memories?workspace=alpha&state=all")["items"]
        self.assertTrue(any(item["id"] == first["id"] for item in listed))
        detail = data("GET", "/admin/memory?workspace=alpha&id=" + first["id"])
        self.assertEqual(detail["content"], "报销上限为 500 元")
        overview = data("GET", "/admin/overview?workspace=alpha")
        self.assertGreaterEqual(overview["memories"]["total"], 2)
        moved = data("POST", "/admin/departures/transfer", {"workspace": "alpha", "person": "zhangsan", "to": "lisi"})
        self.assertGreaterEqual(moved["transferred"], 1)

    def test_core_docs_db_graph_tools_and_retired_tools(self) -> None:
        added = self.call(self.owner, "kb_add_text", text="报销需要在每月五号前提交。", source="报销制度.md")
        self.assertEqual(added["source"], "报销制度.md")
        self.assertEqual(added["chunks_added"], 1)
        found = self.call(self.owner, "kb_search", query="报销 五号")
        self.assertGreaterEqual(found["count"], 1)
        self.assertEqual(found["results"][0]["source"], "报销制度.md")
        self.assertEqual(self.call(self.owner, "kb_list_documents")["items"][0]["source"], "报销制度.md")
        self.assertEqual(self.call(self.owner, "kb_count")["chunks"], 1)
        # 别人的私密文档看不到。
        self.call(self.owner, "kb_add_text", text="私密内容", visibility="private")
        self.assertEqual(self.call(self.other, "kb_count")["chunks"], 1)
        self.assertEqual(self.call(self.owner, "kb_count")["chunks"], 2)
        imported = self.call(self.owner, "db_import_records", table="tbl_报销",
                             records=[{"姓名": "张三", "金额": 500}])
        self.assertEqual(imported["imported"], 1)
        self.assertIn("tbl_报销", self.call(self.owner, "db_list_tables")["tables"])
        self.assertEqual(self.call(self.owner, "db_describe_table", table="tbl_报销")["row_count"], 1)
        queried = self.call(self.owner, "db_query_sql", sql="SELECT 姓名, 金额 FROM tbl_报销")
        self.assertEqual(queried["columns"], ["姓名", "金额"])
        self.assertEqual(queried["rows"], [["张三", "500"]])
        self.denied(self.owner, "db_query_sql", sql="DELETE FROM tbl_报销")

        upserted = self.call(self.owner, "graph_upsert_triples",
                             triples=[{"subject": "周报", "relation": "使用", "object": "Word"}])
        self.assertEqual(upserted["upserted"], 1)
        self.assertEqual(self.call(self.owner, "graph_schema")["relations"], ["使用"])
        self.assertEqual(self.call(self.owner, "graph_search_entities", query="周")["entities"][0]["name"], "周报")
        self.assertEqual(self.call(self.owner, "graph_neighbors", entity="周报")["count"], 1)
        self.assertEqual(self.call(self.owner, "graph_traverse", start="周报")["paths"][0]["nodes"], ["周报", "Word"])
        # 团队资料同队成员都能读；其他项目看不到。
        self.assertEqual(self.call(self.other, "graph_schema")["relations"], ["使用"])

        retired = self.call(self.owner, "workspace_inspect", path=".")
        self.assertIn("note", retired)

    def call(self, token: str, name: str, **args) -> dict:
        return mcp_call(self.transport, token, self.session(token), name, args)

    def denied(self, token: str, name: str, **args) -> None:
        result = post(self.transport, token, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }, self.session(token))["result"]
        self.assertTrue(result.get("isError"), result)

    def test_team_catalogue_and_handshake_are_limited_to_available_operations(self) -> None:
        self.assertIn("核心库", handshake(self.transport, self.owner)["instructions"])
        tools = listed(self.transport, self.owner, self.session(self.owner))
        self.assertEqual({t["name"] for t in tools},
                         {"memory_save", "memory_save_batch", "memory_get", "memory_forget",
                          "memory_forget_topic", "conflict_list", "conflict_resolve", "memory_share",
                          "memory_import_conversation", "records_ingest", "evolution_ingest",
                          "evolution_run", "evolution_continue", "evolution_status", "dream_status",
                          "shortcut_list", "shortcut_invoke", "shortcut_create", "shortcut_update",
                          "shortcut_delete",
                          "memory_recall", "memory_brief", "session_checkpoint", "records_search",
                          "event_read", "term_lookup",
                          "kb_add_text", "kb_search", "kb_list_documents", "kb_count",
                          "db_import_records", "db_list_tables", "db_describe_table", "db_query_sql",
                          "graph_schema", "graph_search_entities", "graph_neighbors", "graph_traverse",
                          "graph_upsert_triples"})
        for term in ("summary", "dream_configure"):
            self.assertNotIn(term, json.dumps(tools))
        recall = next(t for t in tools if t["name"] == "memory_recall")
        self.assertIn("events", recall["inputSchema"]["properties"]["include"]["items"]["enum"])
        event_read = next(t for t in tools if t["name"] == "event_read")
        self.assertIn("单号", event_read["description"])
        save = next(t for t in tools if t["name"] == "memory_save")
        self.assertIn("evidence", save["inputSchema"]["properties"])
        self.assertIn("subject", save["inputSchema"]["properties"])
        self.assertNotIn("subject", TOOLS["memory_save"]["inputSchema"]["properties"])
        self.assertIn("evidence", TOOLS["memory_save"]["inputSchema"]["properties"])
        self.assertEqual(self.transport.handle("GET", "/admin/memories", {}, b"").status, 401)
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
        self.assertEqual(health()["core_version"], 7)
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

    def test_segment_grant_controls_get_search_and_each_evidence_reference(self) -> None:
        policy = self.transport.gate.store
        note, clip = self.call(self.owner, "records_ingest", project="A", records=[
            {"type": kind, "data": {"text": text}, "timestamp": "2026-01-02"}
            for kind, text in (("note", "海星验收笔记"), ("clipboard", "海星验收剪贴板"))
        ])["ids"]
        mid = self.call(self.owner, "memory_save", content="海星验收已完成", kind="fact",
                        project="A", evidence=[note, clip])["id"]
        policy.grant("alpha", "lisi", "zhangsan", projects=["A"], kinds=["note"])
        self.assertEqual(self.call(self.other, "memory_get", id=note)["item"]["sourceType"], "note")
        self.denied(self.other, "memory_get", id=mid)
        page = self.call(self.other, "memory_recall", query="海星验收")
        self.assertEqual([row["id"] for row in page["results"]], [note])
        # 连续复用李四已建立的 HTTP 会话，授权每次变更都要立即生效。
        for kinds, allowed in ((["fact"], []), (["fact", "note"], [note])):
            with self.subTest(kinds=kinds):
                policy.grant("alpha", "lisi", "zhangsan", projects=["A"], kinds=kinds)
                if allowed:
                    item = self.call(self.other, "memory_get", id=note)["item"]
                    self.assertEqual((item["sourceType"], item["content"]), ("note", "海星验收笔记"))
                else:
                    self.denied(self.other, "memory_get", id=note)
                self.denied(self.other, "memory_get", id=clip)
                search = self.call(self.other, "records_search", query="海星验收")
                self.assertEqual([r["id"] for r in search["results"]], allowed)
                page = self.call(self.other, "memory_recall", query="海星验收")
                hit, = page["memories"]
                self.assertEqual((hit["id"], hit["evidenceIds"]), (mid, allowed))
                self.assertEqual([e["source_ref"] for e in hit["evidence"]], allowed)
                self.assertEqual([r["id"] for r in page["segments"]], allowed)
                self.assertNotIn(clip, json.dumps(page))
                self.assertNotIn("剪贴板", json.dumps(page, ensure_ascii=False))
                item = self.call(self.other, "memory_get", id=mid)["item"]
                self.assertEqual([e["source_ref"] for e in item.get("evidence", [])], allowed)
        policy.revoke_grant("alpha", "lisi", "zhangsan")
        self.denied(self.other, "memory_get", id=note)
        self.denied(self.other, "memory_get", id=mid)
        self.assertFalse(self.call(self.other, "memory_recall", query="海星验收")["results"])

    def test_checkpoint_owner_only_even_with_unlimited_grant_and_after_project_revocation(self) -> None:
        policy = self.transport.gate.store
        policy.set_projects("alpha", {"A": {"members": ["zhangsan", "lisi"]}})
        policy.grant("alpha", "lisi", "zhangsan")
        args = {"session_key": "same", "project": "A"}
        ref = self.call(self.owner, "session_checkpoint", note="白鹭交接仅本人可见", **args)["id"]
        mid = self.call(self.owner, "memory_save", project="A", content="白鹭项目确认", evidence=[ref])["id"]

        def latest(token: str) -> list[dict]:
            return self.call(token, "memory_brief", sections=["session"], **args)["sections"]["session"]["items"]

        self.assertEqual(latest(self.owner)[0]["id"], ref)
        self.assertEqual(self.call(self.owner, "memory_get", id=ref)["item"]["id"], ref)
        self.assertEqual(self.call(self.owner, "memory_get", id=mid)["item"]["evidence"][0]["source_ref"], ref)
        for role, token in (("member", self.other), ("admin", self.admin)):
            with self.subTest(role=role):
                self.assertFalse(latest(token))
                self.assertFalse(self.call(token, "memory_get", id=ref)["found"])
                self.assertFalse(self.call(token, "records_search", query="白鹭交接", **args)["results"])
                page = self.call(token, "memory_recall", query="白鹭", project="A")
                self.assertEqual([m["id"] for m in page["memories"]], [mid])
                self.assertNotIn(ref, json.dumps(page))
                self.assertFalse(self.call(token, "memory_get", id=mid)["item"].get("evidence"))
        policy.set_projects("alpha", {"A": {"members": ["lisi"]}})
        self.assertFalse(latest(self.owner))
        self.denied(self.owner, "memory_get", id=ref)
        self.denied(self.owner, "memory_forget", id=ref)
        self.assertFalse(self.call(self.owner, "memory_recall", query="白鹭", project="*")["results"])

    def test_admin_search_audit_counts_private_hits_without_text(self) -> None:
        self.session(self.admin)
        for token in (self.owner, self.other):
            self.call(token, "records_ingest", records=[
                {"type": "note", "data": {"text": "青松轮班原话"}, "timestamp": "2026-01-02"},
            ])
        self.call(self.owner, "memory_save", kind="decision", content="青松轮班安排")
        for tool in ("records_search", "memory_recall"):
            self.call(self.admin, tool, query="青松轮班")
        self.call(self.admin, "memory_brief")
        path = self.db.with_name("audit.jsonl")
        self.assertTrue(verify_audit_log(path)[0])
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertNotIn("青松轮班", json.dumps(rows, ensure_ascii=False))
        self.assertEqual([(r["reader"], r["tool"], r["subjects"]) for r in rows
                          if r.get("action") == "admin.read_private"], [
            ("boss", "records_search", {"zhangsan": 1, "lisi": 1}),
            ("boss", "memory_recall", {"zhangsan": 2, "lisi": 1}),
            ("boss", "memory_brief", {"zhangsan": 1}),
        ])

    def test_cross_team_recall_scopes_roles_and_shares_one_budget(self) -> None:
        cross = self.issue("zhangsan", wss=["alpha", "beta"], roles={"beta": "admin"})
        for team in ("alpha", "beta"):
            ref, = self.call(cross, "records_ingest", team=team, records=[
                {"type": "note", "data": {"text": "北斗复核原话"}, "timestamp": "2026-01-02"},
            ])["ids"]
            self.call(cross, "memory_save", team=team, kind="decision", content="北斗复核决定", evidence=[ref])
            self.call(self.issue("lisi", ws=team), "memory_save", kind="decision", content="北斗复核私事")
        full = self.call(cross, "memory_recall", query="北斗复核", team="*")
        self.assertCountEqual([(m["team"], m["person"]) for m in full["memories"]], [
            ("alpha", "zhangsan"), ("beta", "zhangsan"), ("beta", "lisi"),
        ])
        refs = {s["team"]: s["id"] for s in full["segments"]}
        self.assertEqual(set(refs), {"alpha", "beta"})
        for hit in full["memories"]:
            if hit["person"] == "zhangsan":
                self.assertEqual(hit["evidence"][0]["source_ref"], refs[hit["team"]])
        page = self.call(cross, "memory_recall", query="北斗复核", budget=21)
        self.assertEqual(page["results"], page["memories"] + page["segments"])
        used = sum(len(row["content"]) for row in page["results"])
        used += sum(len(q["quote"]) for row in page["memories"] for q in row["evidence"])
        self.assertEqual((used, page["chars"], page["budget"]), (21, 21, 21))
        self.assertTrue(page["hasMore"])
        notes = self.call(cross, "records_search", query="北斗复核", budget=8)
        self.assertEqual([row["team"] for row in notes["results"]], ["alpha", "beta"])
        self.assertEqual(sum(len(r["content"]) for r in notes["results"]), 8)
        brief = self.call(cross, "memory_brief", sections=["member"], budget={"member": 8})
        block = brief["sections"]["member"]
        self.assertEqual(block["chars"], 8)
        self.assertTrue(block["truncated"])
        self.assertEqual([m["person"] for m in block["items"]], ["zhangsan", "zhangsan"])
        self.denied(cross, "memory_save", team="gamma", content="无权写入")
        self.assertFalse((self.storage / "gamma").exists())
        self.assertFalse(list(self.storage.rglob("memory.db")))
        self.denied(cross, "event_read", key="北斗", team="*")

    def test_cross_team_event_blocks_are_merged_and_labelled(self) -> None:
        cross = self.issue("zhangsan", wss=["alpha", "beta"])
        refs = {}
        for team in ("alpha", "beta"):
            refs[team], = self.call(cross, "records_ingest", team=team, records=[
                {"type": "note", "data": {"text": f"订单号 X10001 {team} 已受理"}, "timestamp": "2026-01-02"},
            ])["ids"]
        # 事件块按团队交错合并并标出来源；event_read 一次只读一个团队。
        for tool in ("memory_recall", "records_search"):
            page = self.call(cross, tool, query="X10001", team="*", include=["events"])
            self.assertCountEqual([(e["team"], e["memberCount"], [m["id"] for m in e["members"]]) for e in page["events"]],
                                  [(team, 1, [ref]) for team, ref in refs.items()])
        # 多团队令牌指定一个团队时仍带 team 标记，与其他结果一致。
        for tool in ("memory_recall", "records_search"):
            page = self.call(cross, tool, query="X10001", team="beta", include=["events"])
            self.assertEqual([(e["team"], [m["id"] for m in e["members"]]) for e in page["events"]],
                             [("beta", [refs["beta"]])])
        self.assertEqual(len(self.call(cross, "event_read", key="X10001")["events"]), 1)

    def test_admin_terms_live_in_the_team_library_and_feed_every_role(self) -> None:
        def request(method: str, route: str, data: dict | None = None, token: str = ADMIN_TOKEN, status: int = 200) -> dict:
            body = b"" if data is None else json.dumps(data).encode()
            result = self.transport.handle(method, route, {
                "Authorization": "Bearer " + token, "Content-Length": str(len(body)),
                "Content-Type": "application/json",
            }, body)
            self.assertEqual(result.status, status, result.body)
            return json.loads(result.body)

        headers = {"Authorization": "Bearer " + ADMIN_TOKEN}
        # 核心模式的管理接口读 core.db；成员令牌不能改术语。
        self.assertEqual(self.transport.handle("GET", "/admin/memories", headers, b"").status, 200)
        request("GET", "/admin/terms", token=self.owner, status=401)
        word = {"term": "仓库管理系统", "aliases": ["WMS", "仓管平台"], "english": "warehouse-management"}
        page = request("POST", "/admin/terms", {"workspace": "alpha", **word})
        item = page["items"][0]
        self.assertEqual((page["workspace"], page["written"], item["term"], item["english"]),
                         ("alpha", 1, word["term"], word["english"]))
        self.assertEqual(request("GET", "/admin/terms?workspace=alpha")["items"], [item])
        bot = self.issue("robot", role="team_bot")
        for token in (self.owner, self.other, bot):
            self.assertEqual(self.call(token, "term_lookup", text="使用 WMS")["terms"][0]["term"], word["term"])
            self.assertEqual(self.call(token, "term_lookup", list=True)["terms"],
                             [{"term": word["term"], "aliases": word["aliases"]}])
        # 成员写入的记忆按术语补标准词后，别的成员在获得授权时能用手里的说法查到。
        mid = self.call(self.owner, "memory_save", content="仓管平台升级完成")["id"]
        self.assertIn(mid, [m["id"] for m in self.call(self.admin, "memory_recall", query="WMS")["memories"]])
        self.call(self.owner, "records_ingest", records=[
            {"type": "note", "data": {"text": "WMS 明日停机"}, "timestamp": "2026-01-02"}])
        segment = self.call(self.admin, "records_search", query="仓库管理系统")["results"]
        self.assertEqual(len(segment), 1)
        self.assertIn("anchor", segment[0]["matchSource"].split("+"))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM mentions").fetchone()[0], 1)
        self.assertEqual(request("POST", "/admin/terms/delete", {"workspace": "alpha", "id": item["id"]})["written"], 1)
        self.assertFalse(self.call(bot, "term_lookup", text="WMS")["terms"])
        self.assertEqual(self.call(self.admin, "memory_recall", query="WMS")["memories"], [])
        self.assertFalse((self.storage / "beta").exists())
        self.assertFalse(list(self.storage.rglob("memory.db")))

    def test_events_expose_only_visible_members_and_keys(self) -> None:
        policy = self.transport.gate.store
        policy.set_projects("alpha", {"A": {"members": ["zhangsan", "lisi"]}, "B": {"members": ["zhangsan"]}})
        hidden, = self.call(self.owner, "records_ingest", project="B", records=[
            {"type": "note", "data": {"text": "订单号 M12345 运单号 H12345 紫檀内部备注"}, "timestamp": "2026-01-02"},
        ])["ids"]
        shown, = self.call(self.owner, "records_ingest", project="A", records=[
            {"type": "sms", "data": {"sender": "shop", "text": "订单号 M12345 已发货"}, "timestamp": "2026-01-03"},
        ])["ids"]
        handoff = self.call(self.owner, "session_checkpoint", session_key="s", project="A",
                            note="订单号 M12345 等李四回复")["id"]
        policy.grant("alpha", "lisi", "zhangsan", projects=["A"])
        page = self.call(self.other, "event_read", key="M12345")
        event, = page["events"]
        self.assertEqual((event["keys"], [m["id"] for m in event["members"]], event["memberCount"], event["project"]),
                         ([{"kind": "order_id", "value": "M12345"}], [shown], 1, "A"))
        for text in ("H12345", "紫檀", "等李四回复", hidden, handoff):
            self.assertNotIn(text, json.dumps(page, ensure_ascii=False))
        self.assertEqual(self.call(self.other, "event_read", key="H12345")["events"], [])
        page = self.call(self.other, "memory_recall", query="M12345", include=["segments", "events"])
        self.assertEqual(([row["id"] for row in page["results"]], [m["id"] for e in page["events"] for m in e["members"]]),
                         ([shown], [shown]))
        # 授权只含 note 时这条短信不可见，事件和它的单号都不出现。
        policy.grant("alpha", "lisi", "zhangsan", projects=["A"], kinds=["note"])
        self.assertEqual(self.call(self.other, "event_read", key="M12345")["events"], [])
        # 团队机器人只看团队层，成员的记录不属于它。
        self.assertEqual(self.call(self.issue("robot", role="team_bot"), "event_read", key="M12345")["events"], [])
        # 管理员看得到两个项目的成员，交接点仍只对本人可见；审计只记数量。
        page = self.call(self.admin, "event_read", key="M12345")
        event, = page["events"]
        self.assertEqual((event["memberCount"], [k["value"] for k in event["keys"]], event["project"]),
                         (2, ["M12345", "H12345"], ""))
        self.assertEqual(sorted(m["id"] for m in event["members"]), sorted([hidden, shown]))
        page = self.call(self.owner, "event_read", key="M12345")
        self.assertEqual(sorted(m["id"] for m in page["events"][0]["members"]), sorted([hidden, shown, handoff]))
        # 召回附带的事件块也计入审计：两条命中片段加事件里的两个成员。
        self.call(self.admin, "memory_recall", query="M12345", include=["segments", "events"])
        rows = [json.loads(line) for line in self.db.with_name("audit.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["reader"], r["tool"], r["subjects"]) for r in rows if r.get("action") == "admin.read_private"],
                         [("boss", "event_read", {"zhangsan": 2}), ("boss", "memory_recall", {"zhangsan": 4})])
        self.assertNotIn("紫檀", json.dumps(rows, ensure_ascii=False))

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
