"""片段全文索引与嵌入。仅使用临时库、内存 HTTP 应答和模拟本地向量。"""
from __future__ import annotations

import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from make_legacy_fixture import environment
from linkeemem.core import Core
from linkeemem.core.embedding import encode_segments, store_vectors
from linkeemem.core.search_text import content_key, create_index, fts_match, index_terms, matches, query_terms
from linkeemem.core.store import Store
from linkeemem.engine.capabilities.embedding import factory
from linkeemem.engine.capabilities.memory import search_text as legacy
from linkeemem.engine.core.errors import ExternalServiceError
from linkeemem.segment_embedding import segment_provider


def search(db: sqlite3.Connection, text: str) -> list[str]:
    return [row[0] for row in db.execute("""
        SELECT s.id FROM segments_fts JOIN segments s ON s.rowid=segments_fts.rowid
        WHERE segments_fts MATCH ? ORDER BY s.id
    """, (fts_match(query_terms(text)),))]


class IndexTests(unittest.TestCase):
    def test_legacy_keys_bigrams_and_aliases(self) -> None:
        self.assertIs(legacy.index_terms, index_terms)
        self.assertEqual(content_key("  Blue  海星。！"), legacy.content_key("blue 海星"))
        self.assertEqual(content_key(" ，。"), "")
        self.assertEqual(index_terms("A1 蓝海星"), "a1 蓝 海 星 蓝海 海星")
        self.assertEqual(query_terms("A1 蓝海星 蓝海 月"), ["a1", "蓝海", "海星", "月"])
        self.assertEqual(fts_match(['a"b', "AND"]), '"a""b" OR "AND"')
        terms = [{"term": "仓储系统", "aliases": ["WMS"]}, {"term": "仓储系统", "aliases": ["WMS"]}]
        self.assertEqual(matches("WMS2", terms), [])
        self.assertEqual(matches("使用 wms", terms), terms[:1])
        self.assertIn("仓储系统", query_terms("使用 WMS", terms))
        self.assertIn("仓储", index_terms("使用 WMS", terms).split())

    def test_build_indexes_existing_rows_and_preserves_migration_transaction(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE segments(id TEXT PRIMARY KEY, text TEXT, terms TEXT)")
            db.execute("INSERT INTO segments VALUES('s', '雪山', ?)", (index_terms("雪山"),))
            db.commit()
            with self.assertRaisesRegex(ValueError, "写事务"):
                store_vectors(db, [("s", ("fake:m", 1, struct.pack("<f", 1)))])
            db.execute("BEGIN IMMEDIATE")
            create_index(db)
            self.assertEqual(search(db, "雪山"), ["s"])
            db.rollback()
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
            self.assertTrue({"segments_fts", "segment_vec", "segments_ai"}.isdisjoint(names))
            self.assertEqual(db.execute("SELECT text FROM segments").fetchone()[0], "雪山")

    def test_reindex_rollback_vector_replacement_and_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "core.db")
            vector = ("fake:m", 2, struct.pack("<2f", 1, 0))
            with store.write() as db:
                db.execute("INSERT INTO sources(id,kind,person) VALUES('src','record','test')")
                db.execute("""INSERT INTO segments(id,source_id,kind,text,terms)
                              VALUES('s','src','record','WMS',?)""", (index_terms("WMS"),))
                self.assertEqual(search(db, "WMS"), ["s"])
                self.assertEqual(search(db, "仓储"), [])
                self.assertEqual(db.execute("SELECT count(*) FROM segment_vec").fetchone()[0], 0)
                store_vectors(db, [("s", vector), ("已删除", vector)])
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE segments SET text='改写'")
            with store.write() as db:
                terms = index_terms("WMS", [{"term": "仓储系统", "aliases": ["WMS"]}])
                db.execute("UPDATE segments SET terms=?", (terms,))
                self.assertEqual(search(db, "仓储"), ["s"])
                self.assertEqual(db.execute("SELECT text FROM segments").fetchone()[0], "WMS")
                self.assertEqual(tuple(db.execute("SELECT model,dim,vec FROM segment_vec").fetchone()), vector)
                updated = ("fake:v2", 1, struct.pack("<f", -1))
                store_vectors(db, [("s", updated)])
                self.assertEqual([tuple(r) for r in db.execute("SELECT model,dim,vec FROM segment_vec")], [updated])
                db.rollback()
            with store.write() as db:
                self.assertEqual(search(db, "仓储"), [])
                self.assertEqual(search(db, "WMS"), ["s"])
                self.assertEqual(tuple(db.execute("SELECT model,dim,vec FROM segment_vec").fetchone()), vector)
                db.execute("DELETE FROM segments")
                self.assertEqual(search(db, "WMS"), [])
                self.assertEqual(db.execute("SELECT count(*) FROM segment_vec").fetchone()[0], 0)
                db.execute("INSERT INTO segments_fts(segments_fts, rank) VALUES('integrity-check', 1)")

    def test_ingest_redacts_before_embedding_and_keeps_vector_alignment(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "core.db"
        core = Core(path)
        provider = SimpleNamespace(name="fake", model="m", dimension=1, embed_texts=Mock(return_value=[[1], [2], [3]]))
        note = {"type": "note", "timestamp": 1000, "data": {"text": "海星 验证码 123456"}}
        result = core.ingest([note, {}, note, dict(note, data={"text": "飞鱼"})], person="tester", provider=provider)
        self.assertEqual((result["written"], result["duplicates"], len(result["rejected"])), (2, 1, 1))
        first, duplicate, last = result["ids"]
        self.assertEqual(first, duplicate)
        redacted = core.segment(first)["text"]
        self.assertNotIn("123456", redacted)
        provider.embed_texts.assert_called_once_with([redacted, redacted, "飞鱼"])
        provider.embed_texts.side_effect = RuntimeError("不公开的服务错误")
        fallback = core.ingest([dict(note, data={"text": "雪山"})], person="tester", provider=provider)
        self.assertIn("关键词", fallback["note"])
        self.assertNotIn("不公开的服务错误", str(fallback))
        with Store(path).read() as db:
            self.assertEqual(search(db, "雪山"), fallback["ids"])
            self.assertEqual(search(db, "123456"), [])
            self.assertEqual(dict(db.execute("SELECT id,vec FROM segment_vec")),
                             {first: struct.pack("<f", 1), last: struct.pack("<f", 3)})

    def test_rejects_invalid_batches_before_storage(self) -> None:
        provider = SimpleNamespace(name="fake", model="m", dimension=0, embed_texts=Mock())
        self.assertEqual(encode_segments([], provider), [])
        provider.embed_texts.assert_not_called()
        for vectors in ([], [[1]], [[], []], [[1], [2, 3]], [[True], [1]], [[1], [float("nan")]],
                        [[float("inf")], [1]], [[1], [1e80]]):
            with self.subTest(vectors=vectors), self.assertRaises(ValueError):
                provider.embed_texts.return_value = vectors
                encode_segments(["甲", "乙"], provider)
        provider.dimension = 3
        provider.embed_texts.return_value = [[1, 2]]
        with self.assertRaises(ValueError):
            encode_segments(["甲"], provider)


class SegmentProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, environment(Path(folder)), clear=True))

    def test_unconfigured_does_not_borrow_chat_model(self) -> None:
        os.environ["LINKEE__LLM__API_BASE"] = "http://127.0.0.1:1"
        with patch.object(factory.embedding_registry, "create") as create, segment_provider() as provider:
            self.assertIsNone(provider)
            create.assert_not_called()

    def test_invalid_configuration_and_cleanup_preserve_application_result(self) -> None:
        with patch.dict(os.environ, LINKEE__EMBEDDING__DIMENSION="invalid-setting"):
            with self.assertLogs("linkeemem.segment_embedding", "WARNING") as logs, segment_provider() as provider:
                self.assertIsNone(provider)
            self.assertNotIn("invalid-setting", str(logs.output))
        backend = SimpleNamespace(name="fake", model="m", aclose=AsyncMock(side_effect=RuntimeError("close")))
        with patch("linkeemem.segment_embedding.build_memory_embedding", return_value=backend):
            with self.assertLogs("linkeemem.segment_embedding", "WARNING"), segment_provider() as provider:
                self.assertIsNotNone(provider)
            with self.assertLogs("linkeemem.segment_embedding", "WARNING"):
                with self.assertRaisesRegex(ValueError, "业务失败"), segment_provider():
                    raise ValueError("业务失败")
        self.assertEqual(backend.aclose.await_count, 2)

    def test_local_factory_shared_and_failed_call_closes(self) -> None:
        os.environ.update(LINKEE__EMBEDDING__PROVIDER="local_onnx", LINKEE__EMBEDDING__MODEL="fixture")
        backend = SimpleNamespace(name="local_onnx", model="fixture@1", dimension=2, aclose=AsyncMock(),
                                  embed_texts=AsyncMock(return_value=[[0.25, -1.5]]))
        with patch.dict(factory._shared, clear=True), patch.object(factory.embedding_registry, "create",
                                                                  return_value=backend) as create:
            with segment_provider() as provider:
                self.assertEqual(encode_segments(["甲"], provider),
                                 [("local_onnx:fixture@1", 2, struct.pack("<2f", 0.25, -1.5))])
            backend.embed_texts.side_effect = RuntimeError("模拟失败")
            with self.assertRaisesRegex(RuntimeError, "模拟失败"), segment_provider() as provider:
                encode_segments(["乙"], provider)
            create.assert_called_once()
            self.assertEqual(backend.aclose.await_count, 2)

    def test_api_reorders_rows_and_detects_bad_indices(self) -> None:
        os.environ.update(LINKEE__EMBEDDING__PROVIDER="openai_compatible", LINKEE__EMBEDDING__MODEL="fixture",
                          LINKEE__EMBEDDING__API_BASE="http://127.0.0.1:1/v1", LINKEE__EMBEDDING__MAX_RETRIES="0")
        rows = [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/v1/embeddings")
            self.assertEqual(json.loads(request.content), {"model": "fixture", "input": ["甲", "乙"]})
            return httpx.Response(200, json={"data": rows})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch("httpx.AsyncClient", return_value=client), segment_provider() as provider:
            vecs = encode_segments(["甲", "乙"], provider)
            self.assertEqual(provider.dimension, 2)
            self.assertEqual(vecs, [("openai_compatible:fixture", 2, struct.pack("<2f", *v))
                                    for v in [(1, 0), (0, 1)]])
            rows[0]["index"] = 0
            with self.assertRaises(ExternalServiceError):
                encode_segments(["甲", "乙"], provider)
        self.assertTrue(client.is_closed)
