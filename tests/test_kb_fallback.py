from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

from linkeemem.engine.capabilities.embedding.factory import UnavailableEmbedding
from linkeemem.engine.capabilities.ingest.service import IngestService
from linkeemem.engine.capabilities.kb.service import KBService, build_kb_service
from linkeemem.engine.config import DataConfig, EmbeddingConfig, RetrievalConfig, Settings


class _FailingEmbedding:
    name = "failing"
    dimension = 3

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        del texts
        raise RuntimeError("embedding endpoint is down")

    async def embed_query(self, query: str) -> list[float]:
        del query
        raise RuntimeError("embedding endpoint is down")


class _MemoryStore:
    name = "memory-vector"
    dimension = 3
    _collection_name = "fallback"

    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, dict[str, Any]]] = {}

    async def add(self, ids, texts, embeddings=None, metadatas=None) -> None:
        del embeddings
        for index, item_id in enumerate(ids):
            self.rows[str(item_id)] = (
                str(texts[index]),
                dict(metadatas[index] if metadatas else {}),
            )

    async def get_all_texts(self):
        return [(item_id, text, metadata) for item_id, (text, metadata) in self.rows.items()]

    async def count(self) -> int:
        return len(self.rows)

    async def delete(self, ids) -> None:
        for item_id in ids:
            self.rows.pop(str(item_id), None)

    async def reset(self) -> None:
        self.rows.clear()

    async def aclose(self) -> None:
        return None


class KeywordFallbackTests(unittest.IsolatedAsyncioTestCase):
    def _settings(self, root: str) -> Settings:
        return Settings(data=DataConfig(base_dir=Path(root), profile="fallback"))

    def test_missing_remote_embedding_credentials_selects_keyword_store(self):
        with tempfile.TemporaryDirectory() as root:
            settings = Settings(
                data=DataConfig(base_dir=Path(root), profile="fallback"),
                embedding=EmbeddingConfig(provider="openai", api_base=None, api_key=None),
            )
            kb = build_kb_service(settings)
            self.assertEqual(kb.vector_store.name, "keyword")

    async def test_reindex_search_and_restart_without_embedding(self):
        with tempfile.TemporaryDirectory() as root:
            settings = self._settings(root)
            settings.ensure_dirs()
            document = settings.data.data_dir / "documents" / "guide.md"
            document.parent.mkdir(parents=True)
            document.write_text("蓝色发布流程需要审批和回滚。", encoding="utf-8")

            kb = build_kb_service(
                settings,
                embedding=UnavailableEmbedding("test provider is unavailable"),
            )
            self.assertEqual(kb.vector_store.name, "keyword")
            stats = await kb.reindex()
            self.assertEqual(stats["total_embedded"], 0)
            self.assertEqual(await kb.count(), 1)

            hits = await kb.search("发布流程")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["metadata"]["retrieval_method"], "bm25")
            self.assertTrue(hits[0]["metadata"]["degraded"])
            self.assertEqual(
                len(await kb.search("发布流程", filters={"_origin": "raw"})),
                1,
            )
            self.assertEqual(
                len(await kb.search("发布流程", filters={"source": "missing.md"})),
                0,
            )

            await kb.aclose()
            reopened = build_kb_service(
                settings,
                embedding=UnavailableEmbedding("still unavailable"),
            )
            self.assertEqual(await reopened.count(), 1)
            self.assertEqual(len(await reopened.search("回滚")), 1)
            await reopened.aclose()

    async def test_incremental_text_and_source_replacement_without_embedding(self):
        with tempfile.TemporaryDirectory() as root:
            settings = self._settings(root)
            settings.ensure_dirs()
            kb = build_kb_service(
                settings,
                embedding=UnavailableEmbedding("test provider is unavailable"),
            )
            ingest = IngestService(
                kb=kb,
                db=None,
                graph=None,
                llm_client=None,
                llm_model="",
                profile_data_dir=settings.data.data_dir,
                chunk_size=512,
                chunk_overlap=64,
            )

            source = settings.data.data_dir / "release.md"
            source.write_text("灰度发布需要审批。", encoding="utf-8")
            first = await ingest.kb_add_file(path=str(source), copy_to_profile=False)
            self.assertEqual(first["chunks_added"], 1)
            self.assertEqual(len(await kb.search("灰度发布")), 1)

            source.write_text("回滚操作需要审批。", encoding="utf-8")
            updated = await ingest.kb_add_file(path=str(source), copy_to_profile=False)
            self.assertEqual(updated["chunks_added"], 1)
            self.assertEqual(await kb.count(), 1)
            self.assertEqual(len(await kb.search("灰度发布")), 0)
            self.assertEqual(len(await kb.search("回滚操作")), 1)
            await kb.aclose()

    async def test_embedding_request_failure_switches_incremental_ingest_to_keywords(self):
        with tempfile.TemporaryDirectory() as root:
            settings = self._settings(root)
            settings.ensure_dirs()
            kb = KBService(
                embedding=_FailingEmbedding(),
                vector_store=_MemoryStore(),
                retriever=SimpleNamespace(),
                data_dir=settings.data.data_dir,
                retrieval_cfg=RetrievalConfig(),
            )
            ingest = IngestService(
                kb=kb,
                db=None,
                graph=None,
                llm_client=None,
                llm_model="",
                profile_data_dir=settings.data.data_dir,
                chunk_size=512,
                chunk_overlap=64,
            )

            result = await ingest.kb_add_text(
                text="embedding 服务暂时不可用，但关键词检索仍然可用。",
                persist=False,
            )
            self.assertEqual(result["chunks_added"], 1)
            self.assertEqual(kb.vector_store.name, "keyword")
            self.assertEqual(len(await kb.search("关键词检索")), 1)
            await kb.aclose()


if __name__ == "__main__":
    unittest.main()
