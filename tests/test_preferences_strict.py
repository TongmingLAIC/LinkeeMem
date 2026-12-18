"""用固定模型或宿主回复检验会话偏好抽取与替换。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_linkeemem import IdleLLM, LookupPlane, ScriptedLLM, build
from linkeemem.evolution.pipeline import _accept_preference
from linkeemem.evolution.prompts import summary_prompt


class ScoredPlane(LookupPlane):
    score = 0.35

    def call(self, name: str, arguments: dict) -> dict:
        answer = super().call(name, arguments)
        if name == "lk_memory_recall":
            for hit in answer["results"]:
                hit["score"] = self.score
        return answer


class StrictPreferencesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"LINKEE_DREAM_PREFERENCES": ""}))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())

    def start(self, hosted: bool) -> None:
        self.hosted = hosted
        self.server, self.plane = build(
            self.tmp, IdleLLM() if hosted else ScriptedLLM([]), plane=ScoredPlane(),
        )
        self.addCleanup(self.server.evolution.close)

    def settle(self, messages: list[dict[str, str]], candidates: list[Any]) -> None:
        # 摘要空串在偏好写入后结束，避免依赖后续的经验判重和成文策略。
        summary = {"summary": "", "preferences": candidates}
        if not self.hosted:
            self.server.evolution.llm.replies.append(json.dumps(summary, ensure_ascii=False))
        args = {"sessionKey": "p", "agentId": "tester"}
        first = self.server.call_tool("evolution_run", {**args, "messages": messages})
        if self.hosted:
            self.assertEqual(first["step"], "summary")
            self.server.call_tool("evolution_continue", {**args, "output": summary})

    def preferences(self) -> list[dict]:
        return [item for item in self.plane.saved if item["kind"] == "preference"
                and item.get("status", "active") == "active"]

    def test_rejects_bad_sources_in_background(self) -> None:
        self.start(False)
        self.check_sources()

    def test_rejects_bad_sources_in_continuation(self) -> None:
        self.start(True)
        self.check_sources()

    def check_sources(self) -> None:
        assistant = "覆盖已有文件前先检查内容，一致则不重写"
        tool = "每次都要生成日志"
        self.settle([
            {"role": "user", "content": "这次只在练习目录数行，不要动其他文件。"},
            {"role": "assistant", "content": assistant},
            {"role": "tool", "content": tool},
        ], [
            {"content": "沉淀时只调用 evolution_ingest，不要调用 evolution_run…"},
            {"content": "任务限制在指定目录内操作，不动别的文件", "quote": "用户总在指定目录操作"},
            {"content": assistant, "quote": assistant},
            {"content": tool, "quote": tool},
            "未经核对的字符串",
        ])
        self.assertFalse(self.preferences())

    def test_quote_and_origin_are_stored_even_for_long_turn(self) -> None:
        self.start(True)
        quote = "我习惯用 CSV，记录统计。"
        self.settle([{"role": "user", "content": "前文" * 400 + "我习惯用csv, 记录统计！"}],
                    [{"content": "用户偏好 CSV", "quote": quote, "kind": "standing_instruction"}])
        saved, = self.preferences()
        self.assertEqual(saved["metadata"]["quote"], quote)
        self.assertEqual(saved["metadata"]["origin"], "model")
        self.assertEqual(saved["metadata"]["sessionKey"], "p")
        self.assertEqual(saved["metadata"]["person"], "tester")

    def test_entries_are_validated_before_truncation(self) -> None:
        users = ["我现在习惯每天听播客", "我喜欢短答", "长" * 250]
        for malformed in ("", "   ", "。！。。", "我喜欢", "听播客我喜欢", "长" * 249 + "假", {}, None):
            self.assertIsNone(_accept_preference({"content": "内容", "quote": malformed}, users))
        self.assertIsNone(_accept_preference({"content": [], "quote": users[0]}, users))
        self.assertEqual(_accept_preference({"content": "好" * 600, "quote": users[2]}, users),
                         ("好" * 500, "长" * 200))

    def seed(self) -> None:
        self.server.call_tool("memory_save", {"agentId": "tester", "kind": "preference", "content": "喜欢深色主题"})

    def test_model_cannot_replace_without_a_user_correction(self) -> None:
        self.start(True)
        self.seed()
        self.settle([{"role": "user", "content": "我喜欢浅色主题"}],
                    [{"content": "用户改用浅色主题", "quote": "我喜欢浅色主题"}])
        self.assertEqual(len(self.preferences()), 2)

    def test_correction_replaces_at_threshold(self) -> None:
        self.start(False)
        self.seed()
        old_id = self.preferences()[0]["id"]
        self.settle([{"role": "user", "content": "以后改用浅色主题"}],
                    [{"content": "用户喜欢浅色主题", "quote": "以后改用浅色主题"}])
        saved, = self.preferences()
        self.assertEqual(saved["metadata"]["supersedes"], old_id)

    def test_correction_does_not_replace_a_weak_match(self) -> None:
        self.start(True)
        self.seed()
        self.plane.score = 0.34
        self.settle([{"role": "user", "content": "改用浅色主题"}],
                    [{"content": "用户喜欢浅色主题", "quote": "改用浅色主题"}])
        self.assertEqual(len(self.preferences()), 2)

    def test_off_ignores_even_valid_quotes(self) -> None:
        os.environ["LINKEE_DREAM_PREFERENCES"] = "off"
        self.start(False)
        self.assertIn('"preferences": []', summary_prompt("原话"))
        self.settle([{"role": "user", "content": "用户喜欢浅色主题"}],
                    [{"content": "用户喜欢浅色主题", "quote": "用户喜欢浅色主题"}])
        self.assertFalse(self.preferences())

    def test_legacy_accepts_strings_and_replaces_without_a_quote(self) -> None:
        os.environ["LINKEE_DREAM_PREFERENCES"] = "legacy"
        self.assertIn('"preferences": ["用户在对话中明确表达或改口的长期个人偏好，一句话一条，没有就空数组"]',
                      summary_prompt("原话"))
        self.start(True)
        self.seed()
        self.settle([{"role": "user", "content": "帮我设置主题"}], ["用户喜欢浅色主题"])
        saved, = self.preferences()
        self.assertEqual(saved["content"], "用户喜欢浅色主题")
        self.assertNotIn("quote", saved["metadata"])

    def test_invalid_mode_is_strict(self) -> None:
        os.environ["LINKEE_DREAM_PREFERENCES"] = "unknown"
        self.assertIn('"quote"', summary_prompt("原话"))
        self.start(True)
        self.settle([{"role": "user", "content": "帮我设置主题"}], ["用户喜欢浅色主题"])
        self.assertFalse(self.preferences())
