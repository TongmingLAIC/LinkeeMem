"""经验生成前的次数、去重与可见范围。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_linkeemem import IdleLLM, LookupPlane, ScriptedLLM, build
from linkeemem import request_trace
from linkeemem.evolution.config import Settings
from linkeemem.evolution.pipeline import _near_name, in_session_hits, skip_reason
from linkeemem.memory_port import current_recall_scope


class Plane(LookupPlane):
    def call(self, name: str, arguments: dict) -> dict:
        if name == "lk_skill_search":
            self.calls.append((name, dict(arguments)))
            return {"results": [{"name": "team-process", "description": "团队操作说明"}]}
        return super().call(name, arguments)


SUMMARY = {"summary": "逐个数出文件行数，输出结果", "userGoal": "批量数行"}


def turns(n: int = 4) -> list[dict[str, str]]:
    return [{"role": "user", "content": f"批量统计这组三个文件的行数，第 {i} 组"} for i in range(n)]


def create(name: str) -> dict:
    return {"decision": "experience", "action": "create", "confidence": 0.95, "skillName": name}


def draft(name: str) -> dict:
    return {"name": name, "skillMd": f"---\nname: {name}\ndescription: 批量数行\n---\n# 统计文件行数\n按文件计数，汇总输出。"}


class ExperienceDedupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"LINKEE_DATA_ROOT": self.tmp, "LINKEE_REQUEST_TIMING": "1"}))

    def start(self, hosted: bool = True) -> None:
        self.server, self.plane = build(self.tmp, IdleLLM() if hosted else ScriptedLLM([]), plane=Plane(),
                                        history_threshold=Settings(Path(self.tmp), "", "", "").history_threshold)
        self.addCleanup(self.server.evolution.close)

    def submit(self, key: str, messages: list[dict]) -> dict:
        return self.server.call_tool("evolution_run", {"sessionKey": key, "messages": messages})

    def reply(self, key: str, answer: dict) -> dict:
        return self.server.call_tool("evolution_continue", {"sessionKey": key, "output": answer})

    def active(self) -> list[dict]:
        return [r for r in self.plane.saved if r["kind"] == "experience" and r.get("status", "active") == "active"]

    def test_low_frequency_bypasses_decision_and_draft(self) -> None:
        self.start(False)
        self.server.evolution.llm.replies.append(json.dumps(SUMMARY))
        self.assertEqual(self.submit("one", turns(3))["outcome"]["reason"], "次数不够")
        self.assertFalse(self.active())
        self.assertFalse(any(tool == "lk_skill_search" for tool, _ in self.plane.calls))
        self.assertEqual(in_session_hits("请求", ["请求", "请求一次", "请求二次"]), 2)

    def test_low_frequency_closes_host_chain(self) -> None:
        self.start()
        self.submit("one", turns(1))
        result = self.reply("one", SUMMARY)
        self.assertEqual((result["outcome"], result["reason"]), ("skip", "次数不够"))
        self.assertFalse(result.get("needsModel"))

    def test_same_session_can_only_update(self) -> None:
        self.start()
        for i in range(4):
            name = ["count-lines", "review-files", "list-directory", "list-counts"][i]
            self.submit("s", turns(1 if i else 4))
            next_call = self.reply("s", SUMMARY)
            self.assertIn("团队技能", next_call["prompt"])
            self.assertIn("team-process", next_call["prompt"])
            if i:
                self.assertIn("只能 update 或 skip", next_call["prompt"])
                self.assertIn(result["id"], next_call["prompt"])
            self.assertEqual(self.reply("s", create(name))["step"], "experience")
            result = self.reply("s", draft(name))
            self.assertEqual(result["action"], "update" if i else "create")
            self.assertEqual(len(self.active()), 1)
            if i:
                self.assertIn("修订", result["note"])
        self.assertTrue(any(tool == "lk_memory_recall" and args.get("kinds") == ["experience"]
                            and args["top_k"] == 10 for tool, args in self.plane.calls))
        self.assertTrue(any(tool == "lk_skill_search" and args["top_k"] == 5 for tool, args in self.plane.calls))

    def test_different_sessions_edit_one_experience(self) -> None:
        self.start(False)
        for i, name in enumerate(("count-file-lines-powershell", "count-file-lines-in-sandbox",
                                  "count-file-lines-bash-2", "count-file-line-linux")):
            self.server.evolution.llm.replies.extend(json.dumps(x) for x in (SUMMARY, create(name), draft(name)))
            result = self.submit(f"s{i}", turns())["outcome"]
            self.assertEqual(result["action"], "update" if i else "create")
            self.assertEqual(len(self.active()), 1)
        self.assertTrue(_near_name("Count-File-Lines-Windows-2", "count-file-line"))
        self.assertFalse(_near_name("send-report", "count-lines"))

    def test_foreign_target_refused_before_draft(self) -> None:
        self.start()
        saved = self.server.call_tool("memory_save", {
            "content": "他人的私有内容", "person": "other", "kind": "experience",
            "metadata": {"status": "pending", "sessionKey": "s", "name": "private-process"},
        })
        token = current_recall_scope.set({"member_persons": ["agent"], "include_team": True})
        try:
            self.submit("s", turns())
            result = self.reply("s", SUMMARY)
            self.assertNotIn("他人的私有内容", result["prompt"])
            answer = self.reply("s", {**create("my-process"), "action": "update", "targetId": saved["id"]})
            self.assertEqual(answer["outcome"], "skip")
            self.assertFalse(answer.get("needsModel"))
        finally:
            current_recall_scope.reset(token)

    def test_excludes_own_session_and_records_only_agent_in_old_trace_db(self) -> None:
        path = Path(self.tmp) / "observability" / "requests.sqlite3"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.executescript(request_trace.SCHEMA.replace(", agent_id TEXT", ""))
        self.start()
        self.server.call_tool("memory_save", {"content": "甲", "metadata": {"sessionKey": "self"}})
        self.server.call_tool("memory_save", {"content": "乙", "metadata": {"sessionKey": "other"}})
        with request_trace.request("evolution_run", "shared", "test") as trace:
            hits = self.server.memory.recall(agent_id="tester", query="本次私有查询", exclude_session="self")
        self.assertEqual([row["sessionId"] for row in hits], ["other"])
        spans = request_trace.query("shared", {"trace_id": [trace.trace_id]})["spans"]
        row, = [row for row in spans if row["name"] == "memory.recall_context"]
        self.assertEqual(row["agent_id"], "tester")
        self.assertNotIn("本次私有查询", json.dumps(spans, ensure_ascii=False))

    def test_only_direct_skill_requests_are_skipped(self) -> None:
        for text in ("我们团队的技能培训安排在周五", "生成团队技能培训安排"):
            self.assertIsNone(skip_reason([{"role": "user", "content": text}]))
        self.assertEqual(skip_reason([{"role": "user", "content": "帮我创建一个技能"}]), "skill-management")
