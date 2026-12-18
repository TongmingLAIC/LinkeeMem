# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""KB service: wires EmbeddingProvider + VectorStore + Retriever from Settings.

This is the thing agent code / MCP servers / tool handlers grab. It's
intentionally stateful but scoped to a single profile + collection, so
swapping profiles means building a new service (cheap — chroma is
persistent).
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from filelock import FileLock

from linkeemem.engine.plane_cache import kb_generation

from linkeemem.engine.capabilities.embedding.factory import (
    UnavailableEmbedding,
    build_plane_embedding,
)
from linkeemem.engine.config import LLMConfig, RetrievalConfig, Settings
from linkeemem.engine.core.errors import ConfigError
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.protocols import EmbeddingProvider, Retriever, TextModelClient, VectorStore
from linkeemem.engine.core.registry import retriever_registry, vector_store_registry
from linkeemem.engine.core.errors import CapabilityError

# Importing providers populates the registries.
from . import providers  # noqa: F401
from ..material_access import audience
from .indexer import (
    build_index,
    build_index_manifest,
    corpus_fingerprint,
    list_documents,
    write_manifest_atomic,
)

from linkeemem.request_trace import timed, span

_log = get_logger("kb.service")


def _read_manifest(path: Path) -> dict[str, Any]:
    # Windows can deny opening the destination while a concurrent writer
    # replaces it. Use the same lock for the short byte read, not for parsing.
    with FileLock(str(path.parent / "kb_generation.lock"), timeout=30).acquire(poll_interval=0.003):
        raw = path.read_bytes()
    return json.loads(raw)


class KBService:
    """Bundle of (embedding, vector store, retriever) scoped to one profile."""

    def __init__(
        self,
        *,
        embedding: EmbeddingProvider | None,
        vector_store: VectorStore,
        retriever: Retriever,
        data_dir: Path,
        retrieval_cfg: RetrievalConfig,
        manifest_path: Path | None = None,
        manifest_base: dict[str, Any] | None = None,
    ) -> None:
        self.embedding = embedding
        self.vector_store = vector_store
        self.retriever = retriever
        self.data_dir = data_dir
        self.retrieval_cfg = retrieval_cfg
        self.manifest_path = manifest_path
        self._manifest_base = manifest_base or {}
        self._compatibility_error: str | None = None
        self._compatibility_field: str | None = None
        self._stored_dimension: int | None = None
        if manifest_path and manifest_path.is_file():
            try:
                actual = _read_manifest(manifest_path)
                self._stored_dimension = actual.get("dimension")
                for key, expected in self._manifest_base.items():
                    # Zero means the provider has not detected its dimension yet.
                    # Validate it against a real response before querying/writing.
                    if key == "dimension" and expected == 0:
                        continue
                    if actual.get(key) != expected:
                        self._compatibility_field = key
                        self._compatibility_error = (
                            f"index fingerprint mismatch for {key}: "
                            f"stored={actual.get(key)!r}, configured={expected!r}; run explicit reindex"
                        )
                        break
            except (OSError, json.JSONDecodeError) as exc:
                self._compatibility_error = f"invalid KB index manifest: {exc}; run explicit reindex"
        elif manifest_path and int(getattr(vector_store, "existing_count", 0) or 0) > 0:
            self._compatibility_error = (
                "existing KB index has no compatibility manifest; run explicit reindex"
            )

    # ------------------------------------------------------------ behaviour

    @timed("kb.compatibility")
    async def ensure_compatible(
        self, query: str = "embedding dimension check", *, allow_corpus_change: bool = False,
    ) -> None:
        # Explicit incremental ingestion updates the corpus manifest; reads
        # must still reject unindexed on-disk changes.
        if self._compatibility_field == "corpus_hash" and not allow_corpus_change and self.manifest_path:
            # A writer persists its source before publishing its index. Re-check
            # the manifest for a bounded window, never waive a real mismatch.
            for delay in (0, .02, .05, .1, .2, .4, .8, 1.6):
                await asyncio.sleep(delay)
                actual = _read_manifest(self.manifest_path)
                expected = {**self._manifest_base, "corpus_hash": await asyncio.to_thread(corpus_fingerprint, self.data_dir)}
                if all(actual.get(k) == v or (k == "dimension" and v == 0) for k, v in expected.items()):
                    self._stored_dimension = actual.get("dimension")
                    self._compatibility_error = self._compatibility_field = None
                    break
        if self._compatibility_error and not (
            allow_corpus_change and self._compatibility_field == "corpus_hash"
        ):
            raise ConfigError(self._compatibility_error)
        if self._stored_dimension is not None:
            if self._stored_dimension == 0 and await self.vector_store.count() == 0:
                return
            if self.embedding is None:
                return
            dimension = int(self.embedding.dimension)
            if not dimension:
                dimension = len(await self.embedding.embed_query(query))
            if dimension != self._stored_dimension:
                raise ConfigError(
                    f"index fingerprint mismatch for dimension: stored={self._stored_dimension!r}, "
                    f"configured={dimension!r}; run explicit reindex"
                )

    @timed("kb.search")
    async def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        await self.ensure_compatible(query)
        k = top_k or self.retrieval_cfg.top_k
        chunks = await self.retriever.aretrieve(query, top_k=k, filters=filters)
        return [c.model_dump() for c in chunks]

    async def count(self) -> int:
        if not audience().unrestricted:
            return len(await self.vector_store.get_all_texts())
        return await self.vector_store.count()

    @timed("kb.fallback")
    async def enable_keyword_fallback(self, reason: str = "") -> bool:
        """Switch a live vector KB to a persistent keyword-only copy.

        This is used when an embedding request fails during ingestion.  The
        existing text and metadata are copied before switching, so the
        current KB remains searchable and subsequent writes do not need a
        vector provider.
        """
        if getattr(self.vector_store, "name", "") == "keyword":
            return False

        collection_name = str(getattr(self.vector_store, "_collection_name", "kb_default"))
        keyword_store = vector_store_registry.create(
            "keyword",
            persist_dir=str(self.manifest_path.parent / "keyword")
            if self.manifest_path is not None
            else str(self.data_dir / ".keyword"),
            collection_name=collection_name,
            dimension=0,
        )
        # A provider migration must copy the full corpus. Reads on the new
        # provider still filter by caller before ranking.
        if getattr(self.vector_store, "name", "") in {"chroma", "lancedb"}:
            records = await self.vector_store.get_all_texts(full_corpus=True)
        else:
            records = await self.vector_store.get_all_texts()
        if records:
            await keyword_store.add(
                ids=[row[0] for row in records],
                texts=[row[1] for row in records],
                embeddings=None,
                metadatas=[row[2] for row in records],
            )

        keyword_manifest_path = (
            self.manifest_path.with_name("keyword_index_manifest.json")
            if self.manifest_path is not None
            else None
        )
        if keyword_manifest_path is not None:
            manifest = build_index_manifest(
                data_dir=self.data_dir,
                embedding_provider="keyword",
                embedding_model="none",
                dimension=0,
                chunk_size=self.retrieval_cfg.chunk_size,
                chunk_overlap=self.retrieval_cfg.chunk_overlap,
            )
            write_manifest_atomic(keyword_manifest_path, manifest)

        old_store = self.vector_store
        self.embedding = None
        self.vector_store = keyword_store
        self.retriever = retriever_registry.create(
            "hybrid",
            vector_store=keyword_store,
            embedding=None,
            vector_failure_fallback="bm25",
            vector_retries=0,
            vector_timeout_s=None,
        )
        self.manifest_path = keyword_manifest_path
        await self._index_changed()
        self._manifest_base = {
            "embedding_provider": "keyword",
            "embedding_model": "none",
            "dimension": 0,
            "chunk_size": self.retrieval_cfg.chunk_size,
            "chunk_overlap": self.retrieval_cfg.chunk_overlap,
        }
        self._compatibility_error = None
        self._compatibility_field = None
        self._stored_dimension = 0
        close = getattr(old_store, "aclose", None)
        if callable(close):
            await close()
        _log.warning("kb_keyword_fallback", extra={"reason": reason or "embedding unavailable"})
        return True

    def _publish_generation(self, manifest: dict[str, Any] | None = None) -> None:
        """Serialize manifest publication and invalidate snapshots in every process."""
        if self.manifest_path is None:
            return
        folder = self.manifest_path.parent
        folder.mkdir(parents=True, exist_ok=True)
        with FileLock(str(folder / "kb_generation.lock"), timeout=30).acquire(poll_interval=0.003):
            if manifest is not None:
                manifest.update(build_index_manifest(
                    data_dir=self.data_dir,
                    embedding_provider=manifest["embedding_provider"], embedding_model=manifest["embedding_model"],
                    dimension=manifest["dimension"], chunk_size=manifest["chunk_size"],
                    chunk_overlap=manifest["chunk_overlap"],
                ))
                # Windows cannot replace an open file. Readers keep their
                # handles only while reading bytes, so retry sharing conflicts.
                for attempt in range(20):
                    try:
                        write_manifest_atomic(self.manifest_path, manifest)
                        break
                    except PermissionError:
                        if os.name != "nt" or attempt == 19:
                            raise
                        time.sleep(.005)
            pending = folder / ".kb_generation.tmp"
            pending.write_text(str(kb_generation(folder) + 1), encoding="ascii")
            for attempt in range(20):
                try:
                    os.replace(pending, folder / "kb_generation")
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 19:
                        raise
                    time.sleep(.005)

    async def _index_changed(self, manifest: dict[str, Any] | None = None) -> None:
        await asyncio.to_thread(self._publish_generation, manifest)
        # Persistent hybrid indexes refresh lazily on the next retrieval.
        if self.manifest_path and getattr(self.retriever, "_key", None):
            return
        rebuild = getattr(self.retriever, "rebuild_lexical", None)
        if callable(rebuild):
            await rebuild()

    @timed("kb.reindex")
    async def reindex(self) -> dict[str, Any]:
        staging_factory = getattr(self.vector_store, "create_staging_store", None)
        staging = staging_factory() if callable(staging_factory) else None
        target = staging or self.vector_store
        activated = False
        staged_manifest_path: Path | None = None
        try:
            if staging is None:
                # Non-staging third-party providers retain their historical
                # behaviour; the built-in Chroma path is transactional.
                await target.reset()
            try:
                stats = await build_index(
                    data_dir=self.data_dir,
                    vector_store=target,
                    embedding=self.embedding,
                    chunk_size=self.retrieval_cfg.chunk_size,
                    chunk_overlap=self.retrieval_cfg.chunk_overlap,
                )
            except Exception as exc:
                if self.embedding is None:
                    raise
                if staging is not None:
                    discard = getattr(staging, "discard", None)
                    if callable(discard):
                        await discard()
                if staged_manifest_path and staged_manifest_path.exists():
                    staged_manifest_path.unlink(missing_ok=True)
                await self.enable_keyword_fallback(str(exc))
                return await self.reindex()
            manifest = build_index_manifest(
                data_dir=self.data_dir,
                embedding_provider=str(self._manifest_base.get(
                    "embedding_provider", getattr(self.embedding, "name", "keyword")
                )),
                embedding_model=str(self._manifest_base.get("embedding_model", "unknown")),
                dimension=int(getattr(self.embedding, "dimension", 0) or 0),
                chunk_size=self.retrieval_cfg.chunk_size,
                chunk_overlap=self.retrieval_cfg.chunk_overlap,
            )
            if self.manifest_path:
                staged_manifest_path = self.manifest_path.with_name(
                    f".{self.manifest_path.name}.staging"
                )
                write_manifest_atomic(staged_manifest_path, manifest)
            if staging is not None:
                await self.vector_store.activate_staging(
                    staging, metadata={"linkeemem:fingerprint": manifest["fingerprint"]},
                )
                activated = True
            if self.manifest_path and staged_manifest_path:
                os.replace(staged_manifest_path, self.manifest_path)
            self._manifest_base = {
                key: manifest[key]
                for key in ("embedding_provider", "embedding_model", "dimension", "chunk_size", "chunk_overlap")
            }
            self._compatibility_error = None
            self._stored_dimension = int(getattr(self.embedding, "dimension", 0) or 0)
        except Exception:
            if staging is not None and not activated:
                discard = getattr(staging, "discard", None)
                if callable(discard):
                    try:
                        await discard()
                    except Exception:  # noqa: BLE001 - keep the build error
                        pass
            if staged_manifest_path and staged_manifest_path.exists():
                staged_manifest_path.unlink(missing_ok=True)
            raise
        await self._index_changed()
        return stats

    async def record_incremental_ingest(self) -> None:
        """Record compatibility metadata after an incremental KB write.

        ``IngestService`` writes chunks directly to the live vector store for
        low-latency file ingestion. Keep the same manifest contract as a full
        reindex so a fresh process can safely reopen the resulting index.

        A failed manifest write marks the service incompatible (fail fast on
        subsequent operations) instead of leaving the disk state ambiguous.
        Incremental writes also bypass ``reindex()``, so retrievers that cache
        a lexical index (hybrid BM25) are nudged to rebuild — otherwise the
        new chunks stay invisible to lexical search until the next restart.
        """
        if self.manifest_path is not None:
            manifest = dict(
                embedding_provider=str(self._manifest_base.get(
                    "embedding_provider", getattr(self.embedding, "name", "keyword")
                )),
                embedding_model=str(self._manifest_base.get("embedding_model", "unknown")),
                # A deletion need not call the embedding API; retain the
                # established dimension when this provider is still lazy.
                dimension=int(getattr(self.embedding, "dimension", 0) or 0)
                or self._stored_dimension or 0,
                chunk_size=self.retrieval_cfg.chunk_size,
                chunk_overlap=self.retrieval_cfg.chunk_overlap,
            )
            try:
                await self._index_changed(manifest)
            except Exception:
                self._compatibility_error = "KB manifest write failed; run explicit reindex"
                raise
            self._manifest_base = {
                key: manifest[key]
                for key in ("embedding_provider", "embedding_model", "dimension", "chunk_size", "chunk_overlap", "corpus_hash")
            }
            self._compatibility_error = None
            self._stored_dimension = manifest["dimension"]
        else:
            await self._index_changed()

    async def aclose(self) -> None:
        close = getattr(self.vector_store, "aclose", None)
        if callable(close):
            await close()

    @timed("kb.list_documents")
    async def list_documents(self) -> list[dict[str, Any]]:
        return await list_documents(self.data_dir)

    @timed("kb.search_snapshot")
    async def search_at_version(
        self,
        query: str,
        *,
        top_k: int | None = None,
        filters: dict[str, Any] | None = None,
        version: int = None
    ) -> list[dict[str, Any]]:
        """Search the KB as of a specific LanceDB version.
        """
        await self.ensure_compatible(query)
        if self.vector_store.name != "lancedb":
            raise CapabilityError("kb", "search_at_version is only supported by the LanceDB vector store")
        # LanceDB versions are positive ints.
        if not isinstance(version, int) or isinstance(version, bool):
            raise CapabilityError("kb", f"version must be an integer, got {type(version).__name__}")
        if version < 1:
            raise CapabilityError("kb", f"version must be a positive integer, got {version}")
        versions = await self.list_versions()

        if not any(v["version"] == version for v in versions):
            raise CapabilityError("kb", f"version {version} does not exist in this LanceDB table")

        k = top_k or self.retrieval_cfg.top_k
        chunks = await self.retriever.aretrieve_at_version(query, top_k=k, filters=filters, version=version)
        return [c.model_dump() for c in chunks]

    async def list_versions(self) -> list[dict[str, Any]]:
        if self.vector_store.name != "lancedb":
            raise CapabilityError("kb", "list_versions is only supported by the LanceDB vector store")

        return await self.vector_store.list_versions()

    @timed("kb.rollback")
    async def rollback(self, version: int) -> dict[str, Any]:
        """Restore the KB to the data of `version`, as a NEW commit.

        History is preserved: the target version and everything after it stay
        in the version list; a fresh commit with the target's data is appended.
        """
        if self.vector_store.name != "lancedb":
            raise CapabilityError("kb", "rollback is only supported by the LanceDB vector store")
        if not isinstance(version, int) or isinstance(version, bool):
            raise CapabilityError("kb", f"version must be an integer, got {type(version).__name__}")
        if version < 1:
            raise CapabilityError("kb", f"version must be a positive integer, got {version}")
        versions = await self.list_versions()
        if not any(v["version"] == version for v in versions):
            raise CapabilityError("kb", f"version {version} does not exist in this LanceDB table")

        result = await self.vector_store.rollback(version=version)
        await self._index_changed()
        return {
            "status": "ok",
            "message": f"Successfully rolled back to version {version}",
            "rollback_version": version, # Target
            "new_version": result["version"],  # New Commit
            "count": result["count"],
        }

# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_kb_service(
    settings: Settings,
    *,
    llm_client: TextModelClient | None = None,
    collection_name: str = "kb_default",
    embedding: EmbeddingProvider | None = None,
) -> KBService:
    """Build a KBService from the top-level Settings.

    `llm_client` is only consulted by the multi_query strategy; callers
    that don't use it can pass None.
    """
    embedding = embedding or build_plane_embedding(settings.embedding, fallback_llm=settings.llm)
    keyword_only = isinstance(embedding, UnavailableEmbedding)
    storage_dir = settings.data.storage_dir
    storage_dir.mkdir(parents=True, exist_ok=True)

    store_name = "keyword" if keyword_only else settings.kb.vector_store
    vector_store = vector_store_registry.create(
        store_name,
        persist_dir=str(storage_dir / store_name),
        collection_name=collection_name,
        dimension=int(getattr(embedding, "dimension", 0) or 0),
    )

    strategy = settings.retrieval.strategy
    if settings.retrieval.rerank:
        raise ConfigError(
            "retrieval.rerank=true is not implemented; disable it instead of assuming reranking is active"
        )
    if keyword_only:
        retriever = retriever_registry.create(
            "hybrid",
            vector_store=vector_store,
            embedding=None,
            vector_failure_fallback="bm25",
            vector_retries=0,
            vector_timeout_s=None,
        )
    elif strategy == "simple":
        retriever = retriever_registry.create(
            "simple", vector_store=vector_store, embedding=embedding,
        )
    elif strategy == "multi_query":
        if llm_client is None:
            raise ConfigError(
                "multi_query retriever needs an llm_client; pass one or "
                "use another strategy via LINKEE__RETRIEVAL__STRATEGY."
            )
        retriever = retriever_registry.create(
            "multi_query",
            vector_store=vector_store,
            embedding=embedding,
            llm_client=llm_client,
            llm_model=settings.llm.fallback_model or settings.llm.model,
        )
    elif strategy == "hybrid":
        retriever = retriever_registry.create(
            "hybrid", vector_store=vector_store, embedding=embedding,
            vector_failure_fallback=settings.retrieval.vector_failure_fallback,
            vector_retries=settings.retrieval.vector_retries,
            vector_timeout_s=settings.retrieval.vector_timeout_s,
        )
    else:
        raise ConfigError(
            f"Unknown retrieval strategy '{strategy}'. "
            f"Known: {retriever_registry.known()}"
        )

    return KBService(
        embedding=None if keyword_only else embedding,
        vector_store=vector_store,
        retriever=retriever,
        data_dir=settings.data.data_dir,
        retrieval_cfg=settings.retrieval,
        manifest_path=storage_dir / (
            "keyword_index_manifest.json" if keyword_only else "kb_index_manifest.json"
        ),
        manifest_base={
            "embedding_provider": "keyword" if keyword_only else settings.embedding.provider,
            "embedding_model": "none" if keyword_only else settings.embedding.model,
            "dimension": int(getattr(embedding, "dimension", 0) or 0),
            "chunk_size": settings.retrieval.chunk_size,
            "chunk_overlap": settings.retrieval.chunk_overlap,
            "corpus_hash": corpus_fingerprint(settings.data.data_dir),
        },
    )


__all__ = ["KBService", "build_kb_service"]
