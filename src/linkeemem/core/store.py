"""每库一个 SQLite 文件。只读操作不建库，写入由同库的线程锁和文件锁串行化。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from weakref import WeakSet, WeakValueDictionary

from filelock import FileLock, Timeout

CORE_VERSION = 7
_LOCKS: WeakValueDictionary[Path, threading.Lock] = WeakValueDictionary()
_GUARD = threading.Lock()


def _write_lock(path: Path) -> threading.Lock:
    with _GUARD:
        return _LOCKS.setdefault(path, threading.Lock())


def _create_v1(db: sqlite3.Connection) -> None:
    # 逐条执行，避免 executescript 隐式提交调用方事务。
    db.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)")
    db.executemany("INSERT INTO schema_meta VALUES (?, ?)", (("mode", "core"), ("core_version", "1")))
    db.execute("""
        CREATE TABLE memories (
            id TEXT PRIMARY KEY NOT NULL, text TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'fact', subject TEXT NOT NULL DEFAULT '',
            person TEXT NOT NULL DEFAULT '', layer TEXT NOT NULL DEFAULT 'member',
            project TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT NULL DEFAULT '',
            valid_from TEXT NOT NULL DEFAULT '', valid_to TEXT NOT NULL DEFAULT '',
            recorded_at TEXT NOT NULL DEFAULT '', superseded_at TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active', supersedes TEXT NOT NULL DEFAULT '',
            superseded_by TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
            source_tier TEXT NOT NULL DEFAULT 'direct', origin TEXT NOT NULL DEFAULT 'agent',
            conflict_group TEXT NOT NULL DEFAULT '', terms TEXT NOT NULL DEFAULT '',
            metadata TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata)),
            updated_at TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT 'profile',
            session_id TEXT NOT NULL DEFAULT '', public_kind TEXT NOT NULL DEFAULT '',
            content_key TEXT NOT NULL DEFAULT '', archived_at TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("CREATE INDEX idx_memories_content ON memories(content_key, status)")


def _segments_v2(db: sqlite3.Connection) -> None:
    from .search_text import create_index

    db.execute("""
        CREATE TABLE sources (
            id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, person TEXT NOT NULL,
            layer TEXT NOT NULL DEFAULT 'member', project TEXT NOT NULL DEFAULT '',
            device_id TEXT NOT NULL DEFAULT '', device_type TEXT NOT NULL DEFAULT '',
            agent TEXT NOT NULL DEFAULT '', session_key TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '', content_hash TEXT NOT NULL DEFAULT '',
            occurred_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '',
            meta TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(meta))
        )
    """)
    db.execute("""
        CREATE TABLE segments (
            id TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
            seq INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL, text TEXT NOT NULL,
            locator TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '', content_key TEXT NOT NULL DEFAULT '',
            terms TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
            archived_at TEXT NOT NULL DEFAULT '', expires_at TEXT NOT NULL DEFAULT '',
            meta TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(meta)), external_id TEXT NOT NULL DEFAULT '',
            UNIQUE(source_id, seq)
        )
    """)
    db.execute("CREATE INDEX idx_segments_key ON segments(kind, content_key, occurred_at)")
    db.execute("CREATE INDEX idx_segments_external ON segments(kind, external_id) WHERE external_id<>''")
    db.execute("""CREATE TRIGGER segments_preserve BEFORE UPDATE OF
        id,source_id,seq,kind,text,locator,occurred_at,created_at,content_key,meta,external_id ON segments
        BEGIN SELECT RAISE(ABORT, '原文片段不可修改，请归档后重新写入'); END""")
    db.execute("""
        CREATE TABLE evidence (
            memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
            segment_id TEXT NOT NULL REFERENCES segments(id), method TEXT NOT NULL DEFAULT 'agent',
            confidence REAL NOT NULL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
            created_at TEXT NOT NULL DEFAULT '', withdrawn_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(memory_id, segment_id)
        )
    """)
    db.execute("CREATE INDEX idx_evidence_segment ON evidence(segment_id, withdrawn_at)")
    db.execute("""CREATE INDEX idx_memories_subject ON memories(person, layer, project, subject, kind)
                  WHERE status='active' AND subject<>''""")
    create_index(db)


def _recall_v3(db: sqlite3.Connection) -> None:
    """补齐旧记忆的检索词和原文锚点。迁移期间只做本地计算。"""
    from .search_text import index_terms

    cursor = db.execute("SELECT rowid, text FROM memories ORDER BY rowid")
    while rows := cursor.fetchmany(500):
        db.executemany("UPDATE memories SET terms=? WHERE rowid=?",
                       ((index_terms(text), row_id) for row_id, text in rows))
    db.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(terms, content='memories', content_rowid='rowid')")
    db.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
    db.execute("""CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
        INSERT INTO memories_fts(rowid,terms) VALUES(new.rowid,new.terms); END""")
    db.execute("""CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
        INSERT INTO memories_fts(memories_fts,rowid,terms) VALUES('delete',old.rowid,old.terms); END""")
    db.execute("""CREATE TRIGGER memories_au AFTER UPDATE OF terms ON memories
        WHEN old.terms IS NOT new.terms BEGIN
        INSERT INTO memories_fts(memories_fts,rowid,terms) VALUES('delete',old.rowid,old.terms);
        INSERT INTO memories_fts(rowid,terms) VALUES(new.rowid,new.terms); END""")
    db.execute("""CREATE TABLE memory_vec (
        id TEXT PRIMARY KEY NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
        model TEXT NOT NULL, dim INTEGER NOT NULL CHECK(dim > 0),
        vec BLOB NOT NULL CHECK(typeof(vec)='blob' AND length(vec)=dim*4), updated_at REAL NOT NULL
    )""")
    db.execute("""CREATE TABLE segment_anchors (
        segment_id TEXT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(kind,value,segment_id)
    ) WITHOUT ROWID""")
    db.execute("CREATE INDEX idx_anchors_segment ON segment_anchors(segment_id)")
    db.execute("""INSERT OR IGNORE INTO segment_anchors(segment_id,kind,value)
        SELECT s.id, json_extract(a.value,'$.kind'), json_extract(a.value,'$.value')
        FROM segments s, json_each(s.meta,'$.anchors') a WHERE json_extract(a.value,'$.kind') <> 'time'""")
    db.execute("""CREATE TRIGGER segments_anchors_ai AFTER INSERT ON segments BEGIN
        INSERT OR IGNORE INTO segment_anchors(segment_id,kind,value)
        SELECT new.id, json_extract(value,'$.kind'), json_extract(value,'$.value')
        FROM json_each(new.meta,'$.anchors') WHERE json_extract(value,'$.kind') <> 'time'; END""")
    db.execute("CREATE INDEX idx_segments_time ON segments(occurred_at) WHERE status='active'")
    db.execute("CREATE INDEX idx_memories_time ON memories(occurred_at) WHERE status='active'")


def _events_v4(db: sqlite3.Connection) -> None:
    """事件表。已有片段按发生时间重放一遍，规则与之后的增量归并相同。"""
    from .events import create, replay

    create(db)
    replay(db)


def _entities_v5(db: sqlite3.Connection) -> None:
    """实体与提及。术语表从这里存进核心库，已有内容在第一次改动术语时重算。"""
    from .entities import create

    create(db)


def _lifecycle_v6(db: sqlite3.Connection) -> None:
    """后台整理、保留期、离职和任务表。旧记忆和片段的归档来源先留空。"""
    db.execute("ALTER TABLE memories ADD COLUMN archived_by TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE segments ADD COLUMN archived_by TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX idx_memories_archived ON memories(archived_at) WHERE status='archived'")
    db.execute("CREATE INDEX idx_segments_archived ON segments(archived_at) WHERE status='archived'")
    db.execute("""CREATE TABLE tidy_proposals (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, layer TEXT NOT NULL,
        person TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '', targets TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}', reason TEXT NOT NULL DEFAULT '', detector TEXT NOT NULL,
        score REAL, created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'open', decided_by TEXT,
        decided_at REAL, decision TEXT)""")
    db.execute("CREATE INDEX idx_tdy_open ON tidy_proposals(status, kind, layer, project, created_at)")
    db.execute("""CREATE TABLE tidy_dismissed_pairs (
        a TEXT NOT NULL, b TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(a, b))""")
    db.execute("""CREATE TABLE tidy_notices (
        proposal TEXT NOT NULL, person TEXT NOT NULL, memory TEXT NOT NULL, result TEXT NOT NULL,
        reason TEXT NOT NULL, shown INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(proposal, person, memory))""")
    db.execute("""CREATE TABLE topic_confirmations (
        digest TEXT PRIMARY KEY NOT NULL, person TEXT NOT NULL, expires_at REAL NOT NULL, ids TEXT NOT NULL)""")
    db.execute("""CREATE TABLE departure_log (
        person TEXT PRIMARY KEY NOT NULL, departed_at REAL NOT NULL, purge_at REAL NOT NULL, status TEXT NOT NULL)""")
    db.execute("""CREATE TABLE withdrawn_sources (
        memory_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, PRIMARY KEY(memory_id, kind, ref))""")
    db.execute("""CREATE TABLE jobs (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX idx_jobs_status ON jobs(status, kind, created_at)")
    db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)")
    db.execute("""CREATE TRIGGER evidence_withdrawn AFTER UPDATE OF withdrawn_at ON evidence
        WHEN OLD.withdrawn_at='' AND NEW.withdrawn_at<>'' BEGIN
        INSERT OR IGNORE INTO withdrawn_sources(memory_id, kind, ref) VALUES(NEW.memory_id, 'segment', NEW.segment_id);
    END""")
    db.execute("INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('tidy_lease', '{\"holder\":\"\",\"expires_at\":0}')")


def _recall_count_v7(db: sqlite3.Connection) -> None:
    """召回计数和最近一次召回时间。旧记忆从零开始，不补算历史。"""
    db.execute("ALTER TABLE memories ADD COLUMN recall_count INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE memories ADD COLUMN last_recalled_at TEXT NOT NULL DEFAULT ''")


def _backup(db: sqlite3.Connection, path: Path, version: int) -> None:
    """备份包含 WAL 中的已提交内容。备份完成后才启动版本变更事务。"""
    folder = path.parent
    base = folder.parents[1] if folder.parent.name == "storage" else folder
    root = (base.parent if base.name == "memory" else base) / "backup"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = root / f"{stamp}-core-v{version}" / folder.name / path.name
    try:
        destination.parent.mkdir(parents=True, exist_ok=False)
        with TemporaryDirectory(dir=destination.parent) as tmp:
            staged = Path(tmp) / path.name
            with closing(sqlite3.connect(staged)) as copy:
                db.backup(copy)
                if _version(copy) != version or copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("核心库备份校验失败，未升级。请检查库文件和磁盘空间。")
            staged.replace(destination)
    except (sqlite3.Error, OSError) as exc:
        raise ValueError("核心库备份失败，未升级。请检查备份目录权限和磁盘空间。") from exc


def _migrate(db: sqlite3.Connection, version: int) -> None:
    for target, step in enumerate((_create_v1, _segments_v2, _recall_v3, _events_v4, _entities_v5,
                                   _lifecycle_v6, _recall_count_v7), 1):
        if target > version:
            step(db)
            db.execute("UPDATE schema_meta SET value=? WHERE key='core_version'", (str(target),))


def _version(db: sqlite3.Connection) -> int:
    try:
        meta = dict(db.execute("SELECT key, value FROM schema_meta WHERE key IN ('mode','core_version')"))
        if meta.get("mode") != "core":
            raise ValueError("core.db 未标记为核心模式 mode=core，请核对库目录和引擎配置。")
        raw = meta.get("core_version")
        if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal() or raw.startswith("0"):
            raise ValueError("core.db 的 core_version 缺失或无效，请检查备份。")
        # 允许新版本追加字段，但旧接口依赖的列必须仍可读取。
        db.execute("""SELECT id,text,kind,subject,person,layer,project,occurred_at,valid_from,valid_to,
            recorded_at,superseded_at,status,supersedes,superseded_by,confidence,source_tier,origin,
            conflict_group,terms,metadata,updated_at,scope,session_id,public_kind,content_key,archived_at
            FROM memories LIMIT 0""")
        version = int(raw)
        if version >= 2:
            db.execute("SELECT id, person, layer, project, session_key FROM sources LIMIT 0")
            db.execute("SELECT id, source_id, status, expires_at, text, meta, terms FROM segments LIMIT 0")
            db.execute("SELECT memory_id, segment_id, withdrawn_at FROM evidence LIMIT 0")
        if version >= 3:
            db.execute("SELECT id, model, dim, vec FROM memory_vec LIMIT 0")
            db.execute("SELECT segment_id, kind, value FROM segment_anchors LIMIT 0")
        if version >= 4:
            db.execute("SELECT id, person, layer, project, start_at, end_at, member_count, status FROM events LIMIT 0")
            db.execute("SELECT person, key_kind, key_value, event_id FROM event_keys LIMIT 0")
            db.execute("SELECT event_id, segment_id, revoked_at FROM event_segments LIMIT 0")
        if version >= 5:
            db.execute("SELECT id, name, kind, aliases, project FROM entities LIMIT 0")
            db.execute("SELECT entity_id, segment_id, method FROM mentions LIMIT 0")
        if version >= 6:
            db.execute("SELECT archived_by FROM memories LIMIT 0")
            db.execute("SELECT archived_by FROM segments LIMIT 0")
            db.execute("SELECT id, kind, targets, status FROM tidy_proposals LIMIT 0")
            db.execute("SELECT id, kind, status FROM jobs LIMIT 0")
            db.execute("SELECT person, purge_at, status FROM departure_log LIMIT 0")
        if version >= 7:
            db.execute("SELECT recall_count, last_recalled_at FROM memories LIMIT 0")
        return version
    except sqlite3.DatabaseError as exc:
        raise ValueError("core.db 已损坏或不是兼容的核心库，请核对目录或从备份恢复。") from exc


class _InitialConnection(sqlite3.Connection):
    """首写结束时主动释放未取完的游标，避免 SQLite 推迟关闭并保留未合入主文件的 WAL。"""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._pending: WeakSet[sqlite3.Cursor] = WeakSet()

    def cursor(self, factory: type[sqlite3.Cursor] = sqlite3.Cursor) -> sqlite3.Cursor:
        cursor = super().cursor(factory)
        self._pending.add(cursor)
        return cursor

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        return self.cursor().execute(sql, parameters)

    def close(self) -> None:
        for cursor in self._pending:
            cursor.close()
        super().close()


def _connect(path: Path, mode: str) -> sqlite3.Connection:
    try:
        db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True,
                             factory=_InitialConnection if mode == "rwc" else sqlite3.Connection)
    except sqlite3.Error as exc:
        raise ValueError("无法打开 core.db，请检查库目录和文件权限。") from exc
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def _target(path: Path) -> Iterator[Path]:
    if path.exists():
        yield path
        return
    # 首次写入中途失败时不留下半成品。发布前读者仍看到空库。
    with TemporaryDirectory(dir=path.parent, prefix=".core-") as folder:
        staged = Path(folder) / path.name
        yield staged
        if staged.with_name(staged.name + "-wal").exists():
            raise ValueError("核心库初次写入未完成，请关闭占用的连接后重试。")
        staged.replace(path)


class Store:
    """懒打开单个库，每个上下文独占一条连接，时间字段由调用方传 UTC ISO 8601 文本。"""

    def __init__(self, path: Path):
        # 并发首写时目录可能尚未建好，Windows 的 resolve() 会偶尔返回带设备前缀的 URI。
        self.path = Path(os.path.abspath(path))

    def version(self) -> int:
        """供健康检查读取磁盘版本，不创建核心库。"""
        if not self.path.exists():
            return 0
        with closing(_connect(self.path, "ro")) as db:
            return _version(db)

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection | None]:
        if not self.path.exists():
            if self.path.with_name("memory.db").exists():
                raise ValueError("该库已有旧版 memory.db，请切回 legacy 模式读取。")
            yield None
            return
        with closing(_connect(self.path, "ro")) as db, db:
            db.execute("BEGIN")
            _version(db)
            yield db

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        from linkeemem.request_trace import span

        self.path.parent.mkdir(parents=True, exist_ok=True)
        legacy = self.path.with_name("memory.db")
        # 和旧引擎共用建库锁。检查旧库、首次建库和发布都必须在文件锁内。
        # 只有请求追踪开启时 span 才记录，排队等待和持锁时长会显示在追踪页里。
        guard = _write_lock(self.path)
        acquired = False
        try:
            with span("store.write.wait", "io"):
                guard.acquire()
                acquired = True
                try:
                    lock = FileLock(f"{legacy}.schema.lock", timeout=30).acquire()
                except Timeout as exc:
                    raise ValueError("等待核心库写锁超时，请稍后重试。") from exc
            with lock:
                if legacy.exists():
                    raise ValueError("该库已有旧版 memory.db，请使用 legacy 模式或另选空库。")
                with span("store.write.hold", "io"):
                    with _target(self.path) as path, closing(_connect(path, "rw" if path == self.path else "rwc")) as db, db:
                        version = 0
                        if path == self.path:
                            version = _version(db)
                            if version > CORE_VERSION:
                                raise ValueError(f"core_version={version} 高于当前版本，只能读取，请升级后再写入。")
                            if version < CORE_VERSION:
                                _backup(db, path, version)
                        db.execute("PRAGMA foreign_keys=ON")
                        db.execute("PRAGMA journal_mode=WAL")
                        db.execute("PRAGMA synchronous=NORMAL")
                        db.execute("BEGIN IMMEDIATE")
                        if version < CORE_VERSION:
                            _migrate(db, version)
                        yield db
        finally:
            if acquired:
                guard.release()
