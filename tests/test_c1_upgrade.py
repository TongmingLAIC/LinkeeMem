"""从 C0 升级时先备份再变更，读请求不迁移。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from linkeemem.core import Core, MemoryDraft
from linkeemem.core.store import CORE_VERSION, Store, _create_v1


class UpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "memory/storage/shared/core.db"
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            _create_v1(db)
            db.execute("INSERT INTO memories(id,text,public_kind) VALUES('original','初版记忆','fact')")
            db.execute("INSERT INTO schema_meta VALUES('revision','7')")
        self.core = Core(self.path)

    def backups(self) -> list[Path]:
        return list((self.root / "backup").glob("*/shared/core.db"))

    def test_read_keeps_v1_first_write_preserves_uncheckpointed_content(self) -> None:
        self.assertEqual(self.core.get("original").text, "初版记忆")
        self.assertEqual(self.core.evidence("original"), [])
        self.assertIsNone(self.core.segment("seg_unknown"))
        self.assertEqual(Store(self.path).version(), 1)
        self.assertEqual(self.backups(), [])
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("INSERT INTO memories(id,text,public_kind) VALUES('recent','刚记下的','fact')")
            writer.commit()
            mid, _ = self.core.remember(MemoryDraft("新版记忆"))
        backup, = self.backups()
        self.assertEqual(Store(backup).version(), 1)
        self.assertEqual(Core(backup).get("recent").text, "刚记下的")
        self.assertIsNone(Core(backup).get(mid))
        self.assertEqual(Store(self.path).version(), CORE_VERSION)
        self.assertEqual(self.core.get("original").text, "初版记忆")
        self.assertEqual(self.core.get("recent").text, "刚记下的")
        with Store(self.path).read() as db:
            self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='revision'").fetchone()[0], "8")
        self.core.remember(MemoryDraft("下一条"))
        self.assertEqual(self.backups(), [backup])

    def test_failed_backup_is_read_only_and_retry_succeeds(self) -> None:
        (self.root / "backup").touch()
        with self.assertRaisesRegex(ValueError, "备份"):
            self.core.remember(MemoryDraft("未写入"))
        self.assertEqual(Store(self.path).version(), 1)
        self.assertEqual(self.core.get("original").text, "初版记忆")
        (self.root / "backup").unlink()
        self.core.remember(MemoryDraft("允许重试"))
        self.assertEqual(Store(self.path).version(), CORE_VERSION)

    def test_schema_and_request_rollback_together(self) -> None:
        with patch("linkeemem.core.search_text.create_index", side_effect=sqlite3.OperationalError("模拟失败")):
            with self.assertRaises(sqlite3.OperationalError):
                self.core.remember(MemoryDraft("失败"))
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.core.remember(MemoryDraft("坏的引用", evidence=("seg_missing",)))
        self.assertEqual(Store(self.path).version(), 1)
        with Store(self.path).read() as db:
            self.assertFalse(db.execute("SELECT name FROM sqlite_schema WHERE name='sources'").fetchall())
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 1)
        self.assertTrue(all(Store(file).version() == 1 for file in self.backups()))

    def test_only_one_upgrade_for_concurrent_writers(self) -> None:
        with ThreadPoolExecutor(max_workers=12) as pool:
            rows = list(pool.map(lambda i: Core(self.path).remember(MemoryDraft(f"保存第 {i} 条")), range(12)))
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(len({mid for mid, _ in rows}), 12)
        with Store(self.path).read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 13)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
