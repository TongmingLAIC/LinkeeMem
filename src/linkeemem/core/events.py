"""按具名单号把片段归成事件。归并只在调用方的写事务里做；事件块和读取只算调用方看得到的成员。"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from collections.abc import Iterable
from typing import Any

from .anchors import identity_anchors

# 问题里像单号的词。只认带字母或连字符的编号和八位以上的数字，短数字不当作单号。
IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_-])(?:[A-Za-z]{1,8}-?[0-9]{4,}[A-Za-z0-9_-]*|[0-9]{8,})(?![A-Za-z0-9_-])")
BLOCK_EVENTS, BLOCK_MEMBERS, BLOCK_CHARS, BLOCK_KEEP = 5, 8, 1200, 20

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
    db.execute("CREATE INDEX idx_event_keys_value ON event_keys(key_value)")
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
    person = db.execute("SELECT person FROM events WHERE id=?", (event_id,)).fetchone()[0]
    for kind, value in db.execute(
        """SELECT key_kind,key_value FROM event_keys WHERE event_id=? AND NOT EXISTS (
            SELECT 1 FROM event_segments es JOIN segments s ON s.id=es.segment_id, json_each(s.meta,'$.anchors') a
            WHERE es.event_id=event_keys.event_id AND es.revoked_at='' AND s.status='active' AND s.archived_at=''
              AND json_extract(a.value,'$.kind')=event_keys.key_kind
              AND json_extract(a.value,'$.value')=event_keys.key_value)""", (event_id,),
    ).fetchall():
        # 一条记录同时连着两件事时，单号登记在其中一件事上；它归档后改挂到仍带着这个单号的另一件事。
        keeper = db.execute(
            """SELECT es.event_id FROM event_segments es JOIN segments s ON s.id=es.segment_id
               JOIN sources src ON src.id=s.source_id, json_each(s.meta,'$.anchors') a
               WHERE src.person=? AND es.event_id<>? AND es.revoked_at='' AND s.status='active' AND s.archived_at=''
                 AND json_extract(a.value,'$.kind')=? AND json_extract(a.value,'$.value')=?
               ORDER BY s.occurred_at,s.id LIMIT 1""", (person, event_id, kind, value),
        ).fetchone()
        if keeper:
            db.execute("UPDATE event_keys SET event_id=? WHERE person=? AND key_kind=? AND key_value=?",
                       (keeper[0], person, kind, value))
        else:
            db.execute("DELETE FROM event_keys WHERE person=? AND key_kind=? AND key_value=?",
                       (person, kind, value))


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


def _visible(filters: dict) -> tuple[str, list]:
    """调用方看得到的成员。事件、单号和成员数都只在可见成员上计算。"""
    from .visibility import where

    condition, bind = where(filters, segment=True)
    return ("WITH visible AS (SELECT es.event_id,s.id,s.kind,s.occurred_at,s.text,src.person,src.layer,src.project "
            "FROM event_segments es JOIN segments s ON s.id=es.segment_id JOIN sources src ON src.id=s.source_id "
            f"WHERE es.revoked_at='' AND ({condition})) "), bind


# 成员带的、在事件表里登记过的单号。一条记录同时连着两件事时，两件事都算；电话、邮箱和没有标注的数字不算。
_CARRIED = """JOIN segment_anchors a ON a.segment_id=v.id
              JOIN event_keys k ON k.person=v.person AND k.key_kind=a.kind AND k.key_value=a.value"""


def matched(db: sqlite3.Connection, cte: str, bind: list, values: list[str]) -> list[str]:
    """单号对上的事件。只认可见成员自己带的单号，隐藏成员不能把事件带出来。

    先在事件表里查出这些单号的种类，再从锚点索引按种类和单号取片段，不扫全部事件成员。
    """
    if not values:
        return []
    marks = ",".join("?" for _ in values)
    kinds = [row[0] for row in db.execute(
        f"SELECT DISTINCT key_kind FROM event_keys WHERE key_value IN ({marks})", values)]
    if not kinds:
        return []
    return [row[0] for row in db.execute(
        cte + f"""SELECT DISTINCT v.event_id FROM segment_anchors a JOIN visible v ON v.id=a.segment_id
            WHERE a.kind IN ({','.join('?' for _ in kinds)}) AND a.value IN ({marks}) ORDER BY v.event_id""",
        [*bind, *kinds, *values])]


def _by_start(db: sqlite3.Connection, ids: Iterable[str]) -> list[str]:
    """一个单号连着几件事时，先发生的排前面。"""
    return sorted(ids, key=lambda eid: (*db.execute("SELECT start_at FROM events WHERE id=?", (eid,)).fetchone(), eid))


def _event(db: sqlite3.Connection, cte: str, bind: list, event_id: str, limit: int, offset: int = 0) -> dict | None:
    selected = db.execute(
        cte + "SELECT min(occurred_at),max(occurred_at),count(*) FROM visible WHERE event_id=?",
        [*bind, event_id],
    ).fetchone()
    if not selected[2]:
        return None
    keys = db.execute(
        cte + f"""SELECT DISTINCT a.kind,a.value FROM visible v {_CARRIED}
            WHERE v.event_id=? ORDER BY a.kind,a.value""", [*bind, event_id],
    ).fetchall()
    members = db.execute(
        cte + "SELECT id,kind,occurred_at,text FROM visible WHERE event_id=? ORDER BY occurred_at,id LIMIT ? OFFSET ?",
        [*bind, event_id, limit, offset],
    ).fetchall()
    # 个人归属不会随成员变化；项目和层可以不同，只显示可见成员共有的值。
    owner = db.execute(
        cte + """SELECT min(person),CASE WHEN min(layer)=max(layer) THEN min(layer) ELSE '' END,
            CASE WHEN min(project)=max(project) THEN min(project) ELSE '' END
            FROM visible WHERE event_id=?""", [*bind, event_id],
    ).fetchone()
    event = {
        "id": event_id, "keys": [{"kind": kind, "value": value} for kind, value in keys],
        "start": selected[0], "end": selected[1], "memberCount": selected[2],
        "person": owner[0], "layer": owner[1], "project": owner[2],
        "members": [{"id": m[0], "type": m[1], "at": m[2], "text": m[3]} for m in members],
        "more": max(0, selected[2] - offset - len(members)),
    }
    card = _card(db, cte, bind, event_id)
    if card:
        event["card"] = card
    return event


def _visible_ids(db: sqlite3.Connection, cte: str, bind: list, event_id: str) -> list[str]:
    return [r[0] for r in db.execute(
        cte + "SELECT id FROM visible WHERE event_id=? ORDER BY occurred_at,id", [*bind, event_id])]


def _card(db: sqlite3.Connection, cte: str, bind: list, event_id: str) -> dict | None:
    """事件卡只在调用方看得到全部成员、且成员与生成时一致时返回。"""
    row = db.execute("SELECT card_memory_id FROM events WHERE id=?", (event_id,)).fetchone()
    if not row or not row[0]:
        return None
    memory = db.execute("SELECT id,text,metadata FROM memories WHERE id=? AND status='active' AND kind='episode'",
                        (row[0],)).fetchone()
    if not memory:
        return None
    meta = json.loads(memory["metadata"] or "{}")
    if meta.get("eventId") != event_id or meta.get("memberIds") != _visible_ids(db, cte, bind, event_id):
        return None
    return {"id": memory["id"], "title": str(meta.get("title") or ""), "summary": memory["text"]}


def card_members(db: sqlite3.Connection, event_id: str) -> list[dict]:
    """生成事件卡时使用的全部有效成员，带归属，供调用方核对受众。"""
    return [dict(r) for r in db.execute(
        """SELECT s.id,s.kind AS type,s.occurred_at AS at,s.text,src.person,src.layer,src.project
           FROM event_segments es JOIN segments s ON s.id=es.segment_id JOIN sources src ON src.id=s.source_id
           WHERE es.event_id=? AND es.revoked_at='' AND s.status='active' AND s.archived_at=''
             AND (s.expires_at='' OR julianday(s.expires_at)>julianday('now'))
           ORDER BY s.occurred_at,s.id""", (event_id,))]


def card_prompt(members: list[dict]) -> tuple[str, dict]:
    """为一张事件卡的成员原文生成提示和返回结构，成员用 r1、r2 引用。"""
    selected = {f"r{i}": m for i, m in enumerate(members, 1)}
    entries = ["事件 e1"]
    for ref, row in selected.items():
        entries.append(f"[{ref}] {row.get('at') or row.get('occurred_at') or ''} {row.get('text', '')}")
    prompt = ("为下列事件写一张卡。title 最多20字，summary 最多120字。只使用引用成员原文能核实的信息；"
              "evidence 填本事件成员编号。只返回 JSON 对象："
              '{"cards":[{"event":"e1","title":"…","summary":"…","evidence":["r1"]}]}\n' + "\n".join(entries))
    item = {"type": "object", "additionalProperties": False, "required": ["event", "title", "summary", "evidence"],
            "properties": {"event": {"type": "string", "enum": ["e1"]}, "title": {"type": "string"},
                           "summary": {"type": "string"}, "evidence": {"type": "array",
                               "items": {"type": "string", "enum": list(selected)}}}}
    schema = {"type": "object", "additionalProperties": False, "required": ["cards"],
              "properties": {"cards": {"type": "array", "items": item}}}
    return prompt, schema


def card_request(members: list[dict]) -> dict:
    """event_read 传入 card=true 且还没有事件卡时，交给当前宿主模型生成。"""
    if not members:
        return {}
    prompt, schema = card_prompt(members)
    return {"needsModel": True, "prompt": prompt, "schema": schema,
            "evidenceIds": {f"r{i}": m["id"] for i, m in enumerate(members, 1)}}


def pending_cards(db: sqlite3.Connection, limit: int = 5) -> list[dict]:
    """需要生成或重生成事件卡的事件：至少两个成员，且还没有与当前成员一致的卡。"""
    rows = db.execute(
        """SELECT e.id,e.card_memory_id FROM events e WHERE e.status='active' AND e.member_count>=2
           ORDER BY e.updated_at,e.id""").fetchall()
    result = []
    for row in rows:
        ids = [m["id"] for m in card_members(db, row["id"])]
        if len(ids) < 2:
            continue
        card = db.execute("SELECT text,metadata FROM memories WHERE id=? AND status='active' AND kind='episode'",
                          (row["card_memory_id"],)).fetchone() if row["card_memory_id"] else None
        if card and json.loads(card["metadata"] or "{}").get("memberIds") == ids:
            continue
        result.append({"id": row["id"], "members": card_members(db, row["id"])})
        if len(result) >= limit:
            break
    return result


def save_card(db: sqlite3.Connection, event_id: str, card: dict, refs: list[str], *, member_ids: list[str] | None = None,
              now: float | None = None) -> str:
    """把事件卡存为 episode 记忆并挂到事件上。成员变化或引用不属于本事件时拒绝保存。"""
    from datetime import datetime as _dt, timezone as _tz

    from . import entities
    from .search_text import content_key, index_terms

    title, summary = card.get("title"), card.get("summary")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 20:
        raise ValueError("事件卡标题需要 1 至 20 字")
    if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 120:
        raise ValueError("事件卡摘要需要 1 至 120 字")
    event = db.execute("SELECT * FROM events WHERE id=? AND status='active'", (event_id,)).fetchone()
    if not event:
        raise ValueError("事件不存在或已归档")
    members = card_members(db, event_id)
    ids = [m["id"] for m in members]
    if len(ids) < 2 or (member_ids is not None and ids != list(member_ids)):
        return ""
    refs = list(dict.fromkeys(refs))
    if not refs or any(ref not in ids for ref in refs):
        raise ValueError("事件卡引用的成员不存在或属于其他事件")
    stamp = _dt.fromtimestamp(time.time() if now is None else now, _tz.utc).isoformat()
    text = summary.strip()
    meta = json.dumps({"title": title.strip(), "eventId": event_id, "memberIds": ids, "evidence": refs,
                       "origin": "model"}, ensure_ascii=False, separators=(",", ":"))
    existing = db.execute("SELECT id FROM memories WHERE id=? AND status='active' AND kind='episode'",
                          (event["card_memory_id"],)).fetchone() if event["card_memory_id"] else None
    occurred = event["end_at"] or event["start_at"] or ""
    if existing:
        mid = existing[0]
        db.execute(
            """UPDATE memories SET text=?, terms=?, metadata=?, updated_at=?, content_key=?, occurred_at=?,
               valid_from=? WHERE id=?""",
            (text, index_terms(text, tuple(entities.vocabulary(db, event["project"]))), meta, stamp,
             content_key(text) or mid, occurred, occurred, mid))
        db.execute("DELETE FROM evidence WHERE memory_id=?", (mid,))
    else:
        mid = uuid.uuid4().hex
        db.execute(
            """INSERT INTO memories(id,text,kind,public_kind,subject,scope,session_id,person,layer,project,
                  occurred_at,valid_from,recorded_at,origin,source_tier,metadata,updated_at,content_key,terms)
               VALUES (?,?,'episode','episode','','profile','',?,?,?,?,?,?,'model','direct',?,?,?,?)""",
            (mid, text, event["person"], event["layer"], event["project"], occurred, occurred, stamp, meta, stamp,
             content_key(text) or mid, index_terms(text, tuple(entities.vocabulary(db, event["project"])))))
    for ref in refs:
        db.execute("""INSERT OR IGNORE INTO evidence(memory_id,segment_id,method,confidence,created_at)
                      VALUES (?,?,'model',1.0,?)""", (mid, ref, stamp))
    db.execute("UPDATE events SET card_memory_id=?, updated_at=? WHERE id=?", (mid, stamp, event_id))
    return mid


def _append(ranked: list[str], found: Iterable[str]) -> None:
    """按先后追加，已排的不重复。"""
    for event_id in found:
        if event_id not in ranked:
            ranked.append(event_id)


def block(db: sqlite3.Connection, filters: dict, query: str, hit_ids: list[str]) -> list[dict]:
    """召回附带的事件块。单号对上的按问题里的先后排前面，其余按命中片段的先后。不占 results 的名额。"""
    cte, bind = _visible(filters)
    ranked: list[str] = []
    # 一个单号可能连着多件事，逐个查才能保持问题里单号的先后。
    for value in dict.fromkeys(m.group().upper() for m in IDENTIFIER.finditer(query)):
        _append(ranked, _by_start(db, matched(db, cte, bind, [value])))
    wanted = list(dict.fromkeys(hit_ids))
    if wanted:
        found = {row[0]: row[1] for row in db.execute(
            cte + "SELECT id,event_id FROM visible WHERE id IN (SELECT value FROM json_each(?))",
            [*bind, json.dumps(wanted)],
        )}
        _append(ranked, [found[sid] for sid in wanted if sid in found])
    events, remaining = [], BLOCK_CHARS
    for event_id in ranked[:BLOCK_EVENTS]:
        entry = _event(db, cte, bind, event_id, BLOCK_MEMBERS)
        kept = []
        for member in entry["members"]:
            if len(member["text"]) > remaining:
                # 放不下的成员截到剩余字数；剩余不足 BLOCK_KEEP 字时不再放，块到此为止。
                entry["truncated"] = True
                if remaining >= BLOCK_KEEP:
                    member["text"] = member["text"][:remaining]
                    kept.append(member)
                    remaining = 0
                break
            kept.append(member)
            remaining -= len(member["text"])
        entry["members"] = kept
        if not kept:
            break
        events.append(entry)
    return events


def read(
    db: sqlite3.Connection, filters: dict, *, event_id: str = "", key: str = "", between: Any = None,
    cursor: str = "", limit: int = 50,
) -> dict:
    """按事件编号、单号或时间段读取事件。一页最多 limit 条可见成员，游标是下一页的成员偏移。"""
    if sum((bool(event_id), bool(key), between is not None)) != 1:
        raise ValueError("event_read 需要 id、key 或 between 中的一项")
    try:
        size = max(1, min(200, int(limit)))
        offset = max(0, int(cursor or 0))
    except (TypeError, ValueError):
        raise ValueError("cursor 请使用上一页返回的游标") from None
    cte, bind = _visible(filters)
    if event_id or key:
        ids = [event_id] if event_id else _by_start(db, matched(db, cte, bind, [key.strip().upper()]))
    else:
        # 时间段只用来挑事件：只要有一段落在期间内，就列出它的全部可见成员。
        bounded, args = _visible({**filters, "between": between})
        ids = [row[0] for row in db.execute(
            bounded + "SELECT event_id FROM visible GROUP BY event_id ORDER BY min(occurred_at),event_id", args)]
    remaining, consumed, events, more = size, 0, [], False
    for rid in ids:
        event = _event(db, cte, bind, rid, remaining, max(0, offset - consumed))
        if not event:
            continue
        consumed += event["memberCount"]
        if not event["members"]:
            continue
        events.append(event)
        remaining -= len(event["members"])
        if remaining == 0:
            more = event["more"] > 0 or rid != ids[-1]
            break
    return {"events": events, "cursor": str(offset + size) if more else None}
