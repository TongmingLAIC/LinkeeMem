"""JWT 打开后按团队和人员隔离。未打开时云端仍只认共享令牌。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.admin_data import (
    approve_experience,
    get_experience,
    get_memory,
    list_experiences,
    list_memories,
    reject_experience,
    set_memory_status,
    update_experience,
    update_memory,
)
from linkeemem.auth import (
    AccessStore,
    AuthContext,
    current_access,
    current_auth,
    generate_keypair,
    load_gate,
    sign_rs256,
)
from linkeemem.http_transport import HttpTransport, read_settings
from linkeemem.server import current_remote
from test_linkeemem import FakePlane, LookupPlane, ReceiptPlane, ScriptedLLM, build

TOKEN = "test-token-0123456789"
ADMIN = "admin-token-0123456789"


class ScopePlane(FakePlane):
    """Plays the store's part for recall: keep what the reader may see, then the newest top_k of those."""

    def call(self, name, arguments):
        if name != "lk_memory_recall":
            return super().call(name, arguments)
        self.calls.append((name, dict(arguments)))
        people = arguments.get("member_persons")
        hits = [
            item for item in self.saved
            if (arguments.get("include_team") and item["metadata"].get("layer") == "team")
            or (people is not None and item["metadata"].get("person") in people)
        ]
        return {"results": hits[-arguments["top_k"]:]}


def claims(person, workspace="alpha", role="member", ttl=3600, scopes=None):
    now = int(time.time())
    body = {
        "sub": person,
        "ws": workspace,
        "role": role,
        "client": f"{person}-cursor",
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + ttl,
    }
    if scopes is not None:
        body["scopes"] = scopes
    return body


def call(server, name, arguments, request_id=1):
    return server.handle(
        {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )


class AuthTests(unittest.TestCase):
    def setUp(self):
        current_auth.set(None)
        current_access.set(None)
        self.private, _private_pem, self.public_pem = generate_keypair()
        self.directory = tempfile.TemporaryDirectory()
        self.store = AccessStore.open(Path(self.directory.name) / "policy.json")

    def tearDown(self):
        self.directory.cleanup()

    def test_shared_token_mode_is_unchanged(self):
        with self.assertRaises(ValueError):
            read_settings({"LINKEE_MCP_TOKEN": "short"})
        host, port, token, origins = read_settings({"LINKEE_MCP_TOKEN": TOKEN})
        self.assertEqual((host, port, token), ("127.0.0.1", 8765, TOKEN))
        self.assertEqual(origins, set())
        with self.assertRaises(ValueError):
            read_settings({"LINKEE_AUTH_PUBLIC_KEY": "placeholder", "LINKEE_ADMIN_TOKEN": "short"})
        _host, _port, jwt_token, _origins = read_settings(
            {"LINKEE_AUTH_PUBLIC_KEY": "placeholder", "LINKEE_ADMIN_TOKEN": ADMIN}
        )
        self.assertEqual(jwt_token, "")

    def test_profile_stays_bound_until_jwt_mode(self):
        try:
            from linkeemem.engine.mcp import load_settings
        except ModuleNotFoundError:
            self.skipTest("存储依赖未安装，跳过 profile 绑定检查")
        previous_mode = os.environ.get("LINKEE_AUTH_MODE")
        previous_profile = os.environ.get("LINKEE_PROFILE")
        try:
            os.environ.pop("LINKEE_AUTH_MODE", None)
            os.environ["LINKEE_PROFILE"] = "shared"
            self.assertEqual(load_settings().data.profile, "shared")
            self.assertEqual(load_settings("alpha").data.profile, "alpha")
            with self.assertRaises(Exception):
                load_settings("..")
            os.environ["LINKEE_AUTH_MODE"] = "jwt"
            self.assertEqual(load_settings("alpha").data.profile, "alpha")
            self.assertEqual(load_settings().data.profile, "shared")
        finally:
            if previous_mode is None:
                os.environ.pop("LINKEE_AUTH_MODE", None)
            else:
                os.environ["LINKEE_AUTH_MODE"] = previous_mode
            if previous_profile is None:
                os.environ.pop("LINKEE_PROFILE", None)
            else:
                os.environ["LINKEE_PROFILE"] = previous_profile

    def test_members_only_see_team_and_their_own_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                self._as("zhangsan", self.store)
                call(server, "memory_save", {"content": "张三的草稿", "person": "lisi", "layer": "team"})
                self._as("lisi", self.store)
                call(server, "memory_save", {"content": "李四的决定", "kind": "decision"})
                self._as("admin", self.store, role="admin")
                call(server, "memory_save", {"content": "发布前先跑迁移", "layer": "team", "kind": "decision"})
                self._as("zhangsan", self.store)
                recalled = call(server, "memory_recall", {"query": "发布"})
                contents = [item["content"] for item in recalled["result"]["structuredContent"]["results"]]
                self.assertIn("张三的草稿", contents)
                self.assertIn("发布前先跑迁移", contents)
                self.assertNotIn("李四的决定", contents)
                saves = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual(saves[0]["metadata"]["person"], "zhangsan")
                self.assertEqual(saves[0]["metadata"]["layer"], "member")
                self.assertEqual(saves[0]["profile"], "alpha")
                listed = server.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}})
                names = {tool["name"] for tool in listed["result"]["tools"]}
                self.assertNotIn("dream_configure", names)
                self.assertIn("memory_recall", names)
                self.assertIn("memory_get", names)
            finally:
                current_auth.set(None)
                current_access.set(None)
                server.evolution.store.close()

    def test_grant_and_separate_workspaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                self._as("zhangsan", self.store, workspace="alpha")
                call(server, "memory_save", {"content": "只属于张三"})
                self.store.grant("alpha", "lisi", "zhangsan")
                self._as("lisi", self.store, workspace="alpha")
                seen = [item["content"] for item in call(server, "memory_recall", {"query": "张三"})["result"]["structuredContent"]["results"]]
                self.assertIn("只属于张三", seen)
                self._as("lisi", self.store, workspace="beta")
                call(server, "memory_save", {"content": "另一个团队"})
                profiles = [arguments["profile"] for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual(profiles, ["alpha", "beta"])
                seen_beta = [item["content"] for item in call(server, "memory_recall", {"query": "团队"})["result"]["structuredContent"]["results"]]
                self.assertIn("另一个团队", seen_beta)
                self.assertNotIn("只属于张三", seen_beta)
            finally:
                current_auth.set(None)
                current_access.set(None)
                server.evolution.store.close()

    def _recall_arguments(self, plane):
        return [arguments for name, arguments in plane.calls if name == "lk_memory_recall"][-1]

    def test_recall_keeps_the_readers_own_memories_when_others_wrote_more(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ScopePlane())
            try:
                self._as("zhangsan", self.store)
                call(server, "memory_save", {"content": "张三的一"})
                call(server, "memory_save", {"content": "张三的二"})
                self._as("lisi", self.store)
                for i in range(30):
                    call(server, "memory_save", {"content": f"李四的 {i}"})
                self._as("zhangsan", self.store)
                recalled = call(server, "memory_recall", {"query": "的", "top_k": 2})
                contents = [item["content"] for item in recalled["result"]["structuredContent"]["results"]]
                self.assertEqual(contents, ["张三的一", "张三的二"])
                arguments = self._recall_arguments(plane)
                self.assertEqual(arguments["top_k"], 2)
                self.assertTrue(arguments["include_team"])
                self.assertEqual(arguments["member_persons"], ["zhangsan"])
                # The caller cannot widen the scope through the tool's arguments.
                widened = call(server, "memory_recall", {"query": "的", "top_k": 5, "member_persons": ["lisi"], "include_team": True})
                contents = [item["content"] for item in widened["result"]["structuredContent"]["results"]]
                self.assertEqual(contents, ["张三的一", "张三的二"])
                self.assertEqual(self._recall_arguments(plane)["member_persons"], ["zhangsan"])
                # A grant does widen it.
                self.store.grant("alpha", "zhangsan", "lisi")
                granted = call(server, "memory_recall", {"query": "的", "top_k": 2})
                contents = [item["content"] for item in granted["result"]["structuredContent"]["results"]]
                self.assertEqual(contents, ["李四的 28", "李四的 29"])
                self.assertEqual(self._recall_arguments(plane)["member_persons"], ["zhangsan", "lisi"])
            finally:
                current_auth.set(None)
                current_access.set(None)
                server.evolution.store.close()

    def test_recall_scope_follows_the_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ScopePlane())
            try:
                self._as("admin", self.store, role="admin")
                call(server, "memory_save", {"content": "团队约定", "layer": "team"})
                call(server, "memory_save", {"content": "管理员自己的"})
                self._as("bot", self.store, role="team_bot")
                seen = [item["content"] for item in call(server, "memory_recall", {"query": "的"})["result"]["structuredContent"]["results"]]
                self.assertEqual(seen, ["团队约定"])
                arguments = self._recall_arguments(plane)
                self.assertEqual((arguments["include_team"], "member_persons" in arguments, arguments["top_k"]), (True, False, 8))
                self._as("admin", self.store, role="admin")
                call(server, "memory_recall", {"query": "的"})
                arguments = self._recall_arguments(plane)
                self.assertEqual(("include_team" in arguments, "member_persons" in arguments), (False, False))
                # Without the grant store nothing is shown, rather than everything.
                current_access.set(None)
                nothing = call(server, "memory_recall", {"query": "的"})["result"]["structuredContent"]
                self.assertEqual(nothing["results"], [])
            finally:
                current_auth.set(None)
                current_access.set(None)
                server.evolution.store.close()

    def test_ingestor_cannot_recall_and_member_cannot_forget_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            plane.lookup_memory = lambda profile, item_id: {"id": item_id, "profile": profile, "person": "lisi", "layer": "member"}
            try:
                self._as("probe", self.store, role="ingestor")
                denied = call(server, "memory_recall", {"query": "发布"})
                self.assertTrue(denied["result"].get("isError"))
                self._as("zhangsan", self.store)
                forgotten = call(server, "memory_forget", {"id": "mem-1"})
                self.assertTrue(forgotten["result"].get("isError"))
                self._as("admin", self.store, role="admin")
                removed = call(server, "memory_forget", {"id": "mem-1"})
                self.assertEqual(removed["result"]["structuredContent"]["deleted"], True)
            finally:
                current_auth.set(None)
                current_access.set(None)
                server.evolution.store.close()

    def test_http_jwt_and_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, _plane = build(tmp)
            gate = load_gate(
                {
                    "LINKEE_AUTH_PUBLIC_KEY": self.public_pem,
                    "LINKEE_ADMIN_TOKEN": ADMIN,
                    "LINKEE_AUTH_STORE": str(Path(tmp) / "policy.json"),
                }
            )
            transport = HttpTransport(server, "", set(), gate=gate)
            try:
                token = sign_rs256(self.private, claims("zhangsan"))
                opened = self._post(transport, self._initialize(), token=token)
                self.assertEqual(opened.status, 200, opened.body)
                session = opened.headers["Mcp-Session-Id"]
                saved = self._post(
                    transport,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "memory_save", "arguments": {"content": "云端记住"}},
                    },
                    token=token,
                    session=session,
                )
                self.assertEqual(saved.status, 200, saved.body)
                issued = claims("zhangsan")
                self._post_admin(transport, "/admin/revocations", {"jti": issued["jti"], "exp": issued["exp"]})
                revoked = self._post(transport, self._initialize(), token=sign_rs256(self.private, issued))
                self.assertEqual(revoked.status, 401)
                shared = self._post(transport, self._initialize(), token=TOKEN)
                self.assertEqual(shared.status, 401)
            finally:
                server.evolution.store.close()

    def _as(self, person, store, workspace="alpha", role="member"):
        from linkeemem.auth import ROLE_SCOPES, AuthContext

        current_auth.set(AuthContext(workspace, person, role, f"{person}-cursor", ROLE_SCOPES[role], "test"))
        current_access.set(store)

    def _initialize(self):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "Cursor", "version": "1.0"},
            },
        }

    def _post(self, transport, payload, *, token, session=""):
        raw = json.dumps(payload).encode("utf-8")
        headers = {
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
            "accept": "application/json",
            "content-length": str(len(raw)),
        }
        if session:
            headers["mcp-session-id"] = session
        return transport.handle("POST", "/mcp", headers, raw)

    def _post_admin(self, transport, path, payload):
        raw = json.dumps(payload).encode("utf-8")
        response = transport.handle(
            "POST",
            path,
            {
                "authorization": f"Bearer {ADMIN}",
                "content-type": "application/json",
                "content-length": str(len(raw)),
            },
            raw,
        )
        self.assertEqual(response.status, 200, response.body)
        return response

    def test_member_import_is_stamped_with_the_token_person(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                self._as("zhangsan", self.store, workspace="alpha")
                call(server, "memory_import_conversation", {
                    "person": "lisi", "layer": "team", "profile": "beta",
                    "messages": [{"speaker": "王五", "content": "下周发布"}],
                })
                saves = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual(saves[-1]["profile"], "alpha")
                self.assertEqual(
                    (saves[-1]["metadata"]["person"], saves[-1]["metadata"]["layer"]), ("zhangsan", "member"),
                )
                self._as("bot", self.store, workspace="alpha", role="team_bot")
                denied = call(server, "memory_import_conversation", {"messages": [{"content": "x"}]})
                self.assertTrue(denied["result"]["isError"])
            finally:
                server.evolution.store.close()

    def test_jwt_ignores_client_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                self._as("zhangsan", self.store, workspace="alpha")
                call(server, "memory_save", {"content": "团队记录", "kind": "fact", "profile": "beta"})
                saves = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual(saves[-1]["profile"], "alpha")
                call(server, "shortcut_create", {"description": "团队常用语", "profile": "beta"})
                self.assertFalse((Path(tmp) / "beta" / "evolution.sqlite").exists())
                listed = call(server, "shortcut_list", {"profile": "beta"})
                self.assertEqual(listed["result"]["structuredContent"]["total"], 1)
            finally:
                current_auth.set(None)
                current_access.set(None)
                server.evolution.close()


class RecordingLLM(ScriptedLLM):
    def __init__(self, replies):
        super().__init__(replies)
        self.prompts = []

    def complete(self, prompt, *, max_tokens=1500):
        self.prompts.append(prompt)
        return super().complete(prompt, max_tokens=max_tokens)


class IsolationRepairTests(unittest.TestCase):
    def setUp(self):
        current_auth.set(None)
        current_access.set(None)
        self.directory = tempfile.TemporaryDirectory()
        self.store = AccessStore.open(Path(self.directory.name) / "policy.json")

    def tearDown(self):
        current_auth.set(None)
        current_access.set(None)
        current_remote.set(False)
        self.directory.cleanup()

    def _as(self, person, workspace="alpha", role="member", scopes=None):
        from linkeemem.auth import ROLE_SCOPES

        current_auth.set(
            AuthContext(
                workspace,
                person,
                role,
                f"{person}-cursor",
                ROLE_SCOPES[role] if scopes is None else frozenset(scopes),
                "test",
            )
        )
        current_access.set(self.store)

    def test_memory_get_uses_the_same_visibility_as_recall(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, _plane = build(tmp, plane=ReceiptPlane())
            try:
                self._as("zhangsan")
                saved = call(server, "memory_save", {"content": "张三的私有草稿"})
                item_id = saved["result"]["structuredContent"]["id"]
                self._as("lisi")
                denied = call(server, "memory_get", {"id": item_id})
                self.assertTrue(denied["result"].get("isError"))
                self.assertIn("无权查看", denied["result"]["content"][0]["text"])
                self._as("zhangsan")
                own = call(server, "memory_get", {"id": item_id})
                self.assertEqual(own["result"]["structuredContent"]["item"]["content"], "张三的私有草稿")
                self._as("admin", role="admin")
                seen = call(server, "memory_get", {"id": item_id})
                self.assertEqual(seen["result"]["structuredContent"]["item"]["person"], "zhangsan")
            finally:
                server.evolution.store.close()

    def test_a_member_is_told_when_the_requested_layer_or_person_is_redirected(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            try:
                self._as("zhangsan")
                saved = call(server, "memory_save", {"content": "周会改到周四", "layer": "team", "person": "李四"})["result"]["structuredContent"]
                self.assertIn("layer=team 没有生效", saved["note"])
                self.assertIn("layer=member", saved["note"])
                self.assertIn("团队层由团队管理员写入", saved["note"])
                self.assertIn("person=李四 没有生效", saved["note"])
                sent = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual((sent[-1]["metadata"]["layer"], sent[-1]["metadata"]["person"]), ("member", "zhangsan"))
                imported = call(server, "memory_import_conversation", {
                    "sessionKey": "s1", "layer": "team",
                    "messages": [{"role": "user", "content": "第一轮"}, {"role": "assistant", "content": "第二步"}],
                })["result"]["structuredContent"]
                self.assertIn("layer=team 没有生效", imported["note"])
                plain = call(server, "memory_save", {"content": "自己的记录"})["result"]["structuredContent"]
                self.assertNotIn("note", plain)
                self._as("admin", role="admin")
                team = call(server, "memory_save", {"content": "接口统一用 REST", "layer": "team"})["result"]["structuredContent"]
                self.assertNotIn("note", team)
                corrected = call(server, "memory_save", {"content": "层别写错了", "layer": "department"})["result"]["structuredContent"]
                self.assertIn("layer=department 没有生效", corrected["note"])
            finally:
                server.evolution.close()

    def test_member_hard_forget_is_only_an_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=LookupPlane())
            try:
                self._as("zhangsan")
                saved = call(server, "memory_save", {"content": "张三的草稿"})
                item_id = saved["result"]["structuredContent"]["id"]
                forgotten = call(server, "memory_forget", {"id": item_id, "hard": True})
                self.assertFalse(forgotten["result"].get("isError"))
                sent = [arguments for name, arguments in plane.calls if name == "lk_memory_forget"]
                self.assertEqual(sent[-1]["hard"], False)
                current_auth.set(None)
                current_access.set(None)
                own = call(server, "memory_save", {"content": "本机草稿"})
                call(server, "memory_forget", {"id": own["result"]["structuredContent"]["id"], "hard": True})
                sent = [arguments for name, arguments in plane.calls if name == "lk_memory_forget"]
                self.assertEqual(sent[-1]["hard"], True)
                self._as("admin", role="admin")
                managed = call(server, "memory_save", {"content": "管理员草稿", "layer": "member"})
                call(server, "memory_forget", {"id": managed["result"]["structuredContent"]["id"], "hard": True})
                sent = [arguments for name, arguments in plane.calls if name == "lk_memory_forget"]
                self.assertEqual(sent[-1]["hard"], True)
            finally:
                current_auth.set(None)
                current_access.set(None)
                server.evolution.store.close()

    def test_team_admin_cannot_change_process_wide_dream_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, _plane = build(tmp)
            try:
                self._as("admin", role="admin")
                listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
                names = {tool["name"] for tool in listed["result"]["tools"]}
                self.assertNotIn("dream_configure", names)
                self._as("admin", role="admin", scopes=["dream_configure"])
                denied = call(server, "dream_configure", {"enabled": False})
                self.assertTrue(denied["result"].get("isError"))
                self.assertIn("平台管理接口", denied["result"]["content"][0]["text"])
                self.assertTrue(server.evolution.status()["dream"]["enabled"])
            finally:
                server.evolution.store.close()

    def test_platform_admin_configures_dream_and_remote_hides_path_tools(self):
        private, _pem, public_pem = generate_keypair()
        del private
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            gate = load_gate(
                {
                    "LINKEE_AUTH_PUBLIC_KEY": public_pem,
                    "LINKEE_ADMIN_TOKEN": ADMIN,
                    "LINKEE_AUTH_STORE": str(Path(tmp) / "policy.json"),
                }
            )
            transport = HttpTransport(server, "", set(), gate=gate)
            plane.tool_definitions = lambda: [
                {"name": "lk_kb_search", "description": "搜索", "inputSchema": {"type": "object"},
                 "annotations": {"readOnlyHint": True}},
                {"name": "lk_kb_add_text", "description": "写入正文", "inputSchema": {"type": "object"}},
                {"name": "lk_kb_add_file", "description": "读取文件", "inputSchema": {"type": "object"}},
                {"name": "lk_db_import_path", "description": "读取表格", "inputSchema": {"type": "object"}},
            ]
            try:
                raw = json.dumps({"idleSeconds": 5, "enabled": False}).encode("utf-8")
                response = transport.handle(
                    "POST",
                    "/admin/dream",
                    {
                        "authorization": f"Bearer {ADMIN}",
                        "content-type": "application/json",
                        "content-length": str(len(raw)),
                    },
                    raw,
                )
                self.assertEqual(response.status, 200, response.body)
                self.assertFalse(json.loads(response.body)["dream"]["enabled"])
                token = current_remote.set(True)
                try:
                    self._as("zhangsan")
                    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                    names = {tool["name"] for tool in listed["result"]["tools"]}
                    self.assertIn("kb_add_text", names)
                    self.assertNotIn("kb_add_file", names)
                    self.assertNotIn("db_import_path", names)
                    denied = call(server, "kb_add_file", {"path": ".env"})
                    self.assertTrue(denied["result"].get("isError"))
                    self.assertIn("本地路径", denied["result"]["content"][0]["text"])
                    call(server, "kb_search", {"query": "制度"})
                    forwarded = [name for name, _arguments in plane.calls if name == "lk_kb_search"]
                    self.assertEqual(forwarded, ["lk_kb_search"])
                finally:
                    current_remote.reset(token)
            finally:
                server.evolution.close()

    def test_background_dream_stays_in_the_workspace_and_skips_other_people(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = RecordingLLM(
                [
                    '{"summary":"部署","userGoal":"部署服务","keyContext":""}',
                    '{"decision":"skip","action":"skip","confidence":0.1,"reason":"不生成"}',
                ]
            )
            server, plane = build(tmp, llm, rounds=1)
            try:
                server.evolution.configure_dream({"idleSeconds": 0, "accumulateRounds": 1, "intervalSeconds": 5})
                self._as("lisi")
                call(server, "memory_save", {"content": "李四的私有密钥"})
                self._as("zhangsan")
                call(server, "memory_save", {"content": "张三记得先跑迁移"})
                queued = call(
                    server,
                    "evolution_ingest",
                    {"sessionKey": "s1", "messages": [{"role": "user", "content": "帮我部署服务"}]},
                )
                self.assertTrue(queued["result"]["structuredContent"]["dreaming"])
                current_auth.set(None)
                current_access.set(None)
                dreamed = server.evolution.dream_once()
                self.assertEqual(dreamed["sessions"][0]["outcome"]["outcome"], "skip")
                self.assertTrue(llm.prompts)
                self.assertNotIn("李四的私有密钥", llm.prompts[1])
                self.assertIn("张三记得先跑迁移", llm.prompts[1])
                recalls = [arguments for name, arguments in plane.calls if name == "lk_memory_recall"]
                self.assertEqual(recalls[-1]["profile"], "alpha")
                self.assertEqual(recalls[-1]["member_persons"], ["zhangsan"])
                self.assertTrue(recalls[-1]["include_team"])
                self.assertFalse((Path(tmp) / "alpha" / "evolution.sqlite").exists())
            finally:
                server.evolution.close()

    def test_dreamed_material_from_a_workspace_is_team_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = ScriptedLLM(['{"items":[{"content":"发布前先跑迁移","kind":"decision","quote":"发布前必须先跑数据库迁移，验证成功后由值班人员通知上线。"}]}'])
            server, plane = build(tmp, llm)
            try:
                self.assertTrue(
                    server.evolution.note_material(source="ws:alpha:kb_add_text", content="发布前必须先跑数据库迁移，验证成功后由值班人员通知上线。")
                )
                dreamed = server.evolution.dream_once()
                self.assertEqual(dreamed["materials"][0]["saved"], 1)
                saved = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual(saved[0]["profile"], "alpha")
                self.assertEqual(saved[0]["metadata"]["layer"], "team")
                self.assertEqual(saved[0]["metadata"]["person"], "team")
            finally:
                server.evolution.store.close()


class ExperienceApprovalTests(unittest.TestCase):
    def test_approve_moves_experience_into_team_layer(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = os.environ.get("LINKEE_DATA_ROOT")
            os.environ["LINKEE_DATA_ROOT"] = directory
            try:
                database = Path(directory) / "storage" / "alpha" / "memory.db"
                database.parent.mkdir(parents=True)
                connection = sqlite3.connect(database)
                try:
                    connection.execute(
                        """
                        CREATE TABLE memory_v2 (
                          id TEXT PRIMARY KEY, kind TEXT, status TEXT, content TEXT, metadata TEXT,
                          layer TEXT, created_at REAL, updated_at REAL
                        )
                        """
                    )
                    connection.execute(
                        "INSERT INTO memory_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "exp-1",
                            "experience",
                            "active",
                            "先检查环境",
                            json.dumps({"name": "部署", "person": "zhangsan", "status": "pending", "layer": "member"}),
                            "member",
                            1,
                            1,
                        ),
                    )
                    connection.commit()
                finally:
                    connection.close()
                self.assertEqual(list_experiences("alpha")[0]["status"], "pending")
                self.assertEqual(list_memories("alpha")[0]["layer"], "member")
                self.assertEqual(approve_experience("alpha", "exp-1")["layer"], "team")
                self.assertEqual(list_experiences("alpha")[0]["status"], "approved")
                listed = list_memories("alpha")
                self.assertEqual((listed[0]["id"], listed[0]["layer"], listed[0]["person"]), ("exp-1", "team", "zhangsan"))
                self.assertEqual(list_memories("nobody"), [])
                with self.assertRaises(ValueError):
                    list_memories("..")
                # The engine filters on the column, so it moves together with the metadata.
                connection = sqlite3.connect(database)
                try:
                    self.assertEqual(
                        connection.execute("SELECT layer FROM memory_v2 WHERE id = 'exp-1'").fetchone()[0],
                        "team",
                    )
                finally:
                    connection.close()
            finally:
                if previous is None:
                    os.environ.pop("LINKEE_DATA_ROOT", None)
                else:
                    os.environ["LINKEE_DATA_ROOT"] = previous

    def test_review_edit_reject_and_memory_can_be_restored(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = os.environ.get("LINKEE_DATA_ROOT")
            os.environ["LINKEE_DATA_ROOT"] = directory
            try:
                database = Path(directory) / "storage" / "alpha" / "memory.db"
                database.parent.mkdir(parents=True)
                connection = sqlite3.connect(database)
                try:
                    connection.execute(
                        """
                        CREATE TABLE memory_v2 (
                          id TEXT PRIMARY KEY, kind TEXT, status TEXT, content TEXT, metadata TEXT,
                          layer TEXT, person TEXT, content_key TEXT, terms TEXT, archived_at REAL,
                          created_at REAL, updated_at REAL
                        )
                        """
                    )
                    connection.execute(
                        "INSERT INTO memory_v2 (id, kind, status, content, metadata, layer, person, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("exp-1", "experience", "active", "先检查环境\n第二行", json.dumps({"name": "部署", "person": "zhangsan", "status": "pending", "layer": "member", "scripts": ["a.sh"]}), "member", "zhangsan", 1, 1),
                    )
                    connection.execute(
                        "INSERT INTO memory_v2 (id, kind, status, content, metadata, layer, person, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("fact-1", "fact", "active", "周会在周一", json.dumps({"person": "zhangsan", "layer": "member", "supersedes": "fact-0"}), "member", "zhangsan", 2, 2),
                    )
                    connection.execute("CREATE TABLE memory_vec (id TEXT PRIMARY KEY, model TEXT, dim INTEGER, vec BLOB)")
                    connection.execute("INSERT INTO memory_vec VALUES ('fact-1', 'mock', 2, X'0000')")
                    connection.commit()
                finally:
                    connection.close()
                full = get_experience("alpha", "exp-1")
                self.assertIn("第二行", full["content"])
                self.assertEqual(full["scripts"], ["a.sh"])
                update_experience("alpha", "exp-1", "先检查环境\n改过", name="上线", description="发布步骤")
                self.assertEqual(get_experience("alpha", "exp-1")["name"], "上线")
                self.assertEqual(list_memories("alpha", query="改过")[0]["id"], "exp-1")
                self.assertEqual(reject_experience("alpha", "exp-1")["recordStatus"], "archived")
                self.assertEqual(list_experiences("alpha"), [])
                self.assertEqual(list_memories("alpha", state="archived")[0]["id"], "exp-1")
                with self.assertRaises(ValueError):
                    approve_experience("alpha", "exp-1")
                listed = list_memories("alpha", person="zhangsan", layer="member")
                self.assertEqual(listed[0]["id"], "fact-1")
                self.assertEqual(listed[0]["supersedes"], "fact-0")
                update_memory("alpha", "fact-1", "周会改到周二")
                self.assertEqual(get_memory("alpha", "fact-1")["content"], "周会改到周二")
                self.assertEqual(set_memory_status("alpha", "fact-1", "archived")["recordStatus"], "archived")
                self.assertEqual(list_memories("alpha"), [])
                self.assertEqual(set_memory_status("alpha", "fact-1", "active")["recordStatus"], "active")
                connection = sqlite3.connect(database)
                try:
                    stored = connection.execute("SELECT content_key, terms, archived_at FROM memory_v2 WHERE id = 'fact-1'").fetchone()
                    self.assertTrue(stored[0])
                    self.assertIn("周会", stored[1])
                    self.assertIsNone(stored[2])
                    stale_vec = connection.execute("SELECT 1 FROM memory_vec WHERE id = 'fact-1'").fetchone()
                    self.assertIsNone(stale_vec)
                finally:
                    connection.close()
                private, _pem, public_pem = generate_keypair()
                del private
                server, _plane = build(directory)
                gate = load_gate(
                    {
                        "LINKEE_AUTH_PUBLIC_KEY": public_pem,
                        "LINKEE_ADMIN_TOKEN": ADMIN,
                        "LINKEE_AUTH_STORE": str(Path(directory) / "policy.json"),
                    }
                )
                transport = HttpTransport(server, "", set(), gate=gate)
                try:
                    raw = json.dumps({
                        "revoked": [{"jti": "gone", "exp": 9_000_000_000}],
                        "grants": [{"workspace": "alpha", "reader": "lisi", "subject": "zhangsan"}],
                    }).encode("utf-8")
                    response = transport.handle(
                        "PUT",
                        "/admin/policy",
                        {"authorization": f"Bearer {ADMIN}", "content-type": "application/json", "content-length": str(len(raw))},
                        raw,
                    )
                    self.assertEqual(response.status, 200, response.body)
                    replaced = json.loads(response.body)
                    self.assertEqual(replaced["grants"], [{"workspace": "alpha", "reader": "lisi", "subject": "zhangsan"}])
                    self.assertEqual(replaced["revoked"], [{"jti": "gone", "exp": 9_000_000_000}])
                    found = transport.handle(
                        "GET",
                        "/admin/memory?workspace=alpha&id=fact-1",
                        {"authorization": f"Bearer {ADMIN}"},
                        b"",
                    )
                    self.assertEqual(json.loads(found.body)["content"], "周会改到周二")
                finally:
                    server.evolution.store.close()
            finally:
                if previous is None:
                    os.environ.pop("LINKEE_DATA_ROOT", None)
                else:
                    os.environ["LINKEE_DATA_ROOT"] = previous

    def test_missing_gate_hides_admin(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = os.environ.get("LINKEE_DATA_ROOT")
            os.environ["LINKEE_DATA_ROOT"] = directory
            server, plane = build(directory)
            plane.tool_definitions = lambda: [
                {"name": "lk_kb_search", "description": "搜索知识库。", "inputSchema": {"type": "object"}},
                {"name": "lk_db_query", "description": "查询表。", "inputSchema": {"type": "object"}},
                {"name": "lk_graph_search", "description": "查询图谱。", "inputSchema": {"type": "object"}},
            ]
            try:
                database = Path(directory) / "storage" / server.profile / "memory.db"
                database.parent.mkdir(parents=True)
                connection = sqlite3.connect(database)
                try:
                    connection.execute(
                        """
                        CREATE TABLE memory_v2 (
                          id TEXT PRIMARY KEY, kind TEXT, status TEXT, content TEXT, metadata TEXT,
                          layer TEXT, person TEXT, recall_count INTEGER DEFAULT 0, last_recalled_at REAL,
                          created_at REAL, updated_at REAL
                        )
                        """
                    )
                    connection.execute(
                        "INSERT INTO memory_v2 VALUES ('p-1', 'preference', 'active', '我喜欢深色主题', '{}', 'member', 'shared', 3, 10, 1, 1)"
                    )
                    connection.commit()
                finally:
                    connection.close()
                transport = HttpTransport(server, TOKEN, set())
                # 企业专用的策略路由仍然不存在，但个人模式可以用共享令牌看库、删错记忆。
                self.assertEqual(transport.handle("GET", "/admin/policy", {}, b"").status, 404)
                self.assertEqual(transport.handle("GET", "/admin/status", {}, b"").status, 401)
                status = transport.handle("GET", "/admin/status", {"authorization": f"Bearer {TOKEN}"}, b"")
                self.assertEqual(json.loads(status.body)["mode"], "personal")
                listed = transport.handle("GET", "/admin/memories", {"authorization": f"Bearer {TOKEN}"}, b"")
                self.assertEqual(json.loads(listed.body)["items"][0]["recallCount"], 3)
                raw = json.dumps({"id": "p-1"}).encode("utf-8")
                deleted = transport.handle(
                    "POST",
                    "/admin/memories/delete",
                    {"authorization": f"Bearer {TOKEN}", "content-type": "application/json", "content-length": str(len(raw))},
                    raw,
                )
                self.assertEqual(deleted.status, 200)
                after = transport.handle("GET", "/admin/memories", {"authorization": f"Bearer {TOKEN}"}, b"")
                self.assertEqual(json.loads(after.body)["items"], [])

                tools = {tool["name"]: tool["description"] for tool in server.tool_definitions()}
                self.assertIn("memory_save", tools["kb_search"])
                self.assertIn("团队公共资料", tools["db_query"])
                self.assertIn("团队公共资料", tools["graph_search"])
                self.assertIn("kb/db/graph", tools["memory_save"])
            finally:
                if previous is None:
                    os.environ.pop("LINKEE_DATA_ROOT", None)
                else:
                    os.environ["LINKEE_DATA_ROOT"] = previous
                server.evolution.store.close()

    def test_dream_replaces_conflicting_preference_and_http_allows_parallel_calls(self):
        import threading as _threading

        with tempfile.TemporaryDirectory() as tmp:
            llm = ScriptedLLM(
                [
                    json.dumps(
                        {
                            "summary": "用户改口成浅色主题",
                            "userGoal": "调整主题",
                            "keyContext": "",
                            "toolUsage": [],
                            "preferences": [{"content": "我改用浅色主题", "quote": "以后改用浅色主题"}],
                        }
                    ),
                    json.dumps({"decision": "skip", "action": "skip", "confidence": 0.9}),
                ]
            )
            class ScoredLookupPlane(LookupPlane):
                def call(self, name, arguments):
                    answer = super().call(name, arguments)
                    if name == "lk_memory_recall":
                        by_id = {item["id"]: item.get("score", 0.0) for item in self.saved}
                        for item in answer.get("results") or []:
                            item["score"] = by_id.get(item["id"], 0.0)
                    return answer

            plane = ScoredLookupPlane()
            server, _ = build(tmp, llm, plane=plane)
            try:
                current_profile_token = current_auth.set(
                    AuthContext("alpha", "zhangsan", "member", "cursor", frozenset({"*"}), "j-1")
                )
                old = call(server, "memory_save", {"content": "我习惯深色主题", "kind": "preference"})["result"]["structuredContent"]
                plane.saved[-1]["score"] = 0.82
                server.evolution.ingest(
                    session_key="s-pref",
                    agent_id="cursor",
                    messages=[{"role": "user", "content": "以后改用浅色主题"}],
                )
                current_auth.reset(current_profile_token)
                server.evolution.store.update_dream_timing({"idleSeconds": 0, "accumulateRounds": 1})
                dreamed = server.evolution.dream_once()
                self.assertEqual(dreamed["sessions"][0]["outcome"]["preferences"], 1)
                self.assertEqual(plane.saved[0]["status"], "archived")
                prefs = [item for item in plane.saved if item.get("kind") == "preference" and item.get("status", "active") == "active"]
                self.assertEqual(len(prefs), 1)
                self.assertEqual(prefs[0]["metadata"]["supersedes"], old["id"])

                barrier = _threading.Barrier(2, timeout=5)
                original = server.call_tool

                def blocking_call(name, arguments, caller="agent"):
                    if name in {"memory_recall", "evolution_status"}:
                        barrier.wait()
                    return original(name, arguments, caller)

                server.call_tool = blocking_call
                transport = HttpTransport(server, TOKEN, set())

                def one_http(tool_name: str) -> int:
                    init_raw = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
                        }
                    ).encode("utf-8")
                    opened = transport.handle(
                        "POST",
                        "/mcp",
                        {"authorization": f"Bearer {TOKEN}", "content-type": "application/json", "accept": "application/json", "content-length": str(len(init_raw))},
                        init_raw,
                    )
                    session = opened.headers["Mcp-Session-Id"]
                    args = {"query": "主题"} if tool_name == "memory_recall" else {}
                    call_raw = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool_name, "arguments": args}}).encode("utf-8")
                    reply = transport.handle(
                        "POST",
                        "/mcp",
                        {
                            "authorization": f"Bearer {TOKEN}",
                            "content-type": "application/json",
                            "accept": "application/json",
                            "content-length": str(len(call_raw)),
                            "mcp-session-id": session,
                        },
                        call_raw,
                    )
                    return reply.status

                statuses: list[int] = []
                threads = [
                    _threading.Thread(target=lambda n=tool_name: statuses.append(one_http(n)))
                    for tool_name in ("memory_recall", "evolution_status")
                ]
                for item in threads:
                    item.start()
                for item in threads:
                    item.join(timeout=8)
                # 如果是之前的 CapacityLimiter(1)，第一个工具会一直等不到第二个工具进 barrier。
                self.assertEqual(statuses, [200, 200])
            finally:
                current_auth.set(None)
                server.evolution.close()


if __name__ == "__main__":
    unittest.main()
