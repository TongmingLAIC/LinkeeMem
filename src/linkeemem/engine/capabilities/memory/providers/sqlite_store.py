# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""SQLite-backed long-term memory: keyword recall, optional vector recall, and their fusion.

Tables:
    memory_v2   one row per memory: scope, profile, session, kind, status,
                content, metadata (JSON), created_at (write time), occurred_at
                (event time), person and layer (owner, for SQL filtering),
                content_key (exact-duplicate key) and terms (search terms).
    memory_fts  FTS5 index over ``terms``, kept in sync by triggers.
    memory_vec  one vector per memory and the model that produced it.

Recall:
    keyword     BM25 over memory_fts; a memory must contain a minimum share
                of the query terms (LINKEE_RECALL_MIN_COVERAGE).
    vector      cosine similarity against vectors of the configured model;
                a memory must reach LINKEE_RECALL_MIN_SIMILARITY.
    fusion      reciprocal rank fusion of both lists when vectors are
                available; otherwise keyword results alone.
    exact       normalized-content lookup used by duplicate checks.

Vectors are optional and never block a write: a memory is stored first,
then embedded within LINKEE_MEMORY_EMBED_TIMEOUT seconds; if that fails it
stays keyword-only until ``backfill_vectors`` runs. Vector search scans the
filtered rows with numpy, which is fine for tens of thousands of memories.

Older databases are upgraded in place on open: missing columns are added
and filled, the FTS index is built, and a legacy ``memory`` table is copied
into ``memory_v2``.
"""
from __future__ import annotations

from linkeemem.terms import vocabulary

import asyncio
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Sequence

import numpy as np
from filelock import FileLock

from linkeemem.engine.core.errors import CapabilityError
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.protocols import EmbeddingProvider, MemoryItem
from linkeemem.engine.core.registry import memory_registry
from linkeemem.engine.capabilities.memory.expansion import expansion_query, fuse_expanded
from linkeemem.engine.capabilities.memory.record_ann import RecordIndex
from linkeemem.engine.capabilities.memory.search_text import (
    content_key,
    fts_match,
    index_terms,
    query_terms,
)
from linkeemem.engine.timing import report_event

from linkeemem.request_trace import timed

_log = get_logger("memory.sqlite")

# How long opening a connection keeps trying the journal-mode switch while another connection
# is still setting up the same new library (see SQLiteMemoryStore._conn).
WAL_RETRY_SECONDS = 0.05
WAL_ATTEMPTS = 100
# The schema pass looks at what is there and then adds columns and indexes. Two first calls on
# one new library did that at the same time and the second failed with "duplicate column name".
# So one pass at a time per library, across threads and across processes. Once this process has
# brought a library up to date, later opens find everything in place and take no lock.
SCHEMA_LOCK_TIMEOUT_S = 30.0
_ready_libraries: set[str] = set()
_schema_locks: dict[str, threading.Lock] = {}
_schema_locks_guard = threading.Lock()


def _schema_lock(path: Path) -> threading.Lock:
    with _schema_locks_guard:
        return _schema_locks.setdefault(str(path), threading.Lock())

Scope = Literal["global", "profile", "session"]
Kind = Literal["preference", "decision", "workflow", "summary", "experience", "skill", "fact"]


# ----------------------------------------------------------------- helpers

DEFAULT_MIN_COVERAGE = 0.2
DEFAULT_MIN_SIMILARITY = 0.4
DEFAULT_EMBED_TIMEOUT_S = 5.0
# Reciprocal rank fusion constant, as in Cormack et al. (2009) and most hybrid search engines.
RRF_K = 60
_COLUMNS = (
    "m.id, m.scope, m.profile, m.session_id, m.kind, m.status, m.content, m.metadata, "
    "m.embedding, m.created_at, m.updated_at, m.archived_at, m.occurred_at, "
    "m.recall_count, m.last_recalled_at"
)
# Positions after _COLUMNS in keyword-recall rows.
_TERMS = 15
_STRENGTH = 16


def min_coverage() -> float:
    """Share of the query's terms a memory must contain to be returned by keyword recall."""
    raw = os.environ.get("LINKEE_RECALL_MIN_COVERAGE", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_MIN_COVERAGE
    except ValueError:
        value = DEFAULT_MIN_COVERAGE
    return min(max(value, 0.0), 1.0)


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return min(max(value, low), high)


def min_similarity() -> float:
    """Cosine similarity a memory needs to be returned by vector recall alone."""
    return _env_float("LINKEE_RECALL_MIN_SIMILARITY", DEFAULT_MIN_SIMILARITY, -1.0, 1.0)


def embed_timeout() -> float:
    """Seconds one embedding request may take during save or recall before it is skipped."""
    return _env_float("LINKEE_MEMORY_EMBED_TIMEOUT", DEFAULT_EMBED_TIMEOUT_S, 0.1, 120.0)


def _model_name(embedding: Any) -> str:
    """Identifies which model produced a vector, so vectors of another model are never compared."""
    model = getattr(embedding, "model", None) or getattr(embedding, "_model", None) or ""
    return f"{getattr(embedding, 'name', type(embedding).__name__)}:{model}"


def _load_meta(meta_json: str | None) -> dict[str, Any]:
    try:
        meta = json.loads(meta_json) if meta_json else {}
    except json.JSONDecodeError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _owner(meta: dict[str, Any]) -> tuple[str | None, str]:
    """Person and layer stored as columns so recall can filter on them in SQL."""
    person = str(meta.get("person") or meta.get("agent") or "").strip() or None
    layer = str(meta.get("layer") or "member").strip() or "member"
    return person, layer


def _device_columns(meta: dict[str, Any]) -> tuple[str | None, str | None]:
    """Device id and type stored as columns so recall and admin views can filter in SQL."""
    raw = meta.get("device")
    if isinstance(raw, dict):
        did = str(raw.get("id") or "").strip() or None
        dtype = str(raw.get("type") or "").strip() or None
        return did, dtype
    did = str(meta.get("deviceId") or meta.get("device_id") or "").strip() or None
    dtype = str(meta.get("deviceType") or meta.get("device_type") or "").strip() or None
    return did, dtype


def outside_validity(meta: dict[str, Any], now: datetime) -> bool:
    """Only defer alternatives with an explicit, well-formed validity window."""
    if not (meta.get("validFrom") and meta.get("validTo")):
        return False
    try:
        return not datetime.fromisoformat(meta["validFrom"]) <= now <= datetime.fromisoformat(meta["validTo"])
    except (TypeError, ValueError):
        return False


def _occurred(meta: dict[str, Any], default: float) -> float:
    """When the remembered event happened, from ``metadata.occurredAt``; the write time otherwise.

    Accepts epoch seconds or ISO 8601. Text without a timezone is read as UTC.
    """
    value = meta.get("occurredAt")
    if isinstance(value, bool) or value in (None, ""):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return default
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


ORIGINS = ("agent", "model", "import")
# The most memories one brief returns, whatever limit the caller asks for.
MAX_BRIEF_ITEMS = 50


def _origin(meta: dict[str, Any]) -> str:
    """Where a memory came from, stored as a column so recall can filter on it in SQL.

    memory_port sets ``origin`` by the path that writes. A record without one was
    written straight to the store, which is what an agent's own save amounts to.
    """
    value = str(meta.get("origin") or "").strip()
    return value if value in ORIGINS else "agent"


def _legacy_origin(kind: str, layer: str, meta: dict[str, Any]) -> str:
    """The origin of a memory written before origins were recorded, read off what it carries.

    A fact or preference the background model drew from a document or a conversation has
    ``source=dream``; an imported conversation has ``source=conversation`` and the user's own
    words ``role=user``. Experiences and team summaries are always a model's output.
    """
    source = str(meta.get("source") or "")
    if source == "dream":
        return "model"
    if source == "conversation" or str(meta.get("role") or "") == "user":
        return "import"
    if kind == "experience" or (layer == "team" and isinstance(meta.get("people"), list)):
        return "model"
    return "agent"


def _row_to_item(row: tuple, *, score: float = 0.0, match_source: str = "") -> MemoryItem:
    rid, scope, profile, session_id, kind, status, content, meta_json, _emb, created_at, _updated, _archived, occurred_at = row[:13]
    try:
        meta = json.loads(meta_json) if meta_json else {}
    except json.JSONDecodeError:
        meta = {}
    # The two counters are the last columns of _COLUMNS, behind any terms or score columns.
    recall_count = 0
    last_recalled_at = None
    if len(row) >= 15:
        try:
            recall_count = int(row[13] or 0)
        except (TypeError, ValueError):
            recall_count = 0
        try:
            last_recalled_at = float(row[14]) if row[14] is not None else None
        except (TypeError, ValueError):
            last_recalled_at = None
    return MemoryItem(
        id=rid,
        scope=scope,
        profile=profile,
        session_id=session_id,
        kind=kind,
        status=status,
        content=content,
        score=score,
        metadata=meta,
        created_at=str(created_at),
        occurred_at=str(occurred_at if occurred_at is not None else created_at),
        match_source=match_source,
        recall_count=recall_count,
        last_recalled_at=last_recalled_at,
    )


# ----------------------------------------------------------------- store


@memory_registry.register("sqlite")
class SQLiteMemoryStore:
    """Embedding-aware, scope-typed memory store in a single local SQLite file."""

    _table = "memory_v2"
    _vec_table = "memory_vec"
    _fts_table = "memory_fts"
    _columns = _COLUMNS

    def __init__(
        self,
        *,
        dsn: str | None = None,
        db_path: str | Path | None = None,
        embedding: EmbeddingProvider | None = None,
    ) -> None:
        if dsn and not db_path:
            if dsn.startswith("sqlite:///"):
                db_path = dsn[len("sqlite:///"):]
            else:
                db_path = dsn
        if not db_path:
            raise CapabilityError("memory", "sqlite memory store needs db_path or dsn")
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._embedding = embedding
        self._model = _model_name(embedding) if embedding is not None else ""
        self._fts = False
        self.read_only = ""
        self._init_schema()

    async def aclose(self) -> None:
        close = getattr(self._embedding, "aclose", None)
        if callable(close):
            await close()

    # ------------------------------------------------------------- schema

    @timed("db.connect")
    def _conn(self) -> sqlite3.Connection:
        if getattr(self, "read_only", ""):
            return sqlite3.connect(self._path.resolve().as_uri()+"?mode=ro", uri=True)
        conn = sqlite3.connect(str(self._path))
        # Switching the journal mode needs the file to itself, and unlike other writes SQLite does not
        # make this statement wait: two first calls on a new library at once, one of them came back
        # with "database is locked". Give it a moment; once the library is in WAL mode this returns at once.
        for attempt in range(WAL_ATTEMPTS):
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == WAL_ATTEMPTS - 1:
                    raise
                time.sleep(WAL_RETRY_SECONDS)
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @timed("db.schema")
    def _init_schema(self) -> None:
        started = time.perf_counter()
        try:
            from . import migrations

            migrations.require_legacy(self._path)
            version = migrations.version_at(self._path)
            if version > migrations.FUSION_VERSION:
                self.read_only = migrations.message(version)
                return
            key = str(self._path)
            if key in _ready_libraries and version == migrations.FUSION_VERSION:
                self._init_schema_inner()
                return
            with _schema_lock(self._path), FileLock(f"{self._path}.schema.lock", timeout=SCHEMA_LOCK_TIMEOUT_S):
                migrations.require_legacy(self._path)
                version = migrations.version_at(self._path)
                if version > migrations.FUSION_VERSION:
                    self.read_only = migrations.message(version)
                    return
                marker = self._path.with_suffix(".migration-error")
                if version < migrations.FUSION_VERSION and self._path.exists() and self._path.stat().st_size:
                    try:
                        migrations.backup(self._path)
                    except (OSError, sqlite3.Error):
                        self.read_only = "迁移前备份失败，请检查备份目录权限和可用空间。当前库只读。"
                        try:
                            marker.touch()
                        except OSError:
                            pass
                        return
                self._init_schema_inner()
                if version < migrations.FUSION_VERSION:
                    with closing(self._conn()) as conn:
                        migrations.migrate(conn)
                marker.unlink(missing_ok=True)
            _ready_libraries.add(key)
        finally:
            # Every tool call opens a fresh store, so a schema pass that
            # touches many rows shows up as steady write slowdown.
            report_event("store_schema_open", (time.perf_counter() - started) * 1000)

    def _init_schema_inner(self) -> None:
        with closing(self._conn()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_v2 (
                    id          TEXT PRIMARY KEY,
                    scope       TEXT NOT NULL CHECK(scope IN ('global','profile','session')),
                    profile     TEXT,
                    session_id  TEXT,
                    kind        TEXT NOT NULL DEFAULT 'fact',
                    status      TEXT NOT NULL DEFAULT 'active',
                    content     TEXT NOT NULL,
                    metadata    TEXT,
                    embedding   BLOB,
                    created_at  REAL NOT NULL,
                    updated_at  REAL NOT NULL,
                    archived_at REAL
                );
                """
            )
            # Partial indexes: cheap and selective for the active slice we
            # always recall against.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem2_scope_profile "
                "ON memory_v2(scope, profile) WHERE status='active'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem2_scope_session "
                "ON memory_v2(scope, session_id) WHERE status='active'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem2_scope_global "
                "ON memory_v2(scope) WHERE status='active' AND scope='global'"
            )
            self._migrate_v1_if_needed(conn)
            self._fts = self._upgrade_search_schema(conn)
            # Approving an experience used to rewrite only metadata.layer. Bring
            # the column back in step so that filters see the same layer. Only
            # experiences can change layer after they are written, and the
            # index above keeps this off the table scan.
            conn.execute(
                "UPDATE memory_v2 SET layer='team' "
                "WHERE kind='experience' AND layer IS NOT 'team' AND json_extract(metadata,'$.layer')='team'"
            )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_vec (
                    id         TEXT PRIMARY KEY,
                    model      TEXT NOT NULL,
                    dim        INTEGER NOT NULL,
                    vec        BLOB NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS memory_vec_ad AFTER DELETE ON memory_v2 BEGIN
                    DELETE FROM memory_vec WHERE id = old.id;
                END;
                """
            )

    def _upgrade_search_schema(self, conn: sqlite3.Connection) -> bool:
        """Add the search columns and the FTS5 index; return whether FTS5 is available.

        Safe to run on every start and on databases written by older versions:
        missing columns are added, rows without search terms are filled in,
        and a newly created index is built from the existing rows.
        """
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_v2)")}
        for column in ("person", "layer", "content_key", "terms", "device_id", "device_type"):
            if column not in columns:
                conn.execute(f"ALTER TABLE memory_v2 ADD COLUMN {column} TEXT")
        if "occurred_at" not in columns:
            conn.execute("ALTER TABLE memory_v2 ADD COLUMN occurred_at REAL")
        if "recall_count" not in columns:
            conn.execute("ALTER TABLE memory_v2 ADD COLUMN recall_count INTEGER NOT NULL DEFAULT 0")
        if "last_recalled_at" not in columns:
            conn.execute("ALTER TABLE memory_v2 ADD COLUMN last_recalled_at REAL")
        if "origin" not in columns:
            conn.execute("ALTER TABLE memory_v2 ADD COLUMN origin TEXT NOT NULL DEFAULT ''")
        from linkeemem.device import ensure_devices_table

        ensure_devices_table(conn)
        # The backfill scans below re-run on every store open (a fresh plane is
        # built per tool call), so they must stay cheap on large databases:
        # these partial indexes keep them O(log n) once every legacy row is
        # filled, because new writes always populate both columns and the
        # indexes stay empty.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_occurred_null "
            "ON memory_v2(id) WHERE occurred_at IS NULL"
        )
        for item_id, meta_json, created in conn.execute(
            "SELECT id, metadata, created_at FROM memory_v2 WHERE occurred_at IS NULL"
        ).fetchall():
            conn.execute(
                "UPDATE memory_v2 SET occurred_at=? WHERE id=?",
                (_occurred(_load_meta(meta_json), created), item_id),
            )
        # Same arrangement for origins: every write sets one, so after the rows an earlier version
        # left behind are filled in, this index stays empty and the scan finds nothing.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_origin_empty "
            "ON memory_v2(id) WHERE origin=''"
        )
        unoriginated = conn.execute(
            "SELECT id, kind, layer, metadata FROM memory_v2 WHERE origin=''"
        ).fetchall()
        for item_id, kind, _layer, meta_json in unoriginated:
            meta = _load_meta(meta_json)
            # The layer column of a very old row is only filled further down, so read it off the metadata.
            origin = _legacy_origin(str(kind or ""), _owner(meta)[1], meta)
            try:
                raw: Any = json.loads(meta_json) if meta_json else None
            except (TypeError, ValueError):
                raw = None  # not JSON: leave the text as it is and only set the column
            if isinstance(raw, dict):
                # Also written into the metadata, where recall results and the admin platform read it.
                raw["origin"] = origin
                conn.execute(
                    "UPDATE memory_v2 SET origin=?, metadata=? WHERE id=?",
                    (origin, json.dumps(raw, ensure_ascii=False), item_id),
                )
            else:
                conn.execute("UPDATE memory_v2 SET origin=? WHERE id=?", (origin, item_id))
        if unoriginated:
            _log.info("memory_origin_backfill", extra={"rows": len(unoriginated)})
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_owner "
            "ON memory_v2(profile, person, layer) WHERE status='active'"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_device "
            "ON memory_v2(profile, device_id, device_type) WHERE status='active'"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_content_key "
            "ON memory_v2(content_key) WHERE status='active'"
        )
        # Lets the repair in _init_schema find approved experiences without scanning the table.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_experience_layer "
            "ON memory_v2(layer) WHERE kind='experience'"
        )
        # Same reason as idx_mem2_occurred_null above: the pending-terms scan
        # re-runs on every open, and the index keeps it off the table rows.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_terms_null "
            "ON memory_v2(id) WHERE terms IS NULL"
        )
        # Fill derived columns before the FTS triggers exist, so the index is
        # built once from final values instead of updated row by row.
        had_fts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_fts'"
        ).fetchone() is not None
        pending = conn.execute("SELECT id, content, metadata FROM memory_v2 WHERE terms IS NULL").fetchall()
        for item_id, content, meta_json in pending:
            person, layer = _owner(_load_meta(meta_json))
            conn.execute(
                "UPDATE memory_v2 SET person=?, layer=?, content_key=?, terms=? WHERE id=?",
                (person, layer, content_key(content or ""), index_terms(content or ""), item_id),
            )
        if pending:
            _log.info("memory_search_backfill", extra={"rows": len(pending)})
        try:
            conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    terms, content='memory_v2', content_rowid='rowid', tokenize='unicode61'
                );
                CREATE TRIGGER IF NOT EXISTS memory_fts_ai AFTER INSERT ON memory_v2 BEGIN
                    INSERT INTO memory_fts(rowid, terms) VALUES (new.rowid, new.terms);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_fts_ad AFTER DELETE ON memory_v2 BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, terms) VALUES ('delete', old.rowid, old.terms);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_fts_au AFTER UPDATE OF terms ON memory_v2 BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, terms) VALUES ('delete', old.rowid, old.terms);
                    INSERT INTO memory_fts(rowid, terms) VALUES (new.rowid, new.terms);
                END;
                """
            )
        except sqlite3.OperationalError as exc:
            # SQLite built without FTS5: recall scans the filtered rows instead.
            _log.warning("memory_fts_unavailable", extra={"err": repr(exc)})
            return False
        if not had_fts:
            conn.execute("INSERT INTO memory_fts(memory_fts) VALUES ('rebuild')")
        return True

    def _migrate_v1_if_needed(self, conn: sqlite3.Connection) -> None:
        """Copy rows from the legacy ``memory`` table into ``memory_v2``.

        Old rows had a single ``namespace`` field; we map every legacy row to
        ``scope='profile', profile=<namespace>``. This is conservative — it
        keeps the data accessible without claiming false isolation properties.
        """
        # Does the old table exist?
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memory'"
        )
        if cur.fetchone() is None:
            return

        # Anything to migrate?
        cur = conn.execute("SELECT count(*) FROM memory")
        old_count = int(cur.fetchone()[0])
        if old_count == 0:
            conn.execute("DROP TABLE memory")
            return

        cur = conn.execute("SELECT count(*) FROM memory_v2")
        new_count = int(cur.fetchone()[0])
        if new_count > 0:
            # Already migrated; leave the old table for inspection.
            return

        _log.info("memory_v1_migration_start", extra={"rows": old_count})
        cur = conn.execute(
            "SELECT id, namespace, content, metadata, embedding, created_at FROM memory"
        )
        rows = cur.fetchall()
        ts = time.time()
        for rid, namespace, content, meta_json, emb, created_at in rows:
            conn.execute(
                "INSERT OR IGNORE INTO memory_v2 ("
                "id, scope, profile, session_id, kind, status, content, metadata, "
                "embedding, created_at, updated_at, archived_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    rid,
                    "profile",
                    namespace,
                    None,
                    "fact",
                    "active",
                    content,
                    meta_json,
                    emb,
                    created_at,
                    ts,
                ),
            )
        _log.info("memory_v1_migration_done", extra={"rows": old_count})
        # Drop the legacy table after a successful migration. Keep behavior
        # predictable: we don't want lingering "ghost" data in two places.
        conn.execute("DROP TABLE memory")

    # ------------------------------------------------------------- save

    @timed("memory.store_save")
    async def save(
        self,
        content: str,
        *,
        scope: Scope = "profile",
        profile: str | None = None,
        session_id: str | None = None,
        kind: Kind = "fact",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        if scope == "profile" and not profile:
            raise CapabilityError("memory", "scope='profile' requires profile= argument")
        if scope == "session" and not session_id:
            raise CapabilityError("memory", "scope='session' requires session_id= argument")

        item_id = uuid.uuid4().hex
        ts = time.time()
        meta = dict(metadata or {})
        from linkeemem.evidence import pending_evidence
        evidence = next(iter(pending_evidence.get()), [])
        meta["origin"] = _origin(meta)
        meta_json = json.dumps(meta, ensure_ascii=False)
        person, layer = _owner(metadata or {})
        device_id, device_type = _device_columns(metadata or {})
        occurred = _occurred(metadata or {}, ts)

        if self.read_only:
            raise ValueError(self.read_only)
        @timed("db.write_transaction")
        def _run() -> None:
            with closing(self._conn()) as conn, conn:
                conn.execute(
                    "INSERT INTO memory_v2 ("
                    "id, scope, profile, session_id, kind, status, content, metadata, "
                    "embedding, created_at, updated_at, archived_at, person, layer, content_key, terms, occurred_at, "
                    "device_id, device_type, origin, project"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?)",
                    (
                        item_id,
                        scope,
                        profile if scope == "profile" else None,
                        session_id if scope == "session" else None,
                        kind,
                        "active",
                        content,
                        meta_json,
                        None,
                        ts,
                        ts,
                        person,
                        layer,
                        content_key(content),
                        index_terms(content, vocabulary(self._path, str(meta.get("project") or ""))),
                        occurred,
                        device_id,
                        device_type,
                        _origin(metadata or {}),
                        str(meta.get("project") or ""),
                    ),
                )
                if evidence:
                    from linkeemem.evidence import insert_evidence
                    insert_evidence(conn, item_id, evidence, ts)

        await asyncio.to_thread(_run)
        await self._add_vector(item_id, content)
        return item_id

    @timed("memory.vector_write")
    async def _add_vector(self, item_id: str, content: str) -> bool:
        """Embed one saved memory; on failure or timeout keep it keyword-only for a later backfill."""
        if self._embedding is None or not content.strip():
            return False
        try:
            vectors = await asyncio.wait_for(self._embedding.embed_texts([content]), embed_timeout())
        except Exception as exc:  # noqa: BLE001 - any provider failure leaves the memory keyword-only
            _log.warning("memory_vector_skipped", extra={"id": item_id, "err": type(exc).__name__})
            return False
        await asyncio.to_thread(self._put_vectors, [(item_id, vectors[0])])
        return True

    @timed("db.vector_write")
    def _put_vectors(self, pairs: list[tuple[str, list[float]]]) -> None:
        now = time.time()
        with closing(self._conn()) as conn, conn:
            conn.executemany(
                f"INSERT OR REPLACE INTO {self._vec_table} (id, model, dim, vec, updated_at) "
                f"SELECT ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM {self._table} WHERE id=?)",
                [
                    (item_id, self._model, len(vec), np.asarray(vec, dtype=np.float32).tobytes(), now, item_id)
                    for item_id, vec in pairs
                ],
            )

    @timed("memory.store_save_batch")
    async def save_many(
        self,
        rows: Sequence[tuple[str, Kind, dict[str, Any] | None]],
        *,
        scope: Scope = "profile",
        profile: str | None = None,
        session_id: str | None = None,
    ) -> list[str]:
        """Save many memories in one transaction and one embedding call.

        Rows are (content, kind, metadata) tuples sharing scope, profile and
        session. Embedding providers batch internally (LocalOnnx runs ~32
        texts per session), so one embed_texts call over all contents turns
        a per-save constant into an amortised one; if it fails or times out,
        every row stays keyword-only, exactly like a single save.
        """
        if scope == "profile" and not profile:
            raise CapabilityError("memory", "scope='profile' requires profile= argument")
        if scope == "session" and not session_id:
            raise CapabilityError("memory", "scope='session' requires session_id= argument")

        if self.read_only:
            raise ValueError(self.read_only)
        item_ids = [uuid.uuid4().hex for _ in rows]
        ts = time.time()
        payload = []
        from linkeemem.evidence import pending_evidence
        evidence_by_id = dict(zip(item_ids, pending_evidence.get()))
        for item_id, (content, kind, metadata) in zip(item_ids, rows):
            meta = dict(metadata or {})
            meta["origin"] = _origin(meta)
            meta_json = json.dumps(meta, ensure_ascii=False)
            person, layer = _owner(metadata or {})
            device_id, device_type = _device_columns(metadata or {})
            payload.append(
                (
                    item_id,
                    scope,
                    profile if scope == "profile" else None,
                    session_id if scope == "session" else None,
                    kind,
                    "active",
                    content,
                    meta_json,
                    None,
                    ts,
                    ts,
                    person,
                    layer,
                    content_key(content),
                    index_terms(content, vocabulary(self._path, str(meta.get("project") or ""))),
                    _occurred(metadata or {}, ts),
                    device_id,
                    device_type,
                    _origin(metadata or {}),
                    str(meta.get("project") or ""),
                )
            )

        @timed("db.write_transaction")
        def _run() -> None:
            with closing(self._conn()) as conn, conn:
                conn.executemany(
                    "INSERT INTO memory_v2 ("
                    "id, scope, profile, session_id, kind, status, content, metadata, "
                    "embedding, created_at, updated_at, archived_at, person, layer, content_key, terms, occurred_at, "
                    "device_id, device_type, origin, project"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?)",
                    payload,
                )
                if evidence_by_id:
                    from linkeemem.evidence import insert_evidence
                    for item_id, declared in evidence_by_id.items():
                        insert_evidence(conn, item_id, declared, ts)

        await asyncio.to_thread(_run)
        await self._add_vectors(list(zip(item_ids, [row[0] for row in rows])))
        return item_ids

    @timed("memory.vector_batch")
    async def _add_vectors(self, items: list[tuple[str, str]]) -> bool:
        """Embed saved memories in one call; on failure keep them keyword-only for a later backfill."""
        embeddable = [(item_id, content) for item_id, content in items if content.strip()]
        if self._embedding is None or not embeddable:
            return False
        try:
            # Providers embed ~32 texts per internal batch, so the single-save
            # timeout is scaled by how many batches this call needs.
            batches = max(1, (len(embeddable) + 31) // 32)
            vectors = await asyncio.wait_for(
                self._embedding.embed_texts([content for _, content in embeddable]),
                embed_timeout() * batches,
            )
        except Exception as exc:  # noqa: BLE001 - any provider failure leaves the memories keyword-only
            _log.warning("memory_vector_batch_skipped", extra={"rows": len(embeddable), "err": type(exc).__name__})
            return False
        await asyncio.to_thread(self._put_vectors, [(item_id, vec) for (item_id, _), vec in zip(embeddable, vectors)])
        return True

    # ------------------------------------------------------------- vectors

    async def vector_status(self) -> dict[str, Any]:
        """How many active memories have a vector from the current model."""
        def _run() -> dict[str, Any]:
            with closing(self._conn()) as conn:
                total = conn.execute("SELECT count(*) FROM memory_v2 WHERE status='active'").fetchone()[0]
                done = conn.execute(
                    "SELECT count(*) FROM memory_v2 m JOIN memory_vec v ON v.id=m.id "
                    "WHERE m.status='active' AND v.model=?",
                    (self._model,),
                ).fetchone()[0]
            return {"model": self._model, "active": int(total), "withVector": int(done), "missing": int(total - done)}

        if self._embedding is None:
            return {"model": "", "active": 0, "withVector": 0, "missing": 0, "enabled": False}
        return {**await asyncio.to_thread(_run), "enabled": True}

    async def backfill_vectors(self, *, batch_size: int = 32, limit: int | None = None) -> dict[str, Any]:
        """Embed active memories that have no vector from the current model, oldest first.

        Stops at the first failed batch and reports it, so it can be run again
        later and continues where it stopped. Vectors from another model are
        replaced.
        """
        if self._embedding is None:
            raise CapabilityError("memory", "no embedding model configured for memory")
        batch_size = max(1, int(batch_size))

        if self.read_only:
            raise ValueError(self.read_only)
        def _missing(n: int) -> list[tuple[str, str]]:
            with closing(self._conn()) as conn:
                return conn.execute(
                    "SELECT m.id, m.content FROM memory_v2 m LEFT JOIN memory_vec v "
                    "ON v.id=m.id AND v.model=? WHERE m.status='active' AND v.id IS NULL "
                    "ORDER BY m.created_at LIMIT ?",
                    (self._model, n),
                ).fetchall()

        embedded = 0
        error = ""
        while limit is None or embedded < limit:
            want = batch_size if limit is None else min(batch_size, limit - embedded)
            rows = [(rid, text) for rid, text in await asyncio.to_thread(_missing, want) if (text or "").strip()]
            if not rows:
                break
            try:
                vectors = await self._embedding.embed_texts([text for _, text in rows])
            except Exception as exc:  # noqa: BLE001 - report and stop; the next run resumes here
                error = f"{type(exc).__name__}: {exc}"[:300]
                break
            await asyncio.to_thread(self._put_vectors, [(rid, vec) for (rid, _), vec in zip(rows, vectors)])
            embedded += len(rows)
        status = await self.vector_status()
        return {"embedded": embedded, "missing": status["missing"], "model": self._model, "error": error}

    # ------------------------------------------------------------- recall

    @timed("memory.store_recall")
    async def recall(
        self,
        query: str,
        *,
        profile: str | None = None,
        session_id: str | None = None,
        top_k: int = 8,
        kinds: Sequence[str] | None = None,
        scope_filter: Sequence[str] | None = None,
        include_archived: bool = False,
        # advanced — cap how many items each scope may contribute
        per_scope: dict[str, int] | None = None,
        person: str | None = None,
        layer: str | None = None,
        device_id: str | None = None,
        device_type: str | None = None,
        member_persons: Sequence[str] | None = None,
        projects: list[str] | None = None,
        member_scopes: dict[str, Any] | None = None,
        include_team: bool = False,
        origins: Sequence[str] | None = None,
        exact: bool = False,
        team_cap: int | None = None,
        between: Sequence[float] | None = None,
        expansion_seeds: int = 0,
        include_pending: bool = False,
        team_person: str | None = None,
        team_groups: Sequence[str] | None = None,
    ) -> list[MemoryItem]:
        """Return up to ``top_k`` memories relevant to ``query``.

        Session, profile and global items are ranked together; ``per_scope``
        optionally caps each scope. ``person``, ``layer`` and ``origins`` filter in SQL.
        ``member_persons`` and ``include_team`` narrow the result to what one
        reader may see, also in SQL, so that ``top_k`` and the candidate
        lists of both search routes count only memories that will be returned.
        An empty ``member_persons`` means no personal memories at all.
        With ``exact`` the query is matched as whole content after
        normalization, which is what exact-duplicate checks need.
        """
        top_k = max(int(top_k), 1)
        where, bind = self._visible_where(
            profile=profile,
            session_id=session_id,
            scope_filter=scope_filter,
            include_archived=include_archived,
            kinds=kinds,
            person=person,
            layer=layer,
            device_id=device_id,
            device_type=device_type,
            member_persons=member_persons,
            projects=projects,
            member_scopes=member_scopes,
            include_team=include_team,
            origins=origins,
            include_pending=include_pending,
            team_person=team_person,
            team_groups=team_groups,
        )
        if not where:
            return []

        if between is not None:
            where += " AND m.occurred_at BETWEEN ? AND ?"
            bind.extend(between)
        if exact:
            key = content_key(query)
            if not key:
                return []
            scored = await asyncio.to_thread(self._exact, where, bind, key, top_k)
        else:
            scored = await self._rank(where, bind, query, top_k)
            # A resolved conflict can have disjoint validity windows. Keep
            # historical alternatives available after currently applicable ones.
            now = datetime.now(timezone.utc)
            scored.sort(key=lambda pair: outside_validity(pair[1].metadata or {}, now))
            if expansion_seeds > 0 and scored:
                # Never derive a query from a lookahead row or send it to an
                # embedding service. Both searches use the same SQL visibility.
                seeds = _select_hits(scored, min(3, expansion_seeds, top_k), team_cap if not layer else None, per_scope)
                terms = expansion_query(query, (item.content for item in seeds))
                if terms:
                    second = await asyncio.to_thread(self._by_keywords, where, bind, terms, top_k)
                    if second:
                        second.sort(key=lambda pair: (-pair[0], -_when(pair[1]), _scope_priority(pair[1].scope)))
                        scored = fuse_expanded(scored, second)
                        scored.sort(key=lambda pair: outside_validity(pair[1].metadata or {}, now))
        out = _select_hits(scored, top_k, team_cap if not layer and not exact else None, per_scope)
        if out:
            await asyncio.to_thread(self._note_recalled, [item.id for item in out])
        return out

    async def _rank(self, where: str, bind: list[Any], query: str, top_k: int) -> list[tuple[float, MemoryItem]]:
        """Run both retrieval lanes on the visibility-filtered table."""
        if not query_terms(query):
            return []
        keyword = await asyncio.to_thread(self._by_keywords, where, bind, query, top_k)
        vector = await self._by_vector(where, bind, query, top_k)
        scored = _fuse(keyword, vector) if vector else keyword
        scored.sort(key=lambda pair: (-pair[0], -_when(pair[1]), _scope_priority(pair[1].scope)))
        return scored

    @timed("memory.store_brief")
    async def brief(
        self,
        *,
        profile: str | None = None,
        session_id: str | None = None,
        limit: int = 20,
        kinds: Sequence[str] | None = None,
        scope_filter: Sequence[str] | None = None,
        person: str | None = None,
        layer: str | None = None,
        device_id: str | None = None,
        device_type: str | None = None,
        member_persons: Sequence[str] | None = None,
        projects: list[str] | None = None,
        member_scopes: dict[str, Any] | None = None,
        include_team: bool = False,
        origins: Sequence[str] | None = None,
        include_pending: bool = False,
        team_person: str | None = None,
        team_groups: Sequence[str] | None = None,
    ) -> list[MemoryItem]:
        """Return the most recent memories of the given kinds, newest event first.

        ``recall`` ranks by relevance to a query, so it needs a query that
        already names what to look for. This answers the other kind of
        question, what is worth knowing right now. It follows the same
        visibility rules as ``recall``, applied in SQL. A memory that is still
        waiting for review, such as an experience that has not been approved,
        is left out: it is a proposal, not something to act on.
        """
        where, bind = self._visible_where(
            profile=profile,
            session_id=session_id,
            scope_filter=scope_filter,
            include_archived=False,
            kinds=kinds,
            person=person,
            layer=layer,
            device_id=device_id,
            device_type=device_type,
            member_persons=member_persons,
            projects=projects,
            member_scopes=member_scopes,
            include_team=include_team,
            origins=origins,
            include_pending=include_pending,
            team_person=team_person,
            team_groups=team_groups,
        )
        if not where:
            return []
        # Memories written before reviews existed carry no status; only an explicit approval counts.
        where += " AND NOT (m.kind='experience' AND COALESCE(json_extract(m.metadata,'$.status'),'')<>'approved')"
        # One row more than any caller may list, so the caller can tell whether older memories exist.
        limit = max(1, min(int(limit), MAX_BRIEF_ITEMS + 1))
        order = "COALESCE(m.occurred_at, m.created_at) DESC, m.created_at DESC"
        if layer == "team":
            # Apply the section priority before LIMIT, including pins older than the latest page.
            order = (
                "COALESCE(json_extract(m.metadata,'$.pinned'),0) DESC, "
                "COALESCE(CAST(json_extract(m.metadata,'$.support') AS REAL),0) DESC, "
                "m.updated_at DESC, m.created_at DESC"
            )
        rows = await asyncio.to_thread(
            self._rows,
            f"SELECT {_COLUMNS} FROM memory_v2 m WHERE {where} ORDER BY {order} LIMIT ?",
            [*bind, limit],
        )
        return [_row_to_item(row) for row in rows]

    def _visible_where(
        self,
        *,
        profile: str | None,
        session_id: str | None,
        scope_filter: Sequence[str] | None,
        include_archived: bool,
        kinds: Sequence[str] | None,
        person: str | None,
        layer: str | None,
        device_id: str | None,
        device_type: str | None,
        member_persons: Sequence[str] | None,
        projects: list[str] | None,
        member_scopes: dict[str, Any] | None,
        include_team: bool,
        origins: Sequence[str] | None,
        include_pending: bool = False,
        team_person: str | None = None,
        team_groups: Sequence[str] | None = None,
    ) -> tuple[str, list[Any]]:
        """The WHERE clause both reads share: which scopes count and which memories the reader may see.

        ``recall`` and ``brief`` must agree on it, so a memory hidden from one is hidden from the other.
        Returns an empty clause when no scope is left to read.
        """
        valid_scopes = {"session", "profile", "global"}
        allowed_scopes = valid_scopes if scope_filter is None else set(scope_filter)
        invalid_scopes = allowed_scopes - valid_scopes
        if invalid_scopes:
            raise CapabilityError(
                "memory", f"unsupported scope filter: {sorted(invalid_scopes)!r}"
            )
        scope_clauses: list[str] = []
        bind: list[Any] = []
        if "session" in allowed_scopes and session_id:
            scope_clauses.append("(m.scope='session' AND m.session_id=?)")
            bind.append(session_id)
        if "profile" in allowed_scopes and profile:
            scope_clauses.append("(m.scope='profile' AND m.profile=?)")
            bind.append(profile)
        if "global" in allowed_scopes:
            scope_clauses.append("m.scope='global'")
        if not scope_clauses:
            return "", []
        clauses = ["(" + " OR ".join(scope_clauses) + ")"]
        if not include_archived:
            clauses.append("m.status='active'")
        if kinds:
            clauses.append(f"m.kind IN ({','.join('?' for _ in kinds)})")
            bind.extend(kinds)
        if person:
            clauses.append("m.person=?")
            bind.append(person)
        if layer:
            clauses.append("m.layer=?")
            bind.append(layer)
        wanted_origins = sorted({str(name).strip() for name in (origins or ()) if str(name).strip() in ORIGINS})
        if wanted_origins:
            clauses.append(f"m.origin IN ({','.join('?' for _ in wanted_origins)})")
            bind.extend(wanted_origins)
        if device_id:
            # 兼容历史旧数据：老库里没有 device_id 时曾把设备/客户端名写在 agent 或 person 上。
            clauses.append(
                "(m.device_id=? OR (m.device_id IS NULL AND (json_extract(m.metadata,'$.agent')=? OR m.person=?)))"
            )
            bind.extend([device_id, device_id, device_id])
        if device_type:
            clauses.append("m.device_type=?")
            bind.append(device_type)
        self._visibility_filters(clauses, bind, projects=projects, member_scopes=member_scopes,
                                 member_persons=member_persons, include_team=include_team,
                                 include_pending=include_pending,
                                 team_person=team_person, team_groups=team_groups)
        return " AND ".join(clauses), bind

    @staticmethod
    def _visibility_filters(clauses: list[str], bind: list[Any], *, projects, member_scopes,
                            member_persons, include_team: bool, kind_column: str = "kind",
                            include_pending: bool = False,
                            team_person: str | None = None,
                            team_groups: Sequence[str] | None = None,
                            has_metadata: bool = True) -> None:
        if projects is not None:
            names = list(dict.fromkeys(["", *projects]))
            clauses.append(f"m.project IN ({','.join('?' for _ in names)})")
            bind.extend(names)
        visible: list[str] = []
        for subject, grant in (member_scopes or {}).items():
            matches = ["m.layer='member'", "m.person=?"]
            bind.append(subject)
            for field, key in (("project", "projects"), (kind_column, "kinds")):
                values = grant.get(key)
                if values:
                    matches.append(f"m.{field} IN ({','.join('?' for _ in values)})")
                    bind.extend(values)
            visible.append("(" + " AND ".join(matches) + ")")
        if include_team:
            visible.append("m.layer='team'")
        if member_persons is not None:
            people = [str(name).strip() for name in member_persons if str(name).strip()]
            # An empty list means no personal memories at all.
            visible.append(
                "(COALESCE(NULLIF(m.layer,''),'member')='member' AND "
                + (f"m.person IN ({','.join('?' for _ in people)})" if people else "0")
                + ")"
            )
            bind.extend(people)
        if visible:
            clauses.append("(" + " OR ".join(visible) + ")")
        if has_metadata:
            # 团队记忆的受众范围：audience.persons / audience.groups 都为空的面向全团队；
            # 收窄过的只给名单里的成员、所在小组的成员（team_person / team_groups）看。
            if team_person is not None or team_groups:
                person_match = "0"
                if team_person:
                    person_match = (
                        "EXISTS (SELECT 1 FROM json_each(json_extract(m.metadata,'$.audience.persons')) "
                        "WHERE json_each.value = ?)"
                    )
                    bind.append(team_person)
                names = [str(name).strip() for name in (team_groups or ()) if str(name).strip()]
                group_match = "0"
                if names:
                    group_match = (
                        "EXISTS (SELECT 1 FROM json_each(json_extract(m.metadata,'$.audience.groups')) "
                        f"WHERE json_each.value IN ({','.join('?' for _ in names)}))"
                    )
                    bind.extend(names)
                clauses.append(
                    "NOT (COALESCE(m.layer,'member')='team' AND "
                    "(COALESCE(json_array_length(json_extract(m.metadata,'$.audience.persons')),0) + "
                    "COALESCE(json_array_length(json_extract(m.metadata,'$.audience.groups')),0)) > 0 "
                    f"AND NOT ({person_match} OR {group_match}))"
                )
            # 团队记忆的待审候选只有管理员（include_pending）看得到；已驳回的谁都不召回；没有 reviewStatus 的历史条目照常可读。
            hidden = "('pending','rejected')" if not include_pending else "('rejected')"
            clauses.append(
                "NOT (COALESCE(m.layer,'member')='team' AND "
                f"COALESCE(json_extract(m.metadata,'$.reviewStatus'),'') IN {hidden})"
            )
            if not include_pending:
                # 被成员标记质疑的团队记忆，在管理员裁决前不进入默认召回。
                clauses.append(
                    "NOT (COALESCE(m.layer,'member')='team' AND "
                    "COALESCE(json_array_length(json_extract(m.metadata,'$.flags')),0) > 0)"
                )
            # 有效期（UTC ISO 8601 字符串）：已过 validTo 或尚未到 validFrom 的记忆不召回，仍可用 memory_get 读。
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            clauses.append(
                "NOT (COALESCE(json_extract(m.metadata,'$.validTo'),'') <> '' AND "
                "json_extract(m.metadata,'$.validTo') <= ?)"
            )
            bind.append(now_iso)
            clauses.append(
                "NOT (COALESCE(json_extract(m.metadata,'$.validFrom'),'') <> '' AND "
                "json_extract(m.metadata,'$.validFrom') > ?)"
            )
            bind.append(now_iso)
        return " AND ".join(clauses), bind

    # ------------------------------------------------------------- get

    @timed("memory.store_get")
    async def get(self, item_id: str) -> MemoryItem | None:
        """Return one item by id, active or archived, or None if it does not exist."""

        def _run() -> MemoryItem | None:
            with closing(self._conn()) as conn, conn:
                columns = {info[1] for info in conn.execute("PRAGMA table_info(memory_v2)")}
                extras = ", recall_count, last_recalled_at" if "recall_count" in columns else ""
                row = conn.execute(
                    "SELECT id, scope, profile, session_id, kind, status, content, metadata, "
                    f"embedding, created_at, updated_at, archived_at, occurred_at{extras} FROM memory_v2 WHERE id=?",
                    (item_id,),
                ).fetchone()
            return _row_to_item(row) if row else None

        return await asyncio.to_thread(_run)

    # ------------------------------------------------------------- forget

    @timed("memory.store_forget")
    async def forget(self, item_id: str, *, hard: bool = False) -> bool:
        ts = time.time()

        if self.read_only:
            raise ValueError(self.read_only)
        @timed("db.write_transaction")
        def _run() -> bool:
            with closing(self._conn()) as conn, conn:
                if hard:
                    cur = conn.execute("DELETE FROM memory_v2 WHERE id=?", (item_id,))
                else:
                    cur = conn.execute(
                        "UPDATE memory_v2 SET status='archived', archived_at=?, updated_at=? "
                        "WHERE id=? AND status='active'",
                        (ts, ts, item_id),
                    )
                changed = cur.rowcount > 0
                if changed:
                    from linkeemem.lifecycle import settle_withdrawals
                    conn.row_factory = sqlite3.Row
                    settle_withdrawals(conn, ts)
                return changed

        return await asyncio.to_thread(_run)

    # ------------------------------------------------------------- listing

    async def list_profiles(self) -> list[str]:
        def _run() -> list[str]:
            with closing(self._conn()) as conn, conn:
                cur = conn.execute(
                    "SELECT DISTINCT profile FROM memory_v2 "
                    "WHERE scope='profile' AND status='active' "
                    "ORDER BY profile"
                )
                return [r[0] for r in cur.fetchall() if r[0] is not None]

        return await asyncio.to_thread(_run)

    async def count(
        self,
        *,
        scope: Scope | None = None,
        profile: str | None = None,
        session_id: str | None = None,
        include_archived: bool = False,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("status='active'")
        if scope:
            clauses.append("scope=?")
            params.append(scope)
        if profile:
            clauses.append("profile=?")
            params.append(profile)
        if session_id:
            clauses.append("session_id=?")
            params.append(session_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        def _run() -> int:
            with closing(self._conn()) as conn, conn:
                cur = conn.execute(f"SELECT COUNT(*) FROM memory_v2{where}", params)
                return int(cur.fetchone()[0])

        return await asyncio.to_thread(_run)

    # ----------------------------------------------------------- internals

    @timed("db.query")
    def _rows(self, sql: str, bind: list[Any]) -> list[tuple]:
        with closing(self._conn()) as conn, conn:
            return conn.execute(sql, bind).fetchall()

    @timed("memory.recall_counter")
    def _note_recalled(self, item_ids: list[str]) -> None:
        if self.read_only or not item_ids:
            return
        now = time.time()
        with closing(self._conn()) as conn, conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_v2)")}
            if "recall_count" not in columns:
                return
            for item_id in item_ids:
                conn.execute(
                    "UPDATE memory_v2 SET recall_count = COALESCE(recall_count, 0) + 1, "
                    "last_recalled_at = ? WHERE id = ?",
                    (now, item_id),
                )

    @timed("memory.exact_search")
    def _exact(self, where: str, bind: list[Any], key: str, top_k: int) -> list[tuple[float, MemoryItem]]:
        rows = self._rows(
            f"SELECT {_COLUMNS} FROM memory_v2 m WHERE {where} AND m.content_key=? "
            "ORDER BY m.occurred_at DESC, m.created_at DESC LIMIT ?",
            [*bind, key, top_k],
        )
        return [(1.0, _row_to_item(row, score=1.0, match_source="exact")) for row in rows]

    @timed("memory.vector_search")
    async def _by_vector(self, where: str, bind: list[Any], query: str, top_k: int) -> list[tuple[float, MemoryItem]]:
        """Memories whose vector is close enough to the query's; empty when vectors are off or failing."""
        if self._embedding is None:
            return []
        try:
            qvec = await asyncio.wait_for(self._embedding.embed_query(query), embed_timeout())
        except Exception as exc:  # noqa: BLE001 - fall back to keyword recall for this call
            _log.warning("memory_vector_recall_skipped", extra={"err": type(exc).__name__})
            return []
        return await asyncio.to_thread(self._nearest, where, bind, qvec, max(top_k * 5, 50))

    @timed("memory.vector_rank")
    def _nearest(self, where: str, bind: list[Any], qvec: list[float], limit: int) -> list[tuple[float, MemoryItem]]:
        from linkeemem.engine.plane_cache import plane_cache
        from linkeemem.fusion_flags import plane_cache_enabled

        if not plane_cache_enabled():
            return self._nearest_uncached(where, bind, qvec, limit)
        query = np.asarray(qvec, dtype=np.float32)
        norm = float(np.linalg.norm(query))
        if not norm:
            return []
        key = (self._vec_table, self._path.resolve(), self._path.stat().st_ino, self._model, len(query))
        with closing(self._conn()) as conn, conn:
            # One SQLite snapshot for the generation, visibility and returned rows.
            conn.execute("BEGIN")
            stamp = conn.execute(f"SELECT max(updated_at),count(*) FROM {self._vec_table}").fetchone()

            is_record = self._vec_table == "records_vec"

            def build() -> tuple[dict[str, int], np.ndarray, np.ndarray, RecordIndex | None]:
                rows = conn.execute(f"SELECT id,vec FROM {self._vec_table} WHERE model=? AND dim=?",
                                    (self._model, len(query))).fetchall()
                positions = {row[0]: i for i, row in enumerate(rows)}
                matrix = np.frombuffer(b"".join(row[1] for row in rows), dtype=np.float32).reshape(len(rows), len(query))
                norms = np.linalg.norm(matrix, axis=1)
                norms[norms == 0] = np.inf
                norms.setflags(write=False)
                return positions, matrix, norms, RecordIndex() if is_record else None

            positions, matrix, norms, index = plane_cache.get_or_build(
                "recvec" if is_record else "memvec", key, stamp, build,
            )
            if not positions:
                return []
            # Only the matrix is shared. Re-evaluate kinds, owner, grants,
            # archiving and every other filter on each request before top-k.
            visible = [row[0] for row in conn.execute(
                f"SELECT m.id FROM {self._table} m JOIN {self._vec_table} v ON v.id=m.id "
                f"WHERE {where} AND v.model=? AND v.dim=?", [*bind, self._model, len(query)],
            )]
            if not visible:
                return []
            indices = [positions[item_id] for item_id in visible]
            candidates = index.candidates(matrix, query, indices, limit) if index is not None else None
            if candidates is None:
                similarity = ((matrix @ query) / (norms * norm))[indices]
            else:
                # Preserve SQL visibility and re-score the shortlist using
                # the same vectors, cosine threshold and result format.
                visible = [item_id for item_id in visible if positions[item_id] in candidates]
                indices = [positions[item_id] for item_id in visible]
                similarity = (matrix[indices] @ query) / (norms[indices] * norm)
            threshold = min_similarity()
            order = np.argsort(-similarity)
            chosen = [int(i) for i in order[similarity[order] >= threshold][:limit]]
            if not chosen:
                return []
            wanted = [visible[i] for i in chosen]
            marks = ",".join("?" for _ in wanted)
            records = {row[0]: row for row in conn.execute(
                f"SELECT {self._columns} FROM {self._table} m WHERE m.id IN ({marks})", wanted,
            )}
        return [
            (float(similarity[i]), _row_to_item(records[visible[i]], score=round(float(similarity[i]), 4),
                                                match_source="vector"))
            for i in chosen
        ]

    def _nearest_uncached(self, where: str, bind: list[Any], qvec: list[float], limit: int) -> list[tuple[float, MemoryItem]]:
        query = np.asarray(qvec, dtype=np.float32)
        norm = float(np.linalg.norm(query))
        if not norm:
            return []
        rows = self._rows(
            f"SELECT {self._columns}, v.vec FROM {self._table} m JOIN {self._vec_table} v ON v.id = m.id "
            f"WHERE {where} AND v.model=? AND v.dim=?",
            [*bind, self._model, len(query)],
        )
        if not rows:
            return []
        matrix = np.frombuffer(b"".join(row[-1] for row in rows), dtype=np.float32).reshape(len(rows), len(query))
        norms = np.linalg.norm(matrix, axis=1)
        norms[norms == 0] = np.inf
        similarity = (matrix @ query) / (norms * norm)
        threshold = min_similarity()
        order = [int(i) for i in np.argsort(-similarity) if similarity[i] >= threshold][:limit]
        return [
            (
                float(similarity[i]),
                _row_to_item(rows[i][:-1], score=round(float(similarity[i]), 4), match_source="vector"),
            )
            for i in order
        ]

    @timed("memory.keyword_search")
    def _by_keywords(self, where: str, bind: list[Any], query: str, top_k: int) -> list[tuple[float, MemoryItem]]:
        """BM25 over the FTS5 index, keeping rows that cover enough of the query.

        The score blends term coverage with BM25 relative to the best hit, both
        in 0..1, so callers can compare and threshold scores. Rows that match
        none of the query terms are never returned.
        """
        terms = query_terms(query, vocabulary(self._path))
        if not terms:
            return []
        if self._fts:
            # BM25 in SQLite is lower-is-better; negate to get higher-is-better.
            rows = self._rows(
                f"SELECT {self._columns}, m.terms, -bm25({self._fts_table}) FROM {self._fts_table} "
                f"JOIN {self._table} m ON m.rowid = {self._fts_table}.rowid "
                f"WHERE {self._fts_table} MATCH ? AND {where} ORDER BY bm25({self._fts_table}) LIMIT ?",
                [fts_match(terms), *bind, max(top_k * 5, 50)],
            )
        else:
            rows = [
                (*row, None)
                for row in self._rows(f"SELECT {self._columns}, m.terms FROM {self._table} m WHERE {where}", bind)
            ]
        wanted = set(terms)
        threshold = min_coverage()
        candidates: list[tuple[float, float, tuple]] = []
        for row in rows:
            have = set((row[_TERMS] or "").split())
            coverage = len(wanted & have) / len(wanted)
            if coverage <= 0 or coverage < threshold:
                continue
            strength = float(row[_STRENGTH]) if row[_STRENGTH] is not None else coverage
            candidates.append((coverage, strength, row[:_TERMS]))
        if not candidates:
            return []
        best = max(strength for _, strength, _ in candidates) or 1.0
        out: list[tuple[float, MemoryItem]] = []
        for coverage, strength, row in candidates:
            score = round(0.5 * coverage + 0.5 * max(strength, 0.0) / best, 4)
            out.append((score, _row_to_item(row, score=score, match_source="keyword")))
        return out


def _select_hits(
    scored: list[tuple[float, MemoryItem]], top_k: int, team_cap: int | None, per_scope: dict[str, int] | None,
) -> list[MemoryItem]:
    """Defer team overflow until member candidates run out, then apply scope caps."""
    if team_cap is not None and team_cap < top_k:
        preferred, overflow = [], []
        seen_team = 0
        for pair in scored:
            if (pair[1].metadata or {}).get("layer") == "team":
                seen_team += 1
                if seen_team > team_cap:
                    overflow.append(pair)
                    continue
            preferred.append(pair)
        scored = preferred + overflow
    caps = per_scope or {}
    taken: dict[str, int] = {}
    out: list[MemoryItem] = []
    for _, item in scored:
        if item.scope in caps and taken.get(item.scope, 0) >= caps[item.scope]:
            continue
        taken[item.scope] = taken.get(item.scope, 0) + 1
        out.append(item)
        if len(out) >= top_k:
            break
    return out


def _fuse(*ranked: list[tuple[float, MemoryItem]]) -> list[tuple[float, MemoryItem]]:
    """Reciprocal rank fusion of keyword and vector results, scaled to 0..1.

    Ranks, not raw scores, are combined, so BM25 and cosine values never need
    to be on the same scale. A memory first in every list scores 1.0; one
    found by only one list can still rank high.
    """
    total: dict[str, float] = {}
    items: dict[str, MemoryItem] = {}
    sources: dict[str, set[str]] = {}
    for results in ranked:
        ordered = sorted(results, key=lambda pair: (-pair[0], -_when(pair[1])))
        for rank, (_, item) in enumerate(ordered, start=1):
            total[item.id] = total.get(item.id, 0.0) + 1.0 / (RRF_K + rank)
            items.setdefault(item.id, item)
            bucket = sources.setdefault(item.id, set())
            for part in str(item.match_source or "").split("+"):
                if part.strip():
                    bucket.add(part.strip())
    best = len(ranked) / (RRF_K + 1)
    out: list[tuple[float, MemoryItem]] = []
    for item_id, value in total.items():
        score = round(value / best, 4)
        route = "+".join(sorted(sources.get(item_id) or ()))
        out.append((score, items[item_id].model_copy(update={"score": score, "match_source": route})))
    return out


def _when(item: MemoryItem) -> float:
    for value in (item.occurred_at, item.created_at):
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _scope_priority(scope: str) -> int:
    return {"session": 0, "profile": 1, "global": 2}.get(scope, 9)
