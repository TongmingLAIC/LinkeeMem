"""经验草稿成文、续写与落库前的校验。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from test_linkeemem import IdleLLM, build
from test_model_failures import DECISION, SUMMARY, FlakyLLM
from linkeemem.evolution.llm import ChatClient, LlmError
from linkeemem.evolution.validate import BAD_HEADER, BAD_NAME, TOO_LONG, check_skill
from linkeemem.fusion_flags import dream_skill_tokens


def draft(body: str, name: str = "deploy-task-run") -> dict:
    return {"name": name, "skillMd": f"---\nname: {name}\ndescription: 交付\n---\n{body}"}


class SkillValidationTests(unittest.TestCase):
    def test_skill_budget(self):
        for value, expected in [("", 8000), ("abc", 8000), ("0", 1000), ("5400", 5400), ("90000", 32000)]:
            with self.subTest(value=value), patch.dict(os.environ, {"LINKEE_DREAM_SKILL_TOKENS": value}):
                self.assertEqual(dream_skill_tokens(), expected)

    def test_structure(self):
        self.assertEqual(check_skill({"skillMd": "# 未完成"}, []).error, BAD_HEADER)
        for name in ("", "中文", "test--it", "UPPER", "a" * 65):
            with self.subTest(name=name):
                self.assertEqual(check_skill(draft("发布", name), []).error, BAD_NAME)
        self.assertEqual(check_skill({**draft("发布"), "name": "mismatch"}, []).error, BAD_NAME)
        self.assertTrue(check_skill(draft("步骤\n" * 296), []).ok)
        self.assertEqual(check_skill(draft("步骤\n" * 297), []).error, TOO_LONG)

    def test_invalid_draft_never_written_and_session_retains_only_error_category(self):
        with tempfile.TemporaryDirectory() as folder:
            llm = FlakyLLM([SUMMARY, DECISION, json.dumps(draft("正文不进入诊断", "BAD"))])
            server, plane = build(folder, llm, rounds=1)
            try:
                server.call_tool("dream_configure", {"idleSeconds": 0, "accumulateRounds": 1})
                server.call_tool("evolution_ingest", {
                    "sessionKey": "invalid", "messages": [{"role": "user", "content": "帮我部署服务"}],
                })
                result = server.evolution.dream_once()["sessions"][0]["outcome"]
                self.assertEqual(result["reason"], BAD_NAME)
                self.assertFalse(result["retry"])
                self.assertFalse(any(item["kind"] == "experience" for item in plane.saved))
                self.assertEqual(server.evolution.store.recent_failures()[0]["error"], BAD_NAME)
            finally:
                server.evolution.close()

    def test_scrubbed_before_storage_and_response_even_without_configured_model(self):
        messages = [
            {"role": "user", "content": "可否用 guessed 发布"},
            {"role": "tool", "content": "git status"},
            {"role": "toolResult", "content": "python 3"},
        ]
        source = draft("# 部署\n~~~sh\ngit status\npython run.py\nguessed /home/test/private\n~~~")
        source.update({
            "shortcut": "读取 /Users/sample/data",
            "description": r'请使用 "C:\Program Files\sample"',
            "references": [{"filename": "notes.md", "content": "ghp_" + "b" * 24}],
            "scripts": [{"filename": "run.sh", "content": "sk-" + "c" * 25}],
            "triggers": ["如何发布？", "如何部署？", "d" * 40],
        })
        with tempfile.TemporaryDirectory() as folder:
            server, plane = build(folder, IdleLLM())
            try:
                request = server.evolution._experience(
                    {}, session_key="s", agent_id="WorkBuddy", messages=messages,
                    summary_text="部署", user_goal="部署", confidence=0.9, task_key="deploy",
                )
                self.assertTrue(request["needsModel"])
                self.assertIn("## 踩过的坑", request["prompt"])
                result = server.call_tool("evolution_continue", {"sessionKey": "s", "output": json.dumps(source)})
                self.assertEqual(result["outcome"], "experience")
                item = plane.saved[-1]
                self.assertEqual(item["metadata"]["unverified"], ["guessed <路径>"])
                self.assertEqual(item["metadata"]["redacted"], 6)
                self.assertEqual(item["metadata"]["triggers"][-1], "<密钥>")
                for secret in ("sample", "ghp_", "sk-ccc", "/home/", "d" * 40):
                    self.assertNotIn(secret, str((item, result)))
            finally:
                server.evolution.close()


class ContinuationTests(unittest.TestCase):
    def test_continue_once_with_prefix_and_validate_json(self):
        requests: list[dict] = []
        text = json.dumps(draft("先确认环境"))
        prefix, suffix = text[:30], text[30:]
        replies = [(prefix, "length"), (suffix, "stop"), (prefix, "length"), ("wrong", "stop")]

        class LocalModel(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                content, reason = replies.pop(0)
                body = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": reason}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), LocalModel) as http, tempfile.TemporaryDirectory() as folder:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            llm = ChatClient(f"http://127.0.0.1:{http.server_port}", "fake", "local", extra_body={})
            server, plane = build(folder, llm)
            try:
                with patch.dict(os.environ, {"LINKEE_DREAM_SKILL_TOKENS": "5132", "LINKEE_DREAM_SCORE": "0"}):
                    result = server.evolution._experience(
                        {}, session_key="s", agent_id="WorkBuddy", messages=[],
                        summary_text="部署", user_goal="部署", confidence=0.9, task_key="deploy",
                    )
                self.assertEqual(result["outcome"], "experience")
                self.assertEqual(plane.saved[0]["content"], draft("先确认环境")["skillMd"])
                self.assertEqual([req["max_tokens"] for req in requests], [5132, 5132])
                self.assertEqual(requests[1]["messages"], [
                    *requests[0]["messages"], {"role": "assistant", "content": prefix},
                    {"role": "user", "content": "从断开的地方接着写完，只输出剩下的部分"},
                ])
                with self.assertRaises(LlmError) as caught:
                    llm.complete("再写一次")
                self.assertTrue(caught.exception.transient)
                self.assertEqual(len(requests), 4)
            finally:
                server.evolution.close()
                http.shutdown()
                worker.join(5)
