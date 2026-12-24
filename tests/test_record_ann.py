"""记录向量索引的快照、可见性、候选精排和回退路径。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from linkeemem import records
from linkeemem.engine.capabilities.memory.record_ann import RecordIndex
from linkeemem.engine.plane_cache import PlaneCache


class RecordIndexTests(unittest.TestCase):
    def setUp(self):
        self.matrix = np.ones((1024, 4), dtype=np.float32)
        self.query = self.matrix[0]
        self.visible = list(range(512))

    def candidates(self, index: RecordIndex):
        return index.candidates(self.matrix, self.query, self.visible, 50)

    def test_without_package_or_without_enough_rows(self):
        with patch.dict(sys.modules, {"hnswlib": None}):
            self.assertIsNone(self.candidates(RecordIndex()))
        index = RecordIndex()
        with patch.object(index, "_build") as build:
            self.assertIsNone(index.candidates(self.matrix, self.query, self.visible[:20], 50))
            build.assert_not_called()

    def test_backend_errors_and_too_few_visible_neighbors_fall_back(self):
        for error in (RuntimeError("build"), OSError("load")):
            with patch.object(RecordIndex, "_build", side_effect=error):
                self.assertIsNone(self.candidates(RecordIndex()))
        backend = Mock()
        backend.knn_query.side_effect = [RuntimeError("query"), (np.array([[0, 1, 700]]), None)]
        with patch.object(RecordIndex, "_build", return_value=backend):
            index = RecordIndex()
            self.assertIsNone(self.candidates(index))
            self.assertIsNone(self.candidates(index))

    def test_concurrent_reader_does_not_wait_for_the_index(self):
        started, release = threading.Event(), threading.Event()
        backend = Mock()
        backend.knn_query.return_value = (np.arange(128).reshape(1, -1), None)

        def build(_):
            started.set()
            self.assertTrue(release.wait(10))
            return backend

        index = RecordIndex()
        with patch.object(index, "_build", side_effect=build) as builder, ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.candidates, index)
            try:
                self.assertTrue(started.wait(5))
                self.assertIsNone(pool.submit(self.candidates, index).result(timeout=3))
            finally:
                release.set()
            self.assertEqual(first.result(), set(range(128)))
            self.assertEqual(self.candidates(index), set(range(128)))
            builder.assert_called_once()


class RecordSearchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"LINKEE_CORE": "legacy", "LINKEE_DATA_ROOT": str(root / "memory"),
            "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution"), "LINKEE_PLANE_CACHE": "1",
            "LINKEE_RECALL_MIN_SIMILARITY": "0.2"}, clear=True))
        self.enterContext(patch("linkeemem.engine.plane_cache.plane_cache", PlaneCache()))
        self.store = records._store("shared")
        self.store._model = "fake:model"
        self.ids = self.insert("reader", 240)
        self.others = self.insert("other", 160)
        self.store._put_vectors([(key, [1, n / 100]) for n, key in enumerate(self.ids)])
        self.store._put_vectors([(key, [1, 0]) for key in self.others])

    def insert(self, person: str, count: int) -> list[str]:
        rows = [{"timestamp": "2026-04-20", "type": "note", "data": {"text": f"合成数据 {person} {i}"}}
                for i in range(count)]
        return records.ingest("shared", rows, person=person)["ids"]

    def lookup(self, person="reader"):
        where, bind = records._filters(visibility={"member_persons": [person]})
        return [item.id for _, item in self.store._nearest(where, bind, [1, 0], 10)]

    def test_candidates_are_reranked_filtered_and_refreshed(self):
        backend = Mock()
        # 忽略模拟索引的排序和距离。故意返回包含别人的候选。
        backend.knn_query.return_value = (np.arange(399, -1, -1).reshape(1, -1), None)
        with patch.object(RecordIndex, "_build", return_value=backend) as build:
            self.assertEqual(self.lookup(), self.ids[:10])
            self.assertTrue(set(self.lookup("other")) <= set(self.others))
            self.assertEqual(backend.knn_query.call_count, 2)
            records.archive("shared", ids=[self.ids[0]])
            self.assertEqual(self.lookup(), self.ids[1:11])
            build.assert_called_once()
            self.store._put_vectors([(self.ids[-1], [1, 0])])
            self.assertIn(self.ids[-1], self.lookup())
            self.assertEqual(build.call_count, 2)
            self.store._model = "another:model"
            self.assertEqual(self.lookup(), [])

    def test_disabling_the_cache_uses_exact_search(self):
        with patch.dict(os.environ, LINKEE_PLANE_CACHE="0"), patch.object(RecordIndex, "_build") as build:
            self.assertEqual(self.lookup(), self.ids[:10])
            build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
