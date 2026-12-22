#!/usr/bin/env python3
"""把旧库 memory.db 单向迁移到核心库 core.db。只读旧库、写新库，迁移前备份，迁完对账。

用法：
    python scripts/migrate_core.py --list
    python scripts/migrate_core.py --library shared
    python scripts/migrate_core.py --all [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.core import Core  # noqa: E402
from linkeemem.core.search_text import content_key, index_terms  # noqa: E402
from linkeemem.core.store import CORE_VERSION  # noqa: E402

# 旧 kind -> (核心 kind, 对外 kind)。summary 不迁成记忆，迁成片段。
KINDS = {
    "fact": ("fact", "fact"),
    "preference": ("preference", "preference"),
    "decision": ("decision", "decision"),
    "workflow": ("rule", "workflow"),
    "skill": ("procedure", "skill"),
    "experience": ("procedure", "experience"),
}
STATUSES = {"active", "archived", "superseded"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso(value) -> str:
    if value in (None, ""):
        return ""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not seconds:
        return ""
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _meta(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _short(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:24]


def _source(db: sqlite3.Connection, *, kind: str, person: str, layer: str, project: str, session_key: str,
            title: str, now: str) -> str:
    key = _short(kind, person, layer, project, session_key, title)
    sid = "src_" + key
    db.execute(
        """INSERT OR IGNORE INTO sources(id, kind, person, layer, project, session_key, title, created_at, occurred_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (sid, kind, person, layer, project, session_key, title, now, now),
    )
    return sid


def _next_seq(db: sqlite3.Connection, source_id: str) -> int:
    row = db.execute("SELECT coalesce(max(seq), -1) + 1 FROM segments WHERE source_id=?", (source_id,)).fetchone()
    return int(row[0])


def _insert_segment(db: sqlite3.Connection, *, segment_id: str, source_id: str, kind: str, text: str,
                    locator: dict, occurred_at: str, created_at: str, status: str, archived_at: str,
                    data: dict, external_id: str = "") -> None:
    seq = _next_seq(db, source_id)
    meta = json.dumps({"data": data, "anchors": []}, ensure_ascii=False, separators=(",", ":"))
    db.execute(
        """INSERT OR IGNORE INTO segments(id, source_id, seq, kind, text, locator, occurred_at, created_at,
               content_key, terms, status, archived_at, expires_at, meta, external_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)""",
        (segment_id, source_id, seq, kind, text, json.dumps(locator, ensure_ascii=False, separators=(",", ":")),
         occurred_at, created_at, content_key(text), index_terms(text, ()), status, archived_at, meta, external_id),
    )


def _insert_memory(db: sqlite3.Connection, row: dict, now: str) -> None:
    meta = _meta(row.get("metadata"))
    legacy_id = str(row["id"])
    core_kind, public_kind = KINDS[row["kind"]]
    status = row.get("status") if row.get("status") in STATUSES else "active"
    recorded_at = _iso(row.get("created_at")) or now
    occurred_at = _iso(row.get("occurred_at")) or recorded_at
    archived_at = _iso(row.get("archived_at")) if status == "archived" else ""
    superseded_at = _iso(row.get("updated_at")) if status == "superseded" else ""
    text = str(row.get("content") or "")
    project = str(meta.get("project") or "")
    layer = row.get("layer") if row.get("layer") in ("member", "team") else "member"
    db.execute(
        """INSERT OR IGNORE INTO memories
           (id, text, kind, public_kind, subject, scope, session_id, person, layer, project, occurred_at,
            valid_from, valid_to, recorded_at, superseded_at, status, supersedes, superseded_by,
            confidence, source_tier, origin, conflict_group, terms, metadata, updated_at, content_key,
            archived_at, archived_by, recall_count, last_recalled_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '',
            ?, ?)""",
        (legacy_id, text, core_kind, public_kind, str(meta.get("subject") or ""),
         row.get("scope") if row.get("scope") in ("global", "profile", "session") else "profile",
         str(row.get("session_id") or ""), str(row.get("person") or ""), layer, project, occurred_at,
         occurred_at, str(meta.get("validTo") or ""), recorded_at, superseded_at, status,
         str(meta.get("supersedes") or ""), str(meta.get("superseded_by") or ""),
         float(row.get("confidence") or 1.0) if isinstance(row.get("confidence"), (int, float)) else 1.0,
         "direct", str(row.get("origin") or "agent"), str(meta.get("conflictGroup") or ""),
         index_terms(text, ()), json.dumps(meta, ensure_ascii=False, separators=(",", ":")), now,
         str(row.get("content_key") or "") or content_key(text), archived_at,
         int(row.get("recall_count") or 0) if isinstance(row.get("recall_count"), (int, float)) else 0,
         _iso(row.get("last_recalled_at"))),
    )


def _chroma_chunks(folder: Path) -> tuple[list[dict], str]:
    path = folder / "chroma"
    if not path.exists():
        return [], ""
    try:
        import chromadb
    except ImportError:
        return [], "未安装 chromadb，文档块未迁移"
    client = None
    try:
        client = chromadb.PersistentClient(path=str(path))
        chunks: list[dict] = []
        for collection in client.list_collections():
            name = getattr(collection, "name", collection)
            data = client.get_collection(name).get(include=["documents", "metadatas"])
            for cid, document, metadata in zip(data["ids"], data["documents"], data["metadatas"], strict=True):
                if not isinstance(document, str) or not document.strip():
                    continue
                metadata = metadata or {}
                source = str(metadata.get("source") or metadata.get("title") or name).replace("\\", "/")
                ordinal = metadata.get("_chunk_ordinal", metadata.get("chunk", 0))
                chunks.append({"id": str(cid), "text": document, "source": source,
                               "ordinal": ordinal if isinstance(ordinal, int) else 0})
        return chunks, ""
    except Exception as exc:  # noqa: BLE001 文档索引损坏时其余部分照常迁移
        return [], f"读取文档索引失败，文档块未迁移：{type(exc).__name__}"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 旧版 chromadb 没有 close
                pass


def _graph_edges(folder: Path) -> tuple[list[dict], str]:
    path = folder / "graph.json"
    if not path.exists():
        return [], ""
    try:
        graph = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"graph.json 无法解析，图谱未迁移：{type(exc).__name__}"
    if not isinstance(graph, dict):
        return [], "graph.json 格式不是对象，图谱未迁移"
    nodes = {str(node.get("id")): node for node in graph.get("nodes") or [] if isinstance(node, dict)}
    edges = []
    for edge in graph.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        src, dst, rel = str(edge.get("src") or ""), str(edge.get("dst") or ""), str(edge.get("rel") or "")
        if not src or not dst or not rel:
            continue
        props = edge.get("props") if isinstance(edge.get("props"), dict) else {}
        locators = []
        for item in props.get("evidence") or []:
            locator = item.get("locator") if isinstance(item, dict) else None
            if isinstance(locator, dict) and locator.get("uri"):
                locators.append(str(locator["uri"]))
        weight = edge.get("w")
        edges.append({
            "src": src, "dst": dst, "rel": rel,
            "confidence": float(weight) if isinstance(weight, (int, float)) and 0 <= weight <= 1 else 1.0,
            "source": str(props.get("source") or ""), "locator": locators,
            "subject_type": str((nodes.get(src) or {}).get("type") or "entity"),
            "object_type": str((nodes.get(dst) or {}).get("type") or "entity"),
        })
    return edges, ""


def _migrate_docs(db: sqlite3.Connection, chunks: list[dict], now: str) -> int:
    before = db.execute("SELECT count(*) FROM segments").fetchone()[0]
    for chunk in chunks:
        source_id = _source(db, kind="doc", person="", layer="team", project="", session_key="",
                            title=chunk["source"], now=now)
        _insert_segment(
            db, segment_id="seg_doc_" + _short(chunk["source"], str(chunk["ordinal"]), chunk["id"]),
            source_id=source_id, kind="doc", text=chunk["text"],
            locator={"source": chunk["source"], "chunk": chunk["ordinal"]}, occurred_at=now, created_at=now,
            status="active", archived_at="",
            data={"title": chunk["source"], "source": chunk["source"], "ordinal": chunk["ordinal"],
                  "text": chunk["text"]},
            external_id=chunk["id"],
        )
    return db.execute("SELECT count(*) FROM segments").fetchone()[0] - before


def _migrate_graph(db: sqlite3.Connection, edges: list[dict], now: str) -> int:
    for edge in edges:
        for name, kind in ((edge["src"], edge["subject_type"]), (edge["dst"], edge["object_type"])):
            db.execute(
                """INSERT OR IGNORE INTO entities(id, name, kind, category, aliases, english, definition,
                       project, source, updated_at) VALUES (?, ?, 'entity', ?, '[]', '', '', '', 'legacy-graph', ?)""",
                ("ent_" + _short("graph", name), name, kind, now),
            )
        text = f"{edge['src']} {edge['rel']} {edge['dst']}"
        metadata = {"relation": edge["rel"], "object": edge["dst"], "subject_type": edge["subject_type"],
                    "object_type": edge["object_type"], "confidence": edge["confidence"],
                    "source": edge["source"], "locator": edge["locator"]}
        db.execute(
            """INSERT OR IGNORE INTO memories
               (id, text, kind, public_kind, subject, scope, session_id, person, layer, project, occurred_at,
                valid_from, recorded_at, status, confidence, source_tier, origin, terms, metadata, updated_at,
                content_key, archived_at, archived_by)
               VALUES (?, ?, 'fact', 'fact', ?, 'profile', '', '', 'team', '', '', '', ?, 'active', ?, 'direct',
                       'import', ?, ?, ?, ?, '', '')""",
            ("mem_" + _short("graph", edge["src"], edge["rel"], edge["dst"]), text, edge["src"], now,
             edge["confidence"], index_terms(text, ()),
             json.dumps(metadata, ensure_ascii=False, separators=(",", ":")), now, content_key(text)),
        )
    return len(edges)


def _reconcile(core_path: Path, expected: dict[str, str], graph_ids: list[str], edge_count: int) -> dict:
    sample_ids = sorted(expected)
    sample = random.Random(0).sample(sample_ids, min(50, len(sample_ids)))
    missing, mismatched, graph_missing = [], [], []
    with closing(sqlite3.connect(core_path)) as db:
        db.row_factory = sqlite3.Row
        rows = {row["id"]: row["text"] for row in db.execute("SELECT id, text FROM memories")}
    for item_id, text in expected.items():
        if item_id not in rows:
            missing.append(item_id)
        elif item_id in sample and rows[item_id] != text:
            mismatched.append(item_id)
    graph_missing = [gid for gid in graph_ids if gid not in rows]
    total_legacy = len(expected) + edge_count
    return {
        "ok": not missing and not mismatched and not graph_missing and len(rows) == total_legacy,
        "legacy_memories": len(expected), "graph_edges": edge_count, "core_memories": len(rows),
        "missing": missing[:20], "missing_count": len(missing), "mismatched": mismatched[:20],
        "graph_missing_count": len(graph_missing), "sampled": len(sample),
    }


def migrate_library(folder: Path, *, dry_run: bool = False) -> dict:
    """迁移一个库目录（含 memory.db）。返回报告；对账不过时删除新建的 core.db 并报错。"""
    folder = Path(folder)
    legacy = folder / "memory.db"
    target = folder / "core.db"
    report: dict = {"library": folder.name, "ok": False, "dry_run": dry_run}
    if not legacy.is_file():
        report["error"] = "找不到 memory.db，无需迁移"
        return report
    if target.exists():
        report["error"] = "core.db 已存在，拒绝重复迁移；请先确认已有核心库或从备份恢复"
        return report
    with closing(sqlite3.connect(legacy.as_uri() + "?mode=ro", uri=True)) as src:
        src.row_factory = sqlite3.Row
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "memory_v2" not in tables:
            report["error"] = "memory.db 里没有 memory_v2 表，无法迁移"
            return report
        rows = [dict(row) for row in src.execute("SELECT * FROM memory_v2 ORDER BY id")]
    memories = [row for row in rows if row.get("kind") in KINDS]
    summaries = [row for row in rows if row.get("kind") == "summary"]
    report.update(legacy_total=len(rows), memories=len(memories), summaries=len(summaries))
    if dry_run:
        report["ok"] = True
        return report

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backups = folder / "backups"
    backups.mkdir(exist_ok=True)
    backup_path = backups / f"memory.db.{stamp}.bak"
    with closing(sqlite3.connect(legacy)) as src, closing(sqlite3.connect(backup_path)) as dst:
        src.backup(dst)
    report["backup"] = str(backup_path)

    # 核心库不允许同目录还有 memory.db，先把旧库改名并记住原路径，失败时改回。
    with closing(sqlite3.connect(legacy)) as old:
        old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    staging = folder / "memory.db.migrating"
    if staging.exists():
        staging.unlink()
    legacy.replace(staging)
    for suffix in ("-wal", "-shm"):
        sidecar = folder / ("memory.db" + suffix)
        if sidecar.exists():
            sidecar.unlink()

    now = _now()
    try:
        core = Core(target)
        with core.write() as db:
            for row in memories:
                _insert_memory(db, row, now)
            for row in summaries:
                meta = _meta(row.get("metadata"))
                layer = row.get("layer") if row.get("layer") in ("member", "team") else "member"
                person = str(row.get("person") or "")
                source_id = _source(db, kind="legacy", person=person, layer=layer,
                                    project=str(meta.get("project") or ""), session_key=str(row.get("session_id") or ""),
                                    title="legacy summary", now=now)
                _insert_segment(
                    db, segment_id="seg_" + str(row["id"]), source_id=source_id, kind="summary",
                    text=str(row.get("content") or ""), locator={"legacyId": str(row["id"])},
                    occurred_at=_iso(row.get("occurred_at")) or _iso(row.get("created_at")) or now,
                    created_at=_iso(row.get("created_at")) or now,
                    status=row.get("status") if row.get("status") in ("active", "archived") else "active",
                    archived_at=_iso(row.get("archived_at")), data={"text": str(row.get("content") or "")},
                    external_id=str(row["id"]),
                )
            chunks, docs_note = _chroma_chunks(folder)
            report["docs"] = _migrate_docs(db, chunks, now)
            edges, graph_note = _graph_edges(folder)
            report["graph_edges"] = _migrate_graph(db, edges, now)
            report["notes"] = [note for note in (docs_note, graph_note) if note]
            graph_ids = ["mem_" + _short("graph", e["src"], e["rel"], e["dst"]) for e in edges]
            expected = {str(row["id"]): str(row.get("content") or "") for row in memories}
        check = _reconcile(target, expected, graph_ids, len(edges))
        report["reconcile"] = check
        if not check["ok"]:
            raise ValueError(f"对账不一致：缺少 {check['missing_count']} 条，正文不符 {len(check['mismatched'])} 条")
        with core.write() as db:
            db.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('migrated_from', 'memory.db')")
            db.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('migrated_at', ?)", (now,))
    except Exception:
        for leftover in (target, target.with_name("core.db-wal"), target.with_name("core.db-shm")):
            if leftover.exists():
                leftover.unlink()
        if staging.exists():
            staging.replace(legacy)
        raise

    # 旧库写模式标记后保留为 memory.db.migrated，让核心模式可以写同一个目录。
    with closing(sqlite3.connect(staging)) as old:
        old.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)")
        old.executemany("INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)", (
            ("mode", "legacy-migrated"), ("migrated_to_core_at", now),
            ("migrated_core_version", str(CORE_VERSION))))
        old.commit()
        old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    migrated = folder / "memory.db.migrated"
    if migrated.exists():
        migrated.unlink()
    staging.replace(migrated)
    report["migrated_legacy"] = str(migrated)
    report["ok"] = True
    return report


def _libraries(root: Path) -> list[Path]:
    storage = root / "storage"
    return sorted(path for path in storage.glob("*/memory.db") if path.is_file())


def main(argv: list[str] | None = None) -> int:
    from linkeemem.paths import memory_root

    parser = argparse.ArgumentParser(description="把旧库 memory.db 单向迁移到核心库 core.db")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--library", help="库名或库目录路径")
    group.add_argument("--all", action="store_true", help="迁移所有含 memory.db 的库")
    parser.add_argument("--list", action="store_true", help="列出待迁移的库")
    parser.add_argument("--root", help="覆盖数据根目录下的 memory 目录")
    parser.add_argument("--dry-run", action="store_true", help="只检查不写入")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else memory_root()
    storage = root / "storage"
    if args.list:
        for path in _libraries(root):
            print(path.parent.name)
        return 0
    if args.library:
        candidate = Path(args.library)
        folder = candidate if candidate.is_dir() else storage / args.library
        targets = [folder]
    elif args.all:
        targets = [path.parent for path in _libraries(root)]
    else:
        parser.print_help()
        return 2
    if not targets:
        print("没有找到需要迁移的 memory.db")
        return 1
    reports, failed = [], False
    for folder in targets:
        try:
            report = migrate_library(folder, dry_run=args.dry_run)
        except Exception as exc:  # noqa: BLE001 一个库失败不影响其余库，最终返回非零
            report = {"library": folder.name, "ok": False, "error": str(exc)}
        reports.append(report)
        failed = failed or not report.get("ok")
        if args.json:
            continue
        status = "完成" if report.get("ok") else "失败"
        print(f"[{status}] {report['library']}: {report.get('error') or json.dumps(report, ensure_ascii=False)}")
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
