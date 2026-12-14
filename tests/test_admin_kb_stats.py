"""知识库状态统计：只读已有索引，模型提供方不充当存储类型。"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.admin_views import kb


class KnowledgeStatsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.storage = self.root / "storage" / "alpha"
        self.storage.mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {
            "LINKEE_DATA_ROOT": str(self.root), "LINKEE__KB__VECTOR_STORE": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def manifest(self):
        (self.storage / "kb_index_manifest.json").write_text(json.dumps({
            "embedding_provider": "openai", "embedding_model": "fake-embedding",
        }), encoding="utf-8")

    def collection(self):
        import chromadb

        client = chromadb.PersistentClient(path=str(self.storage / "chroma"))
        # 不关客户端，Windows 上 chroma.sqlite3 一直被占用，收尾时临时目录删不掉。
        self.addCleanup(client.close)
        return client, client.get_or_create_collection("kb_default", embedding_function=None)

    def test_chroma_counts_only_default_collection_without_mutation_or_model(self):
        client, collection = self.collection()
        collection.add(ids=["a", "b", "c"], embeddings=[[1., 0.], [0., 1.], [1., 1.]],
                       metadatas=[{"source": "one.md", "source_file": "legacy.md"},
                                  {"source": "one.md"}, {"_source": "two.md", "source": "old.md"}])
        other = client.get_or_create_collection("unrelated", embedding_function=None)
        other.add(ids=["x"], embeddings=[[1., 0.]], metadatas=[{"source": "other.md"}])
        self.manifest()
        files = list(self.storage.rglob("*"))
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}
        import chromadb

        with mock.patch.object(chromadb, "PersistentClient",
                               side_effect=AssertionError("statistics must not start a client")):
            result = kb("alpha")
        self.assertEqual((result["provider"], result["embeddingProvider"], result["embeddingModel"]),
                         ("chroma", "openai", "fake-embedding"))
        self.assertEqual((result["indexStatus"], result["chunks"], result["indexedDocuments"]), ("ready", 3, 2))
        self.assertEqual(before, {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in self.storage.rglob("*") if p.is_file()})

    def test_missing_and_empty_are_different(self):
        with mock.patch.dict(os.environ, {"LINKEE__KB__VECTOR_STORE": "chroma"}):
            result = kb("alpha")
        self.assertEqual((result["indexStatus"], result["chunks"]), ("missing", 0))
        self.assertEqual(list(self.storage.iterdir()), [])
        self.collection()
        self.manifest()
        result = kb("alpha")
        self.assertEqual((result["indexStatus"], result["chunks"], result["indexedDocuments"]), ("empty", 0, 0))

    def test_unreadable_or_missing_storage_is_unknown_not_unindexed(self):
        self.manifest()
        path = self.storage / "chroma" / "chroma.sqlite3"
        path.parent.mkdir()
        path.write_bytes(b"not a database")
        result = kb("alpha")
        self.assertEqual((result["indexStatus"], result["statisticsAvailable"], result["chunks"]),
                         ("unknown", False, None))
        self.assertEqual(result["provider"], "chroma")
        self.assertNotIn(str(self.root), result["reason"])
        path.unlink()
        self.assertEqual(kb("alpha")["indexStatus"], "unknown")

    def test_ambiguous_stores_require_configuration(self):
        self.collection()
        (self.storage / "lancedb" / "kb_default.lance").mkdir(parents=True)
        self.manifest()
        self.assertEqual(kb("alpha")["indexStatus"], "unknown")
        with mock.patch.dict(os.environ, {"LINKEE__KB__VECTOR_STORE": "chroma"}):
            self.assertEqual(kb("alpha")["indexStatus"], "empty")

    def test_lancedb_reads_only_metadata_in_pages_and_closes(self):
        (self.storage / "lancedb" / "kb_default.lance").mkdir(parents=True)
        self.manifest()
        table = mock.Mock()
        table.count_rows.return_value = 1001
        query = table.search.return_value
        query.select.return_value = query
        query.offset.return_value = query
        query.limit.return_value = query
        query.to_list.side_effect = [
            [{"metadata": '{"source":"one.md"}'}] * 1000,
            [{"metadata": {"source": "two.md"}}],
        ]
        database = mock.Mock()
        database.open_table.return_value = table
        module = mock.Mock()
        module.connect.return_value = database
        with mock.patch.dict(sys.modules, {"lancedb": module}):
            result = kb("alpha")
        self.assertEqual((result["provider"], result["chunks"], result["indexedDocuments"]), ("lancedb", 1001, 2))
        self.assertEqual(query.offset.call_args_list, [mock.call(0), mock.call(1000)])
        query.select.assert_called_with(["metadata"])
        database.open_table.assert_called_once_with("kb_default")
        database.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
