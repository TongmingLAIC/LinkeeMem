# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""SQLite-backed keyword-only KB store.

This provider keeps document text and metadata without pretending that a
missing embedding model produced vectors.  The hybrid retriever can build its
BM25 index from this store, so KB ingest and search remain available while the
semantic provider is unavailable.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

from linkeemem.engine.core.errors import CapabilityError
from ...material_access import audience
from linkeemem.engine.core.registry import vector_store_registry
from linkeemem.engine.core.protocols import RetrievedChunk


def _safe_collection_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return cleaned or "default"


@vector_store_registry.register("keyword")
class KeywordStore:
    """Persistent text store used by the embedding-free KB fallback."""

    name = "keyword"
    dimension = 0

    def __init__(
        self,
        *,
        persist_dir: str | Path,
        collection_name: str,
        dimension: int = 0,
    ) -> None:
        del dimension
        self._persist_dir = Path(persist_dir)
        self._persist_dir.mkdir(parents=True, exist_ok=True)
        self._database = self._persist_dir / f"{_safe_collection_name(collection_name)}.sqlite3"
        self._initialise()
        self.existing_count = self._count_sync()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database)
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _initialise(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    id TEXT PRIMARY KEY,
                    document TEXT NOT NULL,
                    metadata TEXT NOT NULL
                )
                """
            )
            connection.commit()

    def _count_sync(self) -> int:
        with closing(self._connect()) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])

    async def add(
        self,
        ids: Sequence[str],
        texts: Sequence[str],
        embeddings: Sequence[Sequence[float]] | None = None,
        metadatas: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        del embeddings
        if not ids:
            return
        if len(ids) != len(texts):
            raise ValueError("ids and texts must have the same length")
        if metadatas is not None and len(metadatas) != len(ids):
            raise ValueError("ids and metadatas must have the same length")
        rows = [
            (
                str(item_id),
                str(text),
                json.dumps(
                    dict(metadatas[index] if metadatas else {}),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
            for index, (item_id, text) in enumerate(zip(ids, texts))
        ]

        def _write() -> None:
            with closing(self._connect()) as connection, connection:
                connection.executemany(
                    """
                    INSERT INTO chunks (id, document, metadata)
                    VALUES (?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        document=excluded.document,
                        metadata=excluded.metadata
                    """,
                    rows,
                )
                connection.commit()

        await asyncio.to_thread(_write)
        self.existing_count = await self.count()

    async def query(
        self,
        embedding: Sequence[float],
        *,
        top_k: int = 5,
        where: dict[str, Any] | None = None,
        version: int | None = None,
    ) -> list[RetrievedChunk]:
        del embedding, top_k, where, version
        raise CapabilityError("kb", "keyword KB store does not support vector queries")

    async def count(self) -> int:
        return await asyncio.to_thread(self._count_sync)

    async def delete(self, ids: Sequence[str]) -> None:
        if not ids:
            return

        def _delete() -> None:
            with closing(self._connect()) as connection, connection:
                connection.executemany("DELETE FROM chunks WHERE id = ?", [(str(item_id),) for item_id in ids])
                connection.commit()

        await asyncio.to_thread(_delete)
        self.existing_count = await self.count()

    async def reset(self) -> None:
        def _reset() -> None:
            with closing(self._connect()) as connection, connection:
                connection.execute("DELETE FROM chunks")
                connection.commit()

        await asyncio.to_thread(_reset)
        self.existing_count = 0

    async def get_all_texts(
        self,
        *,
        version: int | None = None,
    ) -> list[tuple[str, str, dict[str, Any]]]:
        del version

        def _read() -> list[tuple[str, str, dict[str, Any]]]:
            with closing(self._connect()) as connection:
                predicate, values = audience().sql()
                where = " WHERE " + predicate if predicate else ""
                rows = connection.execute(
                    "SELECT id, document, metadata FROM chunks" + where + " ORDER BY id", values
                ).fetchall()
            result: list[tuple[str, str, dict[str, Any]]] = []
            for item_id, document, raw_metadata in rows:
                try:
                    metadata = json.loads(raw_metadata)
                except (TypeError, ValueError):
                    metadata = {}
                if not isinstance(metadata, dict):
                    metadata = {}
                result.append((str(item_id), str(document), metadata))
            return result

        return await asyncio.to_thread(_read)

    async def aclose(self) -> None:
        return None
