"""评测编排、分阶段检查点、预算和可复查报告。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import data, models, storage


def code_identity() -> dict[str, str]:
    package = Path(__file__).resolve().parents[1]
    value = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        value.update(str(path.relative_to(package)).encode())
        value.update(path.read_bytes())
    dependencies = hashlib.sha256()
    for name in ("pyproject.toml", "uv.lock"):
        path = package.parents[1] / name
        if path.exists():
            dependencies.update(path.read_bytes())
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=package, stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        commit = "unknown"
    return {"commit": commit, "source_sha256": value.hexdigest(), "dependencies_sha256": dependencies.hexdigest()}


def key(question_id: str) -> str:
    return hashlib.sha256(question_id.encode()).hexdigest()[:24]


def worker_environment(directory: Path, config: dict[str, Any]) -> dict[str, str]:
    secret_names = {item["api_key_env"] for item in (config["answer"], config["judge"], config["embedding"]) if item}
    env = {name: value for name, value in os.environ.items() if not name.startswith(("LINKEE_", "SKILL_EVOLUTION_", "OPENAI_", "ANTHROPIC_")) and name not in secret_names}
    source = str(Path(__file__).resolve().parents[2])
    env.update(PYTHONPATH=source, PYTHONIOENCODING="utf-8", LINKEE_DATA_ROOT=str(directory / "memory"),
               SKILL_EVOLUTION_DATA_DIR=str(directory / "evolution"), LINKEE_PROFILE="bench", LINKEE_LOCAL_CONSOLE="0",
               LINKEE_REQUEST_TIMING="1", LINKEE_REQUEST_MAX_RECORDS="1000000", LINKEE_REQUEST_RETENTION_DAYS="365",
               LINKEE_SLOW_MS="0", LINKEE__EMBEDDING__PROVIDER="")
    if config["mode"] == "hybrid":
        embedding = config["embedding"]
        credential = os.environ.get(embedding["api_key_env"])
        if credential is None:
            raise ValueError("embedding API key environment variable is missing")
        env.update(LINKEE__EMBEDDING__PROVIDER="openai_compatible", LINKEE__EMBEDDING__API_BASE=embedding["base_url"],
                   LINKEE__EMBEDDING__MODEL=embedding["model"], LINKEE__EMBEDDING__API_KEY=credential,
                   LINKEE__EMBEDDING__TIMEOUT_S=str(embedding.get("timeout", 60)), LINKEE__EMBEDDING__MAX_RETRIES="0")
    return env


def retrieve(run: Path, case: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    directory = run / "work" / key(case["question_id"])
    if directory.is_symlink() or directory.resolve().parent != (run / "work").resolve():
        raise ValueError("case workspace escapes its run")
    directory.mkdir(parents=True, exist_ok=True)
    storage.assert_no_links(directory)
    result = directory / "retrieval.json"
    if result.exists():
        return storage.read(result)
    job = {"case": data.public_case(case), "mode": config["mode"], "top_k": config["top_k"]}
    storage.write(directory / "job.json", job)
    process = subprocess.Popen([sys.executable, "-m", "linkeemem.benchmark.worker", str(directory / "job.json")],
                               cwd=directory, env=worker_environment(directory, config), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=os.name != "nt")
    try:
        code = process.wait(timeout=config["worker_timeout"])
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    if code or not result.exists():
        error = storage.read(directory / "worker-error.json") if (directory / "worker-error.json").exists() else {}
        raise RuntimeError("memory worker failed: " + error.get("error_type", "process_exit"))
    return storage.read(result)


def reserve_call(run: Path, manifest: dict[str, Any]) -> None:
    if manifest.get("model_calls_used", 0) >= manifest["config"]["model_call_budget"]:
        raise ValueError("answer/judge model-call budget exhausted")
    manifest["model_calls_used"] = manifest.get("model_calls_used", 0) + 1
    storage.write(run / "manifest.json", manifest)


def evaluate_case(run: Path, case: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    config = manifest["config"]
    path = run / "results" / (key(case["question_id"]) + ".json")
    result = storage.read(path) if path.exists() else {"question_id": case["question_id"], "question_type": case["question_type"]}
    if result.get("status") == "completed":
        return result
    result.update(status="running", stage="retrieval")
    result.pop("error", None)
    storage.write(path, result)
    try:
        if "retrieval" not in result:
            result["retrieval"] = retrieve(run, case, config)
            storage.write(path, result)
        result["retrieval_metrics"] = data.retrieval_metrics(case, result["retrieval"]["retrieved"])
        evidence, used = models.context(result["retrieval"]["retrieved"], case, config["context_chars"])
        result["context_metrics"] = data.retrieval_metrics(case, used)
        result["context_chars_used"] = len(evidence)
        result["context_memory_ids"] = [item["id"] for item in used]
        if config["answer"] and "answer" not in result:
            result["stage"] = "answer"
            reserve_call(run, manifest)
            storage.write(path, result)
            result["answer"] = models.complete(config["answer"], models.answer_messages(case["question"], data.date(case["question_date"]), evidence), max_tokens=512)
            storage.write(path, result)
        if config["judge"] and "judge" not in result:
            result["stage"] = "judge"
            reserve_call(run, manifest)
            storage.write(path, result)
            judged = models.complete(config["judge"], models.judge_messages(case, result["answer"]["text"]), max_tokens=10)
            normalized = judged["text"].strip().lower().rstrip(".")
            if normalized not in {"yes", "no"}:
                raise ValueError("judge returned neither yes nor no")
            result["judge"] = {**judged, "correct": normalized == "yes"}
            storage.write(path, result)
        result.update(status="completed", stage="completed")
    except Exception as exc:
        # 不把模型服务的原始 HTTP 错误正文、认证信息写进报告。
        result.update(status="failed", error={"type": type(exc).__name__, "stage": result["stage"]})
    storage.write(path, result)
    return result


def distribution(values: list[float]) -> dict[str, Any]:
    ordered = sorted(values)
    return {"count": len(values), "median_ms": statistics.median(ordered) if ordered else None,
            "p95_ms": ordered[max(0, math.ceil(len(ordered) * .95) - 1)] if ordered else None}


def report(run: Path, rows: list[dict[str, Any]], manifest: dict[str, Any]) -> dict[str, Any]:
    results = {row["question_id"]: storage.read(run / "results" / (key(row["question_id"]) + ".json"))
               for row in rows if (run / "results" / (key(row["question_id"]) + ".json")).exists()}
    groups: dict[str, Any] = {}
    for category in ["all", *sorted(data.QUESTION_TYPES), "abstention"]:
        selected = [row for row in rows if category == "all" or row["question_type"] == category or category == "abstention" and row["question_id"].endswith("_abs")]
        if not selected:
            continue
        eligible = [row for row in selected if not row["question_id"].endswith("_abs") and row.get("answer_session_ids")]
        groups[category] = {"questions": len(selected), "completed": sum(results.get(row["question_id"], {}).get("status") == "completed" for row in selected),
            "evidence_session_coverage": sum(results.get(row["question_id"], {}).get("retrieval_metrics", {}).get("evidence_session_coverage") or 0 for row in eligible) / len(eligible) if eligible else None,
            "qa_accuracy": sum(results.get(row["question_id"], {}).get("judge", {}).get("correct", False) for row in selected) / len(selected) if manifest["config"]["judge"] else None,
            "judged": sum("judge" in results.get(row["question_id"], {}) for row in selected)}
    timings = {stage: distribution([result["retrieval"][stage] for result in results.values() if "retrieval" in result]) for stage in ("import_ms", "recall_ms")}
    for stage in ("answer", "judge"):
        timings[stage + "_ms"] = distribution([result[stage]["elapsed_ms"] for result in results.values() if stage in result])
    summary = {"run_id": run.name, "config": manifest["config"], "dataset_sha256": manifest["dataset_sha256"],
               "code": manifest["code"], "sample_size": len(rows), "dataset_size": manifest["dataset_size"],
               "scope": "full supplied dataset" if len(rows) == manifest["dataset_size"] else "development subset; not a full benchmark score",
               "retrieval_unit": "top_k memory fragments; coverage of unique gold evidence sessions; not official session-top-k recall",
               "groups": groups, "timings": timings, "model_calls_used": manifest.get("model_calls_used", 0),
               "failed_questions": [qid for qid, result in results.items() if result["status"] == "failed"],
               "cost_note": "answer/judge usage is recorded per question; embedding usage and monetary cost are not estimated"}
    storage.write(run / "summary.json", summary)
    hypotheses = [{"question_id": qid, "hypothesis": result["answer"]["text"]} for qid, result in results.items() if "answer" in result]
    (run / "hypotheses.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in hypotheses), encoding="utf-8")
    lines = [f"# LongMemEval run {run.name}", "", summary["scope"], "", "| Type | Questions | Completed | Evidence session coverage | QA accuracy |", "|---|---:|---:|---:|---:|"]
    for category, value in groups.items():
        percentage = lambda number: "not run" if number is None else f"{number:.1%}"
        lines.append(f"| {category} | {value['questions']} | {value['completed']} | {percentage(value['evidence_session_coverage'])} | {percentage(value['qa_accuracy'])} |")
    lines += ["", "Latency statistics (successful measured stages; milliseconds):", "", json.dumps(timings, indent=2), "", summary["retrieval_unit"], "",
              "Failed/unscored questions count as incorrect in QA accuracy. Abstention questions are excluded from retrieval coverage.",
              "Answer and judge model identities are fixed in summary.json. A changed judge/model/protocol is a separate configuration, not a directly comparable leaderboard score."]
    (run / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def run_benchmark(root: Path, dataset: Path | None, config: dict[str, Any] | None = None, *, limit: int = 20,
                  seed: int = 17, keep_workspace: bool = False, resume: str | None = None,
                  model_call_budget: int | None = None) -> Path:
    root = root.expanduser().resolve()
    if resume:
        run = storage.validate(root, resume)
        manifest = storage.read(run / "manifest.json")
        snapshot = json.dumps(manifest, sort_keys=True)
        dataset = dataset or Path(manifest["dataset_path"])
        config = models.validate(config if config is not None else manifest["config"])
        original_config = dict(manifest["config"])
        if model_call_budget is not None:
            if model_call_budget < manifest.get("model_calls_used", 0):
                raise ValueError("new budget is below the number of attempted model calls")
            config["model_call_budget"] = model_call_budget
            original_config["model_call_budget"] = model_call_budget
            config = models.validate(config)
        identity = code_identity()
        if config != original_config or any(identity[field] != manifest["code"][field] for field in ("source_sha256", "dependencies_sha256")):
            raise ValueError("resume requires the same code and configuration; start a new run to compare changes")
        manifest["config"] = config
    else:
        if dataset is None:
            raise ValueError("dataset is required")
        config = models.validate(config or {})
    # 在大量导入前发现缺失凭据；不读取服务 .env，也不把值写入 manifest。
    for item in (config["answer"], config["judge"], config["embedding"]):
        if item and item["api_key_env"] not in os.environ:
            raise ValueError("a configured API key environment variable is missing")
    dataset = dataset.expanduser().resolve()
    checksum = data.digest(dataset)
    rows = data.load(dataset)
    if resume:
        if checksum != manifest["dataset_sha256"]:
            raise ValueError("dataset checksum changed")
        lookup = {row["question_id"]: row for row in rows}
        chosen = [lookup[qid] for qid in manifest["questions"]]
    else:
        chosen = data.select(rows, limit, seed)
        source = None
        metadata = dataset.parent / "dataset.json"
        if dataset.name == data.DATASET_FILE and metadata.exists():
            candidate = storage.read(metadata)
            if not isinstance(candidate, dict) or candidate.get("repository") != data.DATASET_REPO or candidate.get("sha256") != checksum:
                raise ValueError("download cache provenance does not match dataset")
            source = {field: candidate.get(field) for field in ("repository", "revision", "file", "sha256", "bytes", "license")}
        run = storage.create(root, {"config": config, "dataset_path": str(dataset), "dataset_sha256": checksum, "dataset_source": source,
                                   "dataset_size": len(rows), "seed": seed, "questions": [row["question_id"] for row in chosen],
                                   "code": code_identity(), "model_calls_used": 0})
        manifest = storage.read(run / "manifest.json")
    with storage.locked(run):
        if resume and json.dumps(storage.read(run / "manifest.json"), sort_keys=True) != snapshot:
            raise ValueError("run changed while preparing resume; retry after the other runner finishes")
        if manifest.get("workspace") == "cleaned":
            raise ValueError("workspace was cleaned; inspect the saved report or start a new run")
        started = time.perf_counter()
        manifest.update(status="running", updated_at=storage.now())
        storage.write(run / "manifest.json", manifest)
        previous = signal.getsignal(signal.SIGTERM)
        def interrupt(_signum: int, _frame: Any) -> None:
            raise KeyboardInterrupt()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, interrupt)
        try:
            failed = False
            for case in chosen:
                result = evaluate_case(run, case, manifest)
                failed |= result["status"] == "failed"
                print(json.dumps({"run_id": run.name, "question_id": case["question_id"], "status": result["status"]}), flush=True)
            report(run, chosen, manifest)
            manifest["status"] = "failed" if failed else "completed"
        except BaseException as exc:
            manifest["status"] = "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed"
            raise
        finally:
            if threading.current_thread() is threading.main_thread():
                signal.signal(signal.SIGTERM, previous)
            manifest.update(updated_at=storage.now(), elapsed_ms=manifest.get("elapsed_ms", 0) + (time.perf_counter() - started) * 1000)
            storage.write(run / "manifest.json", manifest)
        if manifest["status"] == "completed" and not keep_workspace:
            # 原始时间线和记忆在 work 中；摘要已进入 results/summary，验证报告后才删除。
            storage.read(run / "summary.json")
            storage.cleanup_unlocked(run)
    return run
