"""在独立的临时库测量召回和 32 路混合读写，仅使用本地关键词检索。"""
from __future__ import annotations

import argparse
import gc
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median
from threading import Barrier
from time import perf_counter_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from make_legacy_fixture import environment
from linkeemem.engine.config import DataSettings
from linkeemem.server import Server, build_app


def bench(app: Server) -> dict:
    for start in range(0, 1000, 50):
        items = [{"content": f"工单 WX{i:04d} 的设备巡检记录，区域 {i % 20}，下周复查"} for i in range(start, start + 50)]
        result = app.call_tool("memory_save_batch", {"items": items})
        if result["count"] != 50:
            raise RuntimeError("未写满基准库")

    def read(i: int) -> float:
        key = f"WX{i:04d}"
        start = perf_counter_ns()
        page = app.call_tool("memory_recall", {"query": key})
        elapsed = (perf_counter_ns() - start) / 1e6
        if not page["count"] or key not in page["results"][0]["content"]:
            raise RuntimeError(f"召回未命中 {key}")
        return elapsed

    latency = [read(i * 7) for i in range(100)]
    barrier = Barrier(32, timeout=30)

    def mixed(i: int) -> None:
        barrier.wait()
        if i % 2:
            record = app.call_tool("memory_save", {"content": f"新增测试工单 BENCH{i}"})
            if not record.get("id"):
                raise RuntimeError(f"写入 {i} 失败")
        else:
            read(i)

    with ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(mixed, range(32)))
    for i in range(1, 32, 2):
        if not app.call_tool("memory_recall", {"query": f"BENCH{i}"})["count"]:
            raise RuntimeError(f"并发写入 {i} 后无法读回")
    return {"rows": 1000, "queries": len(latency), "p50_ms": round(median(latency), 3),
            "p95_ms": round(sorted(latency)[94], 3), "mixed_ok": 32}


def bench_records(app: Server, count: int) -> dict:
    timestamp = "2026-01-01T00:00:00Z"
    for start in range(0, count, 500):
        batch = [{"type": "note", "id": str(i), "timestamp": timestamp,
                  "data": {"text": f"工单 RX{i:06d} 的设备巡检记录"}} for i in range(start, min(start + 500, count))]
        result = app.call_tool("records_ingest", {"records": batch})
        if result["written"] != len(batch):
            raise RuntimeError("记录基准库未写满")
    latency = []
    for i in range(100):
        key = f"RX{i * count // 100:06d}"
        started = perf_counter_ns()
        page = app.call_tool("records_search", {"query": key})
        latency.append((perf_counter_ns() - started) / 1e6)
        if not page["results"] or key not in page["results"][0]["content"]:
            raise RuntimeError(f"记录检索未命中 {key}")
    return {"rows": count, "queries": 100, "p50_ms": round(median(latency), 3),
            "p95_ms": round(sorted(latency)[94], 3)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--core", choices=("legacy", "core"), default="legacy", help="选择测试引擎")
    parser.add_argument("--records", type=int, default=0, help="生成的合成系统记录条数")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, environment(Path(tmp)), clear=True), \
            patch.dict(DataSettings.model_config, env_file=None):
        os.environ["LINKEE_CORE"] = options.core
        os.environ["LINKEE_SLOW_MS"] = "0"
        os.environ["LINKEE_RECORDS"] = "1"
        app = build_app()
        try:
            result = bench(app)
            if options.records > 0:
                result["records"] = bench_records(app, options.records)
            print(json.dumps(result))
        finally:
            app.close()
            app.evolution.close()
            gc.collect()
