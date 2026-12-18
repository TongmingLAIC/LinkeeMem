# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""Graph tools exposed to the agent."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from linkeemem.engine.core.local_paths import file_name, is_local_path
from linkeemem.engine.core.tools import ToolSpec, tool_provider_registry

from .service import GraphService

# 这几项是引擎自己认文件、认工作区用的，和来源的真实路径是一回事，不交给智能体；来源由 source 带着。
_INTERNAL_SOURCE_KEYS = frozenset({"_source_path", "_lineage_root", "source_file"})


def _stored_copy(value: Any, evidence_dir: Path | None) -> bool:
    """是不是引擎自己存下来的那份证据（资料目录下 triplets/evidence 里的副本）。"""
    if evidence_dir is None:
        return False
    try:
        Path(value).resolve().relative_to(evidence_dir)
    except (ValueError, OSError):
        return False
    return True


def _shown_locator(locator: dict[str, Any], evidence_dir: Path | None) -> dict[str, Any]:
    """证据的位置：来源文件只留文件名，引擎自己存的那份副本不提，字符位置这些照旧。"""
    return {
        key: file_name(value) for key, value in locator.items()
        if not (is_local_path(value) and _stored_copy(value, evidence_dir))
    }


def _shown_edge(edge: dict[str, Any], evidence_dir: Path | None) -> dict[str, Any]:
    """图谱查询交给智能体的一条关系：不带路径。

    路径照旧留在库里的记录上（证据文件、_source_path，更新和撤回靠它们认文件），这里只改交出去的这一份。
    """
    shown = dict(edge)
    properties = shown.get("properties")
    if isinstance(properties, dict):
        shown["properties"] = {
            key: file_name(value) for key, value in properties.items() if key not in _INTERNAL_SOURCE_KEYS
        }
    evidence = shown.get("evidence")
    if isinstance(evidence, list):
        shown["evidence"] = [
            {**item, "locator": _shown_locator(item["locator"], evidence_dir)}
            if isinstance(item, dict) and isinstance(item.get("locator"), dict) else item
            for item in evidence
        ]
    return shown


def _evidence_dir(graph: Any) -> Path | None:
    data_dir = getattr(graph, "data_dir", None)
    return (data_dir / "triplets" / "evidence").resolve() if data_dir is not None else None


def build_graph_tools(graph: GraphService) -> list[ToolSpec]:
    async def _search(query: str, top_k: int = 5) -> dict:
        entities = await graph.search_entities(query, top_k=top_k)
        return {"query": query, "count": len(entities), "entities": entities}

    async def _traverse(
        start: str,
        max_hops: int = 2,
        relation_filter: list[str] | None = None,
        max_results: int = 100,
    ) -> dict:
        paths = await graph.traverse(
            start, max_hops=max_hops, relation_filter=relation_filter,
            max_results=max_results + 1,
        )
        truncated = len(paths) > max_results
        visible = paths[:max_results]
        evidence_dir = _evidence_dir(graph)
        return {
            "start": start, "max_hops": max_hops, "count": len(visible),
            "total_count": len(paths), "truncated": truncated,
            "next_cursor": max_results if truncated else None,
            "paths": [{**path, "edges": [_shown_edge(edge, evidence_dir) for edge in path["edges"]]}
                      for path in visible],
        }

    async def _neighbors(
        entity: str,
        direction: str = "both",
        relation_filter: list[str] | None = None,
        limit: int = 100,
    ) -> dict:
        edges = await graph.neighbors(
            entity, direction=direction, relation_filter=relation_filter, limit=limit + 1,
        )
        truncated = len(edges) > limit
        visible = edges[:limit]
        evidence_dir = _evidence_dir(graph)
        return {
            "entity": entity, "direction": direction, "count": len(visible),
            "total_count": len(edges), "truncated": truncated,
            "next_cursor": limit if truncated else None,
            "edges": [_shown_edge(edge, evidence_dir) for edge in visible],
        }

    async def _upsert(triples: list[dict]) -> dict:
        from linkeemem.terms import canonical, vocabulary

        storage = getattr(graph, "storage_dir", None)
        words = vocabulary(storage / "memory.db") if storage else ()
        if words:
            triples = [
                {**item, **{key: canonical(item[key], words) for key in ("subject", "object")
                           if isinstance(item.get(key), str)}}
                for item in triples
            ]
        return await graph.upsert(triples)

    async def _schema():
        return graph.store.schema()

    return [
        ToolSpec(name='graph_schema', description='Discover observed node types and relation names before graph search.',
                 input_schema={'type': 'object', 'properties': {}}, handler=_schema,
                 metadata={'surface': 'graph', 'access': 'read'}),
        ToolSpec(
            name="graph_search_entities",
            description=(
                "Find entities in the knowledge graph by name or alias. "
                "Use this first when the user names a concept — you need the entity id "
                "before you can traverse or look up neighbours."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Entity name or alias."},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                },
                "required": ["query"],
            },
            handler=_search,
            metadata={"group": "graph", "surface": "graph", "access": "read"},
        ),
        ToolSpec(
            name="graph_traverse",
            description=(
                "Walk the knowledge graph from a starting entity, up to N hops. "
                "Returns a bounded set of paths sorted by average edge weight. "
                "Optional relation_filter restricts which relations you follow (e.g. [\"works_at\", \"located_in\"])."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "Entity id to start from."},
                    "max_hops": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                    "relation_filter": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional allow-list of relation names.",
                    },
                    "max_results": {
                        "type": "integer", "minimum": 1, "maximum": 500, "default": 100,
                        "description": "Hard cap on returned paths.",
                    },
                },
                "required": ["start"],
            },
            handler=_traverse,
            metadata={"group": "graph", "surface": "graph", "access": "read"},
        ),
        ToolSpec(
            name="graph_neighbors",
            description=(
                "Return every edge incident to an entity. "
                "Use direction='out' for what the entity relates TO, 'in' for what relates to it, 'both' for both; "
                "use relation_filter to preserve relation semantics such as required input versus produced output."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity": {"type": "string"},
                    "direction": {
                        "type": "string",
                        "enum": ["out", "in", "both"],
                        "default": "both",
                    },
                    "relation_filter": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Only return these exact relation types.",
                    },
                    "limit": {
                        "type": "integer", "minimum": 1, "maximum": 500, "default": 100,
                    },
                },
                "required": ["entity"],
            },
            handler=_neighbors,
            metadata={"group": "graph", "surface": "graph", "access": "read"},
        ),
        ToolSpec(
            name="graph_upsert_triples",
            description=(
                "Add or update one or more (subject, relation, object) triples in the graph. "
                "Use when the user asks you to remember a new fact; prefer graph_search_entities first to avoid duplicates."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "triples": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "subject": {"type": "string"},
                                "relation": {"type": "string"},
                                "object": {"type": "string"},
                                "subject_type": {"type": "string", "default": "entity"},
                                "object_type": {"type": "string", "default": "entity"},
                                "confidence": {"type": "number", "default": 1.0},
                                "source": {"type": ["string", "null"]},
                                "evidence": {"type": "array", "items": {
                                    "type": "object", "properties": {
                                        "source_id": {"type": "string"},
                                        "source_version": {"type": "string"},
                                        "locator": {"type": "object"},
                                        "method": {"type": "string", "enum": ["explicit", "extracted", "inferred"]},
                                        "pipeline_version": {"type": "string"},
                                    }, "required": ["source_id", "source_version"],
                                }},
                            },
                            "required": ["subject", "relation", "object"],
                        },
                    },
                },
                "required": ["triples"],
            },
            handler=_upsert,
            metadata={
                "group": "graph",
                "surface": "graph",
                "access": "write",
                "destructive": True,
            },
        ),
    ]


@tool_provider_registry.register("graph")
class _GraphToolProvider:
    def build(self, **services: Any) -> list[ToolSpec]:
        graph = services.get("graph_service")
        if graph is None:
            raise ValueError("graph tool provider requires 'graph_service'")
        return build_graph_tools(graph)


__all__ = ["build_graph_tools"]
