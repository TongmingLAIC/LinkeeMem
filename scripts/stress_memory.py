"""Stress the memory tools the way agents use them, against a throw-away data directory.

Two checks, both through the same entry point as MCP calls:

    long     one process saves, recalls and deletes for many rounds; reports
             per-window latency so growth over time (a library that gets
             slower the more it is used) is visible.
    procs    several processes save into the same library at once, as several
             agents on one machine do; reports errors, lost writes and the
             slowest call.

    python scripts/stress_memory.py long --ops 6000
    python scripts/stress_memory.py procs --procs 4 --writes 150

The data directory is temporary unless --data is given. Nothing touches data/.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _use_data(data: Path) -> None:
    os.environ["LINKEE_DATA_ROOT"] = str(data / "memory")
    os.environ["SKILL_EVOLUTION_DATA_DIR"] = str(data / "evolution")
    os.environ.setdefault("LINKEE_SLOW_MS", "0")


def _app():
    from linkeemem.server import build_app

    return build_app()


def _sizes(data: Path) -> dict[str, int]:
    """Bytes on disk and rows in the bookkeeping tables that grow with every call."""
    out: dict[str, int] = {"bytes": sum(f.stat().st_size for f in data.rglob("*") if f.is_file())}
    for db in data.rglob("*.sqlite3"):
        try:
            with sqlite3.connect(db) as conn:
                for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                    rows = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                    out[f"{db.stem}.{table}"] = rows
        except sqlite3.Error:
            continue
    return out


def long_run(args: argparse.Namespace, data: Path) -> dict:
    _use_data(data)
    app = _app()
    call = lambda name, arguments: app.call_tool(name, arguments, "stress")  # noqa: E731
    windows: list[dict] = []
    current: list[float] = []
    kept: list[str] = []
    started = time.perf_counter()
    try:
        for i in range(args.ops):
            kind = i % 3
            t = time.perf_counter()
            if kind == 0:
                saved = call("memory_save", {"content": f"压测记录 {i}：项目 {i % 97} 在周{i % 7 + 1}发布", "person": "压测"})
                kept.append(saved["id"])
            elif kind == 1:
                call("memory_recall", {"query": f"项目 {i % 97} 发布", "top_k": 8})
            elif kept and len(kept) > 50:
                call("memory_forget", {"id": kept.pop(0), "hard": True})
            current.append(time.perf_counter() - t)
            if len(current) == args.window:
                windows.append({
                    "upTo": i + 1,
                    "meanMs": round(1000 * statistics.fmean(current), 1),
                    "p95Ms": round(1000 * sorted(current)[int(len(current) * 0.95) - 1], 1),
                })
                print(json.dumps(windows[-1]), flush=True)
                current = []
    finally:
        app.evolution.store.close()
    first, last = windows[0]["meanMs"], windows[-1]["meanMs"]
    return {
        "ops": args.ops,
        "seconds": round(time.perf_counter() - started, 1),
        "firstWindowMeanMs": first,
        "lastWindowMeanMs": last,
        "growth": round(last / first, 2) if first else None,
        "sizes": _sizes(data),
    }


def _worker(args: argparse.Namespace, data: Path) -> None:
    """One agent process: save its own memories and report every failure."""
    _use_data(data)
    app = _app()
    errors: list[str] = []
    ids: list[str] = []
    slowest = 0.0
    try:
        for i in range(args.writes):
            t = time.perf_counter()
            try:
                saved = app.call_tool(
                    "memory_save",
                    {"content": f"进程 {args.worker} 的第 {i} 条记录", "person": f"进程{args.worker}"},
                    f"stress-{args.worker}",
                )
                ids.append(saved["id"])
                if i % 5 == 0:
                    app.call_tool("memory_recall", {"query": f"进程 {args.worker} 记录"}, f"stress-{args.worker}")
            except Exception as exc:  # noqa: BLE001 - every failure is the result
                errors.append(f"{type(exc).__name__}: {exc}"[:200])
            slowest = max(slowest, time.perf_counter() - t)
    finally:
        app.evolution.store.close()
    print(json.dumps({"worker": args.worker, "ids": ids, "errors": errors, "slowestMs": round(1000 * slowest)}))


def procs_run(args: argparse.Namespace, data: Path) -> dict:
    command = [sys.executable, str(Path(__file__).resolve()), "worker", "--data", str(data), "--writes", str(args.writes)]
    started = time.perf_counter()
    children = [
        subprocess.Popen([*command, "--worker", str(n)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8")
        for n in range(args.procs)
    ]
    reports = []
    for child in children:
        out, err = child.communicate()
        lines = [line for line in out.splitlines() if line.startswith("{")]
        reports.append(json.loads(lines[-1]) if lines else {"ids": [], "errors": [f"exit {child.returncode}: {err[-300:]}"]})
    ids = [item for report in reports for item in report["ids"]]
    _use_data(data)
    core = list((data / "memory").rglob("core.db"))
    legacy = list((data / "memory").rglob("memory.db"))
    if core:
        database, table = core[0], "memories"
    else:
        database, table = legacy[0], "memory_v2"
    with sqlite3.connect(database) as conn:
        stored = conn.execute(f"SELECT count(*) FROM {table} WHERE status='active'").fetchone()[0]
    return {
        "procs": args.procs,
        "expected": args.procs * args.writes,
        "returnedIds": len(set(ids)),
        "storedRows": stored,
        "errors": [error for report in reports for error in report.get("errors", [])][:10],
        "slowestMs": max((report.get("slowestMs", 0) for report in reports), default=0),
        "seconds": round(time.perf_counter() - started, 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    long_parser = sub.add_parser("long")
    long_parser.add_argument("--ops", type=int, default=6000)
    long_parser.add_argument("--window", type=int, default=500)
    procs_parser = sub.add_parser("procs")
    procs_parser.add_argument("--procs", type=int, default=4)
    procs_parser.add_argument("--writes", type=int, default=150)
    worker_parser = sub.add_parser("worker")
    worker_parser.add_argument("--worker", type=int, required=True)
    worker_parser.add_argument("--writes", type=int, required=True)
    for p in (long_parser, procs_parser, worker_parser):
        p.add_argument("--data", type=Path, default=None)
    args = parser.parse_args()
    data = args.data or Path(tempfile.mkdtemp(prefix="linkeemem-stress-"))
    if args.mode == "worker":
        _worker(args, data)
        return 0
    result = long_run(args, data) if args.mode == "long" else procs_run(args, data)
    print(json.dumps({"mode": args.mode, "data": str(data), **result}, ensure_ascii=False, indent=2))
    failed = args.mode == "procs" and (result["errors"] or result["storedRows"] != result["expected"])
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
