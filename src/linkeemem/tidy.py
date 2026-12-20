"""库内整理单、租约和裁决。对条目、出处的变更及其撤回在一个 SQLite 事务提交。"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone

from .admin_data import memory_database
from .engine.capabilities.hooks.audit import AuditLogHook, audit_private
from .engine.capabilities.memory.providers.migrations import ensure_library
from .engine.capabilities.memory.search_text import content_key, index_terms, query_terms
from .fact_comparison import equivalent, same_time
from .proposals import propose
from .settings_store import library_setting
from .terms import vocabulary


def migrate_tidy(conn: sqlite3.Connection) -> None:
    from .lifecycle import migrate_lifecycle

    migrate_lifecycle(conn)
    if "review_state" not in {r[1] for r in conn.execute("PRAGMA table_info(memory_v2)")}:
        conn.execute("ALTER TABLE memory_v2 ADD COLUMN review_state TEXT NOT NULL DEFAULT ''")
    conn.execute("""CREATE TABLE IF NOT EXISTS tidy_notices (
        proposal TEXT NOT NULL,person TEXT NOT NULL,memory TEXT NOT NULL,result TEXT NOT NULL,
        reason TEXT NOT NULL,shown INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(proposal,person,memory))""")
    conn.execute("INSERT OR IGNORE INTO schema_meta VALUES ('tidy_lease',?)", ('{"holder":"","expires_at":0}',))


def _db(profile: str) -> sqlite3.Connection:
    path = ensure_library(profile)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _scope(p, person, project, projects=None):
    if person is not None and not (p["layer"] == "member" and p["person"] == person):
        raise ValueError("当前成员不能处理这张整理单。")
    if project is not None and (p["layer"] != "team" or p["project"] != project):
        raise ValueError("当前项目负责人不能处理这张整理单。")
    if projects is not None and p["project"] not in projects:
        raise PermissionError("该整理单不属于当前可见项目。")


def _get(
    db: sqlite3.Connection, id: str, person: str | None, project: str | None, projects: list[str] | None = None
) -> dict:
    row = db.execute("SELECT * FROM tidy_proposals WHERE id=?", (id,)).fetchone()
    if not row:
        raise ValueError("整理单不存在，请刷新列表。")
    result = dict(row)
    _scope(result, person, project, projects)
    for key in ("targets", "payload", "decision"):
        if result[key]:
            result[key] = json.loads(result[key])
    return result


def list_proposals(
    profile: str,
    *,
    kind: str = "",
    status: str = "open",
    person: str | None = None,
    project: str | None = None,
    detector: str = "",
    limit: int | str = 200,
    sort: str = "age",
    filter_project: str = "",
    layer: str = "",
    memory_kind: str = "",
    cursor: str | None = None,
    projects: list[str] | None = None,
) -> dict:
    query, args = [], []
    for key, value in (("kind", kind), ("status", status), ("detector", detector)):
        if value and value != "all":
            query.append(key + "=?")
            args.append(value)
    if person is not None:
        query.extend(["person=?", "layer='member'"])
        args.append(person)
    if project is not None:
        query.extend(["project=?", "layer='team'"])
        args.append(project)
    if projects is not None:
        query.append("project IN (SELECT value FROM json_each(?))")
        args.append(_json(projects))
    if filter_project:
        query.append("project=?")
        args.append(filter_project)
    if layer:
        query.append("layer=?")
        args.append(layer)
    if memory_kind:
        query.append("EXISTS(SELECT 1 FROM memory_v2 WHERE id=json_extract(targets,'$[0]') AND kind=?)")
        args.append(memory_kind)
    where = " WHERE " + " AND ".join(query) if query else ""
    # 按支持人数较多的一侧排序。直接读取当前计数，证据撤回后也能正确分页。
    order = "created_at,id"
    if sort == "support":
        order = """COALESCE((SELECT max(json_extract(m.metadata,'$.support'))
                 FROM memory_v2 m WHERE m.id IN (json_extract(targets,'$[0]'),json_extract(targets,'$[1]'))
                 AND json_type(m.metadata,'$.support')='integer'),0) DESC,created_at,id"""
    with closing(_db(profile)) as db:
        size = max(1, min(1000, int(limit)))
        offset = max(0, int(cursor or 0))
        rows = db.execute(
            """SELECT id,kind,layer,person,project,targets,payload,reason,detector,score,
                           created_at,status,decided_by,decided_at,
                           (decision IS NOT NULL AND kind!='share' AND status IN ('applied','dismissed')) AS canUndo
                           FROM tidy_proposals"""
            + where
            + " ORDER BY "
            + order
            + " LIMIT ? OFFSET ?",
            [*args, size + 1, offset],
        )
        items = []
        for row in rows:
            item = dict(row)
            item["canUndo"] = bool(item["canUndo"])
            item["targets"] = json.loads(item["targets"])
            item["payload"] = json.loads(item["payload"])
            items.append(item)
    return {"items": items[:size], **({"cursor": str(offset + size)} if len(items) > size else {})}


def _memories(db: sqlite3.Connection, ids: list[str]) -> list[dict]:
    rows = []
    for id in ids:
        row = db.execute("SELECT * FROM memory_v2 WHERE id=?", (id,)).fetchone()
        if row:
            item = dict(row)
            item["metadata"] = json.loads(item["metadata"] or "{}")
            rows.append(item)
    return rows


def _evidence(db: sqlite3.Connection, id: str) -> list[dict]:
    return [dict(r) for r in db.execute("SELECT * FROM memory_evidence WHERE memory_id=?", (id,))]


def _rank(db, item):
    evidence = [e for e in _evidence(db, item["id"]) if e["withdrawn_at"] is None]
    primary = item["origin"] == "import" and any(e["source_kind"] == "kb_chunk" for e in evidence)
    support = item["metadata"].get("support")
    return (
        3 if primary else 2 if item["origin"] == "agent" else 1,
        support if type(support) is int else 0,
        len(evidence),
        item["occurred_at"] or item["created_at"],
    )


def _suggest(db: sqlite3.Connection, rows: list[dict]) -> dict:
    if len(rows) < 2:
        return {}
    ranked = sorted(((_rank(db, r), r["id"]) for r in rows), reverse=True)
    if ranked[0][0] == ranked[1][0]:
        return {}
    reason = next(
        label
        for label, a, b in zip(
            ("来源级别较高", "支持人数较多", "有效证据较多", "发生时间较新"), ranked[0][0], ranked[1][0]
        )
        if a != b
    )
    return {"winner": ranked[0][1], "reason": reason}


def _visible_evidence(
    db: sqlite3.Connection, profile: str, memory_id: str, visibility, reads: list[dict]
) -> list[dict]:
    from .evidence import source_visible

    result = []
    for evidence in _evidence(db, memory_id):
        kind, ref = evidence["source_kind"], evidence["source_ref"]
        if evidence["withdrawn_at"] is not None or not source_visible(db, profile, kind, ref, visibility):
            continue
        if kind in ("memory", "record"):
            sql = (
                "SELECT content,person,layer FROM memory_v2 WHERE id=? AND status='active'"
                if kind == "memory"
                else "SELECT text,person,layer FROM records WHERE id=? AND status='active'"
            )
            source = db.execute(sql, (ref,)).fetchone()
            if not source:
                continue
            evidence["text"] = source[0]
            reads.append({"person": source["person"], "layer": source["layer"]})
        result.append(evidence)
    return result


def detail(
    profile: str,
    id: str,
    *,
    person: str | None = None,
    project: str | None = None,
    required_kind: str = "",
    projects: list[str] | None = None,
    reader: str = "",
) -> dict:
    from .memory_port import _recall_visibility

    reads = []
    visibility = _recall_visibility()
    with closing(_db(profile)) as db:
        # 在同一读快照内校验所有权、可见性并读取正文。
        db.execute("BEGIN")
        result = _get(db, id, person, project, projects)
        if required_kind and result["kind"] != required_kind:
            raise ValueError("请选择正确类型的整理单。")
        rows = _memories(db, result["targets"])
        details = []
        for row in rows:
            if (
                row["layer"] != result["layer"]
                or (row["layer"] == "member" and (row["person"] or "") != result["person"])
                or (projects is not None and row["project"] not in projects)
                or (project is not None and row["project"] != project)
            ):
                raise PermissionError("条目的所属范围已变化，请重新核对。")
            data = {
                k: row[k]
                for k in (
                    "id",
                    "content",
                    "person",
                    "layer",
                    "project",
                    "occurred_at",
                    "origin",
                    "kind",
                    "status",
                    "recall_count",
                    "last_recalled_at",
                )
            }
            data["support"] = _rank(db, row)[1]
            data.update(occurredAt=row["occurred_at"], recallCount=row["recall_count"])
            data["evidence"] = _visible_evidence(db, profile, row["id"], visibility, reads)
            details.append(data)
        result.pop("decision", None)
        result["items"] = details
        result["suggestion"] = _suggest(db, rows)
        result["payload"]["suggestion"] = result["suggestion"]
    audit_private(profile, reader or person or "admin", "tidy.detail", details + reads)
    return result


def stats(profile: str, *, person: str | None = None) -> dict:
    where = " WHERE layer='member' AND person=?" if person is not None else ""
    args = [person] if person is not None else []
    with closing(_db(profile)) as db:
        by = [
            dict(r)
            for r in db.execute(
                """SELECT project,layer,status,count(*) AS count,
            sum(CASE WHEN created_at<? AND status='open' THEN 1 ELSE 0 END) AS overdue
            FROM tidy_proposals"""
                + where
                + " GROUP BY kind,project,layer,status HAVING kind='conflict'",
                [time.time() - 7 * 86400, *args],
            )
        ]
        kinds = [
            dict(r)
            for r in db.execute(
                "SELECT kind,status,count(*) AS count FROM tidy_proposals" + where + " GROUP BY kind,status", args
            )
        ]
    for r in by:
        r["open"] = r["count"] if r["status"] == "open" else 0
    return {
        "groups": by,
        "counts": kinds,
        "open": sum(r["count"] for r in by if r["status"] == "open"),
        "overdue": sum(r["overdue"] for r in by),
    }


def status(profile: str) -> dict:
    with closing(_db(profile)) as db:
        row = db.execute("SELECT value FROM schema_meta WHERE key='tidy_last_run'").fetchone()
        lease = db.execute("SELECT value FROM schema_meta WHERE key='tidy_lease'").fetchone()
    return {
        **(json.loads(row[0]) if row else {"lastRunAt": None, "durationMs": 0, "counts": {}, "autoApplied": 0}),
        "running": bool(lease and json.loads(lease[0])["expires_at"] > time.time()),
    }


def notices(profile: str, person: str) -> list[dict]:
    path = memory_database(profile)
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as probe:
        if not probe.execute("SELECT 1 FROM sqlite_master WHERE name='tidy_notices'").fetchone():
            return []
        if not probe.execute("SELECT 1 FROM tidy_notices WHERE shown=0 AND person=? LIMIT 1", (person,)).fetchone():
            return []
    with closing(_db(profile)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        result = [
            dict(r)
            for r in db.execute(
                """SELECT 'conflict_resolved' AS type,memory,result,reason
               FROM tidy_notices WHERE person=? AND shown=0""",
                (person,),
            )
        ]
        if result:
            db.execute("UPDATE tidy_notices SET shown=1 WHERE person=?", (person,))
            for r in result:
                db.execute(
                    "UPDATE memory_v2 SET metadata=json_set(metadata,'$.noticeShown',json('true')) WHERE id=? AND person=?",
                    (r["memory"], person),
                )
    return result


# 只快照本次改动的状态和出处，避免把长期记忆正文复制进裁决日志。
_FIELDS = (
    "id",
    "status",
    "metadata",
    "updated_at",
    "archived_at",
    "conflict_id",
    "review_state",
    "project",
    "last_recalled_at",
)


def _snapshot(db, ids):
    saved = {}
    for id in ids:
        row = db.execute("SELECT " + ",".join(_FIELDS) + " FROM memory_v2 WHERE id=?", (id,)).fetchone()
        if row:
            saved[id] = {"row": dict(row), "evidence": _evidence(db, id)}
    return saved


def _store_row(db, item, now, **changes):
    changes.update(metadata=_json(item["metadata"]), updated_at=now)
    cols = ",".join(k + "=?" for k in changes)
    db.execute("UPDATE memory_v2 SET " + cols + " WHERE id=?", [*changes.values(), item["id"]])


def _archive(db, item, now):
    item["metadata"]["archivedBy"] = "tidy"
    _store_row(db, item, now, status="archived", archived_at=now, conflict_id=None)


def _move_evidence(db, source, target):
    db.execute(
        """INSERT INTO memory_evidence SELECT ?,source_kind,source_ref,source_version,
              locator,method,created_at,withdrawn_at FROM memory_evidence WHERE memory_id=?
              ON CONFLICT(memory_id,source_kind,source_ref) DO UPDATE SET
                source_version=excluded.source_version,locator=excluded.locator,method=excluded.method,
                created_at=excluded.created_at,withdrawn_at=NULL
              WHERE excluded.withdrawn_at IS NULL AND memory_evidence.withdrawn_at IS NOT NULL""",
        (target, source),
    )
    db.execute("DELETE FROM memory_evidence WHERE memory_id=?", (source,))


def _restore(db, snapshot):
    for id, item in snapshot.items():
        fields = item["row"]
        if not db.execute("SELECT 1 FROM memory_v2 WHERE id=?", (id,)).fetchone():
            raise ValueError("条目已经彻底清除，无法恢复。")
        sql = ",".join(k + "=?" for k in fields if k != "id")
        db.execute("UPDATE memory_v2 SET " + sql + " WHERE id=?", [*[v for k, v in fields.items() if k != "id"], id])
        db.execute("DELETE FROM memory_evidence WHERE memory_id=?", (id,))
        for e in item["evidence"]:
            db.execute(
                """INSERT INTO memory_evidence
                (memory_id,source_kind,source_ref,source_version,locator,method,created_at,withdrawn_at)
                VALUES (:memory_id,:source_kind,:source_ref,:source_version,:locator,:method,:created_at,:withdrawn_at)""",
                e,
            )


def _matches_snapshot(current, expected, *, allow_recall: bool = False):
    if current.keys() != expected.keys():
        return False
    for id, state in current.items():
        actual = dict(state["row"])
        wanted = dict(expected[id]["row"])
        for row in (actual, wanted):
            if allow_recall:
                row.pop("last_recalled_at", None)
            meta = json.loads(row["metadata"] or "{}")
            meta.pop("noticeShown", None)
            row["metadata"] = meta
        if actual != wanted or state["evidence"] != expected[id]["evidence"]:
            return False
    return True


def _log(profile, actor, id, kind, action):
    stamp = datetime.now(timezone.utc).isoformat()
    AuditLogHook(memory_database(profile).with_name("audit.jsonl"))._append_sync(
        {
            "action": "conflict.resolve" if kind == "conflict" else "tidy.apply",
            "decision": action,
            "actor": actor,
            "proposal": id,
            "profile": profile,
            "at": stamp,
            "ts": stamp,
        }
    )


def decide(
    profile: str,
    id: str,
    action: str,
    *,
    actor: str,
    person: str | None = None,
    project: str | None = None,
    winner: str = "",
    content: str = "",
    scopes: dict | None = None,
    to: str = "",
    required_kind: str = "",
    projects: list[str] | None = None,
) -> dict:
    from .auth import PROJECT_RE
    from .memory_port import event_time

    now = time.time()
    with closing(_db(profile)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        p = _get(db, id, person, project, projects)
        kind, targets = p["kind"], p["targets"]
        if required_kind and kind != required_kind:
            raise ValueError("请选择正确类型的整理单。")
        if kind == "share":
            raise ValueError("请使用共享审批。")
        if action == "undo":
            journal = p.get("decision") or {}
            if p["status"] not in ("applied", "dismissed") or "before" not in journal:
                raise ValueError("这张单当前不能撤回。")
            if journal.get("event"):
                from .tidy_events import undo_merge

                undo_merge(db, journal["event"])
            current = _snapshot(db, journal["after"])
            if not _matches_snapshot(current, journal["after"], allow_recall=kind != "review"):
                raise ValueError("裁决后的条目已发生其他修改，请重新核对。")
            if kind != "review":
                for mid, prior in journal["before"].items():
                    prior["row"]["last_recalled_at"] = current[mid]["row"]["last_recalled_at"]
            for added in journal.get("added", []):
                db.execute("DELETE FROM memory_v2 WHERE id=?", (added,))
            _restore(db, journal["before"])
            if journal.get("ignoredPair"):
                db.execute("DELETE FROM tidy_dismissed_pairs WHERE a=? AND b=?", sorted(targets))
            db.execute("DELETE FROM tidy_notices WHERE proposal=?", (id,))
            db.execute(
                "UPDATE tidy_proposals SET status='undone',decided_by=?,decided_at=? WHERE id=?", (actor, now, id)
            )
            # 撤回的裁决留在历史里。原来的两种说法再次并存时，召回应指向可继续处理的新单。
            if kind == "conflict":
                db.execute("UPDATE memory_v2 SET conflict_id=NULL WHERE conflict_id=?", (id,))
                restored = _memories(db, targets)
                if len(restored) == 2 and all(r["status"] == "active" for r in restored):
                    reopened = propose(
                        db,
                        kind,
                        p,
                        targets,
                        payload=p["payload"],
                        reason=p["reason"],
                        score=p["score"],
                        detector=p["detector"],
                    )
                    db.execute("UPDATE memory_v2 SET conflict_id=? WHERE id IN (?,?)", (reopened, *targets))
            _log(profile, actor, id, kind, action)
            return {"status": "undone"}
        if p["status"] != "open":
            raise ValueError("整理单已处理，请刷新。")
        rows = _memories(db, targets)
        if (
            kind != "event_merge"
            and action != "dismiss"
            and (len(rows) != len(targets) or any(r["status"] != "active" for r in rows))
        ):
            raise ValueError("候选条目已改变，请刷新。")
        if any(
            r["layer"] != p["layer"]
            or r["project"] != p["project"]
            or (p["layer"] != "team" and (r["person"] or "") != p["person"])
            for r in rows
        ):
            raise ValueError("条目已改变所属范围，请重新检查。")
        by_id = {r["id"]: r for r in rows}
        journal = {"before": _snapshot(db, targets), "action": action, "added": []}
        state = "applied"
        if action == "assign" and kind == "conflict":
            from .auth import AccessStore, current_access, policy_path

            owners = (current_access.get() or AccessStore.open(policy_path(os.environ))).projects(profile)
            if p["layer"] != "team" or not to or owners.get(p["project"], {}).get("owner") != to:
                raise ValueError("只能转给这个项目的负责人。")
            p["payload"]["assignedTo"] = to
            db.execute("UPDATE tidy_proposals SET payload=? WHERE id=?", (_json(p["payload"]), id))
            _log(profile, actor, id, kind, action)
            return {"status": "open", "assignedTo": to}
        if action in ("dismiss", "scope"):
            # 已划分适用期的两个说法仍可处于同一项目，不应在下一轮再次开单。
            if len(targets) == 2 and kind in ("near_duplicate", "conflict", "duplicate"):
                inserted = db.execute(
                    "INSERT OR IGNORE INTO tidy_dismissed_pairs VALUES (?,?,?)", (*sorted(targets), now)
                )
                journal["ignoredPair"] = bool(inserted.rowcount)
        if action == "dismiss":
            state = "dismissed"
        elif kind == "event_merge" and action == "apply":
            from .tidy_events import merge

            journal["event"] = merge(db, targets)
        elif kind in ("duplicate", "near_duplicate") and action == "apply":
            if len(rows) != 2 or not same_time(rows[0]["metadata"], rows[1]["metadata"]):
                raise ValueError("发生时间不同或候选已改变，请忽略旧建议并重新整理。")
            left, right = rows
            if (left["kind"] != right["kind"] or left["scope"] != right["scope"]
                    or (left["scope"] == "session" and left["session_id"] != right["session_id"])
                    or (kind == "duplicate" and left["content_key"] != right["content_key"])
                    or (kind == "near_duplicate" and not equivalent(left["content"], right["content"]))):
                raise ValueError("两条记忆的内容或范围已不适合合并，请忽略旧建议。")
            keep = (
                min(rows, key=lambda r: (r["created_at"], r["id"]))
                if kind == "duplicate"
                else max(rows, key=lambda r: (_rank(db, r), r["id"]))
            )
            merged = list(keep["metadata"].get("mergedFrom", []))
            for r in rows:
                if r["id"] != keep["id"]:
                    _move_evidence(db, r["id"], keep["id"])
                    _archive(db, r, now)
                    merged.append(r["id"])
            keep["metadata"]["mergedFrom"] = list(dict.fromkeys(merged))
            _store_row(db, keep, now)
        elif kind == "conflict" and action == "merge":
            if not isinstance(content, str) or not content.strip() or len(content) > 4000:
                raise ValueError("请提供 1 至 4000 字合并正文。")
            new_id = uuid.uuid4().hex
            r = rows[0]
            owner = "team" if r["layer"] == "team" else r["person"]
            meta = {
                "person": owner,
                "layer": r["layer"],
                "project": r["project"],
                "origin": "agent",
                "mergedFrom": targets,
            }
            db.execute(
                """INSERT INTO memory_v2(id,scope,profile,kind,content,status,person,layer,project,metadata,
                      content_key,terms,origin,created_at,updated_at,occurred_at)
                      VALUES (?,'profile',?,?,?,'active',?,?,?,?,?,?,'agent',?,?,?)""",
                (
                    new_id,
                    profile,
                    r["kind"],
                    content,
                    owner,
                    r["layer"],
                    r["project"],
                    _json(meta),
                    content_key(content),
                    index_terms(content, vocabulary(memory_database(profile), r["project"])),
                    now,
                    now,
                    now,
                ),
            )
            journal["added"].append(new_id)
            for r in rows:
                _move_evidence(db, r["id"], new_id)
                _archive(db, r, now)
        elif (kind == "conflict" and action == "pick") or (kind == "supersede" and action == "apply"):
            if winner not in by_id:
                raise ValueError("winner 必须是候选条目之一。")
            for r in rows:
                if r["id"] != winner:
                    if kind == "supersede":
                        kept = by_id[winner]
                        kept["metadata"].pop("supersedeCandidate", None)
                        kept["metadata"]["supersedes"] = r["id"]
                        _store_row(db, kept, now)
                    r["metadata"]["supersededBy"] = winner
                    _archive(db, r, now)
        elif kind == "conflict" and action == "scope":
            if not isinstance(scopes, dict):
                raise ValueError("请为两条记忆分别提供项目或时间范围。")
            for tag in ("a", "b"):
                r = by_id[p["payload"][tag]]
                scope = scopes.get(tag)
                if not isinstance(scope, dict) or not set(scope).intersection({"project", "between"}):
                    raise ValueError("请为 a 和 b 分别提供项目或时间范围。")
                proj = scope.get("project", r["project"])
                if (
                    not isinstance(proj, str)
                    or proj
                    and not PROJECT_RE.fullmatch(proj)
                    or project is not None
                    and proj != project
                    or projects is not None
                    and proj not in projects
                ):
                    raise ValueError("项目名或项目授权不正确。")
                r["metadata"]["project"] = proj
                if "between" in scope:
                    between = scope["between"]
                    if not isinstance(between, list) or len(between) != 2:
                        raise ValueError("between 请提供起止时间。")
                    start, end = map(event_time, between)
                    if not start or not end or start > end:
                        raise ValueError("请检查起止时间。")
                    r["metadata"].update(validFrom=start, validTo=end)
                _store_row(db, r, now, project=proj)
        elif kind == "fold" and action == "apply" or kind == "review" and action == "archive":
            for r in rows:
                _archive(db, r, now)
        elif kind == "review" and action in ("keep", "apply"):
            for r in rows:
                _store_row(db, r, now, review_state="", last_recalled_at=now)
        else:
            raise ValueError("当前建议不支持这项操作。")
        if kind == "conflict":
            db.execute("UPDATE memory_v2 SET conflict_id=NULL WHERE conflict_id=?", (id,))
            if action in ("merge", "pick"):
                for r in rows:
                    if r["id"] != winner:
                        recipients = {r["person"]} if r["layer"] == "member" else set()
                        if r["layer"] == "team":
                            if r["person"] not in ("team", "shared"):
                                recipients.add(r["person"])
                            for e in journal["before"].get(r["id"], {}).get("evidence", []):
                                if e["source_kind"] == "memory" and e["withdrawn_at"] is None:
                                    src = db.execute(
                                        "SELECT person FROM memory_v2 WHERE id=? AND layer='member'", (e["source_ref"],)
                                    ).fetchone()
                                    if src:
                                        recipients.add(src[0])
                        db.executemany(
                            "INSERT OR IGNORE INTO tidy_notices VALUES (?,?,?,?,?,0)",
                            [(id, who, r["id"], action, p["reason"]) for who in recipients if who],
                        )
        journal["after"] = _snapshot(db, targets + journal["added"])
        db.execute(
            "UPDATE tidy_proposals SET status=?,decision=?,decided_by=?,decided_at=? WHERE id=?",
            (state, _json(journal), actor, now, id),
        )
        _log(profile, actor, id, kind, action)
        return {"status": state, **({"id": journal["added"][0]} if journal["added"] else {})}


def _acquire(db: sqlite3.Connection, holder: str, now: float) -> bool:
    db.execute("INSERT OR IGNORE INTO schema_meta VALUES ('tidy_lease',?)", ('{"holder":"","expires_at":0}',))
    lease = _json({"holder": holder, "expires_at": now + 300})
    return bool(
        db.execute(
            """UPDATE schema_meta SET value=? WHERE key='tidy_lease' AND
            (json_extract(value,'$.expires_at')<=? OR json_extract(value,'$.holder')=?)""",
            (lease, now, holder),
        ).rowcount
    )


def _offer(db, kind, item, ids, reason, payload=None):
    if len(ids) == 2 and db.execute("SELECT 1 FROM tidy_dismissed_pairs WHERE a=? AND b=?", sorted(ids)).fetchone():
        return None
    ids = sorted(ids)
    previous = db.execute(
        """SELECT status,decided_at FROM tidy_proposals WHERE kind=? AND targets=?
                           ORDER BY created_at DESC LIMIT 1""",
        (kind, json.dumps(ids)),
    ).fetchone()
    if previous and (previous["status"] in ("open", "undone") or (previous["decided_at"] or 0) >= item["updated_at"]):
        return None
    return propose(db, kind, item, ids, payload=payload or {}, reason=reason, detector="tidy_rule")


def _near(db: sqlite3.Connection, first: sqlite3.Row, second: sqlite3.Row, high: float) -> bool:
    import numpy as np

    if first["content_key"] == second["content_key"]:
        return False
    vectors = db.execute(
        "SELECT model,dim,vec FROM memory_vec WHERE id IN (?,?)", (first["id"], second["id"])
    ).fetchall()
    if len(vectors) == 2 and vectors[0][:2] == vectors[1][:2]:
        a, b = (np.frombuffer(v["vec"], dtype=np.float32) for v in vectors)
        norm = float(np.linalg.norm(a) * np.linalg.norm(b))
        similar = norm > 0 and float(a @ b) / norm >= high
    else:
        a, b = (set(query_terms(r["content"])) for r in (first, second))
        similar = bool(a and b and len(a & b) / len(a | b) >= 0.9)
    return similar and same_time(json.loads(first["metadata"]), json.loads(second["metadata"])) and equivalent(
        first["content"], second["content"]
    )


def _candidates(db, row, quick, now, high):
    group = [row[k] for k in ("layer", "project", "kind", "scope")]
    same = """status='active' AND layer=? AND project=? AND kind=? AND scope=?"""
    if row["scope"] == "session":
        same += " AND session_id IS ?"
        group.append(row["session_id"])
    if row["layer"] != "team":
        same += " AND person IS ?"
        group.append(row["person"])
    found = []
    meta = json.loads(row["metadata"] or "{}")
    if row["content_key"]:
        exact = db.execute(
            f"""SELECT id FROM memory_v2 WHERE {same} AND content_key=?
                AND NULLIF(json_extract(metadata,'$.occurredAt'),'') IS ? ORDER BY created_at,id LIMIT 1""",
            [*group, row["content_key"], meta.get("occurredAt") or None],
        ).fetchone()
        if exact and exact[0] != row["id"]:
            id = _offer(db, "duplicate", row, [row["id"], exact[0]], "同一范围内正文完全重复")
            return [("duplicate", id)] if id else []
    if quick:
        return []
    # 较大的分组只以本月更新的条目作为比较起点。
    total = db.execute(f"SELECT count(*) FROM memory_v2 WHERE {same}", group).fetchone()[0]
    if total <= 500 or row["updated_at"] >= now - 30 * 86400:
        others = db.execute(
            f"SELECT * FROM memory_v2 WHERE {same} AND id!=? ORDER BY updated_at DESC", [*group, row["id"]]
        )
        for other in others:
            if _near(db, row, other, high):
                id = _offer(db, "near_duplicate", row, [row["id"], other["id"]], "同一范围内正文高度相似")
                if id:
                    found.append(("near_duplicate", id))
                    break
    if row["layer"] == "member" and row["kind"] == "summary" and row["origin"] == "import" and meta.get("sessionKey"):
        output = db.execute(
            """SELECT 1 FROM memory_v2 WHERE person IS ? AND project=? AND layer='member'
            AND status='active' AND kind IN ('experience','preference') AND json_extract(metadata,'$.sessionKey')=? LIMIT 1""",
            (row["person"], row["project"], meta["sessionKey"]),
        ).fetchone()
        if output:
            id = _offer(db, "fold", row, [row["id"]], "同会话已经沉淀出经验或偏好")
            if id:
                found.append(("fold", id))
    if row["layer"] == "member" and row["kind"] == "preference":
        other_id = meta.get("supersedeCandidate") or meta.get("candidateSupersedes")
        other = db.execute(f"SELECT id FROM memory_v2 WHERE id=? AND {same}", [str(other_id or ""), *group]).fetchone()
        if other and other[0] != row["id"]:
            id = _offer(db, "supersede", row, [row["id"], other[0]], "出现可供替换的偏好", {"winner": row["id"]})
            if id:
                found.append(("supersede", id))
    if row["layer"] == "team" and row["kind"] in ("decision", "workflow"):
        cutoff = now - 180 * 86400
        if (row["last_recalled_at"] or row["created_at"]) < cutoff and not db.execute(
            "SELECT 1 FROM memory_evidence WHERE memory_id=? AND withdrawn_at IS NULL AND created_at>=?",
            (row["id"], cutoff),
        ).fetchone():
            id = _offer(db, "review", row, [row["id"]], "180天内没有召回或新增证据")
            if id:
                db.execute("UPDATE memory_v2 SET review_state='needs_review' WHERE id=?", (row["id"],))
                found.append(("review", id))
    return found


class TidyService:
    def __init__(self, memory, store, settings, llm=None):
        self.memory = memory
        self.llm = llm
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._threads = set()
        self._scheduler = None

    def _launch(self, fn, args=()):
        with self._lock:
            if self._stop.is_set():
                return None

            def job():
                try:
                    fn(*args)
                finally:
                    with self._lock:
                        self._threads.discard(threading.current_thread())

            thread = threading.Thread(target=job, name="linkeemem-tidy", daemon=True)
            self._threads.add(thread)
            thread.start()
            return thread

    def start(self) -> None:
        from .fusion_flags import tidy_enabled

        with self._lock:
            if tidy_enabled() and self._scheduler is None:
                self._scheduler = self._launch(self._loop)

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            threads = list(self._threads)
        for thread in threads:
            if thread != threading.current_thread():
                thread.join(timeout=2)

    def _loop(self) -> None:
        from .paths import memory_root

        while not self._stop.is_set():
            for path in (memory_root() / "storage").glob("*/memory.db"):
                if self._stop.is_set():
                    break
                profile = path.parent.name
                try:
                    interval = library_setting(profile, "tidy.interval_hours", 6) * 3600
                    if (status(profile)["lastRunAt"] or 0) + interval <= time.time():
                        self.run(profile, http_mode=True)
                except (OSError, sqlite3.Error, ValueError):
                    continue
            self._stop.wait(60)

    def quick(self, profile: str) -> dict:
        from .fusion_flags import tidy_enabled

        return self.run(profile, quick=True) if tidy_enabled() else {"enabled": False}

    def request_run(self, profile: str) -> dict:
        worker = self._launch(self.run, (profile, False, True))
        return {"queued": worker is not None}

    def _renew(self, db: sqlite3.Connection, holder: str) -> bool:
        """旧线程恢复运行时不能再抢走后继进程已经持有或释放的租约。"""
        if self._stop.is_set():
            return False
        now = time.time()
        return bool(
            db.execute(
                """UPDATE schema_meta SET value=json_set(value,'$.expires_at',?)
            WHERE key='tidy_lease' AND json_extract(value,'$.holder')=?
            AND json_extract(value,'$.expires_at')>?""",
                (now + 300, holder, now),
            ).rowcount
        )

    def run(self, profile: str, quick: bool = False, http_mode: bool = False, now: float | None = None) -> dict:
        from .lifecycle import sweep
        from .proposals import _detect_write

        if self._stop.is_set():
            return {"skipped": "closed"}
        began = time.monotonic()
        now = time.time() if now is None else now
        deadline = began + 2 if quick else None
        holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        path = ensure_library(profile)
        with closing(sqlite3.connect(path, timeout=30)) as db, db:
            if not _acquire(db, holder, time.time()):
                return {"skipped": "lease"}
        counts = Counter()
        applied = 0
        last = None
        try:
            auto = library_setting(profile, "tidy.auto_member", True)
            fold = library_setting(profile, "tidy.auto_fold", False)
            high = library_setting(profile, "conflict.high", 0.92)
            model = (
                not quick and self.llm and self.llm.configured and library_setting(profile, "tidy.model_judge", False)
            )
            cursor_key = "tidy_cursor_quick" if quick else "tidy_cursor"
            with closing(_db(profile)) as db:
                cursor = db.execute("SELECT value FROM schema_meta WHERE key=?", (cursor_key,)).fetchone()
                rows = db.execute(
                    """SELECT rowid AS pos,* FROM memory_v2 WHERE status='active' AND rowid>?
                                   ORDER BY rowid LIMIT 2000""",
                    (int(cursor[0]) if cursor else 0,),
                ).fetchall()
                for i, row in enumerate(rows):
                    if self._stop.is_set() or deadline is not None and time.monotonic() >= deadline:
                        break
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        if not self._renew(db, holder):
                            return {"skipped": "lease"}
                        fresh = db.execute(
                            "SELECT * FROM memory_v2 WHERE id=? AND status='active'", (row["id"],)
                        ).fetchone()
                        found = _candidates(db, fresh, quick, now, high) if fresh else []
                    last = row["pos"]
                    if self._stop.is_set():
                        return {"skipped": "closed"}
                    for kind, pid in found:
                        counts[kind] += 1
                        if row["layer"] == "member" and (
                            kind == "duplicate" or kind == "near_duplicate" and auto or kind == "fold" and fold
                        ):
                            decide(profile, pid, "apply", actor="system")
                            applied += 1
                    if not quick and fresh and row["kind"] in ("decision", "fact", "workflow", "preference"):
                        matches = _detect_write(profile, row["id"], detector="tidy_rule")
                        counts["conflict"] += len(matches)
                        for conflict in matches if model else ():
                            with db:
                                p = _get(db, conflict["id"], None, None)
                                items = _memories(db, p["targets"])
                            if not self._judge(profile, db, p, items, holder):
                                return {"skipped": "lease"}
                with db:
                    if not self._renew(db, holder):
                        return {"skipped": "lease"}
                    cursor = 0 if rows and last == rows[-1]["pos"] and len(rows) < 2000 or not rows else last
                    if cursor is not None:
                        db.execute("INSERT OR REPLACE INTO schema_meta VALUES (?,?)", (cursor_key, str(cursor)))
            if not self._stop.is_set() and (deadline is None or time.monotonic() < deadline):
                counts.update(
                    {
                        k: v
                        for k, v in sweep(profile, now=now, http_mode=http_mode, deadline=deadline).items()
                        if type(v) is int
                    }
                )
            result = {
                "lastRunAt": now,
                "durationMs": round((time.monotonic() - began) * 1000),
                "counts": dict(counts),
                "autoApplied": applied,
            }
            with closing(sqlite3.connect(path, timeout=30)) as db, db:
                if not self._renew(db, holder):
                    return {"skipped": "lease"}
                db.execute("INSERT OR REPLACE INTO schema_meta VALUES ('tidy_last_run',?)", (_json(result),))
            return result
        finally:
            with closing(sqlite3.connect(path, timeout=30)) as db, db:
                db.execute(
                    """UPDATE schema_meta SET value='{"holder":"","expires_at":0}' WHERE key='tidy_lease'
                              AND json_extract(value,'$.holder')=?""",
                    (holder,),
                )

    def _judge(self, profile: str, db: sqlite3.Connection, p: dict, items: list, holder: str) -> bool:
        from .evolution.pipeline import extract_json
        from .evolution.llm import LlmError

        prompt = (
            '请比较两条记忆，返回 JSON {"relation":"contradict|complement|unrelated","reason":"简短理由"}。\n'
            + _json([item["content"] for item in items])
        )
        try:
            verdict = extract_json(self.llm.complete(prompt, max_tokens=200))
        except (LlmError, ValueError):
            verdict = {}
        with db:
            if not self._renew(db, holder):
                return False
        if verdict.get("relation") in ("complement", "unrelated") and not self._stop.is_set():
            decide(profile, p["id"], "dismiss", actor="tidy_model")
            with db:
                db.execute("UPDATE tidy_proposals SET detector='tidy_model' WHERE id=?", (p["id"],))
        return True
