"""Forward-only migrations. Call under the memory store's per-library schema lock."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

FUSION_VERSION = 4


def read_version(conn: sqlite3.Connection) -> int:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'").fetchone():
        return 0
    meta = dict(conn.execute("SELECT key, value FROM schema_meta WHERE key IN ('mode', 'core_version', 'fusion_version')"))
    if "core_version" in meta or meta.get("mode", "legacy") != "legacy":
        raise ValueError("此库的模式标记与 legacy 不匹配，请核对数据库和 LINKEE_CORE 配置。")
    return int(meta.get("fusion_version", 0))


def message(version: int) -> str:
    return f"这个库由更新版本的 LinkeeMem 写过（fusion_version={version}），请升级 LinkeeMem 后再写入；读取不受影响。"


def version_at(path: Path) -> int:
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        return read_version(conn)


def backup(path: Path) -> None:
    folder = path.parent
    base = folder.parents[1] if folder.parent.name == "storage" else folder
    root = (base.parent if base.name == "memory" else base) / "backup"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = root / stamp / folder.name / path.name
    destination.parent.mkdir(parents=True, exist_ok=False)
    tmp = destination.with_suffix(".partial")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(tmp)) as copy:
            source.backup(copy)
        tmp.replace(destination)
    finally:
        tmp.unlink(missing_ok=True)
    # Restrict retention to our timestamped backups of this specific database.
    copies = sorted(root.glob("????????T????????????Z/" + folder.name + "/" + path.name))
    for old in copies[:-3]:
        if old.resolve().is_relative_to(root.resolve()) and old.parent.name == folder.name:
            old.unlink(missing_ok=True)


def enterprise(conn: sqlite3.Connection) -> None:
    if "project" not in {row[1] for row in conn.execute("PRAGMA table_info(memory_v2)")}:
        conn.execute("ALTER TABLE memory_v2 ADD COLUMN project TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem2_project ON memory_v2(profile,project,layer)")
    conn.execute("""CREATE TABLE IF NOT EXISTS terms (
        id TEXT PRIMARY KEY, term TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]',
        kind TEXT NOT NULL DEFAULT '', english TEXT NOT NULL DEFAULT '', definition TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL DEFAULT '', pack TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_terms_term ON terms(project,term)")
    conn.execute("""CREATE TABLE IF NOT EXISTS table_acl (
        table_name TEXT PRIMARY KEY, visibility TEXT NOT NULL DEFAULT 'team',
        owner TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)""")


def original_records(conn: sqlite3.Connection) -> None:
    from linkeemem.evidence import migrate_evidence
    from linkeemem.proposals import migrate_proposals

    conn.execute("""CREATE TABLE IF NOT EXISTS records (
        id TEXT PRIMARY KEY, external_id TEXT, source_type TEXT NOT NULL, occurred_at REAL NOT NULL,
        created_at REAL NOT NULL, person TEXT NOT NULL, layer TEXT NOT NULL DEFAULT 'member',
        project TEXT NOT NULL DEFAULT '', device_id TEXT, device_type TEXT, agent TEXT, session_key TEXT,
        text TEXT NOT NULL, data TEXT NOT NULL, anchors TEXT NOT NULL DEFAULT '[]', content_key TEXT NOT NULL,
        terms TEXT, status TEXT NOT NULL DEFAULT 'active', archived_at REAL, expires_at REAL)""")
    for statement in (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_rec_external ON records(person,source_type,external_id) WHERE external_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_rec_content ON records(person,source_type,content_key,occurred_at) WHERE external_id IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_rec_owner ON records(person,layer,project,occurred_at)",
        "CREATE INDEX IF NOT EXISTS idx_rec_session ON records(session_key,occurred_at)",
        "CREATE INDEX IF NOT EXISTS idx_rec_expires ON records(expires_at) WHERE expires_at IS NOT NULL",
        "CREATE TABLE IF NOT EXISTS records_vec (id TEXT PRIMARY KEY,model TEXT,dim INTEGER,vec BLOB NOT NULL,updated_at REAL)",
        "CREATE TRIGGER IF NOT EXISTS records_vec_ad AFTER DELETE ON records BEGIN DELETE FROM records_vec WHERE id=old.id; END",
    ):
        conn.execute(statement)
    try:
        conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS records_fts
            USING fts5(terms,content='records',content_rowid='rowid',tokenize='unicode61')""")
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" not in str(exc).lower():
            raise
    else:
        conn.execute("""CREATE TRIGGER IF NOT EXISTS records_fts_ai AFTER INSERT ON records BEGIN
            INSERT INTO records_fts(rowid,terms) VALUES(new.rowid,new.terms); END""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS records_fts_ad AFTER DELETE ON records BEGIN
            INSERT INTO records_fts(records_fts,rowid,terms) VALUES('delete',old.rowid,old.terms); END""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS records_fts_au AFTER UPDATE OF terms ON records BEGIN
            INSERT INTO records_fts(records_fts,rowid,terms) VALUES('delete',old.rowid,old.terms);
            INSERT INTO records_fts(rowid,terms) VALUES(new.rowid,new.terms); END""")
    migrate_evidence(conn)
    migrate_proposals(conn)


def events(conn: sqlite3.Connection) -> None:
    from linkeemem.events import migrate as migrate_events

    from linkeemem.event_cards import setup_card_index

    migrate_events(conn)
    setup_card_index(conn)


def tidy(conn: sqlite3.Connection) -> None:
    from linkeemem.tidy import migrate_tidy
    migrate_tidy(conn)


STEPS = (enterprise, original_records, events, tidy)


def migrate(conn: sqlite3.Connection) -> None:
    for version, step in enumerate(STEPS, 1):
        if version <= read_version(conn):
            continue
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO schema_meta VALUES ('mode', 'legacy')")
            step(conn)
            conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('fusion_version',?)", (str(version),))


def ensure_library(profile: str) -> Path:
    from linkeemem.auth import _profile_name
    from linkeemem.paths import memory_root
    from .sqlite_store import SQLiteMemoryStore

    if not _profile_name(profile):
        raise ValueError("请提供有效的库名")
    path = memory_root() / "storage" / profile / "memory.db"
    store = SQLiteMemoryStore(db_path=path)
    if store.read_only:
        raise ValueError(store.read_only)
    return path


def require_legacy(path: Path) -> None:
    """Check ownership before opening a legacy database, including first creation."""
    if path.name.lower() == "core.db" or (path.name.lower() == "memory.db" and path.with_name("core.db").exists()):
        raise ValueError("此库已使用 core.db，请设置 LINKEE_CORE=core 并重启，或为 legacy 选择独立的库名。")


def library_error(path: Path) -> str:
    try:
        require_legacy(path)
    except ValueError as exc:
        return str(exc)
    version = version_at(path)
    if version > FUSION_VERSION:
        return message(version)
    if version < FUSION_VERSION and path.with_suffix(".migration-error").exists():
        return "迁移前备份失败，请检查备份目录权限和可用空间。当前库只读。"
    return ""


def read_only_libraries() -> list[str]:
    from linkeemem.paths import memory_root
    libraries = []
    for path in (memory_root() / "storage").glob("*/memory.db"):
        try:
            if library_error(path):
                libraries.append(path.parent.name)
        except (sqlite3.Error, OSError, ValueError):
            libraries.append(path.parent.name)
    return sorted(libraries)
