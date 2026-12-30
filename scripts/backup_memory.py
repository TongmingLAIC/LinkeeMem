"""备份、恢复和整理记忆库的 SQLite 文件。

    python scripts/backup_memory.py backup --out D:/backups/linkee
    python scripts/backup_memory.py restore --from D:/backups/linkee/20260101-120000 --force
    python scripts/backup_memory.py vacuum

备份用 SQLite 在线备份接口，库在运行时也能做出一致的副本；每个副本都会做
integrity_check 并把大小和 sha256 写进 manifest.json。恢复是覆盖操作，必须传 --force。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

SUFFIXES = (".db", ".sqlite3", ".sqlite")


def _databases() -> list[Path]:
    from linkeemem.admin_data import evolution_database
    from linkeemem.paths import memory_root

    roots = [memory_root()]
    try:
        roots.append(evolution_database().parent)
    except Exception:  # noqa: BLE001 配置不完整时仍然备份记忆目录
        pass
    found: dict[Path, Path] = {}
    for base in roots:
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if path.is_file() and path.suffix in SUFFIXES and not path.name.endswith(("-wal", "-shm", "-journal")):
                found.setdefault(path.resolve(), base.resolve())
    return sorted(found)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _integrity(path: Path) -> bool:
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row and row[0] == "ok")
    except sqlite3.Error:
        return False


def backup(out: Path) -> int:
    from linkeemem.paths import memory_root

    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = out / stamp
    target.mkdir(parents=True, exist_ok=True)
    base = memory_root().resolve().parent
    entries = []
    for path in _databases():
        try:
            relative = path.relative_to(base)
        except ValueError:
            relative = Path(path.name)
        dest = target / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(dest)) as dst:
            src.backup(dst)
            dst.commit()
        ok = _integrity(dest)
        entries.append({"path": str(relative), "bytes": dest.stat().st_size,
                        "sha256": _sha256(dest), "integrity": ok})
        print(f"{'ok ' if ok else 'BAD'} {relative} ({dest.stat().st_size} bytes)")
    manifest = {"createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "source": str(memory_root()),
                "files": entries}
    (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"备份完成：{target}（{len(entries)} 个库）")
    return 0 if all(e["integrity"] for e in entries) else 1


def restore(source: Path, force: bool) -> int:
    from linkeemem.paths import memory_root

    manifest_path = source / "manifest.json"
    if not manifest_path.is_file():
        print("找不到 manifest.json，这不是一份完整的备份")
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base = memory_root().resolve().parent
    planned = []
    for entry in manifest.get("files", []):
        rel = Path(entry["path"])
        if rel.is_absolute() or ".." in rel.parts:
            print(f"跳过不安全的路径：{rel}")
            return 2
        src = source / rel
        if not src.is_file() or _sha256(src) != entry["sha256"] or not _integrity(src):
            print(f"备份文件校验失败：{rel}")
            return 2
        planned.append((src, base / rel))
    if not force:
        print("恢复会覆盖现有库，确认后加 --force 重试；计划覆盖：")
        for _, dest in planned:
            print(f"  {dest}")
        return 2
    for src, dest in planned:
        dest.parent.mkdir(parents=True, exist_ok=True)
        for side in ("-wal", "-shm", "-journal"):
            sidecar = dest.with_name(dest.name + side)
            if sidecar.exists():
                sidecar.unlink()
        with closing(sqlite3.connect(src)) as s, closing(sqlite3.connect(dest)) as d:
            s.backup(d)
            d.commit()
        print(f"已恢复 {dest}")
    print(f"恢复完成：{len(planned)} 个库。请重启服务后再使用。")
    return 0


def vacuum() -> int:
    for path in _databases():
        before = path.stat().st_size
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        print(f"{path.name}: {before} -> {path.stat().st_size} bytes")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="LinkeeMem 库备份、恢复与整理")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--out", type=Path, required=True)
    r = sub.add_parser("restore")
    r.add_argument("--from", dest="source", type=Path, required=True)
    r.add_argument("--force", action="store_true")
    sub.add_parser("vacuum")
    args = parser.parse_args()
    if args.command == "backup":
        return backup(args.out)
    if args.command == "restore":
        return restore(args.source, args.force)
    return vacuum()


if __name__ == "__main__":
    raise SystemExit(main())
