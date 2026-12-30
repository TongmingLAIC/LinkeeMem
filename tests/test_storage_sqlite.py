"""SQLite 适配器：MemoryStore、TextIndex、VectorIndex、TaskQueue、BlobStore。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from linkeemem.core import Core, MemoryDraft
from linkeemem.core.scope import Scope
from linkeemem.core.storage_sqlite import SqliteBackend, SqliteBlobStore


class SqliteBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        path = root / "core.db"
        core = Core(path)
        self.first = core.remember(MemoryDraft("报销单需要附发票", kind="fact", person="甲", project="望舒"))[0]
        self.second = core.remember(MemoryDraft("周报用 Word 写", kind="preference", person="甲", project="望舒"))[0]
        self.backend = SqliteBackend(path, blob_root=root / "blobs", vector_model="m1")
        self.scope = Scope({})

    def test_memory_store_get_candidates_page_and_transaction(self) -> None:
        store = self.backend.memory
        item = store.get(self.first)
        self.assertEqual(item["content"], "报销单需要附发票")
        self.assertIsNone(store.get("missing"))
        hits = store.candidates(self.scope, ["报销"], 10)
        self.assertEqual([h["id"] for h in hits], [self.first])
        self.assertEqual(store.candidates(self.scope, ["完全不相关的词"], 10), [])
        page = store.page(self.scope, 1)
        self.assertEqual(len(page), 1)
        rest = store.page(self.scope, 1, cursor="1")
        self.assertEqual(len(rest), 1)
        self.assertNotEqual(page[0]["id"], rest[0]["id"])
        with store.transaction() as db:
            count = db.execute("SELECT count(*) FROM memories").fetchone()[0]
        self.assertEqual(count, 2)
        self.assertEqual(self.backend.capabilities().name, "sqlite")

    def test_text_index_search_update_delete(self) -> None:
        text = self.backend.text
        found = text.search(self.scope, ["报销"], 10)
        self.assertEqual([f[0] for f in found], [self.first])
        text.update(self.second, "周报 word")
        self.assertEqual([f[0] for f in text.search(self.scope, ["word"], 10)], [self.second])
        text.delete(self.first)
        self.assertEqual(text.search(self.scope, ["报销"], 10), [])
        # 只删索引，不动记忆本身。
        self.assertIsNotNone(self.backend.memory.get(self.first))

    def test_vector_index_upsert_search_delete(self) -> None:
        vec = self.backend.vector
        vec.upsert(self.first, [1.0, 0.0, 0.0])
        vec.upsert(self.second, [0.0, 1.0, 0.0])
        got = vec.search(self.scope, [1.0, 0.0, 0.0], 5)
        self.assertEqual([g[0] for g in got], [self.first])
        self.assertGreater(got[0][1], 0.99)
        vec.upsert(self.first, [0.0, 0.0, 1.0])
        self.assertEqual(vec.search(self.scope, [1.0, 0.0, 0.0], 5), [])
        vec.delete([self.first, self.second])
        self.assertEqual(vec.search(self.scope, [0.0, 1.0, 0.0], 5), [])

    def test_task_queue_enqueue_claim_complete_fail_and_reclaim(self) -> None:
        tasks = self.backend.tasks
        a = tasks.enqueue("dream", "r1", {"n": 1})
        tasks.enqueue("graph", "r2")
        claimed = tasks.claim("w1", ["dream"], 60)
        self.assertEqual([c["id"] for c in claimed], [a])
        self.assertEqual(claimed[0]["payload"], {"n": 1})
        # 已被租用，别人拿不到。
        self.assertEqual(tasks.claim("w2", ["dream"], 60), [])
        tasks.fail(a, "w1", retry_after_seconds=3600)
        self.assertEqual(tasks.claim("w2", ["dream"], 60), [])
        with self.backend.memory.transaction() as db:
            db.execute("UPDATE tasks SET next_at='' WHERE id=?", (a,))
        again = tasks.claim("w2", ["dream"], 60)
        self.assertEqual([c["id"] for c in again], [a])
        self.assertEqual(again[0]["attempts"], 2)
        # 租约到期可被回收。
        with self.backend.memory.transaction() as db:
            db.execute("UPDATE tasks SET claimed_until='2000-01-01T00:00:00+00:00' WHERE id=?", (a,))
        self.assertEqual(tasks.reclaim_expired(), 1)
        self.assertEqual(len(tasks.claim("w3", ["dream"], 60)), 1)
        tasks.complete(a, "w3")
        self.assertEqual(tasks.claim("w3", ["dream"], 60), [])
        self.assertEqual(len(tasks.claim("w3", ["graph"], 60)), 1)

    def test_blob_store_roundtrip_and_path_guard(self) -> None:
        blobs: SqliteBlobStore = self.backend.blobs
        blobs.put("docs/a.txt", b"hello")
        self.assertEqual(blobs.get("docs/a.txt"), b"hello")
        blobs.delete("docs/a.txt")
        with self.assertRaises(FileNotFoundError):
            blobs.get("docs/a.txt")
        for bad in ("../x", "/abs/x", "a/../../x", ""):
            with self.assertRaises(ValueError):
                blobs.put(bad, b"x")


if __name__ == "__main__":
    unittest.main()
