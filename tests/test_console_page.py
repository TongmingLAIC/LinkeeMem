"""内置页面：只认几个固定的地址，带安全响应头；页面本身不要令牌，数据要。"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.admin_views import ROUTES
from linkeemem.http_server import open_server
from linkeemem.http_transport import CONSOLE_DIR, CONSOLE_POLICY, HttpTransport
from linkeemem.tidy_tools import READ as TIDY_READ, WRITE as TIDY_WRITE
from test_linkeemem import build

TOKEN = "test-token-0123456789"
KNOWN_ROUTES = set(ROUTES) | TIDY_READ | TIDY_WRITE | {
    "/admin/status",
    "/admin/memory",
    "/admin/memories",
    "/admin/memories/update",
    "/admin/memories/archive",
    "/admin/memories/restore",
    "/admin/memories/delete",
    "/admin/dream",
    "/admin/experiences/update",
    "/admin/experiences/approve",
    "/admin/experiences/reject",
}


class ConsolePageTests(unittest.TestCase):
    def setUp(self):
        self.stack = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.directory = Path(self.stack.__enter__())
        self.server, _plane = build(str(self.directory))

    def tearDown(self):
        self.server.evolution.store.close()
        self.stack.__exit__(None, None, None)

    def transport(self, **options):
        return HttpTransport(self.server, TOKEN, set(), allow_mcp=False, **options)

    def test_root_and_console_serve_the_page(self):
        transport = self.transport()
        for path in ("/", "/console", "/console/"):
            response = transport.handle("GET", path, {}, b"")
            self.assertEqual(response.status, 200, path)
            self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")
            self.assertIn(b'<div id="root"></div>', response.body)
            self.assertEqual(response.headers["Content-Security-Policy"], CONSOLE_POLICY)
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(response.headers["Cache-Control"], "no-cache")
        for name in ("app.js", "graph.js"):
            script = transport.handle("GET", f"/console/{name}", {}, b"")
            self.assertEqual((script.status, script.headers["Content-Type"]), (200, "text/javascript; charset=utf-8"), name)
            self.assertEqual(script.headers["Content-Security-Policy"], CONSOLE_POLICY, name)
        style = transport.handle("GET", "/console/app.css", {}, b"")
        self.assertEqual((style.status, style.headers["Content-Type"]), (200, "text/css; charset=utf-8"))

    def test_only_the_listed_files_are_served(self):
        transport = self.transport()
        for path in (
            "/console/index.html",
            "/console/../pyproject.toml",
            "/console/../../.env",
            "/console/app.js%00",
            "/favicon.ico",
            "/consolex",
            "/nope",
        ):
            response = transport.handle("GET", path, {}, b"")
            self.assertEqual(response.status, 404, path)
            self.assertEqual(json.loads(response.body), {"error": "not found"}, path)
        self.assertEqual(transport.handle("POST", "/", {}, b"").status, 405)
        self.assertEqual(transport.handle("POST", "/console/app.js", {}, b"").status, 405)

    def test_page_needs_no_token_but_data_does(self):
        transport = self.transport()
        self.assertEqual(transport.handle("GET", "/", {}, b"").status, 200)
        self.assertEqual(transport.handle("GET", "/admin/overview", {}, b"").status, 401)

    def test_missing_files_are_a_plain_404(self):
        with mock.patch("sys.stderr", new_callable=mock.mock_open()) as stderr:
            transport = self.transport(console_dir=self.directory / "nowhere")
            response = transport.handle("GET", "/", {}, b"")
        self.assertEqual((response.status, json.loads(response.body)), (404, {"error": "console not found"}))

    def test_page_only_loads_its_own_files_and_known_routes(self):
        html = (CONSOLE_DIR / "index.html").read_text(encoding="utf-8")
        sources = [source for source in re.findall(r'(?:src|href)="([^"]+)"', html) if not source.startswith("data:")]
        self.assertEqual(sources, ["/console/app.css", "/console/graph.js", "/console/app.js"])
        script = (CONSOLE_DIR / "app.js").read_text(encoding="utf-8")
        # 页面不拼 HTML：所有文字都走 textContent。布局脚本也一样。
        for forbidden in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write", "eval(", "new Function"):
            for name in ("app.js", "graph.js"):
                self.assertNotIn(forbidden, (CONSOLE_DIR / name).read_text(encoding="utf-8"), f"{name} 里有 {forbidden}")
        # 令牌只放在 sessionStorage，不落盘。
        self.assertIn("sessionStorage", script)
        self.assertNotIn("localStorage", script)
        self.assertNotIn("setAttribute(\"style\"", script)
        # 页面调用的接口都是引擎真有的。
        called = set(re.findall(r'"(/admin/[a-z/]+)"', script))
        self.assertTrue(called, "页面里应该有接口调用")
        self.assertEqual(called - KNOWN_ROUTES, set())

    def test_stdio_listener_has_no_mcp_and_starts_no_bridge(self):
        quiet = self.transport()
        self.assertIsNone(quiet._bridge)
        self.assertEqual(quiet.handle("GET", "/mcp", {}, b"").status, 404)
        self.assertEqual(quiet.handle("POST", "/mcp", {"authorization": f"Bearer {TOKEN}"}, b"{}").status, 404)
        # HTTP 入口照旧：/mcp 还在（先验令牌，所以没带令牌时是 401）。
        full = HttpTransport(self.server, TOKEN, set())
        self.assertIsNotNone(full._bridge)
        self.assertEqual(full.handle("GET", "/mcp", {}, b"").status, 401)

    def test_page_goes_through_the_real_socket(self):
        httpd = open_server(self.transport(), "127.0.0.1", 0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            connection.request("GET", "/")
            response = connection.getresponse()
            body = response.read()
            connection.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        self.assertEqual(response.status, 200)
        self.assertTrue((response.getheader("Content-Type") or "").startswith("text/html"))
        self.assertEqual(response.getheader("Content-Security-Policy"), CONSOLE_POLICY)
        self.assertIn(b'<div id="root"></div>', body)


if __name__ == "__main__":
    unittest.main()
