"""向量缓存不保存正文或可见性结论，归档和授权变更立即生效。"""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_hybrid_recall import FakeEmbedder, SQLiteMemoryStore


class VectorSnapshotTests(unittest.TestCase):
    def test_visibility_archive_and_insert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteMemoryStore(db_path=Path(tmp) / "memory.db", embedding=FakeEmbedder())
            ids = asyncio.run(store.save_many([
                (f"运动 {i}", "preference" if i % 2 else "fact", {"person": f"owner{i % 3}"})
                for i in range(120)
            ], profile="shared"))

            def read(person: str, kind: str) -> list[str]:
                return [r.id for r in asyncio.run(store.recall(
                    "健身", profile="shared", member_persons=[person], kinds=[kind], top_k=100,
                ))]

            for person in ("owner1", "owner2"):
                for kind in ("fact", "preference"):
                    with patch.dict(os.environ, LINKEE_PLANE_CACHE="0"):
                        baseline = read(person, kind)
                    self.assertEqual(len(baseline), 20)
                    self.assertEqual(read(person, kind), baseline)
            asyncio.run(store.forget(ids[1]))
            self.assertNotIn(ids[1], read("owner1", "preference"))
            fresh = asyncio.run(store.save("运动 下午", profile="shared", metadata={"person": "owner2"}))
            self.assertIn(fresh, read("owner2", "fact"))
            self.assertNotIn(fresh, read("owner1", "fact"))
