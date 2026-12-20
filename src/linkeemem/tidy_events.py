"""整理单对事件成员、键和卡片的可撤回变更。"""

from __future__ import annotations

import sqlite3
import time


def _state(db: sqlite3.Connection, ids: list[str]) -> dict:
    binds = ",".join("?" for _ in ids)
    snapshot = {}
    for table, key in (
        ("events", "id"),
        ("event_keys", "event_id"),
        ("event_members", "event_id"),
        ("event_card_terms", "event_id"),
    ):
        snapshot[table] = [
            dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE {key} IN ({binds}) ORDER BY rowid", ids)
        ]
        snapshot[table].sort(key=lambda r: tuple(str(v) for v in r.values()))
    # 检索词可从记录正文和事件卡恢复。只存卡片业务字段，不复制原始记录。
    return snapshot


def merge(db: sqlite3.Connection, targets: list[str]) -> dict:
    before = _state(db, targets)
    events = before["events"]
    if len(events) != len(targets) or any(e["status"] != "active" for e in events):
        raise ValueError("事件成员已经变化，请刷新建议。")
    if len({(e["person"], e["layer"], e["project"]) for e in events}) != 1:
        raise ValueError("只能合并同一所有者和可见范围的事件。")
    keep = min(events, key=lambda e: (e["start_at"], e["id"]))["id"]
    now = time.time()
    for event in events:
        id = event["id"]
        db.execute("UPDATE events SET card_title=NULL,card_summary=NULL,card_status='' WHERE id=?", (id,))
        if id == keep:
            continue
        # record_id 全库唯一，直接移动原行，保留接入方式、置信度和撤销信息。
        db.execute("UPDATE event_members SET event_id=? WHERE event_id=?", (keep, id))
        db.execute("UPDATE event_keys SET event_id=? WHERE event_id=?", (keep, id))
        db.execute(
            "UPDATE events SET status='archived',member_count=0,start_at=NULL,end_at=NULL,updated_at=? WHERE id=?",
            (now, id),
        )
    bounds = db.execute(
        """SELECT min(r.occurred_at),max(r.occurred_at),count(*) FROM records r JOIN event_members m
                        ON m.record_id=r.id WHERE m.event_id=? AND m.revoked_at IS NULL AND r.status='active'""",
        (keep,),
    ).fetchone()
    db.execute("UPDATE events SET start_at=?,end_at=?,member_count=?,updated_at=? WHERE id=?", (*bounds, now, keep))
    return {"ids": targets, "before": before, "after": _state(db, targets)}


def undo_merge(db: sqlite3.Connection, journal: dict) -> None:
    from .engine.capabilities.memory.search_text import index_terms

    ids = journal["ids"]
    if _state(db, ids) != journal["after"]:
        raise ValueError("事件成员已有后续更新，请重新核对。")
    binds = ",".join("?" for _ in ids)
    for table in ("event_keys", "event_members", "event_card_terms"):
        db.execute(f"DELETE FROM {table} WHERE event_id IN ({binds})", ids)
    for event in journal["before"]["events"]:
        columns = [k for k in event if k != "id"]
        db.execute(
            "UPDATE events SET " + ",".join(k + "=?" for k in columns) + " WHERE id=?",
            [*[event[k] for k in columns], event["id"]],
        )
    for table in ("event_keys", "event_members", "event_card_terms"):
        for row in journal["before"][table]:
            db.execute(
                f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", list(row.values())
            )
    for row in journal["before"]["event_card_terms"]:
        event = next(e for e in journal["before"]["events"] if e["id"] == row["event_id"])
        db.execute(
            "UPDATE records SET terms=? WHERE id=?",
            (
                (row["base_terms"] or "") + " " + index_terms(" ".join((event["card_title"], event["card_summary"]))),
                row["record_id"],
            ),
        )
