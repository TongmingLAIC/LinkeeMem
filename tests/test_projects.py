"""项目和授权都应在排序前过滤，详情、简报和审计使用同一可见范围。"""
from __future__ import annotations

import json
import time
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from test_device_awareness import ADMIN_TOKEN, admin_get, mcp_call, mcp_init
from test_materials import team
from linkeemem.auth import AccessStore, AuthContext, current_project, resolve_project, visible_projects
from linkeemem.engine.capabilities.hooks.audit import verify_audit_log
from linkeemem.http_transport import HttpTransport


class ProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.world = self.enterContext(team())
        self.other = self.world.issue("lisi")
        self.projects = {"A": {"members": ["zhangsan"]}, "B": {"members": ["lisi"]}, "公用": {"members": []}}

    def call(self, token: str, name: str, **args: Any) -> dict:
        session = mcp_init(self.world.transport, token, {"name": "test", "version": "1"})
        return mcp_call(self.world.transport, token, session, name, args)

    def admin(self, route: str, args: dict, method: str = "PUT", token: str = ADMIN_TOKEN, status: int = 200) -> dict:
        raw = json.dumps({"workspace": "alpha", **args}).encode()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Content-Length": str(len(raw))}
        response = self.world.transport.handle(method, route, headers, raw)
        self.assertEqual(response.status, status, response.body)
        return json.loads(response.body)

    def test_priority_and_restricted_header(self) -> None:
        auth = AuthContext("alpha", "lisi", "member", "bot", frozenset(), "jti", proj="A", proj_any=True)
        headers = {"X-Linkee-Project": "B"}
        self.assertEqual(resolve_project({"project": "C"}, auth, headers), "C")
        self.assertEqual(resolve_project({}, auth, headers), "A")
        self.assertEqual(resolve_project({}, replace(auth, proj=""), headers), "B")
        self.assertEqual(resolve_project({}, replace(auth, proj="", proj_any=False), headers), "")
        self.assertEqual(resolve_project({}, None, headers), "B")
        bot = replace(auth, role="team_bot", scopes=frozenset({"memory_recall", "project:B"}))
        self.assertEqual(visible_projects(bot, None), ["", "B"])

    def test_admin_only_projects_and_persistence(self) -> None:
        projects = {"projects": self.projects}
        self.admin("/admin/projects", projects, token=self.world.member, status=401)
        self.admin("/admin/projects", {"projects": {"无效/项目": {}}}, status=400)
        self.admin("/admin/projects", projects)
        result = admin_get(self.world.transport, ADMIN_TOKEN, "/admin/projects?workspace=alpha")
        self.assertEqual(result["projects"]["A"]["members"], ["zhangsan"])
        self.assertEqual(AccessStore.open(self.world.root / "policy.json").projects("alpha"), result["projects"])
        personal = HttpTransport(self.world.server, "demo-personal-token", allow_mcp=False)
        response = personal.handle("GET", "/admin/projects", {"Authorization": "Bearer demo-personal-token"}, b"")
        self.assertEqual(response.status, 404)

    def test_project_filters_writes_recall_and_briefs(self) -> None:
        self.admin("/admin/projects", {"projects": self.projects})
        for project in ("A", "B", "公用", ""):
            self.call(self.world.admin, "memory_save", content=f"海星项目演练 {project} 条目", kind="decision",
                      project=project, layer="team")
        result = self.call(self.other, "memory_save", project="A", content="改写的个人资料", kind="decision")
        self.assertIn("无权", result["note"])
        self.assertEqual(self.call(self.other, "memory_get", id=result["id"])["item"]["project"], "")
        self.assertEqual(current_project.get(), "")
        for token, project in ((self.world.member, "A"), (self.other, "B")):
            rows = self.call(token, "memory_recall", query="海星项目演练", project="*")["results"]
            self.assertEqual({row["project"] for row in rows}, {project, "公用", ""})
            rows = self.call(token, "memory_recall", query="海星项目演练", project=[project])["results"]
            self.assertEqual({row["project"] for row in rows}, {project, ""})
            rows = self.call(token, "memory_brief", sections=["team"])["sections"]["team"]["items"]
            self.assertEqual({row["project"] for row in rows}, {project, "公用", ""})
        one = self.call(self.world.admin, "memory_save", content="相同正文", project="A", layer="team")
        two = self.call(self.world.admin, "memory_save", content="相同正文", project="B", layer="team")
        self.assertNotEqual(one["id"], two["id"])

    def test_scoped_grant_visible_to_both_people_expires_and_is_pruned(self) -> None:
        for project, kind in (("A", "decision"), ("A", "fact"), ("B", "decision")):
            self.call(self.world.member, "memory_save", content=f"授权演练 {project} {kind}", project=project, kind=kind)
        expires = int(time.time()) + 120
        grant = {"reader": "lisi", "subject": "zhangsan", "projects": ["A"], "kinds": ["decision"],
                 "expires_at": expires, "reason": "演练交接"}
        self.admin("/admin/grants", grant, "POST")
        self.assertEqual(self.call(self.world.member, "grants_list")["canReadMe"][0]["person"], "lisi")
        allowed = self.call(self.other, "grants_list")["iCanRead"][0]
        self.assertEqual((allowed["expiresAt"], allowed["projects"], allowed["reason"]), (expires, ["A"], "演练交接"))
        row, = self.call(self.other, "memory_recall", query="授权演练", top_k=1)["results"]
        self.assertEqual((row["project"], row["kind"]), ("A", "decision"))
        self.assertEqual(self.call(self.other, "memory_get", id=row["id"])["item"]["content"], row["content"])
        self.assertEqual(len(self.call(self.other, "memory_brief")["results"]), 1)
        with patch("linkeemem.auth.time.time", return_value=expires):
            self.assertIsNone(self.world.transport.gate.store.grant_scope("alpha", "lisi", "zhangsan"))
        self.assertEqual(self.call(self.other, "memory_recall", query="授权演练")["results"], [])
        self.assertFalse(AccessStore.open(self.world.root / "policy.json").snapshot()["grants"])

    def test_background_rechecks_grants_after_queuing(self) -> None:
        from linkeemem.memory_port import current_recall_scope

        store = self.world.transport.gate.store
        store.grant("alpha", "lisi", "zhangsan", projects=["A"], kinds=["fact"])
        service = self.world.server.evolution
        session = {"role": "member", "workspace": "alpha", "person": "lisi",
                   "visible_persons": json.dumps({"project": "A"})}
        scope, project = service._as_dream_actor(session, lambda: (current_recall_scope.get(), current_project.get()))
        self.assertEqual(project, "A")
        self.assertEqual(scope["member_scopes"]["zhangsan"]["kinds"], ["fact"])
        store.revoke_grant("alpha", "lisi", "zhangsan")
        scope = service._as_dream_actor(session, current_recall_scope.get)
        self.assertEqual(scope["member_persons"], ["lisi"])
        self.assertNotIn("member_scopes", scope)
        self.assertEqual(current_project.get(), "")

    def test_administrator_reads_are_chained_without_bodies(self) -> None:
        saved = self.call(self.world.member, "memory_save", content="个人书签演练内容")
        self.call(self.world.admin, "memory_recall", query="个人书签")
        self.call(self.world.admin, "memory_get", id=saved["id"])
        admin_get(self.world.transport, ADMIN_TOKEN, "/admin/memories?workspace=alpha")
        admin_get(self.world.transport, ADMIN_TOKEN, f"/admin/memory?workspace=alpha&id={saved['id']}")
        path = self.world.root / "memory" / "storage" / "alpha" / "audit.jsonl"
        events = [json.loads(line) for line in path.read_text("utf8").splitlines() if "admin.read_private" in line]
        self.assertEqual([row["tool"] for row in events], ["memory_recall", "memory_get", "/admin/memories", "/admin/memory"])
        for event in events:
            self.assertEqual(event["subjects"], {"zhangsan": 1})
            self.assertNotIn("个人书签", json.dumps(event, ensure_ascii=False))
        self.assertTrue(verify_audit_log(path)[0])
        view = admin_get(self.world.transport, ADMIN_TOKEN, "/admin/private-audit?workspace=alpha")
        self.assertEqual(len(view["items"]), 4)
        self.assertEqual(view["items"][0]["tool"], "/admin/memory")
        self.assertNotIn("个人书签", json.dumps(view, ensure_ascii=False))
