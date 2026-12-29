"""管理端资料写入：文档、表格、图谱的上传、编辑和删除，以及操作审计、撤销和待审队列。

只操作核心引擎的库（core.db）；旧引擎库返回说明。写入后同步检索片段和索引，
审计记录存在库目录下的 admin_audit.db，不进入记忆库本身。每条写操作的审计带
写入前的快照（snapshot），可以按审计编号撤销或恢复到写入前的样子。
"""
from __future__ import annotations

import base64
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from linkeemem import admin_core

AUDIT_ACTIONS = {
    "kb_upload", "kb_update", "kb_delete",
    "db_upload", "db_row_insert", "db_row_update", "db_row_delete", "db_table_delete",
    "graph_upsert", "graph_delete", "graph_entity_delete", "graph_merge",
}
UNDOABLE = {
    "kb_upload", "kb_update", "kb_delete",
    "db_upload", "db_row_insert", "db_row_update", "db_row_delete", "db_table_delete",
    "graph_upsert", "graph_delete", "graph_entity_delete", "graph_merge",
}
SNAPSHOT_LIMIT = 5000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _audit_path(workspace: str):
    return admin_core.library_root() / "storage" / workspace / "admin_audit.db"


def _connect(workspace: str) -> sqlite3.Connection:
    path = _audit_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, operator TEXT, workspace TEXT,
        action TEXT, target TEXT, detail TEXT)""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(audit)")}
    for name, kind in (("snapshot", "TEXT"), ("undone", "INTEGER DEFAULT 0"), ("undo_of", "INTEGER")):
        if name not in columns:
            db.execute(f"ALTER TABLE audit ADD COLUMN {name} {kind}")
    db.execute("""CREATE TABLE IF NOT EXISTS pending_materials(
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, person TEXT, workspace TEXT, kind TEXT,
        filename TEXT, payload TEXT, status TEXT, reviewer TEXT, reviewed_at TEXT,
        result TEXT, reason TEXT)""")
    return db


def record_audit(workspace: str, action: str, target: str = "", detail: str = "", operator: str = "",
                 snapshot: Any = None, undo_of: int | None = None) -> int:
    """记一条管理端资料变更，返回审计编号。审计失败不阻断已经完成的写入。"""
    try:
        serialized = None if snapshot is None else json.dumps(snapshot, ensure_ascii=False)
        with closing(_connect(workspace)) as db, db:
            cursor = db.execute(
                "INSERT INTO audit(at, operator, workspace, action, target, detail, snapshot, undo_of) VALUES (?,?,?,?,?,?,?,?)",
                (_now(), operator[:80], workspace, action[:80], target[:300], detail[:1000], serialized, undo_of))
            return int(cursor.lastrowid)
    except sqlite3.Error:
        return 0


def list_audit(workspace: str, limit: int = 100) -> dict[str, Any]:
    path = _audit_path(workspace)
    if not path.is_file():
        return {"workspace": workspace, "items": []}
    with closing(_connect(workspace)) as db:
        rows = db.execute(
            """SELECT id, at, operator, action, target, detail, snapshot IS NOT NULL AS has_snapshot,
                      undone, undo_of FROM audit ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
    items = [{"id": r["id"], "at": r["at"], "operator": r["operator"], "action": r["action"],
              "target": r["target"], "detail": r["detail"], "undone": bool(r["undone"]),
              "undoOf": r["undo_of"], "hasSnapshot": bool(r["has_snapshot"]),
              "undoable": r["action"] in UNDOABLE and not r["undone"] and r["undo_of"] is None}
             for r in rows]
    return {"workspace": workspace, "items": items}


def _require_core(workspace: str) -> None:
    if not admin_core.is_core(workspace):
        raise ValueError("管理端资料编辑只支持核心引擎的库（core.db）")


def _core(workspace: str):
    _require_core(workspace)
    return admin_core._core(workspace)


def _doc_snapshot(workspace: str, source: str) -> dict[str, Any] | None:
    try:
        detail = kb_document(workspace, source)
    except ValueError:
        return None
    return {"source": detail["source"], "text": detail["text"], "layer": detail["layer"],
            "person": detail["person"], "project": detail["project"]}


def _write_document(core, snapshot: dict[str, Any], provider: Any) -> dict[str, Any]:
    from linkeemem.core import docs

    docs.delete_document(core, snapshot["source"], {})
    return docs.add_text(core, snapshot["text"], snapshot["source"],
                         person=snapshot.get("person") or "admin", layer=snapshot.get("layer") or "team",
                         project=snapshot.get("project") or "", provider=provider, keep_suffix=True)


def _drop_document(core, source: str) -> dict[str, Any]:
    from linkeemem.core import docs

    result = docs.delete_document(core, source, {})
    return {"source": source, "deleted": result.get("deleted", 0)}


def kb_document(workspace: str, source: str) -> dict[str, Any]:
    """一份文档的切块明细，供管理端查看和编辑。"""
    name = str(source or "").strip()
    if not name:
        raise ValueError("请提供文档来源名 source")
    core = _core(workspace)
    chunks: list[dict[str, Any]] = []
    with core._store.read() as db:
        if db is None:
            raise ValueError("文档不存在")
        rows = db.execute(
            """SELECT s.id, s.text, s.created_at, s.locator, src.person, src.layer, src.project
               FROM segments s JOIN sources src ON src.id=s.source_id
               WHERE s.kind='doc' AND s.status='active'
                 AND coalesce(json_extract(s.meta,'$.data.source'), json_extract(s.meta,'$.data.title'), '')=?
               ORDER BY coalesce(json_extract(s.locator,'$.chunk'), 0)""", (name,)).fetchall()
        for row in rows:
            try:
                locator = json.loads(row["locator"] or "{}")
            except ValueError:
                locator = {}
            chunks.append({"id": row["id"], "ordinal": locator.get("chunk", len(chunks)),
                           "text": row["text"], "createdAt": row["created_at"]})
    if not chunks:
        raise ValueError("文档不存在")
    first = rows[0]
    return {"workspace": workspace, "source": name, "chunks": chunks,
            "text": "\n\n".join(chunk["text"] for chunk in chunks),
            "layer": first["layer"], "person": first["person"], "project": first["project"],
            "updatedAt": first["created_at"]}


def kb_upload(workspace: str, filename: str, raw: bytes, *, layer: str = "team", project: str = "",
              operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    core = _core(workspace)
    if layer not in ("team", "member"):
        raise ValueError("layer 只支持 team 或 member")
    source = Path(str(filename or "")).name
    before = _doc_snapshot(workspace, source) if source else None
    with segment_provider() as provider:
        result = docs.add_upload(core, filename, raw, person="admin", layer=layer, project=project,
                                 provider=provider)
    audit_id = record_audit(workspace, "kb_upload", str(result.get("source") or filename),
                            json.dumps({"chunks": result.get("chunks_added")}, ensure_ascii=False), operator,
                            snapshot={"before": before, "layer": layer, "project": project})
    return {"workspace": workspace, "auditId": audit_id, **result}


def kb_update(workspace: str, source: str, text: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    content = (text or "").strip() if isinstance(text, str) else ""
    if not content:
        raise ValueError("文档正文不能为空")
    detail = kb_document(workspace, source)
    before = {"source": detail["source"], "text": detail["text"], "layer": detail["layer"],
              "person": detail["person"], "project": detail["project"]}
    core = _core(workspace)
    with segment_provider() as provider:
        docs.delete_document(core, detail["source"], {})
        result = docs.add_text(core, content, detail["source"], person=detail["person"] or "admin",
                               layer=detail["layer"] or "team", project=detail["project"] or "",
                               provider=provider, keep_suffix=True)
    audit_id = record_audit(workspace, "kb_update", detail["source"],
                            json.dumps({"chunks": result.get("chunks_added")}, ensure_ascii=False), operator,
                            snapshot={"before": before})
    return {"workspace": workspace, "auditId": audit_id, **result}


def kb_delete(workspace: str, source: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    name = str(source or "").strip()
    if not name:
        raise ValueError("请提供文档来源名 source")
    before = _doc_snapshot(workspace, name)
    core = _core(workspace)
    result = docs.delete_document(core, name, {})
    if not result.get("deleted"):
        raise ValueError("文档不存在")
    audit_id = record_audit(workspace, "kb_delete", name, json.dumps({"chunks": result.get("deleted")}),
                            operator, snapshot={"before": before})
    return {"workspace": workspace, "auditId": audit_id, **result}


def kb_versions(workspace: str, source: str) -> dict[str, Any]:
    """一份文档的变更历史（上传、更新、删除、撤销），带每个版本的字数摘要。"""
    name = str(source or "").strip()
    if not name:
        raise ValueError("请提供文档来源名 source")
    path = _audit_path(workspace)
    if not path.is_file():
        return {"workspace": workspace, "source": name, "versions": []}
    with closing(_connect(workspace)) as db:
        rows = db.execute(
            """SELECT id, at, operator, action, detail, snapshot, undone, undo_of FROM audit
               WHERE target=? AND action IN ('kb_upload','kb_update','kb_delete','undo_kb_upload',
                      'undo_kb_update','undo_kb_delete')
               ORDER BY id DESC LIMIT 100""", (name,)).fetchall()
    versions = []
    for row in rows:
        try:
            snapshot = json.loads(row["snapshot"] or "null")
        except ValueError:
            snapshot = None
        before = (snapshot or {}).get("before") if isinstance(snapshot, dict) else None
        versions.append({
            "id": row["id"], "at": row["at"], "operator": row["operator"], "action": row["action"],
            "undone": bool(row["undone"]), "undoOf": row["undo_of"],
            "chars": len(before.get("text") or "") if isinstance(before, dict) else None,
            "preview": (before.get("text") or "")[:80] if isinstance(before, dict) else "",
            "undoable": row["action"] in {"kb_upload", "kb_update", "kb_delete"}
                        and not row["undone"] and row["undo_of"] is None,
        })
    return {"workspace": workspace, "source": name, "versions": versions}


def _table_rows(core, table: str) -> list[dict[str, Any]] | None:
    from linkeemem.core import docs

    try:
        page = docs.list_rows(core, table, limit=SNAPSHOT_LIMIT, offset=0)
    except ValueError:
        return None
    if page.get("truncated"):
        return None
    return [{key: value for key, value in row.items() if key != "_rowid"} for row in page["rows"]]


def _all_tables_snapshot(core) -> dict[str, list[dict[str, Any]]] | None:
    from linkeemem.core import docs

    snapshot: dict[str, list[dict[str, Any]]] = {}
    total = 0
    for name in docs.list_tables(core).get("tables", []):
        rows = _table_rows(core, name)
        if rows is None:
            return None
        total += len(rows)
        if total > SNAPSHOT_LIMIT:
            return None
        snapshot[name] = rows
    return snapshot


def _restore_tables(core, tables: dict[str, list[dict[str, Any]]], provider: Any) -> dict[str, int]:
    from linkeemem.core import docs

    restored = 0
    existing = set(docs.list_tables(core).get("tables", []))
    for name, rows in tables.items():
        if name in existing:
            docs.drop_table(core, name)
        if rows:
            docs.import_records(core, name, rows, person="admin", layer="team", project="",
                                provider=provider, if_exists="append")
            restored += len(rows)
    return {"tables": len(tables), "rows": restored}


def db_upload(workspace: str, filename: str, raw: bytes, *, table: str = "", if_exists: str = "append",
              layer: str = "team", project: str = "", operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.memory_port import _import_table_upload
    from linkeemem.segment_embedding import segment_provider

    core = _core(workspace)
    before = _all_tables_snapshot(core)
    arguments = {"filename": filename, "contentBase64": base64.b64encode(raw).decode("ascii"),
                 "table": table, "if_exists": if_exists}
    with segment_provider() as provider:
        result = _import_table_upload(core, arguments, docs, person="admin", layer=layer, project=project,
                                      provider=provider)
    audit_id = record_audit(
        workspace, "db_upload", str(result.get("filename") or filename),
        json.dumps({"imported": result.get("imported"), "tables": [t["table"] for t in result.get("tables", [])]},
                   ensure_ascii=False), operator,
        snapshot={"before": before} if before is not None else None)
    return {"workspace": workspace, "auditId": audit_id, **result}


def db_rows(workspace: str, table: str, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    return {"workspace": workspace, **docs.list_rows(core, table, limit=limit, offset=offset)}


def _row_values(core, table: str, rowid: int) -> dict[str, Any] | None:
    from linkeemem.core import docs

    name = docs.check_table(table)
    with core._store.read() as db:
        if db is None:
            return None
        columns = docs._table_columns(db, name)
        row = db.execute(
            f"SELECT {', '.join(docs._quote(c) for c in columns)} FROM {docs._quote(name)} WHERE _rowid=?",
            (rowid,)).fetchone()
    if row is None:
        return None
    return {column: row[i] for i, column in enumerate(columns)}


def _max_rowid(core, table: str) -> int:
    from linkeemem.core import docs

    name = docs.check_table(table)
    with core._store.read() as db:
        if db is None:
            return 0
        docs._table_columns(db, name)
        row = db.execute(f"SELECT coalesce(max(_rowid), 0) FROM {docs._quote(name)}").fetchone()
    return int(row[0] or 0)


def _rowids_after(core, table: str, mark: int) -> list[int]:
    from linkeemem.core import docs

    with core._store.read() as db:
        rows = db.execute(f"SELECT _rowid FROM {docs._quote(docs.check_table(table))} WHERE _rowid>?", (mark,)).fetchall()
    return [int(r[0]) for r in rows]


def db_row_action(workspace: str, table: str, action: str, *, rowid: int | None = None,
                  values: dict[str, Any] | None = None, records: list[dict[str, Any]] | None = None,
                  operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    core = _core(workspace)
    snapshot: dict[str, Any] | None = None
    before_mark = 0
    before_row: dict[str, Any] | None = None
    if action == "insert":
        docs.check_table(table)
        before_mark = _max_rowid(core, table)
    elif action in ("update", "delete") and rowid is not None and isinstance(table, str) and table:
        before_row = _row_values(core, table, rowid)
    with segment_provider() as provider:
        if action == "insert":
            if not isinstance(records, list) or not records:
                raise ValueError("请提供要新增的行")
            result = docs.import_records(core, table, records, person="admin", layer="team", project="",
                                         provider=provider, if_exists="append")
            snapshot = {"table": result.get("table") or table, "rowids": _rowids_after(core, result.get("table") or table, before_mark)}
        elif action == "update":
            if rowid is None or not isinstance(values, dict):
                raise ValueError("请提供 rowid 和要修改的列值")
            result = docs.update_row(core, table, rowid, values, provider=provider)
            snapshot = {"table": table, "rowid": rowid, "values": before_row} if before_row is not None else None
        elif action == "delete":
            if rowid is None:
                raise ValueError("请提供 rowid")
            result = docs.delete_row(core, table, rowid)
            snapshot = {"table": table, "values": before_row} if before_row is not None else None
        else:
            raise ValueError("action 只支持 insert、update 或 delete")
    audit_id = record_audit(
        workspace, f"db_row_{action}", table,
        json.dumps({"rowid": rowid, "columns": list((values or {}).keys())}, ensure_ascii=False), operator,
        snapshot=snapshot)
    return {"workspace": workspace, "auditId": audit_id, "action": action, **result}


def db_table_delete(workspace: str, table: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    rows = _table_rows(core, table)
    result = docs.drop_table(core, table)
    audit_id = record_audit(workspace, "db_table_delete", table, "", operator,
                            snapshot={"table": table, "rows": rows} if rows is not None else None)
    return {"workspace": workspace, "auditId": audit_id, **result}


def _triple_of(core, memory_id: str) -> dict[str, Any] | None:
    found = core.get(memory_id)
    if found is None or not isinstance(found.metadata, dict) or "relation" not in found.metadata:
        return None
    return {"subject": str(found.subject or ""), "relation": str(found.metadata.get("relation") or ""),
            "object": str(found.metadata.get("object") or "")}


def _entity_triples(core, entity: str) -> list[dict[str, Any]]:
    triples = []
    with core._store.read() as db:
        if db is None:
            return triples
        rows = db.execute(
            """SELECT id, subject, metadata FROM memories WHERE status='active'
               AND json_extract(metadata,'$.relation') IS NOT NULL
               AND (subject=? OR json_extract(metadata,'$.object')=?)""", (entity, entity)).fetchall()
    for row in rows:
        meta = json.loads(row["metadata"] or "{}")
        triples.append({"subject": str(row["subject"] or ""), "relation": str(meta.get("relation") or ""),
                        "object": str(meta.get("object") or "")})
    return triples


def graph_upsert(workspace: str, triples: Any, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    core = _core(workspace)
    with segment_provider() as provider:
        result = docs.upsert_triples(core, triples, person="admin", layer="team", project="",
                                     provider=provider)
    audit_id = record_audit(workspace, "graph_upsert", "triples",
                            json.dumps({"upserted": result.get("upserted")}), operator,
                            snapshot={"ids": result.get("ids") or []})
    return {"workspace": workspace, "auditId": audit_id, **result}


def graph_delete(workspace: str, memory_id: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    triple = _triple_of(core, memory_id)
    result = docs.delete_triple(core, memory_id)
    audit_id = record_audit(workspace, "graph_delete", memory_id, "", operator,
                            snapshot={"triples": [triple]} if triple else None)
    return {"workspace": workspace, "auditId": audit_id, **result}


def graph_entity_delete(workspace: str, entity: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    triples = _entity_triples(core, entity)
    result = docs.delete_entity(core, entity)
    audit_id = record_audit(workspace, "graph_entity_delete", entity,
                            json.dumps({"deleted": result.get("deleted")}), operator,
                            snapshot={"triples": triples})
    return {"workspace": workspace, "auditId": audit_id, **result}


def graph_entity_merge(workspace: str, source: str, target: str, *, operator: str = "") -> dict[str, Any]:
    """把一个实体并入另一个：和它相连的关系改到目标实体上，旧关系归档。"""
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    source, target = str(source or "").strip(), str(target or "").strip()
    if not source or not target:
        raise ValueError("请提供要合并的两个实体名")
    if source == target:
        raise ValueError("不能把实体合并到自己")
    core = _core(workspace)
    triples = _entity_triples(core, source)
    if not triples:
        raise ValueError(f"实体 {source} 没有可合并的关系")
    moved = []
    replaced = []
    for triple in triples:
        subject = target if triple["subject"] == source else triple["subject"]
        obj = target if triple["object"] == source else triple["object"]
        if subject == obj:
            continue
        moved.append({"subject": subject, "relation": triple["relation"], "object": obj})
        replaced.append(triple)
    with segment_provider() as provider:
        result = docs.upsert_triples(core, moved, person="admin", layer="team", project="", provider=provider) if moved else {"upserted": 0, "ids": []}
        with core._store.read() as db:
            rows = db.execute(
                """SELECT id FROM memories WHERE status='active'
                   AND json_extract(metadata,'$.relation') IS NOT NULL
                   AND (subject=? OR json_extract(metadata,'$.object')=?)""", (source, source)).fetchall() if db else []
        for row in rows:
            core.archive_memory(row[0], "admin_edit")
    audit_id = record_audit(workspace, "graph_merge", f"{source}→{target}",
                            json.dumps({"moved": len(moved), "archived": len(replaced)}, ensure_ascii=False),
                            operator, snapshot={"triples": replaced, "ids": result.get("ids") or []})
    return {"workspace": workspace, "auditId": audit_id, "from": source, "to": target,
            "moved": len(moved), "archived": len(replaced)}


def recycle_bin(workspace: str) -> dict[str, Any]:
    """最近删除的文档和整张表：可以按审计编号恢复。"""
    path = _audit_path(workspace)
    if not path.is_file():
        return {"workspace": workspace, "items": []}
    with closing(_connect(workspace)) as db:
        rows = db.execute(
            """SELECT id, at, operator, action, target, snapshot FROM audit
               WHERE action IN ('kb_delete','db_table_delete') AND coalesce(undone, 0)=0
                 AND undo_of IS NULL AND snapshot IS NOT NULL
               ORDER BY id DESC LIMIT 100""").fetchall()
    items = []
    for row in rows:
        try:
            snapshot = json.loads(row["snapshot"] or "null") or {}
        except ValueError:
            continue
        if row["action"] == "kb_delete":
            before = snapshot.get("before") or {}
            items.append({"id": row["id"], "at": row["at"], "operator": row["operator"], "kind": "kb",
                          "name": row["target"], "chars": len(before.get("text") or "")})
        else:
            items.append({"id": row["id"], "at": row["at"], "operator": row["operator"], "kind": "db",
                          "name": row["target"], "rows": len(snapshot.get("rows") or [])})
    return {"workspace": workspace, "items": items}


def undo_audit(workspace: str, audit_id: Any, *, operator: str = "") -> dict[str, Any]:
    """撤销一条资料写操作（或恢复被删的资料）。每条审计只能撤销一次，撤销本身也留审计。"""
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    try:
        number = int(audit_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("请提供审计编号 auditId") from exc
    path = _audit_path(workspace)
    if not path.is_file():
        raise ValueError("没有这条审计记录")
    with closing(_connect(workspace)) as db:
        row = db.execute("SELECT * FROM audit WHERE id=?", (number,)).fetchone()
    if row is None:
        raise ValueError("没有这条审计记录")
    if row["undo_of"] is not None:
        raise ValueError("撤销记录本身不能再撤销")
    if row["undone"]:
        raise ValueError("这条记录已经撤销过")
    if row["action"] not in UNDOABLE:
        raise ValueError("这类操作不支持撤销")
    try:
        snapshot = json.loads(row["snapshot"] or "null") if row["snapshot"] else None
    except ValueError:
        snapshot = None
    if snapshot is None:
        raise ValueError("这条记录没有保存写入前的快照，无法撤销")
    core = _core(workspace)
    action, target = row["action"], row["target"]
    result: dict[str, Any] = {}
    with segment_provider() as provider:
        if action in ("kb_upload", "kb_update", "kb_delete"):
            before = snapshot.get("before")
            if before and before.get("text"):
                result = _write_document(core, before, provider)
            else:
                result = _drop_document(core, target)
        elif action == "db_upload":
            before = snapshot.get("before")
            if before is None:
                raise ValueError("上传前的数据表快照不完整，无法撤销")
            # 上传时新建的表一并移除，已有的表恢复成上传前的样子。
            for name in set(docs.list_tables(core).get("tables", [])) - set(before):
                docs.drop_table(core, name)
            result = _restore_tables(core, before, provider)
        elif action == "db_row_insert":
            table = str(snapshot.get("table") or target)
            removed = 0
            for rowid in snapshot.get("rowids") or []:
                try:
                    docs.delete_row(core, table, int(rowid))
                    removed += 1
                except ValueError:
                    continue
            result = {"table": table, "deleted": removed}
        elif action == "db_row_update":
            docs.update_row(core, str(snapshot.get("table") or target), int(snapshot["rowid"]), snapshot["values"],
                            provider=provider)
            result = {"rowid": snapshot["rowid"]}
        elif action == "db_row_delete":
            table = str(snapshot.get("table") or target)
            values = snapshot.get("values")
            if not values:
                raise ValueError("这一行没有保存快照，无法恢复")
            docs.import_records(core, table, [values], person="admin", layer="team", project="",
                                provider=provider, if_exists="append")
            result = {"table": table, "restored": 1}
        elif action == "db_table_delete":
            table = str(snapshot.get("table") or target)
            rows = snapshot.get("rows")
            if rows is None:
                raise ValueError("这张表太大，没有保存完整快照，无法恢复")
            existing = set(docs.list_tables(core).get("tables", []))
            if table in existing:
                docs.drop_table(core, table)
            if rows:
                docs.import_records(core, table, rows, person="admin", layer="team", project="",
                                    provider=provider, if_exists="append")
            result = {"table": table, "restored": len(rows)}
        elif action == "graph_upsert":
            removed = 0
            for memory_id in snapshot.get("ids") or []:
                try:
                    docs.delete_triple(core, memory_id)
                    removed += 1
                except ValueError:
                    continue
            result = {"deleted": removed}
        elif action in ("graph_delete", "graph_entity_delete"):
            triples = snapshot.get("triples") or []
            result = docs.upsert_triples(core, triples, person="admin", layer="team", project="",
                                         provider=provider) if triples else {"upserted": 0, "ids": []}
        elif action == "graph_merge":
            for memory_id in snapshot.get("ids") or []:
                try:
                    docs.delete_triple(core, memory_id)
                except ValueError:
                    continue
            triples = snapshot.get("triples") or []
            result = docs.upsert_triples(core, triples, person="admin", layer="team", project="",
                                         provider=provider) if triples else {"upserted": 0, "ids": []}
    with closing(_connect(workspace)) as db, db:
        db.execute("UPDATE audit SET undone=1 WHERE id=?", (number,))
    undo_id = record_audit(workspace, f"undo_{action}", target,
                           json.dumps({"undoOf": number}, ensure_ascii=False), operator, undo_of=number)
    return {"workspace": workspace, "undone": number, "action": action, "undoId": undo_id, "result": result}


# ---- 待审资料（materials.review=true 时非管理员的导入先进入队列）----


def enqueue_pending(workspace: str, kind: str, arguments: dict[str, Any], *, person: str) -> dict[str, Any]:
    """把一次非管理员的资料上传放进待审队列，返回给调用方的说明。"""
    if kind not in ("kb", "db"):
        raise ValueError("kind 只支持 kb 或 db")
    filename = Path(str(arguments.get("filename") or "")).name
    payload = json.dumps(arguments, ensure_ascii=False)
    try:
        with closing(_connect(workspace)) as db, db:
            cursor = db.execute(
                """INSERT INTO pending_materials(at, person, workspace, kind, filename, payload, status)
                   VALUES (?,?,?,?,?,?,'pending')""",
                (_now(), person[:80], workspace, kind, filename[:300], payload))
            number = int(cursor.lastrowid)
    except sqlite3.Error as exc:
        raise ValueError("待审队列写入失败：" + str(exc)) from exc
    return {"pending": True, "id": number, "status": "pending", "filename": filename,
            "note": "本库开启了资料审核（materials.review），这次上传已进入待审队列，管理员通过后才能检索"}


def list_pending(workspace: str, state: str = "pending") -> dict[str, Any]:
    if state not in ("pending", "approved", "rejected", "all"):
        raise ValueError("state 只能是 pending、approved、rejected 或 all")
    path = _audit_path(workspace)
    if not path.is_file():
        return {"workspace": workspace, "items": []}
    with closing(_connect(workspace)) as db:
        if state == "all":
            rows = db.execute("""SELECT id, at, person, kind, filename, status, reviewer, reviewed_at, result, reason
                                 FROM pending_materials ORDER BY id DESC LIMIT 200""").fetchall()
        else:
            rows = db.execute("""SELECT id, at, person, kind, filename, status, reviewer, reviewed_at, result, reason
                                 FROM pending_materials WHERE status=? ORDER BY id DESC LIMIT 200""",
                              (state,)).fetchall()
    items = [{"id": r["id"], "at": r["at"], "person": r["person"], "kind": r["kind"], "filename": r["filename"],
              "status": r["status"], "reviewer": r["reviewer"], "reviewedAt": r["reviewed_at"],
              "result": r["result"], "reason": r["reason"]} for r in rows]
    return {"workspace": workspace, "items": items}


def _pending_row(workspace: str, pending_id: Any) -> sqlite3.Row:
    try:
        number = int(pending_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("请提供待审编号 id") from exc
    path = _audit_path(workspace)
    if not path.is_file():
        raise ValueError("没有这条待审资料")
    with closing(_connect(workspace)) as db:
        row = db.execute("SELECT * FROM pending_materials WHERE id=?", (number,)).fetchone()
    if row is None:
        raise ValueError("没有这条待审资料")
    if row["status"] != "pending":
        raise ValueError("这条待审资料已经处理过")
    return row


def approve_pending(workspace: str, pending_id: Any, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.uploads import decode_upload

    row = _pending_row(workspace, pending_id)
    arguments = json.loads(row["payload"] or "{}")
    raw = decode_upload(arguments)
    visibility = str(arguments.get("visibility") or "team")
    layer = "member" if visibility == "private" else "team"
    project = str(arguments.get("project") or "")
    if row["kind"] == "kb":
        result = kb_upload(workspace, row["filename"], raw, layer=layer, project=project,
                           operator=operator or "admin")
    else:
        result = db_upload(workspace, row["filename"], raw, table=str(arguments.get("table") or ""),
                           if_exists=str(arguments.get("if_exists") or "append"), layer=layer, project=project,
                           operator=operator or "admin")
    summary = {"kind": row["kind"], "filename": row["filename"], "person": row["person"],
               "imported": result.get("imported"), "source": result.get("source"),
               "tables": [item["table"] for item in result.get("tables", [])] if row["kind"] == "db" else None}
    with closing(_connect(workspace)) as db, db:
        db.execute("UPDATE pending_materials SET status='approved', reviewer=?, reviewed_at=?, result=? WHERE id=?",
                   (operator[:80], _now(), json.dumps(summary, ensure_ascii=False), row["id"]))
    record_audit(workspace, "kb_upload" if row["kind"] == "kb" else "db_upload", row["filename"],
                 json.dumps({"approvedPending": row["id"], "person": row["person"]}, ensure_ascii=False), operator)
    return {"workspace": workspace, "id": row["id"], "status": "approved", "result": result}


def reject_pending(workspace: str, pending_id: Any, *, operator: str = "", reason: str = "") -> dict[str, Any]:
    row = _pending_row(workspace, pending_id)
    with closing(_connect(workspace)) as db, db:
        db.execute("UPDATE pending_materials SET status='rejected', reviewer=?, reviewed_at=?, reason=? WHERE id=?",
                   (operator[:80], _now(), str(reason or "")[:500], row["id"]))
    record_audit(workspace, "kb_reject_pending" if row["kind"] == "kb" else "db_reject_pending",
                 row["filename"], json.dumps({"pending": row["id"], "reason": str(reason or "")[:200]}, ensure_ascii=False),
                 operator)
    return {"workspace": workspace, "id": row["id"], "status": "rejected"}
