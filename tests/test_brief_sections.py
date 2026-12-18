"""分区简报、管理员置顶与分层配额端到端测试。"""
from __future__ import annotations

import json
import unittest
from typing import Any

from test_device_awareness import ADMIN_TOKEN, admin_get, mcp_call, mcp_init
from test_materials import team
from linkeemem.settings_store import QUOTA, library_setting


class BriefSectionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.world = self.enterContext(team())

    def call(self, token: str, name: str, **args: Any) -> dict:
        session = mcp_init(self.world.transport, token, {"name": "tester", "version": "1"})
        return mcp_call(self.world.transport, token, session, name, args)

    def post(self, route: str, args: dict, token: str = ADMIN_TOKEN, status: int = 200) -> dict:
        body = json.dumps({"workspace": "alpha", **args}).encode()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Content-Length": str(len(body))}
        response = self.world.transport.handle("POST", route, headers, body)
        self.assertEqual(response.status, status, response.body)
        return json.loads(response.body)

    def test_settings_validate_isolate_and_require_admin(self) -> None:
        self.post("/admin/settings", {"settings": {QUOTA: 1}}, token=self.world.member, status=401)
        get = admin_get(self.world.transport, ADMIN_TOKEN, "/admin/settings?workspace=alpha")
        self.assertEqual(get["configured"], [])
        self.assertEqual(get["settings"][QUOTA], 0.5)
        result = self.post("/admin/settings", {"settings": {QUOTA: -1, "enabled": False}})
        self.assertIn("note", result)
        self.assertEqual(result["ignored"], ["enabled"])
        self.assertEqual(library_setting("alpha", QUOTA, None), 0)
        self.assertIsNone(library_setting("beta", QUOTA, None))
        self.post("/admin/settings", {"settings": {QUOTA: "oops"}})
        self.assertEqual(library_setting("alpha", QUOTA, None), 0.5)
        self.post("/admin/settings", {"workspace": "../x", "settings": {QUOTA: 1}}, status=400)

    def test_explicit_quota_precedes_top_k_and_team_can_backfill(self) -> None:
        for n in range(2):
            self.call(self.world.member, "memory_save", content=f"海星演练个人{n}号", kind="decision")
        for n in range(5):
            self.call(self.world.admin, "memory_save", content=f"海星演练团队{n}号", kind="decision", layer="team")
        args = {"query": "海星演练", "top_k": 4}
        self.assertEqual(self.call(self.world.member, "memory_recall", **args)["quota"]["team"], 4)
        self.post("/admin/settings", {"settings": {QUOTA: 0.25}})
        result = self.call(self.world.member, "memory_recall", **args)
        self.assertEqual(result["quota"], {"member": 2, "team": 2})
        self.assertTrue(result["hasMore"])
        self.assertEqual(self.call(self.world.member, "memory_recall", **args, layer="team")["quota"]["team"], 4)
        self.assertEqual(self.call(self.world.member, "memory_recall", query="海星演练", top_k=3)["quota"]["team"], 1)

    def test_pin_sort_independent_budgets_and_visibility(self) -> None:
        self.call(self.world.member, "memory_save", content="个人偏好", kind="preference")
        self.call(self.world.issue("other"), "memory_save", content="不可见", kind="decision")
        first = self.call(self.world.admin, "memory_save", content="最早的团队决定", kind="decision", layer="team")
        self.call(self.world.admin, "memory_save", content="支持数最多", kind="fact",
                  layer="team", metadata={"support": 3})
        self.call(self.world.admin, "memory_save", content="最新团队流程", kind="workflow", layer="team")
        pin = {"id": first["id"], "pinned": True}
        self.post("/admin/memories/pin", pin, token=self.world.member, status=401)
        self.assertTrue(self.post("/admin/memories/pin", pin)["pinned"])
        listing = admin_get(self.world.transport, ADMIN_TOKEN, "/admin/memories?workspace=alpha")
        self.assertEqual([item["id"] for item in listing["items"] if item["pinned"]], [first["id"]])
        old = self.call(self.world.member, "memory_brief", limit=2)
        self.assertNotIn("sections", old)
        result = self.call(self.world.member, "memory_brief", sections=["team", "member", "session"], limit=2,
                           budget={"member": 3})
        self.assertEqual(result["results"], old["results"])
        groups = result["sections"]
        self.assertEqual([row["content"] for row in groups["team"]["items"]], ["最早的团队决定", "支持数最多"])
        self.assertTrue(groups["team"]["truncated"])
        self.assertEqual(groups["member"]["chars"], 3)
        self.assertEqual(groups["member"]["items"][0]["content"], "个人…")
        self.assertTrue(groups["member"]["truncated"])
        self.assertFalse(groups["session"]["items"])
        self.post("/admin/memories/pin", {"id": first["id"], "pinned": False})
        updated = self.call(self.world.member, "memory_brief", sections=["team", "member", "bad"],
                            budget={"team": 9000, "member": 0})
        self.assertIn("budget.team", updated["note"])
        self.assertEqual(updated["sections"]["team"]["items"][0]["content"], "支持数最多")
        self.assertEqual(updated["sections"]["member"], {"items": [], "chars": 0, "truncated": True})
        bot = self.call(self.world.issue("bot", "team_bot"), "memory_brief", sections=["member"])
        self.assertFalse(bot["sections"]["member"]["items"])


class PersonalSettingsTests(unittest.TestCase):
    def test_personal_token_cannot_switch_library(self) -> None:
        from test_compat_legacy import FIXTURE, legacy_app
        from linkeemem.http_transport import HttpTransport

        with legacy_app(FIXTURE) as (server, _):
            transport = HttpTransport(server, "demo-shared-token-only", allow_mcp=False)
            token = transport.token
            settings = admin_get(transport, token, "/admin/settings?workspace=other")
            self.assertEqual(settings["workspace"], "shared")
            request = {"workspace": "other", "settings": {QUOTA: 0.65}}
            body = json.dumps(request).encode()
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                       "Content-Length": str(len(body))}
            result = transport.handle("POST", "/admin/settings", headers, body)
            self.assertEqual(result.status, 200)
            self.assertEqual(library_setting("shared", QUOTA, None), 0.65)
            self.assertIsNone(library_setting("other", QUOTA, None))
            item = admin_get(transport, token, "/admin/memories?workspace=shared")["items"][0]
            body = json.dumps({"workspace": "other", "id": item["id"], "pinned": True}).encode()
            headers["Content-Length"] = str(len(body))
            result = transport.handle("POST", "/admin/memories/pin", headers, body)
            self.assertEqual(result.status, 200)
            self.assertEqual(json.loads(result.body)["workspace"], "shared")
