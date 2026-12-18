"""用 MCP、管理 HTTP 和同一套临时库验证原始记录的权限与共享审批。"""
import json
import unittest
from test_device_awareness import ADMIN_TOKEN, admin_get, mcp_call, mcp_init
from test_materials import team


class RecordEntranceTests(unittest.TestCase):
    def test_private_record_checkpoint_share_and_archive(self):
        with team() as world:
            def call(token, name, **args):
                session = mcp_init(world.transport, token, {"name": "records-test", "version": "1"})
                return mcp_call(world.transport, token, session, name, args)
            def post(path, **args):
                response = world.transport.handle("POST", path, {"authorization": "Bearer " + ADMIN_TOKEN},
                                                  json.dumps({"workspace": "alpha", **args}).encode())
                self.assertEqual(response.status, 200, response.body)
                return json.loads(response.body)
            member = world.member
            other = world.issue("other")
            saved = call(member, "records_ingest", person="other", records=[{
                "type": "note", "timestamp": 1780000000000, "data": {"text": "海星合成联调验收"},
            }])
            rid, = saved["ids"]
            self.assertFalse(call(other, "records_search", query="海星合成联调验收")["results"])
            hits = call(member, "memory_recall", query="海星合成联调验收", include=["records"])["results"]
            self.assertEqual([r["id"] for r in hits], [rid])
            memory = call(member, "memory_save", content="项目交付周三", evidence=[
                {"source_kind": "record", "source_ref": rid}])
            share = call(member, "memory_share", id=memory["id"])
            self.assertEqual(share["status"], "pending")
            url = "/admin/shares?workspace=alpha"
            self.assertTrue(any(r["id"] == share["proposal"] for r in admin_get(world.transport, ADMIN_TOKEN, url)["shares"]))
            self.assertEqual(post("/admin/shares/approve", id=share["proposal"])["status"], "shared")
            checkpoint = call(member, "session_checkpoint", session_key="demo", note="明早复核")
            brief = call(member, "memory_brief", sections=["session"], session_key="demo")
            self.assertEqual(brief["sections"]["session"]["items"][0]["id"], checkpoint["id"])
            self.assertFalse(call(other, "memory_brief", sections=["session"], session_key="demo")["sections"]["session"]["items"])
            rows = admin_get(world.transport, ADMIN_TOKEN, "/admin/records?workspace=alpha&type=note")["records"]
            self.assertEqual([r["id"] for r in rows], [rid])
            self.assertEqual(post("/admin/records/archive", ids=[rid])["archived"], 1)
            self.assertFalse(call(member, "records_search", query="海星合成联调验收")["results"])
