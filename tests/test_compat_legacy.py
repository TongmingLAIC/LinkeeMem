"""用旧版本生成的文件在隔离目录验收，禁止自动更新期望值。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from make_legacy_fixture import FIXTURE, environment
from linkeemem.engine.config import DataSettings
from linkeemem.server import Server, build_app

HIT = set("id content score kind scope agent person layer origin sessionKey createdAt occurredAt "
          "matchSource recallCount lastRecalledAt".split())


@contextmanager
def legacy_app(fixture: Path) -> Iterator[tuple[Server, Path]]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        data = shutil.copytree(FIXTURE / "data", Path(tmp) / "data")
        if fixture != FIXTURE:
            shutil.copytree(fixture / "data", data, dirs_exist_ok=True)
        with patch.dict(os.environ, environment(data), clear=True), \
                patch.dict(DataSettings.model_config, env_file=None):
            app = build_app()
            try:
                yield app, data
            finally:
                app.close()
                app.evolution.close()


class LegacyTests(unittest.TestCase):
    def test_seed(self) -> None:
        with legacy_app(FIXTURE) as (app, data):
            folder = data / "memory/storage/shared"
            with closing(sqlite3.connect(folder / "memory.db")) as db:
                self.assertEqual(db.execute(
                    "SELECT layer,count(*),count(DISTINCT kind) FROM memory_v2 GROUP BY layer ORDER BY layer"
                ).fetchall(), [("member", 20, 7), ("team", 20, 7)])
                self.assertEqual(db.execute(
                    "SELECT json_extract(metadata,'$.status'),count(*) FROM memory_v2 "
                    "WHERE kind='experience' GROUP BY 1 ORDER BY 1"
                ).fetchall(), [("approved", 2), ("pending", 2)])
            with closing(sqlite3.connect(folder / "chroma/chroma.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM embeddings").fetchone()[0], 3)
            with closing(sqlite3.connect(folder / "demo.db")) as db:
                self.assertEqual(db.execute('SELECT "count" FROM inventory').fetchone()[0], "42")
            self.assertEqual(len(json.loads((folder / "graph.json").read_bytes())["edges"]), 10)
            self.assertEqual(app.call_tool("shortcut_list", {})["total"], 3)
            self.assertEqual(app.call_tool("dream_status", {})["pendingMaterials"], 1)

    def test_upgrade_once_and_future_library_read_only(self) -> None:
        from linkeemem.engine.capabilities.memory.providers import migrations
        from linkeemem.http_transport import HttpTransport

        for version in range(migrations.FUSION_VERSION + 1):
            fixture = FIXTURE.with_name(f"legacy_v{version}")
            with self.subTest(version=version), legacy_app(fixture) as (app, data):
                path = data / "memory/storage/shared/memory.db"
                self.assertEqual(migrations.version_at(path), version)
                for _ in range(2):
                    result = app.call_tool("memory_recall", {"query": "海星发布"})
                    self.assertGreater(result["count"], 0)
                    self.assertEqual(migrations.version_at(path), migrations.FUSION_VERSION)
                    backups = list((data / "backup").glob("*/shared/memory.db"))
                    self.assertEqual([migrations.version_at(b) for b in backups],
                                     [version] if version < migrations.FUSION_VERSION else [])
                with closing(sqlite3.connect(path)) as db, db:
                    self.assertEqual(db.execute("SELECT count(*) FROM memory_v2 WHERE review_state=''").fetchone()[0], 40)
                    lease = db.execute("SELECT value FROM schema_meta WHERE key='tidy_lease'").fetchone()
                    self.assertEqual(json.loads(lease[0]), {"holder": "", "expires_at": 0})
                    db.execute("UPDATE schema_meta SET value='99' WHERE key='fusion_version'")
                self.assertTrue(app.call_tool("memory_recall", {"query": "海星发布"})["results"])
                with self.assertRaisesRegex(ValueError, "fusion_version=99"):
                    app.call_tool("memory_save", {"content": "不可写入"})
                http = HttpTransport(app, "demo-token-123456", allow_mcp=False)
                health = json.loads(http.handle("GET", "/health", {}, b"").body)
                self.assertIn("shared", health["read_only_libraries"])

    def test_backup_failure_keeps_old_db(self) -> None:
        from linkeemem.engine.capabilities.memory.providers import migrations
        with legacy_app(FIXTURE) as (app, data), patch.object(migrations, "backup", side_effect=OSError):
            path = data / "memory/storage/shared/memory.db"
            self.assertTrue(app.call_tool("memory_recall", {"query": "海星发布"})["results"])
            self.assertEqual(migrations.version_at(path), 0)
            self.assertIn("shared", migrations.read_only_libraries())
            with self.assertRaisesRegex(ValueError, "备份失败"):
                app.call_tool("memory_save", {"content": "不允许写入"})

    def test_legacy_fields(self) -> None:
        for fixture in FIXTURE.parent.glob("legacy_v*"):
            with self.subTest(version=fixture.name), legacy_app(fixture) as (app, _):
                cases = (
                    ("memory_recall", {"query": "海星发布"}, "profile count results hasMore topK"),
                    ("memory_brief", {}, "profile count results hasMore limit kinds"),
                    ("device_list", {}, "profile count items"),
                    ("shortcut_list", {}, "items total"),
                    ("dream_status", {}, "enabled configured idleSeconds accumulateRounds accumulateMaxChars "
                     "intervalSeconds pendingSessions pendingMaterials lastRunAt running"),
                    ("evolution_status", {}, "experiences shortcuts llmConfigured modelMode lastModelError "
                     "dataDir capabilities accumulateRounds historyThreshold dream profile shared product"),
                    ("memory_save", {"content": "虚构的云海值班表"}, "id scope kind profile agent person layer origin"),
                )
                for name, args, fields in cases:
                    result = app.call_tool(name, args)
                    self.assertLessEqual(set(fields.split()), result.keys(), name)
                    if "results" in result:
                        self.assertTrue(result["results"])
                        for hit in result["results"]:
                            self.assertLessEqual(HIT, hit.keys())
                item = app.call_tool("memory_get", {"id": "0" * 31 + "1"})
                self.assertLessEqual({"id", "found", "item"}, item.keys())
                self.assertTrue(item["found"])
                self.assertLessEqual(HIT | {"status", "supersedes"}, item["item"].keys())

    def test_recall_snapshot(self) -> None:
        snapshot = json.loads((FIXTURE / "recall_snapshot.json").read_bytes())
        self.assertEqual(len(snapshot), 10)
        for fixture in FIXTURE.parent.glob("legacy_v*"):
            with legacy_app(fixture) as (app, _):
                for query, expected in snapshot.items():
                    with self.subTest(version=fixture.name, query=query):
                        result = app.call_tool("memory_recall", {"query": query})
                        self.assertEqual([r["id"] for r in result["results"]], expected)
