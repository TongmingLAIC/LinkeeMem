"""stdio 进程顺带开的本机页面：谁提供、怎么认同伴、同伴走了怎么接管。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem import local_console
from linkeemem.http_server import open_server
from linkeemem.http_transport import HttpTransport
from test_linkeemem import build

TOKEN = "test-token-0123456789"


def free_port() -> int:
    """问系统要一个当前空闲的本机端口。用完就放开，稍后再拿来监听。"""
    with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def listening(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    except OSError:
        return False
    return True


def fetch(port: int, path: str) -> tuple[int, str, bytes]:
    """直接请求本机端口，不走系统代理。"""
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.getheader("Content-Type") or "", response.read()
    finally:
        connection.close()


def get(port: int, path: str) -> tuple[int, dict]:
    status, _content_type, body = fetch(port, path)
    return status, json.loads(body) if body else {}


class Foreign(BaseHTTPRequestHandler):
    """别的程序，或者另一份数据的页面：同样答应 /health，但实例编号不一样。"""

    instance = "somebody-else"

    def do_GET(self) -> None:
        body = json.dumps({"ok": True, "instance": self.instance}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


def serve(httpd: ThreadingHTTPServer) -> tuple[threading.Thread, callable]:
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def stop() -> None:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    return thread, stop


class LocalConsoleTests(unittest.TestCase):
    def setUp(self):
        self.stack = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        directory = Path(self.stack.__enter__())
        env = {key: value for key, value in os.environ.items() if not key.startswith(("LINKEE_", "SKILL_EVOLUTION_"))}
        env.update(
            {
                "LINKEE_DATA_ROOT": str(directory / "root"),
                "SKILL_EVOLUTION_DATA_DIR": str(directory / "evolution"),
                "LINKEE_MCP_TOKEN": TOKEN,
            }
        )
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server, _plane = build(str(directory))
        self.addCleanup(self.server.evolution.store.close)
        self.addCleanup(self.stack.__exit__, None, None, None)
        self.http_port = free_port()
        self.ports = [free_port(), free_port(), free_port()]

    def console(self, ports: list[int] | None = None) -> local_console.LocalConsole:
        console = local_console.LocalConsole(self.server, TOKEN, self.http_port, self.ports if ports is None else ports)
        self.addCleanup(console.close)
        return console

    def test_first_one_serves_and_the_others_follow(self):
        one = self.console()
        self.assertEqual(one.ensure(), f"http://127.0.0.1:{self.ports[0]}/")
        self.assertTrue(one.serving)
        two = self.console()
        self.assertEqual(two.ensure(), one.url)
        self.assertFalse(two.serving)
        three = self.console()
        self.assertEqual(three.ensure(), one.url)
        self.assertFalse(three.serving)
        # 页面和 /health 有，/admin 要令牌，/mcp 没有。
        status, health = get(self.ports[0], "/health")
        self.assertEqual((status, health["ok"], health["instance"]), (200, True, one._transport.instance))
        self.assertRegex(health["version"], r"^\d+\.\d+\.\d+")
        status, content_type, body = fetch(self.ports[0], "/")
        self.assertEqual((status, content_type[:9]), (200, "text/html"))
        self.assertIn(b'<div id="root"></div>', body)
        self.assertEqual(get(self.ports[0], "/mcp")[0], 404)
        self.assertEqual(get(self.ports[0], "/admin/overview")[0], 401)

    def test_followers_take_over_when_the_one_serving_leaves(self):
        one = self.console()
        one.ensure()
        two = self.console()
        two.ensure()
        url, port = one.url, self.ports[0]
        one.close()
        self.assertFalse(listening(port))
        two.check()
        self.assertTrue(two.serving)
        self.assertEqual(two.url, url)
        self.assertEqual(get(port, "/health")[1]["instance"], two._transport.instance)

    def test_a_follower_keeps_following_while_the_other_one_is_up(self):
        one = self.console()
        one.ensure()
        two = self.console()
        two.ensure()
        two.check()
        self.assertFalse(two.serving)
        self.assertEqual(two.url, one.url)

    def test_uses_the_http_entry_when_it_is_the_same_data(self):
        httpd = open_server(HttpTransport(self.server, TOKEN, set(), allow_mcp=False), "127.0.0.1", self.http_port)
        _thread, stop = serve(httpd)
        try:
            console = self.console()
            self.assertEqual(console.ensure(), f"http://127.0.0.1:{self.http_port}/")
            self.assertFalse(console.serving)
            # 只是跟着用，HTTP 入口的端口上还是原来那一个监听。
            self.assertEqual(get(self.http_port, "/health")[1]["instance"], httpd.transport.instance)
        finally:
            stop()

    def test_a_different_dataset_on_the_http_port_is_not_followed(self):
        other = ThreadingHTTPServer(("127.0.0.1", self.http_port), Foreign)
        _thread, stop = serve(other)
        try:
            console = self.console()
            self.assertEqual(console.ensure(), f"http://127.0.0.1:{self.ports[0]}/")
            self.assertTrue(console.serving)
        finally:
            stop()

    def test_skips_ports_held_by_someone_else(self):
        foreign = ThreadingHTTPServer(("127.0.0.1", self.ports[0]), Foreign)
        _thread, stop = serve(foreign)
        try:
            console = self.console()
            self.assertEqual(console.ensure(), f"http://127.0.0.1:{self.ports[1]}/")
            self.assertTrue(console.serving)
        finally:
            stop()

    def test_never_takes_the_http_port_and_copes_without_ports(self):
        empty = self.console(ports=[])
        self.assertEqual(empty.ensure(), "")
        self.assertFalse(empty.serving)
        self.assertFalse(listening(self.http_port))

    def test_enabled_and_ports(self):
        self.assertTrue(local_console.enabled({}))
        self.assertTrue(local_console.enabled({"LINKEE_LOCAL_CONSOLE": "1"}))
        for value in ("0", "off", "false", "no", "OFF"):
            self.assertFalse(local_console.enabled({"LINKEE_LOCAL_CONSOLE": value}), value)
        self.assertEqual(local_console.ports({}), (8765, list(range(8766, 8776))))
        self.assertEqual(local_console.ports({"LINKEE_HTTP_PORT": "9000", "LINKEE_LOCAL_CONSOLE_PORT": "9100"}), (9000, list(range(9100, 9110))))
        self.assertEqual(local_console.ports({"LINKEE_HTTP_PORT": "nope", "LINKEE_LOCAL_CONSOLE_PORT": "70000"}), (8765, list(range(8766, 8776))))

    def test_start_reports_what_happened_and_never_breaks_stdio(self):
        environ = {
            "LINKEE_MCP_TOKEN": TOKEN,
            "LINKEE_HTTP_PORT": str(self.http_port),
            "LINKEE_LOCAL_CONSOLE_PORT": str(self.ports[0]),
        }
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            # 探一个没人听的端口要一两秒，所以 start 本身不等它，立刻返回。
            begun = time.perf_counter()
            console = local_console.start(self.server, environ)
            self.assertLess(time.perf_counter() - begun, 1.0)
            self.assertTrue(console.ready.wait(20))
            self.assertIn(f"本机页面 http://127.0.0.1:{self.ports[0]}/", stderr.getvalue())
            # 第一个还在提供，第二个只是跟着用。
            follower = local_console.start(self.server, environ)
            self.assertTrue(follower.ready.wait(20))
            self.assertIn("本机页面由另一个 LinkeeMem 进程提供", stderr.getvalue())
            self.assertFalse(follower.serving)
            follower.close()
            console.close()
        self.assertIsNone(local_console.start(self.server, {"LINKEE_LOCAL_CONSOLE": "0", **environ}))
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            # 令牌太短：页面起不来，但不能把 MCP 一起带倒。
            self.assertIsNone(local_console.start(self.server, {**environ, "LINKEE_MCP_TOKEN": "short"}))
            self.assertIn("本机页面没有启动", stderr.getvalue())

    def test_server_main_opens_the_console_next_to_stdio(self):
        opened = mock.Mock()
        fake = mock.Mock()
        with (
            mock.patch("linkeemem.server.prepare_environment"),
            mock.patch("linkeemem.server.build_app", return_value=fake),
            mock.patch("linkeemem.local_console.start", return_value=opened) as start,
            mock.patch("linkeemem.mcp_adapter.create_server", return_value=None),
            mock.patch("linkeemem.mcp_adapter.run_stdio") as run,
        ):
            from linkeemem import server

            server.main()
        start.assert_called_once_with(fake)
        run.assert_called_once_with(None)
        opened.close.assert_called_once()
        fake.evolution.close.assert_called_once()
        # run_stdio 出错也要把两边都收好。
        with (
            mock.patch("linkeemem.server.prepare_environment"),
            mock.patch("linkeemem.server.build_app", return_value=fake),
            mock.patch("linkeemem.local_console.start", return_value=None),
            mock.patch("linkeemem.mcp_adapter.create_server", return_value=None),
            mock.patch("linkeemem.mcp_adapter.run_stdio", side_effect=RuntimeError("boom")),
        ):
            from linkeemem import server

            with self.assertRaises(RuntimeError):
                server.main()
        self.assertEqual(fake.evolution.close.call_count, 2)


if __name__ == "__main__":
    unittest.main()
