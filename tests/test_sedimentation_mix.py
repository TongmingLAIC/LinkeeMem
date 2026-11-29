"""The two ways experience gets settled, used together: by the server's model in the background, or by the
agent's own model through evolution_continue. Also several members settling at once.

Found by running Claude Code and DSH against one library with a model switched on, off and mixed:
ingest promised a settling that never came while the background was off; evolution_run during a
background pass dropped the new turns; the same turns handed in twice were stored twice; a stale
prompt outlived the switch to a model; two members sharing one session key could read each other's
prompt and got their queued conversations merged; evolution_status showed the server's directories;
and two first calls on a new library raced on the journal-mode switch.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_auth import RecordingLLM  # noqa: E402
from test_linkeemem import IdleLLM, ReceiptPlane, build  # noqa: E402
from test_model_failures import DRAFT, DECISION, SUMMARY, FlakyLLM  # noqa: E402

from linkeemem.auth import ROLE_SCOPES, AccessGate, AccessStore, AuthContext, current_access, current_auth  # noqa: E402
from linkeemem.server import current_remote  # noqa: E402

FAR_AHEAD_MS = 10 ** 12  # an idle time and thresholds nothing reaches: only a run_now session is due


def now_ms() -> int:
    return int(time.time() * 1000) + 1


def turns(*texts: str) -> list[dict]:
    return [{"role": "user", "content": text} for text in texts]


class AgentTurns:
    """The replies an agent's model gives on the three continuation steps."""

    summary = '{"summary":"部署服务","userGoal":"部署服务","keyContext":"","toolUsage":[]}'
    decision = '{"decision":"experience","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}'
    draft = DRAFT


class BackgroundMixedTests(unittest.TestCase):
    """A server with a model: the background settles, the agent sometimes asks for evolution_run."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.llm = FlakyLLM([])
        self.server, self.plane = build(self._tmp.name, self.llm, rounds=1)
        self.server.call_tool("dream_configure", {"idleSeconds": 0, "accumulateRounds": 3, "intervalSeconds": 5})

    def tearDown(self):
        self.server.evolution.close()
        self._tmp.cleanup()

    def stored_turns(self) -> list[dict]:
        return [arguments for name, arguments in self.plane.calls if name == "lk_memory_save" and arguments.get("kind") == "summary"]

    def experiences(self) -> list[dict]:
        return [arguments["metadata"] for name, arguments in self.plane.calls if name == "lk_memory_save" and arguments.get("kind") == "experience"]

    def test_ingest_does_not_promise_a_settling_while_the_background_is_off(self):
        self.server.call_tool("dream_configure", {"enabled": False})
        queued = self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
        self.assertFalse(queued["dreaming"])
        self.assertIn("后台沉淀已关闭", queued["reason"])
        self.assertEqual(queued["persisted"], 1)
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 0)
        self.llm.script = [SUMMARY, DECISION, DRAFT]
        immediate = self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
        self.assertEqual(immediate["outcome"]["outcome"], "experience")
        self.server.call_tool("dream_configure", {"enabled": True})
        again = self.server.call_tool("evolution_ingest", {"sessionKey": "s2", "messages": turns("再部署一台")})
        self.assertTrue(again["dreaming"])
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 1)

    def test_ingest_says_what_is_missing_while_it_waits_for_more_rounds(self):
        # Both real agents handed a finished task to evolution_ingest in one call and then waited.
        waiting = self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
        self.assertTrue(waiting["dreaming"])
        self.assertEqual(waiting["rounds"], 1)
        self.assertIn("攒满 3 轮", waiting["note"])
        self.assertIn("现在 1 轮", waiting["note"])
        self.assertIn("evolution_run", waiting["note"])
        self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("再部署一台")})
        ready = self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("再部署第二台")})
        self.assertEqual(ready["rounds"], 3)
        self.assertNotIn("note", ready)

    def test_run_during_a_background_pass_keeps_the_new_turns_for_right_after(self):
        for index in (1, 2, 3):
            self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns(f"第{index}轮")})
        store = self.server.evolution.store
        claimed = store.claim_due_sessions(now=now_ms(), idle_ms=0, rounds=3, chars=1)
        self.assertEqual(len(claimed), 1)
        # The same turns again: nothing to add, and still no second generation.
        same = self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("第3轮")})
        self.assertTrue(same["dreaming"])
        self.assertEqual(same["reason"], "这段对话正在后台沉淀")
        more = self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("第4轮，任务收尾")})
        self.assertTrue(more["dreaming"])
        self.assertIn("已排队", more["reason"])
        row = store._db.execute("SELECT rounds, run_now FROM dream_sessions WHERE session_key = 's1'").fetchone()
        self.assertEqual(tuple(row), (1, 1))
        # The pass that was running ends. The turns asked for with evolution_run do not wait for
        # three more rounds or for the idle time.
        store.finish_dream_session("s1", claimed[0]["updated_at"])
        following = store.claim_due_sessions(now=now_ms(), idle_ms=FAR_AHEAD_MS, rounds=100, chars=FAR_AHEAD_MS)
        self.assertEqual([message["content"] for message in following[0]["messages"]], ["第4轮，任务收尾"])
        self.assertEqual(len(self.stored_turns()), 4)

    def test_run_settles_the_turns_ingest_queued_together_with_the_new_ones(self):
        self.llm = RecordingLLM([SUMMARY, DECISION, DRAFT])
        self.server.evolution.llm = self.llm
        for index in (1, 2):
            self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns(f"第{index}轮：先看日志")})
        result = self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("第3轮：改配置后重跑")})
        self.assertEqual(result["outcome"]["outcome"], "experience")
        for text in ("第1轮：先看日志", "第2轮：先看日志", "第3轮：改配置后重跑"):
            self.assertIn(text, self.llm.prompts[0])
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 0)

    def test_turns_ingested_during_a_pass_still_wait_for_the_round_threshold(self):
        self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("第1轮")})
        store = self.server.evolution.store
        claimed = store.claim_due_sessions(now=now_ms(), idle_ms=0, rounds=1, chars=1)
        self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("第2轮")})
        store.finish_dream_session("s1", claimed[0]["updated_at"])
        # One more round is not three: it waits, as any ingested turn does.
        self.assertEqual(store.claim_due_sessions(now=now_ms(), idle_ms=0, rounds=3, chars=FAR_AHEAD_MS), [])
        self.assertEqual(len(store.claim_due_sessions(now=now_ms(), idle_ms=0, rounds=1, chars=FAR_AHEAD_MS)), 1)

    def test_turns_handed_in_twice_are_stored_once(self):
        self.llm.script = [SUMMARY, DECISION, DRAFT]
        for index in (1, 2, 3):
            self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns(f"第{index}轮")})
        settled = self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("第1轮", "第2轮", "第3轮")})
        self.assertEqual(settled["outcome"]["outcome"], "experience")
        self.assertEqual(sorted(item["content"] for item in self.stored_turns()), ["第1轮", "第2轮", "第3轮"])

    def test_a_prompt_left_for_the_agent_is_dropped_once_the_model_settles_that_key(self):
        store = self.server.evolution.store
        store.save_pending(session_key="s1", agent_id="shared", step="summary", prompt="旧对话的提示词", payload={"messages": []})
        self.llm.script = [SUMMARY, DECISION, DRAFT]
        self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("新对话")})
        self.assertIsNone(store.load_pending("s1"))

    def test_the_background_drops_it_too(self):
        store = self.server.evolution.store
        self.server.call_tool("dream_configure", {"accumulateRounds": 1})
        self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
        store.save_pending(session_key="s1", agent_id="shared", step="decision", prompt="旧对话的提示词", payload={"messages": []})
        self.llm.script = [SUMMARY, DECISION, DRAFT]
        self.assertEqual(self.server.evolution.dream_once()["sessions"][0]["outcome"]["outcome"], "experience")
        self.assertIsNone(store.load_pending("s1"))

    def test_a_run_now_request_survives_a_failed_pass(self):
        store = self.server.evolution.store
        store.append_dream_session(session_key="s1", agent_id="shared", messages=turns("第1轮"), run_now=True)
        first = store.claim_due_sessions(now=now_ms(), idle_ms=FAR_AHEAD_MS, rounds=100, chars=FAR_AHEAD_MS)
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0]["run_now"])
        self.assertTrue(store.retry_dream_session("s1"))
        again = store.claim_due_sessions(now=now_ms(), idle_ms=FAR_AHEAD_MS, rounds=100, chars=FAR_AHEAD_MS)
        self.assertEqual([message["content"] for message in again[0]["messages"]], ["第1轮"])

class AgentModeTests(unittest.TestCase):
    """No model on the server: the agent's own model answers, step by step."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.server, self.plane = build(self._tmp.name, IdleLLM(), rounds=3, plane=ReceiptPlane())

    def tearDown(self):
        self.server.evolution.close()
        self._tmp.cleanup()

    def continue_(self, key, output, **extra):
        return self.server.call_tool("evolution_continue", {"sessionKey": key, "output": output, **extra})

    def test_ingest_says_what_is_missing_while_it_waits_for_more_rounds(self):
        waiting = self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
        self.assertFalse(waiting["triggered"])
        self.assertIn("攒满 3 轮", waiting["note"])
        self.assertIn("evolution_run", waiting["note"])

    def test_preferences_from_the_summary_are_saved_the_way_the_background_saves_them(self):
        summary = '{"summary":"部署服务","userGoal":"部署服务","preferences":["回答尽量简短"]}'
        first = self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("帮我部署服务，回答尽量简短")})
        self.assertEqual(first["step"], "summary")
        decision = self.continue_("s1", summary)
        self.assertTrue(decision["needsModel"])
        self.assertEqual(decision["preferences"], 1)
        experience = self.continue_("s1", AgentTurns.decision)
        final = self.continue_("s1", AgentTurns.draft)
        self.assertEqual(final["outcome"], "experience")
        self.assertEqual(final["preferences"], 1)
        saved = [item for item in self.plane.saved if item["kind"] == "preference"]
        self.assertEqual([(item["content"], item["metadata"]["person"]) for item in saved], [("回答尽量简短", "agent")])

    def test_the_turns_handed_in_twice_are_stored_once(self):
        rounds = [turns("第1轮"), turns("第2轮"), turns("第3轮")]
        for turn in rounds[:2]:
            self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turn})
        self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": rounds[2]})
        self.continue_("s1", AgentTurns.summary)
        self.continue_("s1", AgentTurns.decision)
        final = self.continue_("s1", AgentTurns.draft)
        self.assertEqual(final["outcome"], "experience")
        # The same conversation all over again under another key: the turns belong to that other session.
        self.server.call_tool("evolution_run", {"sessionKey": "s2", "messages": rounds[0]})
        stored = [item for item in self.plane.saved if item["kind"] == "summary"]
        self.assertEqual(sorted(item["content"] for item in stored), ["第1轮", "第1轮", "第2轮", "第3轮"])
        self.assertEqual(sorted(item["metadata"]["sessionKey"] for item in stored), ["s1", "s1", "s1", "s2"])

    def test_continuation_writes_under_the_name_the_conversation_was_submitted_with(self):
        self.server.call_tool("evolution_run", {"sessionKey": "s1", "agentId": "dsh", "messages": turns("帮我部署服务")})
        self.continue_("s1", AgentTurns.summary)
        self.continue_("s1", AgentTurns.decision)
        self.continue_("s1", AgentTurns.draft)
        stored = {item["kind"]: item["metadata"]["person"] for item in self.plane.saved}
        self.assertEqual((stored["summary"], stored["experience"]), ("dsh", "dsh"))

class _LockedConnection:
    def __init__(self, failures: int, message: str = "database is locked"):
        self.failures = failures
        self.message = message
        self.statements: list[str] = []

    def execute(self, statement: str):
        self.statements.append(statement)
        if statement.startswith("PRAGMA journal_mode") and self.failures:
            self.failures -= 1
            raise sqlite3.OperationalError(self.message)


class NewLibraryTests(unittest.TestCase):
    def test_opening_waits_for_the_journal_mode_switch_while_another_connection_sets_the_library_up(self):
        from linkeemem.engine.capabilities.memory.providers import sqlite_store

        store = object.__new__(sqlite_store.SQLiteMemoryStore)
        store._path = Path("unused.db")
        connection = _LockedConnection(failures=2)
        with mock.patch.object(sqlite_store.sqlite3, "connect", return_value=connection), mock.patch.object(sqlite_store.time, "sleep") as sleep:
            self.assertIs(store._conn(), connection)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(connection.statements[0:3], ["PRAGMA journal_mode = WAL"] * 3)

    def test_any_other_error_is_not_retried(self):
        from linkeemem.engine.capabilities.memory.providers import sqlite_store

        store = object.__new__(sqlite_store.SQLiteMemoryStore)
        store._path = Path("unused.db")
        with mock.patch.object(sqlite_store.sqlite3, "connect", return_value=_LockedConnection(5, "no such file")), mock.patch.object(sqlite_store.time, "sleep") as sleep:
            with self.assertRaises(sqlite3.OperationalError):
                store._conn()
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
