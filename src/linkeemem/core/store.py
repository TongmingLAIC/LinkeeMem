"""每库一个 SQLite 文件。只读操作不建库，写入由同库的线程锁和文件锁串行化。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from weakref import WeakSet, WeakValueDictionary

from filelock import FileLock, Timeout

CORE_VERSION = 1
_LOCKS: WeakValueDictionary[Path, threading.Lock] = WeakValueDictionary()
_GUARD = threading.Lock()


def _write_lock(path: Path) -> threading.Lock:
    with _GUARD:
        return _LOCKS.setdefault(path, threading.Lock())


def _create(db: sqlite3.Connection) -> None:
    # 逐条执行，避免 executescript 隐式提交调用方事务。
    db.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)")
    db.executemany("INSERT INTO schema_meta VALUES (?, ?)", (("mode", "core"), ("core_version", str(CORE_VERSION))))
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
        return int(raw)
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        legacy = self.path.with_name("memory.db")
        # 和旧引擎共用建库锁。检查旧库、首次建库和发布都必须在文件锁内。
        with _write_lock(self.path):
            try:
                lock = FileLock(f"{legacy}.schema.lock", timeout=30).acquire()
            except Timeout as exc:
                raise ValueError("等待核心库写锁超时，请稍后重试。") from exc
            with lock:
                if legacy.exists():
                    raise ValueError("该库已有旧版 memory.db，请使用 legacy 模式或另选空库。")
                with _target(self.path) as path, closing(_connect(path, "rw" if path == self.path else "rwc")) as db, db:
                    if path == self.path:
                        version = _version(db)
                        if version > CORE_VERSION:
                            raise ValueError(f"core_version={version} 高于当前版本，只能读取，请升级后再写入。")
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA synchronous=NORMAL")
                    db.execute("BEGIN IMMEDIATE")
                    if path != self.path:
                        _create(db)
                    yield db
