"""存储后端契约测试：同一套行为用例对每个后端跑。

SQLite 默认运行；PostgreSQL 需要设置 LINKEE_TEST_DATABASE_URL（例如 postgresql://user:pass@host/db）
才会执行，未设置时跳过。
"""
from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path

from linkeemem.core.scope import Scope
from linkeemem.core.storage_sqlite import SqliteBackend


class StorageContract:
    """混入到各后端测试类；子类实现 make_backend()。"""

    backend: object

    def make_backend(self, tmp: Path):
        raise NotImplementedError

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = self.make_backend(Path(self.tmp.name))
        self.scope = Scope({})

    def _memory(self, text: str, **extra) -> str:
        return self.backend.memory.insert({"text": text, "person": "甲", "project": "望舒", **extra})

    def test_memory_get_candidates_page_and_transaction(self) -> None:
        first = self._memory("报销单需要附发票")
        second = self._memory("周报用 Word 写")
        store = self.backend.memory
        self.assertEqual(store.get(first)["content"], "报销单需要附发票")
        self.assertIsNone(store.get("missing"))
        self.assertEqual([h["id"] for h in store.candidates(self.scope, ["报销"], 10)], [first])
        self.assertEqual(store.candidates(self.scope, ["完全不相关的词"], 10), [])
        page = store.page(self.scope, 1)
        rest = store.page(self.scope, 1, cursor="1")
        self.assertEqual(len(page), 1)
        self.assertEqual(len(rest), 1)
        self.assertNotEqual(page[0]["id"], rest[0]["id"])
        with store.transaction() as db:
            db.execute("SELECT count(*) FROM memories")

    def test_text_index_search_update_delete(self) -> None:
        first = self._memory("报销单需要附发票")
        second = self._memory("周报用 Word 写")
        text = self.backend.text
        self.assertEqual([f[0] for f in text.search(self.scope, ["报销"], 10)], [first])
        text.update(second, "周报 word")
        self.assertEqual([f[0] for f in text.search(self.scope, ["word"], 10)], [second])
        text.delete(first)
        self.assertEqual(text.search(self.scope, ["报销"], 10), [])
        self.assertIsNotNone(self.backend.memory.get(first))

    def test_vector_index_upsert_search_delete(self) -> None:
        first = self._memory("报销单需要附发票")
        second = self._memory("周报用 Word 写")
        vec = self.backend.vector
        vec.upsert(first, [1.0, 0.0, 0.0])
        vec.upsert(second, [0.0, 1.0, 0.0])
        got = vec.search(self.scope, [1.0, 0.0, 0.0], 5)
        self.assertEqual([g[0] for g in got], [first])
        self.assertGreater(got[0][1], 0.99)
        vec.upsert(first, [0.0, 0.0, 1.0])
        self.assertEqual(vec.search(self.scope, [1.0, 0.0, 0.0], 5), [])
        vec.delete([first, second])
        self.assertEqual(vec.search(self.scope, [0.0, 1.0, 0.0], 5), [])

    def test_task_queue_claim_complete_fail_and_retry(self) -> None:
        tasks = self.backend.tasks
        a = tasks.enqueue("dream", "r1", {"n": 1})
        tasks.enqueue("graph", "r2")
        claimed = tasks.claim("w1", ["dream"], 60)
        self.assertEqual([c["id"] for c in claimed], [a])
        self.assertEqual(claimed[0]["payload"], {"n": 1})
        self.assertEqual(tasks.claim("w2", ["dream"], 60), [])
        tasks.fail(a, "w1", retry_after_seconds=0)
        again = tasks.claim("w2", ["dream"], 60)
        self.assertEqual([c["id"] for c in again], [a])
        self.assertEqual(again[0]["attempts"], 2)
        tasks.complete(a, "w2")
        self.assertEqual(tasks.claim("w2", ["dream"], 60), [])
        self.assertEqual(len(tasks.claim("w3", ["graph"], 60)), 1)

    def test_lease_conflict_renew_release(self) -> None:
        with self.backend.memory.transaction() as conn:
            lease = self.backend.lease(conn)
            self.assertTrue(lease.acquire("tidy", "a", 60))
            self.assertFalse(lease.acquire("tidy", "b", 60))
            self.assertEqual(lease.holder("tidy"), "a")
            self.assertTrue(lease.renew("tidy", "a", 60))
            self.assertFalse(lease.renew("tidy", "b", 60))
            lease.release("tidy", "a")
            self.assertEqual(lease.holder("tidy"), "")
            self.assertTrue(lease.acquire("tidy", "b", 60))

    def test_outbox_add_claim_retry_done(self) -> None:
        with self.backend.memory.transaction() as conn:
            box = self.backend.outbox(conn)
            box.add(conn, "vector", "m1", {"vec": [1, 2]})
            box.add(conn, "graph", "m1", {"op": "upsert"})
        with self.backend.memory.transaction() as conn:
            box = self.backend.outbox(conn)
            claimed = box.claim("w1", 10, 60)
            self.assertEqual({c["kind"] for c in claimed}, {"vector", "graph"})
            self.assertEqual(box.claim("w2", 10, 60), [])
            box.retry(claimed[0]["id"], 3600, "boom")
            self.assertEqual(box.claim("w2", 10, 60), [])
            box.retry(claimed[0]["id"], 0, "boom")
            again = box.claim("w2", 10, 60)
            self.assertEqual([x["id"] for x in again], [claimed[0]["id"]])
            self.assertEqual(again[0]["attempts"], 2)
            for item in claimed + again:
                box.done(item["id"])
            self.assertEqual(box.claim("w3", 10, 60), [])

    def test_blob_store_roundtrip_and_path_guard(self) -> None:
        blobs = self.backend.blobs
        blobs.put("docs/a.txt", b"hello")
        self.assertEqual(blobs.get("docs/a.txt"), b"hello")
        blobs.delete("docs/a.txt")
        with self.assertRaises(FileNotFoundError):
            blobs.get("docs/a.txt")
        for bad in ("../x", "/abs/x", "a/../../x", ""):
            with self.assertRaises(ValueError):
                blobs.put(bad, b"x")


class SqliteContractTests(StorageContract, unittest.TestCase):
    def make_backend(self, tmp: Path):
        return SqliteBackend(tmp / "core.db", blob_root=tmp / "blobs", vector_model="m1")


_PG_DSN = os.environ.get("LINKEE_TEST_DATABASE_URL", "").strip()


@unittest.skipUnless(_PG_DSN, "需要设置 LINKEE_TEST_DATABASE_URL 才会运行 PostgreSQL 契约测试")
class PostgresContractTests(StorageContract, unittest.TestCase):
    def make_backend(self, tmp: Path):
        from linkeemem.core.storage_postgres import PostgresBackend

        schema = f"lk_test_{uuid.uuid4().hex[:12]}"
        backend = PostgresBackend(_PG_DSN, schema=schema, blob_root=tmp / "blobs", vector_model="m1")

        def drop() -> None:
            with backend.transaction() as conn:
                conn.execute(f"DROP SCHEMA {schema} CASCADE")

        self.addCleanup(drop)
        return backend


if __name__ == "__main__":
    unittest.main()
