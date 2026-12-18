"""原始记录的写入、检索与归档。每一批使用一个库事务。"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable

from linkeemem import anchors
from linkeemem.auth import _profile_name
from linkeemem.engine.capabilities.embedding.factory import build_memory_embedding
from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.engine.capabilities.memory.search_text import index_terms
from linkeemem.engine.config import Settings
from linkeemem.memory_port import run_on_own_loop
from linkeemem.paths import memory_root
from linkeemem.redact import clean_data, redact
from linkeemem.settings_store import RETENTION, library_setting
from linkeemem.terms import vocabulary

# 必填、至少包含一个、拼接顺序。
_FIELDS = {
    "screen": (("app",), ("title", "text", "ocr"), ("app", "title", "text", "ocr")),
    "gallery": ((), ("caption", "ocr", "location"), ("caption", "ocr", "location")),
    "sms": (("sender", "text"), (), ("sender", "text")),
    "push": (("app",), ("title", "text"), ("app", "title", "text")),
    "calendar": (("title", "start"), (), ("title", "start", "end", "location", "participants")),
    "clipboard": (("text",), (), ("text",)),
    "position": ((), ("place", "address"), ("place", "address")),
    "chat": (("app", "text"), (), ("app", "peer", "text")),
    "recording": (("transcript",), (), ("transcript",)),
    "note": ((), ("title", "text"), ("title", "text")),
    "conversation": (("role", "content"), (), ("content",)),
    "trajectory": (("role", "content"), (), ("content",)),
}


class _RecordStore(SQLiteMemoryStore):
    # 投影为排序器使用的 MemoryItem，source_type 保存在 metadata。
    _table = "records"
    _fts_table = "records_fts"
    _vec_table = "records_vec"
    _columns = (
        "m.id, 'profile', NULL, m.session_key, 'fact', m.status, m.text, "
        "json_object('sourceType',m.source_type,'person',m.person,'project',m.project,'layer',m.layer,"
        "'deviceId',m.device_id,'deviceType',m.device_type,'agent',m.agent), "
        "NULL, m.created_at, m.created_at, m.archived_at, m.occurred_at, 0, NULL"
    )


def _store(profile: str, *, embedding: bool = False) -> _RecordStore:
    if not _profile_name(profile):
        raise ValueError("请提供有效的 workspace 库名")
    path = memory_root() / "storage" / profile / "memory.db"
    provider = build_memory_embedding(Settings(_env_file=None).embedding) if embedding else None
    return _RecordStore(db_path=path, embedding=provider)


def _seconds(raw: Any) -> float:
    if isinstance(raw, str):
        try:
            value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    if not isinstance(raw, bool):
        try:
            value = float(raw)
            if math.isfinite(value):
                seconds = value / 1000
                datetime.fromtimestamp(seconds, timezone.utc)
                return seconds
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    raise ValueError("请提供 ISO 时间或毫秒时间戳")


def interval(between: Any) -> list[float] | None:
    if between is None:
        return None
    if not isinstance(between, (list, tuple)) or len(between) != 2:
        raise ValueError("between 需要 [起, 止] 两个时间")
    start, end = map(_seconds, between)
    if start > end:
        raise ValueError("between 的起始时间要早于或等于结束时间")
    return [start, end]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _field(data: dict, key: str) -> str:
    value = data.get(key)
    if key in {"participants", "items"} and isinstance(value, list):
        return " ".join(x.strip() for x in value if isinstance(x, str))
    if key in {"start", "end"} and type(value) in {float, int}:
        return str(value)
    return value.strip() if isinstance(value, str) else ""


def _prepare(raw: Any, checkpoint: bool, words: tuple) -> tuple[dict, list[str]]:
    if not isinstance(raw, dict) or not isinstance(raw.get("data"), dict):
        raise ValueError("请提供记录对象及 data 对象")
    kind = raw.get("type")
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("请提供 type")
    notes = []
    if kind not in _FIELDS and kind != "custom":
        kind = "custom"
        notes.append("未知 type 已按 custom 写入")
    at = _seconds(raw.get("timestamp"))
    data, count = clean_data(raw["data"], position=kind == "position")
    data.pop("_redacted", None)
    if kind == "custom":
        required, one, order = (), (), tuple(k for k, v in data.items() if isinstance(v, str))
    elif checkpoint and kind == "conversation" and data.get("checkpoint") is True:
        required, one, order = ("note",), (), ("note", "items")
    else:
        if data.get("checkpoint") is True:
            raise ValueError("交接点请使用 session_checkpoint")
        required, one, order = _FIELDS[kind]
    for key in required:
        if not _field(data, key):
            raise ValueError(f"请补充 data.{key}")
    if one and not any(_field(data, key) for key in one):
        raise ValueError("请至少提供一项：" + "、".join(one))
    text = " ".join(v for key in order if (v := _field(data, key)))
    if kind == "sms":
        text = _field(data, "sender") + "：" + _field(data, "text")
    elif kind == "chat" and _field(data, "peer"):
        text = _field(data, "app") + " " + _field(data, "peer") + "：" + _field(data, "text")
    if not text:
        raise ValueError("请提供非空字符串字段")
    text, extra = redact(text)
    given, n = clean_data(raw.get("anchors"))
    count += extra + n
    if count:
        data["_redacted"] = count
    if len(text) > 6000:
        text = text[:6000]
        notes.append("检索正文已截至 6000 字")
    external = raw.get("id")
    if external is not None and not isinstance(external, str):
        raise ValueError("id 需要字符串")
    extracted = [a for a in anchors.extract(text, given) if "<" not in a["value"]]
    return {
        "id": "rec_" + uuid.uuid4().hex, "external_id": (external or "").strip() or None,
        "source_type": kind, "occurred_at": at, "text": text, "data": _json(data),
        "anchors": _json(extracted), "content_key": hashlib.sha256((kind + text).encode()).hexdigest(),
        "terms": index_terms(text, words),
    }, notes


_INSERT = """INSERT INTO records (id,external_id,source_type,occurred_at,created_at,person,layer,project,
    device_id,device_type,agent,session_key,text,data,anchors,content_key,terms,expires_at)
    VALUES (:id,:external_id,:source_type,:occurred_at,:created_at,:person,:layer,:project,
    :device_id,:device_type,:agent,:session_key,:text,:data,:anchors,:content_key,:terms,:expires_at)"""


def _duplicate(db: sqlite3.Connection, row: dict, raw_turn: bool) -> tuple | None:
    where = "person=:person AND source_type=:source_type AND "
    if raw_turn:
        found = db.execute("SELECT id FROM records WHERE " + where
                           + "session_key=:session_key AND content_key=:content_key AND project=:project "
                           "AND json_extract(data,'$.role')='user'", row).fetchone()
        if found:
            return found
    if row["external_id"]:
        where += "external_id=:external_id"
    else:
        where += "external_id IS NULL AND content_key=:content_key AND occurred_at=:occurred_at"
    return db.execute("SELECT id FROM records WHERE " + where, row).fetchone()


def ingest(profile: str, rows: list, *, person: str, session_key: str = "", project: str = "",
           device: dict | None = None, layer: str = "member", agent: str = "",
           replace_checkpoint: bool = False, raw_turn: bool = False,
           on_trajectory: Callable[[list[dict]], None] | None = None) -> dict:
    if not isinstance(rows, list):
        raise ValueError("请用 records 数组提交记录")
    if not person or layer not in {"member", "team"}:
        raise ValueError("请提供记录所有者及有效的 layer")
    store = _store(profile, embedding=True)
    try:
        return _ingest(store, profile, rows, person, session_key, project, device or {}, layer, agent,
                       replace_checkpoint, raw_turn, on_trajectory)
    finally:
        if store._embedding is not None:
            run_on_own_loop(store.aclose())


def _ingest(store, profile, rows, person, session_key, project, device, layer, agent,
            replace_checkpoint, raw_turn, on_trajectory):
    if store.read_only:
        raise ValueError(store.read_only)
    words = vocabulary(store._path, project)
    prepared, rejected = [], []
    notes = ["超过上限，只处理前 500 条"] if len(rows) > 500 else []
    now = time.time()
    days = {k: library_setting(profile, k, fallback) for k, fallback in RETENTION.items()}
    for index, raw in enumerate(rows[:500]):
        try:
            row, warnings = _prepare(raw, replace_checkpoint, words)
            source = row["source_type"]
            policy = source if source in {"conversation", "trajectory"} else "system"
            key = f"retention.{policy}_days"
            keep = days[key] if type(days[key]) is int and days[key] >= 0 else RETENTION[key]
            row.update(created_at=now, person=person, layer=layer, project=project,
                       agent=agent, session_key=session_key, device_id=device.get("id"),
                       device_type=device.get("type"), expires_at=now + keep * 86400 if keep else None)
            prepared.append(row)
            notes.extend(warnings)
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            rejected.append({"index": index, "reason": str(exc)})
    from .events import attach

    ids, saved, trajectory = [], [], []
    replaced = None
    with closing(store._conn()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for row in prepared:
            found = _duplicate(db, row, raw_turn)
            if found:
                ids.append(found[0])
            else:
                if replace_checkpoint:
                    prev = db.execute("""SELECT id FROM records WHERE person=:person AND layer=:layer
                        AND project=:project AND session_key=:session_key AND source_type='conversation'
                        AND status='active' AND json_extract(data,'$.checkpoint')=1""", row).fetchall()
                    if prev:
                        replaced = prev[-1][0]
                        db.executemany("UPDATE records SET status='archived',archived_at=? WHERE id=?",
                                       [(now, rid) for rid, in prev])
                db.execute(_INSERT, row)
                attach(db, row)
                ids.append(row["id"])
                saved.append((row["id"], row["text"]))
            if on_trajectory and row["source_type"] == "trajectory":
                # 重试也交给队列按哈希去重，涵盖已落库但上次入队失败的情况。
                original = db.execute("SELECT data FROM records WHERE id=? AND project=? AND layer=? AND session_key=?",
                                      (ids[-1], project, layer, session_key)).fetchone()
                if original:
                    data = json.loads(original[0])
                    trajectory.append({"role": data["role"], "content": data["content"]})
        event_ids = []
        if ids:
            marks = ",".join("?" for _ in ids)
            event_ids = [r[0] for r in db.execute(f"""SELECT DISTINCT em.event_id FROM event_members em
                JOIN records r ON r.id=em.record_id WHERE em.record_id IN ({marks}) AND r.project=? AND r.layer=?
                ORDER BY em.event_id""", [*ids, project, layer])]
    if event_ids:
        from .event_cards import queue
        queue(profile, event_ids)
    if trajectory:
        on_trajectory(trajectory)
    if saved and store._embedding is not None and not run_on_own_loop(store._add_vectors(saved)):
        notes.append("向量未写入，记录可按关键词检索")
    return {"written": len(saved), "duplicates": len(ids) - len(saved), "rejected": rejected,
            "ids": ids, "events": event_ids, "note": "；".join(dict.fromkeys(notes)), **({"replaced": replaced} if replaced else {})}


def _filters(*, visibility=None, person="", layer="", project=None, device_id="", device_type="",
             source_type=None, between=None, active=True):
    visibility = visibility or {}
    clauses = ["m.status='active'" if active else "1"]
    bind: list[Any] = []
    for col, value in (("person", person), ("layer", layer), ("device_id", device_id), ("device_type", device_type)):
        if value:
            clauses.append("m." + col + "=?")
            bind.append(value)
    if project is not None:
        clauses.append("m.project=?")
        bind.append(project)
    if source_type is not None:
        types = [source_type] if isinstance(source_type, str) else source_type
        if not isinstance(types, (tuple, list)) or not all(isinstance(s, str) for s in types):
            raise ValueError("source_type 需要字符串或字符串数组")
        clauses.append("m.source_type IN (" + ",".join("?" for _ in types) + ")")
        bind.extend(types)
    if (bounds := interval(between)) is not None:
        clauses.append("m.occurred_at BETWEEN ? AND ?")
        bind.extend(bounds)
    SQLiteMemoryStore._visibility_filters(clauses, bind, projects=visibility.get("projects"),
        member_scopes=visibility.get("member_scopes"), member_persons=visibility.get("member_persons"),
        include_team=visibility.get("include_team", False), kind_column="source_type")
    return " AND ".join(clauses), bind


def search(profile: str, query: str, *, top_k: int = 20, **filters) -> dict:
    store = _store(profile, embedding=True)
    try:
        where, params = _filters(**filters)
        ranked = run_on_own_loop(store._rank(where, params, query, top_k + 1))
        results = [{"type": "record", "surface": "record", "id": item.id, "content": item.content, "text": item.content,
                    "score": score, "matchSource": item.match_source, "occurredAt": datetime.fromtimestamp(float(item.occurred_at), timezone.utc).isoformat(),
                    **item.metadata} for score, item in ranked[:top_k]]
        return {"results": results, "hasMore": len(ranked) > top_k, "note": ""}
    finally:
        run_on_own_loop(store.aclose())


def merge_results(memories: list[dict], records: list[dict], top_k: int) -> list[dict]:
    # 两个列表的 id 互斥，RRF 对同名次打平。平分时保留记忆优先。
    candidates = [(rank, lane, row) for lane, hits in enumerate((memories, records[:top_k // 2]))
                  for rank, row in enumerate(hits)]
    return [row for _, _, row in sorted(candidates, key=lambda hit: hit[:2])[:top_k]]


def list_page(profile: str, *, cursor: str = "", limit: int = 50, **filters) -> dict:
    store = _store(profile)
    where, params = _filters(active=False, **filters)
    size = max(1, min(200, int(limit)))
    if cursor:
        where += " AND m.rowid < ?"
        params.append(int(cursor))
    with closing(store._conn()) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(f"""SELECT m.rowid,m.id,m.source_type AS sourceType,m.occurred_at AS occurredAt,
            m.person,m.layer,m.project,m.text,m.status,m.session_key AS sessionKey FROM records m
            WHERE {where} ORDER BY m.rowid DESC LIMIT ?""", [*params, size + 1]).fetchall()
    records = [dict(row) for row in rows[:size]]
    for row in records:
        row.pop("rowid")
    return {"records": records, "cursor": str(rows[size-1]["rowid"]) if len(rows) > size else None}


def archive(profile: str, *, ids: list[str] | None = None, source_type: str = "", before=None) -> dict:
    if ids is None and (not source_type or before is None):
        raise ValueError("请提供 ids，或同时提供 source_type 和 before")
    store = _store(profile)
    if store.read_only:
        raise ValueError(store.read_only)
    with closing(store._conn()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if ids is not None:
            if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
                raise ValueError("ids 需要记录编号数组")
            n = db.executemany("UPDATE records SET status='archived',archived_at=? WHERE status='active' AND id=?",
                               [(time.time(), i) for i in ids]).rowcount
        else:
            n = db.execute("""UPDATE records SET status='archived',archived_at=?
                WHERE status='active' AND source_type=? AND occurred_at<?""", (time.time(), source_type, _seconds(before))).rowcount
    return {"archived": n}
