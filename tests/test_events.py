"""Event memory, driven through the public tools.

The model services are a local fake: an OpenAI-compatible embeddings endpoint and a
chat endpoint that answers the three request shapes the engine sends (boundary
consolidation, tool calls, long-memory JSON). No real model is called.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.events.engine.memory.writer_lock import WriterBusyError, writer_lock
from linkeemem.auth import INGESTOR_SCOPES, MEMBER_SCOPES, TEAM_BOT_SCOPES, AccessStore, AuthContext, current_access, current_auth
from linkeemem.events import search
from linkeemem.events.config import (
    LLM_CONCURRENCY_ENV,
    LLM_EXTRA_BODY_ENV,
    PATH_EXTRA_ENV,
    ROUTE_ENV,
    THINKING_OFF_BODY,
    chat_transport,
    load_event_settings,
)
from linkeemem.events.encoder import ProviderEncoder
from linkeemem.events.search import EventIndex, describe, format_events, rank
from linkeemem.events.route import decide, identifiers_in
from linkeemem.events.service import _build_mode
from linkeemem.events.tools import EVENT_TOOLS
from linkeemem.server import (
    INSTRUCTIONS,
    EVENT_INSTRUCTIONS,
    EVENT_ROUTE_INSTRUCTIONS,
    RECALL_EVENTS_NOTE,
    TOOLS,
    build_app,
)

SRC = Path(__file__).resolve().parents[1] / "src"
DIMENSION = 6
EVENT_NAMES = sorted(EVENT_TOOLS)
BASE = 1777770000000


def vector(text: str) -> list[float]:
    """A small content-sensitive vector: which character bigrams a text contains."""
    out = [0.0] * DIMENSION
    for index in range(len(text) - 1):
        digest = hashlib.blake2b(text[index : index + 2].encode(), digest_size=4).digest()
        out[int.from_bytes(digest, "big") % DIMENSION] += 1.0
    length = sum(value * value for value in out) ** 0.5 or 1.0
    return [value / length for value in out]


def _wiki(card: dict[str, Any]) -> dict[str, Any]:
    """An event card: titled after its first member, evidenced by every member shown."""
    members = [*card["member_summaries"], *card.get("soft_observations", [])]
    return {"title": card["member_summaries"][0]["text"][:24] or "测试事件",
            "summary": "测试模型根据成员原文写出的摘要。",
            "start_time": card["start_time"], "end_time": card["end_time"],
            "evidence_ids": [member["obs_id"] for member in members], "stable_keys": []}


def _boundary(payload: dict[str, Any]) -> dict[str, Any]:
    """Boundary consolidation: keep the DRED events as they are and write their cards."""
    reason = "测试里不改变事件的归属。"
    stage = payload["stage"]
    if stage == "adjudicate_batch":
        return {"decisions": [{"item_id": item["item_id"], "action": "isolate", "target_event": None,
                               "confidence": 0.7, "reason": reason,
                               "evidence_ids": [item["observation"]["obs_id"]]} for item in payload["items"]]}
    if stage == "adjudicate":
        return {"action": "isolate", "target_event": None, "confidence": 0.7, "reason": reason,
                "evidence_ids": [payload["observation"]["obs_id"]]}
    if stage == "stitch":
        return {"same_activity": False, "confidence": 0.9, "reason": "测试里不拼接事件。",
                "evidence_ids": [event["member_summaries"][0]["obs_id"] for event in payload["events"]]}
    if stage == "wiki_batch":
        return {"cards": [{"event_id": item["event_id"], **_wiki(item["event"])} for item in payload["items"]]}
    return _wiki(payload["events"][0])


def _tool_call(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """SummarizeEvent first, then ExtractFacts with one fact supported by the last member."""
    context = json.loads(messages[1]["content"])
    results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
    member = context["members"][-1]
    if not any(result.get("summary_written") for result in results):
        name = "SummarizeEvent"
        args = {"title": context["members"][0]["text"][:24] or "测试事件",
                "summary": "测试模型根据成员原文写出的摘要。", "event_type": "other",
                "entity_keys": list(context["allowed_keys"]), "topic_anchors": ["测试活动"]}
    else:
        name = "ExtractFacts"
        args = {"facts": [{"text": f"事件记录了：{member['text'][:40]}", "tags": ["测试"], "time": None,
                           "support": [member["obs_id"]]}]}
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": "call-1", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def _long_memory(payload: dict[str, Any]) -> dict[str, Any]:
    """One durable memory per group, supported by every event in the group."""
    return {"groups": [{"group_id": group["group_id"], "memories": [{
        "text": "用户多次进行测试活动。",
        "support_events": [event["event_id"] for event in group["events"]],
        "confidence": "high",
        "evidence_ids": [event["facts"][0]["support"][0] for event in group["events"]],
        "revises": None}]} for group in payload["groups"]]}


class FakeModels(BaseHTTPRequestHandler):
    """The fake models behind OpenAI-compatible endpoints; llm_up toggles the chat service."""
    llm_up = True
    delay = 0.0
    chats: list[str] = []
    embeddings = 0
    # Chat requests being answered at the same moment, and the most there ever were.
    in_flight = 0
    max_in_flight = 0
    # Fields that arrived beyond the ones the engine itself sends.
    chat_fields: set[str] = set()
    embedding_fields: set[str] = set()
    _CHAT_FIELDS = {"model", "temperature", "max_tokens", "messages", "tools", "tool_choice",
                    "parallel_tool_calls", "chat_template_kwargs", "response_format"}
    _EMBEDDING_FIELDS = {"model", "input", "inputs"}

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802 - http.server API
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/embeddings"):
            type(self).embeddings += 1
            type(self).embedding_fields |= set(body) - type(self)._EMBEDDING_FIELDS
            reply: dict[str, Any] = {"data": [{"index": index, "embedding": vector(text)}
                                             for index, text in enumerate(body["input"])]}
        else:
            type(self).chat_fields |= set(body) - type(self)._CHAT_FIELDS
            # Counted over the thinking time only, so the count is exact once the reply is written.
            type(self).in_flight += 1
            type(self).max_in_flight = max(type(self).max_in_flight, type(self).in_flight)
            try:
                if type(self).delay:
                    time.sleep(type(self).delay)
            finally:
                type(self).in_flight -= 1
            if not type(self).llm_up:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if "tools" in body:
                kind, message = "tools", _tool_call(body["messages"])
            elif "response_format" in body:
                kind = "long_memory"
                message = {"content": json.dumps(_long_memory(json.loads(body["messages"][1]["content"])),
                                                 ensure_ascii=False)}
            else:
                kind = "boundary"
                message = {"content": json.dumps(_boundary(json.loads(body["messages"][1]["content"])),
                                                 ensure_ascii=False)}
            type(self).chats.append(kind)
            reply = {"choices": [{"index": 0, "finish_reason": "stop", "message": message}]}
        out = json.dumps(reply, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class FakeLocalModel:
    """Stands in for a local ONNX model: the synchronous interface ProviderEncoder wraps."""

    dimension = DIMENSION

    def __init__(self) -> None:
        self.calls = 0

    def _encode_sync(self, texts):
        self.calls += 1
        return [vector(text) for text in texts]


class FakeLocalEncoder(FakeLocalModel):
    """Stands in for the encoder handed to the engine."""

    model = "fake-local-v1"

    def encode(self, texts):
        return self._encode_sync(list(texts))


def records() -> list[dict[str, Any]]:
    """Five records of the ten record types, on three topics."""
    return [
        {"type": "sms", "timestamp": BASE, "data": {
            "from_app": "短信", "content": "【铁路12306】订单E2026050301已支付，G15次5车08F",
            "sender": "12306", "anchors": {"order_id": "E2026050301"}}},
        {"type": "push", "timestamp": BASE + 60_000, "data": {
            "from_app": "美团", "action": "receive", "title": "订单提醒", "content": "您的外卖已送达，请及时取餐"}},
        {"type": "calendar", "timestamp": BASE + 120_000, "data": {
            "from_app": "日历", "title": "去上海出差", "content": "带上合同"}},
        {"type": "note", "timestamp": BASE + 180_000, "data": {
            "from_app": "笔记", "action": "create", "title": "杭州出差", "content": "周三去杭州，我不吃香菜"}},
        {"type": "chat", "timestamp": BASE + 240_000, "data": {
            "from_app": "MyAssistant", "query": "我不吃香菜，帮我找家附近的川菜馆", "answer": "为你找到蜀味轩"}},
    ]


def start(test: unittest.TestCase, url: str, **extra: str) -> Any:
    """A real build_app() on a temporary data root. ``extra`` overrides settings; "" clears one."""
    # The deployment .env points at a real model; nothing of it may reach a test.
    dotenv = mock.patch("linkeemem.paths.load_dotenv", return_value=False)
    dotenv.start()
    test.addCleanup(dotenv.stop)
    from linkeemem.engine.config import Settings as EngineSettings

    settings_env = mock.patch.dict(EngineSettings.model_config, {"env_file": None})
    settings_env.start()
    test.addCleanup(settings_env.stop)
    FakeModels.llm_up, FakeModels.delay, FakeModels.chats, FakeModels.embeddings = True, 0.0, [], 0
    FakeModels.in_flight, FakeModels.max_in_flight = 0, 0
    FakeModels.chat_fields, FakeModels.embedding_fields = set(), set()
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    test.addCleanup(tmp.cleanup)
    base = {
        "LINKEE_DATA_ROOT": str(Path(tmp.name) / "memory"),
        "SKILL_EVOLUTION_DATA_DIR": str(Path(tmp.name) / "evolution"),
        "LINKEE_LLM_BASE_URL": url, "LINKEE_LLM_API_KEY": "test-key", "LINKEE_LLM_MODEL": "test-model",
        "LINKEE_EVENT_EMBED_API_BASE": url, "LINKEE_EVENT_EMBED_MODEL": "test-embedding",
        "LINKEE_EVENT_EMBED_DIMENSION": str(DIMENSION),
        # urllib must reach the fake directly, whatever proxy the machine has configured.
        "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
    }
    cleared = [name for name, value in extra.items() if value == ""]
    environment = mock.patch.dict(os.environ, {**base, **extra})
    environment.start()
    test.addCleanup(environment.stop)
    for name in ("LINKEE_EVENT_TOOLS", "LINKEE_MEMORY_DEDUP", PATH_EXTRA_ENV, ROUTE_ENV, "LINKEE__EMBEDDING__API_BASE",
                 "LINKEE__EMBEDDING__API_KEY", "LINKEE__EMBEDDING__PROVIDER", "LINKEE__EMBEDDING__MODEL",
                 "LINKEE_EVENT_EMBED_PROVIDER", LLM_CONCURRENCY_ENV, LLM_EXTRA_BODY_ENV):
        if name not in extra:
            os.environ.pop(name, None)
    for name in cleared:
        os.environ.pop(name, None)
    app = build_app()

    def close() -> None:
        app.evolution.close()
        app.events.close()

    # Runs first: before the environment and the temporary directory go away.
    test.addCleanup(close)
    return app


def call(app: Any, name: str, **arguments: Any) -> dict[str, Any]:
    return app.call_tool(name, arguments, "event-test")


def wait_for_build(app: Any, library: str = "default", timeout: float = 120) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = call(app, "event_status", library=library)["build"]
        if job is not None and job["state"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("构建没有在限定时间内结束")


class ToolVisibilityTests(unittest.TestCase):
    URL = "http://127.0.0.1:9/v1"

    def test_tools_are_hidden_unless_switched_on(self):
        app = start(self, self.URL)
        names = {tool["name"] for tool in app.tool_definitions()}
        self.assertFalse(names & set(EVENT_NAMES))
        self.assertEqual(app.instructions, INSTRUCTIONS)
        with self.assertRaisesRegex(ValueError, "未知工具 event_status"):
            call(app, "event_status")

    def test_the_switch_shows_the_tools_and_their_instructions(self):
        app = start(self, self.URL, LINKEE_EVENT_TOOLS="1")
        names = {tool["name"] for tool in app.tool_definitions()}
        self.assertTrue(set(EVENT_NAMES) <= names)
        self.assertEqual(app.instructions, INSTRUCTIONS + EVENT_INSTRUCTIONS + EVENT_ROUTE_INSTRUCTIONS)
        for tool in app.tool_definitions():
            if tool["name"] in EVENT_NAMES:
                self.assertIn("profile", tool["inputSchema"]["properties"])
                self.assertEqual(tool["inputSchema"]["additionalProperties"], False)
        # memory_recall may add events by itself, so its description says so; the shared TOOLS entry is left alone.
        recall = next(tool for tool in app.tool_definitions() if tool["name"] == "memory_recall")
        self.assertEqual(recall["description"], TOOLS["memory_recall"]["description"] + RECALL_EVENTS_NOTE)
        self.assertNotIn("事件记忆", TOOLS["memory_recall"]["description"])

    def test_switched_off_routing_leaves_the_tool_list_as_it_was(self):
        app = start(self, self.URL, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_ROUTE="off")
        self.assertEqual(app.instructions, INSTRUCTIONS + EVENT_INSTRUCTIONS)
        recall = next(tool for tool in app.tool_definitions() if tool["name"] == "memory_recall")
        self.assertEqual(recall["description"], TOOLS["memory_recall"]["description"])

    def test_every_role_gets_a_scope_for_the_tools(self):
        self.assertTrue(set(EVENT_NAMES) <= MEMBER_SCOPES)
        self.assertEqual(TEAM_BOT_SCOPES & set(EVENT_NAMES), {"event_status", "event_search", "event_read"})
        self.assertEqual(INGESTOR_SCOPES & set(EVENT_NAMES), {"event_add", "event_build", "event_status"})

    def test_the_surface_is_five_tools(self):
        # Exporting into shared memory and the conversation form were tried and dropped:
        # neither beat what LinKeeMem already does (docs/事件记忆.md).
        self.assertEqual(EVENT_NAMES, ["event_add", "event_build", "event_read", "event_search", "event_status"])
        app = start(self, self.URL, LINKEE_EVENT_TOOLS="1")
        for gone in ("event_export", "event_add_chat"):
            with self.subTest(tool=gone), self.assertRaisesRegex(ValueError, f"未知工具 {gone}"):
                call(app, gone)

    def test_off_values_keep_the_tools_hidden(self):
        for value in ("0", "false", "off", "no", ""):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"LINKEE_EVENT_TOOLS": value}):
                self.assertFalse(load_event_settings(_settings()).tools)


def _settings():
    from linkeemem.evolution.config import Settings

    return Settings(data_dir=Path("."), llm_base_url="http://llm", llm_api_key="key", llm_model="m")


class FakeModelsCase(unittest.TestCase):
    """Starts the fake model services once for each test class that needs them."""

    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), FakeModels)
        cls.url = f"http://127.0.0.1:{cls.http.server_address[1]}/v1"
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()


class EventMemoryTests(FakeModelsCase):
    def test_records_go_through_add_build_search_and_read(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        added = call(app, "event_add", records=records())
        self.assertEqual((added["records"], added["observations"], added["isStarted"]), (5, 6, False))
        with self.assertRaisesRegex(ValueError, "还没有构建，先调用 event_build"):
            call(app, "event_search", query="我订了哪些火车票")

        launched = call(app, "event_build")
        self.assertEqual((launched["status"], launched["mode"]), ("running", "full"))
        self.assertIn("预计约 18 次请求", launched["note"])
        job = wait_for_build(app)
        self.assertEqual((job["state"], job["report"]["status"]), ("done", "built"), job)
        self.assertIn("tools", FakeModels.chats)
        self.assertTrue(call(app, "event_status", library="default")["libraries"][0]["isBuilt"])

        found = call(app, "event_search", query="我订了哪些火车票", top_k=10)
        self.assertTrue(found["events"])
        self.assertTrue(found["long_memories"])
        self.assertIn("[事件]", found["context"])
        self.assertIn("[长期记忆]", found["context"])
        first = found["events"][0]
        self.assertTrue(first["title"] and first["time_span"] and first["facts"])
        self.assertEqual(call(app, "event_search", query="火车票", as_text=False).get("context"), None)

        by_order = call(app, "event_read", anchor="E2026050301", include_raw=True)
        self.assertEqual(len(by_order["events"]), 1)
        self.assertEqual(by_order["events"][0]["anchors"]["order_id"], ["E2026050301"])
        self.assertTrue(by_order["events"][0]["title"])
        raw = by_order["events"][0]["raw_records"][0]["record"]
        self.assertEqual((raw["type"], raw["data"]["anchors"]), ("sms", {"order_id": "E2026050301"}))

    def test_building_twice_is_harmless_and_adding_afterwards_is_refused(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records())
        call(app, "event_build")
        wait_for_build(app)
        self.assertEqual(call(app, "event_build")["status"], "built")
        with self.assertRaisesRegex(ValueError, "不能再写入记录"):
            call(app, "event_add", records=records()[:1])

    def test_a_group_build_needs_no_model_and_is_read_by_order_id(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1",
                    LINKEE_LLM_BASE_URL="", LINKEE_LLM_API_KEY="", LINKEE_LLM_MODEL="")
        self.assertFalse(call(app, "event_status")["llm"]["configured"])
        call(app, "event_add", records=records())
        launched = call(app, "event_build")  # no model configured: the records are only grouped
        self.assertEqual((launched["status"], launched["mode"]), ("running", "group"))
        self.assertNotIn("note", launched)
        job = wait_for_build(app)
        self.assertEqual((job["state"], job["report"]["status"]), ("done", "grouped"), job)
        self.assertEqual(FakeModels.chats, [])  # not one request to the model
        self.assertGreater(FakeModels.embeddings, 0)  # grouping still embeds every record
        state = call(app, "event_status", library="default")["libraries"][0]
        self.assertEqual((state["stage"], state["searchable"], state["mode"], state["isBuilt"]),
                         ("grouped", True, "group", False))
        # There are no summaries to search, so the records are found by their own vectors and
        # returned as they were written. Only the question is embedded; the model is not asked.
        embeddings = FakeModels.embeddings
        found = call(app, "event_search", query="火车票")
        self.assertEqual((found["mode"], found["long_memories"]), ("grouped", []))
        self.assertIn("没有标题和摘要", found["note"])
        # Every observation comes back inside an event: the chat record counts as two.
        self.assertEqual(sum(len(event["records"]) for event in found["events"]), 6)
        self.assertTrue(all(event["title"] is None and event["summary"] is None for event in found["events"]))
        self.assertEqual(FakeModels.embeddings, embeddings + 1)
        self.assertEqual(FakeModels.chats, [])
        self.assertIn("[说明]", found["context"])
        self.assertIn("蜀味轩", found["context"])
        # A question that names an order id puts that order first.
        by_id = call(app, "event_search", query="E2026050301 到哪了")
        self.assertEqual((by_id["events"][0]["score"], by_id["events"][0]["anchors"]["order_id"]),
                         (1.0, ["E2026050301"]))
        self.assertIn("E2026050301", by_id["events"][0]["records"][0]["text"])
        # There are no summaries, so the records are attached for the agent to read.
        by_order = call(app, "event_read", anchor="E2026050301")
        self.assertEqual(len(by_order["events"]), 1)
        self.assertIsNone(by_order["events"][0]["title"])
        raw = by_order["events"][0]["raw_records"][0]["record"]
        self.assertEqual((raw["type"], raw["data"]["anchors"]), ("sms", {"order_id": "E2026050301"}))
        self.assertIn("已附上原始记录", by_order["note"])
        self.assertNotIn("note", call(app, "event_read", anchor="E2026050301", include_raw=True))
        # Grouping again changes nothing and starts no job.
        again = call(app, "event_build", mode="group")
        self.assertEqual((again["status"], again["mode"]), ("grouped", "group"))
        self.assertEqual(call(app, "event_status")["build"], job)

    def test_group_mode_skips_the_model_even_when_one_is_configured(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records())
        launched = call(app, "event_build", mode="group")
        self.assertEqual((launched["status"], launched["mode"]), ("running", "group"))
        job = wait_for_build(app)
        self.assertEqual((job["state"], job["report"]["status"]), ("done", "grouped"), job)
        self.assertEqual(FakeModels.chats, [])
        found = call(app, "event_search", query="火车票")
        self.assertEqual(found["mode"], "grouped")
        self.assertEqual(FakeModels.chats, [])  # searching a grouped library asks nothing either
        # The full build then picks up where grouping stopped and only adds the model's writing.
        upgraded = call(app, "event_build")
        self.assertEqual((upgraded["status"], upgraded["mode"], upgraded["resumed"]), ("running", "full", True))
        self.assertIn("预计约 18 次请求", upgraded["note"])
        job = wait_for_build(app)
        self.assertEqual((job["state"], job["report"]["status"], job["report"]["resumed"]), ("done", "built", True))
        self.assertTrue(FakeModels.chats)
        found = call(app, "event_search", query="火车票")
        self.assertTrue(found["events"][0]["title"])
        # From now on the search is the engine's own, over what the model wrote.
        self.assertNotIn("mode", found)
        state = call(app, "event_status", library="default")["libraries"][0]
        self.assertEqual((state["stage"], state["searchable"], state["mode"]), ("built", True, "full"))
        self.assertEqual(call(app, "event_build", mode="group")["status"], "built")
        self.assertNotIn("note", call(app, "event_read", anchor="E2026050301"))

    def test_an_unknown_mode_is_replaced_by_the_default_and_reported(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records()[:2])
        launched = call(app, "event_build", mode="fast")  # a model is configured, so that means full
        self.assertEqual(launched["mode"], "full")
        self.assertIn('mode="fast" 无法识别，已按 full 处理', launched["note"])
        self.assertEqual(wait_for_build(app)["report"]["status"], "built")

    def test_a_bad_record_rolls_back_the_whole_batch_and_names_it(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        bad = [{"type": "sms", "timestamp": BASE, "data": {"from_app": "短信"}}]
        with self.assertRaisesRegex(ValueError, "records\\[1\\]") as caught:
            call(app, "event_add", records=[records()[0], *bad])
        self.assertIn("这一批都没有写入", str(caught.exception))
        self.assertEqual(call(app, "event_status")["libraries"][0]["records"], 0)
        self.assertEqual(call(app, "event_add", records=records()[:1])["records"], 1)

    def test_parameters_out_of_range_are_corrected_and_reported(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        self.assertEqual(call(app, "event_add", records=records()[:1])["library"], "default")
        with self.assertRaises(ValueError):
            call(app, "event_add", library="../elsewhere", records=records()[:1])
        with self.assertRaisesRegex(ValueError, "二选一"):
            call(app, "event_add")
        call(app, "event_build")
        wait_for_build(app)
        corrected = call(app, "event_search", query="火车票", top_k="很多")
        self.assertIn("不是数字", corrected["note"])
        limited = call(app, "event_read", limit=10_000)
        self.assertEqual(limited["note"], "limit=10000 超过上限，已按 500 条处理")

    def test_calls_wait_while_a_build_is_running(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records())
        FakeModels.delay = 0.6
        try:
            call(app, "event_build")
            status = call(app, "event_status")
            self.assertEqual(status["build"]["state"], "running")
            self.assertEqual(status["libraries"], [{"name": "default"}])
            with self.assertRaisesRegex(ValueError, "正在构建"):
                call(app, "event_add", records=records()[:1])
            with self.assertRaisesRegex(ValueError, "正在构建"):
                call(app, "event_search", query="火车票")
            with self.assertRaisesRegex(ValueError, "已有构建在进行"):
                call(app, "event_build", library="another")
        finally:
            FakeModels.delay = 0.0
        self.assertEqual(wait_for_build(app)["state"], "done")

    def test_a_failed_build_can_be_resumed(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records())
        FakeModels.llm_up = False
        call(app, "event_build")
        job = wait_for_build(app)
        self.assertEqual(job["state"], "failed")
        self.assertTrue(job["canResume"])
        self.assertIn("模型服务故障", job["error"])
        # Grouping did not need the model and is already done: the records can be searched.
        found = call(app, "event_search", query="火车票")
        self.assertEqual((found["mode"], len(found["long_memories"])), ("grouped", 0))
        grouped = call(app, "event_build", mode="group")
        self.assertEqual((grouped["status"], grouped["events"] > 0), ("grouped", True))
        self.assertTrue(call(app, "event_read", anchor="E2026050301")["events"])
        FakeModels.llm_up = True
        relaunched = call(app, "event_build")
        self.assertEqual((relaunched["status"], relaunched["resumed"]), ("running", True))
        job = wait_for_build(app)
        self.assertEqual((job["state"], job["report"]["resumed"]), ("done", True))
        self.assertTrue(call(app, "event_search", query="火车票")["events"])

    def test_a_jsonl_file_must_be_inside_the_library_directory(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        outside = Path(app.evolution.settings.data_dir).parent / "outside.jsonl"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("\n".join(json.dumps(record, ensure_ascii=False) for record in records()[:3]),
                           encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "jsonl_path 只能放在事件库目录"):
            call(app, "event_add", jsonl_path=str(outside))
        with self.assertRaisesRegex(ValueError, "绝对路径"):
            call(app, "event_add", jsonl_path="relative.jsonl")
        os.environ[PATH_EXTRA_ENV] = str(outside.parent)
        self.assertEqual(call(app, "event_add", jsonl_path=str(outside))["records"], 3)
        broken = outside.parent / "broken.jsonl"
        broken.write_text(json.dumps(records()[0]) + "\n\n{not json}\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "第 3 行"):
            call(app, "event_add", jsonl_path=str(broken))

    def test_search_refuses_when_the_embedding_model_changed(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records()[:1])
        call(app, "event_build")
        wait_for_build(app)
        other = dataclasses.replace(app.events.settings.embedding, model="another-model")
        app.events.settings = dataclasses.replace(app.events.settings, embedding=other)
        app.events._embed = None
        with self.assertRaisesRegex(ValueError, "另一个嵌入模型"):
            call(app, "event_search", query="火车票")
        with self.assertRaisesRegex(ValueError, "另一个嵌入模型"):
            call(app, "event_build")

    def test_without_an_embedding_model_records_still_go_in_and_build_says_how_to_configure(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_EMBED_PROVIDER="openai",
                    LINKEE_EVENT_EMBED_API_BASE="", LINKEE_EVENT_EMBED_MODEL="")
        self.assertEqual(call(app, "event_add", records=records()[:1])["records"], 1)
        status = call(app, "event_status")
        self.assertFalse(status["embedding"]["configured"])
        self.assertEqual(status["embedding"]["note"], "向量服务配置不全，缺少 LINKEE_EVENT_EMBED_API_BASE、LINKEE_EVENT_EMBED_MODEL")
        with self.assertRaisesRegex(ValueError, "向量服务配置不全"):
            call(app, "event_build")
        with self.assertRaisesRegex(ValueError, "向量服务配置不全"):
            call(app, "event_search", query="火车票")
        self.assertEqual(call(app, "event_read")["total"], 0)

    def test_with_nothing_configured_the_hint_names_both_ways_to_configure(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_EMBED_API_BASE="",
                    LINKEE_EVENT_EMBED_MODEL="", LINKEE_EVENT_EMBED_DIMENSION="")
        status = call(app, "event_status")["embedding"]
        self.assertEqual((status["configured"], status["note"]), (False, "没有配置嵌入模型"))
        self.assertIn("LINKEE__EMBEDDING__PROVIDER", status["howToConfigure"])
        call(app, "event_add", records=records()[:1])
        with self.assertRaisesRegex(ValueError, "没有配置嵌入模型，事件记忆的构建和检索都要用它"):
            call(app, "event_build")

    def test_a_local_model_serves_the_library_through_the_encoder(self):
        model_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.rmdir(model_dir))
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_EMBED_PROVIDER="local_onnx",
                    LINKEE_EVENT_EMBED_MODEL=str(model_dir), LINKEE_EVENT_EMBED_API_BASE="",
                    LINKEE_EVENT_EMBED_DIMENSION="")
        local = FakeLocalEncoder()
        # The service would load the ONNX model here; the test hands it a stand-in instead.
        app.events._encoder_factory = lambda plan: local
        call(app, "event_add", records=records())
        call(app, "event_build")
        job = wait_for_build(app)
        self.assertEqual(job["state"], "done", job)
        self.assertGreater(local.calls, 0)
        self.assertEqual(FakeModels.embeddings, 0)
        self.assertEqual(call(app, "event_status")["embedding"]["dimension"], DIMENSION)
        pin = json.loads((app.events._path("shared", "default").parent / "linkeemem.json").read_text(encoding="utf-8"))
        self.assertEqual((pin["embedding"]["model"], pin["embedding"]["dimension"]), ("fake-local-v1", DIMENSION))

    def test_the_library_follows_linkeemems_own_embedding_model(self):
        # Nothing is set for event memory alone: it uses the model LinKeeMem's own recall uses.
        model_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.rmdir(model_dir))
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_EMBED_API_BASE="",
                    LINKEE_EVENT_EMBED_MODEL="", LINKEE_EVENT_EMBED_DIMENSION="",
                    LINKEE__EMBEDDING__PROVIDER="local_onnx", LINKEE__EMBEDDING__MODEL=str(model_dir))
        local = FakeLocalEncoder()
        app.events._encoder_factory = lambda plan: local
        embedding = call(app, "event_status")["embedding"]
        self.assertEqual((embedding["configured"], embedding["source"], embedding["provider"]),
                         (True, "linkeemem", "local_onnx"))
        call(app, "event_add", records=records())
        call(app, "event_build")
        self.assertEqual(wait_for_build(app)["state"], "done")
        self.assertEqual(FakeModels.embeddings, 0)
        self.assertTrue(call(app, "event_search", query="火车票")["events"])
        # An address written for event memory alone still comes first.
        with mock.patch.dict(os.environ, {"LINKEE_EVENT_EMBED_API_BASE": self.url,
                                          "LINKEE_EVENT_EMBED_MODEL": "own-embedding"}):
            chosen = load_event_settings(_settings()).embedding
        self.assertEqual((chosen.source, chosen.api_base, chosen.model), ("event", self.url, "own-embedding"))

    def test_at_most_two_model_requests_are_in_flight_at_once(self):
        # The engine asks the model from eight worker threads; the transport keeps a lid on it.
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records())
        FakeModels.delay = 0.25
        try:
            call(app, "event_build")
            job = wait_for_build(app)
        finally:
            FakeModels.delay = 0.0
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(call(app, "event_status")["llm"]["concurrency"], 2)
        self.assertEqual(FakeModels.max_in_flight, 2)
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_LLM_CONCURRENCY="6")
        self.assertEqual(call(app, "event_status")["llm"]["concurrency"], 6)

    def test_extra_fields_reach_model_requests_but_not_embeddings(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1",
                    LINKEE_EVENT_LLM_EXTRA_BODY='{"thinking": {"type": "disabled"}}')
        call(app, "event_add", records=records()[:3])
        call(app, "event_build")
        self.assertEqual(wait_for_build(app)["state"], "done")
        self.assertEqual(FakeModels.chat_fields, {"thinking"})
        self.assertGreater(FakeModels.embeddings, 0)
        self.assertEqual(FakeModels.embedding_fields, set())


class EventSearchTests(unittest.TestCase):
    """The scoring behind event_search on a library that was only grouped, on an index built by hand."""

    class Encoder:
        """Answers every question with one fixed vector."""

        def __init__(self, *vector_: float) -> None:
            self.vector = list(vector_)

        def encode(self, texts: list[str]) -> list[list[float]]:
            return [self.vector for _ in texts]

    def index(self) -> EventIndex:
        index = EventIndex.__new__(EventIndex)
        index.mean = np.zeros(3)
        # Rows 0-1 belong to event a, 2-3 to event b, 4 to event c. Row 3 sits on the center: it says nothing.
        index.vectors = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, 1.0, 0.0], [0.0, 0.0, 0.0], [-1.0, 0.0, 0.0]])
        index.blank = np.array([False, False, False, True, False])
        index.ids = [f"o{number}" for number in range(5)]
        index.times = ["2026-05-03T01:00:00+00:00"] * 5
        index.sources = ["sms"] * 5
        index.texts = ["高铁票 已支付", "酒店 预订成功", "外卖 已送达 麻婆豆腐", "", "快递 已签收"]
        index.events = {
            "a": {"start_time": "2026-05-03T01:00:00+00:00", "end_time": "2026-05-03T01:10:00+00:00",
                  "members": [0, 1], "entities": [], "anchors": {}, "identifiers": []},
            "b": {"start_time": "2026-05-03T02:00:00+00:00", "end_time": "2026-05-03T02:10:00+00:00",
                  "members": [2, 3], "entities": [], "anchors": {"order_id": ["JD7701"]}, "identifiers": ["JD7701"]},
            "c": {"start_time": "2026-05-03T03:00:00+00:00", "end_time": "2026-05-03T03:10:00+00:00",
                  "members": [4], "entities": [], "anchors": {}, "identifiers": []},
        }
        index.order = list(index.events)
        # Nothing the model wrote: a library that was only grouped.
        index.titles = {}
        index.own = np.zeros((0, 3))
        index.own_of = np.zeros(0, dtype=int)
        return index

    def test_an_event_scores_as_its_closest_record(self):
        index = self.index()
        self.assertEqual(rank(index, self.Encoder(1.0, 0.0, 0.0), "火车票"), [("a", 1.0), ("b", 0.0), ("c", -1.0)])
        # The match is the second member of a; the blank member of b does not lift b.
        self.assertEqual(rank(index, self.Encoder(0.0, 0.0, 1.0), "酒店"), [("a", 1.0), ("b", 0.0), ("c", 0.0)])

    def test_a_named_order_id_goes_first_and_has_to_be_whole(self):
        index = self.index()
        perfect = self.Encoder(1.0, 0.0, 0.0)  # event a matches this question exactly
        ranked = rank(index, perfect, "JD7701 到哪了")
        self.assertEqual((ranked[0], [event for event, _ in ranked]), (("b", 1.0), ["b", "a", "c"]))
        self.assertEqual(rank(index, perfect, "jd7701")[0][0], "b")
        # A longer number is another order, and a short id is too common to mean this event.
        self.assertEqual(rank(index, perfect, "JD77010")[0][0], "a")
        index.events["b"]["identifiers"] = ["A1"]
        self.assertEqual(rank(index, perfect, "A1 的情况")[0][0], "a")

    def test_a_lexical_weight_blends_in_the_words_of_the_question(self):
        index = self.index()
        vector = self.Encoder(0.0, 1.0, 0.0)
        # By vectors alone b is the match. Half and half, b's similarity still outweighs the two
        # of three word pairs that a shares with the question; words alone put a first.
        self.assertEqual([event for event, _ in rank(index, vector, "高铁票 退票", lexical=0.5)], ["b", "a", "c"])
        self.assertEqual([event for event, _ in rank(index, vector, "高铁票 退票", lexical=1.0)], ["a", "b", "c"])
        # Nothing is given: the module's setting decides, and it is vectors only.
        self.assertEqual(search.LEXICAL_WEIGHT, 0.0)
        self.assertEqual([event for event, _ in rank(index, vector, "高铁票 退票")], ["b", "a", "c"])

    def test_a_question_embedded_in_another_dimension_is_refused(self):
        with self.assertRaisesRegex(ValueError, "维度与建库时不同"):
            rank(self.index(), self.Encoder(1.0, 0.0), "火车票")

    def test_the_result_is_shaped_like_the_engine_s_own(self):
        index = self.index()
        with mock.patch.object(search, "_index_for", return_value=index):
            found = search.search(None, self.Encoder(0.0, 1.0, 0.0), "外卖", top_k=2, as_text=True)
            plain = search.search(None, self.Encoder(0.0, 1.0, 0.0), "外卖", top_k=2, as_text=False)
        self.assertEqual((found["mode"], found["query"], found["long_memories"]), ("grouped", "外卖", []))
        self.assertEqual([event["event_id"] for event in found["events"]], ["b", "a"])
        first = found["events"][0]
        self.assertEqual((first["title"], first["summary"], first["score"], first["anchors"]), (None, None, 1.0, {"order_id": ["JD7701"]}))
        self.assertEqual([record["observation_id"] for record in first["records"]], ["o2", "o3"])
        self.assertEqual(found["scores"], {"b": 1.0, "a": 0.0})
        self.assertEqual(found["context"].splitlines()[:3],
                         [f"[说明] {search.NOTE}", "[事件] 2026-05-03T02:00:00+00:00 ~ 2026-05-03T02:10:00+00:00（2 条记录）",
                          "    sms 2026-05-03T01:00:00+00:00 外卖 已送达 麻婆豆腐"])
        self.assertNotIn("context", plain)

    def test_what_the_model_wrote_can_lift_its_event(self):
        index = self.index()
        # Event c's record points away from the question; a summary or a fact of c points right at it.
        index.own = np.array([[1.0, 0.0, 0.0], [-0.5, 0.0, 0.0]])
        index.own_of = np.array([2, 2])
        self.assertEqual(rank(index, self.Encoder(1.0, 0.0, 0.0), "火车票"), [("a", 1.0), ("c", 1.0), ("b", 0.0)])

    def test_an_event_is_described_with_what_its_library_has(self):
        index = self.index()
        bare = describe(index, "a", 0.25)
        self.assertEqual((bare["title"], bare["summary"], bare["score"], bare["time_span"]),
                         (None, None, 0.25, ["2026-05-03T01:00:00+00:00", "2026-05-03T01:10:00+00:00"]))
        index.titles["b"] = ("买键盘", "在京东下单了机械键盘")
        written = describe(index, "b", 0.5)
        self.assertEqual((written["title"], written["summary"]), ("买键盘", "在京东下单了机械键盘"))
        self.assertEqual([record["text"] for record in written["records"]], ["外卖 已送达 麻婆豆腐"])  # the blank one is left out
        # One library: its name is not repeated on every line. Several: each line says which one.
        one = format_events([{**written, "library": "may"}])
        self.assertEqual(one.splitlines()[:3],
                         ["[事件库] 下面是从事件库里找到的事件，按相关程度排列",
                          "[事件] 2026-05-03T02:00:00+00:00 ~ 2026-05-03T02:10:00+00:00  买键盘",
                          "    在京东下单了机械键盘"])
        two = format_events([{**written, "library": "may"}, {**bare, "library": "june"}])
        self.assertTrue(two.splitlines()[1].endswith("  买键盘  库 may"))
        self.assertTrue(two.splitlines()[4].endswith("  库 june"))


    def test_the_index_is_cached_until_the_library_changes(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript("CREATE TABLE observations(x); CREATE TABLE events(x);"
                                 " CREATE TABLE event_observations(x);")
        memory = SimpleNamespace(connection=connection, path="cached-lib")
        with mock.patch.object(search, "EventIndex", side_effect=lambda memory: self.index()) as build, \
                mock.patch.dict(search._indexes, {}, clear=True):
            self.assertIs(search._index_for(memory), search._index_for(memory))
            self.assertEqual(build.call_count, 1)
            connection.execute("INSERT INTO event_observations VALUES (1)")  # another record joined an event
            search._index_for(memory)
            self.assertEqual(build.call_count, 2)
            search.forget(memory.path)  # a build may move records without changing the counts
            search._index_for(memory)
            self.assertEqual(build.call_count, 3)
            # Only the libraries used most recently keep their index: each one holds every vector.
            for number in range(search.MAX_CACHED_INDEXES):
                other = SimpleNamespace(connection=connection, path=f"other-{number}")
                search._index_for(other)
            self.assertNotIn(memory.path, search._indexes)


class RouteDecisionTests(unittest.TestCase):
    """What makes memory_recall look in the event library as well; decided from the question alone."""

    def test_a_question_about_a_course_of_events_is_routed_and_says_why(self):
        self.assertEqual(decide("机械键盘付款之后发生了什么？", 10, "auto"), (True, "问题像是在问先后经过", False))
        self.assertEqual(decide("这个月去了几次健身房？", 10, "auto"), (True, "问题像是在问次数和汇总", False))
        self.assertEqual(decide("我点外卖有什么习惯？", 10, "auto"), (True, "问题像是在问习惯和流程、日程单据和进展", False))
        self.assertEqual(decide("周三有什么安排？", 10, "auto"), (True, "问题像是在问日程单据和进展", False))

    def test_a_plain_fact_is_left_to_the_memory_entries(self):
        self.assertEqual(decide("降噪耳机花了多少钱？", 10, "auto"), (False, "", False))
        self.assertEqual(decide("去杭州出差住的哪家酒店？", 10, "auto"), (False, "", False))
        self.assertEqual(decide("我有什么忌口？", 3, "auto"), (False, "", False))

    def test_an_order_number_routes_only_to_the_event_that_carries_it(self):
        self.assertEqual(identifiers_in("订单 JD7701 和运单 SF1234567890"), ["JD7701", "SF1234567890"])
        self.assertEqual(identifiers_in("HT-2026-0512 是什么"), ["HT-2026-0512"])
        # A year, a train number and a short code are not order numbers.
        self.assertEqual(identifiers_in("2026 年 5 月 G15 次，拨打 12306"), [])
        self.assertEqual(decide("JD7701", 10, "auto"), (True, "问题里带着单号", True))

    def test_nothing_found_in_memory_means_a_look_at_the_events(self):
        self.assertEqual(decide("降噪耳机", 0, "auto"), (True, "记忆条目里一条都没查到", False))
        self.assertEqual(decide("降噪耳机", 1, "auto"), (False, "", False))

    def test_always_and_off_skip_the_guesswork(self):
        self.assertEqual(decide("降噪耳机", 10, "always"), (True, "每次都查（LINKEE_EVENT_ROUTE=always）", False))
        self.assertEqual(decide("付款之后发生了什么", 0, "off"), (False, "", False))


class RoutedRecallTests(FakeModelsCase):
    """memory_recall with the event library behind it, all through the public tools."""

    def grouped(self, app: Any, library: str = "default") -> None:
        call(app, "event_add", library=library, records=records())
        call(app, "event_build", library=library, mode="group")
        self.assertEqual(wait_for_build(app, library)["state"], "done")

    def test_with_the_switch_off_memory_recall_is_untouched(self):
        app = start(self, self.url)
        call(app, "memory_save", content="点外卖之后不吃香菜")
        found = call(app, "memory_recall", query="点外卖之后发生了什么")
        self.assertTrue(found["results"])
        self.assertNotIn("events", found)
        self.assertNotIn("note", found)

    def test_a_question_about_a_course_of_events_also_gets_events(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "memory_save", content="点外卖之后不吃香菜")
        self.grouped(app)
        plain = call(app, "memory_recall", query="不吃香菜")  # nothing in this question points at events
        self.assertTrue(plain["results"])
        self.assertEqual(set(plain), {"profile", "count", "results", "hasMore", "topK"})

        routed = call(app, "memory_recall", query="点外卖之后发生了什么")
        app.events.settings = dataclasses.replace(app.events.settings, route="off")
        bare = call(app, "memory_recall", query="点外卖之后发生了什么")
        # The memory entries are exactly what they would have been; the events come next to them.
        self.assertEqual({key: value for key, value in routed.items() if key not in ("events", "eventContext", "note")}, bare)
        self.assertTrue(routed["events"])
        self.assertEqual(routed["events"][0]["library"], "default")
        self.assertIn("另外查了事件库：问题像是在问先后经过、日程单据和进展", routed["note"])
        self.assertIn("eventContext 是可以直接放进上下文的文本", routed["note"])
        self.assertTrue(routed["eventContext"].startswith("[事件库] 下面是从事件库里找到的事件"))

    def test_an_order_number_in_the_question_pulls_its_event_to_the_front(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        self.grouped(app)
        by_id = call(app, "memory_recall", query="E2026050301")
        self.assertEqual(by_id["events"][0]["score"], 1.0)
        self.assertIn("E2026050301", by_id["events"][0]["records"][0]["text"])
        self.assertIn("问题里的单号对应的事件排在最前面", by_id["note"])
        # A number no library carries is not a reason to add events.
        self.assertNotIn("events", call(app, "memory_recall", query="AB123456789"))

    def test_nothing_in_memory_means_a_look_at_the_events(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        self.grouped(app)
        found = call(app, "memory_recall", query="蓝牙音箱")
        self.assertEqual(found["results"], [])
        self.assertTrue(found["events"])
        self.assertIn("记忆条目里一条都没查到", found["note"])

    def test_filters_and_tokens_keep_the_event_library_out_of_it(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "memory_save", content="点外卖之后不吃香菜", person="林岚")
        self.grouped(app)
        for arguments in ({"layer": "member"}, {"person": "林岚", "layer": "member"}, {"scope_filter": ["profile"]}):
            with self.subTest(arguments=arguments):
                self.assertNotIn("events", call(app, "memory_recall", query="点外卖之后发生了什么", **arguments))
        # Event libraries are not filtered by person, so a call that carries a token gets none.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        current_auth.set(AuthContext("shared", "lisi", "admin", "client", frozenset("*"), "jti"))
        current_access.set(AccessStore.open(Path(directory.name) / "policy.json"))
        try:
            found = call(app, "memory_recall", query="点外卖之后发生了什么")
        finally:
            current_auth.set(None)
            current_access.set(None)
        self.assertTrue(found["results"])
        self.assertNotIn("events", found)

    def test_the_event_library_never_breaks_a_recall(self):
        question = "点外卖之后发生了什么"
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "memory_save", content="点外卖之后不吃香菜")
        # No library yet: nothing to add, nothing to say.
        found = call(app, "memory_recall", query=question)
        self.assertTrue(found["results"])
        self.assertNotIn("events", found)
        self.assertNotIn("note", found)
        # A library that cannot be searched: the reason goes in the note, the memory entries still come.
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_EMBED_PROVIDER="openai",
                    LINKEE_EVENT_EMBED_API_BASE="", LINKEE_EVENT_EMBED_MODEL="")
        call(app, "memory_save", content="点外卖之后不吃香菜")
        call(app, "event_add", records=records()[:1])
        found = call(app, "memory_recall", query=question)
        self.assertTrue(found["results"])
        self.assertNotIn("events", found)
        self.assertIn("事件库这次没查成：向量服务配置不全", found["note"])

    def test_a_running_build_only_costs_the_events(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "memory_save", content="点外卖之后不吃香菜")
        call(app, "event_add", records=records())
        FakeModels.delay = 0.6
        try:
            call(app, "event_build")
            found = call(app, "memory_recall", query="点外卖之后发生了什么")
        finally:
            FakeModels.delay = 0.0
        self.assertTrue(found["results"])
        self.assertNotIn("events", found)
        self.assertIn("事件库 default 正在构建", found["note"])
        self.assertEqual(wait_for_build(app)["state"], "done")

    def test_all_libraries_are_searched_together(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", library="may", records=records()[:2])
        call(app, "event_add", library="june", records=records()[2:])
        for library in ("may", "june"):
            call(app, "event_build", library=library, mode="group")
            self.assertEqual(wait_for_build(app, library)["state"], "done")
        found = call(app, "memory_recall", query="快递物流怎么走")
        self.assertEqual(len(found["events"]), 5)
        self.assertEqual({event["library"] for event in found["events"]}, {"may", "june"})
        self.assertIn("  库 may", found["eventContext"])
        self.assertEqual(FakeModels.chats, [])  # grouping and searching never ask the model

    def test_a_built_library_lends_its_titles_to_the_events(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1")
        call(app, "event_add", records=records())
        call(app, "event_build")
        self.assertEqual(wait_for_build(app)["report"]["status"], "built")
        found = call(app, "memory_recall", query="付款之后发生了什么")
        self.assertTrue(found["events"])
        self.assertTrue(all(event["title"] for event in found["events"]))

    def test_always_off_and_an_unknown_mode(self):
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_ROUTE="always")
        self.grouped(app)
        found = call(app, "memory_recall", query="我有什么忌口")  # no cue in this question
        self.assertTrue(found["events"])
        self.assertIn("另外查了事件库：每次都查", found["note"])
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_ROUTE="off")
        self.grouped(app)
        self.assertNotIn("events", call(app, "memory_recall", query="付款之后发生了什么"))
        app = start(self, self.url, LINKEE_EVENT_TOOLS="1", LINKEE_EVENT_ROUTE="sometimes")
        self.assertEqual(call(app, "event_status")["route"],
                         {"mode": "auto", "note": 'LINKEE_EVENT_ROUTE="sometimes" 无法识别，已按 auto 处理'})

class BuildModeTests(unittest.TestCase):
    """Which way event_build runs when the caller names no mode."""

    def test_the_default_follows_whether_a_model_is_configured(self):
        self.assertEqual(_build_mode(None, True), ("full", ""))
        self.assertEqual(_build_mode("", False), ("group", ""))
        self.assertEqual(_build_mode(" GROUP ", False), ("group", ""))  # an explicit choice always wins
        self.assertEqual(_build_mode("full", False), ("full", ""))

    def test_an_unknown_mode_means_the_default_and_says_so(self):
        self.assertEqual(_build_mode("fast", True), ("full", 'mode="fast" 无法识别，已按 full 处理'))
        self.assertEqual(_build_mode(3, False), ("group", "mode=3 无法识别，已按 group 处理"))


class ModelTransportTests(unittest.TestCase):
    """How the service says model requests should be sent: how many at once, with which extra fields."""

    def read(self, url: str, **extra: str) -> dict[str, Any]:
        names = (LLM_CONCURRENCY_ENV, LLM_EXTRA_BODY_ENV)
        with mock.patch.dict(os.environ, {name: "" for name in names} | extra):
            for name in names:
                if not os.environ.get(name):
                    os.environ.pop(name, None)
            return chat_transport(url)

    def test_a_bigmodel_endpoint_gets_thinking_switched_off(self):
        found = self.read("https://open.bigmodel.cn/api/coding/paas/v4")
        self.assertEqual((found["concurrency"], found["extraBodyAutomatic"]), (2, True))
        self.assertEqual(found["extraBody"], THINKING_OFF_BODY)
        elsewhere = self.read("https://api.openai.com/v1")
        self.assertEqual((elsewhere["extraBody"], elsewhere["extraBodyAutomatic"]), ({}, False))

    def test_an_explicit_setting_wins_and_a_broken_one_is_replaced(self):
        chosen = self.read("https://open.bigmodel.cn/v1", **{LLM_EXTRA_BODY_ENV: '{"x": 1}',
                                                            LLM_CONCURRENCY_ENV: "3"})
        self.assertEqual((chosen["concurrency"], chosen["extraBody"], chosen["extraBodyAutomatic"]),
                         (3, {"x": 1}, False))
        broken = self.read("https://llm/v1", **{LLM_EXTRA_BODY_ENV: "not json", LLM_CONCURRENCY_ENV: "many"})
        self.assertEqual((broken["concurrency"], broken["extraBody"]), (2, {}))
        self.assertIn("不是整数", broken["note"])
        self.assertIn("不是 JSON 对象", broken["note"])
        small = self.read("https://llm/v1", **{LLM_CONCURRENCY_ENV: "0"})
        self.assertEqual(small["concurrency"], 2)
        self.assertIn("小于 1", small["note"])


class EncoderTests(unittest.TestCase):
    def test_texts_are_batched_normalized_and_counted(self):
        model = FakeLocalModel()
        model.dimension = 0
        encoder = ProviderEncoder(model, batch_size=2)
        vectors = encoder.encode(["火车票", "外卖", "日历", "笔记", ""])
        self.assertEqual((len(vectors), model.calls, encoder.calls, encoder.dimension), (5, 3, 3, DIMENSION))
        self.assertAlmostEqual(sum(value * value for value in vectors[0]), 1.0)
        self.assertEqual(encoder.encode([]), [])
        self.assertEqual(encoder.model, "FakeLocalModel")

    def test_a_model_that_answers_in_another_dimension_is_refused(self):
        class Uneven:
            dimension = 0

            def _encode_sync(self, batch):
                return [vector(text) for text in batch[:-1]] + [[1.0] * (DIMENSION + 1)]

        class Wider:
            dimension = DIMENSION

            def _encode_sync(self, batch):
                return [[1.0] * (DIMENSION + 1) for _ in batch]

        with self.assertRaisesRegex(ValueError, "维度不一致"):
            ProviderEncoder(Uneven()).encode(["火车票", "外卖"])
        with self.assertRaisesRegex(ValueError, f"应为 {DIMENSION} 维"):
            ProviderEncoder(Wider()).encode(["火车票"])

    def test_a_model_with_only_the_async_interface_is_served_too(self):
        class AsyncOnly:
            dimension = 0

            async def embed_texts(self, texts):
                return [vector(text) for text in texts]

        encoder = ProviderEncoder(AsyncOnly())
        self.assertEqual(len(encoder.encode(["火车票"])), 1)
        self.assertEqual(encoder.model, "AsyncOnly")


class WriterLockTests(unittest.TestCase):
    """The Windows branch of the vendored writer_lock.py."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.database = Path(self._tmp.name) / "memory.sqlite"
        self.database.touch()

    def test_another_thread_is_refused_until_the_lock_is_released(self):
        outcome: list[str] = []

        def take() -> None:
            try:
                with writer_lock(str(self.database)):
                    outcome.append("taken")
            except WriterBusyError:
                outcome.append("busy")

        with writer_lock(str(self.database)):
            with writer_lock(str(self.database)):  # the same thread may re-enter
                other = threading.Thread(target=take)
                other.start()
                other.join(5)
        self.assertEqual(outcome, ["busy"])
        again = threading.Thread(target=take)
        again.start()
        again.join(5)
        self.assertEqual(outcome, ["busy", "taken"])
        self.assertTrue(self.database.with_name("memory.sqlite.writer.lock").exists())

    def test_another_process_is_refused_while_this_one_holds_the_lock(self):
        code = ("from linkeemem.events.engine.memory.writer_lock import WriterBusyError, writer_lock\n"
                "import sys\n"
                "try:\n"
                "    with writer_lock(sys.argv[1]):\n"
                "        print('acquired')\n"
                "except WriterBusyError:\n"
                "    print('busy')\n")

        def other_process() -> str:
            env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
            done = subprocess.run([sys.executable, "-c", code, str(self.database)], capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", env=env, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.strip()

        with writer_lock(str(self.database)):
            self.assertEqual(other_process(), "busy")
        self.assertEqual(other_process(), "acquired")


if __name__ == "__main__":
    unittest.main()
