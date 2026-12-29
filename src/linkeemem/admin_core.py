"""核心模式下管理平台读写 core.db 的适配。字段名和返回结构与旧管理接口保持一致。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from linkeemem.auth import _profile_name
from linkeemem.paths import product_root

# 控制台总览按这些类别展示，核心里的 rule、procedure、episode 按对应位置合并或单列。
_LEGACY_KINDS = ("fact", "preference", "decision", "workflow", "summary", "experience", "skill")
_KIND_ALIASES = {"rule": "workflow", "procedure": "experience"}


def library_root() -> Path:
    root = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    return Path(root).expanduser() if root else product_root() / "data" / "memory"


def core_database(workspace: str) -> Path:
    if not _profile_name(workspace):
        raise ValueError("团队名不正确")
    return library_root() / "storage" / workspace / "core.db"


def is_core(workspace: str) -> bool:
    """库目录里是 core.db 而不是 memory.db 时，管理接口走核心适配。

    还没写入过的新库在默认的核心模式下也按核心展示；显式 legacy 时才回旧页面。
    """
    if not _profile_name(workspace):
        return False
    path = core_database(workspace)
    if path.with_name("memory.db").exists():
        return False
    if path.is_file():
        return True
    from linkeemem.memory_port import core_mode

    return core_mode()


def _epoch(value: Any) -> float | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})")}


def _read(workspace: str) -> sqlite3.Connection | None:
    path = core_database(workspace)
    if not path.is_file():
        return None
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _device(metadata: dict[str, Any]) -> dict[str, Any] | None:
    raw = metadata.get("device")
    if not isinstance(raw, dict) or not str(raw.get("id") or "").strip():
        return None
    dev: dict[str, Any] = {"id": str(raw["id"]), "type": str(raw.get("type") or "unknown"),
                           "name": str(raw.get("name") or raw.get("id") or "")}
    if str(raw.get("platform") or "").strip():
        dev["platform"] = str(raw["platform"])
    return dev


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_memories(workspace: str, limit: int = 200, *, query: str = "", kind: str = "", person: str = "",
                  layer: str = "", device: str = "", device_type: str = "", state: str = "active",
                  since: float | None = None, until: float | None = None, sort: str = "created") -> list[dict[str, Any]]:
    db = _read(workspace)
    if db is None:
        return []
    try:
        columns = _columns(db, "memories")
        recall = "recall_count" if "recall_count" in columns else "0"
        last = "last_recalled_at" if "last_recalled_at" in columns else "''"
        clauses: list[str] = []
        params: list[Any] = []
        chosen = state if state in {"active", "archived", "all"} else "active"
        if chosen != "all":
            clauses.append("status = ?")
            params.append(chosen)
        if kind.strip():
            wanted = kind.strip()
            mapped = _KIND_ALIASES.get(wanted, wanted)
            clauses.append("(public_kind = ? OR kind = ? OR public_kind = ? OR kind = ?)")
            params.extend([wanted, wanted, mapped, mapped])
        if person.strip():
            clauses.append("person = ?")
            params.append(person.strip())
        if layer.strip():
            clauses.append("layer = ?")
            params.append(layer.strip())
        if device.strip():
            wanted_device = device.strip()
            clauses.append("(COALESCE(json_extract(metadata,'$.device.id'),'') = ? "
                           "OR COALESCE(json_extract(metadata,'$.agent'),'') = ? OR person = ?)")
            params.extend([wanted_device, wanted_device, wanted_device])
        if device_type.strip():
            from linkeemem.device import normalize_device_type

            clauses.append("COALESCE(json_extract(metadata,'$.device.type'),'') = ?")
            params.append(normalize_device_type(device_type))
        if since is not None:
            clauses.append("COALESCE(CAST(strftime('%s', recorded_at) AS REAL), 0) >= ?")
            params.append(since)
        if until is not None:
            clauses.append("COALESCE(CAST(strftime('%s', recorded_at) AS REAL), 0) <= ?")
            params.append(until)
        if query.strip():
            clauses.append("text LIKE ? ESCAPE '\\'")
            params.append("%" + _like(query.strip()) + "%")
        where = " AND ".join(clauses) if clauses else "1 = 1"
        order = {"created": "recorded_at DESC, id", "updated": "updated_at DESC, id",
                 "recall": f"{recall} DESC, recorded_at DESC, id"}.get(sort, "recorded_at DESC, id")
        rows = db.execute(
            f"""SELECT id, public_kind, kind, layer, person, status, project, supersedes, origin, text,
                       metadata, recorded_at, occurred_at, updated_at, {recall} AS recalls, {last} AS last_recall
                FROM memories WHERE {where} ORDER BY {order} LIMIT ?""",
            (*params, max(1, min(int(limit), 1000))),
        ).fetchall()
    finally:
        db.close()
    items = []
    for row in rows:
        metadata = json.loads(row["metadata"] or "{}")
        entry: dict[str, Any] = {
            "id": row["id"], "kind": str(row["public_kind"] or row["kind"] or "fact"),
            "layer": str(row["layer"] or "member"), "person": str(row["person"] or ""),
            "agent": str(metadata.get("agent") or ""), "status": str(metadata.get("status") or ""),
            "recordStatus": str(row["status"] or "active"), "pinned": metadata.get("pinned") is True,
            "project": str(row["project"] or ""),
            "supersedes": str(row["supersedes"] or metadata.get("supersedes") or ""),
            "origin": str(row["origin"] or "agent"),
            "excerpt": str(row["text"] or "").replace("\n", " ")[:240],
            "createdAt": _epoch(row["recorded_at"]), "occurredAt": row["occurred_at"] or "",
            "updatedAt": _epoch(row["updated_at"]), "recallCount": int(row["recalls"] or 0),
            "lastRecalledAt": _epoch(row["last_recall"]),
        }
        dev = _device(metadata)
        if dev is not None:
            entry["device"] = dev
        items.append(entry)
    return items


def get_memory(workspace: str, item_id: str) -> dict[str, Any]:
    if not item_id.strip():
        raise ValueError("缺少 id")
    db = _read(workspace)
    if db is None:
        raise ValueError("记忆不存在")
    try:
        columns = _columns(db, "memories")
        recall = "recall_count" if "recall_count" in columns else "0"
        last = "last_recalled_at" if "last_recalled_at" in columns else "''"
        row = db.execute(
            f"""SELECT id, public_kind, kind, layer, person, scope, status, project, supersedes, origin, text,
                       metadata, recorded_at, occurred_at, updated_at, {recall} AS recalls, {last} AS last_recall
                FROM memories WHERE id = ?""", (item_id,)).fetchone()
        if row is None:
            raise ValueError("记忆不存在")
        successor = db.execute(
            "SELECT id FROM memories WHERE status='active' AND supersedes=? LIMIT 1", (item_id,)).fetchone()
        has_vector = bool(db.execute("SELECT 1 FROM memory_vec WHERE id=?", (item_id,)).fetchone())
        evidence = []
        if "evidence" in {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}:
            for item in db.execute(
                """SELECT e.segment_id, e.method, e.confidence, e.created_at, s.text
                   FROM evidence e JOIN segments s ON s.id=e.segment_id
                   WHERE e.memory_id=? AND e.withdrawn_at='' ORDER BY e.rowid""", (item_id,)):
                evidence.append({"segmentId": item["segment_id"], "method": item["method"],
                                 "confidence": item["confidence"], "createdAt": _epoch(item["created_at"]),
                                 "quote": item["text"][:400]})
    finally:
        db.close()
    metadata = json.loads(row["metadata"] or "{}")
    body: dict[str, Any] = {
        "id": row["id"], "kind": str(row["public_kind"] or row["kind"] or "fact"),
        "layer": str(row["layer"] or "member"), "person": str(row["person"] or metadata.get("agent") or ""),
        "agent": str(metadata.get("agent") or ""), "scope": str(row["scope"] or "profile"),
        "status": str(metadata.get("status") or ""), "unverified": metadata.get("unverified", []),
        "termIssues": metadata.get("termIssues", []), "redacted": metadata.get("redacted", 0),
        "recordStatus": str(row["status"] or "active"), "pinned": metadata.get("pinned") is True,
        "project": str(row["project"] or ""),
        "supersedes": str(row["supersedes"] or metadata.get("supersedes") or ""),
        "replacedBy": str(successor[0]) if successor else "", "origin": str(row["origin"] or "agent"),
        "content": str(row["text"] or ""), "createdAt": _epoch(row["recorded_at"]),
        "updatedAt": _epoch(row["updated_at"]), "occurredAt": row["occurred_at"] or "",
        "recallCount": int(row["recalls"] or 0), "lastRecalledAt": _epoch(row["last_recall"]),
        "hasVector": has_vector, "evidence": evidence,
    }
    dev = _device(metadata)
    if dev is not None:
        body["device"] = dev
    return body


def _load(workspace: str, item_id: str) -> sqlite3.Row:
    if not item_id.strip():
        raise ValueError("缺少 id")
    db = _read(workspace)
    if db is None:
        raise ValueError("记忆不存在")
    try:
        row = db.execute("SELECT * FROM memories WHERE id=?", (item_id,)).fetchone()
    finally:
        db.close()
    if row is None:
        raise ValueError("记忆不存在")
    return row


def _core(workspace: str):
    from linkeemem.core import Core

    return Core(core_database(workspace))


def pin_memory(workspace: str, item_id: str, pinned: bool) -> dict[str, Any]:
    if not isinstance(pinned, bool):
        raise ValueError("请用布尔值 pinned 设置或取消置顶")
    _load(workspace, item_id)
    with _core(workspace).write() as db:
        changed = db.execute(
            """UPDATE memories SET metadata=json_set(COALESCE(metadata,'{}'),'$.pinned',json(?)),
                   updated_at=? WHERE id=? AND status='active'""",
            (json.dumps(pinned), _iso(time.time()), item_id))
        if changed.rowcount != 1:
            raise ValueError("找不到可置顶的有效记忆，请先刷新列表")
    return {"workspace": workspace, "id": item_id, "pinned": pinned}


def update_memory(workspace: str, item_id: str, content: str) -> dict[str, Any]:
    text = content.strip()
    if not text:
        raise ValueError("记忆正文不能为空")
    if len(text) > 200_000:
        raise ValueError("记忆正文太长")
    row = _load(workspace, item_id)
    from linkeemem.core import entities
    from linkeemem.core.search_text import content_key, index_terms

    metadata = json.loads(row["metadata"] or "{}")
    with _core(workspace).write() as db:
        words = tuple(entities.vocabulary(db, str(row["project"] or "")))
        db.execute(
            """UPDATE memories SET text=?, terms=?, content_key=?, metadata=?, updated_at=? WHERE id=?""",
            (text, index_terms(text, words), content_key(text) or row["content_key"],
             json.dumps(metadata, ensure_ascii=False), _iso(time.time()), item_id))
        db.execute("DELETE FROM memory_vec WHERE id=?", (item_id,))
    return get_memory(workspace, item_id)


def set_memory_status(workspace: str, item_id: str, status: str) -> dict[str, Any]:
    if status not in {"active", "archived"}:
        raise ValueError("状态只能是 active 或 archived")
    row = _load(workspace, item_id)
    from linkeemem.core import lifecycle

    core = _core(workspace)
    with core.write() as db:
        if status == "archived":
            lifecycle.archive_memory(db, row["id"], "manual")
        elif not lifecycle.restore_memory(db, row["id"]):
            if row["status"] != "active":
                raise ValueError("这条记忆不能恢复")
    return get_memory(workspace, item_id)


def delete_memory(workspace: str, item_id: str) -> dict[str, Any]:
    row = _load(workspace, item_id)
    with _core(workspace).write() as db:
        db.execute("DELETE FROM memory_vec WHERE id=?", (row["id"],))
        db.execute("DELETE FROM memories WHERE id=?", (row["id"],))
    return {"id": row["id"], "deleted": True, "hard": True}


def memory_stats(workspace: str) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "total": 0, "active": 0, "archived": 0, "byKind": {kind: 0 for kind in _LEGACY_KINDS},
        "byLayer": {"team": 0, "member": 0}, "byPerson": [], "byDay": [],
        "recalled": {"never": 0, "calls": 0}, "vectors": {"built": 0, "total": 0},
        "experiences": {"pending": 0, "approved": 0, "rejected": 0},
    }
    db = _read(workspace)
    if db is None:
        from linkeemem.admin_views import by_day

        stats["byDay"] = by_day([])
        return stats
    try:
        columns = _columns(db, "memories")
        recall = "COALESCE(recall_count, 0)" if "recall_count" in columns else "0"
        total, active, archived = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(status='active'),0), COALESCE(SUM(status='archived'),0) FROM memories"
        ).fetchone()
        stats.update(total=int(total), active=int(active), archived=int(archived))
        for kind, count in db.execute(
                "SELECT COALESCE(NULLIF(public_kind,''), kind), COUNT(*) FROM memories WHERE status='active' GROUP BY 1"):
            key = _KIND_ALIASES.get(str(kind), str(kind))
            stats["byKind"][key] = stats["byKind"].get(key, 0) + int(count)
        for name, count in db.execute(
                "SELECT layer, COUNT(*) FROM memories WHERE status='active' GROUP BY 1"):
            stats["byLayer"][str(name or "member")] = int(count)
        people = db.execute(
            """SELECT person, COUNT(*) AS total FROM memories
               WHERE status='active' AND layer='member' AND person<>'' GROUP BY person"""
        ).fetchall()
        stats["byPerson"] = [{"person": str(r[0]), "count": int(r[1])}
                             for r in sorted(people, key=lambda r: (-int(r[1]), str(r[0])))][:200]
        never, calls = db.execute(
            f"SELECT COALESCE(SUM({recall}=0),0), COALESCE(SUM({recall}),0) FROM memories WHERE status='active'"
        ).fetchone()
        stats["recalled"] = {"never": int(never), "calls": int(calls)}
        stats["vectors"]["total"] = int(active)
        if "memory_vec" in {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}:
            stats["vectors"]["built"] = int(db.execute(
                "SELECT COUNT(*) FROM memory_vec v JOIN memories m ON m.id=v.id WHERE m.status='active'"
            ).fetchone()[0])
        created = [stamp for (raw,) in db.execute(
            "SELECT recorded_at FROM memories WHERE COALESCE(CAST(strftime('%s', recorded_at) AS REAL),0) >= ?",
            (time.time() - 30 * 86400,)) if (stamp := _epoch(raw)) is not None]
    finally:
        db.close()
    from linkeemem.admin_views import by_day

    stats["byDay"] = by_day(created)
    return stats


def kb(workspace: str) -> dict[str, Any]:
    """核心里的文档资料：doc 片段按来源聚合，表格行单独计。"""
    result: dict[str, Any] = {
        "workspace": workspace, "available": True, "reason": "", "provider": "keyword",
        "embeddingProvider": "", "embeddingModel": "", "indexStatus": "missing", "statisticsAvailable": True,
        "documentCount": 0, "fileCount": 0, "byKind": {}, "documents": [], "chunks": 0, "indexedDocuments": 0,
    }
    db = _read(workspace)
    if db is None:
        result["reason"] = "还没有导入过文档"
        return result
    try:
        rows = db.execute(
            """SELECT COALESCE(json_extract(s.meta,'$.data.source'), json_extract(s.meta,'$.data.title'), '') AS source,
                      COUNT(*) AS chunks, MAX(s.created_at) AS updated
               FROM segments s WHERE s.kind='doc' AND s.status='active' GROUP BY source ORDER BY source"""
        ).fetchall()
    finally:
        db.close()
    documents = [{"name": row["source"], "path": row["source"], "kind": "docs", "size": 0,
                  "chunks": int(row["chunks"]), "updatedAt": _epoch(row["updated"])} for row in rows]
    result.update(
        documents=documents, documentCount=len(documents), fileCount=len(documents),
        byKind={"docs": len(documents)} if documents else {}, chunks=sum(int(r["chunks"]) for r in rows),
        indexedDocuments=len(documents), indexStatus="ready" if rows else "empty",
    )
    if not documents:
        result["reason"] = "还没有导入过文档"
    return result


def db(workspace: str) -> dict[str, Any]:
    """核心库里的数据表（不含系统表）。"""
    from linkeemem.core.docs import _RESERVED

    result: dict[str, Any] = {"workspace": workspace, "available": True, "reason": "", "tableCount": 0, "tables": []}
    path = core_database(workspace)
    if not path.is_file():
        result["reason"] = "还没有导入过数据表"
        return result
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        names = [str(r[0]) for r in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        names = [n for n in names if not n.startswith(("sqlite_", "memories_fts", "segments_fts"))
                 and n.lower() not in _RESERVED]
        result["tableCount"] = len(names)
        for name in names[:200]:
            quoted = '"' + name.replace('"', '""') + '"'
            columns = [{"name": str(r[1]), "type": str(r[2] or ""), "nullable": not r[3] and not bool(r[5]),
                        "primary": bool(r[5])} for r in connection.execute(f"PRAGMA table_info({quoted})")]
            try:
                count = int(connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
            except sqlite3.Error:
                count = None
            result["tables"].append({"name": name, "columns": columns, "rows": count})
    if not result["tables"]:
        result["reason"] = "还没有导入过数据表"
    return result


def _extract_stats(db: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    """按来源聚合抽取出的关系：生效、归档原因、被召回次数和平均置信度，用来调抽取阈值。"""
    rows = db.execute(
        """SELECT status, archived_by, recall_count, confidence, metadata FROM memories
           WHERE json_extract(metadata,'$.extracted')=1""").fetchall()
    stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            continue
        source = str(meta.get("graphSource") or "未注明来源") if isinstance(meta, dict) else "未注明来源"
        item = stats.setdefault(source, {"source": source, "total": 0, "active": 0, "archived": 0,
                                         "withdrawn": 0, "manual": 0, "recalls": 0, "recalled": 0,
                                         "confidence": 0.0})
        item["total"] += 1
        if row["status"] == "active":
            item["active"] += 1
        else:
            item["archived"] += 1
            if row["archived_by"] == "source_withdrawn":
                item["withdrawn"] += 1
            else:
                item["manual"] += 1
        recalls = int(row["recall_count"] or 0)
        item["recalls"] += recalls
        if recalls > 0:
            item["recalled"] += 1
        confidence = meta.get("graphConfidence") if isinstance(meta, dict) else None
        if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
            confidence = row["confidence"]
        item["confidence"] += float(confidence or 0)
    result = []
    for item in stats.values():
        item["confidence"] = round(item["confidence"] / item["total"], 3) if item["total"] else 0.0
        result.append(item)
    result.sort(key=lambda entry: (-entry["total"], entry["source"]))
    return result[:limit]


def graph(workspace: str, needle: str = "", entity: str = "", full: bool = False) -> dict[str, Any]:
    """核心里的关系记忆（fact + metadata.relation）当作三元组画图。"""
    from linkeemem.admin_views import MAX_ENTITIES, MAX_NEIGHBORS, _node, whole_graph

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    db = _read(workspace)
    extract_stats: list[dict[str, Any]] = []
    if db is not None:
        try:
            rows = db.execute(
                """SELECT id, subject, text, confidence, metadata FROM memories
                   WHERE status='active' AND json_extract(metadata,'$.relation') IS NOT NULL""").fetchall()
            extract_stats = _extract_stats(db)
        finally:
            db.close()
        for row in rows:
            meta = json.loads(row["metadata"] or "{}")
            subject, obj = str(row["subject"] or ""), str(meta.get("object") or "")
            if not subject or not obj:
                continue
            nodes.setdefault(subject, {"id": subject, "label": subject,
                                       "type": str(meta.get("subject_type") or "entity")})
            nodes.setdefault(obj, {"id": obj, "label": obj, "type": str(meta.get("object_type") or "entity")})
            edge = {"src": subject, "dst": obj, "rel": str(meta.get("relation") or "related"),
                    "w": float(row["confidence"] or 1.0), "memoryId": row["id"]}
            if meta.get("extracted"):
                edge["extracted"] = True
            if meta.get("graphSource"):
                edge["graphSource"] = str(meta["graphSource"])
            if meta.get("quoteLocator"):
                edge["quoteLocator"] = str(meta["quoteLocator"])
            edges.append(edge)
    node_list, edge_list = list(nodes.values()), edges
    result: dict[str, Any] = {
        "workspace": workspace, "nodes": len(node_list), "edges": len(edge_list),
        "nodeTypes": dict(Counter(str(n.get("type") or "entity") for n in node_list).most_common()),
        "relations": dict(Counter(str(e.get("rel") or "related") for e in edge_list).most_common()),
        "entities": [], "around": None, "missing": "", "extractStats": extract_stats,
    }
    by_id = {str(n["id"]): n for n in node_list}
    if needle:
        lowered = needle.lower()
        result["entities"] = [_node(n) for n in node_list if lowered in f"{n['id']} {n.get('label', '')}".lower()][:MAX_ENTITIES]
    if entity:
        center = by_id.get(entity)
        if center is None:
            result["missing"] = entity
        else:
            linked, others = [], {}
            for edge in edge_list:
                source, target = str(edge["src"]), str(edge["dst"])
                if entity not in (source, target):
                    continue
                other = target if source == entity else source
                linked.append({"source": source, "target": target, "relation": edge["rel"], "weight": edge["w"],
                               "direction": "out" if source == entity else "in",
                               **{key: edge[key] for key in ("memoryId", "extracted", "graphSource", "quoteLocator")
                                  if key in edge}})
                if other not in others:
                    others[other] = _node(by_id.get(other) or {"id": other, "label": other})
                if len(linked) >= MAX_NEIGHBORS:
                    break
            result["around"] = {"center": _node(center), "nodes": list(others.values()), "edges": linked}
    if full:
        result["graph"] = whole_graph(node_list, edge_list)
    return result
