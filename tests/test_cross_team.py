"""跨团队令牌的权限、召回分发和写入路由，在临时库和进程内 MCP 上验证。"""
from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from typing import Any
from unittest.mock import patch

from test_device_awareness import ADMIN_TOKEN, isolated_env, make_server, mcp_call, mcp_init
from linkeemem.auth import (
    AccessGate, AccessStore, AuthError, contexts_for, current_access, current_auth, generate_keypair, sign_rs256,
)
from linkeemem.http_transport import HttpTransport
from linkeemem.server import _merge_teams


class CrossTeamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.key, _, cls.pem = generate_keypair()

    def setUp(self) -> None:
        root = self.enterContext(isolated_env({"LINKEE_AUTH_PUBLIC_KEY": self.pem, "LINKEE_ADMIN_TOKEN": ADMIN_TOKEN}))
        self.gate = AccessGate(self.key.public_key(), ADMIN_TOKEN, AccessStore.open(root / "policy.json"))
        self.server = make_server(root, profile="alpha")
        self.addCleanup(self.server.evolution.close)
        self.addCleanup(self.server._team_pool.shutdown)
        self.transport = HttpTransport(self.server, "", gate=self.gate)
        self.cross = self.issue(wss=["alpha", "beta", "ops"], roles={"ops": "admin"})

    def issue(self, **claims: Any) -> str:
        return sign_rs256(self.key, {"sub": "alice", "ws": "alpha", "exp": int(time.time()) + 3600,
                                     "jti": uuid.uuid4().hex, **claims})

    def call(self, signed: str, name: str, **args: Any) -> dict[str, Any]:
        session = mcp_init(self.transport, signed, {"name": "test", "version": "1"})
        return mcp_call(self.transport, signed, session, name, args)

    def bind(self, signed: str) -> None:
        self.addCleanup(current_auth.reset, current_auth.set(self.gate.verify(signed)))
        self.addCleanup(current_access.reset, current_access.set(self.gate.store))

    def test_claims_and_limits(self) -> None:
        malformed = [
            {"wss": ["beta"]}, {"wss": ["alpha", "alpha"]}, {"wss": "alpha"}, {"wss": []},
            {"wss": ["alpha", None]}, {"wss": ["alpha", "../beta"]}, {"wss": ["alpha", ["beta"]]},
            {"roles": {"alpha": "guest"}}, {"roles": {"alpha": {}}}, {"roles": {"beta": "admin"}},
            {"roles": "member"}, {"wss": ["alpha", *map(str, range(20))]},
        ]
        for keys in malformed:
            with self.subTest(keys=keys), self.assertRaises(AuthError):
                self.gate.verify(self.issue(**keys))
        verified = self.gate.verify(self.issue(wss=["alpha", *map(str, range(19))]))
        self.assertEqual(len(verified.workspaces), 20)
        self.assertEqual(len(contexts_for(verified)), 20)

    def test_scopes_stay_with_roles_even_when_default_role_is_admin(self) -> None:
        signed = self.issue(wss=["beta", "alpha", "ops"], role="member",
                            roles={"alpha": "admin", "ops": "ingestor"}, scopes=["*"])
        verified = self.gate.verify(signed)
        self.assertEqual(verified.role, "admin")
        beta, alpha, ops = contexts_for(verified)
        self.assertEqual([ctx.role for ctx in (beta, alpha, ops)], ["member", "admin", "ingestor"])
        self.assertTrue(alpha.allows("skill_upsert"))
        self.assertFalse(beta.allows("skill_upsert"))
        self.assertFalse(ops.allows("memory_recall"))
        self.assertTrue(ops.allows("memory_save"))
        self.assertEqual(beta.workspaces, ("beta",))
        restricted = self.gate.verify(self.issue(wss=["alpha", "beta"], roles={"beta": "admin"},
                                                 scopes=["memory_recall"]))
        for ctx in contexts_for(restricted):
            self.assertTrue(ctx.allows("memory_recall"))
            self.assertFalse(ctx.allows("memory_save"))

    def test_team_bot_device_does_not_make_another_teams_device_public(self) -> None:
        signed = self.issue(wss=["alpha", "beta"], roles={"alpha": "team_bot"}, device={"id": "shared-id"})
        bot, member = contexts_for(self.gate.verify(signed))
        self.assertEqual((bot.device.layer, member.device.layer), ("team", "member"))
        self.bind(signed)
        with self.assertRaisesRegex(PermissionError, "可写团队为 beta"):
            self.server.call_tool("memory_save", {"team": "alpha", "content": "拒绝"})

    def test_three_teams_recall_and_brief_follow_visibility(self) -> None:
        for team in ("alpha", "beta", "ops"):
            self.call(self.cross, "memory_save", team=team, content=f"演练记录 {team} 个人", kind="decision")
            self.call(self.issue(ws=team, sub="bob"), "memory_save",
                      content=f"演练记录 {team} 其他人", kind="decision")
        for tool, args in (("memory_recall", {"query": "演练记录"}), ("memory_brief", {"sections": ["member"]})):
            result = self.call(self.cross, tool, **args)
            self.assertEqual(result["count"], 4)
            self.assertEqual([r["team"] for r in result["results"]], ["alpha", "beta", "ops", "ops"])
            self.assertEqual([r["team"] for r in result["results"] if "其他人" in r["content"]], ["ops"])
            if tool == "memory_brief":
                # member 分区仅含本人的偏好或决定，管理员也一样。
                items = result["sections"]["member"]["items"]
                self.assertEqual([row["team"] for row in items], ["alpha", "beta", "ops"])
                self.assertTrue(all("个人" in row["content"] for row in items))
            self.assertEqual(self.call(self.cross, tool, team="*", **args)["count"], 4)
            subset = self.call(self.cross, tool, team=["beta", "ops", "beta"], **args)
            self.assertEqual([r["team"] for r in subset["results"]], ["beta", "ops", "ops"])
        top = self.call(self.cross, "memory_recall", query="演练记录", top_k=2)
        self.assertTrue(top["hasMore"])
        self.assertEqual((top["count"], top["quota"]["member"]), (2, 2))
        block = self.call(self.cross, "memory_brief", sections=["member"], budget={"member": 6})["sections"]["member"]
        self.assertEqual(block["chars"], 6)
        self.assertTrue(block["truncated"])
        self.assertEqual(block["items"][0]["team"], "alpha")

    def test_explicit_team_then_project_then_default_and_no_broadcast(self) -> None:
        self.gate.store.set_projects("beta", {"apollo": {}})
        by_project = self.call(self.cross, "memory_save", project="apollo", content="项目分发")
        self.assertEqual(self.call(self.cross, "memory_get", team="beta", id=by_project["id"])["item"]["project"],
                         "apollo")
        explicit = self.call(self.cross, "memory_save", team="ops", project="apollo", content="显式团队")
        self.assertEqual(self.call(self.cross, "memory_get", team="ops", id=explicit["id"])["item"]["content"],
                         "显式团队")
        default = self.call(self.cross, "memory_save", profile="ops", content="默认团队")
        self.assertEqual(self.call(self.cross, "memory_get", id=default["id"])["item"]["content"], "默认团队")
        self.bind(self.cross)
        for team in ("ghost", "*", ["alpha", "beta"], "", None):
            with self.subTest(team=team), self.assertRaisesRegex(PermissionError, "alpha, beta, ops"):
                self.server.call_tool("memory_save", {"content": "越界", "team": team})
        self.gate.store.set_projects("ops", {"apollo": {}})
        with self.assertRaisesRegex(ValueError, "指定 team"):
            self.server.call_tool("memory_save", {"content": "同名项目", "project": "apollo"})
        with self.assertRaises(PermissionError):
            self.server.call_tool("memory_recall", {"query": "演练", "team": ["beta", "ghost"]})
        self.assertTrue(self.server.call_tool("memory_rollup", {"query": "演练", "team": "beta"})["needsModel"] is False)
        self.assertEqual(current_auth.get().workspace, "alpha")

    def test_legacy_token_and_schema_isolation(self) -> None:
        self.bind(self.cross)
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.server.tool_definitions()}
        self.assertEqual(schemas["memory_rollup"]["team"]["enum"], ["alpha", "beta", "ops"])
        self.assertEqual(schemas["memory_save"]["team"]["enum"], ["alpha", "beta", "ops"])
        self.assertIn("oneOf", schemas["memory_recall"]["team"])
        self.assertIn("team", schemas["kb_search"])
        legacy = self.issue()
        self.bind(legacy)
        self.assertEqual(current_auth.get().workspaces, ("alpha",))
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.server.tool_definitions()}
        self.assertNotIn("team", schemas["memory_recall"])
        self.assertIn("memory_rollup", schemas)
        self.call(legacy, "memory_save", content="旧版结果")
        row, = self.call(legacy, "memory_recall", query="旧版结果")["results"]
        self.assertNotIn("team", row)

    def test_revoking_a_cross_team_token_blocks_existing_session(self) -> None:
        session = mcp_init(self.transport, self.cross, {"name": "test", "version": "1"})
        ctx = self.gate.verify(self.cross)
        self.gate.store.revoke(ctx.jti, int(time.time()) + 3600)
        with self.assertRaisesRegex(AuthError, "吊销"):
            self.gate.verify(self.cross)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "memory_brief", "arguments": {"team": "ops"}}}).encode()
        headers = {"Authorization": f"Bearer {self.cross}", "Content-Type": "application/json",
                   "Content-Length": str(len(body)), "Mcp-Session-Id": session}
        self.assertEqual(self.transport.handle("POST", "/mcp", headers, body).status, 401)

    def test_parallel_queries_copy_context_and_skip_timeout(self) -> None:
        self.bind(self.cross)
        release = threading.Event()

        def read(name: str, args: dict, caller: str) -> dict:
            ctx = current_auth.get()
            self.assertIs(current_access.get(), self.gate.store)
            self.assertEqual(ctx.workspaces, (ctx.workspace,))
            if ctx.workspace == "beta":
                release.wait(3)
            return {"results": [{"id": "same-id"}]}

        with patch.object(self.server, "_call", side_effect=read), patch("linkeemem.server._TEAM_TIMEOUT", 0.15):
            try:
                result = self.server.call_tool("memory_recall", {"query": "测试"})
                self.assertIn("beta 查询超时", result["note"])
                self.assertEqual([r["team"] for r in result["results"]], ["alpha", "ops"])
            finally:
                release.set()
        self.assertEqual(current_auth.get().workspaces, ("alpha", "beta", "ops"))

    def test_single_team_tools_and_read_only_checks_follow_the_selected_library(self) -> None:
        self.bind(self.cross)
        with patch("linkeemem.engine.capabilities.memory.providers.migrations.library_error",
                   return_value="只读") as check:
            with self.assertRaisesRegex(ValueError, "只读"):
                self.server.call_tool("memory_save", {"team": "beta", "content": "忽略"})
            self.assertEqual(check.call_args.args[0].parent.name, "beta")
        self.gate.store.set_projects("beta", {"apollo": {}})

        def check_profile(name: str, args: dict) -> dict:
            ctx = current_auth.get()
            self.assertNotIn("team", args)
            self.assertEqual(self.server.memory.profile, ctx.workspace)
            if ctx.workspace == "ops":
                raise ValueError("转发错误")
            return {"profile": ctx.workspace}

        with patch.object(self.server, "_forward", side_effect=check_profile):
            self.assertEqual(self.server.call_tool("kb_search", {"project": "apollo"})["profile"], "alpha")
            self.assertEqual(self.server.call_tool("kb_search", {"team": "beta"})["profile"], "beta")
            with self.assertRaisesRegex(ValueError, "转发错误"):
                self.server.call_tool("kb_search", {"team": "ops"})
        self.assertEqual(current_auth.get().workspaces, ("alpha", "beta", "ops"))

    def test_timeout_error_does_not_mask_other_teams(self) -> None:
        self.bind(self.cross)

        def read(name: str, args: dict, caller: str) -> dict:
            if current_auth.get().workspace == "alpha":
                raise TimeoutError()
            return {"results": [{"id": "one"}]}

        with patch.object(self.server, "_call", side_effect=read):
            answer = self.server.call_tool("memory_recall", {"query": "演练"})
        self.assertIn("alpha 查询超时", answer["note"])
        self.assertEqual([row["team"] for row in answer["results"]], ["beta", "ops"])

    def test_future_records_results_are_ranked_with_sources(self) -> None:
        data = {team: {"results": [{"id": "1"}, {"id": "2"}], "events": [{"key": "x"}]}
                for team in ("beta", "alpha")}
        result = _merge_teams("records_search", {"top_k": 3}, "alpha", data, [])
        self.assertEqual([r["team"] for r in result["results"]], ["beta", "alpha", "beta"])
        self.assertTrue(result["hasMore"])
        self.assertEqual([r["team"] for r in result["events"]], ["beta", "alpha"])
