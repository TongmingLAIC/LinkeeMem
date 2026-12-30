"""跨实例协调原语（Lease、Outbox）的 SQLite 实现。

单机轻量模式暂时不用它们；为多实例后端准备的通用代码路径，认领只用条件更新（CAS），
不依赖 SKIP LOCKED，便于以后移植到达梦、OceanBase 等没有该语法的库。
时间是 ISO 8601 UTC 字符串，字典序即先后顺序。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SqliteLease:
    """带过期时间的租约：同一名字同时只有一个持有者。"""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.db.execute("""CREATE TABLE IF NOT EXISTS leases (
            name TEXT PRIMARY KEY NOT NULL, holder TEXT NOT NULL,
            expires_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")

    def acquire(self, name: str, holder: str, ttl_seconds: int) -> bool:
        now = _now()
        expires = _iso(now + timedelta(seconds=max(1, ttl_seconds)))
        cur = self.db.execute(
            """INSERT INTO leases(name, holder, expires_at, updated_at) VALUES(?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET holder=excluded.holder,
                 expires_at=excluded.expires_at, updated_at=excluded.updated_at
               WHERE leases.holder=excluded.holder OR leases.expires_at<=?""",
            (name, holder, expires, _iso(now), _iso(now)),
        )
        return cur.rowcount == 1

    def renew(self, name: str, holder: str, ttl_seconds: int) -> bool:
        expires = _iso(_now() + timedelta(seconds=max(1, ttl_seconds)))
        cur = self.db.execute(
            "UPDATE leases SET expires_at=?, updated_at=? WHERE name=? AND holder=?",
            (expires, _iso(_now()), name, holder),
        )
        return cur.rowcount == 1

    def release(self, name: str, holder: str) -> None:
        self.db.execute("DELETE FROM leases WHERE name=? AND holder=?", (name, holder))

    def holder(self, name: str) -> str:
        row = self.db.execute("SELECT holder, expires_at FROM leases WHERE name=?", (name,)).fetchone()
        if row is None or row[1] <= _iso(_now()):
            return ""
        return str(row[0])


class SqliteOutbox:
    """投递箱：add 与业务写入同事务；claim 先到先得，失败按 next_at 退避。"""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.db.execute("""CREATE TABLE IF NOT EXISTS outbox (
            id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(payload)),
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            worker TEXT NOT NULL DEFAULT '', claimed_until TEXT NOT NULL DEFAULT '',
            next_at TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox(status, next_at)")

    def add(self, conn: sqlite3.Connection, kind: str, key: str, payload: dict) -> str:
        oid = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO outbox(id, kind, key, payload, created_at) VALUES(?,?,?,?,?)",
            (oid, kind, key, json.dumps(payload, ensure_ascii=False), _iso(_now())),
        )
        return oid

    def claim(self, worker: str, limit: int, lease_seconds: int) -> list[dict]:
        now = _now()
        stamp = _iso(now)
        expires = _iso(now + timedelta(seconds=max(1, lease_seconds)))
        rows = self.db.execute(
            """SELECT id FROM outbox
               WHERE (status='pending' AND (next_at='' OR next_at<=?))
                  OR (status='claimed' AND claimed_until<=?)
               ORDER BY created_at LIMIT ?""",
            (stamp, stamp, max(1, limit)),
        ).fetchall()
        claimed = []
        for (oid,) in rows:
            # CAS：并发认领时只有一个实例能改到这一行。
            cur = self.db.execute(
                """UPDATE outbox SET status='claimed', worker=?, claimed_until=?,
                          attempts=attempts+1
                   WHERE id=? AND ((status='pending' AND (next_at='' OR next_at<=?))
                                OR (status='claimed' AND claimed_until<=?))""",
                (worker, expires, oid, stamp, stamp),
            )
            if cur.rowcount != 1:
                continue
            row = self.db.execute("SELECT id, kind, key, payload, attempts FROM outbox WHERE id=?",
                                  (oid,)).fetchone()
            claimed.append({"id": row[0], "kind": row[1], "key": row[2],
                            "payload": json.loads(row[3]), "attempts": row[4]})
        return claimed

    def done(self, outbox_id: str) -> None:
        self.db.execute("DELETE FROM outbox WHERE id=?", (outbox_id,))

    def retry(self, outbox_id: str, delay_seconds: int, error: str = "") -> None:
        next_at = _iso(_now() + timedelta(seconds=max(0, delay_seconds)))
        self.db.execute(
            """UPDATE outbox SET status='pending', worker='', claimed_until='',
                      next_at=?, last_error=? WHERE id=?""",
            (next_at, error, outbox_id),
        )
