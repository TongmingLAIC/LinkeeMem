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
import re
import sqlite3
import struct
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable, Literal, Sequence

from linkeemem.engine.core.errors import CapabilityError
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.protocols import EmbeddingProvider, MemoryItem
from linkeemem.engine.core.registry import memory_registry

_log = get_logger("memory.sqlite")

Scope = Literal["global", "profile", "session"]
Kind = Literal["preference", "decision", "workflow", "summary", "experience", "skill", "fact"]

# Hybrid retrieval: cosine is primary, IDF lexical coverage is a weighted
# tiebreak (chosen over pure fusion on a 10-benchmark offline replay — it
# keeps semantic generalization while exact-term evidence breaks near-ties).
_HYBRID_LEXICAL_W = 0.1
_BM25_K1 = 1.2
_BM25_B = 0.75

_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def _tokenize(text: str) -> list[str]:
    """Lowercase word tokens + CJK character bigrams (CJK has no spaces)."""
    tokens = _WORD_RE.findall(text.lower())
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


# Long memories are embedded as overlapping windows so matches deep inside a
# document still surface; the blob stores a small (n, dim) header followed by
# n vectors. Legacy blobs (raw packed floats, no matching header) decode as a
# single window.
_WINDOW_CHARS = 1200
_WINDOW_OVERLAP = 200
_WINDOW_MAX = 4
_WINDOW_MAGIC = 0x6C6B31  # "lk1"


def _window_slices(length: int) -> list[tuple[int, int]]:
    if length <= _WINDOW_CHARS:
        return [(0, length)]
    step = _WINDOW_CHARS - _WINDOW_OVERLAP
    out = []
    start = 0
    while start < length and len(out) < _WINDOW_MAX:
        end = min(start + _WINDOW_CHARS, length)
        out.append((start, end))
        if end >= length:
            break
        start += step
    return out


def _pack_windows(vecs: list[list[float]]) -> bytes:
    n = len(vecs)
    dim = len(vecs[0]) if vecs else 0
    header = struct.pack("<3I", _WINDOW_MAGIC, n, dim)
    return header + b"".join(_pack(v) for v in vecs)


def _unpack_windows(blob: bytes) -> list[list[float]]:
    if len(blob) >= 12:
        magic, n, dim = struct.unpack("<3I", blob[:12])
        if magic == _WINDOW_MAGIC and n > 0 and dim > 0 and 12 + n * dim * 4 == len(blob):
            data = struct.unpack(f"<{n * dim}f", blob[12:])
            return [list(data[i * dim : (i + 1) * dim]) for i in range(n)]
    return [_unpack(blob)]  # legacy single-vector blob


# ----------------------------------------------------------------- helpers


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
    rid, scope, profile, session_id, kind, status, content, meta_json, _emb, created_at, _updated, _archived = row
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
            windows = [content[s:e] for s, e in _window_slices(len(content))]
            vecs = await self._embedding.embed_texts(windows)
            emb = _pack_windows(vecs)

        def _run() -> None:
            with closing(self._conn()) as conn, conn:
                conn.execute(
                    "INSERT INTO memory_v2 ("
                    "id, scope, profile, session_id, kind, status, content, metadata, "
                    "embedding, created_at, updated_at, archived_at"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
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
        # advanced — let callers tune the per-scope budget for ablation
        per_scope: dict[str, int] | None = None,
    ) -> list[MemoryItem]:
        valid_scopes = {"session", "profile", "global"}
        allowed_scopes = valid_scopes if scope_filter is None else set(scope_filter)
        invalid_scopes = allowed_scopes - valid_scopes
        if invalid_scopes:
            raise CapabilityError(
                "memory", f"unsupported scope filter: {sorted(invalid_scopes)!r}"
            )
        if not allowed_scopes:
            return []

        # Default per-scope budget: 2 (session) + 4 (profile) + 2 (global) = 8.
        # top_k scales the budgets so `top_k` is not silently capped at 8:
        # the profile scope (the memory pool callers query) gets the slack.
        budgets: dict[str, int] = {
            "session": 2 if "session" in allowed_scopes else 0,
            "profile": 4 if "profile" in allowed_scopes else 0,
            "global": 2 if "global" in allowed_scopes else 0,
        }
        if per_scope:
            budgets.update({
                k: v for k, v in per_scope.items()
                if k in budgets and k in allowed_scopes
            })
        elif top_k > sum(budgets.values()):
            budgets["profile" if budgets.get("profile") else "session"] += (
                top_k - sum(budgets.values())
            )

        # If no embedding, fall back to lexical scoring within the same
        # scope filters so the contract stays identical.
        scoring = self._score_with_embedding if self._embedding else self._score_lexical
        qv = await self._embedding.embed_query(query) if self._embedding else None

        merged: list[MemoryItem] = []
        seen: set[str] = set()

        async def _slice(scope: Scope, where: str, params: list[Any], budget: int) -> list[MemoryItem]:
            if budget <= 0:
                return []
            return await asyncio.to_thread(
                self._select_and_score,
                scope=scope,
                where=where,
                params=params,
                budget=budget,
                kinds=list(kinds) if kinds else None,
                include_archived=include_archived,
                qvec=qv,
                lexical_query=query,
                scoring=scoring,
            )

        # session
        if session_id and budgets["session"] > 0:
            for item in await _slice(
                "session",
                "scope='session' AND session_id=?",
                [session_id],
                budgets["session"],
            ):
                if item.id not in seen:
                    seen.add(item.id)
                    merged.append(item)

        # profile
        if profile and budgets["profile"] > 0:
            for item in await _slice(
                "profile",
                "scope='profile' AND profile=?",
                [profile],
                budgets["profile"],
            ):
                if item.id not in seen:
                    seen.add(item.id)
                    merged.append(item)

        # global
        if budgets["global"] > 0:
            for item in await _slice(
                "global",
                "scope='global'",
                [],
                budgets["global"],
            ):
                if item.id not in seen:
                    seen.add(item.id)
                    merged.append(item)

        # Final rank: by score desc, but keep stable scope ordering for ties
        # so session-level prefs still win over global on equal-score items.
        merged.sort(key=lambda m: (-m.score, _scope_priority(m.scope)))
        return merged[:top_k]

    # ------------------------------------------------------------- get

    async def get(self, item_id: str) -> MemoryItem | None:
        """Return one item by id, active or archived, or None if it does not exist."""

        def _run() -> MemoryItem | None:
            with closing(self._conn()) as conn, conn:
                row = conn.execute(
                    "SELECT id, scope, profile, session_id, kind, status, content, metadata, "
                    "embedding, created_at, updated_at, archived_at FROM memory_v2 WHERE id=?",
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

    def _select_and_score(
        self,
        *,
        scope: Scope,
        where: str,
        params: list[Any],
        budget: int,
        kinds: list[str] | None,
        include_archived: bool,
        qvec: list[float] | None,
        lexical_query: str,
        scoring,
    ) -> list[MemoryItem]:
        clauses = [where]
        bind: list[Any] = list(params)
        if not include_archived:
            clauses.append("status='active'")
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            bind.extend(kinds)
        sql = (
            "SELECT id, scope, profile, session_id, kind, status, content, metadata, "
            "embedding, created_at, updated_at, archived_at "
            "FROM memory_v2 WHERE " + " AND ".join(clauses)
        )
        with closing(self._conn()) as conn, conn:
            rows = conn.execute(sql, bind).fetchall()
        if not rows:
            return []
        scored = scoring(rows, qvec=qvec, lexical_query=lexical_query)
        scored.sort(key=lambda pair: -pair[0])
        return [item for _, item in scored[:budget]]

    @staticmethod
    def _lexical_scores(rows: Iterable[tuple], *, lexical_query: str) -> list[float]:
        """IDF-weighted BM25 coverage over candidate rows, CJK-aware.

        Scores live in [0, 1]-ish space (coverage of the query's IDF mass)
        so they can be blended with cosine similarity. A small substring
        bonus rewards exact containment, which term-level matching misses
        for multi-word answers.
        """
        rows = list(rows)
        q_tokens = _tokenize(lexical_query)
        if not rows or not q_tokens:
            return [0.0] * len(rows)
        q_norm = re.sub(r"\s+", " ", lexical_query.lower()).strip()
        doc_tokens = [_tokenize(row[6] or "") for row in rows]
        doc_sets = [set(t) for t in doc_tokens]
        n = len(rows)
        df: dict[str, int] = {}
        for s in doc_sets:
            for t in s:
                df[t] = df.get(t, 0) + 1
        avg_len = sum(len(t) for t in doc_tokens) / n or 1.0
        idf = {
            t: math.log(1 + (n - df_t + 0.5) / (df_t + 0.5))
            for t, df_t in df.items()
        }
        total_idf = sum(idf.get(t, 0.0) for t in set(q_tokens)) or 1.0
        scores: list[float] = []
        for i, toks in enumerate(doc_tokens):
            s = doc_sets[i]
            bm25 = 0.0
            for t in set(q_tokens):
                if t not in s:
                    continue
                tf = toks.count(t)
                idf_t = idf.get(t, 0.0)
                bm25 += idf_t * (tf * (_BM25_K1 + 1)) / (
                    tf + _BM25_K1 * (1 - _BM25_B + _BM25_B * len(toks) / avg_len)
                )
            coverage = min(bm25 / total_idf, 1.5) / 1.5
            bonus = 0.15 if q_norm and q_norm in (rows[i][6] or "").lower() else 0.0
            scores.append(min(coverage + bonus, 1.0))
        return scores

    @classmethod
    def _score_lexical(
        cls,
        rows: Iterable[tuple],
        *,
        qvec: list[float] | None,  # unused
        lexical_query: str,
    ) -> list[tuple[float, MemoryItem]]:
        rows = list(rows)
        scores = cls._lexical_scores(rows, lexical_query=lexical_query)
        return [
            (sc, _row_to_item(row, score=sc))
            for sc, row in zip(scores, rows)
        ]

    @classmethod
    def _score_with_embedding(
        cls,
        rows: Iterable[tuple],
        *,
        qvec: list[float] | None,
        lexical_query: str,
    ) -> list[tuple[float, MemoryItem]]:
        """Hybrid: cosine similarity primary, IDF lexical coverage as a
        weighted tiebreak (semantic match dominates; exact-term evidence
        breaks near-ties and rescues rows whose embedding is missing)."""
        rows = list(rows)
        if not rows:
            return []
        lex = cls._lexical_scores(rows, lexical_query=lexical_query)
        out: list[tuple[float, MemoryItem]] = []
        for sc_lex, row in zip(lex, rows):
            emb_blob = row[8]
            cos = 0.0
            if qvec and emb_blob:
                # multi-window memory: the best-matching window represents it
                cos = max(_cosine(qvec, w) for w in _unpack_windows(emb_blob))
            score = cos + _HYBRID_LEXICAL_W * sc_lex
            out.append((score, _row_to_item(row, score=score)))
        return out


def _scope_priority(scope: str) -> int:
    return {"session": 0, "profile": 1, "global": 2}.get(scope, 9)
