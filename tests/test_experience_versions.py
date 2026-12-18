"""修订、发布与回滚在同一库内保留历史。"""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from test_device_awareness import ADMIN_TOKEN, PERSONAL_TOKEN, isolated_env, make_server, mcp_call, mcp_init
from test_experience_skills import SUMMARY, CREATE, DRAFT, REVISE, REVISED_DRAFT, skills_of
from test_materials import team
from test_model_failures import FlakyLLM
from linkeemem import admin_data, experience_skills
from linkeemem.http_transport import HttpTransport


def rollback(transport, token, item_id, workspace="alpha"):
    body = json.dumps({"workspace": workspace, "id": item_id}).encode()
    return transport.handle(
        "POST", "/admin/experiences/rollback",
        {"Authorization": f"Bearer {token}", "Content-Length": str(len(body)), "Content-Type": "application/json"}, body,
    )


class ExperienceVersionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LINKEE_DREAM_SCORE": "0"}))

    def test_two_revisions_restore_previous_publication(self):
        with team([SUMMARY, CREATE, DRAFT]) as world:
            sid = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})

            def settle(key):
                answer = mcp_call(world.transport, world.member, sid, "evolution_run",
                                  {"sessionKey": key, "messages": [{"role": "user", "content": "帮我部署服务"}]})
                item = answer["outcome"]
                admin_data.approve_experience("alpha", item["id"])
                return item

            first = settle("first")
            self.assertEqual(first["version"], "1.0.0")
            second_decision = {**json.loads(REVISE % first["id"]), "upgradeType": "minor", "changeSummary": "先检查端口"}
            world.server.evolution.llm.script = [SUMMARY, json.dumps(second_decision), REVISED_DRAFT]
            second = settle("second")
            self.assertEqual(second["version"], "1.1.0")
            self.assertEqual(admin_data.get_experience("alpha", second["id"])["changeSummary"], "先检查端口")
            third_decision = {**json.loads(REVISE % second["id"]), "upgradeType": "major", "changeSummary": "改变顺序"}
            world.server.evolution.llm.script = [SUMMARY, json.dumps(third_decision), DRAFT.replace("先迁移", "先验证")]
            third = settle("third")
            self.assertEqual(third["version"], "2.0.0")
            self.assertTrue(admin_data.get_experience("alpha", third["id"])["canRollback"])
            marker = skills_of(world.root / "memory") / "deploy-service" / "SKILL.md"
            latest = marker.read_text("utf-8")
            self.assertIn('version: "2.0.0"', latest)
            self.assertEqual(rollback(world.transport, world.member, third["id"]).status, 401)
            self.assertEqual(rollback(world.transport, ADMIN_TOKEN, third["id"], "other").status, 400)
            with patch.object(experience_skills, "write_skill", side_effect=OSError("test")):
                self.assertEqual(rollback(world.transport, ADMIN_TOKEN, third["id"]).status, 400)
            self.assertEqual(marker.read_text("utf-8"), latest)
            self.assertEqual(admin_data.get_experience("alpha", third["id"])["recordStatus"], "active")
            reply = rollback(world.transport, ADMIN_TOKEN, third["id"])
            self.assertEqual(reply.status, 200, reply.body)
            self.assertEqual(json.loads(reply.body)["id"], second["id"])
            self.assertIn('version: "1.1.0"', marker.read_text("utf-8"))
            self.assertIn("先检查端口", marker.read_text("utf-8"))
            self.assertEqual(admin_data.get_experience("alpha", third["id"])["recordStatus"], "archived")
            restored = admin_data.get_experience("alpha", second["id"])
            self.assertEqual((restored["status"], restored["recordStatus"], restored["layer"]), ("approved", "active", "team"))
            self.assertEqual(rollback(world.transport, ADMIN_TOKEN, third["id"]).status, 400)

    def test_personal_rollback_preserves_opt_out_and_ignores_other_workspace(self):
        with isolated_env({"LINKEE_DREAM_SCORE": "0"}) as root:
            server = make_server(root, llm=FlakyLLM([SUMMARY, CREATE, DRAFT]))
            try:
                def settle(key):
                    return server.call_tool("evolution_run", {
                        "sessionKey": key, "messages": [{"role": "user", "content": "部署服务"}],
                    })["outcome"]
                first = settle("first")
                admin_data.approve_experience("shared", first["id"], publish_skill=False)
                server.evolution.llm.script = [SUMMARY, REVISE % first["id"], REVISED_DRAFT]
                revised = settle("second")
                self.assertEqual(revised["version"], "1.0.1")
                admin_data.approve_experience("shared", revised["id"])
                marker = skills_of(root / "memory", "shared") / "deploy-service" / "SKILL.md"
                self.assertTrue(marker.exists())
                reply = rollback(HttpTransport(server, PERSONAL_TOKEN, allow_mcp=False), PERSONAL_TOKEN, revised["id"])
                self.assertEqual(reply.status, 200, reply.body)
                self.assertEqual(json.loads(reply.body)["skill"], {"published": False, "skipped": True})
                self.assertFalse(marker.exists())
                self.assertFalse(admin_data.get_experience("shared", first["id"])["canRollback"])
            finally:
                server.evolution.close()
