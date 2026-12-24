"""用相同的公开工具调用验证两种内核，所有读写限定在临时库及夹具副本中。"""
from __future__ import annotations

import gc
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from make_legacy_fixture import FIXTURE, environment
from linkeemem.engine.config import DataSettings
from linkeemem.server import Server, build_app

MODES = ("legacy", "core")
DIRECT = {"memory_save", "memory_save_batch", "memory_get", "memory_forget", "memory_forget_topic",
          "conflict_list", "conflict_resolve", "memory_share",
          "memory_import_conversation", "evolution_ingest", "evolution_run", "evolution_continue",
          "evolution_status", "dream_status", "dream_configure",
          "shortcut_list", "shortcut_invoke", "shortcut_create", "shortcut_update", "shortcut_delete",
          "records_ingest",
          "memory_recall", "memory_brief", "session_checkpoint", "records_search", "event_read", "term_lookup",
          "kb_add_text", "kb_add_file", "kb_search", "kb_list_documents", "kb_count", "kb_delete_file",
          "db_import_records", "db_list_tables", "db_describe_table", "db_query_sql",
          "graph_schema", "graph_search_entities", "graph_neighbors", "graph_traverse", "graph_upsert_triples"}
WHEN = "2025-03-01T16:30:00+00:00"
WINDOW = {"validFrom": "2025-03-01T00:00:00+00:00", "validTo": "2025-04-01T00:00:00+00:00"}


@contextmanager
def application(data: Path, mode: str) -> Iterator[Server]:
    env = environment(data)
    env["LINKEE_CORE"] = mode
    with patch.dict(os.environ, env, clear=True), patch.dict(DataSettings.model_config, env_file=None):
        app = build_app()
        try:
            yield app
        finally:
            app.close()
            app.evolution.close()


class CoreCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Windows 删除临时目录前释放旧引擎 workspace 中由循环引用保留的 SQLite 连接。
        if os.name == "nt":
            self.addCleanup(gc.collect)
        self.root = Path(temp.name)

    def item(self, app: Server, item_id: str, **args: str) -> dict[str, Any]:
        result = app.call_tool("memory_get", {"id": item_id, **args})
        self.assertEqual(result["id"], item_id)
        self.assertIs(result["found"], True)
        item = result["item"]
        self.assertEqual(item["id"], item_id)
        return item

    def assert_storage(self, data: Path, mode: str, profile: str) -> None:
        root = data / "memory/storage"
        expected, excluded = ("core.db", "memory.db") if mode == "core" else ("memory.db", "core.db")
        self.assertTrue((root / profile / expected).is_file())
        self.assertEqual(list(root.rglob(excluded)), [])

    def test_save_get_and_reopen_in_selected_profile(self) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                data = self.root / mode
                args = {
                    "profile": "museum", "person": "lin", "layer": "team", "kind": "decision",
                    "scope": "session", "project": "archive", "sessionKey": "desk-7",
                    "content": "  展品登记使用表格  ", "occurredAt": "2025-03-02T00:30:00+08:00",
                    "metadata": {**WINDOW, "origin": "model", "person": "other", "layer": "member",
                                 "agent": "other", "sessionKey": "wrong", "project": "wrong"},
                }
                with application(data, mode) as app:
                    saved = app.call_tool("memory_save", args, caller="curator")
                    mid = saved["id"]
                    self.assertIsInstance(mid, str)
                    self.assertTrue(mid)
                    self.assertNotIn("deduplicated", saved)
                    fields = dict(scope="session", kind="decision", person="lin", layer="team",
                                  agent="curator", occurredAt=WHEN, origin="agent")
                    self.assertEqual({k: saved[k] for k in fields}, fields)
                    self.assertEqual(saved["profile"], "museum")
                    self.assertEqual(app.call_tool("memory_get", {"id": mid}), {"id": mid, "found": False})
                    item = self.item(app, mid, profile="museum")
                    expected = dict(fields, content="展品登记使用表格", sessionKey="desk-7", project="archive",
                                    status="active", supersedes="", score=0, matchSource="", recallCount=0,
                                    lastRecalledAt="", **WINDOW)
                    self.assertEqual({k: item[k] for k in expected}, expected)
                    self.assertEqual(datetime.fromisoformat(item["createdAt"]).tzinfo, timezone.utc)
                    self.assertNotEqual(item["createdAt"], item["occurredAt"])
                with application(data, mode) as app:
                    self.assertEqual(self.item(app, mid, profile="museum"), item)
                    duplicate = app.call_tool("memory_save", dict(args, content="展品登记使用表格。", occurredAt=WHEN))
                    self.assertEqual(duplicate["id"], mid)
                    self.assertIs(duplicate["deduplicated"], True)
                    for override in ({"sessionKey": "desk-8"}, {"occurredAt": "2025-04-03"}, {"project": "books"}):
                        other = app.call_tool("memory_save", {**args, **override})
                        self.assertNotEqual(other["id"], mid)
                self.assert_storage(data, mode, "museum")

    def test_profile_dedup_uses_session_key_only_as_provenance(self) -> None:
        for mode in MODES:
            data = self.root / mode
            with self.subTest(mode=mode), application(data, mode) as app:
                args = {"content": "盘点后更新目录", "sessionKey": "first", "person": "lin"}
                first = app.call_tool("memory_save", args)
                again = app.call_tool("memory_save", dict(args, sessionKey="second"))
                self.assertEqual(again["id"], first["id"])
                self.assertIs(again["deduplicated"], True)
                self.assertEqual(self.item(app, first["id"])["sessionKey"], "first")
                with patch.dict(os.environ, LINKEE_MEMORY_DEDUP="0"):
                    self.assertNotEqual(app.call_tool("memory_save", args)["id"], first["id"])
                self.assert_storage(data, mode, "shared")

    def test_batch_keeps_order_duplicates_and_metadata(self) -> None:
        for mode in MODES:
            data = self.root / mode
            with self.subTest(mode=mode), application(data, mode) as app:
                response = app.call_tool("memory_save_batch", {
                    "profile": "museum", "sessionKey": "shift-1", "kind": "workflow", "person": "lin",
                    "occurredAt": WHEN, "items": [
                        {"content": "  交接登记  ", "metadata": WINDOW},
                        {"content": " "}, {"content": "交接登记"}, {"content": "长" * 4001, "kind": "fact"},
                    ],
                })
                expected = dict(count=3, skipped=1, profile="museum", scope="profile", person="lin",
                                layer="member", origin="agent")
                self.assertEqual({k: response[k] for k in expected}, expected)
                self.assertIn("4000", response["note"])
                ids = response["ids"]
                self.assertEqual(len(set(ids)), 3)
                items = [self.item(app, mid, profile="museum") for mid in ids]
                self.assertEqual([item["content"] for item in items], ["交接登记", "交接登记", "长" * 4000])
                self.assertEqual([item["kind"] for item in items], ["workflow", "workflow", "fact"])
                self.assertEqual({k: items[0][k] for k in WINDOW}, WINDOW)
                self.assertNotIn("validFrom", items[1])
                for item in items:
                    self.assertEqual((item["scope"], item["sessionKey"], item["occurredAt"], item["person"]),
                                     ("profile", "shift-1", WHEN, "lin"))
                self.assert_storage(data, mode, "museum")

    def test_explicit_replacement_keeps_archived_history(self) -> None:
        for mode in MODES:
            data = self.root / mode
            with self.subTest(mode=mode), application(data, mode) as app:
                old = app.call_tool("memory_save", {"content": "选蓝色封面", "person": "lin"})["id"]
                new = {"content": "改用白色封面", "person": "lin", "supersedes": old}
                for override in ({"person": "other"}, {"layer": "team"}, {"project": "other"},
                                 {"supersedes": "missing"}):
                    with self.assertRaises(ValueError):
                        app.call_tool("memory_save", {**new, **override})
                self.assertEqual(self.item(app, old)["status"], "active")
                result = app.call_tool("memory_save", new)
                self.assertEqual(result["superseded"], old)
                self.assertNotEqual(result["id"], old)
                before, after = self.item(app, old), self.item(app, result["id"])
                self.assertEqual((before["status"], before["content"]), ("archived", "选蓝色封面"))
                self.assertEqual((after["status"], after["supersedes"]), ("active", old))
                with self.assertRaises(ValueError):
                    app.call_tool("memory_save", dict(new, content="再次改口"))
                self.assert_storage(data, mode, "shared")

    def assert_forget(self, app: Server, mid: str, *, hard: bool = False, deleted: bool = True) -> None:
        args = {"id": mid, **({"hard": True} if hard else {})}
        receipt = app.call_tool("memory_forget", args)
        self.assertLessEqual({"receipt_id", "profile", "revision", "source", "results", "applied_skills",
                              "session_id", "request_id"}, receipt.keys())
        self.assertTrue(receipt["receipt_id"])
        self.assertIsInstance(receipt["revision"], int)
        self.assertLessEqual({"source_id", "kind", "uri", "checksum", "metadata"}, receipt["source"].keys())
        self.assertEqual((receipt["profile"], receipt["session_id"]), ("shared", "linkee-forget"))
        self.assertEqual(receipt["source"]["kind"], "memory")
        self.assertEqual(receipt["source"]["metadata"]["tool"], "memory_forget")
        result, = receipt["results"]
        self.assertIsNone(result["error"])
        self.assertIsInstance(result["items_written"], int)
        self.assertEqual((result["surface"], result["operation"], result["status"]),
                         ("memory", "memory_forget", "stored"))
        self.assertEqual(result["details"], {"id": mid, "deleted": deleted, "hard": hard})

    def test_forget_and_resave_after_restart(self) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                data = self.root / mode
                args = {"content": "每周三盘点"}
                with application(data, mode) as app:
                    saved = app.call_tool("memory_save", args)
                    mid = saved["id"]
                    self.assertEqual((saved["profile"], saved["kind"], saved["scope"]), ("shared", "fact", "profile"))
                    item = self.item(app, mid)
                    self.assertEqual(item["occurredAt"], item["createdAt"])
                    self.assert_forget(app, mid)
                    self.assert_forget(app, mid, deleted=False)
                with application(data, mode) as app:
                    self.assertEqual(self.item(app, mid)["status"], "archived")
                    other = app.call_tool("memory_save", args)["id"]
                    self.assertNotEqual(other, mid)
                    self.assert_forget(app, mid, hard=True)
                    self.assertEqual(app.call_tool("memory_get", {"id": mid}), {"id": mid, "found": False})
                    self.assertEqual(self.item(app, other)["status"], "active")
                self.assert_storage(data, mode, "shared")

    def test_core_does_not_offer_or_forward_unavailable_tools(self) -> None:
        with application(self.root, "core") as app:
            self.assertEqual({t["name"] for t in app.tool_definitions()}, DIRECT)
            for name, args in (("operation_begin", {"mode": "write"}),
                               ("skill_upsert", {}), ("lk_memory_save", {"content": "禁止回落"})):
                with self.subTest(tool=name), self.assertRaisesRegex(ValueError, "core|核心|暂不"):
                    app.call_tool(name, args)
        self.assertEqual(list(self.root.rglob("memory.db")), [])

    def test_core_rejects_unsupported_content_before_publishing_batch(self) -> None:
        with application(self.root, "core") as app:
            evidence = [{"source_kind": "memory", "source_ref": "sample"}]
            for unsupported, field in (({"kind": "summary"}, "summary"),
                                       ({"evidence": evidence}, "evidence")):
                entry = {"content": "尚未支持的来源", **unsupported}
                with self.subTest(field=field):
                    with self.assertRaisesRegex(ValueError, field):
                        app.call_tool("memory_save", entry)
                    with self.assertRaisesRegex(ValueError, field):
                        app.call_tool("memory_save_batch", {"items": [{"content": "首条"}, entry]})
                    self.assertEqual(list(self.root.rglob("core.db")), [])
        self.assertEqual(list(self.root.rglob("memory.db")), [])

    def assert_mismatched_writes_rejected(self, app: Server, profile: str, mid: str) -> None:
        for name, args in (("memory_save", {"content": "禁止写入"}),
                           ("memory_save_batch", {"items": [{"content": "禁止批量写入"}]}),
                           ("memory_forget", {"id": mid, "hard": True})):
            with self.subTest(tool=name), self.assertRaises(ValueError):
                app.call_tool(name, {"profile": profile, **args})

    def test_core_leaves_legacy_fixture_copies_untouched(self) -> None:
        for version in range(5):
            with self.subTest(version=version):
                data = self.root / f"v{version}"
                folder = data / "memory/storage/shared"
                folder.mkdir(parents=True)
                fixture = FIXTURE.with_name(f"legacy_v{version}") / "data/memory/storage/shared/memory.db"
                db = shutil.copyfile(fixture, folder / "memory.db")
                with application(data, "core") as app:
                    self.assert_mismatched_writes_rejected(app, "shared", "0" * 31 + "1")
                self.assertEqual(db.read_bytes(), fixture.read_bytes())
                self.assertFalse((folder / "core.db").exists())
                self.assertFalse((data / "backup").exists())

    def test_legacy_cannot_write_to_a_named_core_library(self) -> None:
        with application(self.root, "core") as app:
            mid = app.call_tool("memory_save", {"profile": "museum", "content": "保留原文"})["id"]
        db = self.root / "memory/storage/museum/core.db"
        before = db.read_bytes()
        with application(self.root, "legacy") as app:
            self.assert_mismatched_writes_rejected(app, "museum", mid)
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse(db.with_name("memory.db").exists())
        with application(self.root, "core") as app:
            self.assertEqual(self.item(app, mid, profile="museum")["status"], "active")
