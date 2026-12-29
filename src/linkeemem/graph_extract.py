"""资料片段的图谱关系抽取：后台任务、引文校验、带证据写入。

模型调用在写事务之外；校验不过的关系一律丢弃。写入走 docs.upsert_triples，
每条边挂 evidence 指向原片段：片段被替换或撤回时由 settle_withdrawals 自动结算。
按库设置 graph.extract 开启，默认关闭。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Any

from .evidence import quote_locator
from .paths import memory_root
from .settings_store import library_setting

_NUMBER = re.compile(r"(?<![a-zA-Z0-9])[a-zA-Z0-9_-]*\d[a-zA-Z0-9_.-]*")
_SENTENCE = re.compile(r"[。！？!?；;\n\r]")


def _tasks():
    from .admin_data import evolution_database

    path = evolution_database()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS dream_tasks (
        id TEXT PRIMARY KEY,kind TEXT NOT NULL,ref TEXT NOT NULL UNIQUE,status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL)""")
    return conn


def _core_path(profile: str):
    from .auth import _profile_name

    if not _profile_name(profile):
        return None
    return memory_root() / "storage" / profile / "core.db"


def enabled(profile: str) -> bool:
    return bool(library_setting(profile, "graph.extract", False))


def _unseen(rows, prefix: str, existing: set[str], limit: int) -> list[str]:
    """从候选行里取前 limit 个还没有任务的编号，避免旧的候选被新任务永久挡住。"""
    out: list[str] = []
    for (row_id,) in rows:
        ref = f"{prefix}{row_id}"
        if ref in existing:
            continue
        out.append(ref)
        if len(out) >= limit:
            break
    return out


def queue(profile: str, segment_ids: list[str] | None = None, limit: int = 200) -> int:
    """把还没有抽取任务的资料片段和对话沉淀出的决策/经验记忆入队。默认从最新的开始。"""
    if not enabled(profile):
        return 0
    path = _core_path(profile)
    if path is None or not path.is_file():
        return 0
    with closing(_tasks()) as conn, closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='segments'").fetchone():
            return 0
        prefix = f"{profile}:"
        if segment_ids is None:
            # 先排除已有任务的编号再取前 limit 个：只按 LIMIT 取最新的话，
            # 处理完这批后每轮查到的还是同一批，更早的片段永远入不了队。
            existing = {r[0] for r in conn.execute(
                "SELECT ref FROM dream_tasks WHERE kind='graph_extract' AND substr(ref,1,?)=?",
                (len(prefix), prefix)).fetchall()}
            refs = _unseen(
                db.execute("SELECT id FROM segments WHERE kind='doc' AND status='active' ORDER BY rowid DESC"),
                prefix, existing, limit)
            # 对话沉淀出的决策、规则和流程记忆也能长出关系；关系本身是 fact，不再回抽。
            refs.extend(_unseen(
                db.execute("""SELECT id FROM memories WHERE status='active'
                              AND public_kind IN ('decision','rule','procedure') ORDER BY rowid DESC"""),
                prefix + "mem:", existing, limit))
        else:
            ids = [i for i in dict.fromkeys(segment_ids) if isinstance(i, str) and i.strip()]
            if not ids:
                return 0
            rows = db.execute(
                "SELECT id FROM segments WHERE kind='doc' AND status='active' AND id IN ("
                + ",".join("?" * len(ids)) + ")", ids).fetchall()
            refs = [f"{profile}:{row[0]}" for row in rows]
        if not refs:
            return 0
        now = time.time()
        with conn:
            inserted = conn.executemany(
                """INSERT OR IGNORE INTO dream_tasks(id,kind,ref,status,created_at,updated_at)
                   VALUES (?,'graph_extract',?,'pending',?,?)""",
                [("task_" + uuid.uuid4().hex, ref, now, now) for ref in refs])
            return inserted.rowcount


def _source(core, token: str) -> dict[str, Any] | None:
    """按任务编号取来源：资料片段（seg_…）或对话沉淀出的记忆（mem:…）。"""
    if token.startswith("mem:"):
        return _memory(core, token[4:])
    return _segment(core, token)


def _memory(core, memory_id: str) -> dict[str, Any] | None:
    with core._store.read() as db:
        if db is None:
            return None
        row = db.execute(
            """SELECT id, text, person, layer, project, metadata FROM memories
               WHERE id=? AND status='active' AND public_kind IN ('decision','rule','procedure')""",
            (memory_id,)).fetchone()
        if row is None:
            return None
        evidence = [r[0] for r in db.execute(
            "SELECT segment_id FROM evidence WHERE memory_id=? AND withdrawn_at='' ORDER BY rowid",
            (memory_id,)).fetchall()]
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    name = "对话沉淀" if isinstance(meta, dict) and meta.get("source") == "dream" else "记忆"
    return {"id": memory_id, "text": row["text"], "person": row["person"], "layer": row["layer"],
            "project": row["project"], "name": name, "evidence": evidence, "memory": memory_id}


def _segment(core, segment_id: str) -> dict[str, Any] | None:
    with core._store.read() as db:
        if db is None:
            return None
        row = db.execute(
            """SELECT s.id, s.text, s.kind, s.meta, src.person, src.layer, src.project
               FROM segments s JOIN sources src ON src.id = s.source_id
               WHERE s.id=? AND s.kind='doc' AND s.status='active' AND s.archived_at=''""",
            (segment_id,)).fetchone()
    if row is None:
        return None
    try:
        meta = json.loads(row["meta"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    data = meta.get("data") if isinstance(meta, dict) and isinstance(meta.get("data"), dict) else {}
    return {"id": row["id"], "text": row["text"], "person": row["person"], "layer": row["layer"],
            "project": row["project"], "name": str(data.get("source") or data.get("title") or ""),
            "evidence": [row["id"]], "memory": ""}


def _squash(text: str) -> str:
    return "".join(text.split()).casefold()


def _check(text: str, raw: Any, *, min_confidence: float, allowed: list[str]) -> dict[str, Any] | None:
    """引文必须能在原文定位，主体和客体必须出现在引文里，数字单号不能编造。"""
    if not isinstance(raw, dict):
        return None
    subject = str(raw.get("subject") or "").strip()
    relation = str(raw.get("relation") or "").strip()
    obj = str(raw.get("object") or "").strip()
    if not subject or not relation or not obj or subject == obj:
        return None
    if len(subject) > 60 or len(obj) > 60 or len(relation) > 20:
        return None
    if _SENTENCE.search(relation):
        return None
    if allowed and relation not in allowed:
        return None
    quote = raw.get("quote")
    locator = quote_locator(text, quote)
    if locator is None:
        return None
    squashed = _squash(quote)
    if _squash(subject) not in squashed or _squash(obj) not in squashed:
        return None
    cited = set(_NUMBER.findall(quote))
    if any(token not in cited for token in _NUMBER.findall(subject + " " + obj)):
        return None
    confidence = raw.get("confidence", 0.7)
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        confidence = 0.7
    if confidence < min_confidence:
        return None
    entry: dict[str, Any] = {"subject": subject, "relation": relation, "object": obj,
                             "confidence": float(confidence), "quote_locator": locator}
    for key in ("subject_type", "object_type"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip() and len(value.strip()) <= 20:
            entry[key] = value.strip()
    return entry


def _aliases(core, project: str) -> dict[str, str]:
    """术语表里已有的别名归到规范名，避免同一实体抽出多个节点。"""
    with core._store.read() as db:
        if db is None:
            return {}
        try:
            rows = db.execute("SELECT name, aliases FROM entities WHERE project IN ('', ?)", (project,)).fetchall()
        except sqlite3.Error:
            return {}
    mapping: dict[str, str] = {}
    for row in rows:
        try:
            aliases = json.loads(row["aliases"] or "[]")
        except (TypeError, ValueError):
            aliases = []
        for alias in [row["name"], *(aliases if isinstance(aliases, list) else [])]:
            if isinstance(alias, str) and alias.strip():
                mapping.setdefault(alias.strip().casefold(), row["name"])
    return mapping


def _finish(row, status: str, error: str | None = None) -> None:
    with closing(_tasks()) as db, db:
        db.execute("UPDATE dream_tasks SET status=?,last_error=?,updated_at=? WHERE id=?",
                   (status, error, time.time(), row["id"]))


def _extract(core, llm, profile: str, segment: dict[str, Any]) -> dict[str, Any]:
    from .core import docs
    from .evolution.pipeline import extract_json
    from .evolution.prompts import graph_extract_prompt
    from .memory_port import _team_publish_policy

    min_confidence = library_setting(profile, "graph.extract.minConfidence", 0.6)
    if type(min_confidence) not in (float, int) or not 0 <= min_confidence <= 1:
        min_confidence = 0.6
    max_items = library_setting(profile, "graph.extract.maxPerSegment", 5)
    if type(max_items) is not int or not 1 <= max_items <= 20:
        max_items = 5
    relations = library_setting(profile, "graph.relations", [])
    allowed = [r.strip() for r in relations if isinstance(r, str) and r.strip()] if isinstance(relations, list) else []
    prompt = graph_extract_prompt(source=segment["name"] or "资料", content=segment["text"], relations=allowed or None)
    from .evolution.llm import LlmError

    try:
        complete = getattr(llm, "complete_schema", None)
        if complete is not None:
            output = complete(prompt, _schema(), max_tokens=1500)
        else:
            output = llm.complete(prompt, max_tokens=1500)
        parsed = extract_json(output)
        raw_relations = parsed.get("relations")
        if not isinstance(raw_relations, list):
            return {"status": "done", "edges": 0}
    except (LlmError, ValueError, json.JSONDecodeError) as exc:
        return {"status": "failed", "retry": True, "error": str(exc)[:200], "edges": 0}

    policy = _team_publish_policy(profile) if segment["layer"] == "team" else "auto"
    if policy == "off":
        return {"status": "done", "edges": 0}

    aliases = _aliases(core, segment["project"])
    triples = []
    for raw in raw_relations[:max_items * 3]:
        entry = _check(segment["text"], raw, min_confidence=min_confidence, allowed=allowed)
        if entry is None:
            continue
        entry["subject"] = aliases.get(entry["subject"].casefold(), entry["subject"])
        entry["object"] = aliases.get(entry["object"].casefold(), entry["object"])
        if entry["subject"] == entry["object"]:
            continue
        triples.append({
            **entry, "evidence": list(segment.get("evidence") or ()), "extracted": True,
            "graph_source": segment["name"], "source": "graph.extract",
            "review_status": "pending" if policy == "review" else "",
            "submitted_by": "dream", "extracted_from": segment.get("memory") or "",
        })
        if len(triples) >= max_items:
            break
    if not triples:
        return {"status": "done", "edges": 0}
    result = docs.upsert_triples(core, triples, person=segment["person"], layer=segment["layer"],
                                 project=segment["project"])
    return {"status": "done", "edges": result["upserted"]}


def _schema() -> dict[str, Any]:
    item = {"type": "object", "additionalProperties": False,
            "required": ["subject", "relation", "object", "confidence", "quote"],
            "properties": {"subject": {"type": "string"}, "relation": {"type": "string"},
                           "object": {"type": "string"}, "subject_type": {"type": "string"},
                           "object_type": {"type": "string"}, "confidence": {"type": "number"},
                           "quote": {"type": "string"}}}
    return {"type": "object", "additionalProperties": False, "required": ["relations"],
            "properties": {"relations": {"type": "array", "items": item}}}


def run_core(core, llm, profile: str, *, limit: int = 5) -> list[dict[str, Any]]:
    """核心模式的图谱抽取：按任务认领资料片段，模型在事务外调用，写入走一次写事务。"""
    if not enabled(profile) or not getattr(llm, "configured", False):
        return []
    queue(profile)
    now = time.time()
    with closing(_tasks()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """SELECT * FROM dream_tasks WHERE kind='graph_extract' AND substr(ref,1,?)=?
                  AND (status='pending' OR (status='running' AND updated_at<?))
               ORDER BY created_at,id LIMIT ?""",
            (len(profile) + 1, f"{profile}:", now - 900, limit)).fetchall()
        db.executemany("UPDATE dream_tasks SET status='running',updated_at=?,attempts=attempts+1 WHERE id=?",
                       [(now, row["id"]) for row in rows])
    outcomes = []
    for row in rows:
        token = row["ref"].split(":", 1)[1]
        segment = _source(core, token)
        if segment is None:
            _finish(row, "rejected", "片段已归档或不存在")
            outcomes.append({"ref": row["ref"], "status": "rejected", "edges": 0})
            continue
        result = _extract(core, llm, profile, segment)
        status = result["status"]
        if result.get("retry") and row["attempts"] < 2:
            status = "pending"
        _finish(row, status, result.get("error"))
        outcomes.append({"ref": row["ref"], "status": status, "edges": result.get("edges", 0)})
    return outcomes
