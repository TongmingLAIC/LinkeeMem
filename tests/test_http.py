"""HTTP transport shares one process and keeps each client's name."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.http_server import Handler, LinKeeHTTPServer
from linkeemem.http_transport import HttpResponse, HttpTransport, read_settings
from test_linkeemem import build

TOKEN = "test-token-0123456789"


def post(transport, payload, *, session="", accept="application/json, text/event-stream", token=TOKEN, origin=""):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "authorization": f"Bearer {token}",
        "content-type": "application/json",
        "accept": accept,
        "content-length": str(len(raw)),
    }
    if session:
        headers["mcp-session-id"] = session
    if origin:
        headers["origin"] = origin
    return transport.handle("POST", "/mcp", headers, raw)


def decode(response):
    kind = response.headers.get("Content-Type", "")
    text = response.body.decode("utf-8")
    if kind.startswith("text/event-stream"):
        data = next(line[6:] for line in text.splitlines() if line.startswith("data: "))
        return json.loads(data)
    return json.loads(text) if text else None


def initialize(name):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": name, "version": "1.0"},
        },
    }


class HttpTransportTests(unittest.TestCase):
    def test_health_is_open_and_tools_require_the_token(self):
        with tempfile_server() as (transport, _plane):
            health = transport.handle("GET", "/health", {}, b"")
            self.assertEqual(health.status, 200)
            # 不带令牌也能看健康状态和实例编号；实例编号只是个哈希，看不出数据目录。
            payload = decode(health)
            self.assertEqual(payload["ok"], True)
            self.assertEqual(payload["instance"], transport.instance)
            self.assertRegex(payload["instance"], r"^[0-9a-f]{16}$")
            denied = post(transport, initialize("WorkBuddy"), token="wrong-token-0123456789")
            self.assertEqual(denied.status, 401)
            blocked = post(transport, initialize("WorkBuddy"), origin="https://evil.example")
            self.assertEqual(blocked.status, 403)

    def test_two_clients_keep_their_own_names(self):
        with tempfile_server() as (transport, plane):
            first = post(transport, initialize("WorkBuddy"))
            second = post(transport, initialize("OpenClaw"))
            self.assertEqual(first.status, 200)
            workbuddy = first.headers["Mcp-Session-Id"]
            openclaw = second.headers["Mcp-Session-Id"]
            self.assertNotEqual(workbuddy, openclaw)
            missing = post(
                transport,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            self.assertEqual(missing.status, 400)
            for session, content in ((workbuddy, "来自 WorkBuddy"), (openclaw, "来自 OpenClaw")):
                saved = post(
                    transport,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "memory_save", "arguments": {"content": content}},
                    },
                    session=session,
                )
                self.assertEqual(saved.status, 200, decode(saved))
            writes = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
            self.assertEqual([item["metadata"]["agent"] for item in writes], ["WorkBuddy", "OpenClaw"])
            self.assertTrue(all(item["profile"] == "shared" for item in writes))
            notice = post(
                transport,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                session=workbuddy,
            )
            self.assertEqual(notice.status, 202)
            self.assertEqual(notice.body, b"")
            removed = transport.handle(
                "DELETE",
                "/mcp",
                {"authorization": f"Bearer {TOKEN}", "mcp-session-id": workbuddy},
                b"",
            )
            self.assertEqual(removed.status, 200)
            gone = post(transport, {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}}, session=workbuddy)
            self.assertEqual(gone.status, 404)

    def test_event_stream_and_remote_origin(self):
        with tempfile_server(origins={"https://mem.example.com"}) as (transport, _plane):
            response = post(
                transport,
                initialize("Cursor"),
                accept="application/json, text/event-stream",
                origin="https://mem.example.com",
            )
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers["Content-Type"].startswith("application/json"))
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], "https://mem.example.com")
            self.assertEqual(decode(response)["result"]["serverInfo"]["name"], "linkeemem")
            rejected = transport.handle(
                "POST",
                "/mcp",
                {
                    "authorization": f"Bearer {TOKEN}",
                    "content-type": "application/json",
                    "accept": "application/json",
                    "content-length": "2",
                    "mcp-protocol-version": "1999-01-01",
                },
                b"{}",
            )
            self.assertEqual(rejected.status, 400)

    def test_settings_reject_a_short_token(self):
        with self.assertRaises(ValueError):
            read_settings({"LINKEE_MCP_TOKEN": "short"})
        host, port, token, origins = read_settings(
            {"LINKEE_MCP_TOKEN": TOKEN, "LINKEE_HTTP_ALLOWED_ORIGINS": "https://mem.example.com"}
        )
        self.assertEqual((host, port, token), ("127.0.0.1", 8765, TOKEN))
        self.assertEqual(origins, {"https://mem.example.com"})


class HttpServerTests(unittest.TestCase):
    def test_mcp_socket_responses_have_one_content_length(self):
        with tempfile_server() as (transport, _plane):
            httpd = LinKeeHTTPServer(("127.0.0.1", 0), Handler)
            httpd.transport = transport
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            connection = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            try:
                session = ""
                for payload, expected_status in (
                    (initialize("WorkBuddy"), 200),
                    ({"jsonrpc": "2.0", "method": "notifications/initialized"}, 202),
                    ({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, 200),
                ):
                    headers = {
                        "Authorization": f"Bearer {TOKEN}",
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    }
                    if session:
                        headers["Mcp-Session-Id"] = session
                    connection.request("POST", "/mcp", json.dumps(payload), headers)
                    response = connection.getresponse()
                    body = response.read()
                    self.assertEqual(response.status, expected_status, body)
                    lengths = [value for key, value in response.getheaders() if key.lower() == "content-length"]
                    self.assertEqual(lengths, [str(len(body))])
                    self.assertIsNone(response.getheader("Transfer-Encoding"))
                    if payload["method"] == "initialize":
                        session = response.getheader("Mcp-Session-Id")
                        self.assertTrue(session)
                        connection.request("GET", "/mcp", headers={
                            "Authorization": f"Bearer {TOKEN}",
                            "Accept": "text/event-stream",
                            "Mcp-Session-Id": session,
                        })
                        stream_response = connection.getresponse()
                        stream_response.read()
                        self.assertEqual(stream_response.status, 405)
                        self.assertEqual(stream_response.getheader("Allow"), "POST, DELETE, OPTIONS")
                    elif payload["method"] == "tools/list":
                        self.assertTrue(json.loads(body)["result"]["tools"])
            finally:
                connection.close()
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_socket_health(self):
        with tempfile_server() as (transport, _plane):
            httpd = LinKeeHTTPServer(("127.0.0.1", 0), Handler)
            httpd.transport = transport
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                port = httpd.server_address[1]
                connection = HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("GET", "/health")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                payload = json.loads(response.read())
                self.assertEqual(payload["ok"], True)
                self.assertEqual(payload["instance"], transport.instance)
                connection.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_socket_accepts_put(self):
        # 管理平台对齐授权和吊销记录用的是 PUT /admin/policy。以前没有这个方法，标准库会直接回 501。
        seen = []

        class Recorder:
            def handle(self, method, path, headers, body):
                seen.append((method, path))
                return HttpResponse(200, {"Content-Type": "application/json"}, b"{}")

        httpd = LinKeeHTTPServer(("127.0.0.1", 0), Handler)
        httpd.transport = Recorder()
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            connection.request("PUT", "/admin/policy", body=b"{}", headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            response.read()
            connection.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        self.assertEqual(response.status, 200)
        self.assertEqual(seen, [("PUT", "/admin/policy")])

    def test_a_second_listener_cannot_share_the_port(self):
        # Windows 上带 SO_REUSEADDR 时第二个进程能"成功"绑到同一个端口，请求被随意分给其中一个。
        first = LinKeeHTTPServer(("127.0.0.1", 0), Handler)
        try:
            with self.assertRaises(OSError):
                LinKeeHTTPServer(first.server_address, Handler)
        finally:
            first.server_close()

    def test_socket_keeps_the_query_string(self):
        seen = []

        class Recorder:
            def handle(self, method, path, headers, body):
                seen.append(path)
                return HttpResponse(200, {"Content-Type": "application/json"}, b"{}")

        httpd = LinKeeHTTPServer(("127.0.0.1", 0), Handler)
        httpd.transport = Recorder()
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            connection.request("GET", "/admin/experiences?workspace=alpha")
            connection.getresponse().read()
            connection.request("GET", "/health")
            connection.getresponse().read()
            connection.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        self.assertEqual(seen, ["/admin/experiences?workspace=alpha", "/health"])


class tempfile_server:
    def __init__(self, origins=None):
        self.origins = origins or set()
        self.stack = None

    def __enter__(self):
        import tempfile

        self.stack = tempfile.TemporaryDirectory()
        directory = self.stack.__enter__()
        server, plane = build(directory)
        self.server = server
        return HttpTransport(server, TOKEN, set(self.origins)), plane

    def __exit__(self, exc_type, exc, tb):
        self.server.evolution.store.close()
        return self.stack.__exit__(exc_type, exc, tb)


class TokenSettingsTests(unittest.TestCase):
    def test_generate_persist_and_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp_token"
            env = {"LINKEE_MCP_TOKEN_FILE": str(path)}
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                token = read_settings(env)[2]
                self.assertEqual(read_settings(env)[2], token)
            self.assertGreaterEqual(len(token), 32)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), token)
            self.assertNotIn(token, log.getvalue())

    def test_environment_overrides_file_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp_token"
            env = {"LINKEE_MCP_TOKEN_FILE": str(path), "LINKEE_MCP_TOKEN": TOKEN}
            self.assertEqual(read_settings(env)[2], TOKEN)
            self.assertFalse(path.exists())

    def test_invalid_saved_token_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp_token"
            path.write_text("short", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_settings({"LINKEE_MCP_TOKEN_FILE": str(path)})
            self.assertEqual(path.read_text(encoding="utf-8"), "short")

    def test_concurrent_startups_share_token(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp_token"
            env = {"LINKEE_MCP_TOKEN_FILE": str(path)}
            with ThreadPoolExecutor(max_workers=4) as pool:
                tokens = list(pool.map(lambda _: read_settings(env)[2], range(8)))
            self.assertEqual(len(set(tokens)), 1)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), tokens[0])

    def test_default_path_and_invalid_port(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            with patch("linkeemem.http_transport.product_root", return_value=Path(directory)):
                with self.assertRaises(ValueError):
                    read_settings({"LINKEE_HTTP_PORT": "invalid"})
                path = Path(directory) / "data" / "http" / "mcp_token"
                self.assertFalse(path.exists())
                log = io.StringIO()
                with contextlib.redirect_stderr(log):
                    self.assertEqual(read_settings({})[2], path.read_text(encoding="utf-8").strip())
                self.assertNotIn(path.read_text(encoding="utf-8").strip(), log.getvalue())


if __name__ == "__main__":
    unittest.main()
