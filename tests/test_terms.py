"""术语、别名、经验保护和图谱归一。"""
from __future__ import annotations

import json
import unittest

from test_device_awareness import PERSONAL_TOKEN, isolated_env, make_server
from test_model_failures import FlakyLLM
from linkeemem.auth import current_project
from linkeemem.evolution.validate import check_terms, protect_terms
from linkeemem.http_transport import HttpTransport
from linkeemem.terms import lookup, manage, PACKS

WORD = {"term": "仓库管理系统", "aliases": ["WMS", "仓管平台"], "english": "warehouse-management"}


class TermTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(isolated_env({"LINKEE_DREAM_SCORE": "0"}))
        self.llm = FlakyLLM([])
        self.server = make_server(self.root, llm=self.llm)
        self.addCleanup(self.server.evolution.close)
        self.transport = HttpTransport(self.server, PERSONAL_TOKEN, allow_mcp=False)

    def request(self, path="", data=None, status=200):
        body = b"" if data is None else json.dumps({"workspace": "other", **data}).encode()
        result = self.transport.handle("GET" if data is None else "POST", "/admin/terms" + path, {
            "Authorization": "Bearer " + PERSONAL_TOKEN, "Content-Length": str(len(body)),
            "Content-Type": "application/json",
        }, body)
        self.assertEqual(result.status, status, result.body)
        return json.loads(result.body)

    def test_create_update_import_delete_scope_and_cache(self):
        self.assertEqual(self.transport.handle("GET", "/admin/terms", {}, b"").status, 401)
        first = self.request(data=WORD)["items"][0]
        self.assertEqual(first["aliases"], WORD["aliases"])
        result = self.server.call_tool("term_lookup", {"text": "使用 WMS"})
        self.assertEqual(result["terms"][0]["term"], WORD["term"])
        self.assertFalse(self.server.call_tool("term_lookup", {"text": "WMS", "profile": "other"})["terms"])
        self.request(data={**first, "aliases": "仓管、仓储程序"})
        self.assertFalse(lookup("shared", "WMS"))
        self.assertTrue(lookup("shared", "仓储程序"))
        self.request("/import", {"rows": [{"术语": "私有项目", "别名": "专用;代号", "项目": "alpha"}]})
        self.assertFalse(lookup("shared", "代号"))
        token = current_project.set("alpha")
        try:
            self.assertEqual(lookup("shared", "代号")[0]["term"], "私有项目")
        finally:
            current_project.reset(token)
        self.request("/delete", {"id": first["id"]})
        self.assertFalse(lookup("shared", "仓储程序"))
        self.request("/import", {"rows": [{"term": "应撤销"}, {}]}, status=400)
        self.assertEqual(len(self.request()["items"]), 1)

    def test_gateway_list_is_scoped_and_excludes_definitions(self):
        from jsonschema import Draft202012Validator
        from linkeemem.server import TOOLS

        self.request(data={**WORD, "definition": "内部释义"})
        self.request(data={"term": "望舒", "project": "alpha", "aliases": ["WS"]})
        self.request(data={"term": "青松", "project": "beta"})
        expected = {"term": WORD["term"], "aliases": WORD["aliases"]}
        self.assertEqual(self.server.call_tool("term_lookup", {"list": True})["terms"], [expected])
        args = {"list": True, "project": "alpha"}
        schema = Draft202012Validator(TOOLS["term_lookup"]["inputSchema"])
        schema.validate(args)
        schema.validate({"text": "WMS"})
        self.assertCountEqual(self.server.call_tool("term_lookup", args)["terms"],
                              [expected, {"term": "望舒", "aliases": ["WS"]}])
        for args in ({}, {"list": False}, {"list": 1}, {"text": "WMS", "list": True}, {"text": 1}):
            with self.subTest(args=args):
                self.assertFalse(schema.is_valid(args))
                with self.assertRaises(ValueError):
                    self.server.call_tool("term_lookup", args)

    def test_packs_are_explicit_and_repeatable(self):
        self.assertFalse(self.request()["items"])
        for pack in PACKS:
            imported = self.request("/import", {"pack": pack})
            self.assertGreaterEqual(imported["written"], 49)
            self.assertEqual(self.request("/import", {"pack": pack})["written"], 0)

    def test_search_in_both_directions_including_existing_records(self):
        first = self.server.call_tool("memory_save", {"content": "本周 WMS 改版"})["id"]
        self.request(data=WORD)
        second = self.server.call_tool("memory_save", {"content": "仓库管理系统升级"})["id"]
        for query, expected in [("WMS", second), ("仓库管理系统", first)]:
            result = self.server.call_tool("memory_recall", {"query": query})
            self.assertIn(expected, [item["id"] for item in result["results"]])

    def test_term_issues_repair_and_skill_name(self):
        manage("shared", "save", WORD)
        self.assertEqual(protect_terms("shared", "仓库管理系统", "请使用 WMS")[0], "请使用 仓库管理系统")
        self.assertEqual(check_terms("仓库管理系统", "仓库管理系統", [WORD])[0]["term"], WORD["term"])
        self.llm.script = [json.dumps({"name": "WMS", "skillMd": "---\nname: WMS\n---\n# WMS 启动"})]
        item = self.server.evolution._experience(
            {}, session_key="s", agent_id="agent", task_key="example", summary_text="流程",
            messages=[{"role": "user", "content": "仓库管理系统"}], user_goal="操作", confidence=1,
        )
        self.assertEqual(item["name"], WORD["english"])
        self.assertIn("专有名词", self.llm.prompts[0])
        from linkeemem.admin_data import get_experience

        self.assertEqual(get_experience("shared", item["id"])["termIssues"][0]["found"], "WMS")

    def test_graph_aliases_share_one_node(self):
        manage("shared", "save", WORD)
        operation = self.server.call_tool("operation_begin", {"mode": "write"})["operation_id"]
        try:
            self.server.call_tool("graph_upsert_triples", {"operation_id": operation, "triples": [
                {"subject": word, "relation": "管理", "object": "库存"} for word in ("WMS", "仓库管理系统")
            ]})
        finally:
            self.server.call_tool("operation_close", {"operation_id": operation})
        data = json.loads((self.root / "memory/storage/shared/graph.json").read_bytes())
        labels = [node["label"] for node in data["nodes"]]
        self.assertNotIn("WMS", labels)
        self.assertEqual(labels.count("仓库管理系统"), 1)
