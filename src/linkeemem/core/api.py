"""记忆核心的按库接口。所有依赖当前状态的检查都在写事务内完成。"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .model import Memory, MemoryDraft, MemoryKind
from .remember import WriteResult, active_evidence, clear_resolved_group, remember
from .store import CORE_VERSION, Store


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

    def ingest(self, rows: list, *, person: str, layer: str = "member", project: str = "",
               session_key: str = "", agent: str = "", device: dict | None = None,
               retention: dict | None = None, words: tuple = (), raw_turn: bool = False,
               provider: Any = None, strict: bool = False) -> dict[str, Any]:
        """先校验和脱敏，向量计算不占用写锁。片段、来源和索引在同一事务内发布。"""
        from .ingest import insert, prepare

        prepared, rejected, notes = prepare(
            rows, person=person, layer=layer, project=project, session_key=session_key,
            agent=agent, device=device, retention=retention, words=words, raw_turn=raw_turn,
        )
        if strict and (rejected or len(prepared) != len(rows)):
            raise ValueError("对话包含无效片段或超过单批上限，请检查消息并分批导入")
        ids: list[str] = []
        written = 0
        if prepared:
            vectors = []
            if provider is not None:
                from .embedding import encode_segments, store_vectors

                if self._store.path.with_name("memory.db").exists() or self._store.version() > CORE_VERSION:
                    raise ValueError("当前库不允许写入核心片段，请确认库版本和模式")
                try:
                    vectors = encode_segments([row["text"] for row in prepared], provider)
                except Exception:
                    # 外部服务的错误可能含有请求原文。只返回可恢复的降级说明。
                    notes.append("向量未写入，片段已保留关键词索引")
            with self.write() as db:
                ids = insert(db, prepared, raw_turn=raw_turn)
                fresh = [i for i, (row, mid) in enumerate(zip(prepared, ids, strict=True)) if row["id"] == mid]
                written = len(fresh)
                if vectors:
                    store_vectors(db, [(ids[i], vectors[i]) for i in fresh])
        return {"written": written, "duplicates": len(ids) - written, "rejected": rejected,
                "ids": ids, "events": [], "note": "；".join(dict.fromkeys(notes))}

    def segment(self, item_id: str) -> dict[str, Any] | None:
        """按导入回执读取脱敏后的片段及归属，过期片段不再展示。"""
        with self._store.read() as db:
            if db is None or db.execute("SELECT value FROM schema_meta WHERE key='core_version'").fetchone()[0] == "1":
                return None
            row = db.execute("""
                SELECT s.id, s.kind, s.text, s.occurred_at, s.created_at, s.status, s.locator,
                       src.person, src.layer, src.project, src.agent, src.session_key
                FROM segments s JOIN sources src ON src.id=s.source_id
                WHERE s.id=? AND (s.expires_at='' OR julianday(s.expires_at)>julianday('now'))
            """, (item_id,)).fetchone()
            return dict(row) if row else None

    def archive_segment(self, item_id: str) -> tuple[bool, int]:
        """原文只归档。撤回引用后不再把该片段当作有效证据。"""
        with self.write() as db:
            now = datetime.now(timezone.utc).isoformat()
            revision = int(db.execute("SELECT value FROM schema_meta WHERE key='revision'").fetchone()[0])
            changed = db.execute("UPDATE segments SET status='archived', archived_at=? WHERE id=? AND status='active'",
                                 (now, item_id))
            if changed.rowcount:
                db.execute("UPDATE evidence SET withdrawn_at=? WHERE segment_id=? AND withdrawn_at=''", (now, item_id))
                db.execute("""
                    UPDATE memories SET metadata=json_set(metadata, '$.no_evidence', json('true')), updated_at=?
                    WHERE id IN (SELECT memory_id FROM evidence WHERE segment_id=?)
                    AND NOT EXISTS (
                        SELECT 1 FROM evidence e JOIN segments s ON s.id=e.segment_id
                        WHERE e.memory_id=memories.id AND e.withdrawn_at='' AND s.status='active'
                          AND (s.expires_at='' OR julianday(s.expires_at)>julianday(?))
                    )
                """, (now, item_id, now))
            return bool(changed.rowcount), revision

    def remember(self, draft: MemoryDraft, *, deduplicate: bool = True) -> tuple[str, bool]:
        """返回记忆 id 和是否命中已有记忆。"""
        return self.remember_detailed(draft, deduplicate=deduplicate)[:2]

    def remember_detailed(self, draft: MemoryDraft, *, deduplicate: bool = True) -> WriteResult:
        """返回本次记忆 id、是否重复、被取代的旧 id 和待裁决的其他 id。"""
        with self.write() as db:
            return remember(db, draft, deduplicate)

    def remember_many(self, drafts: Iterable[MemoryDraft]) -> list[str]:
        """按输入顺序逐条分配 id，任意一条失败则撤销整批。"""
        return [result[0] for result in self.remember_many_detailed(drafts)]

    def remember_many_detailed(self, drafts: Iterable[MemoryDraft]) -> list[WriteResult]:
        """批量写保留输入条数，取代和冲突随所在条目一并返回。"""
        with self.write() as db:
            results = [remember(db, draft, False) for draft in drafts]
            if not results:
                raise ValueError("批量写入至少需要一条记忆")
            return results

    def evidence(self, item_id: str) -> list[str]:
        """只返回尚可用、归属与记忆相同的证据。老库尚未迁移时没有片段。"""
        with self._store.read() as db:
            if db is None or db.execute("SELECT value FROM schema_meta WHERE key='core_version'").fetchone()[0] == "1":
                return []
            return active_evidence(db, item_id)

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
            row = db.execute("SELECT conflict_group FROM memories WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return False, revision
            now = datetime.now(timezone.utc).isoformat()
            if hard is True:
                changed = db.execute("DELETE FROM memories WHERE id = ?", (item_id,))
            else:
                changed = db.execute(
                    "UPDATE memories SET status = 'archived', archived_at = ?, updated_at = ?, conflict_group = '' "
                    "WHERE id = ? AND status = 'active'", (now, now, item_id),
                )
            if changed.rowcount:
                clear_resolved_group(db, row["conflict_group"], now)
            return changed.rowcount > 0, revision
