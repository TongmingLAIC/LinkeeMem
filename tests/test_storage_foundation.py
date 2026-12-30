"""阶段 0 存储地基：Scope 方言接口、Lease、Outbox。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from linkeemem.core.coordination import SqliteLease, SqliteOutbox
from linkeemem.core.dialect import SQLITE, SqliteDialect
from linkeemem.core.scope import Scope


class _FakeDialect(SqliteDialect):
    """所有时间条件都换成固定写法，用来确认 Scope 走方言而不是写死 SQLite。"""

    name = "fake"

    def time_gt(self, a: str, b: str) -> str:
        return f"GT({a},{b})"

    def time_lte(self, a: str, b: str) -> str:
        return f"LTE({a},{b})"

    def time_after_now(self, column: str) -> str:
        return f"AFTER_NOW({column})"

    def time_between(self, column: str) -> str:
        return f"BETWEEN3({column})"


class ScopeTests(unittest.TestCase):
    def test_scope_sql_matches_current_sqlite_behaviour(self) -> None:
        sql, bind = Scope({"kinds": ["fact"], "between": ("2026-01-01", "2026-02-01")}).sql()
        self.assertIn("m.kind", sql)
        self.assertIn("BETWEEN ? AND ?", sql)
        self.assertIn("julianday(m.valid_to)>julianday('now')", sql)
        self.assertEqual(bind, ["profile", "global", "fact", "2026-01-01", "2026-02-01"])

    def test_scope_uses_the_given_dialect(self) -> None:
        fake = _FakeDialect()
        sql, _ = Scope({"as_of": "2025-01-01", "between": ("2025-01-01", "2025-02-01")}).sql(fake)
        self.assertIn("LTE(", sql)
        self.assertIn("GT(m.valid_to,?)", sql)
        self.assertIn("BETWEEN3(", sql)
        self.assertNotIn("julianday", sql)
        segment_sql, _ = Scope({}, segment=True).sql(fake)
        self.assertIn("AFTER_NOW(s.expires_at)", segment_sql)

    def test_postgres_dialect_uses_percent_placeholders_and_casts(self) -> None:
        from linkeemem.core.dialect import POSTGRES

        sql, bind = Scope({"device_id": "d1", "between": ("2026-01-01", "2026-02-01")}).sql(POSTGRES)
        self.assertNotIn("?", sql)
        self.assertIn("::timestamptz", sql)
        self.assertIn("%s", sql)
        self.assertEqual(bind[-2:], ["2026-01-01", "2026-02-01"])

    def test_scope_rejects_bad_between(self) -> None:
        with self.assertRaises(ValueError):
            Scope({"between": ("2025-01-01",)}).sql()
        with self.assertRaises(ValueError):
            Scope({"scope_filter": ["profile", "bad"]}).sql()


class LeaseTests(unittest.TestCase):
    def test_acquire_conflict_expiry_and_release(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db, db:
            lease = SqliteLease(db)
            self.assertTrue(lease.acquire("tidy", "a", 60))
            self.assertFalse(lease.acquire("tidy", "b", 60))
            self.assertEqual(lease.holder("tidy"), "a")
            self.assertTrue(lease.renew("tidy", "a", 60))
            self.assertFalse(lease.renew("tidy", "b", 60))
            # 过期后别的实例可以接手。
            db.execute("UPDATE leases SET expires_at='2000-01-01T00:00:00+00:00' WHERE name='tidy'")
            self.assertEqual(lease.holder("tidy"), "")
            self.assertTrue(lease.acquire("tidy", "b", 60))
            lease.release("tidy", "a")  # 不是持有者，不生效
            self.assertEqual(lease.holder("tidy"), "b")
            lease.release("tidy", "b")
            self.assertTrue(lease.acquire("tidy", "a", 60))


class OutboxTests(unittest.TestCase):
    def test_add_claim_retry_done_and_lease_reclaim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "outbox.db"
            with closing(sqlite3.connect(path)) as first, first:
                box = SqliteOutbox(first)
                box.add(first, "vector", "m1", {"vec": [1, 2]})
                box.add(first, "graph", "m1", {"op": "upsert"})
                claimed = box.claim("w1", 10, 60)
                self.assertEqual(len(claimed), 2)
                self.assertEqual({c["kind"] for c in claimed}, {"vector", "graph"})
                # 已被认领且租约未过期，别的实例拿不到。
                self.assertEqual(box.claim("w2", 10, 60), [])
                # 退避中的任务不可认领，到期后可再认领，attempts 累加。
                box.retry(claimed[0]["id"], 3600, "boom")
                self.assertEqual(len(box.claim("w2", 10, 60)), 0)
                box.retry(claimed[0]["id"], 0, "boom")
                again = box.claim("w2", 10, 60)
                self.assertEqual([a["id"] for a in again], [claimed[0]["id"]])
                self.assertEqual(again[0]["attempts"], 2)
                # 租约过期的认领被回收。
                first.execute("UPDATE outbox SET claimed_until='2000-01-01T00:00:00+00:00'")
                reclaimed = box.claim("w3", 10, 60)
                self.assertEqual({c["id"] for c in reclaimed}, {c["id"] for c in claimed})
                for item in reclaimed:
                    box.done(item["id"])
                self.assertEqual(box.claim("w3", 10, 60), [])

    def test_add_joins_callers_transaction(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE business (id TEXT PRIMARY KEY)")
            SqliteOutbox(db)
            db.execute("BEGIN")
            db.execute("INSERT INTO business VALUES('m1')")
            SqliteOutbox(db).add(db, "vector", "m1", {})
            db.execute("ROLLBACK")
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
