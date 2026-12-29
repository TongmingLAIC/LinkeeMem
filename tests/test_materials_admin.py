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
