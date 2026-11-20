"""SQLite-backed long-term memory with scope-typed recall (v1.0).

Schema (v1.0):
    CREATE TABLE memory_v2 (
        id          TEXT PRIMARY KEY,
        scope       TEXT NOT NULL CHECK(scope IN ('global','profile','session')),
        profile     TEXT,
        session_id  TEXT,
        kind        TEXT NOT NULL DEFAULT 'fact',
        status      TEXT NOT NULL DEFAULT 'active',
        content     TEXT NOT NULL,
        metadata    TEXT,                       -- JSON
        embedding   BLOB,                       -- float32 packed
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL,
        archived_at REAL                        -- NULL unless soft-deleted
    );
    CREATE INDEX idx_mem2_scope_profile  ON memory_v2(scope, profile)         WHERE status='active';
    CREATE INDEX idx_mem2_scope_session  ON memory_v2(scope, session_id)      WHERE status='active';
    CREATE INDEX idx_mem2_scope_global   ON memory_v2(scope)                  WHERE status='active' AND scope='global';

Recall is the union of three scope-conditioned top-k retrievals (session,
profile, global), with caller-controlled per-scope budgets. The default
distribution (2 + 4 + 2) gives a balanced 8-item context that fits inside
typical LLM prompt budgets without bleeding tenant boundaries.

Migration: if the legacy v0.2 ``memory`` table exists, rows are copied
into ``memory_v2`` with ``scope='profile', profile=<old_namespace>`` so
existing deployments don't lose data on upgrade.

Recall uses cosine similarity in Python; for tens of thousands of items
this is fine. Outgrow it ⇒ register a Postgres+pgvector or Qdrant
provider under ``memory_registry``.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import sqlite3
import struct
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Sequence

from linkeemem.engine.core.errors import CapabilityError
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.protocols import EmbeddingProvider, MemoryItem
from linkeemem.engine.core.registry import memory_registry
from linkeemem.engine.capabilities.memory.search_text import (
    content_key,
    fts_match,
    index_terms,
    query_terms,
)

_log = get_logger("memory.sqlite")

Scope = Literal["global", "profile", "session"]
Kind = Literal["preference", "decision", "workflow", "summary", "experience", "skill", "fact"]


# ----------------------------------------------------------------- helpers

DEFAULT_MIN_COVERAGE = 0.2
_COLUMNS = (
    "m.id, m.scope, m.profile, m.session_id, m.kind, m.status, m.content, m.metadata, "
    "m.embedding, m.created_at, m.updated_at, m.archived_at, m.occurred_at"
)
# Positions after _COLUMNS in keyword-recall rows.
_TERMS = 13
_STRENGTH = 14


def min_coverage() -> float:
    """Share of the query's terms a memory must contain to be returned by keyword recall."""
    raw = os.environ.get("LINKEE_RECALL_MIN_COVERAGE", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_MIN_COVERAGE
    except ValueError:
        value = DEFAULT_MIN_COVERAGE
    return min(max(value, 0.0), 1.0)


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


def _pack(vec: list[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _unpack(data: bytes) -> list[float]:
    n = len(data) // 4
    return list(struct.unpack(f"{n}f", data))


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _row_to_item(row: tuple, *, score: float = 0.0) -> MemoryItem:
    rid, scope, profile, session_id, kind, status, content, meta_json, _emb, created_at, _updated, _archived, occurred_at = row
    try:
        meta = json.loads(meta_json) if meta_json else {}
    except json.JSONDecodeError:
        meta = {}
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
    )


# ----------------------------------------------------------------- store


@memory_registry.register("sqlite")
class SQLiteMemoryStore:
    """Embedding-aware, scope-typed memory store in a single local SQLite file."""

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
        self._init_schema()

    # ------------------------------------------------------------- schema

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _init_schema(self) -> None:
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

    def _upgrade_search_schema(self, conn: sqlite3.Connection) -> bool:
        """Add the search columns and the FTS5 index; return whether FTS5 is available.

        Safe to run on every start and on databases written by older versions:
        missing columns are added, rows without search terms are filled in,
        and a newly created index is built from the existing rows.
        """
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_v2)")}
        for column in ("person", "layer", "content_key", "terms"):
            if column not in columns:
                conn.execute(f"ALTER TABLE memory_v2 ADD COLUMN {column} TEXT")
        if "occurred_at" not in columns:
            conn.execute("ALTER TABLE memory_v2 ADD COLUMN occurred_at REAL")
        for item_id, meta_json, created in conn.execute(
            "SELECT id, metadata, created_at FROM memory_v2 WHERE occurred_at IS NULL"
        ).fetchall():
            conn.execute(
                "UPDATE memory_v2 SET occurred_at=? WHERE id=?",
                (_occurred(_load_meta(meta_json), created), item_id),
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_owner "
            "ON memory_v2(profile, person, layer) WHERE status='active'"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem2_content_key "
            "ON memory_v2(content_key) WHERE status='active'"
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
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        emb: bytes | None = None
        if self._embedding is not None and content.strip():
            vec = await self._embedding.embed_query(content)
            emb = _pack(vec)
        person, layer = _owner(metadata or {})
        occurred = _occurred(metadata or {}, ts)

        def _run() -> None:
            with closing(self._conn()) as conn, conn:
                conn.execute(
                    "INSERT INTO memory_v2 ("
                    "id, scope, profile, session_id, kind, status, content, metadata, "
                    "embedding, created_at, updated_at, archived_at, person, layer, content_key, terms, occurred_at"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?)",
                    (
                        item_id,
                        scope,
                        profile if scope == "profile" else None,
                        session_id if scope == "session" else None,
                        kind,
                        "active",
                        content,
                        meta_json,
                        emb,
                        ts,
                        ts,
                        person,
                        layer,
                        content_key(content),
                        index_terms(content),
                        occurred,
                    ),
                )

        await asyncio.to_thread(_run)
        return item_id

    # ------------------------------------------------------------- recall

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
        exact: bool = False,
    ) -> list[MemoryItem]:
        """Return up to ``top_k`` memories relevant to ``query``.

        Session, profile and global items are ranked together; ``per_scope``
        optionally caps each scope. ``person`` and ``layer`` filter in SQL.
        With ``exact`` the query is matched as whole content after
        normalization, which is what exact-duplicate checks need.
        """
        valid_scopes = {"session", "profile", "global"}
        allowed_scopes = valid_scopes if scope_filter is None else set(scope_filter)
        invalid_scopes = allowed_scopes - valid_scopes
        if invalid_scopes:
            raise CapabilityError(
                "memory", f"unsupported scope filter: {sorted(invalid_scopes)!r}"
            )
        top_k = max(int(top_k), 1)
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
            return []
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
        where = " AND ".join(clauses)

        if exact:
            key = content_key(query)
            if not key:
                return []
            scored = await asyncio.to_thread(self._exact, where, bind, key, top_k)
        elif self._embedding is not None:
            qv = await self._embedding.embed_query(query)
            scored = await asyncio.to_thread(self._by_embedding, where, bind, qv)
        else:
            scored = await asyncio.to_thread(self._by_keywords, where, bind, query, top_k)

        # Equal scores: the most recent event first, then session before profile before global.
        scored.sort(key=lambda pair: (-pair[0], -_when(pair[1]), _scope_priority(pair[1].scope)))
        caps = dict(per_scope or {})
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

    # ------------------------------------------------------------- get

    async def get(self, item_id: str) -> MemoryItem | None:
        """Return one item by id, active or archived, or None if it does not exist."""

        def _run() -> MemoryItem | None:
            with closing(self._conn()) as conn, conn:
                row = conn.execute(
                    "SELECT id, scope, profile, session_id, kind, status, content, metadata, "
                    "embedding, created_at, updated_at, archived_at, occurred_at FROM memory_v2 WHERE id=?",
                    (item_id,),
                ).fetchone()
            return _row_to_item(row) if row else None

        return await asyncio.to_thread(_run)

    # ------------------------------------------------------------- forget

    async def forget(self, item_id: str, *, hard: bool = False) -> bool:
        ts = time.time()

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
                return cur.rowcount > 0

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

    def _rows(self, sql: str, bind: list[Any]) -> list[tuple]:
        with closing(self._conn()) as conn, conn:
            return conn.execute(sql, bind).fetchall()

    def _exact(self, where: str, bind: list[Any], key: str, top_k: int) -> list[tuple[float, MemoryItem]]:
        rows = self._rows(
            f"SELECT {_COLUMNS} FROM memory_v2 m WHERE {where} AND m.content_key=? "
            "ORDER BY m.occurred_at DESC, m.created_at DESC LIMIT ?",
            [*bind, key, top_k],
        )
        return [(1.0, _row_to_item(row, score=1.0)) for row in rows]

    def _by_embedding(self, where: str, bind: list[Any], qvec: list[float]) -> list[tuple[float, MemoryItem]]:
        rows = self._rows(f"SELECT {_COLUMNS} FROM memory_v2 m WHERE {where}", bind)
        out: list[tuple[float, MemoryItem]] = []
        for row in rows:
            score = _cosine(qvec, _unpack(row[8])) if (qvec and row[8]) else 0.0
            out.append((score, _row_to_item(row, score=score)))
        return out

    def _by_keywords(self, where: str, bind: list[Any], query: str, top_k: int) -> list[tuple[float, MemoryItem]]:
        """BM25 over the FTS5 index, keeping rows that cover enough of the query.

        The score blends term coverage with BM25 relative to the best hit, both
        in 0..1, so callers can compare and threshold scores. Rows that match
        none of the query terms are never returned.
        """
        terms = query_terms(query)
        if not terms:
            return []
        if self._fts:
            # BM25 in SQLite is lower-is-better; negate to get higher-is-better.
            rows = self._rows(
                f"SELECT {_COLUMNS}, m.terms, -bm25(memory_fts) FROM memory_fts "
                f"JOIN memory_v2 m ON m.rowid = memory_fts.rowid "
                f"WHERE memory_fts MATCH ? AND {where} ORDER BY bm25(memory_fts) LIMIT ?",
                [fts_match(terms), *bind, max(top_k * 5, 50)],
            )
        else:
            rows = [
                (*row, None)
                for row in self._rows(f"SELECT {_COLUMNS}, m.terms FROM memory_v2 m WHERE {where}", bind)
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
            out.append((score, _row_to_item(row, score=score)))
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
