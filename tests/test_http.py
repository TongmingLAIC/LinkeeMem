"""HTTP transport shares one process and keeps each client's name."""
from __future__ import annotations

import contextlib
import io
import json
import socket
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
            self.assertEqual(decode(health), {"ok": True})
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

    def test_get_mcp_answers_405_and_keeps_serving(self):
        with tempfile_server() as (transport, _plane):
            session = post(transport, initialize("WorkBuddy")).headers["Mcp-Session-Id"]
            # Before the fix this call never returned and starved the event loop,
            # so it runs in a thread and is bounded by a timeout.
            outcome = {}

            def get():
                try:
                    outcome["response"] = transport.handle(
                        "GET",
                        "/mcp",
                        {"authorization": f"Bearer {TOKEN}", "accept": "text/event-stream", "mcp-session-id": session},
                        b"",
                    )
                except BaseException as exc:
                    outcome["error"] = exc

            worker = threading.Thread(target=get, daemon=True)
            worker.start()
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive(), "GET /mcp did not answer within 10 seconds")
            if "error" in outcome:
                raise outcome["error"]
            self.assertEqual(outcome["response"].status, 405, decode(outcome["response"]))
            self.assertEqual(outcome["response"].headers["Allow"], "POST, DELETE")
            later = post(transport, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session=session)
            self.assertEqual(later.status, 200, decode(later))
            fresh = post(transport, initialize("OpenClaw"))
            self.assertEqual(fresh.status, 200, decode(fresh))

    def test_settings_reject_a_short_token(self):
        with self.assertRaises(ValueError):
            read_settings({"LINKEE_MCP_TOKEN": "short"})
        host, port, token, origins = read_settings(
            {"LINKEE_MCP_TOKEN": TOKEN, "LINKEE_HTTP_ALLOWED_ORIGINS": "https://mem.example.com"}
        )
        self.assertEqual((host, port, token), ("127.0.0.1", 8765, TOKEN))
        self.assertEqual(origins, {"https://mem.example.com"})


class HttpServerTests(unittest.TestCase):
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
                self.assertEqual(json.loads(response.read()), {"ok": True})
                connection.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_socket_sends_a_single_content_length(self):
        with tempfile_server() as (transport, _plane):
            httpd = LinKeeHTTPServer(("127.0.0.1", 0), Handler)
            httpd.transport = transport
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                raw = json.dumps(initialize("WorkBuddy")).encode("utf-8")
                request = b"\r\n".join(
                    [
                        b"POST /mcp HTTP/1.1",
                        b"Host: 127.0.0.1",
                        b"Content-Type: application/json",
                        b"Accept: application/json, text/event-stream",
                        b"Authorization: Bearer " + TOKEN.encode("ascii"),
                        b"Content-Length: " + str(len(raw)).encode("ascii"),
                        b"Connection: close",
                        b"",
                        raw,
                    ]
                )
                head = b""
                with socket.create_connection(httpd.server_address, timeout=5) as client:
                    client.sendall(request)
                    while b"\r\n\r\n" not in head:
                        chunk = client.recv(4096)
                        self.assertTrue(chunk, "connection closed before the response headers arrived")
                        head += chunk
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)
        lengths = [line for line in head.split(b"\r\n")[1:] if line.lower().startswith(b"content-length")]
        # Two Content-Length fields make Node's fetch reject the whole response.
        self.assertEqual(len(lengths), 1, lengths)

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
