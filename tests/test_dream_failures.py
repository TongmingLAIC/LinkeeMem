"""失败诊断分类、留存和跨库隔离。"""
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from linkeemem.evolution.llm import ChatClient
from test_linkeemem import build


class FakeModel(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.startswith("/timeout/"):
            time.sleep(0.4)
            return
        self.send_response(429 if self.path.startswith("/busy/") else 200)
        self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": {"content": "secret-text"}}]}).encode())

    def log_message(self, *args: object) -> None:
        pass


class Diagnostics(unittest.TestCase):
    def test_local_model_failures(self) -> None:
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeModel) as endpoint:
            thread = threading.Thread(target=endpoint.serve_forever, daemon=True)
            thread.start()
            try:
                for path, message in (("busy", "429"), ("timeout", "超时"), ("bad", "JSON")):
                    with self.subTest(path=path), tempfile.TemporaryDirectory() as root:
                        llm = ChatClient(f"http://127.0.0.1:{endpoint.server_port}/{path}", "test", "fake", timeout_s=0.2)
                        app, _ = build(root, llm, rounds=1)
                        try:
                            app.call_tool("dream_configure", {"idleSeconds": 0})
                            app.evolution.store.enqueue_material(source="kb_add_text", content="secret-text")
                            app.call_tool("evolution_ingest", {"sessionKey": "s1",
                                "messages": [{"role": "user", "content": "统计脚本的行数"}]})
                            app.evolution.dream_once()
                            rows = app.call_tool("dream_status", {})["recentFailures"]
                            self.assertEqual({x["kind"] for x in rows}, {"material", "session"})
                            for row in rows:
                                self.assertIn(message, row["error"])
                                self.assertNotIn("secret-text", str(row))
                                self.assertGreater(row["at"], 0)
                            self.assertEqual(app.evolution.store.recent_failures("other"), [])
                        finally:
                            app.evolution.close()
            finally:
                endpoint.shutdown()
                thread.join()
