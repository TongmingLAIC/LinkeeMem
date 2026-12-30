"""请求与内部操作计时；只存元数据，记录故障不能影响业务调用。"""
from __future__ import annotations

import contextvars
import inspect
import math
import os
import socket
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable, Iterator

from linkeemem.paths import memory_root


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def bounded(value: Any, default: int, maximum: int) -> int:
    try:
        return max(1, min(int(value), maximum))
    except (ValueError, TypeError, OverflowError):
        return default


def enabled() -> bool:
    return os.environ.get("LINKEE_REQUEST_TIMING", "1").lower().strip() not in {"0", "off", "false", "no"}


SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    trace_id TEXT PRIMARY KEY, tool TEXT NOT NULL, profile TEXT NOT NULL,
    caller TEXT NOT NULL, person TEXT NOT NULL, transport TEXT NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT, duration_ms REAL,
    status TEXT NOT NULL, error_type TEXT, pid INTEGER NOT NULL, hostname TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS requests_profile_time ON requests(profile, started_at DESC, trace_id);
CREATE INDEX IF NOT EXISTS requests_time ON requests(started_at DESC, trace_id DESC);
CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL REFERENCES requests(trace_id) ON DELETE CASCADE,
    parent_span_id TEXT, name TEXT NOT NULL, kind TEXT NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT NOT NULL, offset_ms REAL NOT NULL,
    duration_ms REAL NOT NULL, status TEXT NOT NULL, error_type TEXT, agent_id TEXT
);
CREATE INDEX IF NOT EXISTS spans_trace ON spans(trace_id, offset_ms);
"""


@contextmanager
def database(*, create: bool = True) -> Iterator[sqlite3.Connection]:
    path = memory_root() / "observability" / "requests.sqlite3"
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=0.1)
    else:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
    try:
        connection.row_factory = sqlite3.Row
        if create:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(SCHEMA)
            if not any(row[1] == "agent_id" for row in connection.execute("PRAGMA table_info(spans)")):
                # 多进程第一次打开旧追踪库时，持写锁后再检查一次。
                connection.execute("BEGIN IMMEDIATE")
                if not any(row[1] == "agent_id" for row in connection.execute("PRAGMA table_info(spans)")):
                    connection.execute("ALTER TABLE spans ADD COLUMN agent_id TEXT")
        yield connection
        if create:
            connection.commit()
    finally:
        connection.close()


def _write(action: Any) -> None:
    for attempt in range(3):
        try:
            with database() as connection:
                action(connection)
            return
        except (OSError, sqlite3.Error) as exc:
            # 首次并发建库也可能遇到短暂的 WAL/结构锁；只重试锁冲突。
            code = getattr(exc, "sqlite_errorcode", 0) or 0
            if (code & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} and attempt < 2:
                time.sleep(0.005 * (attempt + 1))
                continue
            # 不打印异常正文：路径等部署信息不进入公共日志。
            print("[linkeemem timing] record write failed", file=sys.stderr)
            return


@dataclass
class Trace:
    tool: str
    profile: str
    caller: str
    person: str = ""
    transport: str = "python"
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: str = field(default_factory=timestamp)
    started: float = field(default_factory=time.perf_counter)
    spans: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


current_trace: contextvars.ContextVar[Trace | None] = contextvars.ContextVar("linkee_trace", default=None)
current_span: contextvars.ContextVar[str | None] = contextvars.ContextVar("linkee_span", default=None)


def _begin(trace: Trace) -> None:
    def write(connection: sqlite3.Connection) -> None:
        # 使用固定 UTC 格式比较日期。每次最多清理 200 条，避免持有长写锁。
        days = bounded(os.environ.get("LINKEE_REQUEST_RETENTION_DAYS"), 7, 365)
        cutoff = datetime.fromtimestamp(time.time() - days * 86400, timezone.utc).isoformat(timespec="milliseconds")
        maximum = bounded(os.environ.get("LINKEE_REQUEST_MAX_RECORDS"), 10000, 1000000)
        connection.execute("DELETE FROM requests WHERE trace_id IN (SELECT trace_id FROM requests WHERE started_at < ? LIMIT 200)", (cutoff,))
        connection.execute("DELETE FROM requests WHERE trace_id IN (SELECT trace_id FROM requests ORDER BY started_at DESC, trace_id DESC LIMIT 200 OFFSET ?)", (maximum - 1,))
        connection.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (trace.trace_id, trace.tool, trace.profile, trace.caller, trace.person, trace.transport,
             trace.started_at, None, None, "running", None, os.getpid(), socket.gethostname()),
        )
    _write(write)


@contextmanager
def request(tool: str, profile: str, caller: str, *, person: str = "", transport: str = "python") -> Iterator[Trace | None]:
    """入口只建立一条记录；跨线程/事件循环通过 contextvars 继承。"""
    existing = current_trace.get()
    if existing is not None or not enabled():
        yield existing
        return
    trace = Trace(str(tool)[:120], str(profile)[:120], str(caller)[:80], str(person)[:120], transport)
    token = current_trace.set(trace)
    parent_token = current_span.set(None)
    error = None
    with span("trace.initialize", "overhead"):
        _begin(trace)
    try:
        yield trace
    except BaseException as exc:
        error = exc
        raise
    finally:
        ended_at = timestamp()
        duration = (time.perf_counter() - trace.started) * 1000
        status = "success" if error is None else "error" if isinstance(error, Exception) else "cancelled"
        def finish(connection: sqlite3.Connection) -> None:
            connection.execute(
                "UPDATE requests SET ended_at=?, duration_ms=?, status=?, error_type=?, profile=? WHERE trace_id=?",
                (ended_at, duration, status, type(error).__name__ if error else None, trace.profile, trace.trace_id),
            )
            with trace.lock:
                rows = list(trace.spans)
            connection.executemany(
                "INSERT INTO spans (span_id,trace_id,parent_span_id,name,kind,started_at,ended_at,offset_ms,"
                "duration_ms,status,error_type,agent_id) VALUES (:span_id,:trace_id,:parent_span_id,:name,"
                ":kind,:started_at,:ended_at,:offset_ms,:duration_ms,:status,:error_type,:agent_id)", rows,
            )
        try:
            _write(finish)
        finally:
            current_span.reset(parent_token)
            current_trace.reset(token)


@contextmanager
def span(name: str, kind: str = "phase", *, agent_id: str | None = None) -> Iterator[None]:
    trace = current_trace.get()
    if trace is None:
        yield
        return
    started = time.perf_counter()
    row = {"span_id": uuid.uuid4().hex, "trace_id": trace.trace_id, "parent_span_id": current_span.get(),
           "name": name[:120], "kind": kind, "agent_id": agent_id, "started_at": timestamp(), "offset_ms": (started - trace.started) * 1000}
    token = current_span.set(row["span_id"])
    error = None
    try:
        yield
    except BaseException as exc:
        error = exc
        raise
    finally:
        row.update(ended_at=timestamp(), duration_ms=(time.perf_counter() - started) * 1000,
                   status="success" if error is None else "error" if isinstance(error, Exception) else "cancelled",
                   error_type=type(error).__name__ if error else None)
        with trace.lock:
            trace.spans.append(row)
        current_span.reset(token)


def _check_process(pid: int) -> None:
    """查询本机进程是否仍存在。Windows 上 os.kill(pid, 0) 会发送控制事件。"""
    if pid <= 0 or pid > 0xFFFFFFFF:
        raise ProcessLookupError(pid)
    if os.name != "nt":
        os.kill(pid, 0)
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER，进程已退出
            raise ProcessLookupError(pid)
        raise ctypes.WinError(error)
    try:
        state = kernel.WaitForSingleObject(handle, 0)
        if state == 0:  # WAIT_OBJECT_0
            raise ProcessLookupError(pid)
        if state != 258:  # WAIT_TIMEOUT
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(p / 100 * (len(ordered) - 1))))
    return round(float(ordered[index]), 1)


def summary(profile: str, params: dict[str, list[str]] | None = None, *, now: float | None = None) -> dict[str, Any]:
    """按库汇总最近一段时间的请求指标：成功率、耗时分位、各工具表现和写锁等待。"""
    params = params or {}

    def value(key: str) -> str:
        return str((params.get(key) or [""])[0])

    hours = bounded(value("hours") or "24", 24, 720)
    result: dict[str, Any] = {
        "enabled": enabled(), "hours": hours, "total": 0, "errors": 0, "errorRate": 0.0,
        "p50Ms": 0.0, "p95Ms": 0.0, "maxMs": 0.0, "byTool": [],
        "lockWaitMs": {"count": 0, "total": 0.0, "p95": 0.0, "max": 0.0},
    }
    path = memory_root() / "observability" / "requests.sqlite3"
    if not path.exists():
        return result
    since = datetime.fromtimestamp((time.time() if now is None else now) - hours * 3600, timezone.utc).isoformat(timespec="milliseconds")
    try:
        with database(create=False) as connection:
            rows = connection.execute(
                "SELECT tool, duration_ms, status FROM requests WHERE profile=? AND started_at>=? AND duration_ms IS NOT NULL",
                (profile, since)).fetchall()
            spans = connection.execute(
                """SELECT s.name, s.duration_ms FROM spans s JOIN requests r ON r.trace_id=s.trace_id
                   WHERE r.profile=? AND r.started_at>=? AND s.name IN ('store.write.wait','store.write.hold')""",
                (profile, since)).fetchall()
    except (sqlite3.Error, OSError):
        result.update(available=False, error="请求记录暂时不可读，请稍后重试")
        return result
    durations = [float(r["duration_ms"]) for r in rows]
    errors = sum(1 for r in rows if r["status"] == "error")
    result.update(
        total=len(rows), errors=errors,
        errorRate=round(errors / len(rows), 4) if rows else 0.0,
        p50Ms=_percentile(durations, 50), p95Ms=_percentile(durations, 95),
        maxMs=round(max(durations), 1) if durations else 0.0,
    )
    tools: dict[str, list[float]] = {}
    for row in rows:
        tools.setdefault(row["tool"], []).append(float(row["duration_ms"]))
    result["byTool"] = [
        {"tool": tool, "count": len(values), "p50Ms": _percentile(values, 50),
         "p95Ms": _percentile(values, 95), "maxMs": round(max(values), 1)}
        for tool, values in sorted(tools.items(), key=lambda item: -len(item[1]))[:20]
    ]
    waits = [float(r["duration_ms"]) for r in spans if r["name"] == "store.write.wait"]
    result["lockWaitMs"] = {
        "count": len(waits), "total": round(sum(waits), 1), "p95": _percentile(waits, 95),
        "max": round(max(waits), 1) if waits else 0.0,
    }
    return result

def _visible(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    # 不凭超时猜测结束：活进程上的长请求仍可能在运行。
    if result["status"] == "running":
        if result["hostname"] != socket.gethostname():
            result["status"] = "unknown"
        else:
            try:
                _check_process(result["pid"])
            except ProcessLookupError:
                result["status"] = "interrupted"
            except (PermissionError, OSError):
                result["status"] = "unknown"
    return result


def timed(name: str) -> Callable[[Any], Any]:
    """同步/异步业务阶段共用；不采集参数，未开启请求记录时直接执行。"""
    def decorate(function: Any) -> Any:
        if inspect.iscoroutinefunction(function):
            @wraps(function)
            async def asynchronous(*args: Any, **kwargs: Any) -> Any:
                if current_trace.get() is None:
                    return await function(*args, **kwargs)
                with span(name):
                    return await function(*args, **kwargs)
            return asynchronous

        @wraps(function)
        def synchronous(*args: Any, **kwargs: Any) -> Any:
            if current_trace.get() is None:
                return function(*args, **kwargs)
            with span(name):
                return function(*args, **kwargs)
        return synchronous
    return decorate


def completed_event(name: str, duration_ms: float) -> None:
    """将已有存储计时接入时间线；只接收固定事件名，不复制日志字段。"""
    trace = current_trace.get()
    if trace is None or not math.isfinite(duration_ms):
        return
    ended = time.perf_counter()
    elapsed = max(0, min(duration_ms, (ended - trace.started) * 1000))
    now = datetime.now(timezone.utc)
    row = {"span_id": uuid.uuid4().hex, "trace_id": trace.trace_id, "parent_span_id": current_span.get(),
           "name": name[:120], "kind": "phase", "started_at": (now - timedelta(milliseconds=elapsed)).isoformat(timespec="milliseconds"),
           "ended_at": now.isoformat(timespec="milliseconds"), "offset_ms": (ended - trace.started) * 1000 - elapsed,
           "duration_ms": elapsed, "status": "recorded", "error_type": None, "agent_id": None}
    with trace.lock:
        trace.spans.append(row)


def coverage(duration_ms: float | None, spans: list[dict[str, Any]]) -> dict[str, float]:
    """合并嵌套/并行区间后算覆盖，不把子阶段重复相加。"""
    total = max(0, duration_ms or 0)
    intervals = sorted((max(0, row["offset_ms"]), min(total, row["offset_ms"] + row["duration_ms"])) for row in spans)
    covered, end = 0.0, 0.0
    for start, stop in intervals:
        if stop > max(start, end):
            covered += stop - max(start, end)
        end = max(end, stop)
    return {"covered_ms": min(total, covered), "uncovered_ms": max(0, total - covered)}


def query(profile: str, params: dict[str, list[str]] | None) -> dict[str, Any]:
    """只由已鉴权的管理接口调用；所有查询都限定库。"""
    params = params or {}
    def value(key: str) -> str:
        return str((params.get(key) or [""])[0])
    trace_id = value("trace_id")
    clauses, values = ["profile=?"], [profile]
    for key in ("tool", "caller", "status"):
        if value(key):
            clauses.append(f"{key}=?")
            values.append(value(key))
    for key, operator in (("since", ">="), ("until", "<=")):
        if value(key):
            try:
                parsed = datetime.fromisoformat(value(key).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError()
                normalized = parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds")
            except ValueError:
                raise ValueError("时间必须是含时区的 ISO 时间") from None
            clauses.append(f"started_at {operator} ?")
            values.append(normalized)
    if value("min_ms"):
        try:
            minimum = float(value("min_ms"))
            if not math.isfinite(minimum):
                raise ValueError()
        except ValueError:
            minimum = 0
        clauses.append("duration_ms>=?")
        values.append(max(0, minimum))
    limit = bounded(value("limit"), 50, 200)
    page = bounded(value("page"), 1, 10000)
    result: dict[str, Any] = {"items": [], "total": 0, "page": page, "limit": limit, "enabled": enabled()}
    path = memory_root() / "observability" / "requests.sqlite3"
    if not path.exists():
        return {**result, "request": None, "spans": []} if trace_id else result
    try:
        with database(create=False) as connection:
            if trace_id:
                row = connection.execute("SELECT * FROM requests WHERE trace_id=? AND profile=?", (trace_id, profile)).fetchone()
                if row is None:
                    return {**result, "request": None, "spans": []}
                spans = [dict(item) for item in connection.execute(
                    "SELECT * FROM spans WHERE trace_id=? ORDER BY offset_ms", (trace_id,))]
                return {"request": _visible(row), "spans": spans, **coverage(row["duration_ms"], spans)}
            where = " AND ".join(clauses)
            order = "duration_ms DESC, started_at DESC, trace_id DESC" if value("sort") == "duration" else "started_at DESC, trace_id DESC"
            result["total"] = connection.execute(f"SELECT COUNT(*) FROM requests WHERE {where}", values).fetchone()[0]
            result["items"] = [_visible(row) for row in connection.execute(
                f"SELECT * FROM requests WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?", [*values, limit, (page - 1) * limit])]
    except (sqlite3.Error, OSError):
        result.update(available=False, error="请求记录暂时不可读，请稍后重试")
    return result
