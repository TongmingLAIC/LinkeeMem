# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""MemoryService — unifies short-term + long-term under one API.

Short-term (in-memory rolling window) is cheap and always-on.
Long-term (MemoryStore, v1.0) uses scope-typed storage:
  - global  : applies everywhere ("respond in Chinese")
  - profile : tenant/project boundary
  - session : single conversation

Recall takes (profile, session_id) and returns the union of three
scope-conditioned top-k retrievals. This is the v1.0 multi-tenant
isolation primitive — see `core/protocols.py::MemoryStore`.
"""
from __future__ import annotations

from typing import Any, Literal, Sequence

from linkeemem.engine.capabilities.embedding import LOCAL_PROVIDERS, build_embedding
from linkeemem.engine.config import Settings
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.protocols import EmbeddingProvider, MemoryStore, TextModelClient
from linkeemem.engine.core.registry import memory_registry

# Import providers so registry is populated on module load.
from . import providers  # noqa: F401
from .extractor import extract_facts
from .short_term import ShortTermMemory, Turn

_log = get_logger("memory.service")

Scope = Literal["global", "profile", "session"]
Kind = Literal["preference", "decision", "workflow", "summary", "experience", "skill", "fact"]


class MemoryService:
    """Wraps short-term + long-term memory; long-term is scope-typed.

    Most callers pass a `default_profile` (the active tenant) and optional
    `default_session_id` once at construction; per-call `scope` / `profile`
    / `session_id` overrides are still allowed.
    """

    def __init__(
        self,
        *,
        short_term: ShortTermMemory,
        long_term: MemoryStore,
        default_profile: str | None = None,
        llm_client: TextModelClient | None = None,
        llm_model: str | None = None,
    ) -> None:
        self.short_term = short_term
        self.long_term = long_term
        self._default_profile = default_profile
        self._llm = llm_client
        self._model = llm_model

    # ----------------------------------------------------------- short-term

    async def append_turn(self, session_id: str, role: str, content: str, **metadata: Any) -> None:
        await self.short_term.append(session_id, role, content, **metadata)

    async def recent_turns(self, session_id: str, *, limit: int | None = None) -> list[dict[str, Any]]:
        return [t.to_dict() for t in await self.short_term.recent(session_id, limit=limit)]

    # ----------------------------------------------------------- long-term

    async def save(
        self,
        content: str,
        *,
        scope: Scope = "profile",
        profile: str | None = None,
        session_id: str | None = None,
        kind: Kind = "fact",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return await self.long_term.save(
            content,
            scope=scope,
            profile=profile or (self._default_profile if scope == "profile" else None),
            session_id=session_id,
            kind=kind,
            metadata=metadata,
        )

    async def save_many(
        self,
        rows: Sequence[tuple[str, Kind, dict[str, Any] | None]],
        *,
        scope: Scope = "profile",
        profile: str | None = None,
        session_id: str | None = None,
    ) -> list[str]:
        """Bulk save: one transaction and one embedding call for all rows."""
        effective_profile = profile or (self._default_profile if scope == "profile" else None)
        save_many = getattr(self.long_term, "save_many", None)
        if callable(save_many):
            return await save_many(rows, scope=scope, profile=effective_profile, session_id=session_id)
        # Backends without a native bulk path fall back to per-row saves.
        return [
            await self.save(
                content,
                scope=scope,
                profile=effective_profile,
                session_id=session_id,
                kind=kind,
                metadata=metadata,
            )
            for content, kind, metadata in rows
        ]

    async def recall(
        self,
        query: str,
        *,
        profile: str | None = None,
        session_id: str | None = None,
        top_k: int = 8,
        kinds: Sequence[str] | None = None,
        scope_filter: Sequence[str] | None = None,
        include_archived: bool = False,
        person: str | None = None,
        layer: str | None = None,
        device_id: str | None = None,
        device_type: str | None = None,
        member_persons: Sequence[str] | None = None,
        projects: list[str] | None = None,
        member_scopes: dict[str, Any] | None = None,
        include_team: bool = False,
        origins: Sequence[str] | None = None,
        exact: bool = False,
        team_cap: int | None = None,
        between: list[float] | None = None,
        expansion_seeds: int = 0,
        include_pending: bool = False,
        team_person: str | None = None,
        team_groups: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        allowed = None if scope_filter is None else set(scope_filter)
        effective_profile = (
            profile or self._default_profile
            if allowed is None or "profile" in allowed
            else None
        )
        effective_session = (
            session_id if allowed is None or "session" in allowed else None
        )
        extra_filters: dict[str, Any] = {}
        if device_id:
            extra_filters["device_id"] = device_id
        if device_type:
            extra_filters["device_type"] = device_type
        if between is not None:
            extra_filters["between"] = between
        if team_cap is not None:
            extra_filters["team_cap"] = team_cap
        if expansion_seeds:
            extra_filters["expansion_seeds"] = expansion_seeds
        hits = await self.long_term.recall(
            query,
            profile=effective_profile,
            session_id=effective_session,
            top_k=top_k,
            kinds=kinds,
            scope_filter=scope_filter,
            include_archived=include_archived,
            person=person,
            layer=layer,
            member_persons=member_persons,
            **({"projects": projects} if projects is not None else {}),
            **({"member_scopes": member_scopes} if member_scopes else {}),
            include_team=include_team,
            origins=origins,
            exact=exact,
            include_pending=include_pending,
            team_person=team_person,
            team_groups=team_groups,
            **extra_filters,
        )
        return [h.model_dump() for h in hits]

    async def brief(
        self,
        *,
        profile: str | None = None,
        session_id: str | None = None,
        limit: int = 20,
        kinds: Sequence[str] | None = None,
        scope_filter: Sequence[str] | None = None,
        person: str | None = None,
        layer: str | None = None,
        device_id: str | None = None,
        device_type: str | None = None,
        member_persons: Sequence[str] | None = None,
        projects: list[str] | None = None,
        member_scopes: dict[str, Any] | None = None,
        include_team: bool = False,
        origins: Sequence[str] | None = None,
        include_pending: bool = False,
        team_person: str | None = None,
        team_groups: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """The newest memories of some kinds, read under the same scopes and visibility rules as ``recall``."""
        allowed = None if scope_filter is None else set(scope_filter)
        effective_profile = (
            profile or self._default_profile
            if allowed is None or "profile" in allowed
            else None
        )
        effective_session = (
            session_id if allowed is None or "session" in allowed else None
        )
        extra_filters: dict[str, Any] = {}
        if device_id:
            extra_filters["device_id"] = device_id
        if device_type:
            extra_filters["device_type"] = device_type
        hits = await self.long_term.brief(
            profile=effective_profile,
            session_id=effective_session,
            limit=limit,
            kinds=kinds,
            scope_filter=scope_filter,
            person=person,
            layer=layer,
            member_persons=member_persons,
            **({"projects": projects} if projects is not None else {}),
            **({"member_scopes": member_scopes} if member_scopes else {}),
            include_team=include_team,
            origins=origins,
            include_pending=include_pending,
            team_person=team_person,
            team_groups=team_groups,
            **extra_filters,
        )
        return [h.model_dump() for h in hits]

    async def get(self, item_id: str) -> dict[str, Any] | None:
        item = await self.long_term.get(item_id)
        return item.model_dump() if item else None

    async def forget(self, item_id: str, *, hard: bool = False) -> bool:
        return await self.long_term.forget(item_id, hard=hard)

    async def list_profiles(self) -> list[str]:
        return await self.long_term.list_profiles()

    # -------------------------------------------------------- fact extraction

    async def extract_and_save(
        self,
        *,
        user_turn: str,
        assistant_turn: str,
        scope: Scope = "session",
        profile: str | None = None,
        session_id: str | None = None,
    ) -> list[str]:
        """Pull facts from a turn pair using the fallback LLM, persist them.

        Defaults to scope='session' because per-turn extractions are most
        valuable bounded to the current conversation; callers that want
        cross-session retention should pass scope='profile' or 'global'.
        """
        if not self._llm or not self._model:
            return []
        facts = await extract_facts(
            client=self._llm,
            model=self._model,
            user_turn=user_turn,
            assistant_turn=assistant_turn,
        )
        for f in facts:
            await self.save(
                f,
                scope=scope,
                profile=profile,
                session_id=session_id,
                kind="fact",
                metadata={"_source": "auto_extracted"},
            )
        return facts


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_memory_service(
    settings: Settings,
    *,
    llm_client: TextModelClient | None = None,
    embedding: EmbeddingProvider | None = None,
    auto_embedding: bool = True,
) -> MemoryService:
    # Short-term
    st = ShortTermMemory(max_turns=settings.memory.short_term_turns)

    # Long-term
    backend = settings.memory.backend
    kwargs: dict[str, Any] = {}
    if settings.memory.dsn:
        kwargs["dsn"] = settings.memory.dsn
    else:
        # Per-profile default file.
        kwargs["db_path"] = str(settings.data.storage_dir / "memory.db")

    # Embedding (optional — recall still works lexically without it).
    # Local providers run a model in-process and need no credentials.
    needs_key = settings.embedding.provider not in LOCAL_PROVIDERS
    has_creds = not needs_key or bool(settings.embedding.api_key or settings.llm.api_key)
    if auto_embedding and embedding is None and settings.memory.long_term_enabled and has_creds:
        try:
            embedding = build_embedding(settings.embedding, fallback_llm=settings.llm)
        except Exception as exc:  # noqa: BLE001
            _log.warning("memory_embedding_disabled", extra={"err": repr(exc)})
    kwargs["embedding"] = embedding

    long_term = memory_registry.create(backend, **kwargs)

    model = settings.llm.fallback_model or settings.llm.model if llm_client else None
    return MemoryService(
        short_term=st,
        long_term=long_term,
        default_profile=settings.data.profile,
        llm_client=llm_client,
        llm_model=model,
    )


__all__ = ["MemoryService", "build_memory_service", "Turn"]
