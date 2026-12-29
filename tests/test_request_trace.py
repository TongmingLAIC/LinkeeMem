"""请求记录：并发隔离、错误、管理权限、保留期限及真实工具链路。"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem import request_trace as tracing


class RequestTraceTests(unittest.TestCase):
    def setUp(self):
        # 引擎在 Windows 上要到对象回收时才松开 SQLite 句柄，临时目录里留下几个文件无妨，别让清理把用例判成失败。
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.env = mock.patch.dict(os.environ, {
            "LINKEE_CORE": "legacy",
            "LINKEE_DATA_ROOT": self.temp.name, "LINKEE_REQUEST_TIMING": "1",
            "LINKEE_REQUEST_MAX_RECORDS": "10000", "LINKEE_REQUEST_RETENTION_DAYS": "7",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_core_writes_record_lock_wait_and_hold_spans(self):
        from linkeemem.core import Core, MemoryDraft

        core = Core(Path(self.temp.name) / "storage" / "alpha" / "core.db")
        with tracing.request("memory_save", "alpha", "test") as trace:
            core.remember(MemoryDraft("海星计划周五验收", person="甲", project="望舒"), deduplicate=False)
        detail = tracing.query("alpha", {"trace_id": [trace.trace_id]})
        spans = {row["name"]: row for row in detail["spans"]}
        self.assertIn("store.write.wait", spans)
        self.assertIn("store.write.hold", spans)
        wait, hold = spans["store.write.wait"], spans["store.write.hold"]
        self.assertEqual((wait["kind"], hold["kind"]), ("io", "io"))
        # 先排队拿锁，再持锁执行。
        self.assertLessEqual(wait["ended_at"], hold["started_at"])
        self.assertGreaterEqual(hold["duration_ms"], 0)

    def test_nested_calls_errors_and_running_record(self):
        with self.assertRaises(ValueError):
            with tracing.request("memory_recall", "alpha", "test") as trace:
                self.assertEqual(tracing.query("alpha", {})["items"][0]["status"], "running")
                with tracing.span("outer", "tool"):
                    with tracing.span("inner", "internal_tool"):
                        raise ValueError("private contents never stored")
        result = tracing.query("alpha", {"trace_id": [trace.trace_id]})
        self.assertEqual(result["request"]["status"], "error")
        self.assertEqual(result["request"]["error_type"], "ValueError")
        outer, inner = [row for row in result["spans"] if row["name"] in {"outer", "inner"}]
        self.assertEqual(inner["parent_span_id"], outer["span_id"])
        self.assertGreaterEqual(outer["duration_ms"], inner["duration_ms"])
        self.assertIsNotNone(outer["ended_at"])
        self.assertNotIn("private contents", json.dumps(result))
        self.assertIsNone(tracing.current_trace.get())
        self.assertIsNone(tracing.current_span.get())
        self.assertIsNone(tracing.query("other-team", {"trace_id": [trace.trace_id]})["request"])

    def test_empty_history_is_success_and_does_not_create_database(self):
        from test_linkeemem import build
        from linkeemem.http_transport import HttpTransport

        app, _plane = build(self.temp.name)
        try:
            token = "test-token-0123456789"
            transport = HttpTransport(app, token, set(), allow_mcp=False)
            response = transport.handle("GET", "/admin/requests", {"authorization": f"Bearer {token}"}, b"")
            self.assertEqual(response.status, 200)
            payload = json.loads(response.body)
            self.assertEqual(payload["items"], [])
            self.assertEqual(payload["total"], 0)
            self.assertNotIn("error", payload)
            self.assertFalse((Path(self.temp.name) / "observability").exists())
        finally:
            app.evolution.close()

    def test_concurrent_async_requests_and_worker_context(self):
        import anyio
        async def one(index):
            with tracing.request("recall", f"team-{index}", "test") as trace:
                def work():
                    with tracing.span(f"worker-{index}", "internal_tool"):
                        self.assertEqual(tracing.current_trace.get().trace_id, trace.trace_id)
                await anyio.to_thread.run_sync(work)
                await asyncio.sleep(0)
        async def run():
            await asyncio.gather(*(one(index) for index in range(12)))
        asyncio.run(run())
        ids = set()
        for index in range(12):
            rows = tracing.query(f"team-{index}", {})["items"]
            self.assertEqual(len(rows), 1)
            ids.add(rows[0]["trace_id"])
            spans = tracing.query(f"team-{index}", {"trace_id": [rows[0]["trace_id"]]})["spans"]
            self.assertEqual([span["name"] for span in spans], ["trace.initialize", f"worker-{index}"])
        self.assertEqual(len(ids), 12)

    def test_multi_writer_and_retention_cascades(self):
        # 先建表；并行短事务与不同进程的写入方式相同。
        with tracing.request("seed", "alpha", "test"):
            pass
        def write(index):
            with tracing.request("recall", "alpha", str(index)):
                with tracing.span("storage"):
                    pass
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write, range(24)))
        self.assertEqual(tracing.query("alpha", {})["total"], 25)
        with mock.patch.dict(os.environ, {"LINKEE_REQUEST_MAX_RECORDS": "3"}):
            write(100)
        self.assertEqual(tracing.query("alpha", {})["total"], 3)
        with tracing.database() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM spans WHERE trace_id NOT IN (SELECT trace_id FROM requests)").fetchone()[0], 0)
            connection.execute("UPDATE requests SET started_at='2000-01-01T00:00:00.000+00:00'")
        write(101)
        self.assertEqual(tracing.query("alpha", {})["total"], 1)

    def test_multiple_processes_share_one_history(self):
        code = """
from linkeemem.request_trace import request, span
for index in range(6):
    with request('recall', 'alpha', 'stdio-client', transport='stdio'):
        with span('storage', 'internal_tool'):
            pass
"""
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        workers = [subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
        results = []
        try:
            for worker in workers:
                output, errors = worker.communicate(timeout=20)
                results.append((worker.returncode, errors))
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate()
        for code, errors in results:
            self.assertEqual(code, 0, errors.decode())
            self.assertEqual(errors, b"")
        result = tracing.query("alpha", {})
        self.assertEqual(result["total"], 24)
        self.assertEqual(len({row["pid"] for row in result["items"]}), 4)

    def test_legacy_jsonrpc_keeps_handshake_caller(self):
        from test_linkeemem import build

        app, plane = build(self.temp.name)
        try:
            app.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "LegacyClient"}}})
            result = app.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "memory_save", "arguments": {"content": "legacy content"}}})
            self.assertNotIn("isError", result["result"])
            self.assertEqual(plane.saved[0]["metadata"]["agent"], "LegacyClient")
            self.assertEqual(tracing.query(app.profile, {})["items"][0]["caller"], "LegacyClient")
        finally:
            app.evolution.close()

    def test_enterprise_records_only_accept_admin_credential(self):
        from test_admin_views import library, get, ADMIN, TOKEN
        from linkeemem.auth import generate_keypair, load_gate
        from linkeemem.http_transport import HttpTransport

        with library() as (root, server):
            _private, _pem, public = generate_keypair()
            gate = load_gate({"LINKEE_AUTH_PUBLIC_KEY": public, "LINKEE_ADMIN_TOKEN": ADMIN, "LINKEE_AUTH_STORE": str(root / "policy.json")})
            transport = HttpTransport(server, "", set(), gate=gate, allow_mcp=False)
            with tracing.request("recall", "alpha", "member") as trace:
                pass
            self.assertEqual(get(transport, "/admin/requests?workspace=alpha", token=TOKEN)[0], 401)
            self.assertEqual(get(transport, "/admin/requests?workspace=alpha", token=ADMIN)[1]["total"], 1)
            path = f"/admin/requests?workspace=beta&trace_id={trace.trace_id}"
            self.assertIsNone(get(transport, path, token=ADMIN)[1]["request"])

    def test_cancelled_disabled_and_failed_storage(self):
        with self.assertRaises(asyncio.CancelledError):
            with tracing.request("cancel", "alpha", "test"):
                raise asyncio.CancelledError()
        self.assertEqual(tracing.query("alpha", {})["items"][0]["status"], "cancelled")
        with mock.patch.dict(os.environ, {"LINKEE_REQUEST_TIMING": "0"}):
            with tracing.request("disabled", "alpha", "test"):
                pass
        self.assertEqual(tracing.query("alpha", {})["total"], 1)
        with mock.patch.object(tracing, "database", side_effect=sqlite3.OperationalError("locked")):
            with tracing.request("unrecordable", "alpha", "test"):
                with tracing.span("operation"):
                    pass
        self.assertIsNone(tracing.current_trace.get())

    def test_filters_pagination_and_unknown_end_time(self):
        for caller in ("a", "b", "a"):
            with tracing.request("recall", "alpha", caller):
                pass
        result = tracing.query("alpha", {"caller": ["a"], "limit": ["1"], "page": ["2"], "min_ms": ["nan"]})
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(tracing.query("alpha", {"since": ["2999-01-01T00:00:00Z"]})["total"], 0)
        with self.assertRaises(ValueError):
            tracing.query("alpha", {"since": ["invalid"]})
        with tracing.database() as connection:
            connection.execute("UPDATE requests SET status='running', ended_at=NULL, duration_ms=NULL")
        with mock.patch.object(tracing, "_check_process", side_effect=ProcessLookupError):
            result = tracing.query("alpha", {})["items"][0]
        self.assertEqual(result["status"], "interrupted")
        self.assertIsNone(result["ended_at"])

    @unittest.skipUnless(os.name == "nt", "Windows 进程查询")
    def test_windows_check_does_not_signal_process(self):
        with mock.patch.object(os, "kill") as send:
            tracing._check_process(os.getpid())
            with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
                child.wait(timeout=15)
                with self.assertRaises(ProcessLookupError):
                    tracing._check_process(child.pid)
            send.assert_not_called()

    def test_real_tools_and_admin_auth(self):
        from linkeemem.server import build_app
        from linkeemem.http_transport import HttpTransport
        env = {key: value for key, value in os.environ.items() if not key.startswith(("LINKEE_", "SKILL_EVOLUTION_"))}
        env.update(LINKEE_CORE="legacy", LINKEE_DATA_ROOT=self.temp.name, SKILL_EVOLUTION_DATA_DIR=str(Path(self.temp.name) / "evolution"), LINKEE_REQUEST_TIMING="1", LINKEE_LOCAL_CONSOLE="0")
        with mock.patch.dict(os.environ, env, clear=True):
            app = build_app()
            try:
                app.call_tool("memory_save", {"profile": "alpha", "content": "trace-private-secret"}, "trace-test")
                records = tracing.query("alpha", {})
                self.assertEqual(records["total"], 1)
                detail = tracing.query("alpha", {"trace_id": [records["items"][0]["trace_id"]]})
                names = {span["name"] for span in detail["spans"]}
                self.assertTrue({"memory_save", "lk_memory_save", "lk_operation_begin", "lk_operation_close", "setup", "call"} <= names)
                self.assertNotIn("trace-private-secret", json.dumps(detail))
                token = "test-token-0123456789"
                transport = HttpTransport(app, token, set(), allow_mcp=False)
                self.assertEqual(transport.handle("GET", "/admin/requests?workspace=alpha", {}, b"").status, 401)
                response = transport.handle("GET", "/admin/requests?workspace=alpha", {"authorization": f"Bearer {token}"}, b"")
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.body)["total"], 1)
                self.assertEqual(tracing.query("alpha", {})["total"], 1)
                # 经过真正的 HTTP -> MCP SDK -> 线程桥，仍只有一条请求，且包含排队与响应阶段。
                from test_http import post, decode, initialize

                full = HttpTransport(app, token, set())
                initialized = post(full, initialize("TraceClient"))
                response = post(full, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "memory_recall", "arguments": {"profile": "alpha", "query": "trace-private-secret"}}},
                    session=initialized.headers["Mcp-Session-Id"])
                self.assertEqual(response.status, 200, response.body)
                self.assertFalse(decode(response)["result"].get("isError", False))
                records = tracing.query("alpha", {"tool": ["memory_recall"]})
                self.assertEqual(records["total"], 1)
                self.assertEqual(records["items"][0]["transport"], "http")
                self.assertEqual(records["items"][0]["caller"], "TraceClient")
                detail = tracing.query("alpha", {"trace_id": [records["items"][0]["trace_id"]]})
                self.assertTrue({"queue", "response", "memory_recall", "lk_memory_recall"} <= {span["name"] for span in detail["spans"]})
            finally:
                app.evolution.close()


if __name__ == "__main__":
    unittest.main()
