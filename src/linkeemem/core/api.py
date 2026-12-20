"""记忆核心的按库接口。所有依赖当前状态的检查都在写事务内完成。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .model import Memory, MemoryDraft, MemoryKind, utc_time
from .store import Store


class Core:
    def __init__(self, path: Path):
        self._store = Store(path)

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """每个写请求只申请一次库锁和事务，含批量写和显式取代。"""
        with self._store.write() as db:
            db.execute("""INSERT INTO schema_meta(key, value) VALUES ('revision', '1')
                          ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1""")
            yield db

    def remember(self, draft: MemoryDraft, *, deduplicate: bool = True) -> tuple[str, bool]:
        """返回记忆 id 和是否命中已有记忆。"""
        with self.write() as db:
            return _remember(db, draft, deduplicate)

    def remember_many(self, drafts: Iterable[MemoryDraft]) -> list[str]:
        """按输入顺序逐条分配 id，任意一条失败则撤销整批。"""
        with self.write() as db:
            ids = [_remember(db, draft, False)[0] for draft in drafts]
            if not ids:
                raise ValueError("批量写入至少需要一条记忆")
            return ids

    def get(self, item_id: str) -> Memory | None:
        """按 id 读取，已取代和已归档的历史仍可核对。"""
        with self._store.read() as db:
            if db is None:
                return None
            row = db.execute("SELECT * FROM memories WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        # 高版本库可能追加了字段，只取本版本认识的列。
        values = {f.name: row[f.name] for f in fields(Memory)}
        values["kind"] = MemoryKind(values["kind"])
        values["metadata"] = json.loads(values["metadata"])
        return Memory(**values)

    def archive(self, item_id: str, *, hard: bool = False) -> bool:
        """只归档仍有效的记忆。调用方核准硬删除时才移除整行。"""
        return self.archive_with_revision(item_id, hard=hard)[0]

    def archive_with_revision(self, item_id: str, *, hard: bool = False) -> tuple[bool, int]:
        """在同一写事务内取到本次请求的版本号，供接口生成回执。"""
        with self.write() as db:
            revision = int(db.execute("SELECT value FROM schema_meta WHERE key='revision'").fetchone()[0])
            if hard is True:
                return db.execute("DELETE FROM memories WHERE id = ?", (item_id,)).rowcount > 0, revision
            now = datetime.now(timezone.utc).isoformat()
            changed = db.execute(
                "UPDATE memories SET status = 'archived', archived_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'active'", (now, now, item_id),
            )
            return changed.rowcount > 0, revision


def _metadata(draft: MemoryDraft, session: str, occurred: str) -> str:
    # 归属、时间、证据及取代关系以专用字段为准。保留经验自身的审批状态等扩展信息。
    extra = dict(draft.metadata)
    for key in ("_evidence", "evidence", "supersedes", "superseded_by", "occurredAt", "occurred_at",
                "sessionKey", "session_id", "scope", "profile", "content_key", "confidence"):
        extra.pop(key, None)
    extra.update(
        person=draft.person, layer=draft.layer, project=draft.project, origin=draft.origin,
        source_tier="direct", no_evidence=True,
    )
    if occurred:
        extra["occurredAt"] = occurred
    if session:
        extra["sessionKey"] = session
    if draft.supersedes:
        extra["supersedes"] = draft.supersedes
    try:
        return json.dumps(extra, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("metadata 必须是可序列化的 JSON 对象") from None


def _check_replacement(db: sqlite3.Connection, draft: MemoryDraft) -> None:
    old = db.execute(
        "SELECT status, person, layer, project FROM memories WHERE id = ?", (draft.supersedes,),
    ).fetchone()
    if old is None:
        raise ValueError("supersedes 指向的记忆不存在，请确认原记忆 id")
    if old["status"] != "active":
        raise ValueError("supersedes 指向的记忆已被替换或删除，请指定有效记忆")
    if old["project"] != draft.project:
        raise ValueError("supersedes 不能跨项目替换，请指定原项目")
    if old["person"] != draft.person:
        raise ValueError("supersedes 只能替换同一个人的记忆")
    if old["layer"] != draft.layer:
        raise ValueError("supersedes 不能跨个人记忆和团队记忆替换")


def _remember(db: sqlite3.Connection, draft: MemoryDraft, deduplicate: bool) -> tuple[str, bool]:
    draft.validate()
    text = draft.text.strip()
    key = draft.content_key or hashlib.sha256(text.encode("utf-8")).hexdigest()
    session = draft.session_id or ("shared" if draft.scope == "session" else "")
    occurred = utc_time(draft.occurred_at)
    metadata = _metadata(draft, session, occurred)
    if draft.supersedes:
        _check_replacement(db, draft)

    duplicate = None
    if deduplicate:
        # 库级和全局记忆也保留会话来源，但只有会话级记忆按会话分开查重。
        duplicate = db.execute(
            """SELECT id FROM memories
               WHERE content_key = ? AND public_kind = ? AND scope = ?
                 AND (scope <> 'session' OR session_id = ?)
                 AND person = ? AND layer = ? AND project = ? AND occurred_at = ?
                 AND status = 'active' AND id <> ?
               ORDER BY recorded_at DESC, id LIMIT 1""",
            (key, draft.kind, draft.scope, session, draft.person, draft.layer, draft.project, occurred,
             draft.supersedes),
        ).fetchone()

    now = datetime.now(timezone.utc).isoformat()
    if duplicate is None:
        item_id = uuid4().hex
        db.execute(
            """INSERT INTO memories
               (id, text, kind, public_kind, scope, session_id, person, layer, project, occurred_at,
                valid_from, recorded_at, supersedes, origin, metadata, updated_at, content_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (item_id, text, draft.core_kind, draft.kind, draft.scope, session, draft.person,
             draft.layer, draft.project, occurred, occurred, now, draft.supersedes, draft.origin,
             metadata, now, key),
        )
    else:
        item_id = duplicate["id"]
        if draft.supersedes:
            # 同一结论可取代多条旧值。保留已有前驱，所有旧值都能查到后继。
            db.execute(
                """UPDATE memories SET supersedes = ?, updated_at = ?,
                   metadata = json_set(metadata, '$.supersedes', ?)
                   WHERE id = ? AND supersedes = ''""",
                (draft.supersedes, now, draft.supersedes, item_id),
            )
    if draft.supersedes:
        db.execute(
            """UPDATE memories SET status = 'superseded', superseded_by = ?, valid_to = ?,
               superseded_at = ?, updated_at = ? WHERE id = ?""",
            (item_id, occurred or now, now, now, draft.supersedes),
        )
    return item_id, duplicate is not None
