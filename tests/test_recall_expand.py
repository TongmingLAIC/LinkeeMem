"""通过产品工具和隔离 SQLite 库验证二轮召回、可见范围和分页。"""
from __future__ import annotations

import inspect
import unittest
from typing import Any
from unittest.mock import patch

from test_device_awareness import isolated_env, make_server
from linkeemem.auth import AccessStore, AuthContext, MEMBER_SCOPES, current_access, current_auth
from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.server import TOOLS


class RecallExpandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.enterContext(isolated_env())
        self.app = make_server(self.root)
        self.addCleanup(self.app.evolution.close)
        self.addCleanup(self.app.close)

    def as_reader(self) -> None:
        access = AccessStore.open(self.root / "policy.json")
        access.set_projects("shared", {"north": {"members": ["reader"]}, "south": {"members": ["other"]}})
        auth = AuthContext("shared", "reader", "member", "test", MEMBER_SCOPES, "fixture")
        self.addCleanup(current_auth.reset, current_auth.set(auth))
        self.addCleanup(current_access.reset, current_access.set(access))

    def save(self, text: str, **kwargs: Any) -> str:
        args = {"content": text, "person": "reader", "project": "north", "occurredAt": "2026-01-10", **kwargs}
        return self.app.call_tool("memory_save", args)["id"]

    def recall(self, **kwargs: Any) -> tuple[dict, list[dict]]:
        # 只观察查询条件，不替换排序、分词和实际的 SQLite 检索。
        original = SQLiteMemoryStore._by_keywords
        with patch.object(SQLiteMemoryStore, "_by_keywords", autospec=True, side_effect=original) as query:
            result = self.app.call_tool("memory_recall", {"query": "林海项目", **kwargs})
        calls = [inspect.signature(original).bind(*c.args, **c.kwargs).arguments for c in query.call_args_list]
        return result, calls

    def test_expansion_is_optional_and_invalid_values_are_reported(self) -> None:
        schema = TOOLS["memory_recall"]["inputSchema"]
        self.assertIn("expand", schema["properties"])
        self.assertNotIn("expand", schema["required"])
        bridge = self.save("林海项目由 Alice Parker 负责。")
        self.save("Alice Parker 的办公室在杭州。")
        for args in ({}, {"expand": 0}):
            with self.subTest(args=args):
                page, calls = self.recall(**args)
                self.assertEqual([c["query"] for c in calls], ["林海项目"])
                self.assertEqual([h["id"] for h in page["results"]], [bridge])
                self.assertNotIn("note", page)
        for invalid in ("bad", -1, 4, [], True):
            with self.subTest(expand=invalid):
                page, calls = self.recall(expand=invalid, top_k=0)
                self.assertIn("expand", page["note"])
                self.assertIn("top_k", page["note"])
                self.assertEqual(len(calls), 1)
                self.assertEqual(page["count"], 1)
                self.assertEqual(page["results"][0]["id"], bridge)

    def test_no_second_query_when_no_new_entity(self) -> None:
        self.save("Alice Parker")
        for query in ("Alice Parker", "缺席的关键词"):
            with self.subTest(query=query):
                _, calls = self.recall(query=query, expand=1)
                self.assertEqual([c["query"] for c in calls], [query])

    def test_only_first_three_visible_hits_can_supply_entities(self) -> None:
        names = ("Alice Parker", "Brenda Nelson", "Harold Wilson", "Oliver Carter")
        people = {self.save(f"林海项目由 {name} 负责。"): name for name in names}
        self.save("林海项目由 Hidden Baxter 负责。", person="other")
        self.as_reader()
        first, _ = self.recall()
        ordered = [people[h["id"]] for h in first["results"]]
        self.assertEqual(len(ordered), 4)
        _, calls = self.recall(expand=1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["query"], "林海项目")
        extra = calls[1]["query"].casefold()
        self.assertTrue(any(word.casefold() in extra for name in ordered[:3] for word in name.split()))
        for word in (ordered[3] + " Hidden Baxter").split():
            self.assertNotIn(word.casefold(), extra)

    def test_chinese_entity_links_two_memories(self) -> None:
        bridge = self.save("林海项目由「晨星科技」负责。")
        follow = self.save("晨星科技总部在杭州。")
        page, calls = self.recall(expand=1)
        self.assertEqual(len(calls), 2)
        self.assertIn("晨星科技", calls[1]["query"])
        self.assertEqual({h["id"] for h in page["results"]}, {bridge, follow})

    def test_lookahead_is_not_a_seed(self) -> None:
        first = self.save("林海项目")
        self.save("林海项目由 Alice Parker 负责。")
        page, calls = self.recall(expand=1, top_k=1)
        self.assertEqual([h["id"] for h in page["results"]], [first])
        self.assertTrue(page["hasMore"])
        self.assertEqual(len(calls), 1)

    def test_second_round_respects_person_project_time_and_layer(self) -> None:
        bridge = self.save("林海项目由 Alice Parker 负责。")
        visible = self.save("Alice Parker 的办公室在杭州。")
        self.save("Alice Parker 的私人笔记。", person="other")
        self.save("Alice Parker 的南区记录。", project="south")
        self.save("Alice Parker 的旧笔记。", occurredAt="2025-01-01")
        self.save("Alice Parker 的公共笔记。", layer="team", person="team")
        self.as_reader()
        page, calls = self.recall(project="*", layer="member", origin="agent", scope_filter=["profile"],
                                  between=["2026-01-01", "2026-02-01"], expand=1)
        self.assertEqual(len(calls), 2)
        for key in ("where", "bind"):
            self.assertEqual(calls[0][key], calls[1][key])
        self.assertEqual({h["id"] for h in page["results"]}, {bridge, visible})
        self.assertFalse(page["hasMore"])

    def test_two_rounds_deduplicate_before_pagination(self) -> None:
        bridge = self.save("林海项目由 Alice Parker 负责。")
        a = self.save("Alice Parker 的办公室在杭州。")
        b = self.save("Alice Parker 周三开会。")
        for limit, more in ((2, True), (3, False)):
            with self.subTest(limit=limit):
                page, calls = self.recall(expand=1, top_k=limit)
                self.assertEqual(len(calls), 2)
                ids = [h["id"] for h in page["results"]]
                self.assertEqual(ids[0], bridge)
                self.assertEqual(len(set(ids)), limit)
                self.assertEqual(page["count"], limit)
                self.assertEqual(page["topK"], limit)
                self.assertIs(page["hasMore"], more)
                if not more:
                    self.assertEqual(set(ids), {bridge, a, b})
