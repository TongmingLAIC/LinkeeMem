"""旧库迁移脚本：在夹具副本上验证映射、备份、对账和单向标记。"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

import migrate_core  # noqa: E402
from linkeemem.core import Core  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "legacy_v0" / "data" / "memory" / "storage" / "shared"


class MigrateCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "shared"
        shutil.copytree(FIXTURE, self.folder)
        for sidecar in self.folder.glob("memory.db-*"):
            sidecar.unlink()

    def test_migrate_fixture_library_and_reconcile(self) -> None:
        report = migrate_core.migrate_library(self.folder)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["legacy_total"], 40)
        self.assertEqual(report["memories"], 34)
        self.assertEqual(report["summaries"], 6)
        self.assertEqual(report["graph_edges"], 10)
        self.assertEqual(report["docs"], 3)
        check = report["reconcile"]
        self.assertTrue(check["ok"])
        self.assertEqual(check["legacy_memories"], 34)
        self.assertEqual(check["core_memories"], 34 + 10)
        self.assertEqual(check["missing_count"], 0)

        core_db = self.folder / "core.db"
        self.assertTrue(core_db.exists())
        self.assertFalse((self.folder / "memory.db").exists())
        migrated = self.folder / "memory.db.migrated"
        self.assertTrue(migrated.exists())
        self.assertTrue(Path(report["backup"]).exists())
        with closing(sqlite3.connect(migrated)) as db:
            meta = dict(db.execute("SELECT key, value FROM schema_meta"))
        self.assertEqual(meta["mode"], "legacy-migrated")
        with closing(sqlite3.connect(core_db)) as db:
            meta = dict(db.execute("SELECT key, value FROM schema_meta"))
            kinds = dict(db.execute("SELECT public_kind, count(*) FROM memories WHERE id NOT LIKE 'mem_%' GROUP BY 1"))
            legacy = db.execute("SELECT id, kind, public_kind, text, metadata FROM memories WHERE id='00000000000000000000000000000003'").fetchone()
            workflow = db.execute("SELECT kind, public_kind FROM memories WHERE id='00000000000000000000000000000004'").fetchone()
            skill = db.execute("SELECT kind, public_kind FROM memories WHERE id='00000000000000000000000000000006'").fetchone()
            experience = db.execute("SELECT kind, public_kind FROM memories WHERE id='00000000000000000000000000000013'").fetchone()
            segments = dict(db.execute("SELECT kind, count(*) FROM segments GROUP BY 1"))
            entities = db.execute("SELECT count(*) FROM entities WHERE kind='entity'").fetchone()[0]
            graph = db.execute("SELECT subject, metadata FROM memories WHERE id LIKE 'mem_%' ORDER BY subject LIMIT 1").fetchone()
        self.assertEqual(meta["migrated_from"], "memory.db")
        self.assertEqual(kinds, {"fact": 6, "preference": 6, "decision": 6, "workflow": 6, "skill": 6, "experience": 4})
        self.assertEqual(legacy[0], "00000000000000000000000000000003")
        self.assertEqual(legacy[2], "decision")
        self.assertIn("验收改到周三", legacy[3])
        self.assertIn("layer", json.loads(legacy[4]))
        self.assertEqual(tuple(workflow), ("rule", "workflow"))
        self.assertEqual(tuple(skill), ("procedure", "skill"))
        self.assertEqual(tuple(experience), ("procedure", "experience"))
        self.assertEqual(segments.get("summary"), 6)
        self.assertEqual(segments.get("doc"), 3)
        self.assertEqual(entities, 11)
        self.assertEqual(graph[0], "设备0")
        self.assertEqual(json.loads(graph[1])["object"], "北区")
        self.assertEqual(json.loads(graph[1])["relation"], "位于")

        # 迁移后的库可以按核心读取。
        core = Core(core_db)
        found = core.recall("海星发布", {"include_team": True, "member_persons": ["tester"]}, 4000, top_k=5)
        self.assertGreaterEqual(found["count"], 1)
        graph_found = core.recall("设备0 北区", {"include_team": True}, 4000, top_k=5)
        self.assertGreaterEqual(graph_found["count"], 1)

        # 重复迁移被拒绝。
        again = migrate_core.migrate_library(self.folder)
        self.assertFalse(again["ok"])
        # 旧库已改名，重复运行找不到 memory.db；若放回旧库也会因 core.db 已存在被拒。
        shutil.copyfile(migrated, self.folder / "memory.db")
        refused = migrate_core.migrate_library(self.folder)
        self.assertFalse(refused["ok"])
        self.assertIn("core.db 已存在", refused["error"])

    def test_dry_run_writes_nothing(self) -> None:
        report = migrate_core.migrate_library(self.folder, dry_run=True)
        self.assertTrue(report["ok"])
        self.assertEqual(report["memories"], 34)
        self.assertFalse((self.folder / "core.db").exists())
        self.assertTrue((self.folder / "memory.db").exists())
        self.assertFalse((self.folder / "backups").exists())

    def test_missing_library_and_corrupt_graph(self) -> None:
        empty = self.folder.parent / "empty"
        empty.mkdir()
        report = migrate_core.migrate_library(empty)
        self.assertFalse(report["ok"])
        (self.folder / "graph.json").write_text("{bad", encoding="utf-8")
        report = migrate_core.migrate_library(self.folder)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["graph_edges"], 0)
        self.assertTrue(any("graph.json" in note for note in report["notes"]))


if __name__ == "__main__":
    unittest.main()
