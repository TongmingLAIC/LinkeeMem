"""storage.py 接口约定的 SQLite 实现。

默认轻量模式仍走原有模块；这些适配器让以后的企业后端有可对照的参考实现，
也可以作为契约测试的第一个样本。行为与现有召回保持一致（FTS 覆盖率门槛、余弦阈值）。
"""
from __future__ import annotations

import json
import struct
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .scope import Scope
from .search_text import fts_match
from .storage import Capabilities
from .store import Store
from .visibility import memory_hit


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _coverage(terms: list[str], indexed: str) -> float:
    wanted = {t for t in terms if t}
    if not wanted or not indexed:
        return 0.0
    return len(wanted.intersection(indexed.split())) / len(wanted)


class SqliteMemoryStore:
    """单库的记忆/片段读写，可见范围由 Scope 按方言生成。"""

    def __init__(self, store: Store) -> None:
        self.store = store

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
        if "terms" not in base:
            from .search_text import index_terms

            base["terms"] = index_terms(base.get("text", ""))
        cols = list(base)
        with self.store.write() as db:
            db.execute(f"INSERT INTO memories({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                       [base[c] for c in cols])
        return base["id"]

    def get(self, memory_id: str) -> dict | None:
        with self.store.read() as db:
            if db is None:
                return None
            row = db.execute("SELECT m.* FROM memories m WHERE m.id=?", (memory_id,)).fetchone()
            return memory_hit(row) if row is not None else None

    def candidates(self, scope: Scope, terms: list[str], limit: int) -> list[dict]:
        """关键词候选：与召回相同，术语覆盖率低于 0.2 的不入选。"""
        terms = [t for t in terms if t]
        if not terms:
            return []
        sql, args = scope.sql()
        with self.store.read() as db:
            if db is None:
                return []
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
            if "memories_fts" in tables:
                rows = db.execute(
                    "SELECT m.id,m.terms,-bm25(memories_fts) FROM memories m "
                    "JOIN memories_fts ON m.rowid=memories_fts.rowid "
                    f"WHERE memories_fts MATCH ? AND ({sql}) ORDER BY bm25(memories_fts) LIMIT ?",
                    [fts_match(terms), *args, max(1, limit)],
                ).fetchall()
            else:
                rows = [(r[0], r[1], None) for r in db.execute(
                    f"SELECT m.id,m.terms FROM memories m WHERE ({sql})", args)]
        scored = []
        for key, indexed, strength in rows:
            cov = _coverage(terms, indexed or "")
            if cov >= 0.2:
                scored.append((key, cov, strength))
        best = max((s for _, _, s in scored if s is not None), default=1.0) or 1.0
        out = [{"id": k, "score": round(0.5 * cov + 0.5 * (strength if strength is not None else cov) / best, 4)}
               for k, cov, strength in scored]
        out.sort(key=lambda x: -x["score"])
        return out[:max(1, limit)]

    def page(self, scope: Scope, limit: int, cursor: str = "") -> list[dict]:
        """按发生/记录时间倒序分页；cursor 是上一页末尾的偏移量。"""
        try:
            offset = max(0, int(cursor or 0))
        except ValueError:
            offset = 0
        sql, args = scope.sql()
        with self.store.read() as db:
            if db is None:
                return []
            rows = db.execute(
                f"SELECT m.* FROM memories m WHERE ({sql}) "
                "ORDER BY m.recorded_at DESC, m.id DESC LIMIT ? OFFSET ?",
                [*args, max(1, limit), offset],
            ).fetchall()
        return [memory_hit(r) for r in rows]

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        with self.store.write() as db:
            yield db


class SqliteTextIndex:
    """倒排索引：直接使用 memories_fts 外部内容表，由触发器与 memories.terms 同步。"""

    def __init__(self, store: Store) -> None:
        self.store = store

    def search(self, scope: Scope, terms: list[str], limit: int) -> list[tuple[str, float]]:
        terms = [t for t in terms if t]
        if not terms:
            return []
        sql, args = scope.sql()
        with self.store.read() as db:
            if db is None:
                return []
            rows = db.execute(
                "SELECT m.id,m.terms FROM memories m JOIN memories_fts "
                f"ON m.rowid=memories_fts.rowid WHERE memories_fts MATCH ? AND ({sql}) "
                "ORDER BY bm25(memories_fts) LIMIT ?",
                [fts_match(terms), *args, max(1, limit)],
            ).fetchall()
        return [(r[0], round(_coverage(terms, r[1] or ""), 4)) for r in rows if _coverage(terms, r[1] or "") >= 0.2]

    def update(self, memory_id: str, terms: str) -> None:
        with self.store.write() as db:
            db.execute("UPDATE memories SET terms=? WHERE id=?", (terms, memory_id))

    def delete(self, memory_id: str) -> None:
        with self.store.write() as db:
            row = db.execute("SELECT rowid, terms FROM memories WHERE id=?", (memory_id,)).fetchone()
            if row is None:
                return
            db.execute("INSERT INTO memories_fts(memories_fts,rowid,terms) VALUES('delete',?,?)",
                       (row[0], row[1] or ""))


class SqliteVectorIndex:
    """向量索引的 SQLite 实现：memory_vec 表内暴力余弦，阈值与召回一致（0.4）。"""

    def __init__(self, store: Store, model: str = "default") -> None:
        self.store = store
        self.model = model

    def upsert(self, memory_id: str, vector: list[float]) -> None:
        data = struct.pack(f"<{len(vector)}f", *[float(v) for v in vector])
        with self.store.write() as db:
            db.execute(
                "INSERT INTO memory_vec(id,model,dim,vec,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET model=excluded.model,dim=excluded.dim,"
                "vec=excluded.vec,updated_at=excluded.updated_at",
                (memory_id, self.model, len(vector), data, _now().timestamp()),
            )

    def delete(self, memory_ids: list[str]) -> None:
        if not memory_ids:
            return
        with self.store.write() as db:
            for mid in memory_ids:
                db.execute("DELETE FROM memory_vec WHERE id=?", (mid,))

    def search(self, scope: Scope, vector: list[float], k: int) -> list[tuple[str, float]]:
        import numpy as np

        dim = len(vector)
        if dim <= 0 or k <= 0:
            return []
        query = np.asarray(vector, dtype="<f4")
        norm = float(np.linalg.norm(query))
        if not norm or not np.isfinite(norm):
            return []
        sql, args = scope.sql()
        with self.store.read() as db:
            if db is None:
                return []
            rows = db.execute(
                "SELECT v.id,v.vec FROM memories m JOIN memory_vec v ON v.id=m.id "
                f"WHERE ({sql}) AND v.model=? AND v.dim=? AND length(v.vec)=?",
                [*args, self.model, dim, dim * 4],
            ).fetchall()
        if not rows:
            return []
        matrix = np.frombuffer(b"".join(r[1] for r in rows), dtype="<f4").reshape(-1, dim)
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            similarity = (matrix @ query) / (np.linalg.norm(matrix, axis=1) * norm)
        order = np.argsort(-similarity)
        picked = order[(similarity[order] >= 0.4) & np.isfinite(similarity[order])][:k]
        return [(rows[i][0], float(similarity[i])) for i in picked]


class SqliteTaskQueue:
    """跨实例任务队列的 SQLite 实现，用 CAS 认领，不依赖 SKIP LOCKED。"""

    def __init__(self, store: Store) -> None:
        self.store = store
        with self.store.write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(payload)),
                status TEXT NOT NULL DEFAULT 'pending', worker TEXT NOT NULL DEFAULT '',
                claimed_until TEXT NOT NULL DEFAULT '', next_at TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(status, next_at)")

    def enqueue(self, kind: str, ref: str, payload: dict | None = None) -> str:
        tid = uuid.uuid4().hex
        with self.store.write() as db:
            db.execute(
                "INSERT INTO tasks(id,kind,ref,payload,created_at) VALUES(?,?,?,?,?)",
                (tid, kind, ref, json.dumps(payload or {}, ensure_ascii=False), _iso(_now())),
            )
        return tid

    def claim(self, worker: str, kinds: list[str], lease_seconds: int, limit: int = 1) -> list[dict]:
        if not kinds:
            return []
        now = _now()
        stamp = _iso(now)
        expires = _iso(now + timedelta(seconds=max(1, lease_seconds)))
        marks = ",".join("?" for _ in kinds)
        with self.store.write() as db:
            rows = db.execute(
                f"""SELECT id FROM tasks WHERE kind IN ({marks})
                    AND ((status='pending' AND (next_at='' OR next_at<=?))
                      OR (status='running' AND claimed_until<=?))
                    ORDER BY created_at LIMIT ?""",
                [*kinds, stamp, stamp, max(1, limit)],
            ).fetchall()
            claimed = []
            for (tid,) in rows:
                cur = db.execute(
                    """UPDATE tasks SET status='running', worker=?, claimed_until=?,
                              attempts=attempts+1
                       WHERE id=? AND ((status='pending' AND (next_at='' OR next_at<=?))
                                    OR (status='running' AND claimed_until<=?))""",
                    (worker, expires, tid, stamp, stamp),
                )
                if cur.rowcount != 1:
                    continue
                row = db.execute("SELECT id,kind,ref,payload,attempts FROM tasks WHERE id=?",
                                 (tid,)).fetchone()
                claimed.append({"id": row[0], "kind": row[1], "ref": row[2],
                                "payload": json.loads(row[3]), "attempts": row[4]})
        return claimed

    def complete(self, task_id: str, worker: str) -> None:
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='done', worker=?, claimed_until='' "
                       "WHERE id=? AND worker=?", (worker, task_id, worker))

    def fail(self, task_id: str, worker: str, retry_after_seconds: int = 0) -> None:
        next_at = _iso(_now() + timedelta(seconds=max(0, retry_after_seconds)))
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='pending', worker='', claimed_until='', next_at=? "
                       "WHERE id=? AND worker=?", (next_at, task_id, worker))

    def reclaim_expired(self) -> int:
        with self.store.write() as db:
            cur = db.execute("UPDATE tasks SET status='pending', worker='', claimed_until='' "
                             "WHERE status='running' AND claimed_until<=?", (_iso(_now()),))
            return cur.rowcount


class SqliteBlobStore:
    """本地目录实现；key 只能落在根目录内，不允许绝对路径或 .. 越界。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        if not key or key.startswith(("/", "\\")) or ".." in Path(key).parts:
            raise ValueError("非法的存储键")
        path = (self.root / key).resolve()
        root = self.root.resolve()
        if root != path and root not in path.parents:
            raise ValueError("非法的存储键")
        return path

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            path.unlink()


class SqliteBackend:
    """SQLite 后端的统一入口，按需构造各适配器。"""

    def __init__(self, path: Path, *, blob_root: Path | None = None, vector_model: str = "default") -> None:
        self.store = Store(path)
        self.memory = SqliteMemoryStore(self.store)
        self.text = SqliteTextIndex(self.store)
        self.vector = SqliteVectorIndex(self.store, model=vector_model)
        self.tasks = SqliteTaskQueue(self.store)
        self.blobs = SqliteBlobStore(blob_root or self.store.path.parent / "blobs")

    def capabilities(self) -> Capabilities:
        return Capabilities(name="sqlite", full_text=True, json_query=True, vector="brute",
                            skip_locked=True, empty_string_is_null=False)

    def outbox(self, conn: Any) -> Any:
        from .coordination import SqliteOutbox

        return SqliteOutbox(conn)

    def lease(self, conn: Any) -> Any:
        from .coordination import SqliteLease

        return SqliteLease(conn)
