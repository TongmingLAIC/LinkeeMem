"""共享审批和规则识别的冲突共用整理单。"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone

from .admin_data import memory_database
from .engine.capabilities.memory.providers.migrations import ensure_library
from .evidence import insert_evidence
from .fact_comparison import same_time, trigger
from .settings_store import library_setting


def migrate_proposals(conn: sqlite3.Connection) -> None:
    if "conflict_id" not in {row[1] for row in conn.execute("PRAGMA table_info(memory_v2)")}:
        conn.execute("ALTER TABLE memory_v2 ADD COLUMN conflict_id TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS tidy_proposals (
        id TEXT PRIMARY KEY,kind TEXT NOT NULL,layer TEXT NOT NULL,person TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL DEFAULT '',targets TEXT NOT NULL,payload TEXT NOT NULL DEFAULT '{}',
        reason TEXT NOT NULL DEFAULT '',detector TEXT NOT NULL,score REAL,created_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',decided_by TEXT,decided_at REAL,decision TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tdy_open ON tidy_proposals(status,kind,layer,project,created_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS tidy_dismissed_pairs (
        a TEXT NOT NULL,b TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(a,b))""")


def propose(conn, kind, source, targets, *, payload, reason, score=None, detector="write"):
    proposal = "tdy_" + uuid.uuid4().hex
    conn.execute("""INSERT INTO tidy_proposals
        (id,kind,layer,person,project,targets,payload,reason,detector,score,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (proposal, kind, source["layer"], source["person"] or "", source["project"], json.dumps(targets),
         json.dumps(payload, ensure_ascii=False), reason, detector, score, time.time()))
    return proposal


def _publish(conn, profile, row, extra=None):
    team_id = uuid.uuid4().hex
    meta = {"layer": "team", "person": "team", "origin": "agent", "project": row["project"], "source": "share"}
    if extra:
        meta.update(extra)
    now = time.time()
    conn.execute("""INSERT INTO memory_v2
        (id,scope,profile,kind,status,content,metadata,created_at,updated_at,person,layer,
         content_key,terms,occurred_at,origin,project)
        VALUES (?,'profile',?,?,'active',?,?,?,?,'team','team',?,?,?,'agent',?)""",
        (team_id, profile, row["kind"], row["content"], json.dumps(meta), now, now,
         row["content_key"], row["terms"], row["occurred_at"], row["project"]))
    conn.execute("""INSERT INTO memory_vec(id,model,dim,vec,updated_at)
                    SELECT ?,model,dim,vec,? FROM memory_vec WHERE id=?""", (team_id, now, row["id"]))
    insert_evidence(conn, team_id, [{"source_kind": "memory", "source_ref": row["id"], "method": "agent"}], now)
    return team_id


def _mark_share(conn, row, status):
    meta = json.loads(row["metadata"] or "{}")
    meta.update(shared=True, shareStatus=status)
    meta.pop("selfReportedApproval", None)
    conn.execute("UPDATE memory_v2 SET metadata=?,updated_at=? WHERE id=?",
                 (json.dumps(meta, ensure_ascii=False), time.time(), row["id"]))


def share(profile: str, person: str, item_id: str, note: str = "") -> dict:
    from .memory_port import (
        _DENY, _provisional_audience, _provisional_expiry, _recall_visibility, _team_publish_policy, _visible_memory,
    )
    visibility = _recall_visibility()
    policy = _team_publish_policy(profile)
    if policy == "off":
        raise ValueError("当前库设置 team.publish=off，成员不能共享到团队层")
    # share.require_approval=true 或团队策略为 review 时进入管理端待审；默认直接发布为待验证团队记忆。
    approval = library_setting(profile, "share.require_approval", False) is True or policy == "review"
    with closing(sqlite3.connect(ensure_library(profile), timeout=30)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT * FROM memory_v2 WHERE id=? AND person=? AND layer='member'
                              AND status='active' AND kind!='experience'""", (item_id, person)).fetchone()
        if not row or visibility is _DENY or not _visible_memory(dict(row), visibility):
            raise ValueError("请选择本人可见的个人层条目。经验请走经验审批。")
        published = conn.execute("""SELECT m.id FROM memory_evidence e JOIN memory_v2 m ON m.id=e.memory_id
                WHERE e.source_kind='memory' AND e.source_ref=? AND m.layer='team' AND m.status='active'
                AND json_extract(m.metadata,'$.source')='share'""", (item_id,)).fetchone()
        if published:
            return {"status": "shared", "teamId": published[0]}
        pending = conn.execute("""SELECT id FROM tidy_proposals WHERE kind='share' AND status='open'
                                  AND json_extract(targets,'$[0]')=?""", (item_id,)).fetchone()
        if pending:
            return {"status": "pending", "proposal": pending[0]}
        if approval:
            proposal = propose(conn, "share", row, [item_id], payload={}, reason=note[:2000])
            _mark_share(conn, row, "pending")
            return {"status": "pending", "proposal": proposal}
        extra = {
            "people": [person], "support": 1, "sources": [item_id], "sourceIds": [item_id],
            "reviewStatus": "provisional", "submittedBy": person, "provisional": True,
        }
        audience = _provisional_audience(profile, person)
        if audience:
            extra["audience"] = audience
        expiry = _provisional_expiry(profile)
        if expiry:
            extra["validTo"] = expiry
        team_id = _publish(conn, profile, row, extra)
        _mark_share(conn, row, "approved")
    result = {"status": "shared", "teamId": team_id, "reviewStatus": "provisional",
              "conflicts": detect_write(profile, team_id)}
    if expiry := extra.get("validTo"):
        result["validTo"] = expiry
    return result


def shares(profile: str, status: str = "open") -> list[dict]:
    with closing(sqlite3.connect(ensure_library(profile))) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""SELECT p.id,p.reason,p.status,p.person,p.project,p.created_at,m.id AS memoryId,
                               m.content,m.kind FROM tidy_proposals p LEFT JOIN memory_v2 m
                               ON m.id=json_extract(p.targets,'$[0]') WHERE p.kind='share' AND p.status=?
                               ORDER BY p.created_at DESC""", (status,))
        return [dict(r) for r in rows]


def decide_share(profile: str, proposal: str, approve: bool, actor: str = "admin") -> dict:
    with closing(sqlite3.connect(ensure_library(profile), timeout=30)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        p = conn.execute("SELECT * FROM tidy_proposals WHERE id=? AND kind='share'", (proposal,)).fetchone()
        if not p:
            raise ValueError("未找到共享申请，请刷新共享列表。")
        if p["status"] != "open":
            return json.loads(p["decision"])
        row = conn.execute("SELECT * FROM memory_v2 WHERE id=? AND status='active' AND person=? AND layer='member'",
                           (json.loads(p["targets"])[0], p["person"])).fetchone()
        if approve and not row:
            raise ValueError("原条目已不可用，请驳回申请。")
        if approve:
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            extra = {
                "people": [p["person"]], "support": 1,
                "sources": [json.loads(p["targets"])[0]], "sourceIds": [json.loads(p["targets"])[0]],
                "reviewStatus": "approved", "approvedBy": actor, "approvedAt": now_iso,
            }
            result = {"status": "shared", "teamId": _publish(conn, profile, row, extra)}
        else:
            result = {"status": "rejected"}
        if row:
            _mark_share(conn, row, "approved" if approve else "rejected")
        conn.execute("UPDATE tidy_proposals SET status=?,decision=?,decided_by=?,decided_at=? WHERE id=?",
                     ("applied" if approve else "dismissed", json.dumps(result), actor, time.time(), proposal))
    if approve:
        result["conflicts"] = detect_write(profile, result["teamId"])
    return result




def detect_write(profile: str, memory_id: str) -> list[dict]:
    """记忆已提交。探测暂时不可用时留给后台下一轮补查。"""
    try:
        return _detect_write(profile, memory_id)
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logging.getLogger(__name__).warning("conflict_check_deferred: %s", type(exc).__name__)
        return []


def _detect_write(profile: str, memory_id: str, *, detector: str = "write") -> list[dict]:
    from .engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
    import numpy as np
    path = memory_database(profile)
    if not path.is_file() or detector == "write" and not library_setting(profile, "conflict.check_on_write", True):
        return []
    store = SQLiteMemoryStore(db_path=path)
    if store.read_only:
        return []
    with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM memory_v2 WHERE id=? AND status='active'", (memory_id,)).fetchone()
        if not row or row["kind"] not in {"fact", "decision", "workflow", "preference"}:
            return []
        where = "m.id!=? AND m.status='active' AND m.kind=? AND m.project=? AND m.layer=?"
        bind = [memory_id, row["kind"], row["project"], row["layer"]]
        if row["layer"] != "team":
            where += " AND m.person IS ?"
            bind.append(row["person"])
        vector = conn.execute("SELECT model,vec FROM memory_vec WHERE id=?", (memory_id,)).fetchone()
        if vector:
            store._model = vector[0]
            ranked = store._nearest(where, bind, np.frombuffer(vector[1], dtype=np.float32).tolist(), 5)
            low = library_setting(profile, "conflict.low", 0.6)
        else:
            ranked = store._by_keywords(where, bind, row["content"], 5)
            low = 0.35
        opened = []
        metadata = json.loads(row["metadata"] or "{}")
        for score, other in ranked[:5]:
            # 同一条规则只改金额时相似度可能接近 1，不能按近似重复处理。
            if score < low or not same_time(metadata, other.metadata):
                continue
            found = trigger(row["content"], other.content)
            if not found:
                continue
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            pair = sorted((memory_id, other.id))
            if conn.execute("SELECT 1 FROM tidy_dismissed_pairs WHERE a=? AND b=?", pair).fetchone():
                continue
            if conn.execute("""SELECT 1 FROM tidy_proposals WHERE kind='conflict' AND targets=? AND status='open'""",
                            (json.dumps(pair),)).fetchone():
                continue
            from .tidy import _memories, _suggest
            candidates = _memories(conn, pair)
            if len(candidates) != 2 or any(
                c["status"] != "active" or c["layer"] != row["layer"] or c["project"] != row["project"]
                or c["kind"] != row["kind"] or (row["layer"] != "team" and c["person"] != row["person"])
                for c in candidates
            ):
                continue
            current = {c["id"]: c for c in candidates}
            if (current[memory_id]["content"] != row["content"] or current[other.id]["content"] != other.content
                    or not same_time(current[memory_id]["metadata"], current[other.id]["metadata"])):
                continue
            name, values = found
            reason = "两条记忆的肯定和否定说法不同" if name == "negation" else "相同字段的取值不同"
            p = propose(conn, "conflict", row, pair, reason=reason, score=score, detector=detector,
                        payload={"a": memory_id, "b": other.id, "trigger": name, "values": values,
                                 "suggestion": _suggest(conn, candidates)})
            conn.execute("UPDATE memory_v2 SET conflict_id=? WHERE id IN (?,?)", (p, *pair))
            opened.append({"id": p, "with": other.id, "reason": reason})
        return opened
