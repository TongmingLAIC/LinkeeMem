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

    def test_turns_handed_in_twice_are_stored_once(self):
        self.llm.script = [SUMMARY, DECISION, DRAFT]
        for index in (1, 2, 3):
            self.server.call_tool("evolution_ingest", {"sessionKey": "s1", "messages": turns(f"第{index}轮")})
        settled = self.server.call_tool("evolution_run", {"sessionKey": "s1", "messages": turns("第1轮", "第2轮", "第3轮")})
        self.assertEqual(settled["outcome"]["outcome"], "experience")
        self.assertEqual(sorted(item["content"] for item in self.stored_turns()), ["第1轮", "第2轮", "第3轮"])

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
