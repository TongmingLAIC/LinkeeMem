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

from linkeemem.admin_data import approve_experience, list_experiences, list_memories
from linkeemem.auth import AccessStore, current_access, current_auth, generate_keypair, load_gate, sign_rs256
from linkeemem.http_transport import HttpTransport, read_settings
from test_linkeemem import FakePlane, build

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

    def test_missing_gate_hides_admin(self):
        with tempfile.TemporaryDirectory() as directory:
            server, _plane = build(directory)
            try:
                response = HttpTransport(server, TOKEN, set()).handle("GET", "/admin/policy", {}, b"")
                self.assertEqual(response.status, 404)
            finally:
                server.evolution.store.close()


if __name__ == "__main__":
    unittest.main()
