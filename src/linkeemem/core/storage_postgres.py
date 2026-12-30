"""PostgreSQL 参考后端：实现 storage.py 的接口约定，作为企业多实例部署的目标存储。

需要可选依赖 psycopg（阶段 1 只实现并附带契约测试，默认轻量模式不会用到）。
全文检索沿用应用层切好的 terms 文本，用表达式 GIN 索引与 simple 配置的 tsquery，不依赖中文分词扩展。
向量目前是 bytea 上的暴力余弦，后续可加 pgvector 的 VectorIndex 实现。
"""
from __future__ import annotations

import json
import re
import struct
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .dialect import POSTGRES
from .scope import Scope
from .search_text import index_terms
from .storage import Capabilities
from .storage_sqlite import SqliteBlobStore

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

_TABLES = (
    "schema_meta", "memories", "sources", "segments", "evidence", "memory_vec",
    "segment_anchors", "events", "event_keys", "event_segments", "entities", "mentions",
    "tidy_proposals", "tidy_dismissed_pairs", "tidy_notices", "topic_confirmations",
    "departure_log", "withdrawn_sources", "jobs", "settings", "tasks", "leases", "outbox",
)

_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS memories (
        id TEXT PRIMARY KEY NOT NULL, text TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'fact',
        subject TEXT NOT NULL DEFAULT '', person TEXT NOT NULL DEFAULT '', layer TEXT NOT NULL DEFAULT 'member',
        project TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT NULL DEFAULT '',
        valid_from TEXT NOT NULL DEFAULT '', valid_to TEXT NOT NULL DEFAULT '',
        recorded_at TEXT NOT NULL DEFAULT '', superseded_at TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active', supersedes TEXT NOT NULL DEFAULT '',
        superseded_by TEXT NOT NULL DEFAULT '', confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
        source_tier TEXT NOT NULL DEFAULT 'direct', origin TEXT NOT NULL DEFAULT 'agent',
        conflict_group TEXT NOT NULL DEFAULT '', terms TEXT NOT NULL DEFAULT '',
        metadata TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT 'profile', session_id TEXT NOT NULL DEFAULT '',
        public_kind TEXT NOT NULL DEFAULT '', content_key TEXT NOT NULL DEFAULT '',
        archived_at TEXT NOT NULL DEFAULT '', archived_by TEXT NOT NULL DEFAULT '',
        recall_count INTEGER NOT NULL DEFAULT 0, last_recalled_at TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS idx_memories_content ON memories(content_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_memories_terms ON memories USING GIN (to_tsvector('simple', terms))",
    """CREATE TABLE IF NOT EXISTS sources (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, person TEXT NOT NULL,
        layer TEXT NOT NULL DEFAULT 'member', project TEXT NOT NULL DEFAULT '',
        device_id TEXT NOT NULL DEFAULT '', device_type TEXT NOT NULL DEFAULT '',
        agent TEXT NOT NULL DEFAULT '', session_key TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '', content_hash TEXT NOT NULL DEFAULT '',
        occurred_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '',
        meta TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS segments (
        id TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
        seq INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL, text TEXT NOT NULL,
        locator TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT '', content_key TEXT NOT NULL DEFAULT '',
        terms TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
        archived_at TEXT NOT NULL DEFAULT '', expires_at TEXT NOT NULL DEFAULT '',
        meta TEXT NOT NULL DEFAULT '{}', external_id TEXT NOT NULL DEFAULT '',
        archived_by TEXT NOT NULL DEFAULT '', UNIQUE(source_id, seq))""",
    "CREATE INDEX IF NOT EXISTS idx_segments_terms ON segments USING GIN (to_tsvector('simple', terms))",
    """CREATE TABLE IF NOT EXISTS evidence (
        memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
        segment_id TEXT NOT NULL REFERENCES segments(id), method TEXT NOT NULL DEFAULT 'agent',
        confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0, created_at TEXT NOT NULL DEFAULT '',
        withdrawn_at TEXT NOT NULL DEFAULT '', PRIMARY KEY(memory_id, segment_id))""",
    """CREATE TABLE IF NOT EXISTS memory_vec (
        id TEXT PRIMARY KEY NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
        model TEXT NOT NULL, dim INTEGER NOT NULL CHECK(dim > 0),
        vec BYTEA NOT NULL, updated_at DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS segment_anchors (
        segment_id TEXT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(kind, value, segment_id))""",
    """CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY NOT NULL, person TEXT NOT NULL, layer TEXT NOT NULL DEFAULT 'member',
        project TEXT NOT NULL DEFAULT '', start_at TEXT NOT NULL DEFAULT '', end_at TEXT NOT NULL DEFAULT '',
        member_count INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
        card_memory_id TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS event_keys (
        person TEXT NOT NULL, key_kind TEXT NOT NULL, key_value TEXT NOT NULL,
        event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        PRIMARY KEY(person, key_kind, key_value))""",
    """CREATE TABLE IF NOT EXISTS event_segments (
        event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        segment_id TEXT NOT NULL UNIQUE REFERENCES segments(id),
        how TEXT NOT NULL DEFAULT 'anchor', confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
        revoked_at TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(event_id, segment_id))""",
    """CREATE TABLE IF NOT EXISTS entities (
        id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'term',
        category TEXT NOT NULL DEFAULT '', aliases TEXT NOT NULL DEFAULT '[]',
        english TEXT NOT NULL DEFAULT '', definition TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL, UNIQUE(project, name))""",
    """CREATE TABLE IF NOT EXISTS mentions (
        entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
        segment_id TEXT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
        method TEXT NOT NULL DEFAULT 'vocabulary', PRIMARY KEY(entity_id, segment_id))""",
    """CREATE TABLE IF NOT EXISTS tidy_proposals (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, layer TEXT NOT NULL,
        person TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '', targets TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}', reason TEXT NOT NULL DEFAULT '', detector TEXT NOT NULL,
        score DOUBLE PRECISION, created_at DOUBLE PRECISION NOT NULL, status TEXT NOT NULL DEFAULT 'open',
        decided_by TEXT, decided_at DOUBLE PRECISION, decision TEXT)""",
    """CREATE TABLE IF NOT EXISTS tidy_dismissed_pairs (
        a TEXT NOT NULL, b TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(a, b))""",
    """CREATE TABLE IF NOT EXISTS tidy_notices (
        proposal TEXT NOT NULL, person TEXT NOT NULL, memory TEXT NOT NULL, result TEXT NOT NULL,
        reason TEXT NOT NULL, shown INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(proposal, person, memory))""",
    """CREATE TABLE IF NOT EXISTS topic_confirmations (
        digest TEXT PRIMARY KEY NOT NULL, person TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL,
        ids TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS departure_log (
        person TEXT PRIMARY KEY NOT NULL, departed_at DOUBLE PRECISION NOT NULL,
        purge_at DOUBLE PRECISION NOT NULL, status TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS withdrawn_sources (
        memory_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, PRIMARY KEY(memory_id, kind, ref))""",
    """CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
        payload TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending',
        worker TEXT NOT NULL DEFAULT '', claimed_until TEXT NOT NULL DEFAULT '',
        next_at TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS leases (
        name TEXT PRIMARY KEY NOT NULL, holder TEXT NOT NULL,
        expires_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS outbox (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL DEFAULT '',
        payload TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, worker TEXT NOT NULL DEFAULT '',
        claimed_until TEXT NOT NULL DEFAULT '', next_at TEXT NOT NULL DEFAULT '',
        last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)""",
)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _coverage(terms: list[str], indexed: str) -> float:
    wanted = {t for t in terms if t}
    if not wanted or not indexed:
        return 0.0
    return len(wanted.intersection(indexed.split())) / len(wanted)


def _tsquery(terms: list[str]) -> str:
    """simple 配置下 OR 查询；术语由应用层切分，去掉会破坏 tsquery 语法的字符。"""
    cleaned = [re.sub(r"[^\w一-鿿]+", "", t) for t in terms]
    return " | ".join(t for t in cleaned if t)


def _load_psycopg():
    try:
        import psycopg  # type: ignore[import-not-found]
        from psycopg.rows import dict_row  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - 可选依赖
        raise ValueError("使用 postgres 后端需要安装 psycopg（可选依赖），请先安装后再配置数据库连接串") from exc
    return psycopg, dict_row


class PostgresBackend:
    def __init__(self, dsn: str, *, schema: str = "", blob_root: Path | None = None,
                 vector_model: str = "default", create: bool = True) -> None:
        if schema and not _SCHEMA_NAME.match(schema):
            raise ValueError("schema 名只允许小写字母、数字和下划线，且以字母或下划线开头")
        self.dsn = dsn
        self.schema = schema
        self._psycopg, self._dict_row = _load_psycopg()
        self.memory = PostgresMemoryStore(self)
        self.text = PostgresTextIndex(self)
        self.vector = PostgresVectorIndex(self, model=vector_model)
        self.tasks = PostgresTaskQueue(self)
        root = blob_root or (Path.cwd() / "data" / "memory" / "blobs")
        self.blobs = SqliteBlobStore(root)
        if create:
            self.ensure_schema()

    def _qualified(self, table: str) -> str:
        return f"{self.schema}.{table}" if self.schema else table

    def connect(self, *, readonly: bool = False) -> Any:
        conn = self._psycopg.connect(self.dsn, row_factory=self._dict_row, autocommit=False)
        if self.schema:
            conn.execute(f"SET search_path TO {self.schema}, public")
        if readonly:
            conn.execute("SET default_transaction_read_only = on")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        conn = self.connect()
        try:
            with conn.transaction():
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _read(self) -> Iterator[Any]:
        conn = self.connect(readonly=True)
        try:
            yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        conn = self.connect()
        try:
            with conn.transaction():
                if self.schema:
                    conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")
                    conn.execute(f"SET search_path TO {self.schema}, public")
                for statement in _DDL:
                    conn.execute(statement)
        finally:
            conn.close()

    def capabilities(self) -> Capabilities:
        return Capabilities(name="postgres", full_text=True, json_query=True, vector="brute",
                            skip_locked=True, empty_string_is_null=False)

    def dialect(self) -> Any:
        return POSTGRES

    def outbox(self, conn: Any) -> "PostgresOutbox":
        return PostgresOutbox(conn, self._qualified)

    def lease(self, conn: Any) -> "PostgresLease":
        return PostgresLease(conn, self._qualified)


class PostgresMemoryStore:
    def __init__(self, backend: PostgresBackend) -> None:
        self.backend = backend

    def get(self, memory_id: str) -> dict | None:
        from .visibility import memory_hit

        with self.backend._read() as conn:
            row = conn.execute("SELECT m.* FROM memories m WHERE m.id=%s", (memory_id,)).fetchone()
        return memory_hit(row) if row is not None else None

    def insert(self, record: dict) -> str:
        base = {
            "id": uuid.uuid4().hex, "text": "", "kind": "fact", "person": "", "layer": "member",
            "project": "", "occurred_at": "", "valid_from": "", "valid_to": "",
            "recorded_at": _iso(_now()), "status": "active", "metadata": "{}", "scope": "profile",
            "public_kind": "",
        }
        base.update(record)
        if isinstance(base.get("metadata"), dict):
            base["metadata"] = json.dumps(base["metadata"], ensure_ascii=False)
        base.setdefault("terms", index_terms(base.get("text", "")))
        cols = list(base)
        sql = f"INSERT INTO memories({','.join(cols)}) VALUES({','.join(['%s'] * len(cols))})"
        with self.backend.transaction() as conn:
            conn.execute(sql, [base[c] for c in cols])
        return base["id"]

    def candidates(self, scope: Scope, terms: list[str], limit: int) -> list[dict]:
        terms = [t for t in terms if t]
        query = _tsquery(terms)
        if not terms or not query:
            return []
        sql, args = scope.sql(self.backend.dialect())
        with self.backend._read() as conn:
            rows = conn.execute(
                "SELECT m.id,m.terms FROM memories m "
                "WHERE to_tsvector('simple', coalesce(m.terms,'')) @@ to_tsquery('simple', %s) "
                f"AND ({sql}) ORDER BY ts_rank(to_tsvector('simple', coalesce(m.terms,'')), "
                "to_tsquery('simple', %s)) DESC LIMIT %s",
                [query, *args, query, max(1, limit)],
            ).fetchall()
        out = []
        for row in rows:
            cov = _coverage(terms, row["terms"] or "")
            if cov >= 0.2:
                out.append({"id": row["id"], "score": round(cov, 4)})
        return out[:max(1, limit)]

    def page(self, scope: Scope, limit: int, cursor: str = "") -> list[dict]:
        from .visibility import memory_hit

        try:
            offset = max(0, int(cursor or 0))
        except ValueError:
            offset = 0
        sql, args = scope.sql(self.backend.dialect())
        with self.backend._read() as conn:
            rows = conn.execute(
                f"SELECT m.* FROM memories m WHERE ({sql}) "
                "ORDER BY m.recorded_at DESC, m.id DESC LIMIT %s OFFSET %s",
                [*args, max(1, limit), offset],
            ).fetchall()
        return [memory_hit(r) for r in rows]

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        with self.backend.transaction() as conn:
            yield conn


class PostgresTextIndex:
    def __init__(self, backend: PostgresBackend) -> None:
        self.backend = backend

    def search(self, scope: Scope, terms: list[str], limit: int) -> list[tuple[str, float]]:
        terms = [t for t in terms if t]
        query = _tsquery(terms)
        if not terms or not query:
            return []
        sql, args = scope.sql(self.backend.dialect())
        with self.backend._read() as conn:
            rows = conn.execute(
                "SELECT m.id,m.terms FROM memories m "
                "WHERE to_tsvector('simple', coalesce(m.terms,'')) @@ to_tsquery('simple', %s) "
                f"AND ({sql}) LIMIT %s",
                [query, *args, max(1, limit)],
            ).fetchall()
        result = []
        for row in rows:
            cov = _coverage(terms, row["terms"] or "")
            if cov >= 0.2:
                result.append((row["id"], round(cov, 4)))
        return result

    def update(self, memory_id: str, terms: str) -> None:
        with self.backend.transaction() as conn:
            conn.execute("UPDATE memories SET terms=%s WHERE id=%s", (terms, memory_id))

    def delete(self, memory_id: str) -> None:
        # 索引是 terms 上的表达式，清空 terms 即删除索引条目，记忆本身不动。
        with self.backend.transaction() as conn:
            conn.execute("UPDATE memories SET terms='' WHERE id=%s", (memory_id,))


class PostgresVectorIndex:
    def __init__(self, backend: PostgresBackend, model: str = "default") -> None:
        self.backend = backend
        self.model = model

    def upsert(self, memory_id: str, vector: list[float]) -> None:
        data = struct.pack(f"<{len(vector)}f", *[float(v) for v in vector])
        with self.backend.transaction() as conn:
            conn.execute(
                "INSERT INTO memory_vec(id,model,dim,vec,updated_at) VALUES(%s,%s,%s,%s,%s) "
                "ON CONFLICT(id) DO UPDATE SET model=excluded.model,dim=excluded.dim,"
                "vec=excluded.vec,updated_at=excluded.updated_at",
                (memory_id, self.model, len(vector), data, _now().timestamp()),
            )

    def delete(self, memory_ids: list[str]) -> None:
        if not memory_ids:
            return
        with self.backend.transaction() as conn:
            conn.execute("DELETE FROM memory_vec WHERE id = ANY(%s)", (list(memory_ids),))

    def search(self, scope: Scope, vector: list[float], k: int) -> list[tuple[str, float]]:
        import numpy as np

        dim = len(vector)
        if dim <= 0 or k <= 0:
            return []
        query = np.asarray(vector, dtype="<f4")
        norm = float(np.linalg.norm(query))
        if not norm or not np.isfinite(norm):
            return []
        sql, args = scope.sql(self.backend.dialect())
        with self.backend._read() as conn:
            rows = conn.execute(
                "SELECT v.id,v.vec FROM memories m JOIN memory_vec v ON v.id=m.id "
                f"WHERE ({sql}) AND v.model=%s AND v.dim=%s AND length(v.vec)=%s",
                [*args, self.model, dim, dim * 4],
            ).fetchall()
        if not rows:
            return []
        matrix = np.frombuffer(b"".join(bytes(r["vec"]) for r in rows), dtype="<f4").reshape(-1, dim)
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            similarity = (matrix @ query) / (np.linalg.norm(matrix, axis=1) * norm)
        order = np.argsort(-similarity)
        picked = order[(similarity[order] >= 0.4) & np.isfinite(similarity[order])][:k]
        return [(rows[i]["id"], float(similarity[i])) for i in picked]


class PostgresTaskQueue:
    def __init__(self, backend: PostgresBackend) -> None:
        self.backend = backend

    def enqueue(self, kind: str, ref: str, payload: dict | None = None) -> str:
        tid = uuid.uuid4().hex
        with self.backend.transaction() as conn:
            conn.execute(
                "INSERT INTO tasks(id,kind,ref,payload,created_at) VALUES(%s,%s,%s,%s,%s)",
                (tid, kind, ref, json.dumps(payload or {}, ensure_ascii=False), _iso(_now())),
            )
        return tid

    def claim(self, worker: str, kinds: list[str], lease_seconds: int, limit: int = 1) -> list[dict]:
        if not kinds:
            return []
        now = _now()
        expires = _iso(now + timedelta(seconds=max(1, lease_seconds)))
        with self.backend.transaction() as conn:
            rows = conn.execute(
                """UPDATE tasks SET status='running', worker=%s, claimed_until=%s, attempts=attempts+1
                   WHERE id IN (
                       SELECT id FROM tasks WHERE kind = ANY(%s)
                         AND ((status='pending' AND (next_at='' OR next_at::timestamptz<=now()))
                           OR (status='running' AND claimed_until::timestamptz<=now()))
                       ORDER BY created_at LIMIT %s FOR UPDATE SKIP LOCKED)
                   RETURNING id,kind,ref,payload,attempts""",
                (worker, expires, list(kinds), max(1, limit)),
            ).fetchall()
        return [{"id": r["id"], "kind": r["kind"], "ref": r["ref"],
                 "payload": json.loads(r["payload"] or "{}"), "attempts": r["attempts"]} for r in rows]

    def complete(self, task_id: str, worker: str) -> None:
        with self.backend.transaction() as conn:
            conn.execute("UPDATE tasks SET status='done', worker=%s, claimed_until='' "
                         "WHERE id=%s AND worker=%s", (worker, task_id, worker))

    def fail(self, task_id: str, worker: str, retry_after_seconds: int = 0) -> None:
        next_at = _iso(_now() + timedelta(seconds=max(0, retry_after_seconds)))
        with self.backend.transaction() as conn:
            conn.execute("UPDATE tasks SET status='pending', worker='', claimed_until='', next_at=%s "
                         "WHERE id=%s AND worker=%s", (next_at, task_id, worker))

    def reclaim_expired(self) -> int:
        with self.backend.transaction() as conn:
            cur = conn.execute("UPDATE tasks SET status='pending', worker='', claimed_until='' "
                               "WHERE status='running' AND claimed_until::timestamptz<=now()")
            return cur.rowcount or 0


class PostgresLease:
    def __init__(self, conn: Any, qualify: Any = lambda name: name) -> None:
        self.conn = conn
        self.table = qualify("leases")

    def acquire(self, name: str, holder: str, ttl_seconds: int) -> bool:
        now = _now()
        expires = _iso(now + timedelta(seconds=max(1, ttl_seconds)))
        row = self.conn.execute(
            f"""INSERT INTO {self.table}(name, holder, expires_at, updated_at) VALUES(%s,%s,%s,%s)
                ON CONFLICT(name) DO UPDATE SET holder=excluded.holder,
                  expires_at=excluded.expires_at, updated_at=excluded.updated_at
                WHERE {self.table}.holder=excluded.holder
                   OR {self.table}.expires_at::timestamptz<=excluded.updated_at::timestamptz
                RETURNING name""",
            (name, holder, expires, _iso(now)),
        ).fetchone()
        return row is not None

    def renew(self, name: str, holder: str, ttl_seconds: int) -> bool:
        now = _now()
        expires = _iso(now + timedelta(seconds=max(1, ttl_seconds)))
        cur = self.conn.execute(
            f"UPDATE {self.table} SET expires_at=%s, updated_at=%s WHERE name=%s AND holder=%s",
            (expires, _iso(now), name, holder),
        )
        return (cur.rowcount or 0) == 1

    def release(self, name: str, holder: str) -> None:
        self.conn.execute(f"DELETE FROM {self.table} WHERE name=%s AND holder=%s", (name, holder))

    def holder(self, name: str) -> str:
        row = self.conn.execute(
            f"SELECT holder, expires_at FROM {self.table} WHERE name=%s AND expires_at::timestamptz>now()",
            (name,),
        ).fetchone()
        return str(row["holder"]) if row else ""


class PostgresOutbox:
    def __init__(self, conn: Any, qualify: Any = lambda name: name) -> None:
        self.conn = conn
        self.table = qualify("outbox")

    def add(self, conn: Any, kind: str, key: str, payload: dict) -> str:
        oid = uuid.uuid4().hex
        conn.execute(
            f"INSERT INTO {self.table}(id, kind, key, payload, created_at) VALUES(%s,%s,%s,%s,%s)",
            (oid, kind, key, json.dumps(payload, ensure_ascii=False), _iso(_now())),
        )
        return oid

    def claim(self, worker: str, limit: int, lease_seconds: int) -> list[dict]:
        now = _now()
        expires = _iso(now + timedelta(seconds=max(1, lease_seconds)))
        rows = self.conn.execute(
            f"""UPDATE {self.table} SET status='claimed', worker=%s, claimed_until=%s,
                      attempts=attempts+1
                WHERE id IN (
                    SELECT id FROM {self.table}
                    WHERE (status='pending' AND (next_at='' OR next_at::timestamptz<=now()))
                       OR (status='claimed' AND claimed_until::timestamptz<=now())
                    ORDER BY created_at LIMIT %s FOR UPDATE SKIP LOCKED)
                RETURNING id, kind, key, payload, attempts""",
            (worker, expires, max(1, limit)),
        ).fetchall()
        return [{"id": r["id"], "kind": r["kind"], "key": r["key"],
                 "payload": json.loads(r["payload"] or "{}"), "attempts": r["attempts"]} for r in rows]

    def done(self, outbox_id: str) -> None:
        self.conn.execute(f"DELETE FROM {self.table} WHERE id=%s", (outbox_id,))

    def retry(self, outbox_id: str, delay_seconds: int, error: str = "") -> None:
        next_at = _iso(_now() + timedelta(seconds=max(0, delay_seconds)))
        self.conn.execute(
            f"UPDATE {self.table} SET status='pending', worker='', claimed_until='', "
            "next_at=%s, last_error=%s WHERE id=%s", (next_at, error, outbox_id))
