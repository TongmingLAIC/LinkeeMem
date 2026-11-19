"""Shared memory across agent names, without a live storage process."""
from __future__ import annotations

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

    def tool_definitions(self):
        return [{"name": "lk_kb_search", "description": "搜索知识库", "inputSchema": {"type": "object"}}]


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


def build(tmp, llm=None, rounds=3):
    plane = FakePlane()
    memory = SharedMemory(plane, "shared")
    settings = Settings(
        data_dir=Path(tmp),
        llm_base_url="http://llm",
        llm_api_key="key",
        llm_model="m",
        accumulate_rounds=rounds,
    )
    evolution = EvolutionService(EvolutionStore(Path(tmp)), memory, llm or ScriptedLLM([]), settings)
    return Server(evolution, memory, plane, "shared"), plane


class LinKeeMemTests(unittest.TestCase):
    def test_agents_write_the_same_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp)
            try:
                server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"clientInfo": {"name": "WorkBuddy"}},
                    }
                )
                server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "memory_save", "arguments": {"content": "周一开会", "kind": "preference"}},
                    }
                )
                server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_save",
                            "arguments": {"content": "发布前先跑迁移", "kind": "decision", "agent": "OpenClaw"},
                        },
                    }
                )
                saves = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                begins = [arguments for name, arguments in plane.calls if name == "lk_operation_begin"]
                self.assertEqual([item["profile"] for item in begins], ["shared", "shared"])
                self.assertEqual(saves[0]["metadata"]["agent"], "WorkBuddy")
                self.assertEqual(saves[1]["metadata"]["agent"], "OpenClaw")
                self.assertTrue(all(item["profile"] == "shared" for item in saves))
                recalled = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "memory_recall", "arguments": {"query": "发布"}},
                    }
                )
                body = recalled["result"]["structuredContent"]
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
                listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
                names = {tool["name"] for tool in listed["result"]["tools"]}
                self.assertIn("memory_recall", names)
                self.assertIn("evolution_ingest", names)
                self.assertIn("kb_search", names)
                self.assertNotIn("lk_kb_search", names)
                server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "kb_search",
                            "arguments": {"operation_id": "op", "profile": "workbuddy-only", "query": "制度"},
                        },
                    }
                )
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
                schema = next(tool for tool in listed["result"]["tools"] if tool["name"] == "memory_save")
                self.assertIn("profile", schema["inputSchema"]["properties"])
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
                result = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "evolution_ingest",
                            "arguments": {
                                "sessionKey": "s1",
                                "agentId": "WorkBuddy",
                                "messages": [{"role": "user", "content": "帮我部署"}],
                            },
                        },
                    }
                )
                body = result["result"]["structuredContent"]
                self.assertFalse(body["triggered"])
                self.assertTrue(body["dreaming"])
                saved = [arguments for name, arguments in plane.calls if name == "lk_memory_save"]
                self.assertEqual(saved[0]["profile"], "shared")
                self.assertEqual(saved[0]["metadata"]["agent"], "WorkBuddy")
                created = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "shortcut_create",
                            "arguments": {"description": "今天天气怎么样"},
                        },
                    }
                )
                self.assertTrue(created["result"]["structuredContent"]["created"])
                listed = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "shortcut_list", "arguments": {}},
                    }
                )
                self.assertEqual(listed["result"]["structuredContent"]["total"], 1)
            finally:
                server.evolution.store.close()

    def test_agent_model_completes_skill_without_extra_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, plane = build(tmp, IdleLLM(), rounds=1)
            try:
                started = server.handle(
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
                body = started["result"]["structuredContent"]
                self.assertTrue(body["needsModel"])
                self.assertEqual(body["step"], "summary")
                decided = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "evolution_continue",
                            "arguments": {
                                "sessionKey": "s1",
                                "output": '{"summary":"部署服务","userGoal":"部署服务","keyContext":"","toolUsage":[]}',
                            },
                        },
                    }
                )
                self.assertEqual(decided["result"]["structuredContent"]["step"], "decision")
                drafted = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "evolution_continue",
                            "arguments": {
                                "sessionKey": "s1",
                                "output": '{"decision":"skill","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}',
                            },
                        },
                    }
                )
                self.assertEqual(drafted["result"]["structuredContent"]["step"], "experience")
                saved = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "evolution_continue",
                            "arguments": {
                                "sessionKey": "s1",
                                "output": '{"name":"deploy-service","description":"部署","shortcut":"部署服务","skillMd":"# 部署\\n先检查环境","scripts":[],"references":[]}',
                            },
                        },
                    }
                )
                outcome = saved["result"]["structuredContent"]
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
                    '{"name":"deploy-service","description":"部署","shortcut":"部署服务","skillMd":"# 部署\\n先检查环境","scripts":[],"references":[]}',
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
                    '{"name":"deploy-service","description":"部署","shortcut":"部署服务","skillMd":"# 部署\\n先检查环境","scripts":[],"references":[]}',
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
            llm = ScriptedLLM(['{"items":[{"content":"发布前先跑迁移","kind":"decision"}]}'])
            server, plane = build(tmp, llm, rounds=3)
            try:
                queued = server.evolution.note_material(source="kb_add_text", content="发布前必须先跑迁移")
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
            server, plane = build(tmp)
            try:
                for person, content in (("张三", "发布前先跑迁移"), ("李四", "发布窗口定在周二")):
                    server.handle(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {
                                "name": "memory_save",
                                "arguments": {"content": content, "person": person, "kind": "decision"},
                            },
                        }
                    )
                rolled = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "memory_rollup", "arguments": {"query": "发布"}},
                    }
                )
                body = rolled["result"]["structuredContent"]
                self.assertTrue(body["needsModel"])
                self.assertEqual(body["people"], ["张三", "李四"])
                self.assertIn("发布前先跑迁移", body["prompt"])
                committed = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_rollup_commit",
                            "arguments": {
                                "output": '{"items":[{"content":"发布前先跑迁移，窗口定在周二","kind":"decision","people":["张三","李四"]}]}',
                            },
                        },
                    }
                )
                self.assertEqual(committed["result"]["structuredContent"]["count"], 1)
                team = server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "memory_recall", "arguments": {"query": "发布", "layer": "team"}},
                    }
                )
                results = team["result"]["structuredContent"]["results"]
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["layer"], "team")
                self.assertEqual(results[0]["content"], "发布前先跑迁移，窗口定在周二")
                members = [item for item in plane.saved if (item["metadata"] or {}).get("layer") == "member"]
                self.assertEqual(len(members), 2)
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


if __name__ == "__main__":
    unittest.main()
