"""Shared memory across agent names, without a live storage process."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.memory_port import SharedMemory
from linkeemem.server import Server
from linkeemem.evolution.config import Settings
from linkeemem.evolution.pipeline import EvolutionService
from linkeemem.evolution.store import EvolutionStore


class FakePlane:
    def __init__(self):
        self.calls = []
        self.saved = []
        self.records = []

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name == "lk_operation_begin":
            return {"operation_id": "op", "profile": arguments.get("profile"), "mode": arguments.get("mode")}
        if name == "lk_memory_save":
            item = {
                "id": f"mem-{len(self.saved) + 1}",
                "content": arguments.get("content"),
                "score": 0.9,
                "scope": arguments.get("scope"),
                "kind": arguments.get("kind"),
                "metadata": arguments.get("metadata") or {},
            }
            self.saved.append(item)
            return {"id": item["id"], "scope": arguments.get("scope"), "kind": arguments.get("kind")}
        if name == "lk_memory_recall":
            if self.saved:
                return {"results": list(self.saved)}
            return {
                "results": [
                    {
                        "id": "mem-1",
                        "content": "发布前先跑迁移",
                        "score": 0.91,
                        "scope": "profile",
                        "kind": "decision",
                        "metadata": {"agent": "WorkBuddy", "sessionKey": "wb-1", "source": "linkeemem"},
                    }
                ]
            }
        if name == "lk_memory_forget":
            return {"id": arguments["item_id"], "deleted": True, "hard": arguments.get("hard", False)}
        if name == "lk_operation_close":
            return {"closed": True}
        return {"ok": True, "profile": arguments.get("profile")}

    def ingest_records(self, profile, rows, **options):
        written = 0
        for row in rows:
            entry = {"profile": profile, "agent": options["agent"], "person": options["person"], "project": options["project"],
                     "sessionKey": options["session_key"], "content": row["data"]["content"]}
            if entry not in self.records:
                self.records.append(entry)
                written += 1
        return {"written": written}

    def tool_definitions(self):
        return [{"name": "lk_kb_search", "description": "搜索知识库", "inputSchema": {"type": "object"}}]


class ReceiptPlane(FakePlane):
    """Answer like the real storage engine: writes return a receipt, items carry created_at."""

    def call(self, name, arguments):
        if name == "lk_memory_save":
            flat = super().call(name, arguments)
            self.saved[-1]["created_at"] = str(1_700_000_000 + len(self.saved) * 60)
            return {
                "receipt_id": "r1",
                "profile": arguments.get("profile"),
                "results": [{"surface": "memory", "operation": "memory_save", "status": "stored",
                             "details": {"id": flat["id"], "scope": flat["scope"], "kind": flat["kind"]}}],
            }
        if name == "lk_memory_recall":
            # The engine ranks by relevance; with no embeddings every score is 0 and order is arbitrary.
            self.calls.append((name, dict(arguments)))
            active = [item for item in self.saved if item.get("status", "active") == "active"]
            return {"results": [{**item, "score": 0.0} for item in active]}
        if name == "lk_memory_get":
            self.calls.append((name, dict(arguments)))
            item = next((item for item in self.saved if item["id"] == arguments["item_id"]), None)
            return {"id": arguments["item_id"], "found": item is not None, "item": item}
        if name == "lk_memory_forget":
            self.calls.append((name, dict(arguments)))
            item = next((item for item in self.saved if item["id"] == arguments["item_id"]), None)
            deleted = bool(item) and item.get("status", "active") == "active"
            if deleted:
                item["status"] = "archived"
            return {"receipt_id": "r2", "results": [{"details": {"id": arguments["item_id"], "deleted": deleted}}],
                    "deleted": deleted}
        return super().call(name, arguments)


class LookupPlane(ReceiptPlane):
    """ReceiptPlane that can also read one active record directly, like EnginePlane.lookup_memory."""

    def lookup_memory(self, profile, item_id):
        item = next((item for item in self.saved if item["id"] == item_id), None)
        if not item or item.get("status", "active") != "active":
            return None
        metadata = item.get("metadata") or {}
        return {"id": item_id, "content": item["content"], "profile": profile, "kind": item.get("kind") or "",
                "person": metadata.get("person") or metadata.get("agent") or "",
                "layer": metadata.get("layer") or "member"}


class SkippingPlane(ReceiptPlane):
    """A store that answers a save with a receipt but writes nothing, like the old ingest ledger."""

    def call(self, name, arguments):
        if name == "lk_memory_save" and arguments.get("content") == "被跳过的内容":
            self.calls.append((name, dict(arguments)))
            return {"receipt_id": "r9", "results": [{"surface": "memory", "operation": "memory_save",
                                                     "status": "unchanged", "details": {"duplicate_of": "r1"}}]}
        return super().call(name, arguments)


class IdleLLM:
    configured = False

    def complete(self, prompt, *, max_tokens=1500):
        raise AssertionError(prompt)


class ScriptedLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.configured = True

    def complete(self, prompt, *, max_tokens=1500):
        del prompt, max_tokens
        return self.replies.pop(0)


def build(tmp, llm=None, rounds=3, plane=None, *, history_threshold=0):
    plane = plane or FakePlane()
    memory = SharedMemory(plane, "shared")
    settings = Settings(
        data_dir=Path(tmp),
        llm_base_url="http://llm",
        llm_api_key="key",
        llm_model="m",
        accumulate_rounds=rounds,
        history_threshold=history_threshold,  # 单轮脚本覆盖生成流程，频次规则由 test_experience_dedup 单测。
    )
    evolution = EvolutionService(EvolutionStore(Path(tmp)), memory, llm or ScriptedLLM([]), settings)
    return Server(evolution, memory, plane, "shared"), plane


class LinkeeMemTests(unittest.TestCase):
    def test_agents_write_the_same_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                server.call_tool("memory_save", {"content": "周一开会", "kind": "preference"}, caller="WorkBuddy")
                server.call_tool("memory_save", {"content": "发布前先跑迁移", "kind": "decision", "agent": "OpenClaw"})
                saves = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                begins = [arguments for name, arguments in plane.calls if name == "lk_operation_begin"]
                self.assertEqual([item["profile"] for item in begins], ["shared", "shared"])
                self.assertEqual(saves[0]["metadata"]["agent"], "WorkBuddy")
                self.assertEqual(saves[1]["metadata"]["agent"], "OpenClaw")
                self.assertTrue(all(item["profile"] == "shared" for item in saves))
                body = server.call_tool("memory_recall", {"query": "发布"})
                self.assertEqual(body["profile"], "shared")
                self.assertEqual(body["results"][0]["agent"], "WorkBuddy")
                recall_args = [arguments for name, arguments in plane.calls if name == "lk_memory_recall"][-1]
                self.assertNotIn("agent", recall_args)
            finally:
                server.evolution.store.close()

    def test_profile_argument_switches_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                listed = server.tool_definitions()
                names = {tool["name"] for tool in listed}
                self.assertIn("memory_recall", names)
                self.assertIn("evolution_ingest", names)
                self.assertIn("kb_search", names)
                self.assertNotIn("lk_kb_search", names)
                server.call_tool("kb_search", {"operation_id": "op", "profile": "workbuddy-only", "query": "制度"})
                self.assertEqual(plane.calls[-1][0], "lk_kb_search")
                self.assertEqual(plane.calls[-1][1]["profile"], "workbuddy-only")
                server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "kb_search", "arguments": {"operation_id": "op", "query": "制度"}},
                    }
                )
                self.assertEqual(plane.calls[-1][1]["profile"], "shared")
                schema = next(tool for tool in listed if tool["name"] == "memory_save")
                self.assertIn("profile", schema["inputSchema"]["properties"])
            finally:
                server.evolution.close()

    def test_data_tools_preserve_explicit_operations_and_required_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                plane.tool_definitions = lambda: [{
                    "name": "lk_kb_search", "description": "搜索知识库",
                    "inputSchema": {"type": "object", "properties": {
                        "query": {"type": "string"}, "operation_id": {"type": "string"}},
                        "required": ["query", "operation_id"]},
                }]
                tool = next(tool for tool in server.tool_definitions() if tool["name"] == "kb_search")
                self.assertIn("operation_id", tool["inputSchema"]["required"])
                server.call_tool("kb_search", {"query": "制度", "operation_id": "explicit-operation"})
                names = [name for name, _arguments in plane.calls]
                self.assertEqual(names, ["lk_kb_search"])
                self.assertEqual(plane.calls[-1][1]["operation_id"], "explicit-operation")
                self.assertEqual(plane.calls[-1][1]["profile"], "shared")
            finally:
                server.evolution.close()

    def test_evolution_records_agent_but_stores_shared_skill_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = ScriptedLLM(
                [
                    '{"summary":"部署","userGoal":"部署服务","keyContext":"","toolUsage":[]}',
                    '{"decision":"skip","action":"skip","confidence":0.2,"reason":"一次"}',
                ]
            )
            server, plane = build(tmp, llm, rounds=1)
            try:
                result = server.call_tool(
                    "evolution_ingest",
                    {
                        "sessionKey": "s1",
                        "agentId": "WorkBuddy",
                        "messages": [{"role": "user", "content": "帮我部署"}],
                    },
                )
                self.assertFalse(result["triggered"])
                self.assertTrue(result["dreaming"])
                self.assertEqual(plane.records[0]["profile"], "shared")
                self.assertEqual(plane.records[0]["agent"], "WorkBuddy")
                created = server.call_tool("shortcut_create", {"description": "今天天气怎么样"})
                self.assertTrue(created["created"])
                listed = server.call_tool("shortcut_list", {})
                self.assertEqual(listed["total"], 1)
            finally:
                server.evolution.store.close()

    def test_agent_model_completes_skill_without_extra_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, IdleLLM(), rounds=1)
            try:
                body = server.call_tool(
                    "evolution_run",
                    {
                        "sessionKey": "s1",
                        "messages": [{"role": "user", "content": "帮我部署服务"}],
                    },
                )
                self.assertTrue(body["needsModel"])
                self.assertEqual(body["step"], "summary")
                decided = server.call_tool(
                    "evolution_continue",
                    {
                        "sessionKey": "s1",
                        "output": '{"summary":"部署服务","userGoal":"部署服务","keyContext":"","toolUsage":[]}',
                    },
                )
                self.assertEqual(decided["step"], "decision")
                drafted = server.call_tool(
                    "evolution_continue",
                    {
                        "sessionKey": "s1",
                        "output": '{"decision":"skill","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}',
                    },
                )
                self.assertEqual(drafted["step"], "experience")
                outcome = server.call_tool(
                    "evolution_continue",
                    {
                        "sessionKey": "s1",
                        "output": '{"name":"deploy-service","description":"部署","shortcut":"部署服务","skillMd":"---\\nname: deploy-service\\n---\\n# 部署\\n先检查环境","scripts":[],"references":[]}',
                    },
                )
                self.assertEqual(outcome["outcome"], "experience")
                self.assertEqual(outcome["status"], "pending")
                self.assertEqual(outcome["name"], "deploy-service")
                self.assertIn("先检查环境", outcome["skillMd"])
                saved_memory = [
                    arguments
                    for name, arguments in plane.calls
                    if name == "lk_memory_save" and arguments.get("kind") == "experience"
                ]
                self.assertEqual(len(saved_memory), 1)
                self.assertIn("先检查环境", saved_memory[0]["content"])
                self.assertEqual(saved_memory[0]["metadata"]["status"], "pending")
            finally:
                server.evolution.store.close()

    def test_configured_model_dreams_after_the_idle_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = ScriptedLLM(
                [
                    '{"summary":"部署","userGoal":"部署服务","keyContext":"","toolUsage":[]}',
                    '{"decision":"skill","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}',
                    '{"name":"deploy-service","description":"部署","shortcut":"部署服务","skillMd":"---\\nname: deploy-service\\n---\\n# 部署\\n先检查环境","scripts":[],"references":[]}',
                ]
            )
            server, plane = build(tmp, llm, rounds=1)
            try:
                server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "dream_configure",
                            "arguments": {"idleSeconds": 0, "accumulateRounds": 1, "intervalSeconds": 5},
                        },
                    }
                )
                queued = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "evolution_ingest",
                            "arguments": {
                                "sessionKey": "s1",
                                "messages": [{"role": "user", "content": "帮我部署服务"}],
                            },
                        },
                    }
                )
                self.assertTrue(queued["result"]["structuredContent"]["dreaming"])
                dreamed = server.evolution.dream_once()
                self.assertTrue(dreamed["ran"])
                self.assertEqual(dreamed["sessions"][0]["outcome"]["outcome"], "experience")
                saved = [
                    arguments
                    for name, arguments in plane.calls
                    if name == "lk_memory_save" and arguments.get("kind") == "experience"
                ]
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0]["metadata"]["status"], "pending")
                status = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "dream_status", "arguments": {}},
                    }
                )
                dream = status["result"]["structuredContent"]
                self.assertEqual(dream["idleSeconds"], 0)
                self.assertEqual(dream["pendingSessions"], 0)
                self.assertIsNotNone(dream["lastRunAt"])
            finally:
                server.evolution.store.close()

    def test_immediate_run_does_not_write_while_background_holds_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = ScriptedLLM(
                [
                    '{"summary":"部署","userGoal":"部署服务","keyContext":"","toolUsage":[]}',
                    '{"decision":"skill","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}',
                    '{"name":"deploy-service","description":"部署","shortcut":"部署服务","skillMd":"---\\nname: deploy-service\\n---\\n# 部署\\n先检查环境","scripts":[],"references":[]}',
                ]
            )
            server, plane = build(tmp, llm, rounds=1)
            try:
                server.evolution.store.append_dream_session(
                    session_key="s1",
                    agent_id="shared",
                    messages=[{"role": "user", "content": "帮我部署服务"}],
                )
                claimed = server.evolution.store.claim_due_sessions(now=10**15, idle_ms=0, rounds=1, chars=1)
                self.assertEqual(len(claimed), 1)
                immediate = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "evolution_run",
                            "arguments": {
                                "sessionKey": "s1",
                                "messages": [{"role": "user", "content": "帮我部署服务"}],
                            },
                        },
                    }
                )
                body = immediate["result"]["structuredContent"]
                self.assertFalse(body["triggered"])
                self.assertTrue(body["dreaming"])
                self.assertEqual(len(llm.replies), 3)
                outcome = server.evolution.execute(
                    session_key="s1",
                    agent_id="shared",
                    messages=claimed[0]["messages"],
                )
                self.assertEqual(outcome["outcome"], "experience")
                saved = [
                    arguments
                    for name, arguments in plane.calls
                    if name == "lk_memory_save" and arguments.get("kind") == "experience"
                ]
                self.assertEqual(len(saved), 1)
            finally:
                server.evolution.close()

    def test_immediate_run_removes_the_queue_before_background_can_claim_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = ScriptedLLM(
                [
                    '{"summary":"部署","userGoal":"部署服务","keyContext":"","toolUsage":[]}',
                    '{"decision":"skip","action":"skip","confidence":0.2,"reason":"一次"}',
                ]
            )
            server, _plane = build(tmp, llm, rounds=1)
            try:
                server.evolution.store.append_dream_session(
                    session_key="s1",
                    agent_id="shared",
                    messages=[{"role": "user", "content": "帮我部署服务"}],
                )
                result = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "evolution_run",
                            "arguments": {
                                "sessionKey": "s1",
                                "messages": [{"role": "user", "content": "帮我部署服务"}],
                            },
                        },
                    }
                )
                self.assertTrue(result["result"]["structuredContent"]["triggered"])
                claimed = server.evolution.store.claim_due_sessions(now=10**15, idle_ms=0, rounds=1, chars=1)
                self.assertEqual(claimed, [])
            finally:
                server.evolution.close()

    def test_configured_model_turns_new_material_into_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = ScriptedLLM(['{"items":[{"content":"发布前先跑迁移","kind":"decision","quote":"发布前必须先跑数据库迁移，验证成功后由值班人员通知上线。"}]}'])
            server, plane = build(tmp, llm, rounds=3)
            try:
                queued = server.evolution.note_material(source="kb_add_text", content="发布前必须先跑数据库迁移，验证成功后由值班人员通知上线。")
                self.assertTrue(queued)
                dreamed = server.evolution.dream_once()
                self.assertEqual(dreamed["materials"][0]["saved"], 1)
                saved = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual(saved[0]["kind"], "decision")
                self.assertIn("发布前先跑迁移", saved[0]["content"])
            finally:
                server.evolution.store.close()

    def test_people_rollup_into_team_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            try:
                for person, content in (("张三", "发布前先跑迁移"), ("李四", "发布窗口定在周二")):
                    server.call_tool("memory_save", {"content": content, "person": person, "kind": "decision", "layer": "team"})
                body = server.call_tool("memory_rollup", {"query": "发布"})
                self.assertTrue(body["needsModel"])
                self.assertEqual(body["people"], ["张三", "李四"])
                self.assertIn("发布前先跑迁移", body["prompt"])
                committed = server.call_tool(
                    "memory_rollup_commit",
                    {
                        "rollupId": body["rollupId"],
                        "output": '{"items":[{"content":"发布前先跑迁移，窗口定在周二","kind":"decision","sources":["c1","c2"],"people":["张三","李四"]}]}',
                    },
                )
                self.assertEqual(committed["count"], 1)
                team = server.call_tool("memory_recall", {"query": "发布", "layer": "team"})
                results = team["results"]
                self.assertEqual(len(results), 3)
                self.assertEqual(results[0]["layer"], "team")
                self.assertEqual(results[0]["content"], "发布前先跑迁移，窗口定在周二")
                members = [item for item in plane.saved if (item["metadata"] or {}).get("layer") == "member"]
                self.assertEqual(len(members), 0)
            finally:
                server.evolution.store.close()

    def test_named_library_keeps_its_own_shortcuts(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, _plane = build(tmp)
            try:
                created = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "shortcut_create",
                            "arguments": {"description": "先看日志", "profile": "alpha"},
                        },
                    }
                )
                self.assertEqual(created["result"]["structuredContent"]["description"], "先看日志")
                own = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "shortcut_list", "arguments": {"profile": "alpha"}},
                    }
                )
                shared = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "shortcut_list", "arguments": {}},
                    }
                )
                self.assertEqual(own["result"]["structuredContent"]["total"], 1)
                self.assertEqual(shared["result"]["structuredContent"]["total"], 0)
                self.assertTrue((Path(tmp) / "alpha" / "evolution.sqlite").exists())
                rejected = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "shortcut_list", "arguments": {"profile": "../outside"}},
                    }
                )
                self.assertTrue(rejected["result"]["isError"])
            finally:
                server.evolution.close()

    def test_save_returns_id_from_engine_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, _plane = build(tmp, plane=ReceiptPlane())
            try:
                saved = server.call_tool("memory_save", {"content": "发布前先跑迁移", "kind": "decision"})
                self.assertEqual(saved["id"], "mem-1")
                forgot = server.call_tool("memory_forget", {"id": saved["id"]})
                self.assertTrue(forgot["deleted"])
            finally:
                server.evolution.store.close()

    def test_recall_shows_time_and_puts_newer_memory_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, _plane = build(tmp, plane=ReceiptPlane())
            try:
                server.call_tool("memory_save", {"content": "喜欢 A", "kind": "preference", "person": "张三"})
                server.call_tool("memory_save", {"content": "不喜欢 A", "kind": "preference", "person": "张三"})
                results = server.call_tool("memory_recall", {"query": "A"})["results"]
                self.assertEqual([item["content"] for item in results], ["不喜欢 A", "喜欢 A"])
                self.assertEqual(results[0]["createdAt"], "2023-11-14T22:15:20+00:00")
                self.assertGreater(results[0]["createdAt"], results[1]["createdAt"])
            finally:
                server.evolution.store.close()

    def test_supersedes_replaces_the_old_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            try:
                old = server.call_tool("memory_save", {"content": "喜欢 A", "kind": "preference", "person": "张三"})
                new = server.call_tool(
                    "memory_save",
                    {"content": "不喜欢 A，改用 B", "kind": "preference", "person": "张三", "supersedes": old["id"]},
                )
                self.assertEqual(new["superseded"], old["id"])
                recalled = server.call_tool("memory_recall", {"query": "A"})["results"]
                self.assertEqual([item["content"] for item in recalled], ["不喜欢 A，改用 B"])
                archived = server.call_tool("memory_get", {"id": old["id"]})["item"]
                self.assertEqual(archived["status"], "archived")
                current = server.call_tool("memory_get", {"id": new["id"]})["item"]
                self.assertEqual(current["supersedes"], old["id"])
                # Check, write and archive happen inside one write operation.
                begins = [args for name, args in plane.calls if name == "lk_operation_begin"]
                write_ops = [args for args in begins if args["mode"] == "write"]
                self.assertEqual(len(write_ops), 2)
            finally:
                server.evolution.store.close()

    def test_supersedes_refuses_other_people_and_unknown_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            try:
                old = server.call_tool("memory_save", {"content": "发布窗口定在周二", "kind": "decision", "person": "张三"})
                with self.assertRaisesRegex(ValueError, "同一个人"):
                    server.call_tool(
                        "memory_save",
                        {"content": "发布窗口改到周四", "kind": "decision", "person": "李四", "supersedes": old["id"]},
                    )
                with self.assertRaisesRegex(ValueError, "跨个人记忆和团队记忆"):
                    server.call_tool(
                        "memory_save",
                        {"content": "团队窗口周四", "person": "张三", "layer": "team", "supersedes": old["id"]},
                    )
                with self.assertRaisesRegex(ValueError, "不存在"):
                    server.call_tool("memory_save", {"content": "随便", "person": "张三", "supersedes": "no-such-id"})
                # A refused replacement writes nothing and leaves the old memory active.
                self.assertEqual(len(plane.saved), 1)
                self.assertEqual(plane.saved[0].get("status", "active"), "active")
                server.call_tool("memory_forget", {"id": old["id"]})
                with self.assertRaisesRegex(ValueError, "已被替换或删除"):
                    server.call_tool("memory_save", {"content": "周五", "person": "张三", "supersedes": old["id"]})
            finally:
                server.evolution.store.close()

    def test_exact_duplicate_returns_existing_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            try:
                first = server.call_tool("memory_save", {"content": "发布前先跑迁移。", "kind": "decision", "person": "张三"})
                again = server.call_tool("memory_save", {"content": "  发布前先跑迁移 ", "kind": "decision", "person": "张三"})
                self.assertEqual(again["id"], first["id"])
                self.assertTrue(again["deduplicated"])
                self.assertNotIn("deduplicated", first)
                self.assertEqual(len(plane.saved), 1)
                # The lookup is an exact match in the store, filtered to the same person and layer.
                lookup = next(args for name, args in plane.calls if name == "lk_memory_recall")
                self.assertTrue(lookup["exact"])
                self.assertEqual((lookup["person"], lookup["layer"]), ("张三", "member"))
                # Same words from another person, another kind or the team layer are kept.
                server.call_tool("memory_save", {"content": "发布前先跑迁移", "kind": "decision", "person": "李四"})
                server.call_tool("memory_save", {"content": "发布前先跑迁移", "kind": "workflow", "person": "张三"})
                server.call_tool("memory_save", {"content": "发布前先跑迁移", "kind": "decision", "person": "张三", "layer": "team"})
                self.assertEqual(len(plane.saved), 4)
                # Similar but different content is not merged.
                server.call_tool("memory_save", {"content": "发布前先跑数据库迁移", "kind": "decision", "person": "张三"})
                self.assertEqual(len(plane.saved), 5)
            finally:
                server.evolution.store.close()

    def test_duplicate_of_another_record_still_retires_the_superseded_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            try:
                kept = server.call_tool("memory_save", {"content": "用 B 方案", "kind": "preference", "person": "张三"})
                old = server.call_tool("memory_save", {"content": "用 A 方案", "kind": "preference", "person": "张三"})
                result = server.call_tool(
                    "memory_save", {"content": "用 B 方案", "kind": "preference", "person": "张三", "supersedes": old["id"]},
                )
                self.assertEqual(result["id"], kept["id"])
                self.assertTrue(result["deduplicated"])
                self.assertEqual(server.call_tool("memory_get", {"id": old["id"]})["item"]["status"], "archived")
                self.assertEqual(len(plane.saved), 2)
            finally:
                server.evolution.store.close()

    def test_dedup_can_be_switched_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            previous = os.environ.get("LINKEE_MEMORY_DEDUP")
            os.environ["LINKEE_MEMORY_DEDUP"] = "0"
            try:
                server.call_tool("memory_save", {"content": "周一开会", "person": "张三"})
                server.call_tool("memory_save", {"content": "周一开会", "person": "张三"})
                self.assertEqual(len(plane.saved), 2)
                self.assertFalse(any(name == "lk_memory_recall" for name, _ in plane.calls))
            finally:
                if previous is None:
                    os.environ.pop("LINKEE_MEMORY_DEDUP", None)
                else:
                    os.environ["LINKEE_MEMORY_DEDUP"] = previous
                server.evolution.store.close()

    def test_save_fails_loudly_when_the_store_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=SkippingPlane())
            try:
                with self.assertRaisesRegex(RuntimeError, "没有写入"):
                    server.call_tool("memory_save", {"content": "被跳过的内容", "person": "张三"})
            finally:
                server.evolution.store.close()

    def test_supersedes_keeps_the_old_record_when_the_new_one_is_not_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=SkippingPlane())
            try:
                old = server.call_tool("memory_save", {"content": "用 A 方案", "kind": "preference", "person": "张三"})
                with self.assertRaises(RuntimeError):
                    server.call_tool("memory_save", {"content": "被跳过的内容", "kind": "preference",
                                                     "person": "张三", "supersedes": old["id"]})
                self.assertEqual(server.call_tool("memory_get", {"id": old["id"]})["item"]["status"], "active")
            finally:
                server.evolution.store.close()

    def _commit_update(self, server, target):
        draft = {"name": "deploy", "description": "部署步骤", "skillMd": "---\nname: deploy\n---\n先迁移再发布"}
        return server.evolution._commit_experience(
            draft, session_key="s1", agent_id="WorkBuddy",
            payload={"action": "update", "targetId": target, "confidence": 0.9},
        )

    def test_experience_update_never_retires_a_non_experience(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=LookupPlane())
            try:
                fact = server.call_tool("memory_save", {"content": "张三喜欢 A 方案", "kind": "preference",
                                                        "person": "WorkBuddy"})
                outcome = self._commit_update(server, fact["id"])
                self.assertEqual(outcome["action"], "create")
                self.assertEqual(server.call_tool("memory_get", {"id": fact["id"]})["item"]["status"], "active")
                self.assertFalse(any(name == "lk_memory_forget" for name, _ in plane.calls))
            finally:
                server.evolution.store.close()

    def test_experience_update_supersedes_the_same_persons_experience(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=LookupPlane())
            try:
                first = self._commit_update(server, "")
                second = self._commit_update(server, first["id"])
                self.assertEqual(second["action"], "update")
                old = server.call_tool("memory_get", {"id": first["id"]})["item"]
                self.assertEqual(old["status"], "archived")
                self.assertEqual(server.call_tool("memory_get", {"id": second["id"]})["item"]["supersedes"], first["id"])
            finally:
                server.evolution.store.close()

    def test_experience_update_leaves_another_persons_experience_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=LookupPlane())
            try:
                theirs = server.call_tool("memory_save", {"content": "李四的部署经验", "kind": "experience",
                                                          "person": "李四"})
                outcome = self._commit_update(server, theirs["id"])
                self.assertEqual(outcome["action"], "create")
                self.assertNotEqual(outcome["id"], theirs["id"])
                self.assertEqual(server.call_tool("memory_get", {"id": theirs["id"]})["item"]["status"], "active")
            finally:
                server.evolution.store.close()

    def test_rollup_commit_does_not_duplicate_team_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, plane=ReceiptPlane())
            try:
                server.call_tool("memory_save", {"content": "发布窗口定在周二", "person": "张三", "layer": "team"})
                first = server.call_tool("memory_rollup", {"query": "发布"})
                output = '{"items":[{"content":"发布前先跑迁移，窗口定在周二","kind":"decision","sources":["c1"],"people":["张三"]}]}'
                server.call_tool("memory_rollup_commit", {"output": output, "rollupId": first["rollupId"]})
                again = server.call_tool("memory_rollup", {"query": "发布"})
                second = server.call_tool("memory_rollup_commit", {"output": output, "rollupId": again["rollupId"]})
                self.assertTrue(second["results"][0]["deduplicated"])
                self.assertEqual(len([item for item in plane.saved if item["metadata"].get("person") == "team"]), 1)
            finally:
                server.evolution.store.close()

    def test_recall_keeps_relevance_ahead_of_time(self):
        hits = [
            {"score": 0.2, "createdAt": "2026-01-02T00:00:00+00:00", "content": "newer, less relevant"},
            {"score": 0.9, "createdAt": "2026-01-01T00:00:00+00:00", "content": "older, more relevant"},
            {"score": 0.0, "createdAt": "", "content": "no time"},
        ]
        from linkeemem.memory_port import _newest_first
        self.assertEqual([hit["content"] for hit in _newest_first(hits)],
                         ["older, more relevant", "newer, less relevant", "no time"])


if __name__ == "__main__":
    unittest.main()
