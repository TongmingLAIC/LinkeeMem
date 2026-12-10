"""一题一个子进程；只处理去掉评测标签的历史，复用真实产品工具。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from filelock import FileLock

from .data import batches
from .storage import read, write


def trace_summary(memory: Path) -> dict[str, Any]:
    path = memory / "observability" / "requests.sqlite3"
    calls: list[dict[str, Any]] = []
    phases: dict[str, dict[str, Any]] = {}
    if path.exists():
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            calls = [dict(row) for row in connection.execute("SELECT trace_id,tool,duration_ms,status FROM requests ORDER BY started_at")]
            for row in connection.execute("SELECT name,duration_ms,status FROM spans"):
                entry = phases.setdefault(row["name"], {"count": 0, "inclusive_ms": 0.0, "errors": 0})
                entry["count"] += 1
                entry["inclusive_ms"] += row["duration_ms"]
                entry["errors"] += row["status"] in {"error", "cancelled"}
    return {"calls": calls, "phases": phases, "phase_semantics": "inclusive; nested phase totals must not be summed"}


def execute(job: dict[str, Any], directory: Path) -> dict[str, Any]:
    from linkeemem.evolution.config import Settings
    from linkeemem.evolution.llm import ChatClient
    from linkeemem.evolution.pipeline import EvolutionService
    from linkeemem.evolution.store import EvolutionStore
    from linkeemem.memory_port import EnginePlane, SharedMemory, _thread_runner
    from linkeemem.server import Server

    if Path.cwd() != directory or (directory / ".env").exists():
        raise ValueError("worker must run in its dedicated directory without a .env")
    memory = directory / "memory"
    if Path(os.environ["LINKEE_DATA_ROOT"]).resolve() != memory:
        raise ValueError("worker memory root does not match the case directory")
    plane = EnginePlane()
    settings = Settings(directory / "evolution", "", "", "")
    evolution = EvolutionService(EvolutionStore(settings.data_dir), SharedMemory(plane, "bench"), ChatClient("", "", ""), settings)
    app = Server(evolution, evolution.memory, plane, "bench")
    checkpoint_path = directory / "import.json"
    checkpoint = read(checkpoint_path) if checkpoint_path.exists() else {"done": [], "sources": {}, "import_ms": 0.0}
    try:
        if job["mode"] == "hybrid":
            from linkeemem.engine.capabilities.embedding.factory import build_memory_embedding
            if build_memory_embedding(plane._mcp.load_settings("bench").embedding) is None:
                raise ValueError("hybrid mode requires an available embedding provider")
        for index, batch in enumerate(batches(job["case"])):
            if index in checkpoint["done"]:
                continue
            started = time.perf_counter()
            result = app.call_tool("memory_import_conversation", {
                "sessionKey": batch["session_id"], "occurredAt": batch["date"], "messages": batch["messages"],
                "person": "benchmark", "layer": "member",
            }, "longmemeval")
            if len(result["ids"]) != len(batch["sources"]):
                raise RuntimeError("import changed the number of non-empty history fragments")
            for item_id, source in zip(result["ids"], batch["sources"]):
                values = checkpoint["sources"].setdefault(item_id, [])
                if source not in values:
                    values.append(source)
            checkpoint["done"].append(index)
            checkpoint["import_ms"] += (time.perf_counter() - started) * 1000
            write(checkpoint_path, checkpoint)
        if job["mode"] == "hybrid":
            # 不把向量失败后退化为关键词的运行误报成 hybrid 成绩。
            database = plane._mcp.load_settings("bench").data.storage_dir / "memory.db"
            with sqlite3.connect(database) as connection:
                total = connection.execute("SELECT COUNT(*) FROM memory_v2 WHERE status='active'").fetchone()[0]
                vectors = connection.execute("SELECT COUNT(DISTINCT id) FROM memory_vec").fetchone()[0]
            if vectors < total:
                raise RuntimeError("embedding coverage is incomplete; refusing a degraded hybrid result")
        started = time.perf_counter()
        recalled = app.call_tool("memory_recall", {"query": job["case"]["question"], "top_k": job["top_k"], "person": "benchmark"}, "longmemeval")
        recall_ms = (time.perf_counter() - started) * 1000
        retrieved = [{"id": hit["id"], "content": hit["content"], "sources": checkpoint["sources"].get(hit["id"], [])}
                     for hit in recalled["results"]]
        if job["mode"] == "hybrid":
            summary = trace_summary(memory)
            if any(value["errors"] for name, value in summary["phases"].items() if name.startswith("embedding.")):
                raise RuntimeError("embedding request failed during hybrid evaluation")
        return {"retrieved": retrieved, "import_ms": checkpoint["import_ms"], "recall_ms": recall_ms,
                "trace_summary": trace_summary(memory), "fragments": len(checkpoint["sources"])}
    finally:
        evolution.close()
        runner = getattr(_thread_runner, "runner", None)
        if runner is not None:
            runner.close()
            del _thread_runner.runner


def main() -> None:
    job_path = Path(sys.argv[1]).resolve()
    run = job_path.parents[2]
    with FileLock(str(run / "worker.lock"), timeout=0):
        try:
            result = execute(read(job_path), job_path.parent)
            write(job_path.parent / "retrieval.json", result)
        except Exception as exc:
            # 正文/URL/令牌均不作为错误消息输出。
            write(job_path.parent / "worker-error.json", {"error_type": type(exc).__name__})
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
