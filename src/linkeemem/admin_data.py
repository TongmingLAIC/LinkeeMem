"""管理平台读写记忆库里的待评测经验。不经过 MCP 工具。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from linkeemem.auth import _profile_name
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
        metadata["status"] = "approved"
        metadata["layer"] = "team"
        # The engine filters by the layer column, so it has to move with the metadata.
        connection.execute(
            "UPDATE memory_v2 SET metadata = ?, layer = 'team', updated_at = ? WHERE id = ?",
            (json.dumps(metadata, ensure_ascii=False), time.time(), item_id),
        )
        connection.commit()
        return {"id": item_id, "status": "approved", "layer": "team"}
    finally:
        connection.close()


def list_memories(workspace: str, limit: int = 200) -> list[dict[str, Any]]:
    """团队库里最近的有效记忆，只读，给管理平台区分团队层和个人层。"""
    database = memory_database(workspace)
    if not database.exists():
        return []
    connection = sqlite3.connect(database)
    try:
        rows = connection.execute(
            """
            SELECT id, kind, content, metadata, created_at
            FROM memory_v2
            WHERE status = 'active'
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 1000)),),
        ).fetchall()
    finally:
        connection.close()
    items = []
    for item_id, kind, content, raw_meta, created_at in rows:
        metadata = _object(raw_meta)
        items.append(
            {
                "id": item_id,
                "kind": str(kind or "fact"),
                "layer": str(metadata.get("layer") or "member"),
                "person": str(metadata.get("person") or metadata.get("agent") or ""),
                "agent": str(metadata.get("agent") or ""),
                "status": str(metadata.get("status") or ""),
                "excerpt": str(content or "").replace("\n", " ")[:240],
                "createdAt": created_at,
            }
        )
    return items


def _object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}
