"""运行目录、原子状态文件和受保护的工作区清理。"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from filelock import FileLock, Timeout

OWNER = "linkeemem-longmemeval-v1"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write(path: Path, value: Any) -> None:
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def create(root: Path, config: dict[str, Any]) -> Path:
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    run_id = "lme-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:10]
    run = root / run_id
    run.mkdir()
    (run / "results").mkdir()
    (run / "work").mkdir()
    write(run / "work" / ".workspace.json", {"owner": OWNER, "run_id": run_id})
    write(run / "manifest.json", {"owner": OWNER, "run_id": run_id, "created_at": now(),
                                 "status": "created", "workspace": "present", **config})
    return run


def validate(root: Path, run_id: str) -> Path:
    if not run_id.startswith("lme-") or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-" for char in run_id):
        raise ValueError("invalid benchmark run ID")
    root = root.expanduser().resolve()
    run = root / run_id
    if run.is_symlink() or not run.is_dir() or run.resolve().parent != root:
        raise ValueError("run must be a real directory inside the benchmark root")
    manifest = read(run / "manifest.json")
    if manifest.get("owner") != OWNER or manifest.get("run_id") != run_id:
        raise ValueError("directory is not an owned benchmark run")
    for path in (run / "manifest.json", run / "work", run / "results", run / "run.lock", run / "worker.lock"):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("benchmark paths cannot be symbolic links or junctions")
    return run


@contextmanager
def locked(run: Path) -> Iterator[None]:
    try:
        with FileLock(str(run / "run.lock"), timeout=0):
            # 协调进程被杀后，孤立的 worker 仍然持有自己的锁。
            with FileLock(str(run / "worker.lock"), timeout=0):
                pass
            yield
    except Timeout:
        raise ValueError("benchmark run is active; wait for its runner/worker to finish") from None


def assert_no_links(root: Path) -> None:
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            path = Path(parent) / name
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                raise ValueError("benchmark workspace contains links")


def cleanup_unlocked(run: Path) -> None:
    work = run / "work"
    if not work.exists():
        return
    marker = read(work / ".workspace.json")
    if marker != {"owner": OWNER, "run_id": run.name} or work.resolve().parent != run.resolve():
        raise ValueError("workspace ownership check failed")
    # 不跟随链接，也不删除含有不明链接的运行现场。
    assert_no_links(work)
    shutil.rmtree(work)
    manifest = read(run / "manifest.json")
    manifest.update(workspace="cleaned", cleaned_at=now())
    write(run / "manifest.json", manifest)


def clean(root: Path, run_id: str) -> None:
    run = validate(root, run_id)
    with locked(run):
        cleanup_unlocked(run)


def list_runs(root: Path) -> list[dict[str, Any]]:
    if not root.exists():
        return []
    result = []
    for child in sorted(root.iterdir(), reverse=True):
        try:
            run = validate(root, child.name)
            manifest = read(run / "manifest.json")
            active = False
            try:
                with locked(run):
                    pass
            except ValueError:
                active = True
            result.append({key: manifest.get(key) for key in ("run_id", "created_at", "status", "workspace")}
                          | {"active": active, "interrupted": not active and manifest.get("status") == "running"})
        except (ValueError, OSError, json.JSONDecodeError):
            continue
    return result
