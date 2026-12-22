"""在磁盘上用 C1 表结构构造旧库，检查 C2 只读兼容、升级与回滚。"""
from __future__ import annotations

import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, MemoryDraft, store
from linkeemem.core.ingest import insert, prepare
from linkeemem.core.remember import remember
from linkeemem.core.search_text import index_terms


class C2UpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "memory/storage/shared/core.db"
        self.path.parent.mkdir(parents=True)
        self.core = Core(self.path)
        # 保持 C1 写连接存活，已提交的片段、向量和记忆仍在 WAL 中。
        db = self.enterContext(closing(sqlite3.connect(self.path)))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("BEGIN")
        store._create_v1(db)
        store._segments_v2(db)
        db.execute("UPDATE schema_meta SET value='2' WHERE key='core_version'")
        db.execute("INSERT INTO schema_meta VALUES ('revision','7')")
        rows, rejected, _ = prepare([{
            "type": "note", "timestamp": "2026-01-01", "data": {"text": "北湖仓库已签收"},
            "anchors": [{"kind": "order_id", "value": "WX0012"}],
        }], person="tester", words=({"term": "北湖仓库"},))
        self.assertFalse(rejected)
        self.sid, = insert(db, rows)
        db.execute("INSERT INTO segment_vec VALUES (?,'fake:test',2,?,0)", (self.sid, struct.pack("<2f", 1, 0)))
        draft = MemoryDraft("交接人是小林", person="tester", evidence=(self.sid,))
        self.mid = remember(db, draft, deduplicate=True)[0]
        db.execute("UPDATE memories SET terms=''")  # C1 保存记忆时未生成全文索引词。
        db.commit()
        self.original = self.snapshot(self.path)

    def backups(self) -> list[Path]:
        return list((self.root / "backup").glob("*-core-v2/shared/core.db"))

    def snapshot(self, path: Path) -> dict:
        with store.Store(path).read() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            tables = ("schema_meta", "memories", "sources", "segments", "segment_vec", "evidence")
            rows = {name: [tuple(r) for r in db.execute(f"SELECT * FROM {name} ORDER BY rowid")] for name in tables}
            rows["schema"] = [tuple(r) for r in db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY name")]
            return rows

    def assert_searchable(self, path: Path) -> None:
        core = Core(path)
        self.assertEqual(core.recall("交接人")["memories"][0]["id"], self.mid)
        self.assertEqual(core.recall("签收")["segments"][0]["id"], self.sid)
        hit = core.recall("WX0012")["memories"][0]
        self.assertEqual(hit["id"], self.mid)
        self.assertEqual(hit["evidenceIds"], [self.sid])
        self.assertEqual(hit["evidence"][0]["quote"], "北湖仓库已签收")

    def test_read_v2_does_not_upgrade_or_create_backup(self) -> None:
        self.assert_searchable(self.path)
        self.assertEqual(store.Store(self.path).version(), 2)
        self.assertEqual(self.snapshot(self.path), self.original)
        self.assertFalse((self.root / "backup").exists())

    def test_upgrade_preserves_wal_and_backfills_indexes_across_batches(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT INTO memories(id,text) VALUES (?,?)",
                           [(f"old{i}", f"历史记录 REF{i:04d}") for i in range(501)])
        before = self.snapshot(self.path)
        new, _ = self.core.remember(MemoryDraft("补录回执"))
        self.assertEqual(store.Store(self.path).version(), store.CORE_VERSION)
        backup, = self.backups()
        self.assertEqual(store.Store(backup).version(), 2)
        self.assertEqual(self.snapshot(backup), before)
        self.assertEqual(replace(self.core.get(self.mid), terms=""), Core(backup).get(self.mid))
        self.assert_searchable(backup)
        self.assert_searchable(self.path)
        after = self.snapshot(self.path)
        for table in ("sources", "segment_vec", "evidence"):
            self.assertEqual(after[table], before[table])
        # v6 给片段加了归档来源列，原有列的数据不变。
        with closing(sqlite3.connect(self.path)) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(segments)")]
        keep = [i for i, name in enumerate(columns) if name != "archived_by"]
        self.assertEqual([[row[i] for i in keep] for row in after["segments"]],
                         [[row[i] for i in keep] for row in before["segments"]])
        self.assertEqual(dict(after["schema_meta"])["revision"], "8")
        with store.Store(self.path).read() as db:
            rows = db.execute("SELECT text,terms FROM memories").fetchall()
            self.assertEqual(len(rows), 503)
            self.assertTrue(all(terms == index_terms(text) for text, terms in rows))
            self.assertEqual(db.execute("SELECT count(*) FROM memory_vec").fetchone()[0], 0)
            anchors = {tuple(row) for row in db.execute("SELECT segment_id,kind,value FROM segment_anchors")}
            self.assertEqual(anchors, {(self.sid, "order_id", "WX0012"), (self.sid, "term", "北湖仓库")})
            for query, target in (("交接", self.mid), ("ref0500", "old500"), ("补录", new)):
                matches = db.execute("""SELECT id FROM memories JOIN memories_fts f ON f.rowid=memories.rowid
                                        WHERE memories_fts MATCH ?""", (query,))
                self.assertEqual([row[0] for row in matches], [target])
        self.core.remember(MemoryDraft("再次写入"))
        self.assertEqual(self.backups(), [backup])

    def test_failure_after_ddl_rolls_back_indexes_and_terms_then_retries(self) -> None:
        migrate = store._recall_v3

        def fail_after_indexes(db: sqlite3.Connection) -> None:
            migrate(db)
            self.assertTrue(db.execute("SELECT terms FROM memories").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM segment_anchors").fetchone()[0], 2)
            raise sqlite3.OperationalError("模拟索引写入失败")

        with patch.object(store, "_recall_v3", fail_after_indexes), self.assertRaisesRegex(
                sqlite3.OperationalError, "模拟索引写入失败"):
            self.core.remember(MemoryDraft("不能留下"))
        self.assertEqual(self.snapshot(self.path), self.original)
        backup, = self.backups()
        self.assertEqual(self.snapshot(backup), self.original)
        self.assert_searchable(self.path)
        self.core.remember(MemoryDraft("允许重试"))
        self.assertEqual(store.Store(self.path).version(), store.CORE_VERSION)
        self.assert_searchable(self.path)

    def test_first_request_and_upgrade_are_one_transaction(self) -> None:
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.core.remember(MemoryDraft("错误引用", person="tester", evidence=("seg_missing",)))
        self.assertEqual(self.snapshot(self.path), self.original)
        backup, = self.backups()
        self.assertEqual(self.snapshot(backup), self.original)
        self.assert_searchable(self.path)

    def test_backup_failure_leaves_v2_untouched(self) -> None:
        (self.root / "backup").touch()
        with self.assertRaisesRegex(ValueError, "备份"):
            self.core.remember(MemoryDraft("不可写"))
        self.assertEqual(self.snapshot(self.path), self.original)
        self.assert_searchable(self.path)
