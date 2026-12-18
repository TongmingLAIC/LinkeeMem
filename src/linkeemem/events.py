"""按具名单号把可见记录归成事件。时间与卡片均取自事件成员。"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import closing

from .anchors import identity_anchors
from .proposals import propose
from .records import _filters, _store, interval

_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_-])(?:[A-Za-z]{1,8}-?[0-9]{4,}[A-Za-z0-9_-]*|[0-9]{8,})(?![A-Za-z0-9_-])")


def migrate(conn: sqlite3.Connection) -> None:
    for sql in (
        """CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY,person TEXT NOT NULL,layer TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',start_at REAL,end_at REAL,member_count INTEGER NOT NULL DEFAULT 0,
            card_title TEXT,card_summary TEXT,card_status TEXT NOT NULL DEFAULT '',updated_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'active')""",
        """CREATE TABLE IF NOT EXISTS event_keys (event_id TEXT NOT NULL,person TEXT NOT NULL,key_kind TEXT NOT NULL,
            key_value TEXT NOT NULL,PRIMARY KEY(person,key_kind,key_value))""",
        "CREATE INDEX IF NOT EXISTS idx_evk_event ON event_keys(event_id)",
        "CREATE INDEX IF NOT EXISTS idx_evk_lookup ON event_keys(key_value,event_id)",
        """CREATE TABLE IF NOT EXISTS event_members(event_id TEXT NOT NULL,record_id TEXT NOT NULL,how TEXT NOT NULL,
            confidence REAL,revoked_at REAL,revoke_reason TEXT,PRIMARY KEY(event_id,record_id))""",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_evm_record ON event_members(record_id)",
    ):
        conn.execute(sql)
    for event, condition in (("DELETE", ""), ("UPDATE OF status", "WHEN OLD.status='active' AND NEW.status!='active'")):
        trigger = "event_member_delete" if event == "DELETE" else "event_member_archive"
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {trigger} AFTER {event} ON records {condition} BEGIN
            UPDATE events SET
                (start_at,end_at,member_count)=(SELECT min(r.occurred_at),max(r.occurred_at),count(*)
                   FROM event_members em JOIN records r ON r.id=em.record_id
                   WHERE em.event_id=events.id AND r.id!=old.id AND r.status='active'),
                card_status='',card_title=NULL,card_summary=NULL,updated_at=CAST(strftime('%s','now') AS REAL)
            WHERE id IN (SELECT event_id FROM event_members WHERE record_id=old.id);
            UPDATE events SET status='archived' WHERE member_count=0 AND
                id IN (SELECT event_id FROM event_members WHERE record_id=old.id);
            DELETE FROM event_keys WHERE event_id IN (SELECT event_id FROM event_members WHERE record_id=old.id)
                AND NOT EXISTS (SELECT 1 FROM event_members em JOIN records r ON r.id=em.record_id, json_each(r.anchors) a
                    WHERE em.event_id=event_keys.event_id AND r.id!=old.id AND r.status='active'
                    AND json_extract(a.value,'$.kind')=event_keys.key_kind AND json_extract(a.value,'$.value')=event_keys.key_value);
            DELETE FROM event_members WHERE record_id=old.id;
            END""")
    replay(conn)


def _refresh(db, rid):
    db.execute("""UPDATE events SET (start_at,end_at,member_count)=(SELECT min(r.occurred_at),max(r.occurred_at),count(*)
        FROM event_members em JOIN records r ON r.id=em.record_id WHERE em.event_id=events.id AND r.status='active'),
        card_status='',card_title=NULL,card_summary=NULL,updated_at=? WHERE id=?""", (time.time(), rid))


def attach(db: sqlite3.Connection, record: dict, *, stable_id: str | None = None, replaying: bool = False) -> str | None:
    extracted = json.loads(record["anchors"])
    keys = identity_anchors(extracted)
    if not keys:
        return None
    hits = set()
    for kind, value in keys:
        old = db.execute("SELECT event_id FROM event_keys WHERE person=? AND key_kind=? AND key_value=?",
                         (record["person"], kind, value)).fetchone()
        if old:
            hits.add(old[0])
    if hits:
        marks = ",".join("?" for _ in hits)
        if not replaying and db.execute(f"""SELECT 1 FROM event_members em JOIN records r ON r.id=em.record_id
            WHERE em.event_id IN ({marks}) AND (r.occurred_at,r.id)>(?,?) LIMIT 1""",
                [*hits, record["occurred_at"], record["id"]]).fetchone():
            # 晚到的记录可能改变同一人两个单号首次由哪条记录连接。
            replay(db, person=record["person"])
            return db.execute("SELECT event_id FROM event_members WHERE record_id=?", (record["id"],)).fetchone()[0]
        parent = db.execute(f"""SELECT em.event_id FROM event_members em JOIN records r ON r.id=em.record_id
            WHERE em.event_id IN ({marks}) ORDER BY r.occurred_at,r.id LIMIT 1""", list(hits)).fetchone()[0]
        if len(hits) > 1:
            targets = sorted(hits)
            existing = db.execute("""SELECT 1 FROM tidy_proposals WHERE kind='event_merge' AND targets=?
                AND json_extract(payload,'$.record_id')=?""", (json.dumps(targets), record["id"])).fetchone()
            if not existing:
                propose(db, "event_merge", record, targets, payload={"record_id": record["id"]},
                        reason=f"记录 {record['id']} 同时含有多个事件的单号")
    else:
        parent = stable_id or "evt_" + uuid.uuid4().hex
        db.execute("INSERT INTO events (id,person,layer,project,updated_at) VALUES (?,?,?,?,?)",
                   (parent, record["person"], record["layer"], record["project"], time.time()))
    db.execute("INSERT INTO event_members(event_id,record_id,how,confidence) VALUES(?,?,'anchor',?)",
               (parent, record["id"], max(a["quality"] for a in extracted
                                          if (a["kind"], a["value"]) in keys)))
    db.executemany("INSERT OR IGNORE INTO event_keys VALUES (?,?,?,?)",
                   [(parent, record["person"], kind, value) for kind, value in keys])
    _refresh(db, parent)
    return parent


def replay(db: sqlite3.Connection, *, person: str | None = None) -> None:
    """按发生时间重放。复用事件编号和未受影响的事件卡。"""
    owner = " WHERE person=?" if person is not None else ""
    bind = (person,) if person is not None else ()
    chosen = "SELECT id FROM events" + owner
    prior = dict(db.execute(f"SELECT record_id,event_id FROM event_members WHERE event_id IN ({chosen})", bind))
    cards = list(db.execute("SELECT id,card_title,card_summary,card_status FROM events" +
                            (owner + " AND " if owner else " WHERE ") + "card_status='ok'", bind))
    db.execute(f"DELETE FROM event_members WHERE event_id IN ({chosen})", bind)
    db.execute("DELETE FROM event_keys" + owner, bind)
    db.execute("DELETE FROM events" + owner, bind)
    db.execute("DELETE FROM tidy_proposals WHERE kind='event_merge' AND detector='write' AND status='open'"
               + (" AND person=?" if person is not None else ""), bind)
    used = set()
    fields = ["id", "person", "layer", "project", "anchors", "occurred_at"]
    for row in db.execute("SELECT id,person,layer,project,anchors,occurred_at FROM records WHERE status='active' "
                          "AND anchors!='[]' " + ("AND person=? " if person is not None else "")
                          + "ORDER BY occurred_at,id", bind):
        stable = prior.get(row[0])
        rid = attach(db, dict(zip(fields, row)), stable_id=stable if stable not in used else None, replaying=True)
        if rid:
            used.add(rid)
    for rid, title, summary, status in cards:
        old = {record for record, event in prior.items() if event == rid}
        new = {row[0] for row in db.execute("SELECT record_id FROM event_members WHERE event_id=?", (rid,))}
        if old == new:
            db.execute("UPDATE events SET card_title=?,card_summary=?,card_status=? WHERE id=?",
                       (title, summary, status, rid))

def rebuild(profile: str) -> dict:
    store = _store(profile)
    if store.read_only:
        raise ValueError(store.read_only)
    with closing(store._conn()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        replay(db)
        ids = [row[0] for row in db.execute("SELECT id FROM events")]
        members = db.execute("SELECT count(*) FROM event_members").fetchone()[0]
    if ids:
        from .event_cards import queue
        queue(profile, ids)
    return {"events": len(ids), "members": members}


def _cte(filters):
    where, bind = _filters(**filters)
    return (f"""WITH visible AS (SELECT em.event_id,m.id,m.source_type,m.occurred_at,m.text,m.anchors,
        m.person,m.layer,m.project FROM records m JOIN event_members em ON em.record_id=m.id WHERE {where}) """, bind)


def _matched(db, cte, bind, keys):
    if not keys:
        return []
    marks = ",".join("?" for _ in keys)
    return [r[0] for r in db.execute(cte + f"""SELECT DISTINCT v.event_id FROM visible v
        JOIN event_keys k ON k.event_id=v.event_id JOIN json_each(v.anchors) a
        WHERE k.key_value IN ({marks}) AND json_extract(a.value,'$.kind')=k.key_kind AND json_extract(a.value,'$.value')=k.key_value
        ORDER BY v.event_id""", bind + list(keys))]


def _event(db, cte, bind, rid, limit, offset=0):
    selected = db.execute(cte + """SELECT min(occurred_at),max(occurred_at),count(*)
        FROM visible WHERE event_id=?""", [*bind, rid]).fetchone()
    if not selected[2]:
        return None
    meta = db.execute("SELECT person,layer,project,member_count,card_status,card_title,card_summary "
                      "FROM events WHERE id=?", (rid,)).fetchone()
    keys = db.execute(cte + """SELECT DISTINCT k.key_kind,k.key_value FROM event_keys k
        JOIN visible v ON v.event_id=k.event_id JOIN json_each(v.anchors) a
        WHERE k.event_id=? AND k.key_kind=json_extract(a.value,'$.kind') AND k.key_value=json_extract(a.value,'$.value')
        ORDER BY k.key_kind,k.key_value""", [*bind, rid])
    members = db.execute(cte + """SELECT id,source_type,occurred_at,text FROM visible WHERE event_id=?
        ORDER BY occurred_at,id LIMIT ? OFFSET ?""", [*bind, rid, limit, offset])
    # 个人归属不会随成员变化；项目和层可不同，只显示已经过可见性过滤的成员所共享的值。
    ownership = db.execute(cte + """SELECT min(person),CASE WHEN min(layer)=max(layer) THEN min(layer) ELSE '' END,
        CASE WHEN min(project)=max(project) THEN min(project) ELSE '' END FROM visible WHERE event_id=?""", [*bind, rid]).fetchone()
    event = {"id": rid, "keys": [{"kind": k, "value": v} for k, v in keys], "start": selected[0],
             "end": selected[1], "memberCount": selected[2], "person": ownership[0], "layer": ownership[1],
             "project": ownership[2], "members": [dict(zip(("id", "type", "at", "text"), row)) for row in members]}
    event["more"] = max(0, selected[2] - offset - len(event["members"]))
    if selected[2] == meta[3] and meta[4] == "ok":
        event["card"] = {"title": meta[5], "summary": meta[6]}
    return event


def block(profile: str, query: str, hits: list[dict], **filters) -> list[dict]:
    store = _store(profile)
    cte, bind = _cte(filters)
    with closing(store._conn()) as db, db:
        db.execute("BEGIN")
        ranked = _matched(db, cte, bind, sorted({m.group().upper() for m in _IDENTIFIER.finditer(query)}))
        for hit in hits:
            row = db.execute(cte + "SELECT event_id FROM visible WHERE id=?", [*bind, hit["id"]]).fetchone()
            if row and row[0] not in ranked:
                ranked.append(row[0])
        events, remaining = [], 1200
        for rid in ranked[:5]:
            entry = _event(db, cte, bind, rid, 8)
            if not entry:
                continue
            for member in entry["members"]:
                if len(member["text"]) > remaining:
                    member["text"] = member["text"][:remaining]
                    entry["truncated"] = True
                remaining -= len(member["text"])
            events.append(entry)
        return events


def _page(profile, *, id="", key="", between=None, cursor="", limit=50, list_all=False, **filters):
    if not list_all and sum((bool(id), bool(key), between is not None)) != 1:
        raise ValueError("event_read 需要 id、key 或 between 中的一项")
    size = max(1, min(200, int(limit)))
    try:
        offset = max(0, int(cursor or 0))
    except (TypeError, ValueError):
        raise ValueError("cursor 请使用上一页返回的游标") from None
    store = _store(profile)
    cte, bind = _cte(filters)
    with closing(store._conn()) as db, db:
        db.execute("BEGIN")
        if key or id:
            ids = [id] if id else _matched(db, cte, bind, [key.strip().upper()])
        else:
            bounds = interval(between)
            constraint = "HAVING min(occurred_at)<=? AND max(occurred_at)>=?" if bounds else ""
            params = [*bind, bounds[1], bounds[0]] if bounds else bind
            ids = [row[0] for row in db.execute(cte + f"""SELECT event_id FROM visible
                GROUP BY event_id {constraint} ORDER BY min(occurred_at),event_id""", params)]
        remaining = size
        consumed = 0
        events = []
        more = False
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


def read(profile: str, **args):
    return _page(profile, **args)


def list_page(profile: str, **args):
    return _page(profile, list_all=True, **args)
