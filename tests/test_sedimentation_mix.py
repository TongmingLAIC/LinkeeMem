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
import threading
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_auth import RecordingLLM  # noqa: E402
from test_linkeemem import FakePlane, IdleLLM, ReceiptPlane, ScriptedLLM, build  # noqa: E402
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

    def test_the_same_turn_handed_in_again_outside_a_pass_still_counts_as_a_round(self):
        # An identical event happening again is another occurrence, not a duplicate submission.
        for _ in range(3):
            self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("打开了设置页")})
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 1)
        self.llm.script = [SUMMARY, DECISION, DRAFT]
        outcome = self.server.evolution.dream_once()["sessions"][0]["outcome"]
        self.assertEqual(outcome["outcome"], "experience")
        self.assertEqual(self.llm.prompts[0].count("打开了设置页"), 3)

    def test_a_session_being_settled_still_counts_as_pending(self):
        # A real agent polling dream_status read "0" the moment the background claimed its conversation
        # and reported the settling as done while the model was still writing.
        self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
        store = self.server.evolution.store
        claimed = store.claim_due_sessions(now=now_ms(), idle_ms=0, rounds=1, chars=FAR_AHEAD_MS)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 1)
        store.finish_dream_session("s1", claimed[0]["updated_at"])
        self.assertEqual(self.server.evolution.status()["dream"]["pendingSessions"], 0)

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
        summary = '{"summary":"部署服务","userGoal":"部署服务","preferences":[{"content":"回答尽量简短","quote":"回答尽量简短"}]}'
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

    def test_a_name_given_on_the_continuation_call_still_wins(self):
        self.server.call_tool("evolution_run", {"sessionKey": "s2", "agentId": "dsh", "messages": turns("再部署一台")})
        self.continue_("s2", AgentTurns.summary, agentId="claude-code")
        self.continue_("s2", AgentTurns.decision, agentId="claude-code")
        self.continue_("s2", AgentTurns.draft, agentId="claude-code")
        latest = [item for item in self.plane.saved if item["kind"] == "experience"][-1]
        self.assertEqual(latest["metadata"]["person"], "claude-code")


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

    def test_one_schema_pass_at_a_time_per_library(self):
        from linkeemem.engine.capabilities.memory.providers import sqlite_store

        entered, release = threading.Event(), threading.Event()
        seen: list[str] = []

        original_pass = sqlite_store.SQLiteMemoryStore._init_schema_inner

        def slow_pass(self):
            seen.append(str(self._path.name))
            entered.set()
            release.wait(10)
            original_pass(self)

        def store(name):
            item = object.__new__(sqlite_store.SQLiteMemoryStore)
            item._path = Path(tmp) / name
            return item

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sqlite_store, "_ready_libraries", set()), \
                mock.patch.object(sqlite_store.SQLiteMemoryStore, "_init_schema_inner", slow_pass):
            first = threading.Thread(target=store("a.db")._init_schema)
            first.start()
            self.assertTrue(entered.wait(5))
            entered.clear()
            # The same library while its first pass is still running: has to wait.
            second = threading.Thread(target=store("a.db")._init_schema)
            second.start()
            # Another library is not held up by it.
            other = threading.Thread(target=store("b.db")._init_schema)
            other.start()
            self.assertTrue(entered.wait(5))
            second.join(0.3)
            self.assertTrue(second.is_alive())
            self.assertEqual(seen, ["a.db", "b.db"])
            release.set()
            for thread in (first, second, other):
                thread.join(10)
            self.assertEqual(seen, ["a.db", "b.db", "a.db"])
            self.assertIn(str(Path(tmp) / "a.db"), sqlite_store._ready_libraries)
            # Brought up to date in this process: later opens do not wait for the lock again.
            entered.clear()
            with mock.patch.object(sqlite_store, "FileLock", side_effect=AssertionError("no lock needed")):
                store("a.db")._init_schema()
            self.assertEqual(seen[-1], "a.db")

    def test_many_threads_can_open_one_new_library_at_once(self):
        # The schema pass adds columns after looking at what is there. Done twice at the same
        # time, the second one failed with "duplicate column name".
        from linkeemem.engine.capabilities.memory.providers import sqlite_store

        errors: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            for _ in range(4):
                path = Path(tmp) / f"fresh-{uuid.uuid4().hex}.db"

                def open_store(path=path):
                    try:
                        sqlite_store.SQLiteMemoryStore(db_path=path)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{type(exc).__name__}: {exc}")

                threads = [threading.Thread(target=open_store) for _ in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(60)
                with closing(sqlite3.connect(path)) as conn:
                    columns = [row[1] for row in conn.execute("PRAGMA table_info(memory_v2)")]
                    self.assertEqual(columns.count("last_recalled_at"), 1)
        self.assertEqual(errors, [])


class RoundThresholdTests(unittest.TestCase):
    """One evolution_ingest is enough: real agents hand in a finished task in a single call."""

    def make(self, tmp, llm, prime=None):
        from linkeemem.evolution.config import Settings
        from linkeemem.evolution.pipeline import EvolutionService
        from linkeemem.evolution.store import EvolutionStore
        from linkeemem.memory_port import SharedMemory
        from linkeemem.server import Server

        store = EvolutionStore(Path(tmp))
        if prime:
            store.update_dream_timing(prime)
        # No accumulate_rounds given: the default is what is under test.
        settings = Settings(data_dir=Path(tmp), llm_base_url="http://llm", llm_api_key="key", llm_model="m", history_threshold=0)
        memory = SharedMemory(FakePlane(), "shared")
        return Server(EvolutionService(store, memory, llm, settings), memory, memory.plane, "shared")

    def test_the_background_settles_after_one_ingest(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = self.make(tmp, ScriptedLLM([SUMMARY, DECISION, DRAFT]))
            try:
                server.evolution.configure_dream({"idleSeconds": 0, "intervalSeconds": 5})
                self.assertEqual(server.evolution.status()["dream"]["accumulateRounds"], 1)
                queued = server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
                self.assertTrue(queued["dreaming"])
                self.assertNotIn("note", queued)
                outcome = server.evolution.dream_once()["sessions"][0]["outcome"]
                self.assertEqual(outcome["outcome"], "experience")
            finally:
                server.evolution.close()

    def test_the_agent_is_asked_for_a_model_after_one_ingest(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = self.make(tmp, IdleLLM())
            try:
                first = server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
                self.assertTrue(first["needsModel"])
                self.assertEqual(first["step"], "summary")
            finally:
                server.evolution.close()

    def test_a_value_a_deployment_stored_before_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = self.make(tmp, ScriptedLLM([]), prime={"accumulateRounds": "3"})
            try:
                self.assertEqual(server.evolution.status()["dream"]["accumulateRounds"], 3)
                first = server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns("帮我部署服务")})
                self.assertIn("攒满 3 轮", first["note"])
            finally:
                server.evolution.close()


class TeamMixedTests(unittest.TestCase):
    def setUp(self):
        current_auth.set(None)
        current_access.set(None)
        current_remote.set(False)
        self.directory = tempfile.TemporaryDirectory()
        self.access = AccessStore.open(Path(self.directory.name) / "policy.json")

    def tearDown(self):
        current_auth.set(None)
        current_access.set(None)
        current_remote.set(False)
        self.directory.cleanup()

    def _as(self, person, role="member", workspace="alpha"):
        current_auth.set(AuthContext(workspace, person, role, f"{person}-cursor", ROLE_SCOPES[role], "test"))
        current_access.set(self.access)

    def call(self, name, arguments):
        return self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})["result"]

    def text(self, reply):
        return reply["content"][0]["text"]

    def test_two_members_with_one_session_key_keep_their_generations_apart(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.server, plane = build(tmp, IdleLLM(), rounds=3, plane=ReceiptPlane())
            try:
                self._as("zhangsan")
                self.call("evolution_run", {"sessionKey": "report", "messages": turns("张三的私有对话：门禁暗号是 7788")})
                self._as("chenji")
                probe = self.call("evolution_continue", {"sessionKey": "report", "output": "随便写的"})
                self.assertTrue(probe.get("isError"))
                self.assertIn("没有等待模型作答的生成", self.text(probe))
                self.assertNotIn("7788", self.text(probe))
                self.assertNotIn("prompt", probe.get("structuredContent") or {})
                own = self.call("evolution_run", {"sessionKey": "report", "messages": turns("陈七的私有对话：周报还没交")})
                self.assertIn("周报还没交", own["structuredContent"]["prompt"])
                self.assertNotIn("7788", own["structuredContent"]["prompt"])
                self._as("zhangsan")
                for output in (AgentTurns.summary, AgentTurns.decision, AgentTurns.draft):
                    last = self.call("evolution_continue", {"sessionKey": "report", "output": output})
                self.assertEqual(last["structuredContent"]["outcome"], "experience")
                self._as("chenji")
                for output in (AgentTurns.summary, AgentTurns.decision, AgentTurns.draft):
                    last = self.call("evolution_continue", {"sessionKey": "report", "output": output})
                self.assertEqual(last["structuredContent"]["outcome"], "experience")
                saved = [item for item in plane.saved if item["kind"] == "summary" and item["metadata"].get("role") == "user"]
                self.assertEqual({(item["metadata"]["person"], "7788" in item["content"]) for item in saved}, {("zhangsan", True), ("chenji", False)})
                written = [item["metadata"]["person"] for item in plane.saved if item["kind"] == "experience"]
                self.assertEqual(written, ["zhangsan", "chenji"])
            finally:
                self.server.evolution.close()

    def test_an_admin_or_a_granted_member_finishes_the_ingestors_generation_under_the_ingestors_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.server, plane = build(tmp, IdleLLM(), rounds=3, plane=ReceiptPlane())
            try:
                self._as("zhaoliu", role="ingestor")
                for index in (1, 2, 3):
                    queued = self.call("evolution_ingest", {"sessionKey": "pipe", "messages": turns(f"采集到的第{index}轮操作")})
                self.assertEqual(queued["structuredContent"]["step"], "summary")
                self.assertTrue(self.call("evolution_continue", {"sessionKey": "pipe", "output": AgentTurns.summary}).get("isError"))
                self._as("chenji")
                denied = self.call("evolution_continue", {"sessionKey": "pipe", "output": AgentTurns.summary, "person": "zhaoliu"})
                self.assertTrue(denied.get("isError"))
                self.assertIn("无权续跑 zhaoliu", self.text(denied))
                self.access.grant("alpha", "chenji", "zhaoliu")
                granted = self.call("evolution_continue", {"sessionKey": "pipe", "output": AgentTurns.summary, "person": "zhaoliu"})
                self.assertFalse(granted.get("isError"))
                self.assertEqual(granted["structuredContent"]["step"], "decision")
                self._as("admin", role="admin")
                experience = self.call("evolution_continue", {"sessionKey": "pipe", "output": AgentTurns.decision, "person": "zhaoliu"})
                final = self.call("evolution_continue", {"sessionKey": "pipe", "output": AgentTurns.draft, "person": "zhaoliu"})
                self.assertEqual(final["structuredContent"]["outcome"], "experience")
                written = [item["metadata"]["person"] for item in plane.saved if item["kind"] == "experience"]
                self.assertEqual(written, ["zhaoliu"])
                self.assertIsNone(self.server.evolution.store.load_pending("alpha:zhaoliu:pipe"))
            finally:
                self.server.evolution.close()

    def test_the_background_settles_two_members_with_one_key_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = RecordingLLM([SUMMARY, DECISION, DRAFT, "{}"] * 2)
            self.server, plane = build(tmp, llm, rounds=1)
            try:
                self.server.evolution.configure_dream({"idleSeconds": 0, "accumulateRounds": 1, "intervalSeconds": 5})
                self._as("zhangsan")
                self.call("evolution_ingest", {"sessionKey": "daily", "messages": turns("张三的私有任务：整理报销单据 CASE-Z")})
                self._as("chenji")
                self.call("evolution_ingest", {"sessionKey": "daily", "messages": turns("陈七的私有任务：起草续约函 CASE-C")})
                current_auth.set(None)
                current_access.set(None)
                outcomes = self.server.evolution.dream_once()["sessions"]
                self.assertEqual(len(outcomes), 2)
                self.assertEqual(sorted(outcome["sessionKey"] for outcome in outcomes), ["alpha:chenji:daily", "alpha:zhangsan:daily"])
                summaries = [prompt for prompt in llm.prompts if prompt.startswith("你是对话摘要助手")]
                self.assertEqual(len(summaries), 2)
                self.assertEqual(sorted("CASE-Z" in prompt for prompt in summaries), [False, True])
                for prompt in summaries:
                    self.assertNotEqual("CASE-Z" in prompt, "CASE-C" in prompt)
                written = sorted(item["metadata"]["person"] for item in plane.saved if item["kind"] == "experience")
                self.assertEqual(written, ["chenji", "zhangsan"])
            finally:
                self.server.evolution.close()

    def test_remote_status_leaves_out_the_server_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.server, _plane = build(tmp)
            try:
                remote = current_remote.set(True)
                try:
                    self._as("zhangsan")
                    body = self.call("evolution_status", {})["structuredContent"]
                finally:
                    current_remote.reset(remote)
                self.assertNotIn("dataDir", body)
                self.assertNotIn("product", body)
                self.assertIn("modelMode", body)
                local = self.server.call_tool("evolution_status", {})
                self.assertTrue(local["dataDir"])
                self.assertTrue(local["product"])
            finally:
                self.server.evolution.close()

    def test_a_team_token_is_told_where_the_settling_timing_is_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.server, _plane = build(tmp)
            try:
                self._as("lisi", role="admin")
                denied = self.call("dream_configure", {"enabled": False})
                self.assertTrue(denied.get("isError"))
                self.assertIn("平台管理接口", self.text(denied))
            finally:
                self.server.evolution.close()


if __name__ == "__main__":
    unittest.main()
