"""Back up, restore and reset the shared memory, and load starting data.

Covers everything the agents read and write: the memory library
(LINKEE_DATA_ROOT, default data/memory) and the experience/shortcut store
(SKILL_EVOLUTION_DATA_DIR, default data/evolution). The access token under
data/http is never touched.

    python scripts/data_admin.py backup                      # copy to data/backups/<time>
    python scripts/data_admin.py list
    python scripts/data_admin.py restore data/backups/20261120-153000 --yes
    python scripts/data_admin.py reset --yes                 # empty library
    python scripts/data_admin.py reset --seed scripts/seed_example.json --yes

restore and reset first take a backup of the current data, so they can be
undone with restore. Stop the agents (or the HTTP service) before restore or
reset: a running server keeps files open and may write in the meantime.
Backups taken while agents are running are still consistent: databases are
copied with SQLite's online backup.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.paths import prepare_environment  # noqa: E402

_DATABASE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
_SKIP_SUFFIXES = {"-wal", "-shm", "-journal"}


def _locations() -> dict[str, Path]:
    import os

    prepare_environment()
    return {
        "memory": Path(os.environ["LINKEE_DATA_ROOT"]),
        "evolution": Path(os.environ["SKILL_EVOLUTION_DATA_DIR"]),
    }


def _backups_dir() -> Path:
    import os

    raw = os.environ.get("LINKEE_BACKUP_DIR", "").strip()
    return Path(raw).expanduser().resolve() if raw else ROOT / "data" / "backups"


def _copy_tree(source: Path, target: Path) -> int:
    """Copy a data directory; databases through SQLite's backup API so a live server is safe."""
    copied = 0
    for path in sorted(source.rglob("*")):
        if not path.is_file() or any(path.name.endswith(suffix) for suffix in _SKIP_SUFFIXES):
            continue
        destination = target / path.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix in _DATABASE_SUFFIXES:
            # A connection used as a context manager only commits; close it so
            # Windows releases the file before reset or restore removes it.
            with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
        else:
            shutil.copy2(path, destination)
        copied += 1
    return copied


def backup(label: str = "") -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = _backups_dir() / (f"{stamp}-{label}" if label else stamp)
    suffix = 1
    while target.exists():
        suffix += 1
        target = target.with_name(f"{target.name}-{suffix}")
    files = 0
    for name, source in _locations().items():
        if source.exists():
            files += _copy_tree(source, target / name)
    target.mkdir(parents=True, exist_ok=True)
    (target / "backup.json").write_text(
        json.dumps({"createdAt": stamp, "files": files, "label": label}, ensure_ascii=False), encoding="utf-8",
    )
    return target


def _replace(source: Path | None) -> None:
    for name, location in _locations().items():
        if location.exists():
            shutil.rmtree(location)
        if source is not None and (source / name).exists():
            shutil.copytree(source / name, location)
        else:
            location.mkdir(parents=True, exist_ok=True)


def _seed(path: Path) -> dict[str, int]:
    """Write starting data through the same tools agents use, so it is indexed like real data."""
    data = json.loads(path.read_text(encoding="utf-8"))
    from linkeemem.server import build_app

    app = build_app()
    counts = {"memories": 0, "turns": 0}
    try:
        for item in data.get("memories", []):
            app.call_tool("memory_save", dict(item), "seed")
            counts["memories"] += 1
        for conversation in data.get("conversations", []):
            result = app.call_tool("memory_import_conversation", dict(conversation), "seed")
            counts["turns"] += result["saved"]
    finally:
        app.evolution.store.close()
    return counts


def migrate_devices(profile: str, owner: str, *, dry_run: bool = False) -> dict[str, object]:
    """将个人库里历史上把 agent/设备名写成 person 的旧记录归并到统一归属人，并回填 device_id。"""
    clean_owner = owner.strip()[:80]
    if not clean_owner:
        raise ValueError("owner 不能为空")
    prepare_environment()
    from linkeemem.device import DeviceContext, ensure_devices_table, touch_device

    db_path = _locations()["memory"] / "storage" / profile / "memory.db"
    if not db_path.exists():
        return {"profile": profile, "owner": clean_owner, "dryRun": dry_run, "matched": 0, "migrated": 0, "devices": []}

    matched_rows: list[tuple[str, dict[str, object], str]] = []
    with closing(sqlite3.connect(db_path)) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory_v2)")}
        if not dry_run:
            for col in ("device_id", "device_type"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE memory_v2 ADD COLUMN {col} TEXT")
                    cols.add(col)
            ensure_devices_table(conn)
        dev_expr = "COALESCE(device_id, '')" if "device_id" in cols else "''"
        rows = conn.execute(
            f"SELECT id, metadata, COALESCE(person, ''), COALESCE(layer, 'member'), {dev_expr} FROM memory_v2"
        ).fetchall()
        for item_id, raw_meta, col_person, col_layer, col_device in rows:
            if col_device or col_layer != "member":
                continue
            try:
                meta = json.loads(raw_meta or "{}")
            except json.JSONDecodeError:
                meta = {}
            if not isinstance(meta, dict):
                continue
            if isinstance(meta.get("device"), dict) and meta["device"].get("id"):
                continue
            agent = str(meta.get("agent") or "").strip()
            person = str(meta.get("person") or col_person or "").strip()
            if not agent or person != agent or person == clean_owner:
                continue
            matched_rows.append((str(item_id), meta, agent))

        seen_devices: set[str] = set()
        if not dry_run and matched_rows:
            for item_id, meta, agent in matched_rows:
                meta["person"] = clean_owner
                meta["device"] = {"id": agent, "type": "unknown", "name": agent}
                seen_devices.add(agent)
                conn.execute(
                    "UPDATE memory_v2 SET person = ?, device_id = ?, device_type = ?, metadata = ? WHERE id = ?",
                    (clean_owner, agent, "unknown", json.dumps(meta, ensure_ascii=False), item_id),
                )
            conn.commit()
        else:
            seen_devices = {agent for _, _, agent in matched_rows}

    if not dry_run:
        for agent in sorted(seen_devices):
            touch_device(
                profile,
                DeviceContext(id=agent, type="unknown", name=agent, source="migrate"),
                owner_person=clean_owner,
                agent=agent,
                team_mode=False,
            )

    return {
        "profile": profile,
        "owner": clean_owner,
        "dryRun": dry_run,
        "matched": len(matched_rows),
        "migrated": 0 if dry_run else len(matched_rows),
        "devices": sorted(seen_devices),
    }


def _confirm(args: argparse.Namespace, action: str) -> None:
    if not args.yes:
        raise SystemExit(f"{action}会覆盖当前数据（会先自动备份）。确认后加 --yes 再运行。")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    backup_parser = sub.add_parser("backup", help="备份当前数据")
    backup_parser.add_argument("--label", default="", help="备份目录名后缀，例如 before-demo")
    sub.add_parser("list", help="列出已有备份")
    restore_parser = sub.add_parser("restore", help="用备份替换当前数据")
    restore_parser.add_argument("path", type=Path)
    restore_parser.add_argument("--yes", action="store_true")
    reset_parser = sub.add_parser("reset", help="清空当前数据，可选灌入初始数据")
    reset_parser.add_argument("--seed", type=Path, default=None, help="初始数据 JSON，格式见 scripts/seed_example.json")
    reset_parser.add_argument("--yes", action="store_true")
    migrate_parser = sub.add_parser("migrate-devices", help="将历史个人库中用设备/智能体名当 person 的旧记录归并到本人")
    migrate_parser.add_argument("--profile", default="shared", help="库名，默认 shared")
    migrate_parser.add_argument("--owner", required=True, help="归并后的统一归属人名称")
    migrate_parser.add_argument("--dry-run", action="store_true", help="只统计预览，不写入修改")
    args = parser.parse_args()

    if args.command == "backup":
        print(json.dumps({"backup": str(backup(args.label))}, ensure_ascii=False))
    elif args.command == "list":
        for entry in sorted(_backups_dir().glob("*/backup.json")):
            info = json.loads(entry.read_text(encoding="utf-8"))
            print(f"{entry.parent}  {info.get('files', 0)} 个文件")
    elif args.command == "restore":
        source = args.path.resolve()
        if not (source / "backup.json").exists():
            raise SystemExit(f"不是备份目录：{source}")
        _confirm(args, "恢复")
        saved = backup("before-restore")
        _replace(source)
        print(json.dumps({"restored": str(source), "previous": str(saved)}, ensure_ascii=False))
    elif args.command == "reset":
        if args.seed is not None and not args.seed.exists():
            raise SystemExit(f"找不到初始数据文件：{args.seed}")
        _confirm(args, "重置")
        saved = backup("before-reset")
        _replace(None)
        seeded = _seed(args.seed) if args.seed is not None else {}
        print(json.dumps({"reset": True, "previous": str(saved), "seeded": seeded}, ensure_ascii=False))
    elif args.command == "migrate-devices":
        print(json.dumps(migrate_devices(args.profile, args.owner, dry_run=args.dry_run), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
