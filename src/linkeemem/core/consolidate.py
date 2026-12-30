"""核心整理：重复、近似重复、值型冲突、待复核与共享审批。调用方包在一次写事务里。"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from . import entities, events
from .facts import equivalent, trigger
from .search_text import content_key, index_terms, query_terms

DEFAULTS: dict[str, Any] = {
    "tidy.auto_member": True, "tidy.auto_fold": False, "conflict.high": 0.92, "conflict.low": 0.6,
    "conflict.check_on_write": True, "share.require_approval": True,
}
_CONFLICT_KINDS = ("fact", "decision", "rule", "preference")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).isoformat()


def _epoch(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return 0.0
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _option(options: dict | None, key: str) -> Any:
    value = (options or {}).get(key, DEFAULTS.get(key))
    return DEFAULTS.get(key) if value is None else value


def _scope(p: dict, person: str | None, project: str | None, projects: list[str] | None) -> None:
    if person is not None and not (p["layer"] == "member" and p["person"] == person):
        raise ValueError("当前成员不能处理这张整理单。")
    if project is not None and (p["layer"] != "team" or p["project"] != project):
        raise ValueError("当前项目负责人不能处理这张整理单。")
    if projects is not None and p["project"] not in projects:
        raise PermissionError("该整理单不属于当前可见项目。")


def _get(db: sqlite3.Connection, id: str, person: str | None, project: str | None,
         projects: list[str] | None = None) -> dict:
    row = db.execute("SELECT * FROM tidy_proposals WHERE id=?", (id,)).fetchone()
    if not row:
        raise ValueError("整理单不存在，请刷新列表。")
    result = dict(row)
    _scope(result, person, project, projects)
    for key in ("targets", "payload", "decision"):
        if result[key]:
            result[key] = json.loads(result[key])
    return result


def propose(db: sqlite3.Connection, kind: str, source: dict, targets: list[str], *, payload: dict | None = None,
            reason: str, score: float | None = None, detector: str = "write", now: float | None = None) -> str:
    proposal = "tdy_" + uuid.uuid4().hex
    db.execute("""INSERT INTO tidy_proposals
        (id, kind, layer, person, project, targets, payload, reason, detector, score, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (proposal, kind, source["layer"], source["person"] or "", source["project"], _json(targets),
         _json(payload or {}), reason, detector, score, time.time() if now is None else now))
    return proposal


def _rows(db: sqlite3.Connection, ids: list[str]) -> list[dict]:
    rows = []
    for id in ids:
        row = db.execute("SELECT * FROM memories WHERE id=?", (id,)).fetchone()
        if row:
            item = dict(row)
            item["metadata"] = json.loads(item["metadata"] or "{}")
            rows.append(item)
    return rows


def _evidence(db: sqlite3.Connection, id: str) -> list[dict]:
    return [dict(r) for r in db.execute(
        "SELECT memory_id, segment_id, method, confidence, created_at, withdrawn_at FROM evidence WHERE memory_id=?",
        (id,))]


def _active_evidence_count(db: sqlite3.Connection, id: str) -> int:
    return db.execute(
        """SELECT count(*) FROM evidence e JOIN segments s ON s.id=e.segment_id
           WHERE e.memory_id=? AND e.withdrawn_at='' AND s.status='active'""", (id,)).fetchone()[0]


def _rank(db: sqlite3.Connection, item: dict) -> tuple:
    support = item["metadata"].get("support")
    return (
        2 if item["origin"] == "agent" else 1,
        support if type(support) is int else 0,
        _active_evidence_count(db, item["id"]),
        item["occurred_at"] or item["recorded_at"],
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


def list_proposals(
    db: sqlite3.Connection,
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
        query.append("EXISTS(SELECT 1 FROM memories WHERE id=json_extract(targets,'$[0]') AND public_kind=?)")
        args.append(memory_kind)
    where = " WHERE " + " AND ".join(query) if query else ""
    order = "created_at,id"
    if sort == "support":
        order = """COALESCE((SELECT max(json_extract(m.metadata,'$.support'))
                 FROM memories m WHERE m.id IN (json_extract(targets,'$[0]'),json_extract(targets,'$[1]'))
                 AND json_type(m.metadata,'$.support')='integer'),0) DESC,created_at,id"""
    size = max(1, min(1000, int(limit)))
    offset = max(0, int(cursor or 0))
    rows = db.execute(
        """SELECT id,kind,layer,person,project,targets,payload,reason,detector,score,
                       created_at,status,decided_by,decided_at,
                       (decision IS NOT NULL AND kind!='share' AND status IN ('applied','dismissed')) AS canUndo
                   FROM tidy_proposals""" + where + " ORDER BY " + order + " LIMIT ? OFFSET ?",
        [*args, size + 1, offset],
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["canUndo"] = bool(item["canUndo"])
        item["targets"] = json.loads(item["targets"])
        item["payload"] = json.loads(item["payload"])
        items.append(item)
    return {"items": items[:size], **({"cursor": str(offset + size)} if len(items) > size else {})}


def _visible_evidence(db: sqlite3.Connection, memory_id: str) -> list[dict]:
    rows = db.execute(
        """SELECT e.memory_id, e.segment_id, e.method, e.confidence, e.created_at, e.withdrawn_at,
                  s.text, src.person, src.layer
           FROM evidence e JOIN segments s ON s.id=e.segment_id JOIN sources src ON src.id=s.source_id
           WHERE e.memory_id=? AND e.withdrawn_at='' AND s.status='active' ORDER BY e.rowid""",
        (memory_id,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["text"] = item.pop("text")
        result.append(item)
    return result


def detail(db: sqlite3.Connection, id: str, *, person: str | None = None, project: str | None = None,
           required_kind: str = "", projects: list[str] | None = None) -> dict:
    result = _get(db, id, person, project, projects)
    if required_kind and result["kind"] != required_kind:
        raise ValueError("请选择正确类型的整理单。")
    if result["kind"] == "fold":
        return _fold_detail(db, result)
    rows = _rows(db, result["targets"])
    details = []
    for row in rows:
        if (
            row["layer"] != result["layer"]
            or (row["layer"] == "member" and (row["person"] or "") != result["person"])
            or (projects is not None and row["project"] not in projects)
            or (project is not None and row["project"] != project)
        ):
            raise PermissionError("条目的所属范围已变化，请重新核对。")
        data = {k: row[k] for k in ("id", "text", "person", "layer", "project", "occurred_at", "origin",
                                    "kind", "public_kind", "status")}
        data["content"] = row["text"]
        data["support"] = _rank(db, row)[1]
        data.update(occurredAt=row["occurred_at"], recallCount=int(row.get("recall_count") or 0),
                    lastRecalledAt=row.get("last_recalled_at") or "")
        data["evidence"] = _visible_evidence(db, row["id"])
        details.append(data)
    result.pop("decision", None)
    result["items"] = details
    result["suggestion"] = _suggest(db, rows)
    result["payload"]["suggestion"] = result["suggestion"]
    return result


def _fold_detail(db: sqlite3.Connection, result: dict) -> dict:
    target = result["targets"][0] if result["targets"] else ""
    row = db.execute(
        """SELECT s.id,s.text,s.kind,s.occurred_at,s.created_at,s.status,src.person,src.layer,src.project,
                  src.session_key
           FROM segments s JOIN sources src ON src.id=s.source_id WHERE s.id=?""", (target,)).fetchone()
    details = []
    if row:
        if (row["layer"] != result["layer"]
                or (row["layer"] == "member" and (row["person"] or "") != result["person"])
                or (result.get("project") is not None and row["project"] != result["project"])):
            raise PermissionError("条目的所属范围已变化，请重新核对。")
        details.append({
            "id": row["id"], "text": row["text"], "content": row["text"], "kind": "record",
            "public_kind": "record", "person": row["person"], "layer": row["layer"], "project": row["project"],
            "occurred_at": row["occurred_at"], "occurredAt": row["occurred_at"], "origin": "import",
            "status": row["status"], "support": 0, "recallCount": 0, "lastRecalledAt": "", "evidence": [],
            "sessionKey": row["session_key"], "segmentKind": row["kind"],
        })
    result.pop("decision", None)
    result["items"] = details
    result["suggestion"] = {}
    result["payload"]["suggestion"] = {}
    return result


def stats(db: sqlite3.Connection, *, person: str | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    where = " AND layer='member' AND person=?" if person is not None else ""
    args = [person] if person is not None else []
    groups = [
        dict(r) for r in db.execute(
            """SELECT project,layer,status,count(*) AS count,
               sum(CASE WHEN created_at<? AND status='open' THEN 1 ELSE 0 END) AS overdue
               FROM tidy_proposals WHERE kind='conflict'""" + where + " GROUP BY project,layer,status",
            [now - 7 * 86400, *args],
        )
    ]
    kinds = [dict(r) for r in db.execute(
        "SELECT kind,status,count(*) AS count FROM tidy_proposals WHERE 1=1" + where + " GROUP BY kind,status",
        args)]
    for r in groups:
        r["open"] = r["count"] if r["status"] == "open" else 0
    return {"groups": groups, "counts": kinds, "open": sum(r["count"] for r in groups if r["status"] == "open"),
            "overdue": sum(r["overdue"] for r in groups)}


def status(db: sqlite3.Connection, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    row = db.execute("SELECT value FROM schema_meta WHERE key='tidy_last_run'").fetchone()
    lease = db.execute("SELECT value FROM schema_meta WHERE key='tidy_lease'").fetchone()
    return {
        **(json.loads(row[0]) if row else {"lastRunAt": None, "durationMs": 0, "counts": {}, "autoApplied": 0}),
        "running": bool(lease and json.loads(lease[0])["expires_at"] > now),
    }


def notices(db: sqlite3.Connection, person: str) -> list[dict]:
    result = [dict(r) for r in db.execute(
        "SELECT 'conflict_resolved' AS type, memory, result, reason FROM tidy_notices WHERE person=? AND shown=0",
        (person,))]
    if result:
        db.execute("UPDATE tidy_notices SET shown=1 WHERE person=?", (person,))
        for r in result:
            db.execute(
                "UPDATE memories SET metadata=json_set(metadata,'$.noticeShown',json('true')) WHERE id=? AND person=?",
                (r["memory"], person))
    return result


def _snapshot(db: sqlite3.Connection, ids: list[str]) -> dict:
    saved = {}
    for id in ids:
        row = db.execute("SELECT * FROM memories WHERE id=?", (id,)).fetchone()
        if row:
            saved[id] = {"row": dict(row), "evidence": _evidence(db, id)}
    return saved


def _restore(db: sqlite3.Connection, snapshot: dict) -> None:
    for id, item in snapshot.items():
        if not db.execute("SELECT 1 FROM memories WHERE id=?", (id,)).fetchone():
            raise ValueError("条目已经彻底清除，无法恢复。")
        fields = item["row"]
        cols = ",".join(k + "=?" for k in fields if k != "id")
        db.execute("UPDATE memories SET " + cols + " WHERE id=?",
                   [*[v for k, v in fields.items() if k != "id"], id])
        db.execute("DELETE FROM evidence WHERE memory_id=?", (id,))
        for e in item["evidence"]:
            db.execute(
                """INSERT INTO evidence(memory_id, segment_id, method, confidence, created_at, withdrawn_at)
                   VALUES (:memory_id, :segment_id, :method, :confidence, :created_at, :withdrawn_at)""", e)


def _matches_snapshot(current: dict, expected: dict) -> bool:
    if current.keys() != expected.keys():
        return False
    for id, state in current.items():
        actual, wanted = dict(state["row"]), dict(expected[id]["row"])
        for row in (actual, wanted):
            meta = json.loads(row["metadata"] or "{}")
            meta.pop("noticeShown", None)
            row["metadata"] = meta
        if actual != wanted or state["evidence"] != expected[id]["evidence"]:
            return False
    return True


def _archive(db: sqlite3.Connection, item: dict, now: float, reason: str = "tidy") -> None:
    stamp = _iso(now)
    meta = json.dumps({**item["metadata"], "archivedBy": reason}, ensure_ascii=False)
    db.execute("""UPDATE memories SET status='archived', archived_at=?, archived_by=?, conflict_group='',
                  metadata=?, updated_at=? WHERE id=? AND status='active'""",
               (stamp, reason, meta, stamp, item["id"]))


def _move_evidence(db: sqlite3.Connection, source: str, target: str) -> None:
    db.execute(
        """INSERT INTO evidence(memory_id, segment_id, method, confidence, created_at, withdrawn_at)
           SELECT ?, segment_id, method, confidence, created_at, withdrawn_at FROM evidence WHERE memory_id=?
           ON CONFLICT(memory_id, segment_id) DO UPDATE SET
             method=excluded.method, confidence=excluded.confidence, created_at=excluded.created_at,
             withdrawn_at=excluded.withdrawn_at
           WHERE excluded.withdrawn_at='' AND evidence.withdrawn_at<>''""", (target, source))
    db.execute("DELETE FROM evidence WHERE memory_id=?", (source,))


def _between(value: Any) -> tuple[str, str]:
    from .ingest import seconds
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("between 请提供起止时间。")
    start, end = (_iso(seconds(v)) for v in value)
    if start > end:
        raise ValueError("请检查起止时间。")
    return start, end


def decide(
    db: sqlite3.Connection,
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
    now: float | None = None,
) -> dict:
    now = time.time() if now is None else now
    stamp = _iso(now)
    p = _get(db, id, person, project, projects)
    kind, targets = p["kind"], p["targets"]
    if required_kind and kind != required_kind:
        raise ValueError("请选择正确类型的整理单。")
    if kind == "share":
        raise ValueError("请使用共享审批。")
    if kind == "fold" and action == "undo":
        return _undo_fold(db, id, p, actor, now)
    if action == "undo":
        journal = p.get("decision") or {}
        if p["status"] not in ("applied", "dismissed") or "before" not in journal:
            raise ValueError("这张单当前不能撤回。")
        current = _snapshot(db, journal["after"])
        if not _matches_snapshot(current, journal["after"]):
            raise ValueError("裁决后的条目已发生其他修改，请重新核对。")
        for added in journal.get("added", []):
            db.execute("DELETE FROM memories WHERE id=?", (added,))
        _restore(db, journal["before"])
        if journal.get("ignoredPair"):
            db.execute("DELETE FROM tidy_dismissed_pairs WHERE a=? AND b=?", sorted(targets))
        db.execute("DELETE FROM tidy_notices WHERE proposal=?", (id,))
        db.execute("UPDATE tidy_proposals SET status='undone', decided_by=?, decided_at=? WHERE id=?",
                   (actor, now, id))
        if kind == "conflict":
            db.execute("UPDATE memories SET conflict_group='' WHERE conflict_group=?", (id,))
            restored = _rows(db, targets)
            if len(restored) == 2 and all(r["status"] == "active" for r in restored):
                reopened = propose(db, kind, p, targets, payload=p["payload"], reason=p["reason"],
                                   score=p["score"], detector=p["detector"], now=now)
                db.execute("UPDATE memories SET conflict_group=? WHERE id IN (?, ?)", (reopened, *targets))
        return {"status": "undone"}
    if p["status"] != "open":
        raise ValueError("整理单已处理，请刷新。")
    if kind == "fold":
        return _decide_fold(db, id, p, action, actor, now)
    rows = _rows(db, targets)
    if action != "dismiss" and (len(rows) != len(targets) or any(r["status"] != "active" for r in rows)):
        raise ValueError("候选条目已改变，请刷新。")
    if any(
        r["layer"] != p["layer"] or r["project"] != p["project"]
        or (p["layer"] != "team" and (r["person"] or "") != p["person"])
        for r in rows
    ):
        raise ValueError("条目已改变所属范围，请重新检查。")
    by_id = {r["id"]: r for r in rows}
    journal: dict[str, Any] = {"before": _snapshot(db, targets), "action": action, "added": []}
    state = "applied"
    if action == "assign" and kind == "conflict":
        if p["layer"] != "team" or not isinstance(to, str) or not to.strip():
            raise ValueError("只能转给这个项目的负责人。")
        p["payload"]["assignedTo"] = to
        db.execute("UPDATE tidy_proposals SET payload=? WHERE id=?", (_json(p["payload"]), id))
        return {"status": "open", "assignedTo": to}
    if action in ("dismiss", "scope"):
        if len(targets) == 2 and kind in ("near_duplicate", "conflict", "duplicate"):
            inserted = db.execute("INSERT OR IGNORE INTO tidy_dismissed_pairs VALUES (?, ?, ?)",
                                  (*sorted(targets), now))
            journal["ignoredPair"] = bool(inserted.rowcount)
    if action == "dismiss":
        state = "dismissed"
    elif kind in ("duplicate", "near_duplicate") and action == "apply":
        if len(rows) != 2:
            raise ValueError("候选已改变，请忽略旧建议并重新整理。")
        left, right = rows
        if left["occurred_at"] != right["occurred_at"]:
            raise ValueError("发生时间不同或候选已改变，请忽略旧建议并重新整理。")
        if (left["kind"] != right["kind"] or left["scope"] != right["scope"]
                or (left["scope"] == "session" and left["session_id"] != right["session_id"])
                or (kind == "duplicate" and left["content_key"] != right["content_key"])
                or (kind == "near_duplicate" and not equivalent(left["text"], right["text"]))):
            raise ValueError("两条记忆的内容或范围已不适合合并，请忽略旧建议。")
        keep = (min(rows, key=lambda r: (r["recorded_at"], r["id"])) if kind == "duplicate"
                else max(rows, key=lambda r: (_rank(db, r), r["id"])))
        merged = list(keep["metadata"].get("mergedFrom", []))
        for r in rows:
            if r["id"] != keep["id"]:
                _move_evidence(db, r["id"], keep["id"])
                _archive(db, r, now)
                merged.append(r["id"])
        keep["metadata"]["mergedFrom"] = list(dict.fromkeys(merged))
        db.execute("UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
                   (json.dumps(keep["metadata"], ensure_ascii=False), stamp, keep["id"]))
    elif kind == "conflict" and action == "merge":
        if not isinstance(content, str) or not content.strip() or len(content) > 4000:
            raise ValueError("请提供 1 至 4000 字合并正文。")
        new_id = uuid.uuid4().hex
        r = rows[0]
        meta = {"person": r["person"], "layer": r["layer"], "project": r["project"], "origin": "agent",
                "mergedFrom": targets, "source_tier": "direct"}
        if not any(e["withdrawn_at"] == "" for row in rows for e in journal["before"][row["id"]]["evidence"]):
            meta["no_evidence"] = True
        text = content.strip()
        terms = index_terms(text, entities.words(db, r["project"]))
        db.execute(
            """INSERT INTO memories(id, text, kind, public_kind, subject, scope, session_id, person, layer,
                  project, occurred_at, valid_from, recorded_at, origin, source_tier, metadata, updated_at,
                  content_key, terms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'agent', 'direct', ?, ?, ?, ?)""",
            (new_id, text, r["kind"], r["public_kind"], r["subject"], r["scope"], r["session_id"], r["person"],
             r["layer"], r["project"], r["occurred_at"], r["occurred_at"], stamp,
             json.dumps(meta, ensure_ascii=False), stamp, content_key(text) or new_id, terms))
        journal["added"].append(new_id)
        for r in rows:
            _move_evidence(db, r["id"], new_id)
            _archive(db, r, now)
    elif kind == "conflict" and action == "pick":
        if winner not in by_id:
            raise ValueError("winner 必须是候选条目之一。")
        for r in rows:
            if r["id"] != winner:
                r["metadata"]["supersededBy"] = winner
                _archive(db, r, now)
    elif kind == "supersede" and action == "apply":
        if winner not in by_id:
            raise ValueError("winner 必须是候选条目之一。")
        kept = by_id[winner]
        kept["metadata"].pop("supersedeCandidate", None)
        for r in rows:
            if r["id"] != winner:
                kept["metadata"]["supersedes"] = r["id"]
                r["metadata"]["supersededBy"] = winner
                _archive(db, r, now)
        db.execute("UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
                   (json.dumps(kept["metadata"], ensure_ascii=False), stamp, kept["id"]))
    elif kind == "conflict" and action == "scope":
        if not isinstance(scopes, dict):
            raise ValueError("请为两条记忆分别提供项目或时间范围。")
        for tag in ("a", "b"):
            r = by_id[p["payload"][tag]]
            scope = scopes.get(tag)
            if not isinstance(scope, dict) or not set(scope).intersection({"project", "between"}):
                raise ValueError("请为 a 和 b 分别提供项目或时间范围。")
            proj = scope.get("project", r["project"])
            if not isinstance(proj, str) or (project is not None and proj != project) or (
                    projects is not None and proj not in projects):
                raise ValueError("项目名或项目授权不正确。")
            valid_from, valid_to = r["valid_from"], r["valid_to"]
            if "between" in scope:
                start, end = _between(scope["between"])
                valid_from, valid_to = start, end
                r["metadata"].update(validFrom=start, validTo=end)
            db.execute("""UPDATE memories SET project=?, valid_from=?, valid_to=?, metadata=?, updated_at=?
                          WHERE id=?""",
                       (proj, valid_from, valid_to, json.dumps(r["metadata"], ensure_ascii=False), stamp, r["id"]))
    elif kind == "review" and action == "archive":
        for r in rows:
            _archive(db, r, now)
    elif kind == "review" and action in ("keep", "apply"):
        for r in rows:
            r["metadata"].pop("review_state", None)
            r["metadata"]["last_confirmed_at"] = stamp
            db.execute("UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
                       (json.dumps(r["metadata"], ensure_ascii=False), stamp, r["id"]))
    else:
        raise ValueError("当前建议不支持这项操作。")
    if kind == "conflict":
        db.execute("UPDATE memories SET conflict_group='' WHERE conflict_group=?", (id,))
        if action in ("merge", "pick"):
            for r in rows:
                if r["id"] == winner:
                    continue
                recipients = {r["person"]} if r["layer"] == "member" and r["person"] else set()
                db.executemany("INSERT OR IGNORE INTO tidy_notices VALUES (?, ?, ?, ?, ?, 0)",
                               [(id, who, r["id"], action, p["reason"]) for who in recipients if who])
    journal["after"] = _snapshot(db, targets + journal["added"])
    db.execute("UPDATE tidy_proposals SET status=?, decision=?, decided_by=?, decided_at=? WHERE id=?",
               (state, _json(journal), actor, now, id))
    return {"status": state, **({"id": journal["added"][0]} if journal["added"] else {})}


def _segment_state(db: sqlite3.Connection, segment_id: str) -> dict:
    row = db.execute("SELECT id,status,archived_at,archived_by FROM segments WHERE id=?", (segment_id,)).fetchone()
    return {"row": dict(row)} if row else {}


def _decide_fold(db: sqlite3.Connection, id: str, p: dict, action: str, actor: str, now: float) -> dict:
    """折叠原话片段：归档后不再单独参与召回，撤回时恢复片段并按有效片段重放本人的事件。"""
    from .lifecycle import archive_segment

    targets = p["targets"]
    if len(targets) != 1:
        raise ValueError("候选已改变，请忽略旧建议并重新整理。")
    segment_id = targets[0]
    row = db.execute(
        """SELECT s.id,s.status,src.person,src.layer,src.project,src.session_key
           FROM segments s JOIN sources src ON src.id=s.source_id WHERE s.id=?""", (segment_id,)).fetchone()
    if not row:
        raise ValueError("候选条目已改变，请刷新。")
    if (row["layer"] != p["layer"] or row["project"] != p["project"]
            or (p["layer"] != "team" and row["person"] != p["person"])):
        raise ValueError("条目已改变所属范围，请重新检查。")
    before = _segment_state(db, segment_id)
    if action != "dismiss" and row["status"] != "active":
        raise ValueError("候选条目已改变，请刷新。")
    state = "applied"
    if action == "apply":
        archive_segment(db, segment_id, "tidy", now)
    elif action != "dismiss":
        raise ValueError("当前建议不支持这项操作。")
    else:
        state = "dismissed"
    journal = {"before": before, "after": _segment_state(db, segment_id), "action": action, "person": row["person"]}
    db.execute("UPDATE tidy_proposals SET status=?, decision=?, decided_by=?, decided_at=? WHERE id=?",
               (state, _json(journal), actor, now, id))
    return {"status": state}


def _undo_fold(db: sqlite3.Connection, id: str, p: dict, actor: str, now: float) -> dict:
    journal = p.get("decision") or {}
    if p["status"] not in ("applied", "dismissed") or "before" not in journal:
        raise ValueError("这张单当前不能撤回。")
    target = p["targets"][0] if p["targets"] else ""
    if _segment_state(db, target) != journal["after"]:
        raise ValueError("裁决后的条目已发生其他修改，请重新核对。")
    row = journal["before"]["row"]
    db.execute("UPDATE segments SET status=?, archived_at=?, archived_by=? WHERE id=?",
               (row["status"], row["archived_at"], row["archived_by"], row["id"]))
    events.replay(db, person=journal.get("person") or None, now=_iso(now))
    db.execute("UPDATE tidy_proposals SET status='undone', decided_by=?, decided_at=? WHERE id=?",
               (actor, now, id))
    return {"status": "undone"}


def _fold_candidates(db: sqlite3.Connection, now: float, limit: int = 500) -> list[tuple[str, str]]:
    """个人层原话片段：同会话已经沉淀出偏好或流程记忆，且没有被有效记忆引用。"""
    if "tidy_proposals" not in {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}:
        return []
    rows = db.execute(
        """SELECT s.id AS id, s.created_at AS created_at, src.person AS person, src.layer AS layer,
                  src.project AS project
           FROM segments s JOIN sources src ON src.id=s.source_id
           WHERE s.status='active' AND s.archived_at='' AND src.layer='member' AND src.person<>''
             AND src.session_key<>'' AND coalesce(json_extract(s.meta,'$.checkpoint'),0)<>1
             AND NOT EXISTS (SELECT 1 FROM evidence e WHERE e.segment_id=s.id AND e.withdrawn_at='')
             AND EXISTS (
                 SELECT 1 FROM memories m WHERE m.status='active' AND m.archived_at=''
                   AND m.layer='member' AND m.person=src.person AND m.project=src.project
                   AND m.session_id=src.session_key
                   AND (m.kind IN ('preference','procedure') OR m.public_kind IN ('preference','experience','skill')))
           ORDER BY s.rowid LIMIT ?""", (limit,)).fetchall()
    found: list[tuple[str, str]] = []
    for raw in rows:
        item = {"layer": raw["layer"], "person": raw["person"], "project": raw["project"],
                "updated_at": raw["created_at"]}
        pid = _offer(db, "fold", item, [raw["id"]], "同会话已经沉淀出经验或偏好", now=now)
        if pid:
            found.append(("fold", pid))
    return found


def _offer(db: sqlite3.Connection, kind: str, item: dict, ids: list[str], reason: str,
           payload: dict | None = None, now: float | None = None) -> str | None:
    if len(ids) == 2 and db.execute("SELECT 1 FROM tidy_dismissed_pairs WHERE a=? AND b=?", sorted(ids)).fetchone():
        return None
    ids = sorted(ids)
    previous = db.execute(
        """SELECT status, decided_at FROM tidy_proposals WHERE kind=? AND targets=?
           ORDER BY created_at DESC LIMIT 1""", (kind, _json(ids))).fetchone()
    if previous and (previous["status"] in ("open", "undone")
                     or (previous["decided_at"] or 0) >= _epoch(item["updated_at"])):
        return None
    return propose(db, kind, item, ids, payload=payload or {}, reason=reason, detector="tidy_rule", now=now)


def similarity(db: sqlite3.Connection, first: dict, second: dict) -> tuple[float | None, bool]:
    """返回相似度和是否使用向量。两条都有同模型向量时用余弦，否则用双字词集合的 Jaccard。"""
    vectors = db.execute("SELECT id, model, dim, vec FROM memory_vec WHERE id IN (?, ?)",
                         (first["id"], second["id"])).fetchall()
    if len(vectors) == 2 and vectors[0]["model"] == vectors[1]["model"] and vectors[0]["dim"] == vectors[1]["dim"]:
        import numpy as np
        a, b = (np.frombuffer(v["vec"], dtype=np.float32) for v in vectors)
        norm = float(np.linalg.norm(a) * np.linalg.norm(b))
        if norm > 0:
            return float(a @ b) / norm, True
    a, b = set(query_terms(first["text"])), set(query_terms(second["text"]))
    if not a or not b:
        return 0.0, False
    return len(a & b) / len(a | b), False


def _near(db: sqlite3.Connection, first: dict, second: dict, high: float) -> bool:
    if first["content_key"] == second["content_key"]:
        return False
    score, _ = similarity(db, first, second)
    similar = (score or 0.0) >= high if score is not None else False
    return similar and first["occurred_at"] == second["occurred_at"] and equivalent(first["text"], second["text"])


def _candidates(db: sqlite3.Connection, row: dict, quick: bool, now: float, high: float) -> list[tuple[str, str]]:
    group = [row[k] for k in ("layer", "project", "kind", "scope")]
    same = "status='active' AND layer=? AND project=? AND kind=? AND scope=?"
    if row["scope"] == "session":
        same += " AND session_id=?"
        group.append(row["session_id"])
    if row["layer"] != "team":
        same += " AND person=?"
        group.append(row["person"])
    found: list[tuple[str, str]] = []
    if row["content_key"]:
        exact = db.execute(
            f"""SELECT id FROM memories WHERE {same} AND content_key=? AND occurred_at=? AND id<>?
                ORDER BY recorded_at, id LIMIT 1""",
            [*group, row["content_key"], row["occurred_at"], row["id"]]).fetchone()
        if exact:
            pid = _offer(db, "duplicate", row, [row["id"], exact[0]], "同一范围内正文完全重复", now=now)
            if pid:
                return [("duplicate", pid)]
    if quick:
        return []
    total = db.execute(f"SELECT count(*) FROM memories WHERE {same}", group).fetchone()[0]
    if total <= 500 or _epoch(row["updated_at"]) >= now - 30 * 86400:
        others = db.execute(f"SELECT * FROM memories WHERE {same} AND id<>? ORDER BY updated_at DESC",
                            [*group, row["id"]]).fetchall()
        for other in others:
            candidate = dict(other)
            if _near(db, row, candidate, high):
                pid = _offer(db, "near_duplicate", row, [row["id"], candidate["id"]], "同一范围内正文高度相似",
                             now=now)
                if pid:
                    found.append(("near_duplicate", pid))
                    break
    meta = row["metadata"] if isinstance(row["metadata"], dict) else json.loads(row["metadata"] or "{}")
    if row["layer"] == "member":
        other_id = meta.get("supersedeCandidate") or meta.get("candidateSupersedes")
        if other_id:
            other = db.execute(f"SELECT id FROM memories WHERE id=? AND {same}",
                               [str(other_id), *group]).fetchone()
            if other and other[0] != row["id"]:
                pid = _offer(db, "supersede", row, [row["id"], other[0]], "出现可供替换的偏好",
                             {"winner": row["id"]}, now=now)
                if pid:
                    found.append(("supersede", pid))
    if row["layer"] == "team" and row["kind"] in ("rule", "decision"):
        cutoff = now - 180 * 86400
        last = _epoch(row.get("last_recalled_at")) or _epoch(row["recorded_at"])
        if last < cutoff and not db.execute(
            "SELECT 1 FROM evidence WHERE memory_id=? AND withdrawn_at='' AND created_at>=?",
            (row["id"], _iso(cutoff)),
        ).fetchone():
            pid = _offer(db, "review", row, [row["id"]], "180天内没有召回或新增证据", now=now)
            if pid:
                db.execute("UPDATE memories SET metadata=json_set(metadata,'$.review_state','needs_review') WHERE id=?",
                           (row["id"],))
                found.append(("review", pid))
    return found


def detect_write(db: sqlite3.Connection, memory_id: str, *, options: dict | None = None,
                 detector: str = "write", now: float | None = None) -> list[dict]:
    """写入或整理时探测值型冲突。返回新开的冲突单。"""
    now = time.time() if now is None else now
    if detector == "write" and not _option(options, "conflict.check_on_write"):
        return []
    row = db.execute("SELECT * FROM memories WHERE id=? AND status='active'", (memory_id,)).fetchone()
    if not row or row["kind"] not in _CONFLICT_KINDS:
        return []
    row = dict(row)
    row["metadata"] = json.loads(row["metadata"] or "{}")
    where = "id<>? AND status='active' AND kind=? AND project=? AND layer=?"
    bind: list[Any] = [memory_id, row["kind"], row["project"], row["layer"]]
    if row["layer"] != "team":
        where += " AND person=?"
        bind.append(row["person"])
    others = [dict(r) for r in db.execute(f"SELECT * FROM memories WHERE {where} ORDER BY recorded_at DESC", bind)]
    has_vector = db.execute("SELECT 1 FROM memory_vec WHERE id=?", (memory_id,)).fetchone() is not None
    low = float(_option(options, "conflict.low")) if has_vector else 0.35
    opened = []
    scored = []
    for other in others:
        if other["content_key"] == row["content_key"]:
            continue
        other["metadata"] = json.loads(other["metadata"] or "{}")
        score, _ = similarity(db, row, other)
        scored.append((score or 0.0, other))
    scored.sort(key=lambda item: item[0], reverse=True)
    for score, other in scored[:5]:
        # 不同时间说的矛盾同样要开单裁决：被取代的旧记录已不是 active，不会重复开单。
        if score < low:
            continue
        found = trigger(row["text"], other["text"])
        if not found:
            continue
        pair = sorted((memory_id, other["id"]))
        if db.execute("SELECT 1 FROM tidy_dismissed_pairs WHERE a=? AND b=?", pair).fetchone():
            continue
        if db.execute("SELECT 1 FROM tidy_proposals WHERE kind='conflict' AND targets=? AND status='open'",
                      (_json(pair),)).fetchone():
            continue
        candidates = _rows(db, pair)
        if len(candidates) != 2 or any(c["status"] != "active" for c in candidates):
            continue
        name, values = found
        reason = "两条记忆的肯定和否定说法不同" if name == "negation" else "相同字段的取值不同"
        p = propose(db, "conflict", row, pair, reason=reason, score=score, detector=detector, now=now,
                    payload={"a": memory_id, "b": other["id"], "trigger": name, "values": values,
                             "suggestion": _suggest(db, candidates)})
        db.execute("UPDATE memories SET conflict_group=? WHERE id IN (?, ?)", (p, *pair))
        opened.append({"id": p, "with": other["id"], "reason": reason})
    return opened


def run(db: sqlite3.Connection, *, now: float | None = None, quick: bool = False, options: dict | None = None,
        limit: int = 2000, deadline: float | None = None, should_stop=None, finish: bool = True) -> dict:
    """扫描 active 记忆：开整理单，并按设置自动合并个人层的重复。返回计数和游标。

    limit 是一批的行数，游标随本事务提交；finish=False 时不做最后的 fold 候选扫描，
    调用方在整轮扫完后（游标回到 0）另起一个短事务调用 fold_pass。
    """
    now = time.time() if now is None else now
    auto = bool(_option(options, "tidy.auto_member"))
    high = float(_option(options, "conflict.high"))
    cursor_key = "tidy_cursor_quick" if quick else "tidy_cursor"
    cursor = db.execute("SELECT value FROM schema_meta WHERE key=?", (cursor_key,)).fetchone()
    rows = db.execute("SELECT rowid AS pos, * FROM memories WHERE status='active' AND rowid>? ORDER BY rowid LIMIT ?",
                      (int(cursor[0]) if cursor else 0, limit)).fetchall()
    counts: dict[str, int] = {}
    applied = 0
    last = None
    for raw in rows:
        if should_stop is not None and should_stop():
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        fresh_row = db.execute("SELECT * FROM memories WHERE id=? AND status='active'", (raw["id"],)).fetchone()
        if fresh_row:
            fresh = dict(fresh_row)
            fresh["metadata"] = json.loads(fresh["metadata"] or "{}")
            found = _candidates(db, fresh, quick, now, high)
            for kind, pid in found:
                counts[kind] = counts.get(kind, 0) + 1
                if fresh["layer"] == "member" and (kind == "duplicate" or kind == "near_duplicate" and auto):
                    decide(db, pid, "apply", actor="system", now=now)
                    applied += 1
            if not quick and fresh["kind"] in _CONFLICT_KINDS:
                opened = detect_write(db, fresh["id"], options=options, detector="tidy_rule", now=now)
                if opened:
                    counts["conflict"] = counts.get("conflict", 0) + len(opened)
        last = raw["pos"]
    done = not rows or last != rows[-1]["pos"] or len(rows) < limit
    cursor = 0 if done else last
    db.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)", (cursor_key, str(cursor)))
    if finish and not quick:
        folds = fold_pass(db, now=now, options=options)
        counts.update(folds["counts"])
        applied += folds["autoApplied"]
    return {"counts": counts, "autoApplied": applied, "cursor": cursor, "done": done}


def fold_pass(db: sqlite3.Connection, *, now: float | None = None, options: dict | None = None) -> dict:
    """折叠原话候选：同一个个人层会话已经沉淀出经验或偏好、未被引用的原话片段。"""
    now = time.time() if now is None else now
    auto = bool(_option(options, "tidy.auto_fold"))
    counts: dict[str, int] = {}
    applied = 0
    for kind, pid in _fold_candidates(db, now):
        counts[kind] = counts.get(kind, 0) + 1
        if auto:
            decide(db, pid, "apply", actor="system", now=now)
            applied += 1
    return {"counts": counts, "autoApplied": applied}


def share(db: sqlite3.Connection, person: str, item_id: str, note: str = "", *, options: dict | None = None,
          now: float | None = None) -> dict:
    now = time.time() if now is None else now
    stamp = _iso(now)
    row = db.execute("""SELECT * FROM memories WHERE id=? AND person=? AND layer='member'
                        AND status='active' AND kind<>'procedure'""", (item_id, person)).fetchone()
    if not row:
        raise ValueError("请选择本人可见的个人层条目。经验请走经验审批。")
    row = dict(row)
    row["metadata"] = json.loads(row["metadata"] or "{}")
    published = db.execute("""SELECT id FROM memories WHERE layer='team' AND status='active'
            AND json_extract(metadata,'$.source')='share' AND json_extract(metadata,'$.sharedFrom')=?""",
                           (item_id,)).fetchone()
    if published:
        return {"status": "shared", "teamId": published[0]}
    pending = db.execute("""SELECT id FROM tidy_proposals WHERE kind='share' AND status='open'
                            AND json_extract(targets,'$[0]')=?""", (item_id,)).fetchone()
    if pending:
        return {"status": "pending", "proposal": pending[0]}
    if _option(options, "share.require_approval"):
        proposal = propose(db, "share", row, [item_id], payload={}, reason=note[:2000], detector="share", now=now)
        _mark_share(db, row, "pending", stamp)
        return {"status": "pending", "proposal": proposal}
    team_id = _publish(db, row, stamp)
    _mark_share(db, row, "approved", stamp)
    return {"status": "shared", "teamId": team_id, "conflicts": detect_write(db, team_id, options=options, now=now)}


def _mark_share(db: sqlite3.Connection, row: dict, status: str, stamp: str) -> None:
    meta = dict(row["metadata"])
    meta.update(shared=True, shareStatus=status)
    meta.pop("selfReportedApproval", None)
    db.execute("UPDATE memories SET metadata=?, updated_at=? WHERE id=?",
               (json.dumps(meta, ensure_ascii=False), stamp, row["id"]))


def _publish(db: sqlite3.Connection, row: dict, stamp: str) -> str:
    team_id = uuid.uuid4().hex
    meta = {"layer": "team", "person": "team", "origin": "agent", "project": row["project"], "source": "share",
            "sharedFrom": row["id"], "source_tier": "direct"}
    cited = db.execute(
        """SELECT s.* FROM evidence e JOIN segments s ON s.id=e.segment_id
           WHERE e.memory_id=? AND e.withdrawn_at='' AND s.status='active'
             AND (s.expires_at='' OR julianday(s.expires_at)>julianday(?)) ORDER BY e.rowid""",
        (row["id"], stamp)).fetchall()
    if not cited:
        meta["no_evidence"] = True
    db.execute(
        """INSERT INTO memories(id, text, kind, public_kind, subject, scope, session_id, person, layer, project,
              occurred_at, valid_from, recorded_at, origin, source_tier, metadata, updated_at, content_key, terms)
           VALUES (?, ?, ?, ?, ?, 'profile', '', 'team', 'team', ?, ?, ?, ?, 'agent', 'direct', ?, ?, ?, ?)""",
        (team_id, row["text"], row["kind"], row["public_kind"], row["subject"], row["project"],
         row["occurred_at"], row["valid_from"], stamp, json.dumps(meta, ensure_ascii=False), stamp,
         row["content_key"], row["terms"]))
    db.execute("""INSERT INTO memory_vec(id, model, dim, vec, updated_at)
                  SELECT ?, model, dim, vec, ? FROM memory_vec WHERE id=?""", (team_id, time.time(), row["id"]))
    if cited:
        # 团队记忆只能引用同层同项目的片段。共享时把被引用的原文复制成团队来源下的片段。
        source_id = "src_" + uuid.uuid4().hex
        db.execute(
            """INSERT INTO sources(id, kind, person, layer, project, title, occurred_at, created_at, meta)
               VALUES (?, 'share', 'team', 'team', ?, ?, ?, ?, ?)""",
            (source_id, row["project"], "共享自 " + (row["person"] or ""), stamp, stamp,
             json.dumps({"sharedFrom": row["id"]}, ensure_ascii=False)))
        for seq, segment in enumerate(cited):
            seg_id = "seg_" + uuid.uuid4().hex
            db.execute(
                """INSERT INTO segments(id, source_id, seq, kind, text, locator, occurred_at, created_at,
                      content_key, terms, status, expires_at, meta, external_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, '')""",
                (seg_id, source_id, seq, segment["kind"], segment["text"], segment["locator"],
                 segment["occurred_at"], stamp, segment["content_key"], segment["terms"],
                 segment["expires_at"], segment["meta"]))
            db.execute(
                "INSERT INTO evidence(memory_id, segment_id, method, confidence, created_at) VALUES (?, ?, 'share', 1.0, ?)",
                (team_id, seg_id, stamp))
    return team_id


def shares(db: sqlite3.Connection, status: str = "open") -> list[dict]:
    rows = db.execute(
        """SELECT p.id, p.reason, p.status, p.person, p.project, p.created_at, m.id AS memoryId,
                  m.text AS content, m.public_kind AS kind
           FROM tidy_proposals p LEFT JOIN memories m ON m.id=json_extract(p.targets,'$[0]')
           WHERE p.kind='share' AND p.status=? ORDER BY p.created_at DESC""", (status,)).fetchall()
    return [dict(r) for r in rows]


def decide_share(db: sqlite3.Connection, proposal: str, approve: bool, actor: str = "admin", *,
                 options: dict | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    stamp = _iso(now)
    p = db.execute("SELECT * FROM tidy_proposals WHERE id=? AND kind='share'", (proposal,)).fetchone()
    if not p:
        raise ValueError("未找到共享申请，请刷新共享列表。")
    if p["status"] != "open":
        return json.loads(p["decision"])
    item_id = json.loads(p["targets"])[0]
    row = db.execute("SELECT * FROM memories WHERE id=? AND status='active' AND person=? AND layer='member'",
                     (item_id, p["person"])).fetchone()
    if approve and not row:
        raise ValueError("原条目已不可用，请驳回申请。")
    row = dict(row) if row else None
    if row:
        row["metadata"] = json.loads(row["metadata"] or "{}")
    result = {"status": "shared", "teamId": _publish(db, row, stamp)} if approve else {"status": "rejected"}
    if row:
        _mark_share(db, row, "approved" if approve else "rejected", stamp)
    db.execute("UPDATE tidy_proposals SET status=?, decision=?, decided_by=?, decided_at=? WHERE id=?",
               ("applied" if approve else "dismissed", _json(result), actor, now, proposal))
    if approve:
        result["conflicts"] = detect_write(db, result["teamId"], options=options, now=now)
    return result
