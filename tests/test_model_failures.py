"""Experience generation when the model is rate limited, slow, broken or the process dies mid-way."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_linkeemem import build  # noqa: E402

from linkeemem.evolution.llm import ChatClient, LlmError  # noqa: E402
from linkeemem.evolution.store import MAX_DREAM_ATTEMPTS, STALE_CLAIM_MS, EvolutionStore  # noqa: E402

SUMMARY = '{"summary":"部署","userGoal":"部署服务","keyContext":"","toolUsage":[]}'
DECISION = '{"decision":"skill","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}'
DRAFT = ('{"name":"deploy-service","description":"部署","shortcut":"部署服务",'
         '"skillMd":"# 部署\\n先检查环境","scripts":[],"references":[]}')
RATE_LIMITED = LlmError("LLM HTTP 429: too many requests", transient=True)


class FlakyLLM:
    """Plays back replies; an exception in the script is raised instead of returned."""

    configured = True

    def __init__(self, script):
        self.script = list(script)
        self.prompts = []
        self.last_error = None

    def complete(self, prompt, *, max_tokens=1500):
        self.prompts.append(prompt)
        reply = self.script.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class _ModelHandler(BaseHTTPRequestHandler):
    mode = "ok"

    def do_POST(self):  # noqa: N802 - http.server API
        self.rfile.read(int(self.headers["Content-Length"]))
        mode = type(self).mode
        if mode == "slow":
            time.sleep(2)
        if mode in {"429", "400", "503"}:
            self.send_response(int(mode))
            self.end_headers()
            self.wfile.write(b'{"error":"x"}')
            return
        body = b"<html>gateway</html>" if mode == "html" else json.dumps(
            {"choices": [{"message": {"content": "好的"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class ChatClientErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), _ModelHandler)
        cls.url = f"http://127.0.0.1:{cls.http.server_address[1]}/v1"
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def complete(self, mode, timeout=5.0):
        _ModelHandler.mode = mode
        client = ChatClient(self.url, "test-key", "m", timeout_s=timeout)
        try:
            return client, client.complete("你好"), None
        except LlmError as exc:
            return client, None, exc

    def test_rate_limits_and_server_errors_are_temporary(self):
        for mode in ("429", "503"):
            with self.subTest(mode=mode):
                _, _, error = self.complete(mode)
                self.assertTrue(error.transient)

    def test_bad_requests_are_permanent(self):
        _, _, error = self.complete("400")
        self.assertFalse(error.transient)

    def test_a_read_timeout_becomes_a_model_error(self):
        started = time.perf_counter()
        _, _, error = self.complete("slow", timeout=0.5)
        self.assertIsInstance(error, LlmError)
        self.assertTrue(error.transient)
        self.assertLess(time.perf_counter() - started, 2)

    def test_a_non_json_answer_becomes_a_model_error(self):
        _, _, error = self.complete("html")
        self.assertIsInstance(error, LlmError)

    def test_last_error_is_kept_until_the_next_success(self):
        _ModelHandler.mode = "429"
        client = ChatClient(self.url, "test-key", "m", timeout_s=5)
        with self.assertRaises(LlmError):
            client.complete("你好")
        self.assertIn("429", client.last_error["reason"])
        self.assertTrue(client.last_error["transient"])
        _ModelHandler.mode = "ok"
        self.assertEqual(client.complete("你好"), "好的")
        self.assertIsNone(client.last_error)

    def test_default_timeout_is_one_minute_and_configurable(self):
        import os
        from unittest import mock

        self.assertEqual(ChatClient("http://x", "k", "m").timeout_s, 60.0)
        with mock.patch.dict(os.environ, {"LINKEE_LLM_TIMEOUT": "15"}):
            self.assertEqual(ChatClient("http://x", "k", "m").timeout_s, 15.0)


class DreamRetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.llm = FlakyLLM([])
        self.server, self.plane = build(self._tmp.name, self.llm, rounds=1)
        self.server.call_tool("dream_configure", {"idleSeconds": 0, "accumulateRounds": 1, "intervalSeconds": 5})

    def tearDown(self):
        self.server.evolution.store.close()
        self._tmp.cleanup()

    def queue(self, text="帮我部署服务"):
        self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": [{"role": "user", "content": text}]})

    def experiences(self):
        return [args for name, args in self.plane.calls if name == "lk_memory_save" and args.get("kind") == "experience"]

    def test_rate_limited_conversation_is_kept_and_generated_on_the_next_pass(self):
        self.queue()
        self.llm.script = [RATE_LIMITED]
        first = self.server.evolution.dream_once()["sessions"][0]["outcome"]
        self.assertTrue(first["willRetry"])
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 1)
        self.llm.script = [SUMMARY, DECISION, DRAFT]
        second = self.server.evolution.dream_once()["sessions"][0]["outcome"]
        self.assertEqual(second["outcome"], "experience")
        self.assertIn("帮我部署服务", self.llm.prompts[1])
        self.assertEqual(len(self.experiences()), 1)
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 0)

    def test_turns_added_during_a_failed_pass_are_kept_with_the_retried_ones(self):
        self.queue("第一轮：帮我部署服务")
        store = self.server.evolution.store
        claimed = store.claim_due_sessions(now=int(time.time() * 1000) + 1, idle_ms=0, rounds=1, chars=1)
        self.assertEqual(len(claimed), 1)
        self.queue("第二轮：再配置域名")
        self.assertTrue(store.retry_dream_session("s1"))
        again = store.claim_due_sessions(now=int(time.time() * 1000) + 1, idle_ms=0, rounds=1, chars=1)
        contents = [message["content"] for message in again[0]["messages"]]
        self.assertEqual(contents, ["第一轮：帮我部署服务", "第二轮：再配置域名"])

    def test_a_conversation_is_dropped_after_repeated_temporary_failures(self):
        self.queue()
        for attempt in range(1, MAX_DREAM_ATTEMPTS + 1):
            self.llm.script = [RATE_LIMITED]
            outcome = self.server.evolution.dream_once()["sessions"][0]["outcome"]
            self.assertEqual(outcome["willRetry"], attempt < MAX_DREAM_ATTEMPTS)
        self.assertEqual(self.server.evolution.dream_once()["sessions"], [])
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 0)

    def test_permanent_failures_are_not_retried(self):
        self.queue()
        self.llm.script = [LlmError("LLM HTTP 400: bad model", transient=False)]
        outcome = self.server.evolution.dream_once()["sessions"][0]["outcome"]
        self.assertNotIn("willRetry", outcome)
        self.assertEqual(self.server.evolution.dream_once()["sessions"], [])

    def test_failed_material_is_retried_then_marked_failed(self):
        evolution = self.server.evolution
        self.assertTrue(evolution.store.enqueue_material(source="kb_add_text", content="发布流程：先迁移再上线"))
        for attempt in range(1, MAX_DREAM_ATTEMPTS + 1):
            self.llm.script = [RATE_LIMITED]
            result = evolution.dream_once()["materials"][0]
            self.assertEqual(result["willRetry"], attempt < MAX_DREAM_ATTEMPTS)
        self.assertEqual(evolution.dream_once()["materials"], [])

    def test_evolution_run_reports_a_model_failure_instead_of_erroring(self):
        self.llm.script = [LlmError("LLM 请求超时或连接中断（60 秒）: TimeoutError", transient=True)]
        result = self.server.call_tool(
            "evolution_run", {"sessionKey": "s2", "messages": [{"role": "user", "content": "帮我部署服务"}]},
        )
        self.assertEqual(result["outcome"]["outcome"], "skip")
        self.assertIn("超时", result["outcome"]["reason"])

    def test_status_shows_the_last_model_error(self):
        self.llm.last_error = {"at": "2026-11-20T00:00:00+00:00", "reason": "LLM HTTP 429", "transient": True}
        self.assertEqual(self.server.call_tool("evolution_status", {})["lastModelError"]["reason"], "LLM HTTP 429")


class StaleClaimTests(unittest.TestCase):
    def test_a_conversation_claimed_by_a_dead_process_is_handed_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EvolutionStore(Path(tmp))
            try:
                store.append_dream_session(session_key="s1", agent_id="a",
                                           messages=[{"role": "user", "content": "帮我部署服务"}])
                now = int(time.time() * 1000) + 1
                self.assertEqual(len(store.claim_due_sessions(now=now, idle_ms=0, rounds=1, chars=1)), 1)
                # The claiming process dies; until the claim is stale the session stays taken.
                self.assertEqual(store.take_pending_session("s1"), "running")
                later = now + STALE_CLAIM_MS + 1
                reclaimed = store.claim_due_sessions(now=later, idle_ms=0, rounds=1, chars=1)
                self.assertEqual([m["content"] for m in reclaimed[0]["messages"]], ["帮我部署服务"])
            finally:
                store.close()

    def test_stale_claims_do_not_block_an_immediate_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EvolutionStore(Path(tmp))
            try:
                store.append_dream_session(session_key="s1", agent_id="a",
                                           messages=[{"role": "user", "content": "帮我部署服务"}])
                store.claim_due_sessions(now=int(time.time() * 1000) + 1, idle_ms=0, rounds=1, chars=1)
                store._db.execute("UPDATE dream_sessions SET claimed_at = 1")
                self.assertEqual(store.take_pending_session("s1"), "taken")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
