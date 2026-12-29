"""Offline gateway tests. Mock HTTP validates wire protocol, not just the router."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from linkeemem.device import current_client_info, current_request_headers
from linkeemem.gateway import Gateway
from linkeemem.gateway.binding import current_binding, current_roots
from linkeemem.gateway.config import Config, Endpoint
from linkeemem.gateway.upstream import Unavailable
from linkeemem.mcp_adapter import create_mcp_server
from linkeemem.server import Server as LinkeeServer

TOKEN = "fixture_only_0123456789"


def protect(path: Path) -> None:
    if os.name == "nt":
        import getpass
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", getpass.getuser() + ":(F)"],
                       check=True, capture_output=True)
        subprocess.run(["icacls", str(path), "/remove:g", "*S-1-5-18", "*S-1-5-32-544", "*S-1-3-4"],
                       check=True, capture_output=True)
    else:
        path.chmod(0o600)


class GatewayConfigTests(unittest.TestCase):
    def test_missing_invalid_and_enterprise_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "gateway.json"
            empty = Gateway.load(path=path)
            self.assertFalse(empty.enabled)
            self.assertEqual(empty.tools([{"name": "same"}]), [{"name": "same"}])
            self.assertEqual(empty.dispatch("test", {}, "client", lambda *_: {"old": 1}), {"old": 1})
            path.write_text(json.dumps({"upstreams": [{
                "name": "work", "url": "https://work.invalid/mcp", "token_file": "access.token",
            }]}), encoding="utf-8")
            token = root / "access.token"
            token.write_text(TOKEN, encoding="utf-8")
            if os.name != "nt":
                token.chmod(0o644)
            else:
                subprocess.run(["icacls", str(token), "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True)
            bad = Gateway.load(path=path, team_mode=False)
            self.assertFalse(bad.enabled)
            self.assertIn("权限", str(bad.health()))
            if os.name == "nt":
                subprocess.run(["icacls", str(token), "/remove:g", "*S-1-1-0"], check=True, capture_output=True)
            protect(token)
            valid = Gateway.load(path=path, team_mode=False)
            self.addCleanup(valid.close)
            self.assertTrue(valid.enabled, valid.health())
            self.assertNotIn(TOKEN, str(valid.health()) + repr(valid.config))
            ignored = Gateway.load(path=path, team_mode=True)
            self.assertFalse(ignored.enabled)
            self.assertIn("团队模式", str(ignored.health()))


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LINKEE_CLIENT_CWD": ""}))
        self.addCleanup(current_request_headers.reset, current_request_headers.set(None))
        self.addCleanup(current_client_info.reset, current_client_info.set(None))
        self.addCleanup(current_roots.reset, current_roots.set(()))
        cfg = Config({
            "A": Endpoint("A", "https://a.invalid/mcp", TOKEN, 1, ("工单",)),
            "B": Endpoint("B", "https://b.invalid/mcp", TOKEN, 1, ("客户",)),
        }, [{"path": "D:/work/**", "domain": "A", "team": "red", "project": "望舒"},
            {"client": "Work*", "domain": "B"}])
        self.gateway = Gateway(cfg, transport=httpx.MockTransport(self.rpc))
        self.addCleanup(self.gateway.close)
        self.requests = []
        self.local = []
        self.simulate_timeout = False
        self.expired = False
        self.sse = False

    def rpc(self, request):
        self.assertEqual(request.headers["authorization"], "Bearer " + TOKEN)
        request_json = json.loads(request.content)
        self.requests.append(request_json)
        if self.simulate_timeout:
            raise httpx.ReadTimeout("mock failure")
        method = request_json["method"]
        if method == "initialize":
            result = {"serverInfo": {"name": "upstream", "version": "1", "teams": ["red"]},
                      "instructions": "「企业」存放：客户、工单。", "protocolVersion": "2025-06-18"}
        else:
            self.assertEqual(request.headers["mcp-session-id"], "testsession")
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                result = {"tools": [{"name": "term_lookup", "inputSchema": {"properties": {"list": {}}}}]}
            else:
                self.assertEqual(method, "tools/call")
                if self.expired:
                    self.expired = False
                    return httpx.Response(404)
                name = request_json["params"]["name"]
                if name == "term_lookup":
                    self.assertEqual(request_json["params"]["arguments"], {"list": True})
                    value = {"terms": [{"term": "鲲鹏", "aliases": ["KP"]}]}
                elif name in ("memory_recall", "memory_brief"):
                    value = {"results": [{"id": str(i), "content": "work", "team": "red"} for i in range(5)],
                             "events": [{"time": 1}], "evidence": [{"source": "work"}],
                             "sections": {"team": {"items": [{"id": "1"}]}, "member": {"items": []}}}
                else:
                    value = {"id": "55", "domain": "upstream"}
                result = {"structuredContent": value}
        message = {"jsonrpc": "2.0", "id": request_json["id"], "result": result}
        headers = {"mcp-session-id": "testsession"}
        if self.sse:
            return httpx.Response(200, text="event: message\ndata: " + json.dumps(message) + "\n\n",
                                  headers={**headers, "content-type": "text/event-stream"})
        return httpx.Response(200, json=message, headers=headers)

    def call(self, name, **args):
        def local(tool, args, caller):
            self.local.append((tool, args))
            self.assertIsNotNone(current_binding.get())
            if tool in ("memory_recall", "memory_brief"):
                return {"results": [{"id": str(i), "content": "private"} for i in range(3)],
                        "sections": {"member": {"items": [{"id": "mine"}]}}}
            return {"id": "local"}
        return self.gateway.dispatch(name, args, "agent", local)

    def test_personal_writes_and_queries_never_contact_upstream(self):
        self.assertEqual(self.call("memory_save", content="喝水")["routed"]["domain"], "personal")
        self.assertEqual(self.call("memory_recall", query="喝水")["count"], 3)
        for text in ("工单", "望舒", "工单和客户"):
            self.assertTrue(self.call("memory_save", content=text)["needsDomain"])
        self.assertEqual(len(self.local), 2)
        self.assertFalse(self.requests)
        self.assertIsNone(current_binding.get())

    def test_binding_and_explicit_domain(self):
        self.call("domain_bind", domain="A", team="red", project="望舒")
        self.assertTrue(self.call("memory_save", content="客户")["needsDomain"])
        self.assertFalse(self.requests)
        result = self.call("memory_save", content="日报")
        self.assertFalse(self.local)
        self.assertEqual(result["id"], "A::55")
        self.assertEqual(self.requests[-1]["params"]["arguments"], {"content": "日报", "team": "red", "project": "望舒"})
        self.assertEqual(self.call("memory_save", content="工单", domain="personal")["id"], "local")
        self.call("domain_bind", domain="personal")
        self.call("memory_get", id="A::55")
        self.assertEqual(self.requests[-1]["params"]["arguments"], {"id": "55"})
        with self.assertRaises(ValueError):
            self.call("memory_forget", domain="B", id="A::55")
        with self.assertRaises(ValueError):
            self.call("memory_save", domain="unknown", content="secret")

    def test_binding_precedence_and_http_isolation(self):
        current_client_info.set({"name": "WorkBot"})
        self.assertEqual(self.call("memory_save", content="x")["binding"]["domain"], "B")
        current_request_headers.set({"Mcp-Session-Id": "1", "X-Linkee-Cwd": "D:/work/demo"})
        self.assertEqual(self.call("memory_save", content="x")["binding"]["source"], "path")
        self.call("domain_bind", domain="B", session_key="demo")
        self.assertEqual(self.call("memory_save", content="x", session_key="demo")["binding"]["domain"], "B")
        current_request_headers.set({"Mcp-Session-Id": "2"})
        current_roots.set(("file:///D:/work/project",))
        self.assertEqual(self.call("memory_save", content="x", session_key="demo")["binding"]["domain"], "A")
        current_roots.set(())
        os.environ["LINKEE_CLIENT_CWD"] = "D:/work"
        self.assertEqual(self.call("memory_save", content="x")["binding"]["domain"], "A")

    def test_stdio_binding_does_not_leak_to_http_without_session(self):
        current_request_headers.set(None)
        current_client_info.set(None)
        os.environ["LINKEE_CLIENT_CWD"] = ""
        self.call("domain_bind", domain="A", team="red")
        current_request_headers.set({})
        current_client_info.set({"name": "Unmatched"})
        result = self.call("memory_save", content="个人日常记录")
        self.assertEqual(result["binding"]["domain"], "personal")

    def test_rank_and_brief(self):
        for query in ("工单", "客户", "望舒"):
            private = self.call("memory_recall", query=query)
            self.assertEqual({row["domain"] for row in private["results"]}, {"personal"})
        self.assertFalse(self.requests)
        result = self.call("memory_recall", domain=["personal", "A"], query="工单", top_k=4)
        self.assertEqual([row["domain"] for row in result["results"]], ["personal", "A"] * 2)
        self.assertEqual(result["events"][0]["domain"], "A")
        self.assertEqual(result["evidence"][0]["domain"], "A")
        self.assertNotIn("private", str(self.requests))
        self.call("domain_bind", domain="A", team="red")
        sections = self.call("memory_brief")["sections"]
        self.assertEqual(sections["member"]["items"][0]["id"], "mine")
        self.assertEqual(sections["team"]["items"][0]["id"], "A::1")
        self.assertEqual(self.call("memory_recall", domain="A", query="x")["count"], 5)
        self.assertEqual(self.call("memory_recall", domain="all", query="x")["count"], 8)

    def test_single_domain_tools_and_schema(self):
        original = [{"name": "kb_search", "description": "Search", "inputSchema": {"properties": {}}}]
        tools = self.gateway.tools(original)
        self.assertEqual(original[0]["inputSchema"]["properties"], {})
        self.assertEqual([tool["name"] for tool in tools], ["kb_search", "domains_list", "domain_bind"])
        self.assertTrue(all(tool["description"].startswith("【记忆网关】") for tool in tools))
        self.assertIn("domain_bind", self.gateway.instructions(""))
        self.call("domain_bind", domain="A", team="red")
        for name in ("kb_search", "db_query_sql", "graph_schema", "skill_list", "event_read", "memory_rollup"):
            self.assertEqual(self.call(name)["domain"], "A")
            self.assertEqual(self.requests[-1]["params"]["arguments"], {"team": "red"})
        self.assertEqual(self.call("kb_search", domain="personal")["domain"], "personal")
        self.assertEqual(len(self.local), 1)


    def test_timeout_and_circuit_breaker(self):
        self.simulate_timeout = True
        for _ in range(4):
            result = self.call("memory_recall", domain=["personal", "A"], query="无")
            self.assertEqual(result["count"], 3)
            self.assertIn("A", result["note"])
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.gateway.health()["upstreams"]["A"], "unavailable")
        with self.assertRaises(Unavailable):
            self.call("memory_save", domain="A", content="retry")
        self.assertEqual(len(self.local), 4)
        self.simulate_timeout = False
        with patch("linkeemem.gateway.upstream.time.monotonic", return_value=time.monotonic() + 61):
            self.assertEqual(self.call("memory_get", id="A::55")["id"], "A::55")
        self.assertEqual(self.gateway.health()["upstreams"]["A"], "ready")

    def test_handshake_terms_sse_and_404(self):
        self.sse = True
        info = self.call("domains_list")
        self.assertEqual(info["domains"][1]["teams"], ["red"])
        self.assertTrue(self.call("memory_save", content="鲲鹏")["needsDomain"])
        self.expired = True
        with self.assertLogs("linkeemem.gateway", level="INFO") as logs:
            self.call("memory_save", domain="A", content="must not be logged")
        self.assertNotIn("must not be logged", str(logs.output))
        self.assertNotIn(TOKEN, repr(info) + str(logs.output))
        self.assertEqual(sum(r["method"] == "initialize" for r in self.requests), 3)
        self.assertEqual(sum(r["params"].get("name") == "term_lookup" for r in self.requests), 2)


class GatewayHTTPTests(unittest.TestCase):
    def test_local_work_domain(self):
        from make_legacy_fixture import environment
        from linkeemem.auth import generate_keypair, load_gate, sign_rs256
        from linkeemem.engine.config import DataSettings
        from linkeemem.http_server import open_server
        from linkeemem.http_transport import HttpTransport
        from linkeemem.server import build_app

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, environment(root), clear=True))
        self.enterContext(patch.dict(DataSettings.model_config, env_file=None))
        app = build_app()
        self.addCleanup(app.evolution.close)
        private, _, public = generate_keypair()
        gate = load_gate({"LINKEE_AUTH_PUBLIC_KEY": public,
                          "LINKEE_ADMIN_TOKEN": "fixture-admin-012345",
                          "LINKEE_AUTH_STORE": str(root / "policy.json")})
        requests = []

        class CountingTransport(HttpTransport):
            def handle(self, method, path, headers, body):
                requests.append(path)
                return super().handle(method, path, headers, body)

        transport = CountingTransport(app, "", set(), gate=gate)
        server = open_server(transport, "127.0.0.1", 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(server.shutdown)
        now = int(time.time())
        token = sign_rs256(private, {"sub": "alice", "ws": "alpha", "wss": ["alpha", "beta"],
                                     "roles": {"alpha": "member", "beta": "member"}, "role": "member",
                                     "client": "gateway", "jti": "mock", "iat": now, "exp": now + 3600})
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        gateway = Gateway(Config({"A": Endpoint("A", url, token, 10, ("工单",))}))
        self.addCleanup(gateway.close)
        writes = []

        def personal(name, args, caller):
            if name == "memory_save":
                writes.append(args["content"])
            return {"results": [], "count": 0}

        def call(tool, **args):
            return gateway.dispatch(tool, args, "client", personal)

        call("memory_save", content="喜欢骑车")
        call("memory_recall", query="喜欢什么")
        call("memory_recall", query="涉及工单的个人计划")
        self.assertTrue(call("memory_save", content="工单一")["needsDomain"])
        self.assertFalse(requests)
        call("domain_bind", domain="A", team="beta")
        saved = call("memory_save", content="工单二已完成")
        self.assertEqual(writes, ["喜欢骑车"])
        self.assertTrue(saved["id"].startswith("A::"))
        self.assertTrue(requests)
        found = call("memory_recall", query="工单二")
        self.assertEqual(found["results"][0]["team"], "beta", found)
        call("domain_bind", domain="personal")
        self.assertEqual(call("memory_get", id=saved["id"], team="beta")["item"]["content"], "工单二已完成")
        self.assertFalse(call("memory_get", id=saved["id"], team="alpha")["found"])


class GatewayServiceIntegrationTests(unittest.TestCase):
    def test_server_and_mcp_adapter_expose_and_dispatch_gateway(self):
        gateway = Gateway(Config({"A": Endpoint("A", "https://a.invalid/mcp", TOKEN, 1, ("工单",))}),
                          transport=httpx.MockTransport(lambda request: self.fail("personal routing contacted upstream")))
        self.addCleanup(gateway.close)

        class Plane:
            def tool_definitions(self):
                return []

        class Service:
            def __init__(self):
                self.gateway = gateway
                self.plane = Plane()
                self.profile = "fixture"
                self.client_name = ""
                self.client_info = None
                self.calls = []

            _public_tool = LinkeeServer._public_tool
            _all_tools = LinkeeServer._all_tools
            _compact_descriptions = LinkeeServer._compact_descriptions
            tool_definitions = LinkeeServer.tool_definitions
            handle = LinkeeServer.handle
            call_tool = LinkeeServer.call_tool

            def _call_tool_local(self, name, arguments, caller="agent"):
                self.calls.append((name, dict(arguments), caller))
                return {"id": "local-1"}

        service = Service()
        definitions = service.tool_definitions()
        by_name = {tool["name"]: tool for tool in definitions}
        self.assertIn("domains_list", by_name)
        self.assertIn("domain_bind", by_name)
        self.assertTrue(by_name["memory_recall"]["description"].startswith("【记忆网关】"))
        self.assertIn("domain", by_name["memory_save"]["inputSchema"]["properties"])

        result = service.call_tool("memory_save", {"content": "周末练习木吉他"}, "fixture-client")
        self.assertEqual(result["routed"]["domain"], "personal")
        self.assertEqual(service.calls[-1], ("memory_save", {"content": "周末练习木吉他"}, "fixture-client"))

        hello = service.handle({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "fixture"}}})
        self.assertIn("这是记忆网关", hello["result"]["instructions"])
        sdk = create_mcp_server(service, instructions="通用说明")
        self.assertIn("这是记忆网关", sdk.instructions)
