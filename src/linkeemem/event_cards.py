"""生成事件卡的后台待办，每条待办凭成员快照更新，模型调用在库事务之外。"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .admin_data import evolution_database, memory_database
from .engine.capabilities.memory.providers.migrations import library_error
from .engine.capabilities.memory.search_text import index_terms
from .evolution.validate import check_card
from .fusion_flags import event_cards_enabled
from .paths import memory_root
from .terms import vocabulary


def _tasks():
    path = evolution_database()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS dream_tasks (
        id TEXT PRIMARY KEY,kind TEXT NOT NULL,ref TEXT NOT NULL UNIQUE,status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL)""")
    return conn


def queue(profile: str, event_ids=None) -> int:
    """入库后建待办，后台也按 card_status 扫描以恢复上次进程退出时漏掉的待办。"""
    if not event_cards_enabled():
        return 0
    path = memory_database(profile)
    if not path.is_file() or library_error(path):
        return 0
    where = ""
    bind = []
    if event_ids is not None:
        bind = list(dict.fromkeys(event_ids))
        if not bind:
            return 0
        where = " AND id IN (" + ",".join("?" for _ in bind) + ")"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone():
            return 0
        rows = db.execute("SELECT id FROM events WHERE status='active' AND member_count>=2 AND card_status IN ('','pending')" + where,
                          bind).fetchall()
    if not rows:
        return 0
    now = time.time()
    with closing(_tasks()) as conn, conn:
        conn.executemany("""INSERT INTO dream_tasks(id,kind,ref,status,created_at,updated_at)
            VALUES (?,'event_card',?,'pending',?,?) ON CONFLICT(ref) DO UPDATE SET status='pending',attempts=0,
            last_error=NULL,updated_at=excluded.updated_at WHERE dream_tasks.status IN ('done','rejected')""",
            [("task_"+uuid.uuid4().hex, f"{profile}:{row[0]}", now, now) for row in rows])
    return len(rows)


def event_card_prompt(events: dict[str, dict[str, dict]]) -> tuple[str, dict]:
    labels = list(events)
    refs = [ref for members in events.values() for ref in members]
    entries = []
    for label, members in events.items():
        entries.append(f"事件 {label}")
        for ref, row in members.items():
            at = row.get("occurred_at")
            when = datetime.fromtimestamp(at, timezone.utc).isoformat() if isinstance(at,(float,int)) else str(at or "")
            entries.append(f"[{ref}] {when} {row.get('source_type','')} {row['text']}")
    prompt = ("为下列事件分别写一张卡。title 最多20字，summary 最多120字。只使用引用成员原文能核实的信息；"
              "evidence 填本事件成员编号。只返回 JSON 对象："
              '{"cards":[{"event":"e1","title":"…","summary":"…","evidence":["r1"]}]}\n' + "\n".join(entries))
    item = {"type": "object", "additionalProperties": False, "required": ["event","title","summary","evidence"],
            "properties": {"event": {"type": "string","enum": labels}, "title": {"type": "string"},
                           "summary": {"type": "string"}, "evidence": {"type": "array",
                               "items": {"type": "string","enum": refs}}}}
    schema = {"type": "object", "additionalProperties": False, "required": ["cards"],
              "properties": {"cards": {"type": "array", "items": item}}}
    return prompt, schema


def host_request(members: list[dict]) -> dict:
    """event_read 已过滤过的成员交给当前宿主，只为本次请求生成提示。"""
    if not event_cards_enabled() or not members:
        return {}
    selected = {f"r{i}": r for i,r in enumerate(members,1)}
    prompt, schema = event_card_prompt({"e1": selected})
    return {"needsModel": True, "prompt": prompt, "schema": schema,
            "evidenceIds": {k:v["id"] for k,v in selected.items()}}


def _members(conn, event_id):
    return [dict(r) for r in conn.execute("""SELECT r.id,r.person,r.layer,r.project,r.source_type,r.occurred_at,r.text
        FROM event_members em JOIN records r ON em.record_id=r.id WHERE em.event_id=? AND em.revoked_at IS NULL
        AND r.status='active' AND (r.expires_at IS NULL OR r.expires_at>?)
        ORDER BY r.occurred_at,r.id""", (event_id,time.time()))]


def _snapshot(row):
    profile, event_id = row["ref"].split(":", 1)
    path = memory_database(profile)
    if not path.is_file() or library_error(path):
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        event = conn.execute("SELECT * FROM events WHERE id=? AND status='active'", (event_id,)).fetchone()
        members = _members(conn, event_id) if event else []
    if len(members) < 2 or event["member_count"] != len(members):
        return []
    # 项目、层和所有者决定事件卡的缓存受众，具体授权仍由 event_read 按成员检查。
    if len({(r["person"],r["layer"],r["project"]) for r in members}) != 1:
        return []
    return members


def _save(row, members: dict, card, error: str):
    profile, event_id = row["ref"].split(":",1)
    path = memory_database(profile)
    if not path.is_file() or library_error(path):
        return "rejected"
    with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM events WHERE id=? AND status='active'", (event_id,)).fetchone():
            return "rejected"
        current = _members(conn, event_id)
        if members and [r["id"] for r in current] != [r["id"] for r in members.values()]:
            return "pending"
        if error:
            conn.execute("UPDATE events SET card_status='rejected',card_title=NULL,card_summary=NULL WHERE id=?", (event_id,))
            return "rejected"
        first = current[0]
        if len({r["source_type"] for r in current}) == 1 or first["layer"] == "team":
            # 限定 kind 的个人授权可能只读得到部分成员，索引词也必须继承同一受众。
            words = vocabulary(path, first["project"])
            base = conn.execute("SELECT terms FROM records WHERE id=?", (first["id"],)).fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO event_card_terms(event_id,record_id,base_terms) VALUES (?,?,?)",
                         (event_id,first["id"],base))
            conn.execute("UPDATE records SET terms=? WHERE id=?",
                         ((base or "") + " " + index_terms(card["title"]+" "+card["summary"], words), first["id"]))
        conn.execute("UPDATE events SET card_status='ok',card_title=?,card_summary=? WHERE id=?",
                     (card["title"],card["summary"],event_id))
        return "done"


def run(llm) -> list[dict]:
    if not event_cards_enabled() or not llm.configured:
        return []
    for path in (memory_root() / "storage").glob("*/memory.db"):
        queue(path.parent.name)
    now = time.time()
    with closing(_tasks()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT * FROM dream_tasks WHERE kind='event_card' AND
                (status='pending' OR (status='running' AND updated_at<?)) ORDER BY created_at,id LIMIT 10""",
                          (now-900,)).fetchall()
        db.executemany("UPDATE dream_tasks SET status='running',updated_at=?,attempts=attempts+1 WHERE id=?",
                       [(now,r["id"]) for r in rows])
    snapshots = {}
    seq = 0
    for i,row in enumerate(rows,1):
        members = _snapshot(row)
        snapshots[f"e{i}"] = {f"r{seq+j}": m for j,m in enumerate(members,1)}
        seq += len(members)
    usable = {k:v for k,v in snapshots.items() if v}
    mapped = {}
    failed = False
    if usable:
        from .evolution.pipeline import extract_json
        from .evolution.llm import LlmError
        prompt, schema = event_card_prompt(usable)
        try:
            complete = getattr(llm,"complete_schema",None)
            output = complete(prompt, schema, max_tokens=3000) if complete else llm.complete(prompt,max_tokens=3000)
            cards = extract_json(output).get("cards")
            if isinstance(cards, list):
                mapped = {c["event"]: c for c in cards if isinstance(c,dict) and isinstance(c.get("event"),str)}
        except (LlmError,ValueError):
            failed = True
    outcomes = []
    for i,row in enumerate(rows,1):
        label = f"e{i}"
        checked = check_card(mapped.get(label), snapshots[label])
        error = checked.error
        status = "pending" if failed and row["attempts"] < 2 else _save(row,snapshots[label],checked.draft,error)
        with closing(_tasks()) as db, db:
            db.execute("UPDATE dream_tasks SET status=?,last_error=?,updated_at=? WHERE id=? AND status='running' AND updated_at=?",
                       (status,error or None,time.time(),row["id"],now))
        outcomes.append({"ref":row["ref"],"status":status})
    return outcomes


def run_core(core, llm, limit: int = 5) -> list[dict]:
    """核心模式的事件卡：模型在事务外按成员原文生成，校验通过后存为 episode 记忆。"""
    if not getattr(llm, "configured", False):
        return []
    from .core import events as core_events
    from .evolution.pipeline import extract_json
    from .evolution.llm import LlmError

    outcomes = []
    for target in core.event_card_targets(limit=limit):
        members = target["members"]
        if len(members) < 2 or len({(m["person"], m["layer"], m["project"]) for m in members}) != 1:
            continue
        prompt, schema = core_events.card_prompt(members)
        try:
            complete = getattr(llm, "complete_schema", None)
            output = complete(prompt, schema, max_tokens=3000) if complete else llm.complete(prompt, max_tokens=3000)
            cards = extract_json(output).get("cards")
        except (LlmError, ValueError):
            outcomes.append({"id": target["id"], "status": "rejected"})
            continue
        card = next((c for c in cards if isinstance(c, dict) and c.get("event") == "e1"), None) if isinstance(cards, list) else None
        refs_map = {f"r{i}": m for i, m in enumerate(members, 1)}
        checked = check_card(card, {ref: {"text": m["text"], "occurred_at": m["at"]} for ref, m in refs_map.items()})
        if not checked.ok:
            outcomes.append({"id": target["id"], "status": "rejected"})
            continue
        refs = [refs_map[ref]["id"] for ref in checked.draft["evidence"]]
        saved = core.save_event_card(target["id"], checked.draft, refs,
                                     member_ids=[m["id"] for m in members])
        outcomes.append({"id": target["id"], "status": "done" if saved else "pending"})
    return outcomes


def setup_card_index(conn):
    """保留记录原来的词项；成员改变或事件重建时，在同一事务还原 FTS。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS event_card_terms (
        event_id TEXT PRIMARY KEY,record_id TEXT NOT NULL,base_terms TEXT)""")
    for event, action in (("UPDATE OF card_status", "WHEN old.card_status='ok' AND new.card_status!='ok'"),
                          ("DELETE", "")):
        name = "event_card_terms_" + ("au" if action else "ad")
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON events {action} BEGIN
            UPDATE records SET terms=(SELECT base_terms FROM event_card_terms WHERE event_id=old.id)
             WHERE id=(SELECT record_id FROM event_card_terms WHERE event_id=old.id);
            DELETE FROM event_card_terms WHERE event_id=old.id;
            END""")
