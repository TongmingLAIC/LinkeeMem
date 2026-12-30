"""核心生命周期：归档、恢复、保留期、按来源撤回、离职和按主题删除。调用方包在一次写事务里。"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from datetime import datetime, timezone

from . import events
from .consolidate import propose

DAY = 86400
_PURGE_REASONS = ("tidy", "retention", "topic_forget", "source_withdrawn")


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).isoformat()


def archive_segment(db: sqlite3.Connection, item_id: str, reason: str = "", now: float | None = None) -> bool:
    """交接点被替换、保留期到期和手工归档共用同一条撤证路径。"""
    now = time.time() if now is None else now
    stamp = _iso(now)
    changed = db.execute(
        "UPDATE segments SET status='archived', archived_at=?, archived_by=? WHERE id=? AND status='active'",
        (stamp, reason, item_id))
    if changed.rowcount:
        db.execute("UPDATE evidence SET withdrawn_at=? WHERE segment_id=? AND withdrawn_at=''", (stamp, item_id))
        db.execute("""
            UPDATE memories SET metadata=json_set(metadata, '$.no_evidence', json('true')), updated_at=?
            WHERE id IN (SELECT memory_id FROM evidence WHERE segment_id=?)
            AND NOT EXISTS (
                SELECT 1 FROM evidence e JOIN segments s ON s.id=e.segment_id
                WHERE e.memory_id=memories.id AND e.withdrawn_at='' AND s.status='active'
                  AND (s.expires_at='' OR julianday(s.expires_at)>julianday(?))
            )
        """, (stamp, item_id, stamp))
        events.detach(db, item_id, stamp)
    return bool(changed.rowcount)


def archive_memory(db: sqlite3.Connection, item_id: str, reason: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    stamp = _iso(now)
    changed = db.execute(
        """UPDATE memories SET status='archived', archived_at=?, archived_by=?, conflict_group='',
           metadata=json_set(metadata, '$.archivedBy', ?), updated_at=?
           WHERE id=? AND status='active'""", (stamp, reason, reason, stamp, item_id))
    if changed.rowcount:
        # 从这条记忆抽取出的图谱关系跟着归档，来源没了关系也不再成立。
        db.execute(
            """UPDATE memories SET status='archived', archived_at=?, archived_by=?, conflict_group='',
               metadata=json_set(metadata, '$.archivedBy', ?), updated_at=?
               WHERE status='active' AND json_extract(metadata, '$.extractedFrom')=?""",
            (stamp, reason, reason, stamp, item_id))
    return bool(changed.rowcount)


def restore_memory(db: sqlite3.Connection, item_id: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    stamp = _iso(now)
    changed = db.execute(
        """UPDATE memories SET status='active', archived_at='', archived_by='',
           metadata=json_remove(metadata, '$.archivedBy'), updated_at=?
           WHERE id=? AND status='archived' AND archived_by<>'departure'
             AND (valid_to='' OR julianday(valid_to)>julianday(?))""", (stamp, item_id, stamp))
    return bool(changed.rowcount)


def restore_segment(db: sqlite3.Connection, item_id: str, now: float | None = None) -> bool:
    """恢复原文片段只回到可引用状态，不自动恢复已撤回的证据。"""
    now = time.time() if now is None else now
    stamp = _iso(now)
    changed = db.execute(
        """UPDATE segments SET status='active', archived_at='', archived_by=''
           WHERE id=? AND status='archived' AND archived_by<>'departure'
             AND (expires_at='' OR julianday(expires_at)>julianday(?))""", (item_id, stamp))
    return bool(changed.rowcount)


def settle_withdrawals(db: sqlite3.Connection, now: float) -> tuple[int, int]:
    """处理证据被撤回后的记忆：模型提炼的全部撤回则归档，直接写的开待复核。"""
    archived = reviews = 0
    while batch := db.execute("SELECT DISTINCT memory_id FROM withdrawn_sources LIMIT 100").fetchall():
        for (mid,) in batch:
            db.execute("DELETE FROM withdrawn_sources WHERE memory_id=?", (mid,))
            row = db.execute("SELECT * FROM memories WHERE id=? AND status='active'", (mid,)).fetchone()
            if not row:
                continue
            active = db.execute("SELECT count(*) FROM evidence WHERE memory_id=? AND withdrawn_at=''",
                                (mid,)).fetchone()[0]
            if active:
                continue
            if row["origin"] == "model":
                archived += archive_memory(db, mid, "source_withdrawn", now)
            elif not db.execute(
                "SELECT 1 FROM tidy_proposals WHERE kind='review' AND status='open' AND targets=?",
                (json.dumps([mid]),),
            ).fetchone():
                propose(db, "review", dict(row), [mid], payload={}, reason="这条记忆的所有证据均已撤回",
                        detector="withdrawal", now=now)
                reviews += 1
    return archived, reviews


def _delete_memories(db: sqlite3.Connection, ids: list[str]) -> int:
    if not ids:
        return 0
    db.execute("PRAGMA secure_delete=ON")
    batch = json.dumps(ids)
    db.execute(
        """UPDATE tidy_proposals SET decision=NULL
           WHERE decision IS NOT NULL AND kind<>'share' AND EXISTS (
               SELECT 1 FROM json_each(decision,'$.after') WHERE key IN (SELECT value FROM json_each(?)))""",
        (batch,))
    db.execute(
        """UPDATE tidy_proposals SET payload=json_remove(payload,'$.values')
           WHERE kind='conflict' AND EXISTS (SELECT 1 FROM json_each(targets)
               WHERE value IN (SELECT value FROM json_each(?)))""", (batch,))
    return db.executemany("DELETE FROM memories WHERE id=?", [(rid,) for rid in ids]).rowcount


def _delete_segments(db: sqlite3.Connection, ids: list[str]) -> int:
    if not ids:
        return 0
    db.execute("PRAGMA secure_delete=ON")
    db.executemany("DELETE FROM evidence WHERE segment_id=?", [(sid,) for sid in ids])
    rows = db.execute(
        "SELECT DISTINCT source_id FROM segments WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(ids),)).fetchall()
    deleted = db.executemany("DELETE FROM segments WHERE id=?", [(sid,) for sid in ids]).rowcount
    # 片段全部清掉的来源不再留登记（会话键名、内容哈希、人名都属于残留信息）。
    for (source_id,) in rows:
        _drop_empty_source(db, source_id)
    return deleted


def _drop_empty_source(db: sqlite3.Connection, source_id: str) -> None:
    if not db.execute("SELECT 1 FROM segments WHERE source_id=? LIMIT 1", (source_id,)).fetchone():
        db.execute("DELETE FROM sources WHERE id=?", (source_id,))


def _scrub(db: sqlite3.Connection) -> None:
    """清除后重建全文索引并截断 WAL，避免旧分词留在索引段里。"""
    db.execute("PRAGMA secure_delete=ON")
    for fts in ("memories_fts", "segments_fts"):
        db.execute(f"INSERT INTO {fts}({fts}) VALUES('rebuild')")
    if not db.in_transaction:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def withdraw_source(db: sqlite3.Connection, source_id: str, *, hard: bool = False,
                    now: float | None = None) -> dict:
    """按来源撤回：归档该来源的全部片段，再结算引用这些片段的记忆。"""
    now = time.time() if now is None else now
    ids = [r[0] for r in db.execute("SELECT id FROM segments WHERE source_id=? AND status='active'", (source_id,))]
    withdrawn = 0
    for sid in ids:
        if archive_segment(db, sid, "source_withdrawn", now):
            withdrawn += 1
    archived, reviews = settle_withdrawals(db, now)
    deleted = 0
    if hard:
        rows = db.execute(
            """SELECT m.id FROM memories m WHERE m.status='archived' AND m.origin='model'
               AND EXISTS (SELECT 1 FROM evidence e JOIN segments s ON s.id=e.segment_id
                           WHERE e.memory_id=m.id AND s.source_id=?)
               AND NOT EXISTS (SELECT 1 FROM evidence x WHERE x.memory_id=m.id AND x.withdrawn_at='')""",
            (source_id,)).fetchall()
        deleted = _delete_memories(db, [r[0] for r in rows])
        # 彻底撤回时连片段和来源登记一起清掉，不留下会话键名、内容哈希等残留。
        left = [r[0] for r in db.execute("SELECT id FROM segments WHERE source_id=?", (source_id,))]
        if left:
            _delete_segments(db, left)
        else:
            db.execute("DELETE FROM sources WHERE id=?", (source_id,))
        settle_withdrawals(db, now)
    return {"withdrawn": withdrawn, "archived": archived, "reviews": reviews, "deleted": deleted}


def sweep(db: sqlite3.Connection, *, now: float | None = None, deadline: float | None = None) -> dict:
    """保留期到期归档；归档满 30 天的清理；离职到期清理。循环处理直到没有待办。"""
    now = time.time() if now is None else now
    stamp = _iso(now)
    cutoff = _iso(now - 30 * DAY)
    expired = purged = 0
    while deadline is None or time.monotonic() < deadline:
        work = 0
        ids = [r[0] for r in db.execute(
            """SELECT id FROM segments WHERE status='active' AND expires_at<>''
               AND julianday(expires_at)<=julianday(?) ORDER BY expires_at LIMIT 100""", (stamp,))]
        for sid in ids:
            expired += archive_segment(db, sid, "retention", now)
        work += len(ids)
        reasons = ",".join("?" for _ in _PURGE_REASONS)
        ids = [r[0] for r in db.execute(
            f"""SELECT id FROM memories WHERE status='archived' AND (
                (archived_by IN ({reasons}) AND julianday(archived_at)<=julianday(?))
                OR (archived_by='departure' AND person IN
                    (SELECT person FROM departure_log WHERE status='pending' AND purge_at<=?))) LIMIT 100""",
            (*_PURGE_REASONS, cutoff, now))]
        purged += _delete_memories(db, ids)
        work += len(ids)
        ids = [r[0] for r in db.execute(
            f"""SELECT s.id FROM segments s JOIN sources src ON src.id=s.source_id
                WHERE s.status='archived' AND (
                (s.archived_by IN ({reasons}) AND julianday(s.archived_at)<=julianday(?))
                OR (s.archived_by='departure' AND src.person IN
                    (SELECT person FROM departure_log WHERE status='pending' AND purge_at<=?))) LIMIT 100""",
            (*_PURGE_REASONS, cutoff, now))]
        purged += _delete_segments(db, ids)
        work += len(ids)
        settle_withdrawals(db, now)
        db.execute("DELETE FROM topic_confirmations WHERE expires_at<=?", (now,))
        db.execute("""UPDATE departure_log SET status='purged' WHERE status='pending' AND purge_at<=?
                      AND person NOT IN (SELECT person FROM memories WHERE archived_by='departure')
                      AND person NOT IN (SELECT src.person FROM segments s JOIN sources src ON src.id=s.source_id
                                         WHERE s.archived_by='departure')""", (now,))
        if not work:
            break
    if purged:
        _scrub(db)
    return {"expired": expired, "purged": purged}


def depart(db: sqlite3.Connection, person: str, *, now: float | None = None, purge_days: int = 90) -> dict:
    if not isinstance(person, str) or not person.strip():
        raise ValueError("请提供离职人员 person")
    now = time.time() if now is None else now
    stamp = _iso(now)
    db.execute(
        """INSERT INTO departure_log(person, departed_at, purge_at, status) VALUES (?, ?, ?, 'pending')
           ON CONFLICT(person) DO UPDATE SET departed_at=excluded.departed_at, purge_at=excluded.purge_at,
           status='pending' WHERE departure_log.status!='pending'""", (person, now, now + purge_days * DAY))
    departed_at = db.execute("SELECT departed_at FROM departure_log WHERE person=?", (person,)).fetchone()[0]
    archived = 0
    for (mid,) in db.execute(
        "SELECT id FROM memories WHERE person=? AND layer='member' AND status='active'", (person,)).fetchall():
        archived += archive_memory(db, mid, "departure", now)
    for (sid,) in db.execute(
        """SELECT s.id FROM segments s JOIN sources src ON src.id=s.source_id
           WHERE src.person=? AND src.layer='member' AND s.status='active'""", (person,)).fetchall():
        changed = db.execute(
            "UPDATE segments SET status='archived', archived_at=?, archived_by='departure' WHERE id=? AND status='active'",
            (stamp, sid))
        if changed.rowcount:
            archived += 1
            events.detach(db, sid, stamp)
    rows = db.execute(
        """SELECT DISTINCT m.id, m.metadata FROM memories m JOIN evidence e ON e.memory_id=m.id
           JOIN segments s ON s.id=e.segment_id JOIN sources src ON src.id=s.source_id
           WHERE m.layer='team' AND src.person=?""", (person,)).fetchall()
    for mid, raw in rows:
        meta = json.loads(raw or "{}")
        meta["departedSources"] = sorted(set(meta.get("departedSources", [])) | {person})
        db.execute("UPDATE memories SET metadata=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), mid))
    return {"person": person, "archived": archived, "departed_at": departed_at}


def _departed(db: sqlite3.Connection, person: str) -> None:
    if not db.execute("SELECT 1 FROM departure_log WHERE person=? AND status='pending'", (person,)).fetchone():
        raise ValueError("没有待处置的离职资料")


def export_departure(db: sqlite3.Connection, person: str) -> str:
    _departed(db, person)
    lines = []
    for row in db.execute("SELECT * FROM memories WHERE person=? AND layer='member' AND archived_by='departure'",
                          (person,)):
        lines.append(json.dumps({"type": "memory", "item": dict(row)}, ensure_ascii=False))
    for row in db.execute(
        """SELECT s.*, src.person, src.layer, src.project, src.session_key, src.agent, src.device_id, src.device_type
           FROM segments s JOIN sources src ON src.id=s.source_id
           WHERE src.person=? AND src.layer='member' AND s.archived_by='departure'""", (person,)):
        lines.append(json.dumps({"type": "record", "item": dict(row)}, ensure_ascii=False))
    return "".join(line + "\n" for line in lines)


def transfer_departure(db: sqlite3.Connection, person: str, to: str, *, now: float | None = None) -> dict:
    if not isinstance(to, str) or not to.strip() or person == to:
        raise ValueError("请提供另一位有效负责人 to")
    _departed(db, person)
    stamp = _iso(time.time() if now is None else now)
    total = 0
    for row in db.execute("SELECT id, metadata FROM memories WHERE person=? AND layer='member' AND archived_by='departure'",
                          (person,)).fetchall():
        meta = json.loads(row["metadata"] or "{}")
        meta.pop("archivedBy", None)
        meta["transferredFrom"] = person
        meta["person"] = to
        db.execute("""UPDATE memories SET person=?, status='active', archived_at='', archived_by='',
                      metadata=?, updated_at=? WHERE id=?""",
                   (to, json.dumps(meta, ensure_ascii=False), stamp, row["id"]))
        total += 1
    segment_rows = db.execute(
        """SELECT s.id, s.source_id FROM segments s JOIN sources src ON src.id=s.source_id
           WHERE src.person=? AND src.layer='member' AND s.archived_by='departure'""", (person,)).fetchall()
    for source_id in {r["source_id"] for r in segment_rows}:
        db.execute("UPDATE sources SET person=? WHERE id=?", (to, source_id))
    for row in segment_rows:
        db.execute("UPDATE segments SET status='active', archived_at='', archived_by='' WHERE id=?", (row["id"],))
        total += 1
    events.replay(db, person=to, now=stamp)
    db.execute("UPDATE departure_log SET status='transferred' WHERE person=?", (person,))
    return {"transferred": total, "to": to}


def purge_departure(db: sqlite3.Connection, person: str, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    _departed(db, person)
    mids = [r[0] for r in db.execute(
        "SELECT id FROM memories WHERE person=? AND layer='member' AND archived_by='departure'", (person,))]
    sids = [r[0] for r in db.execute(
        """SELECT s.id FROM segments s JOIN sources src ON src.id=s.source_id
           WHERE src.person=? AND src.layer='member' AND s.archived_by='departure'""", (person,))]
    n = _delete_memories(db, mids) + _delete_segments(db, sids)
    settle_withdrawals(db, now)
    db.execute("UPDATE departure_log SET status='purged' WHERE person=?", (person,))
    if n:
        _scrub(db)
    return {"purged": n}


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _allowed(project: str, visibility: dict | None) -> bool:
    projects = (visibility or {}).get("projects")
    return projects is None or not project or project in projects


def _topic_terms(query: str) -> list[str]:
    """主题查询的匹配词：整句加切出的双字/单词。用于补查召回没命中的本人条目。"""
    from .search_text import query_terms

    full = query.strip().casefold()
    terms = [t.casefold() for t in query_terms(query) if len(t) >= 2]
    return list(dict.fromkeys([full, *terms]))


def _hit(text: str, terms: list[str]) -> bool:
    return bool(text) and any(t in text for t in terms)


def forget_topic(core, person: str, query: str, *, dry_run: bool = True, confirm_token: str = "",
                 ids: list[str] | None = None, visibility: dict | None = None, provider=None,
                 now: float | None = None) -> dict:
    """按主题遗忘：先预览本人相关记忆和片段，凭一次性确认码归档选中的本人条目。"""
    if not person or not isinstance(query, str) or not query.strip():
        raise ValueError("请提供 person 和 query")
    now = time.time() if now is None else now
    if dry_run:
        filters = {"member_persons": [person], "include_team": True,
                   "projects": (visibility or {}).get("projects"), "include": ["memory", "segments"]}
        page = core.recall(query, filters, 50000, top_k=200, provider=provider)
        items, team, segments = [], [], []
        seen = set()
        for hit in page["memories"]:
            rid = hit["id"]
            if rid in seen:
                continue
            seen.add(rid)
            if hit["layer"] == "team":
                team.append({"id": rid, "type": "memory", "text": hit["content"]})
            elif hit["person"] == person and _allowed(hit["project"], visibility) and len(items) < 200:
                items.append({"id": rid, "type": "memory", "text": hit["content"]})
        for hit in page["segments"]:
            rid = hit["id"]
            if rid in seen or hit["layer"] != "member" or hit["person"] != person:
                continue
            if not _allowed(hit["project"], visibility):
                continue
            seen.add(rid)
            segments.append({"id": rid, "type": "record", "text": hit["content"]})
        # 召回没命中的也补查：人名可能只在来源登记或会话键里，单个实词命中会被长句稀释。
        terms = _topic_terms(query)
        with core._store.read() as db:
            for row in db.execute(
                """SELECT id, project, text FROM memories
                   WHERE status='active' AND layer='member' AND person=? ORDER BY recorded_at DESC""",
                (person,)).fetchall():
                if row["id"] in seen or not _allowed(row["project"], visibility):
                    continue
                if _hit((row["text"] or "").casefold(), terms) and len(items) < 200:
                    seen.add(row["id"])
                    items.append({"id": row["id"], "type": "memory", "text": row["text"]})
            for row in db.execute(
                """SELECT s.id, s.text, src.project, src.session_key, src.title FROM segments s
                   JOIN sources src ON src.id=s.source_id
                   WHERE s.status='active' AND src.layer='member' AND src.person=?""",
                (person,)).fetchall():
                if row["id"] in seen or not _allowed(row["project"], visibility):
                    continue
                if (_hit((row["text"] or "").casefold(), terms)
                        or _hit((row["session_key"] or "").casefold(), terms)
                        or _hit((row["title"] or "").casefold(), terms)):
                    seen.add(row["id"])
                    segments.append({"id": row["id"], "type": "record", "text": row["text"]})
        items.extend(segments[: max(0, 200 - len(items))])
        allowed = {item["id"] for item in items}
        derived = []
        pending = list(allowed)
        with core._store.read() as db:
            while pending:
                rid = pending.pop()
                for (mid,) in db.execute(
                    "SELECT DISTINCT memory_id FROM evidence WHERE segment_id=? AND withdrawn_at=''", (rid,)
                ).fetchall():
                    if mid in seen:
                        continue
                    row = db.execute("SELECT layer, person, project, status FROM memories WHERE id=?", (mid,)).fetchone()
                    if not row or row["status"] != "active":
                        continue
                    seen.add(mid)
                    if row["layer"] == "team":
                        team.append({"id": mid, "type": "memory"})
                    elif row["person"] == person and _allowed(row["project"], visibility):
                        derived.append({"id": mid, "type": "memory"})
                        allowed.add(mid)
                        pending.append(mid)
        token = secrets.token_urlsafe(32)
        with core.write() as db:
            db.execute("INSERT INTO topic_confirmations(digest, person, expires_at, ids) VALUES (?, ?, ?, ?)",
                       (_digest(token), person, now + 300, json.dumps(sorted(allowed))))
        return {"items": items, "derived": derived, "team_items": team, "confirm_token": token,
                "expires_at": now + 300}
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or not isinstance(confirm_token, str):
        raise ValueError("请提交确认码和本次预演的 ids 列表")
    total = 0
    with core.write() as db:
        row = db.execute("SELECT ids FROM topic_confirmations WHERE digest=? AND person=? AND expires_at>?",
                         (_digest(confirm_token), person, now)).fetchone()
        if not row:
            raise ValueError("确认码无效或已过期，请重新预演")
        if not set(ids) <= set(json.loads(row[0])):
            raise ValueError("只能归档预演清单内本人的记忆和记录")
        for rid in set(ids):
            mem = db.execute("SELECT layer, person, project FROM memories WHERE id=? AND status='active'",
                             (rid,)).fetchone()
            if mem and mem["layer"] == "member" and mem["person"] == person and _allowed(mem["project"], visibility):
                total += archive_memory(db, rid, "topic_forget", now)
                continue
            seg = db.execute("SELECT src.layer, src.person, src.project FROM segments s JOIN sources src "
                             "ON src.id=s.source_id WHERE s.id=? AND s.status='active'", (rid,)).fetchone()
            if seg and seg["layer"] == "member" and seg["person"] == person and _allowed(seg["project"], visibility):
                total += archive_segment(db, rid, "topic_forget", now)
        db.execute("DELETE FROM topic_confirmations WHERE digest=?", (_digest(confirm_token),))
        settle_withdrawals(db, now)
    return {"archived": total, "purge_after": now + 30 * DAY}
