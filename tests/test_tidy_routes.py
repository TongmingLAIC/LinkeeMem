"""通过真实的工具分发和管理路由验证冲突裁决、证据与撤回。"""

from __future__ import annotations

import json
import os
import time
import unittest
from contextlib import closing
from unittest.mock import patch
from urllib.parse import urlencode

from test_device_awareness import ADMIN_TOKEN
from test_materials import team
from linkeemem import lifecycle, records, tidy
from linkeemem.admin_data import memory_database, set_memory_status
from linkeemem.evidence import insert_evidence
from linkeemem.http_transport import HttpTransport
from linkeemem.proposals import detect_write


class TidyRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.world = self.enterContext(team())
        self.app = self.world.server
        self.addCleanup(self.app.close)
        self.transport = self.world.transport
        self.profile = "alpha"

    def request(
        self, path: str, token: str = ADMIN_TOKEN, *, body: dict | None = None, status: int = 200, **query
    ) -> dict:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        data = b"" if body is None else json.dumps(body).encode()
        headers["Content-Length"] = str(len(data))
        response = self.transport.handle(
            "GET" if body is None else "POST", "/admin/" + path + "?" + urlencode(query), headers, data
        )
        self.assertEqual(response.status, status, response.body)
        return json.loads(response.body)

    def conflict(self, person: str, layer: str = "member", project: str = "") -> tuple[list[str], str]:
        ids = self.app.call_tool(
            "memory_save_batch",
            {
                "person": person,
                "layer": layer,
                "project": project,
                "items": [{"content": "仓储预算500元"}, {"content": "仓储预算700元用于新增耗材和运输"}],
            },
        )["ids"]
        for mid in ids:
            matches = detect_write(self.profile, mid)
            if matches:
                return ids, matches[0]["id"]
        self.fail("合成数据未产生冲突单")

    def test_local_console_and_tools_agree_after_undo(self) -> None:
        self.enterContext(patch.dict(os.environ, {"LINKEE_DEFAULT_PERSON": "alice"}))
        token = "personal-demo-token"
        self.transport = HttpTransport(self.app, token, allow_mcp=False)
        ids, pid = self.conflict("alice")
        self.conflict("other")
        self.request("conflicts", "invalid", status=401)
        self.request("departures/export", token, status=404)
        self.assertEqual([p["id"] for p in self.request("conflicts", token)["items"]], [pid])
        self.assertEqual(self.request("conflicts/stats", token)["open"], 1)
        call = self.app.call_tool
        self.assertEqual(call("conflict_list", {})["items"][0]["id"], pid)
        call("conflict_resolve", {"id": pid, "action": "pick", "winner": ids[0]})
        query = {"query": "仓储预算"}
        self.assertEqual([r["id"] for r in call("memory_recall", query)["results"] if r["id"] in ids], ids[:1])
        self.assertEqual(call("memory_brief", {})["notices"][0]["memory"], ids[1])
        self.assertNotIn("notices", call("memory_brief", {}))
        self.request("conflicts/undo", token, body={"id": pid})
        self.assertEqual(self.request("conflicts", token)["items"][0]["status"], "open")
        (reopened,) = call("conflict_list", {})["items"]
        self.assertNotEqual(reopened["id"], pid)
        self.assertEqual(call("conflict_list", {"status": "undone"})["items"][0]["id"], pid)
        hits = [r for r in call("memory_recall", query)["results"] if r["id"] in ids]
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(r["conflict"]["id"] == reopened["id"] for r in hits))
        preview = call("memory_forget_topic", {"query": "仓储预算", "dry_run": "false"})
        self.assertIn("note", preview)
        self.assertEqual({r["id"] for r in preview["items"]}, set(ids))

    def test_project_owner_and_private_sources(self) -> None:
        self.transport.gate.store.set_projects("alpha", {"A": {"owner": "zhangsan", "members": ["lisi"]}})
        ids, pid = self.conflict("team", "team", "A")
        secret = "synthetic private evidence"
        mid = self.app.memory.save_records(items=[{"content": secret}], person="lisi")["ids"][0]
        rid = records.ingest(
            "alpha", [{"type": "note", "timestamp": 1000, "data": {"text": "synthetic note"}}], person="lisi"
        )["ids"][0]
        with closing(tidy._db("alpha")) as db, db:
            insert_evidence(
                db,
                ids[0],
                [{"source_kind": "memory", "source_ref": mid}, {"source_kind": "record", "source_ref": rid}],
                time.time(),
            )
        self.request("conflict", self.world.member, id=pid, project="A", workspace="other", status=403)
        self.request("conflicts/stats", self.world.member, status=403)
        self.request("tidy/status", self.world.member, status=401)
        self.request("conflicts", self.world.issue("bot", "team_bot"), status=403)
        self.assertEqual(self.request("conflicts", self.world.issue("lisi"), project="A")["items"], [])
        detail = self.request("conflict", id=pid)
        evidence = [e["text"] for row in detail["items"] for e in row["evidence"]]
        self.assertCountEqual(evidence, [secret, "synthetic note"])
        audit = memory_database("alpha").with_name("audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("admin.read_private", audit)
        self.assertIn("lisi", audit)
        self.assertNotIn(secret, audit)
        self.request("conflicts/resolve", body={"id": pid, "action": "assign", "to": "zhangsan"})
        owner_view = self.request("conflict", self.world.member, project="A", id=pid)
        self.assertEqual(owner_view["payload"]["assignedTo"], "zhangsan")
        self.assertFalse(any(r["evidence"] for r in owner_view["items"]))
        merged = self.request(
            "conflicts/resolve",
            self.world.member,
            body={"id": pid, "project": "A", "action": "merge", "content": "仓储预算另行确认"},
        )
        with closing(tidy._db("alpha")) as db:
            self.assertEqual(len(tidy._evidence(db, merged["id"])), 2)
        self.request("conflicts/undo", body={"id": pid})
        with closing(tidy._db("alpha")) as db:
            self.assertEqual(len(tidy._evidence(db, ids[0])), 2)
            self.assertFalse(tidy._memories(db, [merged["id"]]))

    def test_support_sort_scope_and_dismissal(self) -> None:
        self.conflict("other")
        ids, pid = self.conflict("zhangsan")
        with closing(tidy._db("alpha")) as db, db:
            db.execute("UPDATE memory_v2 SET metadata=json_set(metadata,'$.support',4) WHERE id=?", (ids[0],))
        self.assertEqual(self.request("conflicts", sort="support", limit=1)["items"][0]["id"], pid)
        payload = self.request("conflict", self.world.member, id=pid)["payload"]
        self.assertEqual(payload["suggestion"]["winner"], ids[0])
        scopes = {k: {"between": [100, 200] if payload[k] == ids[0] else [100, 4102444800]} for k in ("a", "b")}
        self.request("conflicts/resolve", self.world.member, body={"id": pid, "action": "scope", "scopes": scopes})
        self.assertFalse(detect_write("alpha", payload["a"]))
        hits = self.app.call_tool("memory_recall", {"query": "仓储预算500元", "person": "zhangsan"})["results"]
        # 时间范围已过的那条不再被召回（有效期规则），但 memory_get 仍可读；仍在窗口内的照常召回。
        self.assertEqual([h["id"] for h in hits], [ids[1]])
        self.assertTrue(self.app.call_tool("memory_get", {"id": ids[0]})["found"])
        self.request("conflicts/undo", self.world.member, body={"id": pid})
        (pending,) = self.request("conflicts", self.world.member)["items"]
        self.request("conflicts/dismiss", self.world.member, body={"id": pending["id"]})
        self.assertFalse(detect_write("alpha", ids[1]))
        self.assertFalse(self.request("conflicts", self.world.member)["items"])

    def test_manual_archive_after_restore_does_not_inherit_purge(self) -> None:
        ids, pid = self.conflict("zhangsan")
        self.request("conflicts/resolve", self.world.member, body={"id": pid, "action": "pick", "winner": ids[0]})
        set_memory_status("alpha", ids[1], "active")
        set_memory_status("alpha", ids[1], "archived")
        self.assertEqual(lifecycle.sweep("alpha", now=time.time() + 31 * 86400)["purged"], 0)
        self.request("conflicts/undo", body={"id": pid}, status=400)
