# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""KB tool provider — exposes KB operations as Anthropic tools.

Usage:
    from linkeemem.engine.capabilities.kb import build_kb_service
    from linkeemem.engine.capabilities.kb.tools import build_kb_tools

    kb = build_kb_service(settings, llm_client=client)
    tools = build_kb_tools(kb)
    registry = ToolRegistry(); registry.extend(tools)

The agent loop (Phase 7) consumes `registry.as_anthropic_tools()` and
dispatches tool_use blocks to `registry.get(name).handler(**input)`.
"""
from __future__ import annotations

from typing import Any
from dataclasses import replace

from linkeemem.engine.core.tools import ToolSpec, tool_provider_registry
from linkeemem.engine.core.context import RequestContext
from linkeemem.engine.core.local_paths import file_name
from linkeemem.engine.core.logging import current_context, bind_context
from linkeemem.engine.core.recovery import recovery_summary

from .service import KBService


def _shown(value: Any) -> Any:
    """库外的文件在上传时没复制进库，索引里拿它的绝对路径当文档编号；交给智能体时只留文件名。"""
    return file_name(value)


def _without_local_path(chunk: dict[str, Any]) -> dict[str, Any]:
    """搜索结果交给智能体时不带本机路径。

    source_file 只留在库里的索引上，更新和删除靠它认文件；这里不改库，只改交给出去的那一份。
    """
    shown = dict(chunk)
    metadata = shown.get("metadata")
    if isinstance(metadata, dict):
        shown["metadata"] = {
            key: _shown(value) if key == "source" else value
            for key, value in metadata.items()
            if key != "source_file"
        }
    if "source" in shown:
        shown["source"] = _shown(shown["source"])
    return shown


def build_kb_tools(kb: KBService) -> list[ToolSpec]:
    """Return the concrete ToolSpecs bound to this KBService instance."""

    async def _search_result(query, top_k, filters, version=None, historical=False):
        parent = current_context()
        ctx = replace(parent, extra={**parent.extra, "recovery_events": []}) if parent else RequestContext.new()
        with bind_context(ctx):
            try:
                if not historical:
                    chunks = await kb.search(query, top_k=top_k, filters=filters)
                else:
                    chunks = await kb.search_at_version(query, top_k=top_k, filters=filters, version=version)
            finally:
                if parent is not None:
                    parent.extra.setdefault("recovery_events", []).extend(ctx.extra.get("recovery_events", []))
        return {
            "query": query,
            "top_k": top_k,
            "results": [_without_local_path(chunk) if isinstance(chunk, dict) else chunk for chunk in chunks],
            "count": len(chunks),
            "total_count": None,
            "truncated": len(chunks) >= top_k,
            "next_cursor": None,
            "retrieval": recovery_summary(ctx.extra.get("recovery_events", [])),
        }

    async def _search(query: str, top_k: int = 5, filters: dict | None = None) -> dict:
        return await _search_result(query, top_k, filters)

    async def _search_at_version(query: str, top_k: int = 5, filters: dict | None = None, version: int = None) -> dict:
        return await _search_result(query, top_k, filters, version, historical=True)

    async def _list_documents() -> dict:
        items = await kb.list_documents()
        return {"count": len(items), "items": items}

    async def _reindex() -> dict:
        stats = await kb.reindex()
        return {"status": "ok", **stats}

    async def _count() -> dict:
        return {"chunks": await kb.count()}

    async def _list_versions() -> dict:
        return {"versions": kb.list_versions()}

    async def _rollback(version: int) -> dict:
        return await kb.rollback(version=version)

    tools = [
        ToolSpec(
            name="kb_search",
            description=(
                "Search the knowledge base. When an embedding model is available, "
                "this uses vector or hybrid RAG; otherwise it automatically falls "
                "back to keyword/BM25 search and marks results as degraded. "
                "Use this for any question about the documents you have indexed. "
                "Returns the top-k most relevant chunks with their text, source path, and relevance score."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural-language search query."},
                    "top_k": {
                        "type": "integer",
                        "description": "Maximum number of chunks to return.",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 5,
                    },
                    "filters": {
                        "type": "object",
                        "description": "Optional metadata filter, e.g. {\"source\": \"foo.md\"}.",
                        "additionalProperties": True,
                    },
                },
                "required": ["query"],
            },
            handler=_search,
            metadata={"group": "kb", "surface": "kb", "access": "read"},
        ),
        ToolSpec(
            name="kb_list_documents",
            description="List all documents currently available under the active profile.",
            input_schema={"type": "object", "properties": {}},
            handler=_list_documents,
            metadata={"group": "kb", "surface": "kb", "access": "read"},
        ),
        ToolSpec(
            name="kb_count",
            description="Report how many chunks are currently indexed in the knowledge base.",
            input_schema={"type": "object", "properties": {}},
            handler=_count,
            metadata={"group": "kb", "surface": "kb", "access": "read"},
        ),
        ToolSpec(
            name="kb_reindex",
            description=(
                "Rebuild the knowledge base index from scratch. "
                "Expensive; use only when incremental sync is broken "
                "(corrupted state, manual DB edits, or embedding model change). "
                "Without an embedding model, this rebuilds the keyword/BM25 index."
            ),
            input_schema={"type": "object", "properties": {}},
            handler=_reindex,
            metadata={
                "group": "kb",
                "surface": "kb",
                "access": "write",
                "destructive": True,
                "source_path": str(kb.data_dir),
            },
        ),
    ]

    if kb is not None and hasattr(kb, "vector_store") and kb.vector_store.name == "lancedb":
        # Versioned KB Tools
        tools.extend([
            ToolSpec(
                name="kb_search_at_version",
                description=(
                    "Search the knowledge base (vector RAG) at a specific historical version.. "
                    "Use this for any question about the documents you have indexed. "
                    "Returns the top-k most relevant chunks with their text, source path, and relevance score."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Natural-language search query."},
                        "top_k": {
                            "type": "integer",
                            "description": "Maximum number of chunks to return.",
                            "minimum": 1,
                            "maximum": 50,
                            "default": 5,
                        },
                        "filters": {
                            "type": "object",
                            "description": "Optional metadata filter, e.g. {\"source\": \"foo.md\"}.",
                            "additionalProperties": True,
                        },
                        "version": {
                            "type": "integer",
                            "description": "Version of the knowledge base to search. Use kb_list_versions to see available versions.",
                        }
                    },
                    "required": ["query", "version"],
                },
                handler=_search_at_version,
                metadata={"group": "kb", "surface": "kb", "access": "read"},
            ),
            ToolSpec(
                name="kb_list_versions",
                description="List all available versions of the knowledge base.",
                input_schema={"type": "object", "properties": {}},
                handler=_list_versions,
                metadata={"group": "kb", "surface": "kb", "access": "read"},
            ),
            ToolSpec(
                name="kb_rollback",
                description="Rollback the knowledge base to a previous version, creating a new snapshot of that state.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "version": {
                            "type": "integer",
                            "description": "The version number to rollback to.",
                        },
                    },
                    "required": ["version"],
                },
                handler=_rollback,
                metadata={"group": "kb", "surface": "kb", "access": "write", "destructive": True,},
            ),
        ])

    return tools

# Also expose a factory-style provider through the global registry so the
# agent-assembly layer in Phase 7 can discover KB tools generically.
@tool_provider_registry.register("kb")
class _KBToolProvider:
    def build(self, **services: Any) -> list[ToolSpec]:
        kb = services.get("kb_service")
        if kb is None:
            raise ValueError("kb tool provider requires 'kb_service'")
        return build_kb_tools(kb)


__all__ = ["build_kb_tools"]
