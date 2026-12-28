# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""Memory tools exposed to the agent (v1.0 scope-typed).

Tools accept an optional `scope` ∈ {global, profile, session}. The active
profile and session_id come from `RequestContext` (injected by the agent
loop) so the agent rarely needs to specify them explicitly.

Backward compatibility: callers that don't pass `scope` get scope='profile'
(the most common case for v0.2 namespace='profile:...' style usage), with
`profile` taken from RequestContext via the closure built in `build_memory_tools`.
"""
from __future__ import annotations

from typing import Any

from linkeemem.engine.core.context import RequestContext
from linkeemem.engine.core.logging import current_context
from linkeemem.engine.core.tools import ToolSpec, tool_provider_registry

from .service import MemoryService

# The most memories one recall returns. linkeemem.memory_port.MAX_TOP_K must match it.
MAX_TOP_K = 100
# The most memories one brief returns, whatever limit is asked for. The SQLite store caps at it too.
MAX_BRIEF_ITEMS = 50
# What a brief lists by default, and where it reads from by default: preferences and decisions that
# an agent or the user stated. What a model drew from documents and conversations has not been
# confirmed by anyone, so it is not put in front of the model at the start of every conversation.
BRIEF_KINDS = ("preference", "decision")
BRIEF_ORIGINS = ("agent", "import")


def build_memory_tools(
    memory: MemoryService,
    *,
    request_context: RequestContext | None = None,
) -> list[ToolSpec]:
    """Build memory tools bound to the given request context.

    The agent loop creates one ``MemoryService`` (long-lived) and
    re-builds tools per request with a fresh ``RequestContext`` so that
    `profile` / `session_id` stay accurate across concurrent requests.
    """

    def _ctx() -> tuple[str | None, str | None]:
        context = request_context or current_context()
        if context is None:
            return (None, None)
        return (context.profile, context.session_id)

    async def _save(
        content: str,
        scope: str = "profile",
        kind: str = "fact",
        profile: str | None = None,
        session_id: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        ctx_profile, ctx_session = _ctx()
        effective_profile = profile or ctx_profile if scope == "profile" else profile
        effective_session = session_id or ctx_session if scope == "session" else session_id
        item_id = await memory.save(
            content,
            scope=scope,  # type: ignore[arg-type]
            profile=effective_profile,
            session_id=effective_session,
            kind=kind,  # type: ignore[arg-type]
            metadata=metadata,
        )
        return {"id": item_id, "scope": scope, "kind": kind}

    async def _save_batch(
        items: list[dict[str, Any]] | None = None,
        scope: str = "profile",
        kind: str = "fact",
        profile: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        ctx_profile, ctx_session = _ctx()
        effective_profile = profile or ctx_profile if scope == "profile" else profile
        effective_session = session_id or ctx_session if scope == "session" else session_id
        rows: list[tuple[str, str, dict | None]] = []
        for entry in items or []:
            content = str(entry.get("content") or "").strip()
            if not content:
                continue  # the public layer already skips and counts these
            item_kind = str(entry.get("kind") or kind)
            metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else None
            rows.append((content, item_kind, metadata))
        ids = await memory.save_many(
            rows,  # type: ignore[arg-type]
            scope=scope,  # type: ignore[arg-type]
            profile=effective_profile,
            session_id=effective_session,
        )
        return {"ids": ids, "count": len(ids), "scope": scope}

    async def _recall(
        query: str,
        top_k: int = 8,
        scope_filter: list[str] | None = None,
        kinds: list[str] | None = None,
        profile: str | None = None,
        session_id: str | None = None,
        person: str | None = None,
        layer: str | None = None,
        device_id: str | None = None,
        device_type: str | None = None,
        member_persons: list[str] | None = None,
        projects: list[str] | None = None,
        member_scopes: dict[str, Any] | None = None,
        include_team: bool = False,
        origins: list[str] | None = None,
        exact: bool = False,
        team_cap: int | None = None,
        between: list[float] | None = None,
        expand: int = 0,
        include_pending: bool = False,
        team_person: str | None = None,
        team_groups: list[str] | None = None,
    ) -> dict:
        ctx_profile, ctx_session = _ctx()
        # `scope_filter` lets callers limit to e.g. ["global","profile"];
        # absent ⇒ all three scopes are merged.
        eff_profile = profile if profile is not None else ctx_profile
        eff_session = session_id if session_id is not None else ctx_session
        if scope_filter:
            if "session" not in scope_filter:
                eff_session = None
            if "profile" not in scope_filter:
                eff_profile = None
        # One extra hit tells whether more matches exist beyond top_k.
        hits = await memory.recall(
            query,
            profile=eff_profile,
            session_id=eff_session,
            top_k=top_k + 1,
            kinds=kinds,
            scope_filter=scope_filter,
            person=person or None,
            layer=layer or None,
            device_id=device_id or None,
            device_type=device_type or None,
            member_persons=member_persons,
            **({"projects": projects} if projects is not None else {}),
            **({"member_scopes": member_scopes} if member_scopes else {}),
            include_team=include_team,
            origins=origins,
            exact=exact,
            **({"team_cap": team_cap} if team_cap is not None else {}),
            **({"between": between} if between is not None else {}),
            **({"expansion_seeds": min(3, top_k)} if type(expand) is int and expand == 1 and not exact else {}),
            include_pending=include_pending,
            team_person=team_person,
            team_groups=team_groups,
        )
        return {"query": query, "count": min(len(hits), top_k), "results": hits[:top_k], "hasMore": len(hits) > top_k}

    async def _brief(
        limit: int = 20,
        kinds: list[str] | None = None,
        scope_filter: list[str] | None = None,
        profile: str | None = None,
        session_id: str | None = None,
        person: str | None = None,
        layer: str | None = None,
        device_id: str | None = None,
        device_type: str | None = None,
        member_persons: list[str] | None = None,
        projects: list[str] | None = None,
        member_scopes: dict[str, Any] | None = None,
        include_team: bool = False,
        origins: list[str] | None = None,
        include_pending: bool = False,
        team_person: str | None = None,
        team_groups: list[str] | None = None,
    ) -> dict:
        ctx_profile, ctx_session = _ctx()
        eff_profile = profile if profile is not None else ctx_profile
        eff_session = session_id if session_id is not None else ctx_session
        if scope_filter:
            if "session" not in scope_filter:
                eff_session = None
            if "profile" not in scope_filter:
                eff_profile = None
        hits = await memory.brief(
            limit=max(1, int(limit)),
            profile=eff_profile,
            session_id=eff_session,
            kinds=kinds or list(BRIEF_KINDS),
            scope_filter=scope_filter,
            person=person or None,
            layer=layer or None,
            device_id=device_id or None,
            device_type=device_type or None,
            member_persons=member_persons,
            **({"projects": projects} if projects is not None else {}),
            **({"member_scopes": member_scopes} if member_scopes else {}),
            include_team=include_team,
            origins=origins or list(BRIEF_ORIGINS),
            include_pending=include_pending,
            team_person=team_person,
            team_groups=team_groups,
        )
        return {"count": len(hits), "results": hits}

    async def _get(item_id: str) -> dict:
        item = await memory.get(item_id)
        return {"id": item_id, "found": item is not None, "item": item}

    async def _forget(item_id: str, hard: bool = False) -> dict:
        ok = await memory.forget(item_id, hard=hard)
        return {"id": item_id, "deleted": ok, "hard": hard}

    async def _list_profiles() -> dict:
        return {"profiles": await memory.list_profiles()}

    return [
        ToolSpec(
            name="memory_save",
            description=(
                "Persist a durable fact/preference/decision to long-term memory. "
                "Choose scope: 'global' for system-wide preferences, 'profile' for "
                "tenant-scoped facts (default), 'session' for ephemeral context. "
                "The current profile and session are auto-injected — pass them "
                "explicitly only when you need to cross boundaries on purpose."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "What to remember."},
                    "scope": {
                        "type": "string",
                        "enum": ["global", "profile", "session"],
                        "default": "profile",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["preference", "decision", "workflow", "summary", "experience", "skill", "fact"],
                        "default": "fact",
                    },
                    "profile": {"type": "string", "description": "Override the active profile."},
                    "session_id": {"type": "string", "description": "Override the active session."},
                    "metadata": {"type": "object", "additionalProperties": True},
                },
                "required": ["content"],
            },
            handler=_save,
            metadata={"group": "memory", "surface": "memory", "access": "write"},
        ),
        ToolSpec(
            name="memory_save_batch",
            description=(
                "Persist many memories in one call: one transaction and one "
                "embedding pass instead of one per memory. Use for bulk ingest "
                "(importing history, seeding a library); one-off writes should "
                "still use memory_save, which also handles supersedes and is "
                "what agents normally need. Items share scope/profile/session; "
                "each item is {content, kind?, metadata?}. No exact-duplicate "
                "suppression happens here — check with memory_recall first when "
                "duplicates matter."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string", "description": "What to remember."},
                                "kind": {
                                    "type": "string",
                                    "enum": ["preference", "decision", "workflow", "summary", "experience", "skill", "fact"],
                                },
                                "metadata": {"type": "object", "additionalProperties": True},
                            },
                            "required": ["content"],
                        },
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["global", "profile", "session"],
                        "default": "profile",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["preference", "decision", "workflow", "summary", "experience", "skill", "fact"],
                        "default": "fact",
                        "description": "Default kind for items that don't carry their own.",
                    },
                    "profile": {"type": "string", "description": "Override the active profile."},
                    "session_id": {"type": "string", "description": "Override the active session."},
                },
                "required": ["items"],
            },
            handler=_save_batch,
            metadata={"group": "memory", "surface": "memory", "access": "write"},
        ),
        ToolSpec(
            name="memory_recall",
            description=(
                "Look up relevant memories, ranking session-, profile- and global-scope "
                "items together and returning up to top_k that match the query. Use this when "
                "the user references prior context or stable preferences. "
                "Optional `scope_filter` restricts which scopes contribute (e.g. "
                "['profile','global'] to ignore session memories)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": MAX_TOP_K, "default": 8},
                    "scope_filter": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["global", "profile", "session"]},
                    },
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional kind filter (preference/decision/workflow/...).",
                    },
                    "profile": {"type": "string"},
                    "session_id": {"type": "string"},
                    "person": {"type": "string", "description": "Only memories recorded for this person."},
                    "layer": {"type": "string", "enum": ["member", "team"],
                              "description": "Only personal (member) or team memories."},
                    "device_id": {"type": "string", "description": "Only memories recorded from this device."},
                    "device_type": {"type": "string", "description": "Only memories recorded from this device type."},
                    "projects": {"type": "array", "items": {"type": "string"}},
                    "member_scopes": {"type": "object"},
                    "member_persons": {"type": "array", "items": {"type": "string"},
                                       "description": "Only personal (member) memories of these people. Applies before top_k. "
                                                      "An empty list means no personal memories."},
                    "include_team": {"type": "boolean", "default": False,
                                     "description": "Also return team memories, alongside those allowed by member_persons."},
                    "origins": {"type": "array", "items": {"type": "string", "enum": ["agent", "model", "import"]},
                                "description": "Only memories that came in by these paths: written by an agent (agent), "
                                              "generated by a model (model), imported conversation or the user's own words (import). "
                                              "Applies before top_k."},
                    "between": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "team_cap": {"type": "integer", "minimum": 1, "maximum": MAX_TOP_K},
                    "expand": {"type": "integer", "enum": [0, 1], "default": 0,
                               "description": "Search again locally using new entities in the first three hits."},
                    "exact": {"type": "boolean", "default": False,
                              "description": "Match the query as whole content (case, spacing and trailing punctuation ignored)."},
                    "include_pending": {"type": "boolean", "default": False,
                                        "description": "Also return team memories waiting for review (admin only)."},
                    "team_person": {"type": "string",
                                    "description": "Only team memories addressed to this person or to everyone."},
                    "team_groups": {"type": "array", "items": {"type": "string"},
                                    "description": "Also return team memories addressed to these groups."},
                },
                "required": ["query"],
            },
            handler=_recall,
            metadata={"group": "memory", "surface": "memory", "access": "read"},
        ),
        ToolSpec(
            name="memory_brief",
            description=(
                "List the newest memories of some kinds, newest event first, without a query. "
                "Call it once at the start of a conversation to learn lasting preferences and "
                "decisions; use memory_recall to find something specific. It follows the same "
                "visibility rules as memory_recall and leaves out memories still waiting for "
                "review, such as an experience that has not been approved. By default it lists "
                "preferences and decisions that an agent or the user stated."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    # One more than the public cap: the public layer asks for one extra to tell whether older memories exist.
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_BRIEF_ITEMS + 1, "default": 20},
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["preference", "decision", "workflow", "summary", "experience", "skill", "fact"]},
                        "description": "Which kinds to list. Default: preference and decision.",
                    },
                    "origins": {"type": "array", "items": {"type": "string", "enum": ["agent", "model", "import"]},
                                "description": "Only memories that came in by these paths. Default: agent and import."},
                    "scope_filter": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["global", "profile", "session"]},
                    },
                    "profile": {"type": "string"},
                    "session_id": {"type": "string"},
                    "person": {"type": "string"},
                    "layer": {"type": "string", "enum": ["member", "team"]},
                    "device_id": {"type": "string"},
                    "device_type": {"type": "string"},
                    "projects": {"type": "array", "items": {"type": "string"}},
                    "member_scopes": {"type": "object"},
                    "member_persons": {"type": "array", "items": {"type": "string"}},
                    "include_team": {"type": "boolean", "default": False},
                    "include_pending": {"type": "boolean", "default": False,
                                        "description": "Also return team memories waiting for review (admin only)."},
                    "team_person": {"type": "string"},
                    "team_groups": {"type": "array", "items": {"type": "string"}},
                },
            },
            handler=_brief,
            metadata={"group": "memory", "surface": "memory", "access": "read"},
        ),
        ToolSpec(
            name="memory_get",
            description=(
                "Read one memory item by id, including archived ones, with its "
                "scope, profile, status, metadata and created_at. Obtain ids from "
                "memory_recall or memory_save."
            ),
            input_schema={
                "type": "object",
                "properties": {"item_id": {"type": "string"}},
                "required": ["item_id"],
            },
            handler=_get,
            metadata={"group": "memory", "surface": "memory", "access": "read"},
        ),
        ToolSpec(
            name="memory_forget",
            description=(
                "Soft-delete a memory item by id (it becomes status='archived' "
                "and stops appearing in recall). Pass `hard=true` to remove the "
                "row outright. Obtain ids from memory_recall first."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "item_id": {"type": "string"},
                    "hard": {"type": "boolean", "default": False},
                },
                "required": ["item_id"],
            },
            handler=_forget,
            metadata={
                "group": "memory",
                "surface": "memory",
                "access": "write",
                "destructive": True,
            },
        ),
        ToolSpec(
            name="memory_list_profiles",
            description="List every profile (tenant) that currently has stored memories.",
            input_schema={"type": "object", "properties": {}},
            handler=_list_profiles,
            metadata={"group": "memory", "surface": "memory", "access": "read"},
        ),
    ]


@tool_provider_registry.register("memory")
class _MemoryToolProvider:
    def build(self, **services: Any) -> list[ToolSpec]:
        m = services.get("memory_service")
        if m is None:
            raise ValueError("memory tool provider requires 'memory_service'")
        ctx = services.get("request_context")
        return build_memory_tools(m, request_context=ctx)


__all__ = ["build_memory_tools"]
