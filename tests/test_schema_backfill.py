"""schema 回填的代价与正确性：IS NULL 扫描走部分索引，老库行照常回填。"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore


def run(coro):
    return asyncio.run(coro)


def plan_for(db_path, sql):
    with closing(sqlite3.connect(db_path)) as conn:
        return " ".join(str(row) for row in conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall())


class SchemaBackfillTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self._tmp.name) / "memory.db"

    def tearDown(self):
        self._tmp.cleanup()

    def store(self):
        return SQLiteMemoryStore(db_path=self.path)

    def test_the_null_backfill_scans_use_the_partial_indexes(self):
        store = self.store()
        for index in range(5):
            run(store.save(f"回填索引检查条目 {index}", scope="profile", profile="shared"))
        for sql, index in (
            ("SELECT id, metadata, created_at FROM memory_v2 WHERE occurred_at IS NULL", "idx_mem2_occurred_null"),
            ("SELECT id, content, metadata FROM memory_v2 WHERE terms IS NULL", "idx_mem2_terms_null"),
        ):
            with self.subTest(sql=sql):
                self.assertIn(index, plan_for(self.path, sql))

    def test_the_partial_indexes_exist(self):
        self.store()
        with closing(sqlite3.connect(self.path)) as conn:
            names = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )}
        self.assertIn("idx_mem2_occurred_null", names)
        self.assertIn("idx_mem2_terms_null", names)

    def test_legacy_rows_are_still_backfilled_on_open(self):
        store = self.store()
        run(store.save("新写入的行", scope="profile", profile="shared"))
        # A row shaped like an older database: the derived columns are NULL.
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO memory_v2 (id, scope, profile, session_id, kind, status, content, metadata, "
                "embedding, created_at, updated_at, archived_at) "
                "VALUES ('legacy-1', 'profile', 'shared', NULL, 'fact', 'active', '老库遗留的行', '{}', "
                "NULL, 1700000000.0, 1700000000.0, NULL)"
            )
        reopened = self.store()  # reopen runs the upgrade again
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                "SELECT occurred_at, terms, person, layer, content_key FROM memory_v2 WHERE id='legacy-1'"
            ).fetchone()
        self.assertIsNotNone(row[0])
        self.assertIsNotNone(row[1])
        self.assertIsNone(row[2])  # no owner in the metadata
        hits = run(reopened.recall("老库遗留", profile="shared"))
        self.assertTrue(any(str(hit.content) == "老库遗留的行" for hit in hits))

    def test_reopening_a_clean_database_backfills_nothing(self):
        store = self.store()
        run(store.save("干净库条目", scope="profile", profile="shared"))
        self.store()  # reopen
        with closing(sqlite3.connect(self.path)) as conn:
            for sql in (
                "SELECT count(*) FROM memory_v2 WHERE occurred_at IS NULL",
                "SELECT count(*) FROM memory_v2 WHERE terms IS NULL",
            ):
                self.assertEqual(conn.execute(sql).fetchone()[0], 0, sql)


if __name__ == "__main__":
    unittest.main()
