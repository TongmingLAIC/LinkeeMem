"""个人令牌只能评测启动库的经验，仍然不能操作团队资料。"""
from __future__ import annotations

import json
import unittest
from typing import Any

from test_compat_legacy import FIXTURE, legacy_app
from linkeemem.http_transport import HttpTransport
from linkeemem.auth import current_auth
from linkeemem.memory_port import current_profile


class PersonalExperienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(current_auth.reset, current_auth.set(None))
        self.addCleanup(current_profile.reset, current_profile.set(None))
        self.app, self.data = self.enterContext(legacy_app(FIXTURE))
        self.http = HttpTransport(self.app, "demo-test-token-0123", allow_mcp=False)

    def request(
        self, route: str, payload: dict[str, Any] | None = None, *, status: int = 200, token: bool = True,
    ) -> dict[str, Any]:
        body = json.dumps(payload).encode() if payload is not None else b""
        headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        if token:
            headers["Authorization"] = f"Bearer {self.http.token}"
        response = self.http.handle("POST" if payload is not None else "GET", route, headers, body)
        self.assertEqual(response.status, status, response.body)
        return json.loads(response.body)

    def test_edit_approve_and_search_skill_in_startup_library_only(self) -> None:
        listing = self.request("/admin/experiences?workspace=other")
        self.assertEqual(listing["workspace"], "shared")
        item = next(row for row in listing["items"] if row["status"] == "pending")
        scope = {"id": item["id"], "workspace": "other"}
        self.request("/admin/experiences/update", {**scope, "content": "先复核交付清单。", "name": "verify-handover"})
        path = f"/admin/experience?workspace=other&id={item['id']}"
        self.assertEqual(self.request(path)["content"], "先复核交付清单。")
        result = self.request("/admin/experiences/approve", scope)
        self.assertEqual(result["skill"], {"published": True, "name": "verify-handover"})
        self.assertEqual(self.request(path)["status"], "approved")
        op = self.app.call_tool("operation_begin", {"mode": "read", "pin_workspace": False})["operation_id"]
        try:
            hits = self.app.call_tool("skill_search", {"operation_id": op, "query": "复核交付清单"})
            self.assertIn("verify-handover", [r["name"] for r in hits["results"]])
        finally:
            self.app.call_tool("operation_close", {"operation_id": op})
        self.assertFalse((self.data / "memory/data/profiles/other").exists())

    def test_reject_without_publication_and_approve_without_skill(self) -> None:
        listing = self.request("/admin/experiences")
        first, second = [row["id"] for row in listing["items"] if row["status"] == "pending"]
        rejected = self.request("/admin/experiences/reject", {"id": first, "workspace": "other"})
        self.assertEqual(rejected["recordStatus"], "archived")
        self.request("/admin/experiences/approve", {"id": first}, status=400)
        approved = self.request("/admin/experiences/approve", {"id": second, "publishSkill": False})
        self.assertEqual(approved["skill"], {"published": False, "skipped": True})
        self.assertEqual(approved["status"], "approved")

    def test_admin_token_still_required_and_materials_remain_hidden(self) -> None:
        for path in ("/admin/experience", "/admin/experiences"):
            self.request(path, status=401, token=False)
        for action in ("approve", "update", "reject"):
            self.request(f"/admin/experiences/{action}", {}, status=401, token=False)
        self.request("/admin/materials", status=404)
        self.request("/admin/materials/withdraw", {}, status=404)

    def test_health_version_is_public(self) -> None:
        health = self.request("/health", token=False)
        self.assertRegex(health["version"], r"^\d+\.\d+\.\d+")
        self.assertGreaterEqual(health["fusion_version"], 1)
        self.assertEqual(health["read_only_libraries"], [])
