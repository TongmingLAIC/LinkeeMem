"""管理端资料写入：文档、表格、图谱的上传、编辑和删除，以及操作审计。

只操作核心引擎的库（core.db）；旧引擎库返回说明。写入后同步检索片段和索引，
审计记录存在库目录下的 admin_audit.db，不进入记忆库本身。
"""
from __future__ import annotations

import base64
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from linkeemem import admin_core
from linkeemem.paths import product_root


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _audit_path(workspace: str):
    return admin_core.library_root() / "storage" / workspace / "admin_audit.db"


def record_audit(workspace: str, action: str, target: str = "", detail: str = "", operator: str = "") -> None:
    """记一条管理端资料变更。审计失败不阻断已经完成的写入。"""
    try:
        path = _audit_path(workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, operator TEXT, workspace TEXT,
                action TEXT, target TEXT, detail TEXT)""")
            db.execute("INSERT INTO audit(at, operator, workspace, action, target, detail) VALUES (?,?,?,?,?,?)",
                       (_now(), operator[:80], workspace, action[:80], target[:300], detail[:1000]))
    except sqlite3.Error:
        pass


def list_audit(workspace: str, limit: int = 100) -> dict[str, Any]:
    path = _audit_path(workspace)
    if not path.is_file():
        return {"workspace": workspace, "items": []}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        try:
            rows = db.execute(
                "SELECT id, at, operator, action, target, detail FROM audit ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        except sqlite3.Error:
            rows = []
    items = [{"id": r[0], "at": r[1], "operator": r[2], "action": r[3], "target": r[4], "detail": r[5]}
             for r in rows]
    return {"workspace": workspace, "items": items}


def _require_core(workspace: str) -> None:
    if not admin_core.is_core(workspace):
        raise ValueError("管理端资料编辑只支持核心引擎的库（core.db）")


def _core(workspace: str):
    _require_core(workspace)
    return admin_core._core(workspace)


def kb_document(workspace: str, source: str) -> dict[str, Any]:
    """一份文档的切块明细，供管理端查看和编辑。"""
    from linkeemem import admin_core as core_views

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
    with segment_provider() as provider:
        result = docs.add_upload(core, filename, raw, person="admin", layer=layer, project=project,
                                 provider=provider)
    record_audit(workspace, "kb_upload", str(result.get("source") or filename),
                 json.dumps({"chunks": result.get("chunks_added")}, ensure_ascii=False), operator)
    return {"workspace": workspace, **result}


def kb_update(workspace: str, source: str, text: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    content = (text or "").strip() if isinstance(text, str) else ""
    if not content:
        raise ValueError("文档正文不能为空")
    detail = kb_document(workspace, source)
    core = _core(workspace)
    with segment_provider() as provider:
        docs.delete_document(core, detail["source"], {})
        result = docs.add_text(core, content, detail["source"], person=detail["person"] or "admin",
                               layer=detail["layer"] or "team", project=detail["project"] or "",
                               provider=provider, keep_suffix=True)
    record_audit(workspace, "kb_update", detail["source"],
                 json.dumps({"chunks": result.get("chunks_added")}, ensure_ascii=False), operator)
    return {"workspace": workspace, **result}


def kb_delete(workspace: str, source: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    name = str(source or "").strip()
    if not name:
        raise ValueError("请提供文档来源名 source")
    core = _core(workspace)
    result = docs.delete_document(core, name, {})
    if not result.get("deleted"):
        raise ValueError("文档不存在")
    record_audit(workspace, "kb_delete", name, json.dumps({"chunks": result.get("deleted")}), operator)
    return {"workspace": workspace, **result}


def db_upload(workspace: str, filename: str, raw: bytes, *, table: str = "", if_exists: str = "append",
              layer: str = "team", project: str = "", operator: str = "") -> dict[str, Any]:
    from linkeemem.memory_port import _import_table_upload
    from linkeemem.segment_embedding import segment_provider

    core = _core(workspace)
    arguments = {"filename": filename, "contentBase64": base64.b64encode(raw).decode("ascii"),
                 "table": table, "if_exists": if_exists}
    with segment_provider() as provider:
        result = _import_table_upload(core, arguments, __import__("linkeemem.core.docs", fromlist=["docs"]),
                                      person="admin", layer=layer, project=project, provider=provider)
    record_audit(workspace, "db_upload", str(result.get("filename") or filename),
                 json.dumps({"imported": result.get("imported"), "tables": [t["table"] for t in result.get("tables", [])]},
                            ensure_ascii=False), operator)
    return {"workspace": workspace, **result}


def db_rows(workspace: str, table: str, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    return {"workspace": workspace, **docs.list_rows(core, table, limit=limit, offset=offset)}


def db_row_action(workspace: str, table: str, action: str, *, rowid: int | None = None,
                  values: dict[str, Any] | None = None, records: list[dict[str, Any]] | None = None,
                  operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    core = _core(workspace)
    with segment_provider() as provider:
        if action == "insert":
            if not isinstance(records, list) or not records:
                raise ValueError("请提供要新增的行")
            result = docs.import_records(core, table, records, person="admin", layer="team", project="",
                                         provider=provider, if_exists="append")
        elif action == "update":
            if rowid is None or not isinstance(values, dict):
                raise ValueError("请提供 rowid 和要修改的列值")
            result = docs.update_row(core, table, rowid, values, provider=provider)
        elif action == "delete":
            if rowid is None:
                raise ValueError("请提供 rowid")
            result = docs.delete_row(core, table, rowid)
        else:
            raise ValueError("action 只支持 insert、update 或 delete")
    record_audit(workspace, f"db_row_{action}", table,
                 json.dumps({"rowid": rowid, "columns": list((values or {}).keys())}, ensure_ascii=False), operator)
    return {"workspace": workspace, "action": action, **result}


def db_table_delete(workspace: str, table: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    result = docs.drop_table(core, table)
    record_audit(workspace, "db_table_delete", table, "", operator)
    return {"workspace": workspace, **result}


def graph_upsert(workspace: str, triples: Any, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs
    from linkeemem.segment_embedding import segment_provider

    core = _core(workspace)
    with segment_provider() as provider:
        result = docs.upsert_triples(core, triples, person="admin", layer="team", project="",
                                     provider=provider)
    record_audit(workspace, "graph_upsert", "triples", json.dumps({"upserted": result.get("upserted")}), operator)
    return {"workspace": workspace, **result}


def graph_delete(workspace: str, memory_id: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    result = docs.delete_triple(core, memory_id)
    record_audit(workspace, "graph_delete", memory_id, "", operator)
    return {"workspace": workspace, **result}


def graph_entity_delete(workspace: str, entity: str, *, operator: str = "") -> dict[str, Any]:
    from linkeemem.core import docs

    core = _core(workspace)
    result = docs.delete_entity(core, entity)
    record_audit(workspace, "graph_entity_delete", entity, json.dumps({"deleted": result.get("deleted")}), operator)
    return {"workspace": workspace, **result}
