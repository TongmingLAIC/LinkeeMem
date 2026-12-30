"""把单机核心库（core.db）一次性迁移到 PostgreSQL 参考后端。

    python scripts/migrate_sqlite_to_pg.py --source data/memory/storage/shared/core.db \
        --dsn postgresql://user:pass@host/db --schema linkee_shared
    python scripts/migrate_sqlite_to_pg.py --source ... --dsn ... --dry-run

只支持核心库；旧版 memory.db 请先在单机模式升级到核心库后再迁移。
目标 schema 里已有数据时必须加 --force 才会先清空再写入（覆盖前请先备份目标库）。
迁移在单个事务内完成，提交后按表核对行数和内容摘要，不一致时返回非零退出码。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# 依赖外键顺序：被引用的表在前。
_TABLES = (
    "schema_meta", "sources", "memories", "segments", "evidence", "memory_vec",
    "segment_anchors", "events", "event_keys", "event_segments", "entities", "mentions",
    "tidy_proposals", "tidy_dismissed_pairs", "tidy_notices", "topic_confirmations",
    "departure_log", "withdrawn_sources", "jobs", "settings",
)
_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _sqlite_tables(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    return [str(r[1]) for r in db.execute(f"PRAGMA table_info({table})")]


def _check_source(db: sqlite3.Connection) -> None:
    tables = _sqlite_tables(db)
    if "schema_meta" not in tables:
        raise SystemExit("来源库缺少 schema_meta，不是核心库；旧版 memory.db 请先升级到核心库再迁移")
    meta = dict(db.execute("SELECT key, value FROM schema_meta").fetchall())
    if meta.get("mode") != "core":
        raise SystemExit("来源库不是核心模式（mode=core），请先在单机模式完成升级再迁移")
    if "memories" not in tables:
        raise SystemExit("来源库缺少 memories 表")


def _digest_sqlite(db: sqlite3.Connection, table: str, columns: list[str]) -> tuple[int, str]:
    rows = db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY 1").fetchall()
    digest = hashlib.sha256()
    for row in rows:
        digest.update(json.dumps([bytes(v).hex() if isinstance(v, (bytes, bytearray)) else v for v in row],
                                 ensure_ascii=False, default=str).encode("utf-8"))
    return len(rows), digest.hexdigest()


def _digest_pg(conn, table: str, columns: list[str]) -> tuple[int, str]:
    rows = conn.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY 1").fetchall()
    digest = hashlib.sha256()
    for row in rows:
        values = [row[c] for c in columns]
        digest.update(json.dumps([bytes(v).hex() if isinstance(v, (bytes, bytearray, memoryview)) else v
                                  for v in values], ensure_ascii=False, default=str).encode("utf-8"))
    return len(rows), digest.hexdigest()


def migrate(source: Path, dsn: str, schema: str, *, dry_run: bool = False, force: bool = False) -> int:
    if schema and not _SCHEMA_NAME.match(schema):
        print("schema 名只允许小写字母、数字和下划线，且以字母或下划线开头", file=sys.stderr)
        return 2
    if not source.is_file():
        print(f"找不到来源库：{source}", file=sys.stderr)
        return 2
    with closing(sqlite3.connect(str(source))) as src:
        _check_source(src)
        present = [t for t in _TABLES if t in _sqlite_tables(src)]
        plan = {t: _columns(src, t) for t in present}
        if dry_run:
            print("dry-run：将迁移以下表（来源行数）")
            for t in present:
                print(f"  {t}: {src.execute(f'SELECT count(*) FROM {t}').fetchone()[0]}")
            return 0
        if not dsn:
            print("缺少 --dsn", file=sys.stderr)
            return 2

        from linkeemem.core.storage_postgres import PostgresBackend

        backend = PostgresBackend(dsn, schema=schema)
        target_schema = schema or "public"
        with backend.transaction() as conn:
            target_cols = {}
            for t in present:
                rows = conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                    (target_schema, t),
                ).fetchall()
                target_cols[t] = [r["column_name"] for r in rows]
                if not target_cols[t]:
                    print(f"目标库缺少表 {t}", file=sys.stderr)
                    return 2
            occupied = [t for t in present
                        if t != "schema_meta" and conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"]]
            if occupied and not force:
                print("目标库已有数据：" + ", ".join(occupied) + "；确认覆盖请加 --force", file=sys.stderr)
                return 2
            if force:
                # 逆序清空，避免外键顺序问题。
                for t in reversed(present):
                    conn.execute(f"DELETE FROM {t}")
            for t in present:
                cols = [c for c in plan[t] if c in set(target_cols[t])]
                if not cols:
                    continue
                rows = src.execute(f"SELECT {','.join(cols)} FROM {t}").fetchall()
                if not rows:
                    continue
                sql = f"INSERT INTO {t}({','.join(cols)}) VALUES({','.join(['%s'] * len(cols))})"
                with conn.cursor() as cur:
                    cur.executemany(sql, [tuple(bytes(v) if isinstance(v, (bytes, bytearray)) else v
                                                for v in row) for row in rows])
        print("迁移完成，核对结果：")
        failed = 0
        with backend._read() as conn:
            for t in present:
                cols = [c for c in plan[t] if c in set(target_cols[t])]
                if not cols:
                    continue
                src_count, src_hash = _digest_sqlite(src, t, cols)
                dst_count, dst_hash = _digest_pg(conn, t, cols)
                ok = src_count == dst_count and src_hash == dst_hash
                print(f"  {t}: {'一致' if ok else '不一致'}（来源 {src_count} 行，目标 {dst_count} 行）")
                if not ok:
                    failed += 1
        if failed:
            print(f"{failed} 张表核对不一致，请检查来源与目标库", file=sys.stderr)
            return 1
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把核心库 core.db 迁移到 PostgreSQL")
    parser.add_argument("--source", required=True, type=Path, help="核心库 core.db 路径")
    parser.add_argument("--dsn", default="", help="PostgreSQL 连接串")
    parser.add_argument("--schema", default="", help="目标 schema（默认 public）")
    parser.add_argument("--dry-run", action="store_true", help="只列出来源表与行数，不连接目标库")
    parser.add_argument("--force", action="store_true", help="目标 schema 已有数据时清空后写入")
    args = parser.parse_args(argv)
    return migrate(args.source, args.dsn, args.schema, dry_run=args.dry_run, force=args.force)


if __name__ == "__main__":
    raise SystemExit(main())
