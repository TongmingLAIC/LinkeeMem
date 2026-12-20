"""按来源撤回、归档保留期、离职与按主题删除。"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing

from . import records
from .auth import AccessStore
from .engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from .memory_port import run_on_own_loop
from .proposals import propose
from .settings_store import library_setting

DAY = 86400
_TABLE = {"memory": ("memory_v2", "metadata"), "record": ("records", "data")}


def migrate_lifecycle(db: sqlite3.Connection) -> None:
    for sql in (
        """CREATE TABLE IF NOT EXISTS topic_confirmations (
            digest TEXT PRIMARY KEY,person TEXT NOT NULL,expires_at REAL NOT NULL,ids TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS departure_log(
            person TEXT PRIMARY KEY,departed_at REAL NOT NULL,purge_at REAL NOT NULL,status TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS withdrawn_sources(
            memory_id TEXT NOT NULL,kind TEXT NOT NULL,ref TEXT NOT NULL,PRIMARY KEY(memory_id,kind,ref))""",
        "CREATE INDEX IF NOT EXISTS idx_archived_mem ON memory_v2(archived_at) WHERE status='archived'",
        "CREATE INDEX IF NOT EXISTS idx_archived_record ON records(archived_at) WHERE status='archived'",
        """CREATE TRIGGER IF NOT EXISTS handle_withdrawal AFTER UPDATE OF withdrawn_at ON memory_evidence
            WHEN OLD.withdrawn_at IS NULL AND NEW.withdrawn_at IS NOT NULL BEGIN
            INSERT OR IGNORE INTO withdrawn_sources VALUES(NEW.memory_id,NEW.source_kind,NEW.source_ref); END""",
        """CREATE TRIGGER IF NOT EXISTS withdraw_deleted_record AFTER DELETE ON records BEGIN
            UPDATE memory_evidence SET withdrawn_at=CAST(strftime('%s','now') AS REAL)
            WHERE source_kind='record' AND source_ref=OLD.id AND withdrawn_at IS NULL; END""",
    ):
        db.execute(sql)
    # 离职可转交。归档原始条目时保持团队证据的来源关系。
    db.execute("DROP TRIGGER IF EXISTS memory_evidence_archive")
    db.execute("""CREATE TRIGGER memory_evidence_archive AFTER UPDATE OF status ON memory_v2
        WHEN OLD.status='active' AND NEW.status='archived' AND
        COALESCE(json_extract(NEW.metadata,'$.archivedBy'),'')!='departure' BEGIN
        UPDATE memory_evidence SET withdrawn_at=CAST(strftime('%s','now') AS REAL)
        WHERE source_kind='memory' AND source_ref=OLD.id AND withdrawn_at IS NULL; END""")


def _db(profile: str) -> sqlite3.Connection:
    store = records._store(profile)
    if store.read_only:
        raise ValueError(store.read_only)
    conn = store._conn()
    conn.row_factory = sqlite3.Row
    return conn


def _archive(db, kind, ids, reason, now):
    table, meta = _TABLE[kind]
    return db.executemany(
        f"""UPDATE {table} SET status='archived', archived_at=?,
        {meta}=json_set(COALESCE({meta},'{{}}'),'$.archivedBy',?) WHERE id=? AND status='active'""",
        [(now, reason, rid) for rid in ids],
    ).rowcount


def settle_withdrawals(db: sqlite3.Connection, now: float) -> tuple[int, int]:
    archived = reviews = 0
    while batch := db.execute("SELECT DISTINCT memory_id FROM withdrawn_sources LIMIT 100").fetchall():
        for (mid,) in batch:
            # 删除待办在当前事务内完成；级联归档可产生下一批待办。
            db.execute("DELETE FROM withdrawn_sources WHERE memory_id=?", (mid,))
            row = db.execute("SELECT * FROM memory_v2 WHERE id=? AND status='active'", (mid,)).fetchone()
            if not row:
                continue
            active = db.execute(
                "SELECT count(*) FROM memory_evidence WHERE memory_id=? AND withdrawn_at IS NULL", (mid,)
            ).fetchone()[0]
            if active:
                if row["layer"] == "team":
                    support = db.execute(
                        """SELECT count(DISTINCT m.person) FROM memory_evidence e
                        JOIN memory_v2 m ON e.source_kind='memory' AND e.source_ref=m.id
                        WHERE e.memory_id=? AND e.withdrawn_at IS NULL""",
                        (mid,),
                    ).fetchone()[0]
                    db.execute(
                        """UPDATE memory_v2 SET metadata=json_set(metadata,'$.support',?)
                        WHERE id=? AND json_type(metadata,'$.support') IS NOT NULL""",
                        (support, mid),
                    )
                continue
            if row["origin"] == "model":
                archived += _archive(db, "memory", [mid], "source_withdrawn", now)
            elif not db.execute(
                "SELECT 1 FROM tidy_proposals WHERE kind='review' AND status='open' AND targets=?", (json.dumps([mid]),)
            ).fetchone():
                propose(db, "review", row, [mid], payload={}, reason="这条记忆的所有证据均已撤回")
                reviews += 1
    return archived, reviews


def withdraw(profile: str, source_kind: str, source_refs: str | list[str], *, hard: bool = False) -> dict:
    refs = [source_refs] if isinstance(source_refs, str) else list(source_refs)
    now = time.time()
    with closing(_db(profile)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        withdrawn = db.executemany(
            """UPDATE memory_evidence SET withdrawn_at=? WHERE source_kind=?
            AND source_ref=? AND withdrawn_at IS NULL""",
            [(now, source_kind, ref) for ref in refs],
        ).rowcount
        archived, reviews = settle_withdrawals(db, now)
        deleted = 0
        if hard:
            for ref in refs:
                ids = [
                    r[0]
                    for r in db.execute(
                        """SELECT m.id FROM memory_v2 m JOIN memory_evidence e
                    ON m.id=e.memory_id WHERE e.source_kind=? AND e.source_ref=? AND m.status='archived'
                    AND m.origin='model'
                    AND NOT EXISTS (SELECT 1 FROM memory_evidence x WHERE x.memory_id=m.id AND x.withdrawn_at IS NULL)
                    """,
                        (source_kind, ref),
                    )
                ]
                deleted += _delete(db, "memory", ids)
            settle_withdrawals(db, now)
    if deleted:
        with closing(_db(profile)) as db:
            _scrub(db, now, True)
    return {"withdrawn": withdrawn, "archived": archived, "reviews": reviews, "deleted": deleted}


def _delete(db: sqlite3.Connection, kind: str, ids: list[str]) -> int:
    if not ids:
        return 0
    table, _ = _TABLE[kind]
    db.execute("PRAGMA secure_delete=ON")
    # 撤回快照中的偏好引文、证据定位和事件卡也可能含原文。清除后仅保留单号、状态和操作痕迹。
    batch = json.dumps(ids)
    if kind == "memory":
        db.execute(
            """UPDATE tidy_proposals SET decision=NULL
               WHERE decision IS NOT NULL AND kind NOT IN ('share','event_merge')
               AND EXISTS (SELECT 1 FROM json_each(decision,'$.after')
                           WHERE key IN (SELECT value FROM json_each(?)))""",
            (batch,),
        )
        db.execute(
            """UPDATE tidy_proposals SET payload=json_remove(payload,'$.values')
               WHERE kind='conflict' AND EXISTS (SELECT 1 FROM json_each(targets)
               WHERE value IN (SELECT value FROM json_each(?)))""",
            (batch,),
        )
    else:
        db.execute(
            """UPDATE tidy_proposals SET decision=NULL
               WHERE kind='event_merge' AND decision IS NOT NULL AND EXISTS (
                   SELECT 1 FROM json_each(decision,'$.event.before.event_members')
                   WHERE json_extract(value,'$.record_id') IN (SELECT value FROM json_each(?)))""",
            (batch,),
        )
    return db.executemany(f"DELETE FROM {table} WHERE id=?", [(rid,) for rid in ids]).rowcount


def _scrub(db, now, http):
    # 重建 FTS 段，保证旧分词也不会留在段内。先清空、提交，再截断 WAL。
    db.execute("PRAGMA secure_delete=ON")
    with db:
        for fts in ("memory_fts", "records_fts"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (fts,)).fetchone():
                db.execute(f"INSERT INTO {fts}({fts}) VALUES('rebuild')")
    if http:
        day = str(int(now) // DAY)
        old = db.execute("SELECT value FROM schema_meta WHERE key='last_vacuum_day'").fetchone()
        if not old or old[0] != day:
            db.execute("VACUUM")
            with db:
                db.execute("INSERT OR REPLACE INTO schema_meta VALUES('last_vacuum_day',?)", (day,))
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def sweep(profile: str, *, now: float | None = None, http_mode: bool = False, deadline: float | None = None) -> dict:
    now = time.time() if now is None else now
    expired = purged = 0
    with closing(_db(profile)) as db:
        while deadline is None or time.monotonic() < deadline:
            with db:
                db.execute("BEGIN IMMEDIATE")
                ids = [
                    r[0]
                    for r in db.execute(
                        """SELECT id FROM records WHERE status='active' AND expires_at<=?
                    ORDER BY expires_at LIMIT 100""",
                        (now,),
                    )
                ]
                expired += _archive(db, "record", ids, "retention", now)
                work = len(ids)
                for kind, (table, meta) in _TABLE.items():
                    ids = [
                        r[0]
                        for r in db.execute(
                            f"""SELECT id FROM {table} WHERE status='archived' AND (
                        (archived_at<=? AND json_extract({meta},'$.archivedBy') IN ('tidy','retention','topic_forget','source_withdrawn'))
                        OR (json_extract({meta},'$.archivedBy')='departure' AND person IN
                            (SELECT person FROM departure_log WHERE status='pending' AND purge_at<=?))) LIMIT 100""",
                            (now - 30 * DAY, now),
                        )
                    ]
                    purged += _delete(db, kind, ids)
                    work += len(ids)
                settle_withdrawals(db, now)
                db.execute("DELETE FROM topic_confirmations WHERE expires_at<=?", (now,))
                if not work:
                    db.execute(
                        "UPDATE departure_log SET status='purged' WHERE status='pending' AND purge_at<=?", (now,)
                    )
            if not work:
                break
        if purged:
            _scrub(db, now, http_mode)
    return {"expired": expired, "purged": purged}


def depart(profile: str, person: str, *, access: AccessStore, now: float | None = None) -> dict:
    if not person.strip():
        raise ValueError("请提供离职人员 person")
    now = time.time() if now is None else now
    days = int(library_setting(profile, "departure.purge_days", 90))
    with closing(_db(profile)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO departure_log VALUES(?,?,?,'pending')
                    ON CONFLICT(person) DO UPDATE SET departed_at=excluded.departed_at,
                    purge_at=excluded.purge_at,status='pending' WHERE departure_log.status!='pending'""",
            (person, now, now + days * DAY),
        )
        stamp = db.execute("SELECT departed_at FROM departure_log WHERE person=?", (person,)).fetchone()[0]
        archived = 0
        for kind, (table, _) in _TABLE.items():
            ids = [
                r[0]
                for r in db.execute(
                    f"SELECT id FROM {table} WHERE person=? AND layer='member' AND status='active'", (person,)
                )
            ]
            archived += _archive(db, kind, ids, "departure", now)
        for mid, meta in db.execute(
            """SELECT DISTINCT t.id,t.metadata FROM memory_v2 t JOIN memory_evidence e
                ON e.memory_id=t.id LEFT JOIN memory_v2 m ON m.id=e.source_ref AND e.source_kind='memory'
                LEFT JOIN records r ON r.id=e.source_ref AND e.source_kind='record'
                WHERE t.layer='team' AND COALESCE(m.person,r.person)=?""",
            (person,),
        ).fetchall():
            data = json.loads(meta or "{}")
            data["departedSources"] = sorted(set(data.get("departedSources", [])) | {person})
            db.execute("UPDATE memory_v2 SET metadata=? WHERE id=?", (json.dumps(data, ensure_ascii=False), mid))
    access.mark_departed(profile, person, stamp)
    return {"person": person, "archived": archived, "departed_at": stamp}


def _departed(db, person):
    if not db.execute("SELECT 1 FROM departure_log WHERE person=? AND status='pending'", (person,)).fetchone():
        raise ValueError("没有待处置的离职资料")


def _depart_rows(db, kind, person):
    table, meta = _TABLE[kind]
    return db.execute(
        f"""SELECT * FROM {table} WHERE person=? AND layer='member' AND status='archived'
        AND json_extract({meta},'$.archivedBy')='departure'""",
        (person,),
    ).fetchall()


def export_departure(profile: str, person: str) -> str:
    with closing(_db(profile)) as db, db:
        db.execute("BEGIN")
        _departed(db, person)
        lines = []
        for kind in _TABLE:
            for row in _depart_rows(db, kind, person):
                data = {k: row[k] for k in row.keys() if k != "embedding"}
                lines.append(json.dumps({"type": kind, "item": data}, ensure_ascii=False))
        return "".join(line + "\n" for line in lines)


def transfer(profile: str, person: str, to: str) -> dict:
    if not isinstance(to, str) or not to.strip() or person == to:
        raise ValueError("请提供另一位有效负责人 to")
    with closing(_db(profile)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _departed(db, person)
        total = 0
        for kind, (table, meta) in _TABLE.items():
            rows = _depart_rows(db, kind, person)
            for row in rows:
                source = json.loads(row[meta] or "{}")
                source.pop("archivedBy", None)
                source["transferredFrom"] = person
                if kind == "memory":
                    source["person"] = to
                changes = ", expires_at=NULL" if kind == "record" else ""
                try:
                    db.execute(
                        f"UPDATE {table} SET person=?,status='active',archived_at=NULL,{meta}=?{changes} WHERE id=?",
                        (to, json.dumps(source, ensure_ascii=False), row["id"]),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("目标负责人已有相同来源编号或内容的记录，请先处理重复记录再转交") from exc
            total += len(rows)
        from .events import replay

        replay(db, person=to)
        db.execute("UPDATE departure_log SET status='transferred' WHERE person=?", (person,))
        return {"transferred": total, "to": to}


def purge_departure(profile: str, person: str) -> dict:
    now = time.time()
    with closing(_db(profile)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            _departed(db, person)
            n = sum(_delete(db, kind, [r["id"] for r in _depart_rows(db, kind, person)]) for kind in _TABLE)
            settle_withdrawals(db, now)
            db.execute("UPDATE departure_log SET status='purged' WHERE person=?", (person,))
        if n:
            _scrub(db, now, True)
        return {"purged": n}


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _topic_scope(db, rid, person, visibility):
    for kind, (table, _) in _TABLE.items():
        row = db.execute(f"SELECT layer,person,project FROM {table} WHERE id=? AND status='active'", (rid,)).fetchone()
        if row and (row["person"] == person or row["layer"] == "team"):
            projects = (visibility or {}).get("projects")
            if projects is None or not row["project"] or row["project"] in projects:
                return kind, row["layer"]
    return None


def forget_topic(
    profile: str,
    person: str,
    query: str,
    *,
    dry_run: bool = True,
    confirm_token: str = "",
    ids: list[str] | None = None,
    visibility: dict | None = None,
    now: float | None = None,
) -> dict:
    if not person or not isinstance(query, str) or not query.strip():
        raise ValueError("请提供 person 和 query")
    now = time.time() if now is None else now
    if dry_run:
        store = records._store(profile, embedding=True)
        try:
            memory = SQLiteMemoryStore(db_path=store._path, embedding=store._embedding)
            bind = []
            clauses = ["m.status='active'"]
            memory._visibility_filters(
                clauses,
                bind,
                projects=(visibility or {}).get("projects"),
                member_scopes=None,
                member_persons=[person],
                include_team=True,
            )
            where = " AND ".join(clauses)
            ranked = run_on_own_loop(memory._rank(where + " AND m.layer='member'", bind, query, 200))
            personal = [dict(id=item.id, type="memory", text=item.content) for _, item in ranked[:200]]
            raw = [
                {"id": row["id"], "type": "record", "text": row["content"]}
                for row in records.search(
                    profile, query, top_k=200, person=person, layer="member", visibility=visibility
                )["results"]
            ]
            ordered = sorted(
                ((rank, lane, item) for lane, rows in enumerate((personal, raw)) for rank, item in enumerate(rows)),
                key=lambda x: x[:2],
            )
            found = [item for _, _, item in ordered[:200]]
            team_hits = run_on_own_loop(memory._rank(where + " AND m.layer='team'", bind, query, 200))
            found.extend(dict(id=item.id, type="memory", text=item.content) for _, item in team_hits[:200])
        finally:
            if store._embedding is not None:
                run_on_own_loop(store.aclose())
        with closing(_db(profile)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            items, team, derived = [], [], []
            seen, allowed = set(), set()
            for hit in found:
                rid = hit["id"]
                if rid in seen:
                    continue
                seen.add(rid)
                scope = _topic_scope(db, rid, person, visibility)
                if not scope:
                    continue
                if scope[1] == "team":
                    team.append(hit)
                elif len(items) < 200:
                    items.append(hit)
                    allowed.add(rid)
            pending = list(allowed)
            while pending:
                rid = pending.pop()
                for (mid,) in db.execute(
                    "SELECT memory_id FROM memory_evidence WHERE source_ref=? AND withdrawn_at IS NULL", (rid,)
                ):
                    scope = _topic_scope(db, mid, person, visibility)
                    if mid in seen or not scope:
                        continue
                    seen.add(mid)
                    if scope[1] == "team":
                        team.append({"id": mid, "type": "memory"})
                    else:
                        derived.append({"id": mid, "type": "memory"})
                        allowed.add(mid)
                        pending.append(mid)
                for (eid,) in db.execute("SELECT event_id FROM event_members WHERE record_id=?", (rid,)):
                    if eid not in seen:
                        derived.append({"id": eid, "type": "event"})
                        seen.add(eid)
            token = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO topic_confirmations VALUES(?,?,?,?)",
                (_digest(token), person, now + 300, json.dumps(sorted(allowed))),
            )
        return {"items": items, "derived": derived, "team_items": team, "confirm_token": token, "expires_at": now + 300}
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or not isinstance(confirm_token, str):
        raise ValueError("请提交确认码和本次预演的 ids 列表")
    with closing(_db(profile)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT ids FROM topic_confirmations WHERE digest=? AND person=? AND expires_at>?",
            (_digest(confirm_token), person, now),
        ).fetchone()
        if not row:
            raise ValueError("确认码无效或已过期，请重新预演")
        if not set(ids) <= set(json.loads(row[0])):
            raise ValueError("只能归档预演清单内本人的记忆和记录")
        total = 0
        for rid in set(ids):
            scope = _topic_scope(db, rid, person, visibility)
            if scope and scope[1] == "member":
                total += _archive(db, scope[0], [rid], "topic_forget", now)
        db.execute("DELETE FROM topic_confirmations WHERE digest=?", (_digest(confirm_token),))
        settle_withdrawals(db, now)
        return {"archived": total, "purge_after": now + 30 * DAY}
