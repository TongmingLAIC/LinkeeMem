"""只读汇总：给内置页面和管理平台看一个库里都有什么。

和 admin_data.py 一样直接读各库的落盘文件，不经过 MCP 工具：内部工具每次要先开 operation，
还会往审计日志里写一行，页面每刷新一次就是好几次调用。某个维度读不到、或者用了页面不认识的
存储提供方时，那一个维度返回 available=False 和原因，不影响其他维度。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from linkeemem.admin_data import _columns, _has_table, _layer_expr, _person_expr, library_root, memory_database
from linkeemem.auth import _profile_name
from linkeemem.paths import SHARED_AGENT

KINDS = ("fact", "preference", "decision", "workflow", "summary", "experience", "skill")
ROUTES = (
    "/admin/requests",
    "/admin/metrics",
    "/admin/overview",
    "/admin/devices",
    "/admin/shortcuts",
    "/admin/kb",
    "/admin/db",
    "/admin/graph",
    "/admin/skills",
    "/admin/evolution",
    "/admin/libraries",
)
DAYS = 30
MAX_DOCUMENTS = 500
MAX_TABLES = 200
MAX_ENTITIES = 30
MAX_NEIGHBORS = 60
# 全图最多带多少个实体、多少条关系。超了只给连接最多的那些，页面会说明还有没画出来的。
MAX_WHOLE_NODES = 300
MAX_WHOLE_EDGES = 1500


def read(server: Any, route: str, workspace: str, query: dict[str, list[str]] | None, team_mode: bool) -> dict[str, Any]:
    """按路由取一个维度的只读汇总。workspace 会先过一遍名字校验，不合法时抛 ValueError。"""
    memory_database(workspace)
    if route == "/admin/requests":
        from linkeemem.request_trace import query as request_query

        return request_query(workspace, query)
    if route == "/admin/metrics":
        from linkeemem.request_trace import summary as request_summary

        return request_summary(workspace, query)
    from linkeemem import admin_core

    core = admin_core.is_core(workspace)
    if route == "/admin/overview":
        return overview(server, workspace, team_mode, core=core)
    if route == "/admin/devices":
        return devices(workspace, _text(query, "device_type"))
    if route == "/admin/shortcuts":
        return shortcuts(server, workspace, team_mode)
    if route == "/admin/kb":
        return admin_core.kb(workspace) if core else kb(workspace)
    if route == "/admin/db":
        return admin_core.db(workspace) if core else db(workspace)
    if route == "/admin/graph":
        if core:
            return admin_core.graph(workspace, _text(query, "q"), _text(query, "entity"), _flag(query, "full"))
        return graph(workspace, _text(query, "q"), _text(query, "entity"), _flag(query, "full"))
    if route == "/admin/skills":
        return skills(workspace)
    if route == "/admin/evolution":
        return evolution(server)
    if route == "/admin/libraries":
        return libraries(server)
    raise ValueError("没有这个接口")


def libraries(server: Any) -> dict[str, Any]:
    """数据目录下已有的库，加上启动时用的那一个。只看目录名，不新建任何东西。"""
    root = library_root()
    found = set()
    for parent in (root / "storage", root / "data" / "profiles"):
        if parent.is_dir():
            found.update(path.name for path in parent.iterdir() if path.is_dir())
    found.add(server.profile)
    return {"items": sorted(name for name in found if _profile_name(name)), "current": server.profile}


def devices(workspace: str, device_type: str = "") -> dict[str, Any]:
    """已接入的设备档案列表（按最近活跃时间倒序）。"""
    from linkeemem.device import list_devices

    items = list_devices(workspace, device_type=device_type, team_mode=False)
    return {"workspace": workspace, "items": items}


def overview(server: Any, workspace: str, team_mode: bool, *, core: bool = False) -> dict[str, Any]:
    """一个库的全貌：记忆按类型、层、成员、时间的分布，加上其他几个维度的数量。"""
    from linkeemem import admin_core

    stats = memory_stats(workspace)
    if core:
        library_kb, library_db, library_graph = admin_core.kb(workspace), admin_core.db(workspace), admin_core.graph(workspace)
    else:
        library_kb = kb(workspace)
        library_db = db(workspace)
        library_graph = graph(workspace, "", "")
    library_devices = devices(workspace)["items"]
    return {
        "workspace": workspace,
        "memories": {key: value for key, value in stats.items() if key != "experiences"},
        "experiences": stats["experiences"],
        "devices": library_devices[:50],
        "counts": {
            "devices": len(library_devices),
            "shortcuts": len(shortcuts(server, workspace, team_mode)["items"]),
            "kbDocuments": library_kb["documentCount"],
            "kbChunks": library_kb["chunks"],
            "tables": library_db["tableCount"],
            "graphNodes": library_graph["nodes"],
            "graphEdges": library_graph["edges"],
            "skills": len(skills(workspace)["items"]),
        },
    }


def memory_stats(workspace: str) -> dict[str, Any]:
    """memory.db 里的统计。一条正文都不往外带，只有数量。"""
    stats: dict[str, Any] = {
        "total": 0,
        "active": 0,
        "archived": 0,
        "byKind": {kind: 0 for kind in KINDS},
        "byLayer": {"team": 0, "member": 0},
        "byPerson": [],
        "byDay": [],
        "recalled": {"never": 0, "calls": 0},
        "vectors": {"built": 0, "total": 0},
        "experiences": {"pending": 0, "approved": 0, "rejected": 0},
    }
    from linkeemem import admin_core

    if admin_core.is_core(workspace):
        return admin_core.memory_stats(workspace)
    created: list[float] = []
    database = memory_database(workspace)
    if database.exists():
        with closing(sqlite3.connect(database)) as connection:
            columns = _columns(connection)
            layer, person = _layer_expr(columns), _person_expr(columns)
            total, active, archived = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(status = 'active'), 0), COALESCE(SUM(status = 'archived'), 0) FROM memory_v2"
            ).fetchone()
            stats.update(total=int(total), active=int(active), archived=int(archived))
            for kind, count in connection.execute(
                "SELECT kind, COUNT(*) FROM memory_v2 WHERE status = 'active' GROUP BY kind ORDER BY 2 DESC, 1"
            ):
                stats["byKind"][str(kind)] = int(count)
            for name, count in connection.execute(
                f"SELECT {layer}, COUNT(*) FROM memory_v2 WHERE status = 'active' GROUP BY 1"
            ):
                stats["byLayer"][str(name or "member")] = int(count)
            people = connection.execute(
                f"""
                SELECT {person} AS owner, COUNT(*) AS total FROM memory_v2
                WHERE status = 'active' AND {layer} = 'member' AND {person} <> ''
                GROUP BY owner
                """
            ).fetchall()
            # 管理平台的「成员记忆」页要按人数，所以这里多给一些；页面上只展示前几名。
            stats["byPerson"] = [
                {"person": str(name), "count": int(count)} for name, count in sorted(people, key=lambda row: (-int(row[1]), str(row[0])))
            ][:200]
            recall = "COALESCE(recall_count, 0)" if "recall_count" in columns else "0"
            never, calls = connection.execute(
                f"SELECT COALESCE(SUM({recall} = 0), 0), COALESCE(SUM({recall}), 0) FROM memory_v2 WHERE status = 'active'"
            ).fetchone()
            stats["recalled"] = {"never": int(never), "calls": int(calls)}
            stats["vectors"] = {"built": 0, "total": int(active)}
            if _has_table(connection, "memory_vec"):
                built = connection.execute(
                    "SELECT COUNT(*) FROM memory_vec v JOIN memory_v2 m ON m.id = v.id WHERE m.status = 'active'"
                ).fetchone()[0]
                stats["vectors"]["built"] = int(built)
            for state, count in connection.execute(
                """
                SELECT COALESCE(json_extract(metadata, '$.status'), 'pending'), COUNT(*)
                FROM memory_v2 WHERE kind = 'experience' AND status = 'active' GROUP BY 1
                """
            ):
                key = str(state)
                stats["experiences"][key] = stats["experiences"].get(key, 0) + int(count)
            created = [
                float(value)
                for (value,) in connection.execute("SELECT created_at FROM memory_v2 WHERE created_at >= ?", (time.time() - DAYS * 86400,))
            ]
    stats["byDay"] = by_day(created)
    return stats


def by_day(created: list[float]) -> list[dict[str, Any]]:
    """最近 DAYS 天每天写了几条，按本地日期，没有写入的日子也占一行。"""
    buckets: Counter[str] = Counter()
    for value in created:
        buckets[datetime.fromtimestamp(value).strftime("%Y-%m-%d")] += 1
    today = datetime.now()
    days = []
    for offset in range(DAYS - 1, -1, -1):
        day = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
        days.append({"day": day, "count": buckets.get(day, 0)})
    return days


def shortcuts(server: Any, workspace: str, team_mode: bool) -> dict[str, Any]:
    """常用语。团队模式下每条记着所属团队，但所有团队存在同一个库里；个人模式是启动库的那一份。"""
    rows = server.evolution.store.list_shortcuts(workspace if team_mode else SHARED_AGENT, 500)
    items = [
        {
            "id": str(row["id"]),
            "description": str(row["description"] or ""),
            "scene": str(row["scene_summary"] or ""),
            "tags": _tags(row["tags"]),
            # 经验库里的时间有的是毫秒，接口统一回 Unix 秒。
            "createdAt": _seconds(row["created_at"]),
            "updatedAt": _seconds(row["updated_at"]),
        }
        for row in rows
    ]
    return {"workspace": workspace, "scope": "team" if team_mode else "shared", "items": items}


def _kb_index_counts(storage: Path, backend: str) -> tuple[int, int]:
    """只读统计现有索引，不创建集合，不加载向量模型。"""
    if backend == "keyword":
        with closing(_readonly(storage / "keyword" / "kb_default.sqlite3")) as connection:
            row = connection.execute("SELECT COUNT(*), COUNT(DISTINCT document) FROM chunks").fetchone()
    elif backend == "chroma":
        # Chroma 的元数据在 SQLite；不启动 PersistentClient，避免初始化或迁移数据库。
        with closing(_readonly(storage / "chroma" / "chroma.sqlite3")) as connection:
            row = connection.execute("""
                SELECT COUNT(*), COUNT(DISTINCT source) FROM (
                    SELECT e.id, COALESCE(
                        MAX(CASE WHEN m.key='_source' THEN NULLIF(m.string_value, '') END),
                        MAX(CASE WHEN m.key='source' THEN NULLIF(m.string_value, '') END),
                        MAX(CASE WHEN m.key='source_file' THEN NULLIF(m.string_value, '') END)
                    ) AS source
                    FROM embeddings e
                    JOIN segments s ON s.id=e.segment_id AND s.scope='METADATA'
                    JOIN collections c ON c.id=s.collection
                    JOIN databases d ON d.id=c.database_id
                    LEFT JOIN embedding_metadata m ON m.id=e.id
                        AND m.key IN ('source', '_source', 'source_file')
                    WHERE c.name='kb_default' AND d.name='default_database'
                        AND d.tenant_id='default_tenant'
                    GROUP BY e.id
                )
            """).fetchone()
    elif backend == "lancedb":
        import lancedb

        database = lancedb.connect(storage / "lancedb")
        try:
            table = database.open_table("kb_default")
            sources: set[str] = set()
            chunks = int(table.count_rows())
            # 只取来源元数据，分页读取，不把正文或向量载入页面进程。
            for offset in range(0, chunks, 1000):
                for item in table.search().select(["metadata"]).offset(offset).limit(1000).to_list():
                    metadata = item.get("metadata") or {}
                    if isinstance(metadata, str):
                        metadata = json.loads(metadata)
                    source = metadata.get("source") or metadata.get("_source") or metadata.get("source_file")
                    if source:
                        sources.add(str(source))
            return chunks, len(sources)
        finally:
            database.close()
    else:
        raise ValueError("unsupported index storage")
    return int(row[0]), int(row[1])


def _kb_backend(storage: Path) -> tuple[str, dict, list[str]]:
    """识别当前库使用的检索后端，忽略已切换后遗留的索引目录。"""
    keyword_manifest = _read_json(storage / "keyword_index_manifest.json")
    manifest = keyword_manifest or _read_json(storage / "kb_index_manifest.json") or {}
    embedding_provider = str(manifest.get("embedding_provider") or "")
    candidates = [name for name, path in (
        ("keyword", storage / "keyword" / "kb_default.sqlite3"),
        ("chroma", storage / "chroma" / "chroma.sqlite3"),
        ("lancedb", storage / "lancedb" / "kb_default.lance"),
    ) if path.exists()]
    backend = ""
    if embedding_provider == "keyword":
        backend = "keyword"
    elif keyword_manifest:
        # 不把损坏或不认识的清单当成一个可用的关键词索引。
        backend = "unknown"
    else:
        configured = os.environ.get("LINKEE__KB__VECTOR_STORE", "").strip()
        if configured and (candidates or manifest):
            backend = configured
        elif len(candidates) == 1:
            backend = candidates[0]
        elif candidates or manifest:
            backend = "unknown"
    return backend, manifest, candidates


def kb(workspace: str) -> dict[str, Any]:
    """资料清单与现有索引统计；向量提供方和索引存储分别展示。"""
    root = library_root()
    documents = [
        {**item, "path": str(item.get("path") or "").replace("\\", "/")}
        for item in _documents(root / "data" / "profiles" / workspace)
    ]
    # 文档数只数资料本身；分块文件和三元组的证据文件算索引产物，在清单里单列。
    document_count = sum(1 for item in documents if item.get("kind") == "docs")
    by_kind: Counter[str] = Counter(str(item.get("kind") or "docs") for item in documents)
    storage = root / "storage" / workspace
    backend, manifest, candidates = _kb_backend(storage)
    embedding_provider = str(manifest.get("embedding_provider") or "")
    result: dict[str, Any] = {
        "workspace": workspace,
        "available": True,
        "reason": "",
        "provider": backend,
        "embeddingProvider": embedding_provider,
        "embeddingModel": str(manifest.get("embedding_model") or ""),
        "indexStatus": "missing",
        "statisticsAvailable": True,
        "documentCount": document_count,
        "fileCount": len(documents),
        "byKind": dict(by_kind.most_common()),
        "documents": documents[:MAX_DOCUMENTS],
        "chunks": 0,
        "indexedDocuments": 0,
    }
    if backend or manifest:
        try:
            if backend not in candidates:
                raise ValueError("index storage unavailable")
            chunks, indexed = _kb_index_counts(storage, backend)
            result.update(chunks=chunks, indexedDocuments=indexed, indexStatus="ready" if chunks else "empty")
        except Exception:
            # 统计失败不等于没有索引；也不把异常里的本地路径或配置返回给页面。
            result.update(available=False, statisticsAvailable=False, chunks=None, indexedDocuments=None,
                          indexStatus="unknown", reason=f"暂无法统计 {backend or '未知类型'} 索引；请检查存储是否可读及对应依赖是否可用")
    elif not documents:
        result["reason"] = "还没有导入过文档"
    return result


def db(workspace: str) -> dict[str, Any]:
    """数据表：默认是每个库一个 sqlite 文件，表名列出来，带上列和行数。"""
    result: dict[str, Any] = {"workspace": workspace, "available": True, "reason": "", "tableCount": 0, "tables": []}
    dialect = (os.environ.get("LINKEE__DB__DIALECT", "") or "sqlite").strip().lower()
    database = library_root() / "storage" / workspace / "demo.db"
    dsn = (os.environ.get("LINKEE__DB__DSN", "") or "").strip()
    if dsn:
        if not dsn.startswith("sqlite:///"):
            return {**result, "available": False, "reason": f"数据表连的是外部数据库（{dialect}），页面暂不读取"}
        database = Path(dsn[len("sqlite:///") :]).expanduser()
    elif dialect != "sqlite":
        return {**result, "available": False, "reason": f"数据表用的是 {dialect}，页面暂只读取 sqlite"}
    if not database.exists():
        result["reason"] = "还没有导入过数据表"
        return result
    with closing(_readonly(database)) as connection:
        names = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        result["tableCount"] = len(names)
        for name in names[:MAX_TABLES]:
            quoted = '"' + name.replace('"', '""') + '"'
            # PRAGMA 把 INTEGER PRIMARY KEY 的 notnull 报成 0，主键本身不会为空。
            columns = [
                {"name": str(row[1]), "type": str(row[2] or ""), "nullable": not row[3] and not bool(row[5]), "primary": bool(row[5])}
                for row in connection.execute(f"PRAGMA table_info({quoted})")
            ]
            try:
                rows: int | None = int(connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
            except sqlite3.Error:
                rows = None
            result["tables"].append({"name": name, "columns": columns, "rows": rows})
    return result


def graph(workspace: str, needle: str = "", entity: str = "", full: bool = False) -> dict[str, Any]:
    """知识图谱：节点和边的数量、类型分布；给了 q 就搜实体，给了 entity 就带上它的邻居，full 为真时带上整张图。"""
    document = _read_json(library_root() / "storage" / workspace / "graph.json") or {}
    nodes = [item for item in document.get("nodes") or [] if isinstance(item, dict) and item.get("id")]
    edges = [item for item in document.get("edges") or [] if isinstance(item, dict) and item.get("src") and item.get("dst")]
    result: dict[str, Any] = {
        "workspace": workspace,
        "nodes": len(nodes),
        "edges": len(edges),
        "nodeTypes": dict(Counter(str(item.get("type") or "entity") for item in nodes).most_common()),
        "relations": dict(Counter(str(item.get("rel") or "related") for item in edges).most_common()),
        "entities": [],
        "around": None,
        "missing": "",
    }
    by_id = {str(item["id"]): item for item in nodes}
    if needle:
        lowered = needle.lower()
        result["entities"] = [
            _node(item) for item in nodes if lowered in f"{item.get('id', '')} {item.get('label', '')}".lower()
        ][:MAX_ENTITIES]
    if entity:
        center = by_id.get(entity)
        if center is None:
            result["missing"] = entity
        else:
            linked: list[dict[str, Any]] = []
            others: dict[str, dict[str, Any]] = {}
            for item in edges:
                source, target = str(item["src"]), str(item["dst"])
                if entity not in (source, target):
                    continue
                other = target if source == entity else source
                edge = {
                    "source": source,
                    "target": target,
                    "relation": str(item.get("rel") or "related"),
                    "weight": item.get("w", 1),
                    "direction": "out" if source == entity else "in",
                }
                if item.get("memoryId"):
                    edge["memoryId"] = str(item["memoryId"])
                linked.append(edge)
                if other not in others:
                    others[other] = _node(by_id.get(other) or {"id": other, "label": other})
                if len(linked) >= MAX_NEIGHBORS:
                    break
            result["around"] = {"center": _node(center), "nodes": list(others.values()), "edges": linked}
    if full:
        result["graph"] = whole_graph(nodes, edges)
    return result


def whole_graph(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> dict[str, Any]:
    """整张图的实体和关系，给页面画全图用。不带属性，只带页面要画的：标识、名称、类型、关系和权重。

    实体或关系太多时只给连接最多的那些，两端都在图里的关系才带出去；truncated 告诉页面有没有省略。
    """
    degree: Counter[str] = Counter()
    for item in edges:
        degree[str(item["src"])] += 1
        degree[str(item["dst"])] += 1
    ordered = sorted(nodes, key=lambda item: (-degree[str(item["id"])], str(item["id"])))
    kept = ordered[:MAX_WHOLE_NODES]
    shown_ids = {str(item["id"]) for item in kept}
    # 对端不在图里的关系画不出来，不算省略。
    drawable = [item for item in edges if str(item["src"]) in shown_ids and str(item["dst"]) in shown_ids]
    shown = drawable[:MAX_WHOLE_EDGES]
    return {
        "nodes": [
            {"id": str(item["id"]), "label": str(item.get("label") or item["id"]), "type": str(item.get("type") or "entity")}
            for item in kept
        ],
        "edges": [
            {
                "source": str(item["src"]),
                "target": str(item["dst"]),
                "relation": str(item.get("rel") or "related"),
                "weight": _weight(item.get("w", 1)),
            }
            for item in shown
        ],
        "truncated": len(kept) < len(nodes) or len(shown) < len(drawable),
    }


def _weight(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 1.0
    return number if math.isfinite(number) else 1.0


def skills(workspace: str) -> dict[str, Any]:
    """技能：随包带的，加上这个库里自己生成的。同名时库里的覆盖随包的。"""
    from linkeemem.engine.capabilities.skills.loader import discover_skills
    from linkeemem.engine.config import DataConfig

    data = DataConfig(profile=workspace)
    root = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    if root:
        data.base_dir = Path(root).expanduser().resolve()
    items: dict[str, dict[str, Any]] = {}
    for manifest in discover_skills(Path(data.skills_dir)):
        items[manifest.name] = _skill(manifest, "builtin")
    for manifest in discover_skills(Path(data.profile_skills_dir)):
        items[manifest.name] = _skill(manifest, "profile")
    return {"workspace": workspace, "items": list(items.values())}


def evolution(server: Any) -> dict[str, Any]:
    """经验沉淀的设置和运行情况。数据目录的路径不带出去。"""
    status = dict(server.evolution.status())
    status.pop("dataDir", None)
    status.pop("product", None)
    return status


def _skill(manifest: Any, source: str) -> dict[str, Any]:
    return {
        "name": manifest.name,
        "description": manifest.description,
        "keywords": list(manifest.keywords),
        "version": manifest.version,
        "source": source,
    }


def _node(item: dict[str, Any]) -> dict[str, Any]:
    props = (item.get("props") or {}) if isinstance(item.get("props"), dict) else {}
    shown = {}
    for key, value in props.items():
        if isinstance(value, (str, int, float, bool)) and value != "":
            shown[str(key)] = str(value)[:200]
        if len(shown) >= 20:
            break
    identifier = str(item.get("id"))
    return {
        "id": identifier,
        "label": str(item.get("label") or identifier),
        "type": str(item.get("type") or "entity"),
        "props": shown,
    }


def _documents(data_dir: Path) -> list[dict[str, Any]]:
    from linkeemem.engine.capabilities.kb.indexer import document_listing

    return document_listing(data_dir)


def _readonly(path: Path) -> sqlite3.Connection:
    # 只读打开：文件不在时不会凭空建一个空的出来。
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _tags(raw: Any) -> list[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [raw]
    return [str(item) for item in raw if str(item)] if isinstance(raw, list) else []


def _seconds(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number / 1000 if number > 1e11 else number


def _text(query: dict[str, list[str]] | None, key: str) -> str:
    return str((query or {}).get(key, [""])[0]).strip()[:200]


def _flag(query: dict[str, list[str]] | None, key: str) -> bool:
    return _text(query, key).lower() in {"1", "true", "yes", "on"}
