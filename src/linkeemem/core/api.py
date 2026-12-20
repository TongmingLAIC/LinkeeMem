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

from . import entities, events
from .embedding import SegmentProvider, Vector, encode_query, encode_segments, store_vectors
from .model import Memory, MemoryDraft, MemoryKind
from .remember import WriteResult, active_evidence, clear_resolved_group, remember
from .store import CORE_VERSION, Store


def _tables(db: sqlite3.Connection) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def archive_segment(db: sqlite3.Connection, item_id: str) -> bool:
    """交接点被替换和手工归档共用同一条撤证路径。"""
    now = datetime.now(timezone.utc).isoformat()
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
        # 片段归档后退出事件；成员清零的事件随之归档。
        events.detach(db, item_id, now)
    return bool(changed.rowcount)


class Core:
    def __init__(self, path: Path):
        self._store = Store(path)

    def _words(self, project: str) -> tuple[dict, ...]:
        """本库当前项目可用的术语。只读打开旧库时没有实体表。"""
        with self._store.read() as db:
            if db is None or "entities" not in _tables(db):
                return ()
            return tuple(entities.vocabulary(db, project))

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
            agent=agent, device=device, retention=retention, words=words or self._words(project),
            raw_turn=raw_turn,
        )
        if strict and (rejected or len(prepared) != len(rows)):
            raise ValueError("对话包含无效片段或超过单批上限，请检查消息并分批导入")
        ids: list[str] = []
        event_ids: list[str] = []
        written = 0
        if prepared:
            vectors = []
            if provider is not None:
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
                # 归并与片段写入同一事务。回执只列本批片段在本项目、本层所属的事件。
                now = datetime.now(timezone.utc).isoformat()
                bridged = 0
                for i in fresh:
                    _, others = events.attach(db, prepared[i], now=now)
                    bridged += bool(others)
                if ids:
                    marks = ",".join("?" for _ in ids)
                    event_ids = [row[0] for row in db.execute(
                        f"""SELECT DISTINCT es.event_id FROM event_segments es
                            JOIN segments s ON s.id=es.segment_id JOIN sources src ON src.id=s.source_id
                            WHERE es.revoked_at='' AND es.segment_id IN ({marks}) AND src.project=? AND src.layer=?
                            ORDER BY es.event_id""", [*ids, project, layer])]
                if bridged:
                    notes.append(f"{bridged} 条记录同时带着多个事件的单号，已挂到成员最早的事件，未合并")
                if vectors:
                    store_vectors(db, [(ids[i], vectors[i]) for i in fresh])
        return {"written": written, "duplicates": len(ids) - written, "rejected": rejected,
                "ids": ids, "events": event_ids, "note": "；".join(dict.fromkeys(notes))}

    def rebuild_events(self) -> dict[str, int]:
        """按发生时间重放全部有效片段，事件编号尽量沿用。返回重放后的事件数和成员数。"""
        with self.write() as db:
            return events.replay(db, now=datetime.now(timezone.utc).isoformat())

    def segment(self, item_id: str) -> dict[str, Any] | None:
        """按导入回执读取脱敏后的片段及归属，过期片段不再展示。"""
        with self._store.read() as db:
            if db is None or db.execute("SELECT value FROM schema_meta WHERE key='core_version'").fetchone()[0] == "1":
                return None
            row = db.execute("""
                SELECT s.id, s.kind, s.text, s.occurred_at, s.created_at, s.status, s.locator,
                       src.person, src.layer, src.project, src.agent, src.session_key,
                       json_extract(s.meta,'$.checkpoint') AS checkpoint
                FROM segments s JOIN sources src ON src.id=s.source_id
                WHERE s.id=? AND (s.expires_at='' OR julianday(s.expires_at)>julianday('now'))
            """, (item_id,)).fetchone()
            return dict(row) if row else None

    def archive_segment(self, item_id: str) -> tuple[bool, int]:
        """原文只归档。撤回引用后不再把该片段当作有效证据。"""
        with self.write() as db:
            revision = int(db.execute("SELECT value FROM schema_meta WHERE key='revision'").fetchone()[0])
            return archive_segment(db, item_id), revision

    def remember(self, draft: MemoryDraft, *, deduplicate: bool = True) -> tuple[str, bool]:
        """返回记忆 id 和是否命中已有记忆。"""
        return self.remember_detailed(draft, deduplicate=deduplicate)[:2]

    def _vectors(self, drafts: list[MemoryDraft], provider: SegmentProvider | None) -> list[Vector]:
        if provider is None or not drafts:
            return []
        if self._store.path.with_name("memory.db").exists() or self._store.version() > CORE_VERSION:
            raise ValueError("当前库不允许写入记忆，请确认库版本和模式")
        for draft in drafts:
            draft.validate()
        try:
            return encode_segments([draft.text.strip() for draft in drafts], provider)
        except Exception:
            # 关键词索引仍会在事务内生成。外部嵌入出错不影响正文写入。
            return []

    def remember_detailed(self, draft: MemoryDraft, *, deduplicate: bool = True,
                          provider: SegmentProvider | None = None) -> WriteResult:
        """返回本次记忆 id、是否重复、被取代的旧 id 和待裁决的其他 id。"""
        vectors = self._vectors([draft], provider)
        with self.write() as db:
            result = remember(db, draft, deduplicate)
            if vectors and not result[1]:
                store_vectors(db, [(result[0], vectors[0])], memory=True)
            return result

    def remember_many(self, drafts: Iterable[MemoryDraft]) -> list[str]:
        """按输入顺序逐条分配 id，任意一条失败则撤销整批。"""
        return [result[0] for result in self.remember_many_detailed(drafts)]

    def remember_many_detailed(self, drafts: Iterable[MemoryDraft], *,
                               provider: SegmentProvider | None = None) -> list[WriteResult]:
        """批量写保留输入条数，取代和冲突随所在条目一并返回。"""
        drafts = list(drafts)
        vectors = self._vectors(drafts, provider)
        with self.write() as db:
            # 同一事务共享写入时间，避免遍历顺序影响未注明发生时间的同分结果。
            batch_time = datetime.now(timezone.utc).isoformat()
            results = [remember(db, draft, False, batch_time=batch_time) for draft in drafts]
            if not results:
                raise ValueError("批量写入至少需要一条记忆")
            if vectors:
                store_vectors(db, [(row[0], vec) for row, vec in zip(results, vectors, strict=True)], memory=True)
            return results

    def recall(self, query: str, filters: dict | None = None, budget: int = 4000, *,
               top_k: int = 8, provider: SegmentProvider | None = None, expand: int = 0,
               rerank: bool = True, words: tuple = ()) -> dict:
        """一次只读快照完成各路查询。嵌入按需计算，失败时继续按词和锚点查找。"""
        from .packing import pack
        from .recall import rank

        filters = dict(filters or {})
        filters.setdefault("include", ["memory", "segments", "evidence"])
        query = query.strip()[:500]
        if not query:
            raise ValueError("请提供要查的 query")
        vector = None
        note = ""
        if provider is not None and self._store.version():
            try:
                vector = encode_query(query, provider)
            except Exception:
                note = "向量查询不可用，本次使用关键词和锚点"
        wanted = "events" in filters["include"]
        seen: list[list[dict]] = []
        with self._store.read() as db:
            if db is not None and not words and "entities" in _tables(db):
                words = tuple(entities.vocabulary(db, filters.get("project") or ""))
            memories, segments = ([], []) if db is None else rank(
                db, query, filters, top_k=top_k, vector=vector, expand=expand, rerank=rerank, words=words,
                collect=seen.append if wanted else None)
            # v3 及更早的库只读打开时没有事件表，照常返回其余内容。
            block = (events.block(db, filters, query, [hit["id"] for hit in seen[0]])
                     if wanted and seen and "events" in _tables(db) else [])
        page = pack(memories, segments, filters, top_k, budget, note=note, query=query)
        if wanted:
            page["events"] = block
        return page

    def terms(self) -> list[dict]:
        """术语表的全部条目，含各项目的术语。"""
        with self._store.read() as db:
            if db is None or "entities" not in _tables(db):
                return []
            return entities.items(db)

    def vocabulary(self, project: str = "") -> list[dict]:
        """当前项目可用的术语，通用术语和本项目的术语。"""
        with self._store.read() as db:
            if db is None or "entities" not in _tables(db):
                return []
            return entities.vocabulary(db, project)

    def lookup_terms(self, text: str, project: str = "") -> list[dict]:
        """文本里出现的术语，带标准词和释义。"""
        with self._store.read() as db:
            if db is None or "entities" not in _tables(db):
                return []
            return entities.lookup(db, text, project)

    def manage_terms(self, action: str, payload: dict | None = None) -> dict:
        """保存、导入或删除术语。先校验再开写事务，同一事务里重算已有片段和记忆的检索词。"""
        payload = payload or {}
        prepared = entities.prepare(action, payload)
        with self.write() as db:
            written = entities.manage(db, action, prepared, str(payload.get("id") or ""))
            reindexed = entities.reindex(db) if written else {"segments": 0, "memories": 0}
            return {"written": written, "items": entities.items(db), **reindexed}

    def event_read(self, filters: dict | None = None, *, event_id: str = "", key: str = "", between: Any = None,
                   cursor: str = "", limit: int = 50) -> dict:
        """按事件编号、单号或时间段读取事件，只含调用方看得到的成员。旧库只读时没有事件。"""
        with self._store.read() as db:
            if db is None or "events" not in _tables(db):
                return {"events": [], "cursor": None}
            return events.read(db, filters or {}, event_id=event_id, key=key, between=between, cursor=cursor,
                               limit=limit)

    def brief(self, filters: dict, limit: int) -> tuple[list[dict], bool]:
        from .brief import brief
        with self._store.read() as db:
            return brief(db, filters, limit)

    def checkpoint(self, person: str, session_key: str, project: str, note: str,
                   items: Any = None, days: int = 90) -> dict:
        from .brief import checkpoint
        with self.write() as db:
            return checkpoint(db, person, session_key, project, note, items, days)

    def latest(self, person: str, session_key: str, project: str) -> list[dict]:
        from .brief import latest
        with self._store.read() as db:
            return latest(db, person, session_key, project)

    def evidence(self, item_id: str, *, filters: dict | None = None) -> list[str]:
        """只返回尚可用、归属与记忆相同的证据。老库尚未迁移时没有片段。"""
        with self._store.read() as db:
            if db is None or db.execute("SELECT value FROM schema_meta WHERE key='core_version'").fetchone()[0] == "1":
                return []
            return active_evidence(db, item_id, filters)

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
