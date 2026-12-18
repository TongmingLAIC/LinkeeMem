"""会话交接点按库、项目和所有者隔离。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

from .admin_data import memory_database


def checkpoint(profile: str, person: str, session_key: str, note: str, items=None, project: str = "") -> dict:
    from .records import ingest
    if not isinstance(session_key, str) or not session_key.strip():
        raise ValueError("请提供需要交接的 session_key。")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("请用 note 填写交接要点。")
    structured = []
    if isinstance(items, list):
        for item in items[:20]:
            if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                structured.append({"text": item["text"][:2000], "kind": str(item.get("kind") or "")[:80]})
    data = {"checkpoint": True, "role": "assistant", "content": note.strip()[:2000],
            "note": note.strip()[:2000], "items": structured}
    saved = ingest(profile, [{"type": "conversation", "data": data, "timestamp": time.time() * 1000}],
                   person=person, project=project,
                   session_key=session_key, replace_checkpoint=True)
    if not saved["ids"]:
        raise ValueError("交接点未保存，请检查会话号和要点。")
    return {"id": saved["ids"][0], **({"replaced": saved["replaced"]} if saved.get("replaced") else {})}


def latest(profile: str, person: str, session_key: str, project: str = "") -> list[dict]:
    path = memory_database(profile)
    if not session_key or not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='records'").fetchone():
            return []
        row = db.execute("""SELECT id,data,occurred_at FROM records WHERE source_type='conversation'
                            AND status='active' AND (expires_at IS NULL OR expires_at>?) AND person=?
                            AND layer='member' AND project=? AND session_key=? AND json_extract(data,'$.checkpoint')=1
                            ORDER BY created_at DESC,rowid DESC LIMIT 1""",
                         (time.time(), person, project, session_key)).fetchone()
    if not row:
        return []
    data = json.loads(row[1])
    return [{"id": row[0], "content": data["note"], "items": data.get("items", []), "occurredAt": row[2]}]
