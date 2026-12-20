"""实体与别名。术语表是实体的第一类来源：片段和记忆写入时按它补标准词，并记下片段提到的实体。

术语增删改后，已有片段的检索词、术语锚点和提及在同一事务里重算。原文片段不可修改，
meta 里的锚点是写入时的快照，术语锚点以 segment_anchors 和 mentions 为准。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from .search_text import index_terms, matches

FIELDS = ("term", "aliases", "kind", "english", "definition")
# 导入表格时接受的中文列名，顺序与 FIELDS 和 project 对应。
_COLUMNS = ("术语", "别名", "类型", "英文名", "释义", "项目")


def create(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE entities (
            id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'term',
            category TEXT NOT NULL DEFAULT '', aliases TEXT NOT NULL DEFAULT '[]',
            english TEXT NOT NULL DEFAULT '', definition TEXT NOT NULL DEFAULT '',
            project TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
            UNIQUE(project, name)
        )
    """)
    db.execute("""
        CREATE TABLE mentions (
            entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
            segment_id TEXT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
            method TEXT NOT NULL DEFAULT 'vocabulary',
            PRIMARY KEY(entity_id, segment_id)
        ) WITHOUT ROWID
    """)
    db.execute("CREATE INDEX idx_mentions_segment ON mentions(segment_id)")


def items(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """术语表的全部条目。项目术语排在通用术语前面，同名时 matches 取靠前的一条。"""
    return [
        {"id": row["id"], "term": row["name"], "aliases": json.loads(row["aliases"]),
         "kind": row["category"], "english": row["english"], "definition": row["definition"],
         "project": row["project"], "pack": row["source"]}
        for row in db.execute("SELECT * FROM entities WHERE kind='term' ORDER BY project DESC, name")
    ]


def vocabulary(db: sqlite3.Connection, project: str = "") -> list[dict[str, Any]]:
    """当前项目可用的术语：通用术语和本项目的术语。"""
    return [row for row in items(db) if not row["project"] or row["project"] == project]


def words(db: sqlite3.Connection, project: str = "") -> list[dict[str, Any]]:
    """写入或查询时取当前项目的术语。没有实体表的旧库只读时为空。"""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='entities'").fetchone():
        return []
    return vocabulary(db, project)


def lookup(db: sqlite3.Connection, text: str, project: str = "") -> list[dict[str, Any]]:
    return [{k: (list(row[k]) if k == "aliases" else row[k]) for k in FIELDS}
            for row in matches(text, vocabulary(db, project))]


def _parse(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("每行术语必须是对象")
    row = {k: raw.get(k, raw.get(c, "")) for k, c in zip((*FIELDS, "project"), _COLUMNS, strict=True)}
    term = str(row["term"] or "").strip()
    english = str(row["english"] or "").strip()
    if not term or len(term) > 120 or "\n" in term:
        raise ValueError("请提供 1 到 120 字的单行术语")
    if english and (len(english) > 64 or not re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", english)):
        raise ValueError("术语英文名请用小写英文、数字和连字符，最多 64 个字符")
    aliases = row["aliases"] or []
    if isinstance(aliases, str):
        aliases = re.split("[、;；]", aliases)
    if not isinstance(aliases, list) or not all(isinstance(a, str) and len(a) <= 120 for a in aliases):
        raise ValueError("别名请用顿号或分号分隔，每项不超过 120 字")
    aliases = list(dict.fromkeys(a.strip() for a in aliases if a.strip() and a.strip() != term))
    return {"name": term, "aliases": json.dumps(aliases, ensure_ascii=False), "category": str(row["kind"] or "").strip(),
            "english": english, "definition": str(row["definition"] or "").strip(),
            "project": str(row["project"] or "").strip()}


def _insert(db: sqlite3.Connection, values: dict[str, str], source: str, now: str) -> int:
    # 行业包里的同一条不覆盖手工录入的内容；手工导入的同名条目用新内容覆盖。
    conflict = "NOTHING" if source else (
        "UPDATE SET aliases=excluded.aliases,category=excluded.category,english=excluded.english,"
        "definition=excluded.definition,source='',updated_at=excluded.updated_at"
    )
    return db.execute(
        "INSERT INTO entities(id,name,aliases,category,english,definition,project,source,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(project,name) DO " + conflict,
        ("ent_" + uuid.uuid4().hex, values["name"], values["aliases"], values["category"], values["english"],
         values["definition"], values["project"], source, now),
    ).rowcount


def prepare(action: str, payload: dict[str, Any]) -> list[tuple[dict[str, str], str, str]]:
    """校验并归一化要写入的术语，返回 (内容, 来源, 编号)，编号为空表示新增。删除没有内容。"""
    if action == "delete":
        return []
    if action == "save":
        return [(_parse(payload), "", str(payload.get("id") or ""))]
    if action == "import":
        entries = payload.get("entries")
        if not isinstance(entries, list) or not entries:
            raise ValueError("请选择数据行或行业包")
        # 产品层给出 (内容, 来源)；直接给内容时视为手工导入。
        pairs = [entry if isinstance(entry, (list, tuple)) and len(entry) == 2 else (entry, "") for entry in entries]
        return [(_parse(row), str(source or ""), "") for row, source in pairs]
    raise ValueError("未知的术语操作")


def manage(db: sqlite3.Connection, action: str, prepared: list[tuple[dict[str, str], str, str]],
           item_id: str = "") -> int:
    """写入已校验的术语，返回改动的条数。调用方在改动后调用 reindex。"""
    now = datetime.now(timezone.utc).isoformat()
    if action == "delete":
        count = db.execute("DELETE FROM entities WHERE id=?", (item_id,)).rowcount
        if not count:
            raise ValueError("术语不存在，请刷新列表")
        return count
    count = 0
    for values, source, identifier in prepared:
        if not identifier:
            count += _insert(db, values, source, now)
            continue
        try:
            count += db.execute(
                "UPDATE entities SET name=?,aliases=?,category=?,english=?,definition=?,project=?,updated_at=? "
                "WHERE id=?", (*values.values(), now, identifier),
            ).rowcount
        except sqlite3.IntegrityError as exc:
            raise ValueError("项目中已有同名术语") from exc
        if not count:
            raise ValueError("术语不存在，请刷新列表")
    return count


def reindex(db: sqlite3.Connection) -> dict[str, int]:
    """术语变化后重算已有片段的检索词、术语锚点和提及，以及记忆的检索词。只写有变化的行。"""
    rows = items(db)
    scoped: dict[str, list[dict[str, Any]]] = {}

    def terms_of(project: str) -> list[dict[str, Any]]:
        if project not in scoped:
            scoped[project] = [row for row in rows if not row["project"] or row["project"] == project]
        return scoped[project]

    anchors: dict[str, set[str]] = {}
    for segment_id, value in db.execute("SELECT segment_id,value FROM segment_anchors WHERE kind='term'"):
        anchors.setdefault(segment_id, set()).add(value)
    mentioned: dict[str, set[str]] = {}
    for segment_id, entity_id in db.execute("SELECT segment_id,entity_id FROM mentions"):
        mentioned.setdefault(segment_id, set()).add(entity_id)
    counts = {"segments": 0, "memories": 0}
    cursor = db.execute(
        "SELECT s.id,s.text,s.terms,src.project FROM segments s JOIN sources src ON src.id=s.source_id")
    while batch := cursor.fetchmany(500):
        for segment_id, text, prior, project in batch:
            words = terms_of(project)
            found = matches(text, words)
            names = {row["term"] for row in found}
            ids = {row["id"] for row in found}
            fresh = index_terms(text, words)
            touched = False
            if fresh != prior:
                db.execute("UPDATE segments SET terms=? WHERE id=?", (fresh, segment_id))
                touched = True
            if anchors.get(segment_id, set()) != names:
                db.execute("DELETE FROM segment_anchors WHERE segment_id=? AND kind='term'", (segment_id,))
                db.executemany("INSERT OR IGNORE INTO segment_anchors(segment_id,kind,value) VALUES (?,'term',?)",
                               [(segment_id, name) for name in names])
                touched = True
            if mentioned.get(segment_id, set()) != ids:
                db.execute("DELETE FROM mentions WHERE segment_id=?", (segment_id,))
                db.executemany("INSERT OR IGNORE INTO mentions(entity_id,segment_id,method) VALUES (?,?,'vocabulary')",
                               [(entity, segment_id) for entity in ids])
                touched = True
            counts["segments"] += touched
    cursor = db.execute("SELECT id,text,terms,project FROM memories")
    while batch := cursor.fetchmany(500):
        for memory_id, text, prior, project in batch:
            fresh = index_terms(text, terms_of(project))
            if fresh != prior:
                db.execute("UPDATE memories SET terms=? WHERE id=?", (fresh, memory_id))
                counts["memories"] += 1
    return counts
