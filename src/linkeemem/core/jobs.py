"""后台任务：租约、任务记录和定时整理线程。核心不读取产品配置，库清单和设置由调用方传入。"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone

LEASE_SECONDS = 300


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).isoformat()


def acquire(db: sqlite3.Connection, holder: str, now: float, ttl: float = LEASE_SECONDS) -> bool:
    db.execute("INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('tidy_lease', ?)",
               (_json({"holder": "", "expires_at": 0}),))
    lease = _json({"holder": holder, "expires_at": now + ttl})
    return bool(db.execute(
        """UPDATE schema_meta SET value=? WHERE key='tidy_lease' AND
           (json_extract(value,'$.expires_at')<=? OR json_extract(value,'$.holder')=?)""",
        (lease, now, holder)).rowcount)


def renew(db: sqlite3.Connection, holder: str, now: float, ttl: float = LEASE_SECONDS) -> bool:
    return bool(db.execute(
        """UPDATE schema_meta SET value=json_set(value,'$.expires_at',?)
           WHERE key='tidy_lease' AND json_extract(value,'$.holder')=?
           AND json_extract(value,'$.expires_at')>?""", (now + ttl, holder, now)).rowcount)


def release(db: sqlite3.Connection, holder: str) -> None:
    db.execute("""UPDATE schema_meta SET value='{"holder":"","expires_at":0}' WHERE key='tidy_lease'
                  AND json_extract(value,'$.holder')=?""", (holder,))


def new_holder() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"


def enqueue(db: sqlite3.Connection, kind: str, ref: str = "", *, now: float | None = None) -> str:
    now = time.time() if now is None else now
    job = "job_" + uuid.uuid4().hex
    stamp = _iso(now)
    db.execute("INSERT INTO jobs(id, kind, ref, status, attempts, created_at, updated_at) "
               "VALUES (?, ?, ?, 'queued', 0, ?, ?)", (job, kind, ref, stamp, stamp))
    return job


def claim(db: sqlite3.Connection, kind: str, *, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    row = db.execute("SELECT * FROM jobs WHERE kind=? AND status='queued' ORDER BY created_at, id LIMIT 1",
                     (kind,)).fetchone()
    if not row:
        return None
    stamp = _iso(now)
    changed = db.execute(
        "UPDATE jobs SET status='running', attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'",
        (stamp, row["id"]))
    if not changed.rowcount:
        return None
    return {**dict(row), "status": "running", "attempts": row["attempts"] + 1, "updated_at": stamp}


def finish(db: sqlite3.Connection, job_id: str, *, status: str = "done", error: str = "",
           now: float | None = None) -> None:
    now = time.time() if now is None else now
    db.execute("UPDATE jobs SET status=?, last_error=?, updated_at=? WHERE id=?",
               (status, error[:2000], _iso(now), job_id))


def pending(db: sqlite3.Connection, kind: str = "") -> list[dict]:
    query = "SELECT * FROM jobs WHERE status IN ('queued','running')"
    args: list = []
    if kind:
        query += " AND kind=?"
        args.append(kind)
    return [dict(r) for r in db.execute(query + " ORDER BY created_at, id", args)]


class Worker:
    """按库定时跑整理的后台线程。libraries() 返回 [(库名, Core)]，options(库名) 返回整理设置。"""

    def __init__(self, libraries, options, *, interval: float = 60.0, after=None):
        self._libraries = libraries
        self._options = options
        self._interval = interval
        self._after = after
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._threads: set[threading.Thread] = set()
        self._scheduler: threading.Thread | None = None

    def _launch(self, fn, args=()) -> threading.Thread | None:
        with self._lock:
            if self._stop.is_set():
                return None

            def job():
                try:
                    fn(*args)
                finally:
                    with self._lock:
                        self._threads.discard(threading.current_thread())

            thread = threading.Thread(target=job, name="linkeemem-core-tidy", daemon=True)
            self._threads.add(thread)
            thread.start()
            return thread

    def start(self) -> None:
        with self._lock:
            if self._scheduler is None:
                self._scheduler = self._launch(self._loop)

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            threads = list(self._threads)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                libraries = list(self._libraries())
            except (OSError, ValueError):
                libraries = []
            for profile, core in libraries:
                if self._stop.is_set():
                    break
                try:
                    options = self._options(profile)
                    hours = options.get("tidy.interval_hours", 6)
                    if not isinstance(hours, (int, float)) or isinstance(hours, bool) or not 1 <= hours <= 168:
                        hours = 6
                    last = core.tidy_status().get("lastRunAt") or 0
                    if last + hours * 3600 <= time.time():
                        core.tidy_run(options=options)
                        self._run_after(profile, core)
                except (OSError, sqlite3.Error, ValueError):
                    continue
            self._stop.wait(self._interval)

    def _run_after(self, profile: str, core) -> None:
        if self._after is None:
            return
        try:
            self._after(profile, core)
        except Exception:  # noqa: BLE001 附加任务失败不影响整理结果
            pass

    def quick(self, profile: str, core) -> dict:
        return core.tidy_run(quick=True, options=self._options(profile))

    def request_run(self, profile: str, core) -> dict:
        def run() -> None:
            core.tidy_run(options=self._options(profile))
            self._run_after(profile, core)

        worker = self._launch(run)
        return {"queued": worker is not None}
