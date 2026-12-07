"""团队模式下能不能调一个工具，取决于 auth.py 里按名字手写的角色范围。

范围是一条条列的，引擎后来加的工具没跟着加进去，对外的工具列表里就有了一些四个角色都调不了的工具
（graph_schema、db_describe_table、memory_save_batch 等），范围里也还留着早就不对外的名字。
这里拿引擎实际开放的工具逐个对照，两边再各走丢一边都会在这里失败。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.auth import INGESTOR_SCOPES, MEMBER_SCOPES, OPT_IN_TOOLS, ROLE_SCOPES, TEAM_BOT_SCOPES

# 查团队公共资料时先要看的东西：图谱里有哪些类型和关系、表有哪些列、文档有哪些。
CATALOGUE_READS = ("graph_schema", "db_describe_table", "kb_count", "kb_list_documents")


class RoleScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 引擎真实开放的工具，本地 stdio 和云端入口各一份。开发者的 .env 不参与，数据写到临时目录。
        from linkeemem.server import build_app, current_remote

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                mock.patch("linkeemem.paths.load_dotenv", return_value=False), \
                mock.patch.dict(os.environ, {"LINKEE_DATA_ROOT": f"{tmp}/memory", "SKILL_EVOLUTION_DATA_DIR": f"{tmp}/evolution"}):
            app = build_app()
            try:
                cls.local = {tool["name"] for tool in app.tool_definitions()}
                token = current_remote.set(True)
                try:
                    cls.cloud = {tool["name"] for tool in app.tool_definitions()}
                finally:
                    current_remote.reset(token)
            finally:
                app.evolution.close()

    def test_no_scope_names_a_tool_the_engine_does_not_offer(self):
        scoped = set().union(*ROLE_SCOPES.values())
        self.assertEqual(sorted(scoped - self.local), [])

    def test_every_cloud_tool_is_reachable_by_some_role_or_declared_opt_in(self):
        reachable = set().union(*(self.cloud & scopes for scopes in ROLE_SCOPES.values()))
        self.assertEqual(sorted(self.cloud - reachable), sorted(OPT_IN_TOOLS))

    def test_opt_in_tools_are_not_in_any_default_role(self):
        for role, scopes in ROLE_SCOPES.items():
            with self.subTest(role=role):
                self.assertEqual(sorted(scopes & OPT_IN_TOOLS), [])

    def test_a_token_with_explicit_scopes_still_reaches_the_opt_in_tools(self):
        from linkeemem.auth import AuthContext

        auth = AuthContext("alpha", "alice", "admin", "cursor", frozenset({"memory_recall", *OPT_IN_TOOLS}), "test")
        for name in OPT_IN_TOOLS:
            self.assertTrue(auth.allows(name), name)

    def test_catalogue_reads_reach_everyone_who_reads_team_material(self):
        for name in CATALOGUE_READS:
            for role in ("member", "admin", "team_bot"):
                self.assertIn(name, ROLE_SCOPES[role], role)

    def test_members_also_read_skills_and_save_in_batch(self):
        for name in ("skill_list", "skill_search", "skill_get", "memory_save_batch"):
            self.assertIn(name, MEMBER_SCOPES)
            self.assertIn(name, ROLE_SCOPES["admin"])
        # 机器人读文档、表格和图谱，不读技能，也不写。
        for name in ("skill_search", "skill_get", "memory_save_batch", "skill_upsert"):
            self.assertNotIn(name, TEAM_BOT_SCOPES)

    def test_importers_write_in_batch_but_read_no_catalogue(self):
        self.assertIn("memory_save_batch", INGESTOR_SCOPES)
        for name in (*CATALOGUE_READS, "memory_recall", "kb_search", "skill_search"):
            self.assertNotIn(name, INGESTOR_SCOPES)

    def test_the_retired_tools_stay_out_of_the_scopes(self):
        from linkeemem.engine.data_plane import MODEL_TOOLS

        scoped = set().union(*ROLE_SCOPES.values())
        self.assertEqual(sorted(scoped & MODEL_TOOLS), [])
        # 这两个从来不在对外的工具列表里：自然语言查询由智能体自己写 SQL，图谱三元组由智能体整理好再写入。
        self.assertNotIn("db_query_nl", scoped)
        self.assertNotIn("graph_add_triples_from_text", scoped)
        self.assertNotIn("db_import_csv", scoped)


if __name__ == "__main__":
    unittest.main()
