"""HTTP transport shares one process and keeps each client's name."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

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
    def test_http_default_and_explicit_full_are_visible_over_mcp(self):
        from linkeemem import http_server

        def inspect_tools(transport, host, port):
            reply = post(transport, {"jsonrpc": "2.0", "method": "tools/list", "id": 2, "params": {}})
            names = {t["name"] for t in decode(reply)["result"]["tools"]}
            self.assertIn("session_checkpoint", names)
            self.assertEqual("records_search" in names, records != "0")
            self.assertEqual("event_read" in names, records != "0")
            self.assertEqual("records_ingest" in names, profile == "full" and records != "0")
            self.assertEqual("conflict_list" in names, profile == "full")

        for profile, records in ((None, None), (None, "0"), (None, "1"),
                                 ("full", None), ("full", "0"), ("full", "1")):
            with (
                self.subTest(profile=profile, records=records),
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.dict(os.environ, {}),
            ):
                os.environ.pop("LINKEE_RECORDS", None)
                if records is not None:
                    os.environ["LINKEE_RECORDS"] = records
                os.environ.pop("LINKEE_TOOL_PROFILE", None)
                if profile:
                    os.environ["LINKEE_TOOL_PROFILE"] = profile
                app, _ = build(tmp)
                with (
                    mock.patch.object(http_server, "prepare_environment"),
                    mock.patch.object(http_server, "read_settings", return_value=("127.0.0.1", 0, TOKEN, [])),
                    mock.patch.object(http_server, "load_gate", return_value=None),
                    mock.patch.object(http_server, "build_app", return_value=app),
                    mock.patch.object(app.tidy, "start"),
                    mock.patch.object(http_server, "serve", side_effect=inspect_tools),
                ):
                    http_server.main()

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
            # 没握手就直接列工具也行：服务是无状态的，不再要求先建会话。
            missing = post(
                transport,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            self.assertEqual(missing.status, 200)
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
            # 结束会话后再来：不再 404。不少客户端（DSH 就是）收到 404 不会重新握手，表现为“连接不上”。
            again = post(transport, {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}}, session=workbuddy)
            self.assertEqual(again.status, 200)

    def test_a_stale_session_keeps_working_and_loses_only_the_handshake_name(self):
        """会话过期、服务重启后客户端带着旧会话编号再来：照常服务，只是握手名要靠请求头或重新握手。"""
        with tempfile_server() as (transport, plane):
            opened = post(transport, initialize("DSH"))
            stale = opened.headers["Mcp-Session-Id"]
            # 模拟握手记录已不在（过期或重启）：这里用一个从没登记过的会话编号。
            forged = "0" * 32
            for session in (stale, forged):
                listed = post(transport, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session=session)
                self.assertEqual(listed.status, 200, listed.body)
            saved = post(
                transport,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "memory_save", "arguments": {"content": "旧会话写的"}}},
                session=stale,
            )
            self.assertEqual(saved.status, 200, saved.body)
            writes = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
            self.assertEqual(writes[-1]["metadata"]["agent"], "DSH")
            # 从没握手过的会话编号：没有握手名，退回通用名；带 X-Linkee-Agent 时用它。
            anonymous = post(
                transport,
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                 "params": {"name": "memory_save", "arguments": {"content": "匿名会话写的"}}},
                session=forged,
            )
            self.assertEqual(anonymous.status, 200, anonymous.body)
            named = transport.handle(
                "POST",
                "/mcp",
                {
                    "authorization": f"Bearer {TOKEN}",
                    "content-type": "application/json",
                    "accept": "application/json",
                    "content-length": "92",
                    "mcp-session-id": forged,
                    "x-linkee-agent": "KeeCo",
                },
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                            "params": {"name": "memory_save", "arguments": {"content": "请求头报名"}}}).encode(),
            )
            self.assertEqual(named.status, 200, named.body)
            writes = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
            self.assertEqual([item["metadata"]["agent"] for item in writes[-2:]], ["agent", "KeeCo"])

    def test_handshake_names_are_kept_apart_by_credential(self):
        """换个令牌不能借别人的握手名，且超出容量时会淘汰最久没用的记录。"""
        from linkeemem.mcp_adapter import HandshakeRegistry

        registry = HandshakeRegistry(capacity=2, ttl=60)
        registry.remember("s1", {"name": "WorkBuddy"}, credential="jti-a")
        self.assertEqual(registry.lookup("s1", "jti-a"), {"name": "WorkBuddy"})
        self.assertIsNone(registry.lookup("s1", "jti-b"))
        registry.remember("s2", {"name": "DSH"}, credential="jti-a")
        registry.remember("s3", {"name": "KeeCo"}, credential="jti-a")
        self.assertIsNone(registry.lookup("s1", "jti-a"))
        self.assertEqual(registry.lookup("s3", "jti-a"), {"name": "KeeCo"})

    def test_chunked_and_header_less_requests_are_accepted(self):
        with tempfile_server() as (transport, _plane):
            # 不带 Accept：本服务只回 JSON，按能收 JSON 处理，不再 406。
            raw = json.dumps(initialize("NoAccept")).encode()
            bare = transport.handle(
                "POST", "/mcp",
                {"authorization": f"Bearer {TOKEN}", "content-type": "application/json", "content-length": str(len(raw))},
                raw,
            )
            self.assertEqual(bare.status, 200, bare.body)
            # 只认 text/event-stream 的客户端收不了 JSON，照旧 406。
            sse_only = post(transport, initialize("SseOnly"), accept="text/event-stream")
            self.assertEqual(sse_only.status, 406)
            # 分块传输的请求体没有 Content-Length：外层读完后整体交进来，这里验证 transport 不再要这个头。
            chunked = transport.handle(
                "POST", "/mcp",
                {"authorization": f"Bearer {TOKEN}", "content-type": "application/json",
                 "accept": "application/json, text/event-stream", "transfer-encoding": "chunked"},
                json.dumps(initialize("Chunked")).encode(),
            )
            self.assertEqual(chunked.status, 200, chunked.body)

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

    def test_socket_accepts_chunked_post_and_keeps_connection_alive(self):
        with tempfile_server() as (transport, _plane):
            httpd = LinKeeHTTPServer(("127.0.0.1", 0), Handler)
            httpd.transport = transport
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            connection = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            try:
                body = json.dumps(initialize("ChunkedClient")).encode("utf-8")
                part1, part2 = body[:30], body[30:]
                connection.putrequest("POST", "/mcp")
                connection.putheader("Authorization", f"Bearer {TOKEN}")
                connection.putheader("Content-Type", "application/json")
                connection.putheader("Accept", "application/json, text/event-stream")
                connection.putheader("Transfer-Encoding", "chunked")
                connection.endheaders()
                connection.send(f"{len(part1):x}\r\n".encode() + part1 + b"\r\n")
                connection.send(f"{len(part2):x}\r\n".encode() + part2 + b"\r\n0\r\n\r\n")
                first = connection.getresponse()
                first_body = first.read()
                self.assertEqual(first.status, 200, first_body)
                session = first.getheader("Mcp-Session-Id")
                self.assertTrue(session)

                # 同一条 TCP 连接上继续发第二个请求，验证 chunked 尾行已读干净，连接未错位。
                connection.request(
                    "POST",
                    "/mcp",
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                    {
                        "Authorization": f"Bearer {TOKEN}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Mcp-Session-Id": session,
                    },
                )
                second = connection.getresponse()
                second_body = second.read()
                self.assertEqual(second.status, 200, second_body)
                self.assertTrue(json.loads(second_body)["result"]["tools"])
            finally:
                connection.close()
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)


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
