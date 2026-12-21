"""C0 存储只接触独立临时目录，不加载产品服务。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from linkeemem.core.store import CORE_VERSION, Store


class CoreStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "合成库" / "core.db"
        self.store = Store(self.path)

    def test_lazy_read_and_first_write(self) -> None:
        self.assertEqual(self.store.version(), 0)
        with self.store.read() as db:
            self.assertIsNone(db)
        self.assertFalse(self.path.parent.exists())
        stamp = "2026-12-16T00:00:00Z"
        with self.store.write() as db:
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 1)
            self.assertIs(db.row_factory, sqlite3.Row)
            db.execute("INSERT INTO memories(id,text,recorded_at) VALUES ('a','合成记忆',?)", (stamp,))
            with self.store.read() as pending:
                self.assertIsNone(pending)
        self.assertEqual(self.store.version(), CORE_VERSION)
        with self.store.read() as db:
            self.assertIs(db.row_factory, sqlite3.Row)
            meta = dict(db.execute("SELECT * FROM schema_meta"))
            self.assertEqual((meta.pop("mode"), meta.pop("core_version")), ("core", str(CORE_VERSION)))
            self.assertEqual(meta, {"tidy_lease": '{"holder":"","expires_at":0}'})
            row = db.execute("SELECT * FROM memories").fetchone()
            self.assertEqual(row["recorded_at"], stamp)
            self.assertEqual(row["metadata"], "{}")
            self.assertEqual(row["confidence"], 1.0)
            for name in ("terms", "valid_to", "archived_at", "supersedes", "superseded_by"):
                self.assertEqual(row[name], "")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM memories")
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")

    def test_open_result_does_not_leave_first_write_in_wal(self) -> None:
        with self.store.write() as db:
            db.execute("INSERT INTO memories(id,text) VALUES ('a','正文')")
            pending = db.execute("SELECT * FROM memories")
        self.assertFalse(self.path.with_name("core.db-wal").exists())
        with self.assertRaises(sqlite3.ProgrammingError):
            pending.fetchone()
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT text FROM memories").fetchone()[0], "正文")

    def test_failed_first_write_and_failed_update_leave_no_partial_data(self) -> None:
        for first in (True, False):
            with self.subTest(first=first), self.assertRaises(sqlite3.IntegrityError):
                with self.store.write() as db:
                    db.execute("INSERT INTO memories(id,text) VALUES ('a','第一条')")
                    db.execute("INSERT INTO memories(id,text,confidence) VALUES ('b','第二条',2)")
            self.assertEqual(self.path.exists(), not first)
            with self.store.write() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)

    def test_reader_has_a_snapshot_without_blocking_a_writer(self) -> None:
        with self.store.write() as db:
            db.execute("INSERT INTO memories(id,text) VALUES ('a','初始值')")
        with self.store.read() as reader:
            with Store(self.path).write() as writer:
                self.assertIsNot(reader, writer)
                writer.execute("UPDATE memories SET text='更新值'")
                self.assertEqual(reader.execute("SELECT text FROM memories").fetchone()[0], "初始值")
            self.assertEqual(reader.execute("SELECT text FROM memories").fetchone()[0], "初始值")
        with self.store.read() as reader:
            self.assertEqual(reader.execute("SELECT text FROM memories").fetchone()[0], "更新值")

    def test_future_version_is_read_only(self) -> None:
        with self.store.write() as db:
            db.execute("INSERT INTO memories(id,text) VALUES ('a','旧字段')")
            db.execute("ALTER TABLE memories ADD COLUMN future_field TEXT")
            db.execute("UPDATE schema_meta SET value='99' WHERE key='core_version'")
        before = self.path.read_bytes()
        self.assertEqual(self.store.version(), 99)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT text FROM memories").fetchone()["text"], "旧字段")
        with self.assertRaisesRegex(ValueError, "core_version=99"):
            with self.store.write():
                self.fail("未来版本被允许写入")
        self.assertEqual(self.path.read_bytes(), before)

    def test_reject_invalid_or_foreign_files_without_modification(self) -> None:
        self.path.parent.mkdir()
        self.path.mkdir()
        with self.assertRaisesRegex(ValueError, "core.db"):
            self.store.version()
        self.path.rmdir()
        for payload in (b"", b"not sqlite"):
            self.path.write_bytes(payload)
            self._reject()
            self.path.unlink()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE other(id INTEGER)")
        self._reject()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT)")
            db.executemany("INSERT INTO schema_meta VALUES (?,?)", [("mode", "core"), ("core_version", "1")])
        self._reject()  # 只有标识，没有 memories 表。

    def test_reject_invalid_metadata(self) -> None:
        with self.store.write():
            pass
        for key, bad in (("core_version", "0"), ("core_version", "x"), ("mode", "legacy")):
            with self.subTest(key=key, value=bad):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE schema_meta SET value=? WHERE key=?", (bad, key))
                self._reject()
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE schema_meta SET value=? WHERE key=?",
                               ("core" if key == "mode" else str(CORE_VERSION), key))

    def _reject(self) -> None:
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.store.version()
        for open_db in (self.store.read, self.store.write):
            with self.assertRaises(ValueError):
                with open_db():
                    self.fail("打开了不兼容的核心库")
        self.assertEqual(self.path.read_bytes(), before)

    def test_legacy_marker_prevents_first_and_subsequent_writes(self) -> None:
        legacy = self.path.with_name("memory.db")
        legacy.parent.mkdir()
        for first in (True, False):
            legacy.write_bytes(b"legacy")
            self.assertEqual(self.store.version(), 0 if first else CORE_VERSION)
            if first:
                with self.assertRaisesRegex(ValueError, "legacy"):
                    with self.store.read():
                        self.fail("旧库不可当作空核心库")
            else:
                with self.store.read() as reader:
                    self.assertIsNotNone(reader)
            with self.assertRaisesRegex(ValueError, "memory.db"):
                with self.store.write():
                    self.fail("已有旧库时不允许写入")
            self.assertEqual(legacy.read_bytes(), b"legacy")
            self.assertEqual(self.path.exists(), not first)
            legacy.unlink()
            with self.store.write():
                pass

    def test_writers_share_one_lock_across_store_instances(self) -> None:
        ready = Barrier(16, timeout=20)

        def insert(i: int) -> None:
            ready.wait()
            with Store(self.path).write() as db:
                n = db.execute("SELECT count(*) FROM memories").fetchone()[0]
                db.execute("INSERT INTO memories(id,text) VALUES (?,?)", (str(n), f"合成{i}"))

        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(insert, range(16)))
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 16)

    def test_legacy_schema_lock_is_held_across_processes(self) -> None:
        # 从另一个进程尝试旧引擎的建库锁，检查首次写入时确实互斥，完成后能释放。
        code = """
from filelock import FileLock, Timeout
import sys
try:
    with FileLock(sys.argv[1], timeout=0):
        print("free")
except Timeout:
    print("busy")
"""
        def probe() -> str:
            return subprocess.check_output(
                [sys.executable, "-I", "-B", "-c", code, str(self.path.with_name("memory.db.schema.lock"))],
                cwd=self.path.parent, timeout=20, text=True,
                env={k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH") if k in os.environ},
            ).strip()

        with self.store.write():
            self.assertEqual(probe(), "busy")
        self.assertEqual(probe(), "free")
