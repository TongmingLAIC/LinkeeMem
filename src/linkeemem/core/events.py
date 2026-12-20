"""按具名单号把片段归成事件。归并只在调用方的写事务里做，起止时间和成员数取自成员片段。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from .anchors import identity_anchors

# 仍是事件成员的片段。过期片段照常计入，读取时再按可见范围隐藏。
_MEMBERS = """FROM event_segments es JOIN segments s ON s.id=es.segment_id
              WHERE es.revoked_at='' AND s.status='active' AND s.archived_at=''"""


def create(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE events (
            id TEXT PRIMARY KEY NOT NULL, person TEXT NOT NULL, layer TEXT NOT NULL DEFAULT 'member',
            project TEXT NOT NULL DEFAULT '', start_at TEXT NOT NULL DEFAULT '', end_at TEXT NOT NULL DEFAULT '',
            member_count INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
            card_memory_id TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("CREATE INDEX idx_events_person ON events(person, status)")
    db.execute("""
        CREATE TABLE event_keys (
            person TEXT NOT NULL, key_kind TEXT NOT NULL, key_value TEXT NOT NULL,
            event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            PRIMARY KEY(person, key_kind, key_value)
        ) WITHOUT ROWID
    """)
    db.execute("CREATE INDEX idx_event_keys_event ON event_keys(event_id)")
    db.execute("""
        CREATE TABLE event_segments (
            event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            segment_id TEXT NOT NULL UNIQUE REFERENCES segments(id),
            how TEXT NOT NULL DEFAULT 'anchor', confidence REAL NOT NULL DEFAULT 1.0
                CHECK(confidence BETWEEN 0 AND 1),
            revoked_at TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(event_id, segment_id)
        )
    """)


def refresh(db: sqlite3.Connection, event_id: str, now: str) -> None:
    """每次都按现有成员重算，片段不要求按时间顺序到达。成员清零时事件归档。"""
    db.execute(
        f"""UPDATE events SET (start_at,end_at,member_count,updated_at)=
            (SELECT coalesce(min(s.occurred_at),''),coalesce(max(s.occurred_at),''),count(*),?
             {_MEMBERS} AND es.event_id=?)
            WHERE id=?""", (now, event_id, event_id),
    )
    db.execute(
        "UPDATE events SET status=CASE WHEN member_count>0 THEN 'active' ELSE 'archived' END WHERE id=?",
        (event_id,),
    )


def _earliest(db: sqlite3.Connection, hits: list[str]) -> str:
    marks = ",".join("?" for _ in hits)
    return db.execute(
        f"""SELECT es.event_id {_MEMBERS} AND es.event_id IN ({marks})
            ORDER BY s.occurred_at,s.id LIMIT 1""", hits,
    ).fetchone()[0]


def attach(
    db: sqlite3.Connection, segment: dict[str, Any], *, now: str, stable_id: str = "", replaying: bool = False,
) -> tuple[str, list[str]]:
    """把一个片段挂到事件上，返回事件编号和它同时对上的其他事件。

    没有可归并的单号时编号为空。单号对上已有事件的，挂到成员最早的那个；对上多个时不合并，
    其他事件的编号交给调用方在回执里说明。发生时间早于已有成员的片段可能改变两个单号最先由
    哪个片段连起来，这时按时间重放这个人的全部事件，保证结果和重建相同。
    """
    anchors = json.loads(segment["meta"]).get("anchors", [])
    keys = identity_anchors(anchors)
    if not keys:
        return "", []
    person = segment["person"]
    hits: set[str] = set()
    for kind, value in keys:
        row = db.execute(
            "SELECT event_id FROM event_keys WHERE person=? AND key_kind=? AND key_value=?", (person, kind, value),
        ).fetchone()
        if row:
            hits.add(row[0])
    if not hits:
        parent = stable_id or "evt_" + uuid.uuid4().hex
        db.execute(
            "INSERT INTO events (id,person,layer,project,updated_at) VALUES (?,?,?,?,?)",
            (parent, person, segment["layer"], segment["project"], now),
        )
    else:
        marks = ",".join("?" for _ in hits)
        later = db.execute(
            f"""SELECT 1 {_MEMBERS} AND es.event_id IN ({marks}) AND (s.occurred_at,s.id)>(?,?) LIMIT 1""",
            [*hits, segment["occurred_at"], segment["id"]],
        ).fetchone()
        if later and not replaying:
            replay(db, person=person, now=now)
            row = db.execute(
                "SELECT event_id FROM event_segments WHERE segment_id=? AND revoked_at=''", (segment["id"],),
            ).fetchone()
            return (row[0], []) if row else ("", [])
        parent = _earliest(db, sorted(hits))
    quality = max(a["quality"] for a in anchors if (a["kind"], a["value"]) in keys)
    db.execute(
        "INSERT INTO event_segments(event_id,segment_id,how,confidence) VALUES (?,?,'anchor',?)",
        (parent, segment["id"], quality),
    )
    db.executemany(
        "INSERT OR IGNORE INTO event_keys(person,key_kind,key_value,event_id) VALUES (?,?,?,?)",
        [(person, kind, value, parent) for kind, value in keys],
    )
    refresh(db, parent, now)
    return parent, sorted(hits - {parent})


def detach(db: sqlite3.Connection, segment_id: str, now: str) -> None:
    """片段归档后不再是事件成员。成员清零的事件归档，不再被成员支持的单号随之删除。"""
    row = db.execute(
        "SELECT event_id FROM event_segments WHERE segment_id=? AND revoked_at=''", (segment_id,),
    ).fetchone()
    if row is None:
        return
    event_id = row[0]
    db.execute(
        "UPDATE event_segments SET revoked_at=?, reason='segment archived' WHERE segment_id=? AND revoked_at=''",
        (now, segment_id),
    )
    refresh(db, event_id, now)
    db.execute(
        """DELETE FROM event_keys WHERE event_id=? AND NOT EXISTS (
            SELECT 1 FROM event_segments es JOIN segments s ON s.id=es.segment_id, json_each(s.meta,'$.anchors') a
            WHERE es.event_id=event_keys.event_id AND es.revoked_at='' AND s.status='active' AND s.archived_at=''
              AND json_extract(a.value,'$.kind')=event_keys.key_kind
              AND json_extract(a.value,'$.value')=event_keys.key_value)""", (event_id,),
    )


def replay(db: sqlite3.Connection, *, person: str | None = None, now: str = "") -> dict[str, int]:
    """按发生时间重放有效片段，返回重放后的事件数和成员数。事件编号尽量沿用。"""
    owner = " AND person=?" if person is not None else ""
    bind: tuple[Any, ...] = (person,) if person is not None else ()
    prior = dict(db.execute(
        "SELECT segment_id,event_id FROM event_segments WHERE revoked_at=''"
        " AND event_id IN (SELECT id FROM events WHERE 1=1" + owner + ")", bind,
    ).fetchall())
    db.execute(
        "DELETE FROM event_segments WHERE event_id IN (SELECT id FROM events WHERE 1=1" + owner + ")", bind,
    )
    db.execute("DELETE FROM event_keys WHERE 1=1" + owner, bind)
    db.execute("DELETE FROM events WHERE 1=1" + owner, bind)
    used: set[str] = set()
    rows = db.execute(
        """SELECT s.id,src.person,src.layer,src.project,s.meta,s.occurred_at
           FROM segments s JOIN sources src ON src.id=s.source_id
           WHERE s.status='active' AND s.archived_at='' AND json_array_length(json_extract(s.meta,'$.anchors'))>0"""
        + owner + " ORDER BY s.occurred_at,s.id", bind,
    ).fetchall()
    for identifier, owner_person, layer, project, meta, occurred_at in rows:
        stable = prior.get(identifier)
        event_id, _ = attach(
            db, {"id": identifier, "person": owner_person, "layer": layer, "project": project, "meta": meta,
                 "occurred_at": occurred_at},
            now=now, stable_id=stable if stable and stable not in used else "", replaying=True,
        )
        if event_id:
            used.add(event_id)
    return {
        "events": db.execute("SELECT count(*) FROM events WHERE 1=1" + owner, bind).fetchone()[0],
        "members": db.execute(
            "SELECT count(*) FROM event_segments WHERE revoked_at=''"
            + (" AND event_id IN (SELECT id FROM events WHERE person=?)" if person is not None else ""), bind,
        ).fetchone()[0],
    }
