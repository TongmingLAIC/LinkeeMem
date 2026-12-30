"""冲突与时效：取代链字段、as-of 查询、跨层优先。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import isolated_env  # noqa: E402
from test_linkeemem import IdleLLM  # noqa: E402

from linkeemem.evolution.config import Settings  # noqa: E402
from linkeemem.evolution.pipeline import EvolutionService  # noqa: E402
from linkeemem.evolution.store import EvolutionStore  # noqa: E402
from linkeemem.memory_port import CorePlane, SharedMemory  # noqa: E402
from linkeemem.server import Server  # noqa: E402


class MemoryTimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.enterContext(isolated_env({"LINKEE_CORE": "core"}))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        plane = CorePlane()
        memory = SharedMemory(plane, "shared")
        settings = Settings(
            data_dir=Path(self.tmp), llm_base_url="http://llm", llm_api_key="key", llm_model="m",
        )
        self.server = Server(EvolutionService(EvolutionStore(Path(self.tmp)), memory, IdleLLM(), settings),
                             memory, plane, "shared")
        self.addCleanup(self.server.evolution.close)

    def save(self, content: str, *, person: str = "甲", layer: str = "member", **extra) -> dict:
        return self.server.call_tool("memory_save", {
            "content": content, "kind": "preference", "person": person, "layer": layer,
            "project": "望舒", **extra,
        })

    def recall(self, query: str, **extra) -> list[dict]:
        return self.server.call_tool("memory_recall", {"query": query, "project": "望舒", **extra})["results"]

    def test_supersede_chain_is_visible_and_as_of_reads_the_old_version(self) -> None:
        old = self.save("发布窗口在周四下午", subject="发布窗口", occurredAt="2026-01-10")
        new = self.save("发布窗口改到周二上午", subject="发布窗口", occurredAt="2026-06-10",
                        supersedes=old["id"])
        now = self.recall("发布窗口")
        self.assertEqual([h["id"] for h in now], [new["id"]])
        self.assertEqual(now[0].get("supersedes"), old["id"])
        before = self.recall("发布窗口", asOf="2026-03-01T00:00:00+00:00")
        self.assertEqual([h["id"] for h in before], [old["id"]])
        self.assertEqual(before[0].get("supersededBy"), new["id"])
        got = self.server.call_tool("memory_get", {"id": old["id"]})
        self.assertEqual(got["item"]["supersededBy"], new["id"])
        self.assertEqual(got["item"]["supersedes"], "")

    def test_hits_carry_form_and_trust(self) -> None:
        rule = self.save("发布前必须跑回归", kind="workflow", subject="发布流程")
        pref = self.save("喜欢先看结论", kind="preference", subject="回答风格")
        rule_hit = next(h for h in self.recall("发布") if h["id"] == rule["id"])
        pref_hit = next(h for h in self.recall("喜欢 结论") if h["id"] == pref["id"])
        self.assertEqual((rule_hit["form"], rule_hit["trust"]), ("instruction", "user"))
        self.assertEqual((pref_hit["form"], pref_hit["trust"]), ("statement", "user"))

    def test_member_statement_ranks_above_team_default_for_same_subject(self) -> None:
        team = self.save("团队默认发布窗口在周五", layer="team", subject="发布窗口")
        mine = self.save("我的发布窗口在周一", layer="member", subject="发布窗口")
        hits = self.recall("发布窗口")
        ids = [h["id"] for h in hits]
        self.assertIn(mine["id"], ids)
        self.assertIn(team["id"], ids)
        self.assertLess(ids.index(mine["id"]), ids.index(team["id"]))
        # 明确只看团队层时，不因个人记忆被挤出。
        team_only = self.recall("发布窗口", layer="team")
        self.assertEqual([h["id"] for h in team_only], [team["id"]])


if __name__ == "__main__":
    unittest.main()
