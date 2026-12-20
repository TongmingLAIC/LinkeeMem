"""简报按权限和分区独立取数，调用方负责最终的字符预算与截断。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from . import entities
from .ingest import insert, prepare
from .redact import redact
from .visibility import memory_hit, where


def brief(db: sqlite3.Connection | None, filters: dict, limit: int) -> tuple[list[dict], bool]:
    """在每个分区应用排序后再取一页，多取一条判断是否还有更多。"""
    if db is None:
        return [], False
    section = filters.get("section")
    if section == "team":
        kinds = ["decision", "workflow", "fact"]
    elif section == "member":
        kinds = ["preference", "decision"]
    else:
        kinds = filters.get("kinds") or ["preference", "decision"]
    origins = filters.get("origins") or ["agent", "import"]
    condition, bind = where({**filters, "kinds": kinds, "origins": origins})
    order = "coalesce(nullif(m.occurred_at,''),m.recorded_at) DESC, m.recorded_at DESC"
    if section == "team":
        order = """(coalesce(json_extract(m.metadata,'$.pinned'),0)=1) DESC,
                   coalesce(CAST(json_extract(m.metadata,'$.support') AS REAL),0) DESC,
                   m.updated_at DESC, m.recorded_at DESC"""
    rows = db.execute(
        f"""SELECT m.* FROM memories m WHERE {condition}
            AND (m.public_kind<>'experience' OR json_extract(m.metadata,'$.status')='approved')
            ORDER BY {order}, m.rowid DESC LIMIT ?""", [*bind, limit + 1],
    ).fetchall()
    return [memory_hit(row) for row in rows[:limit]], len(rows) > limit


_CHECKPOINTS = """
    FROM segments s JOIN sources src ON src.id=s.source_id
    WHERE s.kind='conversation' AND s.status='active' AND s.archived_at=''
      AND src.layer='member' AND src.person=? AND src.session_key=? AND src.project=?
      AND json_extract(s.meta,'$.checkpoint')=1
"""


def latest(db: sqlite3.Connection | None, person: str, session_key: str, project: str) -> list[dict]:
    """交接只查本人、当前项目和指定会话，忽略过期记录及普通对话。"""
    if not isinstance(session_key, str) or not session_key.strip() or not person or db is None:
        return []
    if db.execute("SELECT value FROM schema_meta WHERE key='core_version'").fetchone()[0] == "1":
        return []
    row = db.execute(
        "SELECT s.id, s.text, s.meta, s.occurred_at " + _CHECKPOINTS +
        """ AND (s.expires_at='' OR julianday(s.expires_at)>julianday('now'))
            ORDER BY s.created_at DESC, s.rowid DESC LIMIT 1""", (person, session_key, project),
    ).fetchone()
    if not row:
        return []
    data = json.loads(row["meta"])["data"]
    return [{"id": row["id"], "content": row["text"], "items": data.get("items", []),
             "occurredAt": datetime.fromisoformat(row["occurred_at"]).timestamp()}]


def checkpoint(db: sqlite3.Connection, person: str, session_key: str, project: str, note: str,
               items: Any = None, days: int = 90) -> dict:
    """在调用方事务中写入新交接，归档同一范围的旧交接及其证据引用。"""
    if not isinstance(session_key, str) or not session_key.strip():
        raise ValueError("请提供需要交接的 session_key。")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("请用 note 填写交接要点。")
    structured = []
    if isinstance(items, list):
        for item in items[:20]:
            if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                structured.append({"text": redact(item["text"])[0][:2000],
                                   "kind": redact(str(item.get("kind") or ""))[0][:80]})
    data = {"role": "assistant", "content": redact(note.strip())[0][:2000], "items": structured}
    prepared, rejected, _ = prepare(
        [{"type": "conversation", "data": data, "timestamp": datetime.now(timezone.utc).isoformat()}],
        person=person, project=project, session_key=session_key, retention={"retention.conversation_days": days},
        words=entities.words(db, project),
    )
    if rejected:
        raise ValueError("交接点未保存，请检查会话号和要点。")
    # 标记由交接入口写在 meta 顶层，普通导入的 data 不能冒充交接。
    row = prepared[0]
    meta = json.loads(row["meta"])
    meta["checkpoint"] = True
    row["meta"] = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    # 交接不参与普通会话重放的同文去重，连续相同交接也有独立的有效期。
    row["content_key"] = "checkpoint:" + row["content_key"]
    row["external_id"] = row["id"]
    previous = db.execute(
        "SELECT s.id " + _CHECKPOINTS + " ORDER BY s.created_at DESC, s.rowid DESC",
        (person, session_key, project),
    ).fetchall()
    item_id, = insert(db, prepared)
    from .events import attach

    attach(db, prepared[0], now=datetime.now(timezone.utc).isoformat())
    if previous:
        from .api import archive_segment

        for old in previous:
            archive_segment(db, old["id"])
        return {"id": item_id, "replaced": previous[0]["id"]}
    return {"id": item_id}
