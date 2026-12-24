"""核心模式下两种沉淀方式都能把对话收成经验：智能体交回模型输出，或配置模型后台生成。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import isolated_env  # noqa: E402
from test_experience_skills import CREATE, DRAFT, SUMMARY  # noqa: E402
from test_linkeemem import IdleLLM, ScriptedLLM  # noqa: E402

from linkeemem.core import Core  # noqa: E402
from linkeemem.evolution.config import Settings  # noqa: E402
from linkeemem.evolution.pipeline import EvolutionService  # noqa: E402
from linkeemem.evolution.store import EvolutionStore  # noqa: E402
from linkeemem.memory_port import CorePlane, SharedMemory  # noqa: E402
from linkeemem.server import Server  # noqa: E402
from linkeemem.terms import lookup, prompt_terms  # noqa: E402

MESSAGES = [
    {"role": "user", "content": "帮我把 deploy-service 发布到测试环境"},
    {"role": "assistant", "content": "先跑迁移，再发布服务"},
]


def build(tmp: str, llm, *, history_threshold: int = 0) -> Server:
    plane = CorePlane()
    memory = SharedMemory(plane, "shared")
    settings = Settings(
        data_dir=Path(tmp), llm_base_url="http://llm", llm_api_key="key", llm_model="m",
        accumulate_rounds=1, history_threshold=history_threshold,
    )
    return Server(EvolutionService(EvolutionStore(Path(tmp)), memory, llm, settings), memory, plane, "shared")


class CoreEvolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.enterContext(isolated_env({"LINKEE_CORE": "core"}))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())

    def close(self, server: Server) -> None:
        server.evolution.close()

    def experiences(self, server: Server) -> list[dict]:
        page = server.call_tool("memory_recall", {"query": "deploy-service 发布", "include": ["memory"]})
        return [hit for hit in page["results"] if hit.get("kind") == "experience"]

    def test_agent_supplied_model_output_becomes_a_pending_experience(self) -> None:
        server = build(self.tmp, IdleLLM())
        self.addCleanup(self.close, server)
        answer = server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": MESSAGES})
        self.assertTrue(answer["needsModel"])
        self.assertEqual(answer["step"], "summary")
        self.assertIn("deploy-service", answer["prompt"])
        answer = server.call_tool("evolution_continue", {"sessionKey": "s1", "output": SUMMARY})
        self.assertEqual(answer["step"], "decision")
        answer = server.call_tool("evolution_continue", {"sessionKey": "s1", "output": CREATE})
        self.assertEqual(answer["step"], "experience")
        done = server.call_tool("evolution_continue", {"sessionKey": "s1", "output": DRAFT})
        self.assertEqual((done["outcome"], done["status"], done["action"]), ("experience", "pending", "create"))
        self.assertTrue(done["id"])
        hits = self.experiences(server)
        self.assertEqual([hit["id"] for hit in hits], [done["id"]])
        self.assertEqual((hits[0]["kind"], hits[0]["reviewStatus"], hits[0]["origin"]), ("experience", "pending", "model"))
        self.assertEqual(hits[0]["layer"], "member")
        item = server.call_tool("memory_get", {"id": done["id"]})["item"]
        self.assertEqual(item["status"], "active")
        self.assertFalse((self.root / "memory/storage/shared/memory.db").exists())
        self.assertTrue((self.root / "memory/storage/shared/core.db").is_file())

    def test_configured_model_runs_evolution_in_core(self) -> None:
        server = build(self.tmp, ScriptedLLM([SUMMARY, CREATE, DRAFT]))
        self.addCleanup(self.close, server)
        answer = server.call_tool("evolution_ingest", {"sessionKey": "s2", "messages": MESSAGES, "run": True})
        self.assertTrue(answer["triggered"])
        self.assertEqual(answer["outcome"]["outcome"], "experience")
        hits = self.experiences(server)
        self.assertEqual([hit["id"] for hit in hits], [answer["outcome"]["id"]])
        self.assertEqual((hits[0]["origin"], hits[0]["reviewStatus"]), ("model", "pending"))

    def test_revising_an_experience_in_the_same_session_supersedes_it(self) -> None:
        server = build(self.tmp, IdleLLM())
        self.addCleanup(self.close, server)
        server.call_tool("evolution_ingest", {"sessionKey": "s3", "messages": MESSAGES})
        server.call_tool("evolution_continue", {"sessionKey": "s3", "output": SUMMARY})
        server.call_tool("evolution_continue", {"sessionKey": "s3", "output": CREATE})
        first = server.call_tool("evolution_continue", {"sessionKey": "s3", "output": DRAFT})
        revise = ('{"decision":"experience","action":"update","skillName":"deploy-service","targetId":"%s",'
                  '"confidence":0.9,"reason":"步骤变了"}' % first["id"])
        revised = ('{"name":"deploy-service","description":"部署新版","shortcut":"部署服务",'
                   '"skillMd":"---\\nname: deploy-service\\n---\\n# 部署\\n先检查端口，再迁移","scripts":[],"references":[]}')
        again = [MESSAGES[0], {"role": "assistant", "content": "先检查端口，再迁移，最后发布服务"}]
        server.call_tool("evolution_ingest", {"sessionKey": "s3", "messages": again})
        server.call_tool("evolution_continue", {"sessionKey": "s3", "output": SUMMARY})
        answer = server.call_tool("evolution_continue", {"sessionKey": "s3", "output": revise})
        self.assertEqual(answer["step"], "experience")
        done = server.call_tool("evolution_continue", {"sessionKey": "s3", "output": revised})
        self.assertEqual((done["outcome"], done["action"]), ("experience", "update"))
        self.assertEqual(server.call_tool("memory_get", {"id": first["id"]})["item"]["status"], "archived")
        hits = self.experiences(server)
        self.assertEqual([hit["id"] for hit in hits], [done["id"]])

    def test_terms_in_core_are_used_for_protection_and_prompts(self) -> None:
        plane = CorePlane()
        plane.manage_terms("shared", "import", {"rows": [
            {"term": "仓库管理系统", "aliases": ["WMS"], "english": "wms"},
        ]})
        self.assertEqual([row["term"] for row in lookup("shared", "使用 WMS")], ["仓库管理系统"])
        self.assertIn("仓库管理系统", prompt_terms("shared", "使用 WMS"))
        server = build(self.tmp, IdleLLM())
        self.addCleanup(self.close, server)
        listed = server.call_tool("term_lookup", {"list": True})
        self.assertEqual(listed["terms"], [{"term": "仓库管理系统", "aliases": ["WMS"]}])
        found = server.call_tool("term_lookup", {"text": "使用 WMS"})
        self.assertEqual([row["term"] for row in found["terms"]], ["仓库管理系统"])

    def test_event_cards_in_core_use_the_stored_core_library(self) -> None:
        from linkeemem.event_cards import run_core

        class SchemaLLM:
            configured = True

            def __init__(self, reply: str) -> None:
                self.reply = reply

            def complete_schema(self, prompt, schema, max_tokens=3000):
                return self.reply

        core = CorePlane().library("shared")
        rows = [
            {"type": "sms", "id": "s-1", "timestamp": 1700000000000,
             "data": {"sender": "shop", "text": "订单 JD7701 支付 268 元，第1次通知"},
             "anchors": [{"kind": "order_id", "value": "JD7701", "quality": 0.9}]},
            {"type": "sms", "id": "s-2", "timestamp": 1700000001000,
             "data": {"sender": "shop", "text": "订单 JD7701 支付 268 元，第2次通知"},
             "anchors": [{"kind": "order_id", "value": "JD7701", "quality": 0.9}]},
        ]
        core.ingest(rows, person="lin", project="望舒")
        self.assertTrue(core.event_card_targets())
        reply = json.dumps({"cards": [{"event": "e1", "title": "到账回执", "summary": "订单JD7701支付268元",
                                       "evidence": ["r1"]}]}, ensure_ascii=False)
        outcomes = run_core(Core(self.root / "memory/storage/shared/core.db"), SchemaLLM(reply))
        self.assertEqual([row["status"] for row in outcomes], ["done"])
        event = core.event_read({"include_team": True, "member_persons": ["lin"]}, key="JD7701")["events"][0]
        self.assertEqual(event["card"]["title"], "到账回执")


if __name__ == "__main__":
    unittest.main()
