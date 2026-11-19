"""Assemble capability services without constructing an agent or model loop."""
from __future__ import annotations
from pathlib import Path
from typing import Any
from linkeemem.engine.capabilities.db import build_db_service, build_db_tools
from linkeemem.engine.capabilities.embedding import build_embedding
from linkeemem.engine.capabilities.graph import build_graph_service, build_graph_tools
from linkeemem.engine.capabilities.hooks import AuditLogHook, DestructiveSqlHook, PathAllowlistHook
from linkeemem.engine.capabilities.ingest import (
    IngestLedger,
    build_ingest_service,
    build_ingest_tools,
    with_receipts,
)
from linkeemem.engine.capabilities.kb import build_kb_service, build_kb_tools
from linkeemem.engine.capabilities.memory import build_memory_service, build_memory_tools
from linkeemem.engine.capabilities.skills import (
    SkillsService,
    build_skills_store_tools,
    build_skills_tools,
)
from linkeemem.engine.config import Settings
from linkeemem.engine.core.contracts import ToolAccess
from linkeemem.engine.core.hooks import HookChain
from linkeemem.engine.core.protocols import EmbeddingProvider
from linkeemem.engine.core.tools import ToolRegistry


from linkeemem.engine.data_plane import DataPlane, DataServices, MODEL_TOOLS
from linkeemem.engine.direct_tools import workspace_tools, graph_source_tools

def _build_hook_chain(settings: Settings) -> HookChain | None:
    cfg = settings.hooks
    if not cfg.enabled:
        return None

    chain_hooks: list[Any] = []
    if cfg.path_allowlist:
        roots: list[Path] = [Path(settings.data.data_dir), Path.cwd()]
        roots.extend(Path(p).expanduser() for p in cfg.path_allowlist_extra)
        chain_hooks.append(PathAllowlistHook(roots=roots))
    if cfg.destructive_sql:
        chain_hooks.append(DestructiveSqlHook())
    if cfg.audit_log:
        chain_hooks.append(AuditLogHook(audit_path=settings.data.storage_dir / "audit.jsonl"))
    return HookChain(chain_hooks) if chain_hooks else None


# Assembling a data plane per request is cheap EXCEPT for embedding models:
# an ONNX/sentence-transformers session takes hundreds of ms to load. Share
# one provider per configuration for the lifetime of the process.
_EMBEDDING_CACHE: dict[tuple, EmbeddingProvider] = {}


def _shared_embedding(settings: Settings) -> EmbeddingProvider | None:
    cfg = settings.embedding
    local = cfg.provider in {"local_onnx", "huggingface"}
    if not local and not (cfg.api_key or settings.llm.api_key):
        return None  # remote embedding without credentials — lexical recall
    if not local:
        # Remote providers own httpx clients that DataPlane.aclose() may
        # close; keep the old per-plane behaviour for them.
        try:
            return build_embedding(cfg, fallback_llm=settings.llm)
        except Exception:  # noqa: BLE001
            return None
    key = (cfg.provider, str(cfg.model), cfg.batch_size)
    if key in _EMBEDDING_CACHE:
        return _EMBEDDING_CACHE[key]
    try:
        provider = build_embedding(cfg, fallback_llm=settings.llm)
    except Exception:  # noqa: BLE001 — recall degrades to lexical, not fatal
        return None
    _EMBEDDING_CACHE[key] = provider
    return provider


async def assemble_data_plane(settings: Settings, *, enable: set[str] | None = None, text_client=None, workspace_enable=None):
    defaults = {"kb", "db", "graph", "skills", "memory"}
    active = defaults if enable is None else set(enable)
    unknown = active - defaults
    if unknown:
        raise ValueError(f"Unknown LinKeeMem surfaces: {sorted(unknown)}")
    settings.ensure_dirs()

    client = fallback_client = text_client
    embedding: EmbeddingProvider | None = None
    if {"kb", "memory"} & active:
        embedding = _shared_embedding(settings)

    kb = (
        build_kb_service(settings, llm_client=fallback_client, embedding=embedding)
        if "kb" in active else None
    )
    from linkeemem.engine.experiment_faults import install
    install(kb)
    db = build_db_service(settings, llm_client=client) if "db" in active else None
    graph = build_graph_service(settings) if "graph" in active else None
    skills = (SkillsService(skills_dir=settings.data.skills_dir,
        profile_skills_dir=settings.data.profile_skills_dir, embedding=None, vector_store=None)
        if 'skills' in active else None)
    memory = (
        build_memory_service(
            settings, llm_client=fallback_client, embedding=embedding, auto_embedding=False,
        )
        if "memory" in active else None
    )
    ingest = build_ingest_service(
            settings=settings,
            kb=kb,
            db=db,
            graph=graph,
            llm_client=fallback_client,
    )
    services = DataServices(
        client=client,
        fallback_client=fallback_client,
        embedding=embedding,
        kb=kb,
        db=db,
        graph=graph,
        skills=skills,
        memory=memory,
        ingest=ingest,
    )

    catalogue = ToolRegistry()
    ingest_tools = build_ingest_tools(ingest) if ingest is not None else []
    catalogue.extend([t for t in ingest_tools if t.surface is None])
    if "kb" in active:
        assert kb is not None
        catalogue.extend(build_kb_tools(kb))
        catalogue.extend([t for t in ingest_tools if t.surface and t.surface.value == "kb"])
    if "db" in active:
        assert db is not None
        catalogue.extend(build_db_tools(db))
        catalogue.extend([t for t in ingest_tools if t.surface and t.surface.value == "db"])
    if "graph" in active:
        assert graph is not None
        catalogue.extend(build_graph_tools(graph))
        catalogue.extend([t for t in ingest_tools if t.surface and t.surface.value == "graph"])
    if "skills" in active:
        assert skills is not None
        catalogue.extend(build_skills_tools(skills))
        catalogue.extend(build_skills_store_tools(skills))
    if "memory" in active:
        assert memory is not None
        catalogue.extend(build_memory_tools(memory))

    ledger = IngestLedger(storage_dir=settings.data.storage_dir, profile=settings.data.profile)
    extra = []
    workspace_active = active if workspace_enable is None else set(workspace_enable)
    extra.extend([spec for spec in workspace_tools(settings, workspace_active)
                  if spec.access != ToolAccess.WRITE or spec.metadata.get('workspace_management') or workspace_active & {'kb','db','graph'}])
    if graph is not None:
        extra.extend(graph_source_tools(ingest))
    catalogue.extend(extra)
    reads = catalogue.select(access={ToolAccess.READ, ToolAccess.UTILITY})
    raw_writes = catalogue.select(access={ToolAccess.WRITE})
    business_writes = ToolRegistry()
    business_writes.extend([raw_writes.get(n) for n in raw_writes.names() if raw_writes.get(n).surface is not None])
    writes = with_receipts(business_writes, ledger)
    if active or any(raw_writes.get(n).metadata.get("workspace_management") for n in raw_writes.names()):
        writes.extend([raw_writes.get(n) for n in raw_writes.names() if raw_writes.get(n).surface is None])
    direct = ToolRegistry()
    direct.extend([reads.get(n) for n in reads.names() if n not in MODEL_TOOLS])
    direct.extend([writes.get(n) for n in writes.names() if n not in MODEL_TOOLS])
    return DataPlane(services=services, tools=direct, hooks=_build_hook_chain(settings),
                     ledger=ledger, profile=settings.data.profile)
