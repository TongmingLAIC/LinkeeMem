"""LongMemEval 命令行：下载缓存、运行、续跑、报告比较与工作区清理。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

from filelock import FileLock

from . import data, models, storage
from .runner import run_benchmark

DEFAULT_ROOT = Path(__file__).resolve().parents[3] / "data" / "benchmarks"
DEFAULT_CACHE = Path(__file__).resolve().parents[3] / "data" / "benchmark-cache"


def download(cache: Path, revision: str | None = None) -> Path:
    cache = cache.expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    if revision is None:
        with urllib.request.urlopen("https://huggingface.co/api/datasets/" + data.DATASET_REPO, timeout=60) as response:
            revision = json.load(response)["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("dataset revision must be a full commit hash")
    with FileLock(str(cache / "download.lock"), timeout=60):
        directory = cache / revision
        if directory.is_symlink():
            raise ValueError("dataset revision directory cannot be a link")
        directory.mkdir(exist_ok=True)
        target = directory / data.DATASET_FILE
        metadata = directory / "dataset.json"
        if any(path.is_symlink() for path in (target, metadata, directory / (data.DATASET_FILE + ".part"))):
            raise ValueError("dataset cache files cannot be links")
        if target.exists() and metadata.exists() and data.digest(target) == storage.read(metadata)["sha256"]:
            return target
        temporary = directory / (data.DATASET_FILE + ".part")
        url = f"https://huggingface.co/datasets/{data.DATASET_REPO}/resolve/{revision}/{data.DATASET_FILE}"
        try:
            size = 0
            with urllib.request.urlopen(url, timeout=60) as response, temporary.open("wb") as output:
                while block := response.read(1024 * 1024):
                    size += len(block)
                    if size > 1024 ** 3:
                        raise ValueError("S dataset download exceeded the 1 GiB limit")
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
            data.load(temporary)
            checksum = data.digest(temporary)
            os.replace(temporary, target)
            storage.write(metadata, {"repository": data.DATASET_REPO, "revision": revision, "file": data.DATASET_FILE,
                                     "sha256": checksum, "bytes": size, "source": url, "license": "MIT"})
        finally:
            temporary.unlink(missing_ok=True)
        return target


def compare(root: Path, identifiers: list[str]) -> dict[str, Any]:
    manifests, summaries = [], []
    for run_id in identifiers:
        run = storage.validate(root, run_id)
        manifests.append(storage.read(run / "manifest.json"))
        summaries.append(storage.read(run / "summary.json"))
    reference = manifests[0]
    mismatches = []
    for manifest in manifests[1:]:
        for field in ("dataset_sha256", "questions"):
            if manifest[field] != reference[field]:
                mismatches.append(field)
        for field in ("top_k", "context_chars", "answer", "judge"):
            if manifest["config"][field] != reference["config"][field]:
                mismatches.append(field)
    return {"comparable": not mismatches, "mismatches": sorted(set(mismatches)),
            "runs": [{"run_id": summary["run_id"], "mode": summary["config"]["mode"], "code": summary["code"],
                      "metrics": summary["groups"]["all"], "timings": summary["timings"]} for summary in summaries]}


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Run isolated LongMemEval evaluations; never reads the service .env")
    commands = result.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("download", help="download the official cleaned S dataset into a revisioned cache")
    fetch.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    fetch.add_argument("--revision", help="pinned Hugging Face dataset commit; defaults to the current commit")
    for name in ("run", "resume"):
        sub = commands.add_parser(name)
        sub.add_argument("--root", type=Path, default=DEFAULT_ROOT)
        sub.add_argument("--dataset", type=Path, required=name == "run")
        sub.add_argument("--config", type=Path, help="JSON with model names and API key ENVIRONMENT VARIABLE NAMES only")
        sub.add_argument("--keep-workspace", action="store_true")
        if name == "run":
            sub.add_argument("--limit", type=int, default=20, help="fixed stratified development subset; use 500 for full S")
            sub.add_argument("--seed", type=int, default=17)
        else:
            sub.add_argument("run_id")
            sub.add_argument("--model-call-budget", type=int, help="explicitly increase the answer/judge attempt budget for a resumed run")
    for name in ("list", "clean", "compare"):
        sub = commands.add_parser(name)
        sub.add_argument("--root", type=Path, default=DEFAULT_ROOT)
        if name == "clean":
            sub.add_argument("run_id", help="remove only this run's workspace; retain reports and download cache")
        if name == "compare":
            sub.add_argument("run_ids", nargs="+", help="compare saved reports, including after workspace cleanup")
    return result


def main() -> None:
    args = parser().parse_args()
    try:
        if args.command == "download":
            print(download(args.cache, args.revision))
        elif args.command == "list":
            print(json.dumps(storage.list_runs(args.root), indent=2))
        elif args.command == "clean":
            storage.clean(args.root, args.run_id)
            print(json.dumps({"run_id": args.run_id, "workspace": "cleaned", "reports": "retained"}))
        elif args.command == "compare":
            print(json.dumps(compare(args.root, args.run_ids), indent=2))
        else:
            config = models.validate(storage.read(args.config)) if args.config else None
            run = run_benchmark(args.root, args.dataset, config, limit=getattr(args, "limit", 20), seed=getattr(args, "seed", 17),
                                keep_workspace=args.keep_workspace, resume=getattr(args, "run_id", None), model_call_budget=getattr(args, "model_call_budget", None))
            manifest = storage.read(run / "manifest.json")
            print(json.dumps({"run_id": run.name, "status": manifest["status"], "report": str(run / "report.md"), "workspace": manifest["workspace"]}))
            if manifest["status"] != "completed":
                raise SystemExit(1)
    except KeyboardInterrupt:
        print("Benchmark interrupted; workspace retained. Use list and resume.", file=sys.stderr)
        raise SystemExit(130) from None
    except Exception as exc:
        print(f"Benchmark failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
