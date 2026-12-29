"""管理端资料上传、编辑、删除与工具档位发现。

核心引擎下：文档/表格/图谱可以通过管理接口和 MCP 上传工具写入、编辑、删除；
精简档通过 tool_search 仍能发现全部可用工具，只写入角色有独立的导入工具清单。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import ADMIN_TOKEN, isolated_env, mcp_call, mcp_init  # noqa: E402
from test_memory_brief import listed, post  # noqa: E402

from linkeemem.auth import AccessGate, AccessStore, generate_keypair, sign_rs256  # noqa: E402
from linkeemem.http_transport import HttpTransport  # noqa: E402
from linkeemem.server import build_app  # noqa: E402


class MaterialsAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.key, _, cls.pem = generate_keypair()

    def issue(self, person: str, role: str = "member") -> str:
        now = int(time.time())
        return sign_rs256(self.key, {
            "sub": person, "ws": "alpha", "role": role, "client": "test",
            "jti": uuid.uuid4().hex, "iat": now, "exp": now + 3600,
        })

    def setUp(self) -> None:
        self.root = self.enterContext(isolated_env({"LINKEE_AUTH_PUBLIC_KEY": self.pem, "LINKEE_ADMIN_TOKEN": ADMIN_TOKEN}))
        self.enterContext(patch.dict(os.environ, {
            "LINKEE_CORE": "core", "PYTHON_DOTENV_DISABLED": "1",
            "LINKEE_DEFAULT_TOOL_PROFILE": "compact", "LINKEE_TOOL_PROFILE": "compact",
        }))
        gate = AccessGate(self.key.public_key(), ADMIN_TOKEN, AccessStore.open(self.root / "policy.json"))
        self.server = build_app()
        self.addCleanup(self.server.evolution.close)
        self.addCleanup(self.server.close)
        self.transport = HttpTransport(self.server, "", gate=gate)
        self.member = self.issue("zhangsan")
        self.ingestor = self.issue("collector", "ingestor")
        self.sessions: dict[str, str] = {}

    def call(self, token: str, name: str, **args) -> dict:
        if token not in self.sessions:
            self.sessions[token] = mcp_init(self.transport, token, {"name": "admin-test", "version": "1"})
        return mcp_call(self.transport, token, self.sessions[token], name, args)

    def admin(self, method: str, route: str, payload: dict | None = None) -> dict:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        res = self.transport.handle(method, route, {
            "Authorization": f"Bearer {ADMIN_TOKEN}", "Content-Type": "application/json",
            "Content-Length": str(len(body)), "X-Operator": "tester",
        }, body)
        self.assertEqual(res.status, 200, res.body)
        return json.loads(res.body.decode("utf-8"))

    def test_kb_upload_edit_delete_and_audit(self) -> None:
        content = base64.b64encode("海星计划第一版：周五验收".encode("utf-8")).decode("ascii")
        uploaded = self.admin("POST", "/admin/kb/upload", {
            "workspace": "alpha", "filename": "海星计划.md", "contentBase64": content})
        self.assertEqual(uploaded["source"], "海星计划.md")
        backup = base64.b64encode("银河计划：年底上线".encode("utf-8")).decode("ascii")
        mcp_uploaded = self.call(self.member, "kb_add_upload", filename="银河计划.md", contentBase64=backup)
        self.assertEqual(mcp_uploaded["source"], "银河计划.md")
        self.assertGreaterEqual(uploaded["chunks_added"], 1)
        found = self.call(self.member, "kb_search", query="海星计划")
        self.assertEqual([hit["source"] for hit in found["results"] if hit["source"] == "海星计划.md"], ["海星计划.md"])
        self.assertTrue(any("周五验收" in hit["text"] for hit in found["results"]))
        detail = self.admin("GET", "/admin/kb/document?workspace=alpha&source=" + "海星计划.md")
        self.assertEqual(detail["source"], "海星计划.md")
        self.assertIn("周五验收", detail["text"])
        updated = self.admin("POST", "/admin/kb/document/update", {
            "workspace": "alpha", "source": "海星计划.md", "text": "海星计划第二版：周四验收"})
        self.assertGreaterEqual(updated["chunks_added"], 1)
        self.assertTrue(any("周四验收" in hit["text"] for hit in self.call(self.member, "kb_search", query="周四验收")["results"]))
        hits = self.call(self.member, "kb_search", query="周五验收")["results"]
        self.assertTrue(all("周五" not in hit["text"] for hit in hits))
        self.admin("POST", "/admin/kb/document/delete", {"workspace": "alpha", "source": "海星计划.md"})
        hits = self.call(self.member, "kb_search", query="海星计划")["results"]
        self.assertTrue(all(hit["source"] != "海星计划.md" for hit in hits))
        audit = self.admin("GET", "/admin/audit?workspace=alpha")
        actions = [item["action"] for item in audit["items"]]
        self.assertEqual(actions[:3], ["kb_delete", "kb_update", "kb_upload"])
        self.assertEqual(audit["items"][0]["operator"], "tester")

    def test_db_upload_row_edit_and_table_delete(self) -> None:
        csv_text = "name,amount\n甲,100\n乙,200\n"
        content = base64.b64encode(csv_text.encode("utf-8")).decode("ascii")
        uploaded = self.call(self.member, "db_import_upload", filename="报销表.csv", contentBase64=content)
        self.assertEqual(uploaded["imported"], 2)
        table = uploaded["tables"][0]["table"]
        self.assertEqual(table, "报销表")
        rows = self.admin("GET", f"/admin/db/rows?workspace=alpha&table={table}")
        self.assertEqual([row["name"] for row in rows["rows"]], ["甲", "乙"])
        first = rows["rows"][0]["_rowid"]
        self.admin("POST", "/admin/db/rows", {
            "workspace": "alpha", "table": table, "action": "update", "rowid": first, "values": {"amount": "150"}})
        queried = self.call(self.member, "db_query_sql", sql=f'SELECT amount FROM "{table}" WHERE name=\'甲\'')
        self.assertEqual(queried["rows"], [["150"]])
        self.admin("POST", "/admin/db/rows", {
            "workspace": "alpha", "table": table, "action": "delete", "rowid": first})
        queried = self.call(self.member, "db_query_sql", sql=f'SELECT count(*) FROM "{table}"')
        self.assertEqual(queried["rows"], [[1]])
        self.admin("POST", "/admin/db/table/delete", {"workspace": "alpha", "table": table})
        self.assertEqual(self.call(self.member, "db_list_tables")["tables"], [])

    def test_graph_triple_add_and_delete(self) -> None:
        added = self.admin("POST", "/admin/graph/triples", {
            "workspace": "alpha", "triples": [{"subject": "张三", "relation": "负责", "object": "验收"}]})
        self.assertEqual(added["upserted"], 1)
        graph = self.admin("GET", "/admin/graph?workspace=alpha&full=1")
        self.assertEqual(graph["edges"], 1)
        around = self.admin("GET", "/admin/graph?workspace=alpha&entity=张三")
        memory_id = around["around"]["edges"][0]["memoryId"]
        dropped = self.admin("POST", "/admin/graph/triples/delete", {"workspace": "alpha", "memoryId": memory_id})
        self.assertEqual(dropped["deleted"], 1)
        self.admin("POST", "/admin/graph/triples", {
            "workspace": "alpha", "triples": [{"subject": "张三", "relation": "负责", "object": "验收"}]})
        removed = self.admin("POST", "/admin/graph/entity/delete", {"workspace": "alpha", "entity": "张三"})
        self.assertEqual(removed["deleted"], 1)
        graph = self.admin("GET", "/admin/graph?workspace=alpha&full=1")
        self.assertEqual(graph["edges"], 0)

    def test_kb_versions_undo_and_recycle_bin(self) -> None:
        first = base64.b64encode("海星计划第一版：周五验收".encode("utf-8")).decode("ascii")
        uploaded = self.admin("POST", "/admin/kb/upload", {
            "workspace": "alpha", "filename": "海星计划.md", "contentBase64": first})
        updated = self.admin("POST", "/admin/kb/document/update", {
            "workspace": "alpha", "source": "海星计划.md", "text": "海星计划第二版：周四验收"})
        # 撤销更新：正文回到第一版
        undone = self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": updated["auditId"]})
        self.assertEqual(undone["undone"], updated["auditId"])
        detail = self.admin("GET", "/admin/kb/document?workspace=alpha&source=" + "海星计划.md")
        self.assertIn("周五验收", detail["text"])
        self.assertNotIn("周四验收", detail["text"])
        # 同一条不能撤销两次
        denied = self.transport.handle("POST", "/admin/audit/undo", {
            "Authorization": f"Bearer {ADMIN_TOKEN}", "Content-Type": "application/json",
            "Content-Length": "0"}, json.dumps({"workspace": "alpha", "auditId": updated["auditId"]}).encode())
        self.assertEqual(denied.status, 400)
        # 历史版本包含上传和更新两条，撤销过的不再可撤销
        versions = self.admin("GET", "/admin/kb/versions?workspace=alpha&source=" + "海星计划.md")
        by_id = {item["id"]: item for item in versions["versions"]}
        self.assertTrue(by_id[uploaded["auditId"]]["undoable"])
        self.assertFalse(by_id[updated["auditId"]]["undoable"])
        # 删除后进回收站，可从回收站恢复
        deleted = self.admin("POST", "/admin/kb/document/delete", {"workspace": "alpha", "source": "海星计划.md"})
        recycle = self.admin("GET", "/admin/recycle?workspace=alpha")
        self.assertEqual([(item["id"], item["kind"], item["name"]) for item in recycle["items"]],
                         [(deleted["auditId"], "kb", "海星计划.md")])
        self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": deleted["auditId"]})
        self.assertEqual(self.admin("GET", "/admin/recycle?workspace=alpha")["items"], [])
        detail = self.admin("GET", "/admin/kb/document?workspace=alpha&source=" + "海星计划.md")
        self.assertIn("周五验收", detail["text"])
        audit = self.admin("GET", "/admin/audit?workspace=alpha")["items"]
        self.assertEqual(audit[0]["action"], "undo_kb_delete")
        self.assertEqual(audit[0]["undoOf"], deleted["auditId"])
        self.assertEqual(audit[0]["operator"], "tester")

    def test_db_row_and_table_undo(self) -> None:
        content = base64.b64encode("name,amount\n甲,100\n乙,200\n".encode("utf-8")).decode("ascii")
        uploaded = self.call(self.member, "db_import_upload", filename="报销表.csv", contentBase64=content)
        table = uploaded["tables"][0]["table"]
        rows = self.admin("GET", f"/admin/db/rows?workspace=alpha&table={table}")["rows"]
        first = rows[0]["_rowid"]
        changed = self.admin("POST", "/admin/db/rows", {
            "workspace": "alpha", "table": table, "action": "update", "rowid": first, "values": {"amount": "150"}})
        self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": changed["auditId"]})
        queried = self.call(self.member, "db_query_sql", sql=f'SELECT amount FROM "{table}" WHERE name=\'甲\'')
        self.assertEqual(queried["rows"], [["100"]])
        added = self.admin("POST", "/admin/db/rows", {
            "workspace": "alpha", "table": table, "action": "insert", "records": [{"name": "丙", "amount": "300"}]})
        queried = self.call(self.member, "db_query_sql", sql=f'SELECT count(*) FROM "{table}"')
        self.assertEqual(queried["rows"], [[3]])
        self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": added["auditId"]})
        queried = self.call(self.member, "db_query_sql", sql=f'SELECT count(*) FROM "{table}"')
        self.assertEqual(queried["rows"], [[2]])
        deleted = self.admin("POST", "/admin/db/rows", {
            "workspace": "alpha", "table": table, "action": "delete", "rowid": first})
        self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": deleted["auditId"]})
        queried = self.call(self.member, "db_query_sql", sql=f'SELECT name FROM "{table}" WHERE amount=\'100\'')
        self.assertEqual(queried["rows"], [["甲"]])
        dropped = self.admin("POST", "/admin/db/table/delete", {"workspace": "alpha", "table": table})
        recycle = self.admin("GET", "/admin/recycle?workspace=alpha")["items"]
        self.assertEqual([(item["kind"], item["name"], item["rows"]) for item in recycle], [("db", table, 2)])
        self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": dropped["auditId"]})
        queried = self.call(self.member, "db_query_sql", sql=f'SELECT count(*) FROM "{table}"')
        self.assertEqual(queried["rows"], [[2]])
        # 管理端整表上传可整批撤销：上传前不存在的表被移除，已有的表数据不变
        extra = base64.b64encode("k,v\nx,1\n".encode("utf-8")).decode("ascii")
        batch = self.admin("POST", "/admin/db/upload", {
            "workspace": "alpha", "filename": "附加表.csv", "contentBase64": extra})
        self.assertIn("附加表", self.call(self.member, "db_list_tables")["tables"])
        self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": batch["auditId"]})
        self.assertNotIn("附加表", self.call(self.member, "db_list_tables")["tables"])
        self.assertIn(table, self.call(self.member, "db_list_tables")["tables"])

    def edges_around(self, entity: str) -> list:
        return (self.admin("GET", "/admin/graph?workspace=alpha&entity=" + entity).get("around") or {}).get("edges", [])

    def test_graph_entity_merge_and_undo(self) -> None:
        self.admin("POST", "/admin/graph/triples", {"workspace": "alpha", "triples": [
            {"subject": "老张三", "relation": "负责", "object": "验收"},
            {"subject": "老张三", "relation": "协作", "object": "老张三"},
        ]})
        merged = self.admin("POST", "/admin/graph/entity/merge", {
            "workspace": "alpha", "source": "老张三", "into": "张三"})
        self.assertEqual((merged["from"], merged["to"], merged["moved"]), ("老张三", "张三", 1))
        graph = self.admin("GET", "/admin/graph?workspace=alpha&full=1")
        self.assertEqual(graph["edges"], 1)
        self.assertEqual(len(self.edges_around("张三")), 1)
        self.assertEqual(self.edges_around("老张三"), [])
        self.admin("POST", "/admin/audit/undo", {"workspace": "alpha", "auditId": merged["auditId"]})
        self.assertEqual(self.edges_around("张三"), [])
        self.assertEqual(len(self.edges_around("老张三")), 1)

    def test_pending_materials_review_queue(self) -> None:
        self.admin("POST", "/admin/settings", {"workspace": "alpha", "settings": {"materials.review": True}})
        content = base64.b64encode("待审文档：新供应商名单".encode("utf-8")).decode("ascii")
        queued = self.call(self.member, "kb_add_upload", filename="供应商.md", contentBase64=content)
        self.assertTrue(queued["pending"])
        self.assertNotIn("source", queued)
        hits = self.call(self.member, "kb_search", query="新供应商")["results"]
        self.assertTrue(all(hit["source"] != "供应商.md" for hit in hits))
        pending = self.admin("GET", "/admin/materials/pending?workspace=alpha")["items"]
        self.assertEqual([(item["id"], item["kind"], item["filename"], item["person"]) for item in pending],
                         [(queued["id"], "kb", "供应商.md", "zhangsan")])
        approved = self.admin("POST", "/admin/materials/approve", {"workspace": "alpha", "id": queued["id"]})
        self.assertEqual(approved["status"], "approved")
        detail = self.admin("GET", "/admin/kb/document?workspace=alpha&source=" + "供应商.md")
        self.assertIn("新供应商名单", detail["text"])
        self.assertEqual(self.admin("GET", "/admin/materials/pending?workspace=alpha")["items"], [])
        csv_bytes = base64.b64encode("name,amount\n丁,400\n".encode("utf-8")).decode("ascii")
        queued_db = self.call(self.member, "db_import_upload", filename="预算.csv", contentBase64=csv_bytes)
        self.assertTrue(queued_db["pending"])
        rejected = self.admin("POST", "/admin/materials/reject", {
            "workspace": "alpha", "id": queued_db["id"], "reason": "来源不明"})
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(self.call(self.member, "db_list_tables")["tables"], [])
        # 管理员不受审核开关限制，直接写入
        direct = self.call(self.issue("boss", "admin"), "kb_add_upload", filename="管理员.md",
                           contentBase64=base64.b64encode("管理员直传".encode("utf-8")).decode("ascii"))
        self.assertNotIn("pending", direct)
        self.assertEqual(direct["source"], "管理员.md")

    def test_tool_search_and_ingestor_compact_profile(self) -> None:
        member_tools = {tool["name"] for tool in listed(self.transport, self.member, self.sessions.setdefault(
            self.member, mcp_init(self.transport, self.member, {"name": "admin-test", "version": "1"})))}
        self.assertIn("tool_search", member_tools)
        self.assertNotIn("kb_add_upload", member_tools)
        found = self.call(self.member, "tool_search", query="上传文档")
        names = [tool["name"] for tool in found["tools"]]
        self.assertIn("kb_add_upload", names)
        schema = next(tool for tool in found["tools"] if tool["name"] == "kb_add_upload")["inputSchema"]
        self.assertIn("contentBase64", schema["properties"])
        ingestor_session = mcp_init(self.transport, self.ingestor, {"name": "collector", "version": "1"})
        self.sessions[self.ingestor] = ingestor_session
        ingestor_tools = {tool["name"] for tool in listed(self.transport, self.ingestor, ingestor_session)}
        for name in ("kb_add_upload", "db_import_upload", "kb_add_text", "db_import_records", "tool_search"):
            self.assertIn(name, ingestor_tools)
        self.assertNotIn("memory_recall", ingestor_tools)


if __name__ == "__main__":
    unittest.main()
