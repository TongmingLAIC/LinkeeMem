"""Run the LinKeeMem retrieval-memory evaluation over all benchmarks.

Usage:
    python run_eval.py                 # all benchmarks
    python run_eval.py locomo meme     # subset
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from adapters import LOADERS  # noqa: E402
from eval_core import RESULTS_DIR, TaskRunner, save_results, summarize  # noqa: E402

# Long-context benchmarks skip the local reader: their official boards need
# the papers' own harnesses anyway, and CPU prefill on ~4k-char contexts
# makes E2E intractable in one run.
SKIP_E2E = {"memoryagentbench", "groupmembench"}
from mcp_client import LinKeeMemClient  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("benchmarks", nargs="*", default=None)
    ap.add_argument("--dry", action="store_true", help="load adapters only, no MCP calls")
    ap.add_argument("--e2e", action="store_true",
                    help="also run the local reader (llama.cpp + Qwen2.5-3B) end-to-end")
    args = ap.parse_args()

    names = args.benchmarks or list(LOADERS)
    index = {"benchmark": None, "runs": []}

    if args.dry:
        for name in names:
            try:
                tasks = LOADERS[name]()
                total_mem = sum(len(t.memories) for t in tasks)
                total_q = sum(len(t.queries) for t in tasks)
                print(f"{name:22s} tasks={len(tasks):3d} memories={total_mem:5d} queries={total_q:4d}")
            except Exception as exc:  # noqa: BLE001
                print(f"{name:22s} LOAD-FAIL: {exc!r}")
        return 0

    reader = None
    if args.e2e:
        from reader import Reader
        reader = Reader()
        reader.start()
        print("reader: llama-server up", flush=True)

    runner = TaskRunner(reader=reader)

    for name in names:
        if name not in LOADERS:
            print(f"skip unknown benchmark: {name}")
            continue
        t0 = time.time()
        try:
            tasks = LOADERS[name]()
        except Exception as exc:  # noqa: BLE001
            print(f"[{name}] LOAD-FAIL: {exc!r}", flush=True)
            continue
        print(f"[{name}] {len(tasks)} tasks, {sum(len(t.queries) for t in tasks)} queries", flush=True)
        details = []
        task_reader = None if name in SKIP_E2E else runner.reader
        for t in tasks:
            try:
                saved_reader = runner.reader
                runner.reader = task_reader
                try:
                    details.append(runner.run_task(t))
                finally:
                    runner.reader = saved_reader
                print(f"  task {t.task_id}: {details[-1]['n_memories']} mem -> "
                      f"{details[-1]['n_queries']} q, {details[-1]['ingest_seconds']}s "
                      f"(startup {details[-1]['startup_ms']}ms)", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"  task {t.task_id} FAILED: {exc!r}", flush=True)
        if not details:
            continue
        avg_recall = round(sum(runner.recall_ms) / max(len(runner.recall_ms), 1), 1)
        timing = {
            "avg_recall_ms": avg_recall,
            "avg_startup_ms": round(sum(runner.startup_ms) / max(len(runner.startup_ms), 1), 1),
        }
        if runner.reader_ms:
            timing["avg_reader_ms"] = round(sum(runner.reader_ms) / max(len(runner.reader_ms), 1), 1)
        summary = summarize(name, details, timing)
        save_results(name, summary, details)
        index["runs"].append(summary)
        e2e_txt = ""
        if "e2e_hit" in summary:
            e2e_txt = (f" e2e={summary['e2e_hit']}(idk={summary['e2e_idk_rate']}"
                       f",answerable={summary['e2e_answerable']})")
        print(f"[{name}] DONE in {time.time()-t0:.0f}s -> "
              f"ans@1={summary['answer_hit@1']} ans@4={summary['answer_hit@4']} "
              f"ev@4={summary['evidence_hit@4']} mrr={summary['mrr']}{e2e_txt}", flush=True)
        (RESULTS_DIR / "index.json").write_text(
            json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")

    if reader is not None:
        reader.stop()
    print("\n== done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
