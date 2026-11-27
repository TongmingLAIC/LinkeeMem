"""管理平台读写记忆库。不经过 MCP 工具。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from linkeemem.auth import _profile_name
from linkeemem.engine.capabilities.memory.search_text import content_key, index_terms
from linkeemem.paths import product_root


def memory_database(workspace: str) -> Path:
    if not _profile_name(workspace):
        raise ValueError("团队名不正确")
    root = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    base = Path(root).expanduser() if root else product_root() / "data" / "memory"
    return base / "storage" / workspace / "memory.db"


def list_experiences(workspace: str) -> list[dict[str, Any]]:
    database = memory_database(workspace)
    if not database.exists():
        return []
    connection = sqlite3.connect(database)
    try:
        rows = connection.execute(
            """
            SELECT id, content, metadata, created_at
            FROM memory_v2
            WHERE status = 'active' AND kind = 'experience'
            ORDER BY created_at DESC
            """
        ).fetchall()
    finally:
        connection.close()
    items = []
    for item_id, content, raw_meta, created_at in rows:
        metadata = _object(raw_meta)
        items.append(
            {
                "id": item_id,
                "name": str(metadata.get("name") or "experience"),
                "person": str(metadata.get("person") or metadata.get("agent") or ""),
                "status": str(metadata.get("status") or "pending"),
                "layer": str(metadata.get("layer") or "member"),
                "excerpt": str(content or "").replace("\n", " ")[:180],
                "createdAt": created_at,
            }
        )
    return items


def get_experience(workspace: str, item_id: str) -> dict[str, Any]:
    row = _load(workspace, item_id)
    if row["kind"] != "experience":
        raise ValueError("经验不存在")
    metadata = row["metadata"]
    return {
        "id": row["id"],
        "name": str(metadata.get("name") or "experience"),
        "description": str(metadata.get("description") or ""),
        "person": str(metadata.get("person") or metadata.get("agent") or ""),
        "status": str(metadata.get("status") or "pending"),
        "layer": row["layer"],
        "content": row["content"],
        "scripts": metadata.get("scripts") if isinstance(metadata.get("scripts"), list) else [],
        "references": metadata.get("references") if isinstance(metadata.get("references"), list) else [],
        "recordStatus": row["status"],
        "createdAt": row["created_at"],
    }


def update_experience(
    workspace: str,
    item_id: str,
    content: str,
    name: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    text = content.strip()
    if not text:
        raise ValueError("经验正文不能为空")
    if len(text) > 500_000:
        raise ValueError("经验正文太长")
    row = _require_pending(workspace, item_id)
    metadata = row["metadata"]
    if name is not None:
        metadata["name"] = name.strip() or "experience"
    if description is not None:
        metadata["description"] = description.strip()
    _write_content(workspace, item_id, text, metadata)
    return get_experience(workspace, item_id)


def approve_experience(workspace: str, item_id: str) -> dict[str, Any]:
    database = memory_database(workspace)
    if not item_id.strip() or not database.exists():
        raise ValueError("经验不存在")
    connection = sqlite3.connect(database)
    try:
        row = connection.execute(
            "SELECT metadata, kind, status FROM memory_v2 WHERE id = ?",
            (item_id,),
        ).fetchone()
        if not row or row[1] != "experience" or row[2] != "active":
            raise ValueError("经验不存在")
        metadata = _object(row[0])
        if str(metadata.get("status") or "pending") == "rejected":
            raise ValueError("已驳回的经验不能通过")
        metadata["status"] = "approved"
        metadata["layer"] = "team"
        # The engine filters by the layer column, so it has to move with the metadata.
        columns = _columns(connection)
        assignments = ["metadata = ?", "updated_at = ?"]
        params: list[Any] = [json.dumps(metadata, ensure_ascii=False), time.time()]
        if "layer" in columns:
            assignments.append("layer = 'team'")
        connection.execute(
            f"UPDATE memory_v2 SET {', '.join(assignments)} WHERE id = ?",
            (*params, item_id),
        )
        connection.commit()
        return {"id": item_id, "status": "approved", "layer": "team"}
    finally:
        connection.close()


def reject_experience(workspace: str, item_id: str) -> dict[str, Any]:
    """驳回后从待评测列表消失，正文仍留在库里，状态为 archived。"""
    row = _require_pending(workspace, item_id)
    metadata = row["metadata"]
    metadata["status"] = "rejected"
    _set_status(workspace, item_id, "archived", metadata)
    return {"id": item_id, "status": "rejected", "recordStatus": "archived"}


def list_memories(
    workspace: str,
    limit: int = 200,
    *,
    query: str = "",
    kind: str = "",
    person: str = "",
    layer: str = "",
    state: str = "active",
) -> list[dict[str, Any]]:
    """团队库里的记忆。state 取 active、archived 或 all。"""
    database = memory_database(workspace)
    if not database.exists():
        return []
    connection = sqlite3.connect(database)
    try:
        columns = _columns(connection)
        clauses: list[str] = []
        params: list[Any] = []
        chosen = state if state in {"active", "archived", "all"} else "active"
        if chosen != "all":
            clauses.append("status = ?")
            params.append(chosen)
        if kind.strip():
            clauses.append("kind = ?")
            params.append(kind.strip())
        if person.strip():
            clauses.append(f"{_person_expr(columns)} = ?")
            params.append(person.strip())
        if layer.strip():
            clauses.append(f"{_layer_expr(columns)} = ?")
            params.append(layer.strip())
        if query.strip():
            clauses.append("content LIKE ? ESCAPE '\\'")
            params.append("%" + _like(query.strip()) + "%")
        where = " AND ".join(clauses) if clauses else "1 = 1"
        recall_expr = "COALESCE(recall_count, 0)" if "recall_count" in columns else "0"
        last_expr = "last_recalled_at" if "last_recalled_at" in columns else "NULL"
        rows = connection.execute(
            f"""
            SELECT id, kind, content, metadata, created_at, status,
                   {_person_expr(columns)} AS person_name,
                   {_layer_expr(columns)} AS layer_name,
                   {recall_expr} AS recalls,
                   {last_expr} AS last_recall
            FROM memory_v2
            WHERE {where}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (*params, max(1, min(int(limit), 1000))),
        ).fetchall()
    finally:
        connection.close()
    items = []
    for item_id, item_kind, content, raw_meta, created_at, row_status, person_name, layer_name, recalls, last_recall in rows:
        metadata = _object(raw_meta)
        items.append(
            {
                "id": item_id,
                "kind": str(item_kind or "fact"),
                "layer": str(layer_name or "member"),
                "person": str(person_name or ""),
                "agent": str(metadata.get("agent") or ""),
                "status": str(metadata.get("status") or ""),
                "recordStatus": str(row_status or "active"),
                "supersedes": str(metadata.get("supersedes") or ""),
                "excerpt": str(content or "").replace("\n", " ")[:240],
                "createdAt": created_at,
                "recallCount": int(recalls or 0),
                "lastRecalledAt": last_recall,
            }
        )
    return items


def get_memory(workspace: str, item_id: str) -> dict[str, Any]:
    row = _load(workspace, item_id)
    metadata = row["metadata"]
    return {
        "id": row["id"],
        "kind": row["kind"],
        "layer": row["layer"],
        "person": str(metadata.get("person") or metadata.get("agent") or row["person"] or ""),
        "agent": str(metadata.get("agent") or ""),
        "status": str(metadata.get("status") or ""),
        "recordStatus": row["status"],
        "supersedes": str(metadata.get("supersedes") or ""),
        "content": row["content"],
        "createdAt": row["created_at"],
        "recallCount": row["recall_count"],
        "lastRecalledAt": row["last_recalled_at"],
    }


def update_memory(workspace: str, item_id: str, content: str) -> dict[str, Any]:
    text = content.strip()
    if not text:
        raise ValueError("记忆正文不能为空")
    if len(text) > 200_000:
        raise ValueError("记忆正文太长")
    row = _load(workspace, item_id)
    _write_content(workspace, item_id, text, row["metadata"])
    return get_memory(workspace, item_id)


def set_memory_status(workspace: str, item_id: str, status: str) -> dict[str, Any]:
    if status not in {"active", "archived"}:
        raise ValueError("状态只能是 active 或 archived")
    row = _load(workspace, item_id)
    _set_status(workspace, item_id, status, row["metadata"])
    return get_memory(workspace, item_id)


def delete_memory(workspace: str, item_id: str) -> dict[str, Any]:
    row = _load(workspace, item_id)
    connection = sqlite3.connect(memory_database(workspace))
    try:
        connection.execute("DELETE FROM memory_v2 WHERE id = ?", (row["id"],))
        if _has_table(connection, "memory_vec"):
            connection.execute("DELETE FROM memory_vec WHERE id = ?", (row["id"],))
        connection.commit()
    finally:
        connection.close()
    return {"id": row["id"], "deleted": True, "hard": True}


def _require_pending(workspace: str, item_id: str) -> dict[str, Any]:
    row = _load(workspace, item_id)
    review = str(row["metadata"].get("status") or "pending")
    if row["kind"] != "experience" or row["status"] != "active" or review != "pending":
        raise ValueError("只有待评测的经验可以修改或驳回")
    return row


def _load(workspace: str, item_id: str) -> dict[str, Any]:
    if not item_id.strip():
        raise ValueError("缺少 id")
    database = memory_database(workspace)
    if not database.exists():
        raise ValueError("记忆不存在")
    connection = sqlite3.connect(database)
    try:
        columns = _columns(connection)
        recall_expr = "COALESCE(recall_count, 0)" if "recall_count" in columns else "0"
        last_expr = "last_recalled_at" if "last_recalled_at" in columns else "NULL"
        row = connection.execute(
            f"""
            SELECT id, kind, status, content, metadata, created_at,
                   {_person_expr(columns)} AS person_name,
                   {_layer_expr(columns)} AS layer_name,
                   {recall_expr} AS recalls,
                   {last_expr} AS last_recall
            FROM memory_v2 WHERE id = ?
            """,
            (item_id,),
        ).fetchone()
    finally:
        connection.close()
    if not row:
        raise ValueError("记忆不存在")
    return {
        "id": row[0],
        "kind": str(row[1] or "fact"),
        "status": str(row[2] or "active"),
        "content": str(row[3] or ""),
        "metadata": _object(row[4]),
        "created_at": row[5],
        "person": str(row[6] or ""),
        "layer": str(row[7] or "member"),
        "recall_count": int(row[8] or 0),
        "last_recalled_at": row[9],
    }


def _write_content(workspace: str, item_id: str, content: str, metadata: dict[str, Any]) -> None:
    connection = sqlite3.connect(memory_database(workspace))
    try:
        columns = _columns(connection)
        assignments = ["content = ?", "metadata = ?", "updated_at = ?"]
        params: list[Any] = [content, json.dumps(metadata, ensure_ascii=False), time.time()]
        if "content_key" in columns:
            assignments.append("content_key = ?")
            params.append(content_key(content))
        if "terms" in columns:
            assignments.append("terms = ?")
            params.append(index_terms(content))
        connection.execute(
            f"UPDATE memory_v2 SET {', '.join(assignments)} WHERE id = ?",
            (*params, item_id),
        )
        # 正文变了，旧向量不再对应这段话；清掉后下次向量化会按新正文重算。
        if _has_table(connection, "memory_vec"):
            connection.execute("DELETE FROM memory_vec WHERE id = ?", (item_id,))
        connection.commit()
    finally:
        connection.close()


def _set_status(workspace: str, item_id: str, status: str, metadata: dict[str, Any]) -> None:
    now = time.time()
    connection = sqlite3.connect(memory_database(workspace))
    try:
        columns = _columns(connection)
        assignments = ["status = ?", "metadata = ?", "updated_at = ?"]
        params: list[Any] = [status, json.dumps(metadata, ensure_ascii=False), now]
        if "archived_at" in columns:
            assignments.append("archived_at = ?")
            params.append(now if status == "archived" else None)
        connection.execute(
            f"UPDATE memory_v2 SET {', '.join(assignments)} WHERE id = ?",
            (*params, item_id),
        )
        connection.commit()
    finally:
        connection.close()


def _columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(memory_v2)")}


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _person_expr(columns: set[str]) -> str:
    meta = "COALESCE(json_extract(metadata, '$.person'), json_extract(metadata, '$.agent'), '')"
    if "person" not in columns:
        return meta
    return f"COALESCE(NULLIF(person, ''), {meta})"


def _layer_expr(columns: set[str]) -> str:
    meta = "COALESCE(json_extract(metadata, '$.layer'), 'member')"
    if "layer" not in columns:
        return meta
    return f"COALESCE(NULLIF(layer, ''), {meta})"


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}
