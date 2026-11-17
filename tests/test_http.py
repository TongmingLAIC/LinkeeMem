"""Exercise both protocol revisions on the SDK's HTTP app."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.http_server import create_http_app
from linkeemem.http_transport import read_settings
from test_linkeemem import build

TOKEN = "test-token-0123456789"
MODERN = "2026-07-28"
LEGACY = "2025-06-18"


def legacy(name):
    return {"protocolVersion": LEGACY, "capabilities": {}, "clientInfo": {"name": name, "version": "1"}}


def modern(caller, **params):
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    if caller is not None:
        meta["io.modelcontextprotocol/clientInfo"] = {"name": caller, "version": "1"}
    return {**params, "_meta": meta}


def post(client, method, params=None, *, protocol=None, session=None, token=TOKEN, origin=None, request_id=1):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    if protocol:
        headers.update({"MCP-Protocol-Version": protocol, "Mcp-Method": method})
        if method == "tools/call":
            headers["Mcp-Name"] = params["name"]
    if session:
        headers["Mcp-Session-Id"] = session
    if origin:
        headers["Origin"] = origin
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return client.post("/mcp", headers=headers, json=message)


@contextlib.contextmanager
def http_client(origins=(), token=TOKEN):
    with tempfile.TemporaryDirectory() as directory:
        server, plane = build(directory)
        try:
            with TestClient(create_http_app(server, token, set(origins))) as client:
                yield client, plane
        finally:
            server.evolution.store.close()


class HttpTransportTests(unittest.TestCase):
    def test_health_is_open_and_tools_require_the_token(self):
        with http_client() as (client, _plane):
            health = client.get("/health")
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json(), {"ok": True})
            denied = post(client, "initialize", legacy("WorkBuddy"), token="wrong-token-0123456789")
            self.assertEqual(denied.status_code, 401)
            self.assertEqual(denied.headers["WWW-Authenticate"], "Bearer")
            blocked = post(client, "initialize", legacy("WorkBuddy"), origin="https://evil.example")
            self.assertEqual(blocked.status_code, 403)

    def test_legacy_clients_keep_their_own_names(self):
        with http_client() as (client, plane):
            sessions = {}
            for name in ("WorkBuddy", "OpenClaw"):
                response = post(client, "initialize", legacy(name))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["result"]["protocolVersion"], LEGACY)
                sessions[name] = response.headers["Mcp-Session-Id"]
                notice = post(client, "notifications/initialized", session=sessions[name], request_id=None)
                self.assertEqual(notice.status_code, 202)
                self.assertEqual(notice.content, b"")
            self.assertNotEqual(*sessions.values())
            self.assertEqual(post(client, "tools/list").status_code, 400)
            for name, session in sessions.items():
                self.assertEqual(post(client, "tools/list", session=session).status_code, 200)
                saved = post(
                    client, "tools/call", {"name": "memory_save", "arguments": {"content": name}}, session=session,
                )
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertIn("structuredContent", saved.json()["result"])
            writes = [args for name, args in plane.calls if name == "lk_memory_save"]
            self.assertEqual([item["metadata"]["agent"] for item in writes], list(sessions))
            self.assertTrue(all(item["profile"] == "shared" for item in writes))

            headers = {"Authorization": f"Bearer {TOKEN}", "Mcp-Session-Id": sessions["WorkBuddy"]}
            self.assertIn(client.delete("/mcp", headers=headers).status_code, (200, 204))
            self.assertEqual(post(client, "tools/list", session=sessions["WorkBuddy"]).status_code, 404)

    def test_modern_requests_need_no_session_and_keep_concurrent_callers_separate(self):
        with http_client() as (client, plane):
            listed = post(client, "tools/list", modern(None), protocol=MODERN)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertNotIn("Mcp-Session-Id", listed.headers)
            tools = listed.json()["result"]
            self.assertEqual(tools["resultType"], "complete")
            self.assertIn("ttlMs", tools)
            self.assertIn("cacheScope", tools)
            self.assertIn("memory_save", {tool["name"] for tool in tools["tools"]})
            discovered = post(client, "server/discover", modern(None), protocol=MODERN)
            self.assertEqual(discovered.status_code, 200, discovered.text)

            def save(name):
                arguments = {"content": name}
                if name == "override":
                    arguments["agentId"] = "manual"
                params = modern(name, name="memory_save", arguments=arguments)
                response = post(client, "tools/call", params, protocol=MODERN)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["result"]["resultType"], "complete")
                self.assertNotIn("Mcp-Session-Id", response.headers)

            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(save, ["WorkBuddy", "OpenClaw", "override"]))
            writes = {item["content"]: item["metadata"]["agent"] for item in plane.saved}
            self.assertEqual(writes, {"WorkBuddy": "WorkBuddy", "OpenClaw": "OpenClaw", "override": "manual"})
            recall = post(client, "tools/call", modern(None, name="memory_recall", arguments={"query": "WorkBuddy"}), protocol=MODERN)
            self.assertEqual(recall.status_code, 200, recall.text)
            self.assertTrue(recall.json()["result"]["structuredContent"]["results"])

    def test_remote_origin_and_protocol_validation(self):
        origin = "https://mem.example.com"
        with http_client(origins={origin}) as (client, _plane):
            response = client.options("/mcp", headers={"Origin": origin})
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], origin)
            self.assertIn("Mcp-Name", response.headers["Access-Control-Allow-Headers"])
            authorized = post(client, "tools/list", modern(None), protocol=MODERN, origin=origin)
            self.assertEqual(authorized.headers["Access-Control-Allow-Origin"], origin)
            mismatch = post(client, "tools/list", modern(None), protocol="1999-01-01")
            self.assertEqual(mismatch.status_code, 400, mismatch.text)
            self.assertEqual(mismatch.json()["error"]["code"], -32020)

    def test_settings_reject_a_short_token(self):
        with self.assertRaises(ValueError):
            read_settings({"LINKEE_MCP_TOKEN": "short"})
        host, port, token, origins = read_settings(
            {"LINKEE_MCP_TOKEN": TOKEN, "LINKEE_HTTP_ALLOWED_ORIGINS": "https://mem.example.com"}
        )
        self.assertEqual((host, port, token, origins), ("127.0.0.1", 8765, TOKEN, {"https://mem.example.com"}))


class TokenSettingsTests(unittest.TestCase):
    def test_generate_persist_and_authenticate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "http" / "mcp_token"
            env = {"LINKEE_MCP_TOKEN_FILE": str(path)}
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                token = read_settings(env)[2]
                self.assertEqual(read_settings(env)[2], token)
            self.assertGreaterEqual(len(token), 32)
            self.assertEqual(path.read_text().strip(), token)
            self.assertNotIn(token, log.getvalue())
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with http_client(token=token) as (client, _plane):
                self.assertEqual(post(client, "initialize", legacy("client"), token=token).status_code, 200)
                self.assertEqual(post(client, "initialize", legacy("client"), token=TOKEN).status_code, 401)

    def test_environment_overrides_file_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp_token"
            env = {"LINKEE_MCP_TOKEN_FILE": str(path), "LINKEE_MCP_TOKEN": TOKEN}
            self.assertEqual(read_settings(env)[2], TOKEN)
            self.assertFalse(path.exists())
            path.write_text("existing-token-0123456789")
            self.assertEqual(read_settings(env)[2], TOKEN)
            self.assertEqual(path.read_text(), "existing-token-0123456789")

    def test_invalid_saved_token_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp_token"
            path.write_text("short")
            with self.assertRaises(ValueError):
                read_settings({"LINKEE_MCP_TOKEN_FILE": str(path)})
            self.assertEqual(path.read_text(), "short")

    def test_concurrent_startups_share_token(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp_token"
            env = {"LINKEE_MCP_TOKEN_FILE": str(path)}
            with ThreadPoolExecutor(max_workers=4) as pool:
                tokens = list(pool.map(lambda _: read_settings(env)[2], range(8)))
            self.assertEqual(len(set(tokens)), 1)
            self.assertEqual(path.read_text().strip(), tokens[0])

    def test_default_path_and_invalid_port(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            with patch("linkeemem.http_transport.product_root", return_value=Path(directory)):
                with self.assertRaises(ValueError):
                    read_settings({"LINKEE_HTTP_PORT": "invalid"})
                path = Path(directory) / "data" / "http" / "mcp_token"
                self.assertFalse(path.exists())
                self.assertEqual(read_settings({})[2], path.read_text().strip())



if __name__ == "__main__":
    unittest.main()
