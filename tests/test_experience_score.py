"""评分失败不能丢掉经验。"""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from test_device_awareness import isolated_env, make_server
from test_experience_skills import CREATE, DRAFT, SUMMARY
from test_model_failures import FlakyLLM, RATE_LIMITED
from linkeemem import admin_data


def score(value: int) -> str:
    return json.dumps({"scores": dict.fromkeys(("triggers", "steps", "pitfalls", "reusable", "safe"), value),
                       "notes": "只展示结论 /home/test/private"})


class ScoreTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(isolated_env({"LINKEE_DREAM_SCORE": "1"}))
        self.llm = FlakyLLM([])
        self.server = make_server(root, llm=self.llm)
        self.addCleanup(self.server.evolution.close)

    def generate(self, name: str, reply: str | Exception) -> dict:
        self.llm.script = [DRAFT.replace("deploy-service", name), reply]
        with patch.object(self.llm, "complete", wraps=self.llm.complete) as complete:
            result = self.server.evolution._experience(
                json.loads(CREATE), session_key=name, agent_id="agent", task_key=name, messages=[],
                summary_text=SUMMARY, user_goal="部署", confidence=0.9,
            )
            self.assertEqual(result["outcome"], "experience")
            if os.environ["LINKEE_DREAM_SCORE"] == "1":
                self.assertEqual(complete.call_args.kwargs["max_tokens"], 400)
                self.assertIn(SUMMARY, self.llm.prompts[-1])
            else:
                self.assertEqual(complete.call_count, 1)
        return admin_data.get_experience("shared", result["id"])

    def test_scores_sort_before_unscored_and_low_scores_are_drafts(self):
        self.assertIsNone(self.generate("not-scored", RATE_LIMITED)["qualityScore"])
        self.assertTrue(self.generate("deploy-project", score(1))["draft"])
        top = self.generate("publish-procedure", score(2))
        self.assertFalse(top["draft"])
        self.assertEqual(top["qualityDetail"], json.loads(score(2))["scores"])
        self.assertEqual(top["qualityNotes"], "只展示结论 <路径>")
        low = self.generate("check-file", score(0))
        self.assertTrue(low["draft"])
        self.assertEqual([row["qualityScore"] for row in admin_data.list_experiences("shared")], [10, 5, 0, None])

    def test_disabled_and_malformed_scores_are_not_used(self):
        with patch.dict(os.environ, {"LINKEE_DREAM_SCORE": "0"}):
            self.assertIsNone(self.generate("not-called", score(2))["qualityScore"])
        self.assertIsNone(self.generate("outside-range", score(3))["qualityScore"])
        self.assertIsNone(self.generate("invalid", "not JSON")["qualityScore"])
