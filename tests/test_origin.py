"""Where a memory came from, recorded by the path that wrote it and never by the caller.

An agent's own save, a model's output (a preference or fact drawn from a document or a conversation, an
experience, a team summary) and an imported conversation or the user's own words used to look the same in
the library. Each now carries ``origin``: recall results and memory_get report it, memory_recall can be
limited to some of them, and nothing a caller sends can change it.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import ADMIN_TOKEN, admin_get, isolated_env, make_server, mcp_call, mcp_init  # noqa: E402
from test_linkeemem import FakePlane, IdleLLM, ReceiptPlane, build  # noqa: E402
from test_materials import DOC, FACTS, add_document, team  # noqa: E402
from test_model_failures import DECISION, DRAFT, FlakyLLM  # noqa: E402

SUMMARY_WITH_A_PREFERENCE = (
    '{"summary":"部署","userGoal":"部署服务","keyContext":"","toolUsage":[],'
    '"preferences":[{"content":"回答尽量简短","quote":"以后回答尽量简短"}]}'
)
EXPERIENCE_DECISION = (
    '{"decision":"experience","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}'
)
ROLLED_UP = '{"items":[{"content":"团队决定周五发布","kind":"decision","sources":["c1"],"people":["张三"]}]}'


class BatchPlane(ReceiptPlane):
    """ReceiptPlane that also answers a batch save, keeping each item as a single save keeps one."""

    def call(self, name, arguments):
        if name != "lk_memory_save_batch":
            return super().call(name, arguments)
        self.calls.append((name, dict(arguments)))
        ids = [
            FakePlane.call(self, "lk_memory_save", {**item, "scope": arguments.get("scope")})["id"]
            for item in arguments["items"]
        ]
        return {
            "receipt_id": "r-batch",
            "results": [{"surface": "memory", "operation": "memory_save_batch", "status": "stored", "details": {"ids": ids}}],
        }


class WritePathTests(unittest.TestCase):
    """The four write paths of the memory port, each marking what it writes its own way."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.llm = FlakyLLM([])
        self.plane = BatchPlane()
        self.server, self.plane = build(self._tmp.name, self.llm, rounds=1, plane=self.plane)

    def tearDown(self):
        self.server.evolution.close()
        self._tmp.cleanup()

    def saved(self) -> list[dict]:
        return list(self.plane.saved)

    def test_what_an_agent_saves_is_the_agents_whatever_it_sends(self):
        one = self.server.call_tool("memory_save", {"content": "周一开周会", "metadata": {"origin": "model"}})
        batch = self.server.call_tool(
            "memory_save_batch",
            {"items": [{"content": "周二发版", "metadata": {"origin": "import"}}, {"content": "周三复盘"}]},
        )
        self.assertEqual((one["origin"], batch["origin"]), ("agent", "agent"))
        self.assertEqual([item["metadata"]["origin"] for item in self.saved()], ["agent", "agent", "agent"])

        # This plane answers every recall with everything it kept.
        recalled = self.server.call_tool("memory_recall", {"query": "周会"})
        self.assertEqual([hit["origin"] for hit in recalled["results"]], ["agent", "agent", "agent"])
        loaded = self.server.call_tool("memory_get", {"id": one["id"]})
        self.assertEqual(loaded["item"]["origin"], "agent")

    @patch.dict("os.environ", {"LINKEE_RAW_TURNS": "memory"})
    def test_an_imported_conversation_and_the_users_own_words_are_imports(self):
        server, plane = build(self._tmp.name, IdleLLM(), rounds=1, plane=ReceiptPlane())
        try:
            server.call_tool(
                "memory_import_conversation",
                {"sessionKey": "chat-1", "messages": [{"speaker": "梅兰妮", "content": "周二去看画展"}, {"content": "听起来很棒"}]},
            )
            server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": [{"role": "user", "content": "帮我部署服务"}]})
            self.assertEqual(
                sorted((item["metadata"]["source"], item["metadata"]["origin"]) for item in plane.saved),
                [("conversation", "import"), ("conversation", "import"), ("linkeemem", "import")],
            )
        finally:
            server.evolution.close()

    def test_what_a_model_writes_is_the_models(self):
        self.llm.script = [SUMMARY_WITH_A_PREFERENCE, EXPERIENCE_DECISION, DRAFT]
        settled = self.server.call_tool(
            "evolution_run", {"sessionKey": "s1", "messages": [
                {"role": "user", "content": "帮我部署服务"}, {"role": "user", "content": "以后回答尽量简短"},
            ]}
        )
        self.assertEqual(settled["outcome"]["outcome"], "experience")
        self.llm.script = [FACTS]
        self.assertTrue(self.server.evolution.note_material(source="kb_add_text", content=DOC))
        self.assertEqual(self.server.evolution.dream_once()["materials"][0]["saved"], 2)
        self.server.call_tool("memory_save", {"content": "部署安排在周五", "layer": "team"})
        asked = self.server.call_tool("memory_rollup", {"query": "部署"})
        self.assertTrue(asked["needsModel"])
        self.server.call_tool("memory_rollup_commit", {"output": ROLLED_UP, "rollupId": asked["rollupId"]})

        by_content = {item["content"]: item["metadata"]["origin"] for item in self.saved()}
        self.assertEqual(by_content["回答尽量简短"], "model")  # a preference from the conversation summary
        self.assertEqual(by_content["---\nname: deploy-service\n---\n# 部署\n先检查环境"], "model")  # the experience
        self.assertEqual(by_content["发布前先跑数据库迁移"], "model")  # a decision drawn from the document
        self.assertEqual(by_content["上线后观察一小时"], "model")  # a fact drawn from the document
        self.assertEqual(by_content["团队决定周五发布"], "model")  # the team summary
        # The user's own words handed in with the conversation are kept as what they are.
        self.assertNotIn("帮我部署服务", by_content)
        self.assertIn("帮我部署服务", [row["content"] for row in self.plane.records])


class RecallParameterTests(unittest.TestCase):
    """memory_recall's origin parameter on a real library."""

    def server_with(self, root):
        server = make_server(root)
        server.call_tool("memory_save", {"content": "周一开周会"})
        server.call_tool(
            "memory_import_conversation",
            {"sessionKey": "chat-1", "messages": [{"speaker": "梅兰妮", "content": "周二去看画展"}]},
        )
        return server

    def test_recall_can_be_limited_to_some_origins(self):
        with isolated_env() as root:
            server = self.server_with(root)
            try:
                everything = server.call_tool("memory_recall", {"query": "周会 画展"})
                self.assertEqual(sorted(hit["origin"] for hit in everything["results"]), ["agent", "import"])
                self.assertNotIn("note", everything)
                mine = server.call_tool("memory_recall", {"query": "周会 画展", "origin": "agent"})
                self.assertEqual([(hit["origin"], hit["content"]) for hit in mine["results"]], [("agent", "周一开周会")])
                # Case is ignored, and a list is read as any of them.
                imported = server.call_tool("memory_recall", {"query": "周会 画展", "origin": "Import"})
                self.assertEqual([hit["content"] for hit in imported["results"]], ["梅兰妮：周二去看画展"])
                both = server.call_tool("memory_recall", {"query": "周会 画展", "origin": ["agent", "import"]})
                self.assertEqual(both["count"], 2)
                self.assertEqual(server.call_tool("memory_recall", {"query": "周会 画展", "origin": "model"})["results"], [])
                loaded = server.call_tool("memory_get", {"id": mine["results"][0]["id"]})
                self.assertEqual(loaded["item"]["origin"], "agent")
            finally:
                server.evolution.close()

    def test_an_origin_that_is_not_one_is_dropped_and_said_so(self):
        with isolated_env() as root:
            server = self.server_with(root)
            try:
                # Nothing is filtered when nothing that was sent is an origin.
                unfilters = server.call_tool("memory_recall", {"query": "周会 画展", "origin": "god"})
                self.assertEqual(unfilters["count"], 2)
                self.assertEqual(unfilters["note"], 'origin "god" 不是 agent、model、import 之一，已忽略，本次没有按来源筛选')
                mixed = server.call_tool("memory_recall", {"query": "周会 画展", "origin": ["import", "god"]})
                self.assertEqual((mixed["count"], mixed["note"]), (1, 'origin "god" 不是 agent、model、import 之一，已忽略'))
                empty = server.call_tool("memory_recall", {"query": "周会 画展", "origin": []})
                self.assertEqual((empty["count"], "note" in empty), (2, False))
                # Said next to whatever else was corrected in the same call.
                both = server.call_tool("memory_recall", {"query": "周会 画展", "origin": "god", "top_k": 0})
                self.assertEqual((both["count"], both["topK"]), (1, 1))
                self.assertEqual(both["note"], 'top_k=0 小于 1，已按 1 条处理；origin "god" 不是 agent、model、import 之一，已忽略，本次没有按来源筛选')
            finally:
                server.evolution.close()


class TeamLibraryTests(unittest.TestCase):
    def test_what_the_model_drew_from_a_team_document_is_told_from_what_a_member_saved(self):
        with team([FACTS]) as world:
            add_document(world)
            session = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})

            def call(tool, arguments):
                return mcp_call(world.transport, world.member, session, tool, arguments)

            call("memory_save", {"content": "发布前先跑数据库迁移", "kind": "decision"})
            world.server.evolution.dream_once()
            # 团队模式下模型从素材抽出的记忆先是待审核候选，管理员通过后才进入召回。
            from linkeemem.admin_data import approve_team_proposal, list_team_proposals

            for proposal in list_team_proposals("alpha"):
                approve_team_proposal("alpha", proposal["id"])

            everything = call("memory_recall", {"query": "数据库迁移"})["results"]
            self.assertEqual(sorted((hit["origin"], hit["layer"]) for hit in everything), [("agent", "member"), ("model", "team")])
            mine = call("memory_recall", {"query": "数据库迁移", "origin": "agent"})["results"]
            self.assertEqual([(hit["origin"], hit["layer"], hit["person"]) for hit in mine], [("agent", "member", "zhangsan")])
            drawn = call("memory_recall", {"query": "数据库迁移", "origin": "model"})["results"]
            self.assertEqual([(hit["origin"], hit["layer"], hit["person"]) for hit in drawn], [("model", "team", "team")])
            # The admin's list of the team's memories carries it as well.
            listed = admin_get(world.transport, ADMIN_TOKEN, "/admin/memories?workspace=alpha")["items"]
            self.assertEqual(sorted((item["origin"], item["layer"]) for item in listed), [("agent", "member"), ("model", "team"), ("model", "team")])


if __name__ == "__main__":
    unittest.main()
