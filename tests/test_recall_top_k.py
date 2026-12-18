"""memory_recall 的 top_k：上限、不合规格时的处理，以及 hasMore。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.engine.capabilities.memory.tools import MAX_TOP_K as ENGINE_MAX_TOP_K
from linkeemem.engine.capabilities.memory.tools import build_memory_tools
from linkeemem.memory_port import MAX_TOP_K
from test_linkeemem import build

SAVED = 30


def call(server, name, arguments, request_id=1):
    return server.handle(
        {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )


def recalled(server, **arguments):
    return call(server, "memory_recall", {"query": "发布", **arguments})["result"]["structuredContent"]


def rollup(server, **arguments):
    return server.call_tool("memory_rollup", {"query": "发布", **arguments})


class TopKTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.server, self.plane = build(self._tmp.name)
        self.save(SAVED)

    def tearDown(self):
        self.server.evolution.store.close()
        self._tmp.cleanup()

    def save(self, count, start=0):
        # Distinct contents: the engine folds an exact duplicate into the existing memory.
        for i in range(start, start + count):
            self.server.call_tool("memory_save", {"content": f"第 {i} 次发布", "kind": "summary"})

    def store_arguments(self):
        return [arguments for name, arguments in self.plane.calls if name == "lk_memory_recall"][-1]

    def test_the_answer_names_the_top_k_that_was_used(self):
        self.assertEqual(recalled(self.server, top_k=12)["topK"], 12)
        self.assertEqual(recalled(self.server)["topK"], 8)
        self.assertEqual(recalled(self.server, top_k=None)["topK"], 8)
        # Said only when something was changed.
        self.assertNotIn("note", recalled(self.server, top_k=12))
        self.assertNotIn("note", recalled(self.server))

    def test_a_top_k_above_the_ceiling_is_brought_down_and_said_so(self):
        self.save(80, start=SAVED)
        for sent in (MAX_TOP_K + 1, 500, 10_000, "500", 2.5e2):
            with self.subTest(top_k=sent):
                answer = recalled(self.server, top_k=sent)
                self.assertEqual((answer["topK"], answer["count"], answer["hasMore"]), (MAX_TOP_K, MAX_TOP_K, True))
                self.assertIn(f"top_k={json.dumps(sent)} 超过上限，已按 {MAX_TOP_K} 条处理", answer["note"])

    def test_a_top_k_below_one_is_brought_up_to_one_and_said_so(self):
        for sent in (0, -5, 0.4, "-3"):
            with self.subTest(top_k=sent):
                answer = recalled(self.server, top_k=sent)
                self.assertEqual((answer["topK"], answer["count"], answer["hasMore"]), (1, 1, True))
                self.assertIn(f"top_k={json.dumps(sent)} 小于 1，已按 1 条处理", answer["note"])

    def test_a_fractional_top_k_is_cut_to_the_whole_number_and_said_so(self):
        answer = recalled(self.server, top_k=3.5)
        self.assertEqual((answer["topK"], answer["count"]), (3, 3))
        self.assertEqual(answer["note"], "top_k=3.5 不是整数，已按 3 条处理")

    def test_a_number_written_as_text_is_read(self):
        for sent, used in (("5", 5), (" 7 ", 7), ("3.0", 3)):
            with self.subTest(top_k=sent):
                answer = recalled(self.server, top_k=sent)
                self.assertEqual((answer["topK"], answer["count"]), (used, used))
                self.assertNotIn("note", answer)

    def test_a_top_k_that_is_not_a_number_falls_back_to_the_default_and_says_so(self):
        for sent in (True, False, "abc", "", " ", [5], {"n": 5}):
            with self.subTest(top_k=sent):
                answer = recalled(self.server, top_k=sent)
                self.assertEqual((answer["topK"], answer["count"]), (8, 8))
                self.assertIn(f"top_k={json.dumps(sent)} 不是数字，已按默认的 8 条处理", answer["note"])

    def test_no_top_k_ever_fails_the_call(self):
        # Through the MCP entrance every case above is an ordinary answer, never an error result.
        for sent, used in ((500, 100), (-5, 1), (3.5, 3), ("abc", 8), (True, 8), ([], 8), (None, 8)):
            with self.subTest(top_k=sent):
                answer = call(self.server, "memory_recall", {"query": "发布", "top_k": sent})["result"]
                self.assertFalse(answer.get("isError"), answer)
                self.assertEqual(answer["structuredContent"]["topK"], used)

    def test_the_ceiling_is_one_hundred(self):
        self.assertEqual(MAX_TOP_K, 100)
        self.save(80, start=SAVED)
        at_ceiling = recalled(self.server, top_k=MAX_TOP_K)
        self.assertEqual((at_ceiling["count"], at_ceiling["hasMore"], "note" in at_ceiling), (MAX_TOP_K, True, False))

    def test_has_more_when_matching_memories_are_left_out(self):
        cut = recalled(self.server, top_k=3)
        self.assertEqual((cut["count"], cut["hasMore"]), (3, True))

    def test_no_more_when_everything_matching_is_returned(self):
        exact = recalled(self.server, top_k=SAVED)
        self.assertEqual((exact["count"], exact["hasMore"]), (SAVED, False))
        room = recalled(self.server, top_k=MAX_TOP_K)
        self.assertEqual((room["count"], room["hasMore"]), (SAVED, False))

    def test_the_store_is_never_asked_for_more_than_the_ceiling(self):
        page = self.server.memory.recall_query(query="发布", top_k=500)
        self.assertEqual((self.store_arguments()["top_k"], len(page.hits), page.has_more), (MAX_TOP_K, SAVED, False))

    def test_the_tool_schemas_state_the_range(self):
        for name in ("memory_recall", "memory_rollup"):
            schema = next(tool for tool in self.server.tool_definitions() if tool["name"] == name)
            self.assertEqual(schema["inputSchema"]["properties"]["top_k"]["maximum"], MAX_TOP_K)

    def test_rollup_reads_top_k_the_same_way(self):
        for item in self.plane.saved:
            item["metadata"]["layer"] = "team"
        default = rollup(self.server)
        self.assertEqual((default["count"], default["topK"], "note" in default), (20, 20, False))
        cut = rollup(self.server, top_k=500)
        self.assertEqual((cut["count"], cut["topK"]), (SAVED, MAX_TOP_K))
        self.assertIn("超过上限", cut["note"])
        everything = rollup(self.server, top_k=MAX_TOP_K)
        self.assertEqual((everything["count"], everything["topK"]), (SAVED, MAX_TOP_K))
        unusable = rollup(self.server, top_k="abc")
        self.assertEqual((unusable["count"], unusable["topK"]), (20, 20))
        self.assertIn("不是数字", unusable["note"])


class RecordingMemory:
    """Stands in for the memory service: remembers the top_k it was asked for and has that many hits."""

    def __init__(self, hits):
        self.hits = hits
        self.asked = []

    async def recall(self, query, **options):
        self.asked.append(options["top_k"])
        return self.hits[: options["top_k"]]


class EngineToolTests(unittest.TestCase):
    def recall(self, count, **arguments):
        memory = RecordingMemory([{"id": str(index)} for index in range(count)])
        spec = next(tool for tool in build_memory_tools(memory) if tool.name == "memory_recall")
        return memory, asyncio.run(spec.handler("发布", **arguments))

    def test_one_extra_hit_tells_whether_more_match(self):
        memory, result = self.recall(4, top_k=3)
        self.assertEqual((memory.asked, result["count"], len(result["results"]), result["hasMore"]), ([4], 3, 3, True))
        memory, result = self.recall(3, top_k=3)
        self.assertEqual((result["count"], len(result["results"]), result["hasMore"]), (3, 3, False))

    def test_the_engine_allows_the_same_top_k_as_the_entrance(self):
        self.assertEqual(ENGINE_MAX_TOP_K, MAX_TOP_K)
        memory, result = self.recall(7, top_k=ENGINE_MAX_TOP_K)
        self.assertEqual((memory.asked, result["count"], result["hasMore"]), ([ENGINE_MAX_TOP_K + 1], 7, False))
        spec = next(tool for tool in build_memory_tools(RecordingMemory([])) if tool.name == "memory_recall")
        self.assertEqual(spec.input_schema["properties"]["top_k"]["maximum"], ENGINE_MAX_TOP_K)


if __name__ == "__main__":
    unittest.main()
