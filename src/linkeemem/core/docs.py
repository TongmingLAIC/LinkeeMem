"""资料接入：文档和表格落到核心。文档切块写片段，表格留在 SQLite 表里且每行同时是一条片段。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CHUNK = 512
OVERLAP = 64
MAX_CHUNKS = 500
_ROW_LIMIT = 500
_TABLE = re.compile(r"[^\W\d]\w{0,62}")
_RESERVED = frozenset({
    "schema_meta", "memories", "sources", "segments", "evidence", "events", "event_keys", "event_segments",
    "entities", "mentions", "memory_vec", "segment_vec", "segment_anchors", "memories_fts", "segments_fts",
    "tidy_proposals", "tidy_notices", "tidy_dismissed_pairs", "topic_confirmations", "departure_log",
    "withdrawn_sources", "jobs", "settings", "memory_revisions",
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def chunk_text(text: str, size: int = CHUNK, overlap: int = OVERLAP) -> list[str]:
    """按段落和句末标点切块；单段过长时按固定窗口带重叠切分。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    pieces: list[str] = []
    for paragraph in re.split(r"\n{2,}", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) <= size:
            pieces.append(paragraph)
            continue
        for line in re.split(r"(?<=[。！？.!?;；])\s*", paragraph):
            line = line.strip()
            while len(line) > size:
                pieces.append(line[:size])
                line = line[max(1, size - overlap):].strip()
            if line:
                pieces.append(line)
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + 1 + len(piece) > size:
            chunks.append(current)
            current = piece
        else:
            current = f"{current}\n{piece}".strip() if current else piece
    if current:
        chunks.append(current)
    return chunks[:MAX_CHUNKS]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _source_name(source: str, text: str, keep_suffix: bool = False) -> str:
    name = (source or "").strip()
    if not name:
        name = f"note-{_digest(text)[:12]}.md"
    if Path(name).name != name:
        raise ValueError("source 只能是文件名，不能是路径")
    if not keep_suffix and Path(name).suffix.lower() not in {".md", ".markdown", ".txt"}:
        name += ".md"
    return name


def _live_document(core, name: str, person: str, layer: str, project: str) -> list[tuple[str, str]]:
    """同一作者、同一层、同一项目里这份文档现有的有效片段：编号和每块的内容键。"""
    with core._store.read() as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT s.id, s.content_key FROM segments s JOIN sources src ON src.id=s.source_id
               WHERE s.kind='doc' AND s.status='active' AND s.archived_at=''
                 AND coalesce(json_extract(s.meta,'$.data.source'), json_extract(s.meta,'$.data.title'), '')=?
                 AND src.person=? AND src.layer=? AND src.project=?
               ORDER BY s.rowid""", (name, person, layer, project)).fetchall()
    return [(row["id"], row["content_key"]) for row in rows]


def _content_keys(rows: list[dict]) -> list[str] | None:
    """按写入时同一套规则（脱敏之后）算出每块的内容键；算不了就不做比对。"""
    from .ingest import parse_record
    try:
        return [parse_record(row, False, (), segment=True)[0]["content_key"] for row in rows]
    except (ValueError, TypeError):
        return None


def _plan(rows: list[dict], keys: list[str] | None,
          previous: list[tuple[str, str]]) -> tuple[list[dict], list[str], list[str]]:
    """同名文档重新导入时逐块比对，返回要写入的块、沿用的旧片段编号和要归档的旧片段编号。

    内容没变的块沿用旧片段，挂在它上面的证据和向量都还在；新版本里没有的块归档。
    同一块内容在文档里重复出现只留一份。比对不了（keys 为 None）时全部按新写入，旧片段不动。
    """
    if keys is None or not previous:
        return rows, [], []
    wanted = set(keys)
    kept: list[str] = []
    kept_keys: set[str] = set()
    stale: list[str] = []
    for sid, key in previous:
        if key in wanted and key not in kept_keys:
            kept.append(sid)
            kept_keys.add(key)
        else:
            stale.append(sid)
    fresh = []
    seen: set[str] = set()
    for row, key in zip(rows, keys, strict=True):
        if key not in kept_keys and key not in seen:
            fresh.append(row)
            seen.add(key)
    return fresh, kept, stale


def add_text(core, text: str, source: str = "", *, person: str, layer: str = "team", project: str = "",
             provider: Any = None, keep_suffix: bool = False) -> dict[str, Any]:
    """写入一份文档。同名文档（同一作者、层、项目）再写入就是替换：没变的块沿用，消失的块归档。"""
    content = (text or "").strip() if isinstance(text, str) else ""
    if not content:
        raise ValueError("请提供 text 文本")
    name = _source_name(source, content, keep_suffix)
    stamp = _now()
    rows = [{"type": "doc", "timestamp": stamp,
             "data": {"title": name, "source": name, "ordinal": i, "text": chunk}}
            for i, chunk in enumerate(chunk_text(content))]
    keys = _content_keys(rows)
    previous = _live_document(core, name, person, layer, project)
    fresh, kept, stale = _plan(rows, keys, previous)
    if not fresh and not stale:
        # 同一份内容原样再导入：不重复写入。
        return {"source": name, "chunks_added": 0, "persisted": True, "ids": kept,
                "note": "内容与已导入的相同，没有重复写入"}
    # 先写新块再归档旧块：中途失败时文档只多不少，重新导入一次就能补齐。
    if fresh:
        result = core.ingest(fresh, person=person, layer=layer, project=project, retention={}, provider=provider)
    else:
        result = {"written": 0, "ids": []}
    settled = ""
    if stale:
        # 与按来源撤回走同一条路：归档消失的块，再结算证据全部撤回的记忆。
        from .lifecycle import archive_segment, settle_withdrawals
        with core.write() as db:
            now = time.time()
            for sid in stale:
                archive_segment(db, sid, "source_withdrawn", now)
            archived, reviews = settle_withdrawals(db, now)
        if archived or reviews:
            settled = f"；证据随之全部撤回的记忆归档 {archived} 条、转待复核 {reviews} 条"
    note = ""
    if previous:
        note = (f"重新导入替换了旧版本：沿用未变的 {len(kept)} 块，归档 {len(stale)} 块，"
                f"新写入 {result['written']} 块{settled}")
    return {"source": name, "chunks_added": result["written"], "persisted": True,
            "ids": [*kept, *result["ids"]], "note": note}


def extract_text(filename: str, raw: bytes) -> str:
    """按文件后缀把上传的字节解析成文本。支持文本、Markdown、PDF、Word 和 Excel。"""
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix in {".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".log"}:
        return raw.decode("utf-8-sig", errors="replace")
    if suffix == ".pdf":
        import io

        from pypdf import PdfReader
        return "\n\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(raw)).pages)
    if suffix == ".docx":
        import io

        from docx import Document
        return "\n\n".join(paragraph.text for paragraph in Document(io.BytesIO(raw)).paragraphs)
    if suffix in {".xlsx", ".xlsm"}:
        import io

        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        parts = []
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                cells = [str(cell) for cell in row if cell is not None]
                if cells:
                    parts.append(" | ".join(cells))
        return "\n".join(parts)
    raise ValueError("不支持的文件类型，请使用文本、Markdown、PDF、Word 或 Excel 文件")


def add_upload(core, filename: str, raw: bytes, *, person: str, layer: str = "team", project: str = "",
               provider: Any = None) -> dict[str, Any]:
    """导入一份上传的文件内容。来源名用上传时的文件名，后续按文件名更新或删除。"""
    name = Path(str(filename or "")).name.strip()
    if not name:
        raise ValueError("请提供文件名")
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise ValueError("文件内容为空")
    text = extract_text(name, bytes(raw))
    if not text.strip():
        raise ValueError("文件没有可导入的文字")
    return add_text(core, text, name, person=person, layer=layer, project=project, provider=provider,
                    keep_suffix=True)


def add_file(core, path: str, *, person: str, layer: str = "team", project: str = "",
             provider: Any = None, allowed_roots: list[Path] | None = None) -> dict[str, Any]:
    """导入一个本地文件。路径必须在允许的目录内：默认是数据目录，本机使用时还有工作目录和临时目录。"""
    from linkeemem.paths import allowed_path_roots, resolve_allowed_path
    # 先查范围再看文件在不在，范围之外的路径不去探测。
    roots = allowed_path_roots(core._store.path.parent) if allowed_roots is None else allowed_roots
    file = resolve_allowed_path(str(path or ""), roots)
    if not file.is_file():
        raise ValueError("找不到要导入的文件，请确认路径")
    text = extract_text(file.name, file.read_bytes())
    if not text.strip():
        raise ValueError("文件没有可导入的文字")
    # 来源名用原文件名，kb_delete_file 按文件名删除时找得到。
    return add_text(core, text, file.name, person=person, layer=layer, project=project, provider=provider,
                    keep_suffix=True)


def search(core, query: str, filters: dict, *, top_k: int = 5, provider: Any = None) -> dict[str, Any]:
    scope = dict(filters)
    scope["source_type"] = ["doc"]
    scope["include"] = ["segments"]
    page = core.recall(query, scope, 50000, top_k=top_k, provider=provider)
    results = []
    for hit in page["segments"]:
        try:
            locator = json.loads(hit.get("locator") or "{}")
        except ValueError:
            locator = {}
        source = locator.get("source") or locator.get("title") or ""
        results.append({
            "id": hit["id"], "text": hit["content"], "source": source,
            "chunk": locator.get("chunk"), "score": hit.get("score", 0.0),
            "metadata": {"source": source, "sourceType": hit.get("sourceType") or "doc",
                         "person": hit.get("person") or "", "layer": hit.get("layer") or "",
                         "project": hit.get("project") or ""},
        })
    return {"query": query, "top_k": top_k, "results": results, "count": len(results),
            "total_count": None, "truncated": page.get("hasMore", False), "next_cursor": None}


def list_documents(core, filters: dict) -> dict[str, Any]:
    from .visibility import where
    condition, bind = where({**filters, "kinds": ["doc"]}, segment=True)
    with core._store.read() as db:
        if db is None:
            return {"count": 0, "items": []}
        rows = db.execute(
            f"""SELECT coalesce(json_extract(s.meta,'$.data.source'), json_extract(s.meta,'$.data.title'), '') AS source,
                       count(*) AS chunks, max(s.created_at) AS updated_at
                FROM segments s JOIN sources src ON src.id=s.source_id
                WHERE {condition} AND s.kind='doc'
                GROUP BY source ORDER BY source""", bind).fetchall()
    items = [{"source": row["source"], "chunks": row["chunks"], "updated_at": row["updated_at"]} for row in rows]
    return {"count": len(items), "chunks": sum(item["chunks"] for item in items), "items": items}


def count_documents(core, filters: dict) -> dict[str, Any]:
    from .visibility import where
    condition, bind = where({**filters, "kinds": ["doc"]}, segment=True)
    with core._store.read() as db:
        if db is None:
            return {"chunks": 0}
        total = db.execute(
            f"SELECT count(*) FROM segments s JOIN sources src ON src.id=s.source_id "
            f"WHERE {condition} AND s.kind='doc'", bind).fetchone()[0]
    return {"chunks": total}


def delete_document(core, source: str, filters: dict) -> dict[str, Any]:
    from .lifecycle import archive_segment, settle_withdrawals
    from .visibility import where
    condition, bind = where({**filters, "kinds": ["doc"]}, segment=True)
    with core.write() as db:
        ids = [r[0] for r in db.execute(
            f"""SELECT s.id FROM segments s JOIN sources src ON src.id=s.source_id
                WHERE {condition} AND s.kind='doc'
                  AND coalesce(json_extract(s.meta,'$.data.source'), json_extract(s.meta,'$.data.title'), '')=?""",
            [*bind, source])]
        now = time.time()
        for sid in ids:
            archive_segment(db, sid, "source_withdrawn", now)
        settle_withdrawals(db, now)
    return {"deleted": len(ids), "source": source}


def check_table(name: str) -> str:
    if not isinstance(name, str) or not _TABLE.fullmatch(name):
        raise ValueError("表名只能由字母、数字、下划线和汉字组成，且不能以数字开头")
    if name.lower().startswith("sqlite_") or name.lower() in _RESERVED:
        raise ValueError("这个表名留给系统使用，请换一个表名")
    return name


def _cell(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _column(key: str, used: set[str]) -> str:
    """保留原始列名（引号内可用中文），不能安全作列名时替换成 ASCII 名称。"""
    raw = str(key).strip()
    if raw and len(raw) <= 64 and not re.search(r'["\x00-\x1f]', raw):
        name = raw
    else:
        name = re.sub(r"[^A-Za-z0-9_]", "_", raw).strip("_") or "col"
        if name[0].isdigit():
            name = "c_" + name
    if name.lower() in used or name.lower() == "_rowid":
        base, n = name, 1
        while f"{base}_{n}".lower() in used:
            n += 1
        name = f"{base}_{n}"
    used.add(name.lower())
    return name


def import_records(core, table: str, records: Any, *, person: str, layer: str = "team", project: str = "",
                   provider: Any = None, if_exists: str = "append") -> dict[str, Any]:
    table = check_table(table)
    if not isinstance(records, list) or not records or any(not isinstance(r, dict) for r in records):
        raise ValueError("records 需要非空的 JSON 对象数组")
    if len(records) > 500:
        raise ValueError("单次最多导入 500 行，请分批导入")
    if if_exists not in ("append", "replace", "fail"):
        raise ValueError("if_exists 只支持 append、replace 或 fail")
    keys: list[str] = []
    for record in records:
        for key in record:
            if key not in keys:
                keys.append(str(key))
    used: set[str] = set()
    columns = {key: _column(key, used) for key in keys}
    with core.write() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if exists and if_exists == "fail":
            raise ValueError("表已存在，请换一个表名或使用 append/replace")
        if exists and if_exists == "replace":
            db.execute(f'DROP TABLE "{table}"')
            exists = None
        if not exists:
            defs = ", ".join(f'"{col}" TEXT' for col in columns.values())
            db.execute(f'CREATE TABLE "{table}" (_rowid INTEGER PRIMARY KEY AUTOINCREMENT, {defs})')
        else:
            have = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            for col in columns.values():
                if col not in have:
                    db.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" TEXT')
        col_sql = ", ".join(f'"{col}"' for col in columns.values())
        marks = ", ".join("?" for _ in columns)
        rows = []
        for record in records:
            row = [_cell(record.get(key)) for key in keys]
            cursor = db.execute(f'INSERT INTO "{table}" ({col_sql}) VALUES ({marks})', row)
            rows.append((cursor.lastrowid, row))
    stamp = _now()
    segments = []
    for rowid, row in rows:
        text = "; ".join(f"{key}={'' if value is None else value}" for key, value in zip(keys, row))
        segments.append({"type": "db_row", "timestamp": stamp,
                         "data": {"table": table, "row": rowid, "text": text}})
    result = core.ingest(segments, person=person, layer=layer, project=project, retention={}, provider=provider)
    return {"table": table, "imported": len(rows), "columns": list(columns.values()), "ids": result["ids"]}


def _safe_table(name: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "_", str(name or "")).strip("_")[:60] or "table"
    if cleaned[0].isdigit():
        cleaned = "t_" + cleaned
    try:
        return check_table(cleaned)
    except ValueError:
        return check_table("table")


def parse_table_upload(filename: str, raw: bytes) -> list[tuple[str, list[dict[str, Any]]]]:
    """把上传的 CSV、TSV 或 Excel 解析成按表分组的记录数组。Excel 每个工作表一张表。"""
    import csv
    import io

    name = Path(str(filename or "")).name.strip()
    if not name:
        raise ValueError("请提供文件名")
    suffix = Path(name).suffix.lower()
    stem = _safe_table(Path(name).stem)
    if suffix in {".csv", ".tsv"}:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gbk", errors="replace")
        reader = csv.DictReader(io.StringIO(text), delimiter="\t" if suffix == ".tsv" else ",")
        records = []
        for row in reader:
            item = {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items()
                    if k is not None and str(k).strip()}
            if any(v not in (None, "") for v in item.values()):
                records.append(item)
        if not records:
            raise ValueError("表格里没有数据行")
        return [(stem, records)]
    if suffix in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        sheets = workbook.worksheets
        tables: list[tuple[str, list[dict[str, Any]]]] = []
        for index, sheet in enumerate(sheets):
            rows = list(sheet.iter_rows(values_only=True))
            if len(rows) < 2:
                continue
            header = [str(cell).strip() if cell is not None and str(cell).strip() else f"col{i + 1}"
                      for i, cell in enumerate(rows[0])]
            records = []
            for row in rows[1:]:
                if not any(cell is not None and str(cell).strip() for cell in row):
                    continue
                records.append({header[i] if i < len(header) else f"col{i + 1}": cell
                                for i, cell in enumerate(row)})
            if not records:
                continue
            table = stem if len(sheets) == 1 or index == 0 else _safe_table(f"{stem}_{sheet.title}")
            tables.append((table, records))
        if not tables:
            raise ValueError("表格里没有数据行")
        return tables
    raise ValueError("表格上传支持 CSV、TSV 或 Excel（.xlsx）文件")


def _quote(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def _table_columns(db: sqlite3.Connection, table: str) -> list[str]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        raise ValueError("表不存在，请先用 db_list_tables 查看可用表名")
    return [str(row[1]) for row in db.execute(f"PRAGMA table_info({_quote(table)})") if str(row[1]) != "_rowid"]


def _row_text(columns: list[str], values: list[Any]) -> str:
    return "; ".join(f"{column}={'' if value is None else value}" for column, value in zip(columns, values))


def list_rows(core, table: str, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """分页读取表里的行，带 _rowid 供管理端编辑或删除。"""
    table = check_table(table)
    with core._store.read() as db:
        if db is None:
            raise ValueError("表不存在，请先用 db_list_tables 查看可用表名")
        columns = _table_columns(db, table)
        select = ", ".join(_quote(column) for column in columns)
        rows = db.execute(
            f"SELECT _rowid, {select} FROM {_quote(table)} ORDER BY _rowid LIMIT ? OFFSET ?",
            (limit + 1, offset)).fetchall()
    truncated = len(rows) > limit
    items = []
    for row in rows[:limit]:
        item: dict[str, Any] = {"_rowid": row[0]}
        for index, column in enumerate(columns):
            item[column] = row[index + 1]
        items.append(item)
    return {"table": table, "columns": columns, "rows": items, "truncated": truncated}


def _archive_row_segments(db: sqlite3.Connection, table: str, rowid: int | None = None) -> list[sqlite3.Row]:
    from .lifecycle import archive_segment

    condition = "s.kind='db_row' AND s.status='active' AND json_extract(s.locator,'$.table')=?"
    bind: list[Any] = [table]
    if rowid is not None:
        condition += " AND json_extract(s.locator,'$.row')=?"
        bind.append(rowid)
    found = db.execute(
        f"""SELECT s.id, src.person, src.layer, src.project FROM segments s
            JOIN sources src ON src.id=s.source_id WHERE {condition}""", bind).fetchall()
    now = time.time()
    for row in found:
        archive_segment(db, row["id"], "source_withdrawn", now)
    return found


def update_row(core, table: str, rowid: int, values: dict[str, Any], *, provider: Any = None) -> dict[str, Any]:
    """改一行表格数据，并把对应的检索片段换成新内容。"""
    table = check_table(table)
    if type(rowid) is not int:
        raise ValueError("rowid 需要整数")
    if not isinstance(values, dict) or not values:
        raise ValueError("请提供要修改的列和值")
    with core.write() as db:
        columns = _table_columns(db, table)
        unknown = [key for key in values if key not in columns]
        if unknown:
            raise ValueError("表里没有这些列：" + "、".join(str(key) for key in unknown))
        if not db.execute(f"SELECT 1 FROM {_quote(table)} WHERE _rowid=?", (rowid,)).fetchone():
            raise ValueError("这一行不存在")
        assignments = ", ".join(f"{_quote(key)}=?" for key in values)
        db.execute(f"UPDATE {_quote(table)} SET {assignments} WHERE _rowid=?",
                   [*[_cell(value) for value in values.values()], rowid])
        row = db.execute(
            f"SELECT {', '.join(_quote(column) for column in columns)} FROM {_quote(table)} WHERE _rowid=?",
            (rowid,)).fetchone()
        old = _archive_row_segments(db, table, rowid)
    owner = {"person": "team", "layer": "team", "project": ""}
    if old:
        owner = {"person": old[0]["person"], "layer": old[0]["layer"], "project": old[0]["project"]}
    text = _row_text(columns, list(row))
    result = core.ingest([{"type": "db_row", "timestamp": _now(),
                           "data": {"table": table, "row": rowid, "text": text}}],
                         person=owner["person"], layer=owner["layer"], project=owner["project"],
                         retention={}, provider=provider)
    return {"table": table, "_rowid": rowid, "row": {column: row[i] for i, column in enumerate(columns)},
            "segment": result["ids"][0] if result.get("ids") else ""}


def delete_row(core, table: str, rowid: int) -> dict[str, Any]:
    table = check_table(table)
    if type(rowid) is not int:
        raise ValueError("rowid 需要整数")
    with core.write() as db:
        _table_columns(db, table)
        deleted = db.execute(f"DELETE FROM {_quote(table)} WHERE _rowid=?", (rowid,)).rowcount
        if not deleted:
            raise ValueError("这一行不存在")
        old = _archive_row_segments(db, table, rowid)
    return {"table": table, "_rowid": rowid, "deleted": 1, "segmentsArchived": len(old)}


def drop_table(core, table: str) -> dict[str, Any]:
    table = check_table(table)
    with core.write() as db:
        _table_columns(db, table)
        db.execute(f"DROP TABLE {_quote(table)}")
        old = _archive_row_segments(db, table)
    return {"table": table, "dropped": True, "segmentsArchived": len(old)}


def delete_triple(core, memory_id: str) -> dict[str, Any]:
    """删除一条图谱关系（归档对应的关系记忆）。"""
    memory_id = str(memory_id or "").strip()
    if not memory_id:
        raise ValueError("缺少 memoryId")
    found = core.get(memory_id)
    if found is None or not isinstance(found.metadata, dict) or "relation" not in found.metadata:
        raise ValueError("这条图谱关系不存在")
    changed = core.archive_memory(memory_id, "admin_edit")
    return {"id": memory_id, "deleted": bool(changed)}


def delete_entity(core, entity: str) -> dict[str, Any]:
    """删除一个实体以及和它相连的关系。"""
    entity = str(entity or "").strip()
    if not entity:
        raise ValueError("缺少实体名称")
    with core._store.read() as db:
        if db is None:
            return {"entity": entity, "deleted": 0}
        rows = db.execute(
            """SELECT id FROM memories WHERE status='active'
               AND json_extract(metadata,'$.relation') IS NOT NULL
               AND (subject=? OR json_extract(metadata,'$.object')=?)""", (entity, entity)).fetchall()
    deleted = 0
    for row in rows:
        if core.archive_memory(row[0], "admin_edit"):
            deleted += 1
    return {"entity": entity, "deleted": deleted}


def list_tables(core) -> dict[str, Any]:
    with core._store.read() as db:
        if db is None:
            return {"tables": []}
        names = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {"tables": [n for n in names if not n.startswith(("sqlite_", "_", "memories_fts", "segments_fts"))
                       and n.lower() not in _RESERVED]}


def describe_table(core, table: str) -> dict[str, Any]:
    table = check_table(table)
    with core._store.read() as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            raise ValueError("表不存在，请先用 db_list_tables 查看可用表名")
        info = db.execute(f'PRAGMA table_info("{table}")').fetchall()
        count = db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
    columns = [{"name": row["name"], "type": row["type"], "primary_key": bool(row["pk"])} for row in info]
    return {"table": table, "columns": columns, "row_count": count}


def query_sql(core, sql: str) -> dict[str, Any]:
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("请提供 sql")
    statement = sql.strip().rstrip(";").strip()
    if ";" in statement:
        raise ValueError("一次只能执行一条 SELECT 语句")
    if not re.match(r"(?is)^(select|with)\b", statement):
        raise ValueError("只支持只读 SELECT 查询")
    path = core._store.path
    if not path.exists():
        return {"columns": [], "rows": [], "truncated": False, "row_count": 0, "returned_count": 0}
    from contextlib import closing
    started = time.monotonic()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        try:
            cursor = db.execute(statement)
        except sqlite3.Error as exc:
            raise ValueError(f"SQL 无法执行：{exc}") from None
        rows = cursor.fetchmany(_ROW_LIMIT + 1)
    truncated = len(rows) > _ROW_LIMIT
    rows = rows[:_ROW_LIMIT]
    columns = [d[0] for d in cursor.description or ()]
    elapsed = round((time.monotonic() - started) * 1000, 2)
    return {"columns": columns, "rows": [list(row) for row in rows], "truncated": truncated,
            "elapsed_ms": elapsed, "row_count": len(rows), "returned_count": len(rows),
            "total_count": None, "next_cursor": None}


def upsert_triples(core, triples: Any, *, person: str, layer: str = "team", project: str = "",
                   provider: Any = None) -> dict[str, Any]:
    from .model import MemoryDraft
    if not isinstance(triples, list) or not triples:
        raise ValueError("triples 需要非空数组")
    drafts, skipped = [], []
    for index, triple in enumerate(triples):
        if not isinstance(triple, dict):
            skipped.append({"index": index, "reason": "三元组需要对象"})
            continue
        subject = str(triple.get("subject") or "").strip()
        relation = str(triple.get("relation") or "").strip()
        obj = str(triple.get("object") or "").strip()
        if not subject or not relation or not obj:
            skipped.append({"index": index, "reason": "缺少 subject、relation 或 object"})
            continue
        confidence = triple.get("confidence", 1.0)
        if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
            confidence = 1.0
        metadata = {"relation": relation, "object": obj, "subject_type": str(triple.get("subject_type") or "entity"),
                    "object_type": str(triple.get("object_type") or "entity"), "confidence": confidence}
        if triple.get("source"):
            metadata["source"] = str(triple["source"])
        # 抽取写入：带引文定位、来源文档和待审状态；手工写入不受这些可选字段影响。
        extracted = triple.get("extracted") is True
        if extracted:
            metadata["extracted"] = True
            metadata["graphConfidence"] = confidence
            if isinstance(triple.get("graph_source"), str) and triple["graph_source"].strip():
                metadata["graphSource"] = triple["graph_source"].strip()
            if isinstance(triple.get("quote_locator"), str) and triple["quote_locator"]:
                metadata["quoteLocator"] = triple["quote_locator"]
            if triple.get("review_status") == "pending":
                metadata["reviewStatus"] = "pending"
                metadata["submittedBy"] = str(triple.get("submitted_by") or "dream")
            if isinstance(triple.get("extracted_from"), str) and triple["extracted_from"].strip():
                metadata["extractedFrom"] = triple["extracted_from"].strip()
        evidence = triple.get("evidence")
        refs = tuple(dict.fromkeys(ref.strip() for ref in evidence
                                   if isinstance(ref, str) and ref.strip())) if isinstance(evidence, list) else ()
        text = f"{subject} {relation} {obj}"
        try:
            draft = MemoryDraft(text=text, kind="fact", subject=subject, person=person, layer=layer,
                                project=project, metadata=metadata,
                                origin="model" if extracted else "agent", evidence=refs,
                                evidence_method="extract" if extracted else "agent")
            draft.validate()
        except ValueError as exc:
            skipped.append({"index": index, "reason": str(exc)})
            continue
        drafts.append(draft)
    if not drafts:
        return {"upserted": 0, "ids": [], "skipped": skipped}
    results = core.remember_many_detailed(drafts, provider=provider, deduplicate=True)
    ids = [row[0] for row in results]
    return {"upserted": len(ids), "ids": ids, "deduplicated": sum(1 for row in results if row[1]), "skipped": skipped}


def _graph_memories(core, filters: dict) -> list[dict]:
    from .visibility import where
    condition, bind = where({**filters, "kinds": ["fact"]})
    with core._store.read() as db:
        if db is None:
            return []
        rows = db.execute(
            f"""SELECT m.id, m.subject, m.text, m.confidence, m.metadata, m.recorded_at, m.occurred_at
                FROM memories m WHERE {condition}
                  AND json_extract(m.metadata,'$.relation') IS NOT NULL
                ORDER BY m.recorded_at DESC""", bind).fetchall()
    return [{"id": r["id"], "subject": r["subject"] or "", "relation": json.loads(r["metadata"])["relation"],
             "object": json.loads(r["metadata"]).get("object", ""), "confidence": r["confidence"],
             "text": r["text"], "metadata": json.loads(r["metadata"])} for r in rows]


def graph_schema(core, filters: dict) -> dict[str, Any]:
    from .visibility import where
    condition, bind = where({**filters, "kinds": ["fact"]})
    with core._store.read() as db:
        if db is None:
            return {"node_types": [], "relations": []}
        node_types = [r[0] for r in db.execute(
            f"""SELECT DISTINCT json_extract(m.metadata,'$.subject_type') FROM memories m
                WHERE {condition} AND json_extract(m.metadata,'$.relation') IS NOT NULL
                AND json_extract(m.metadata,'$.subject_type') IS NOT NULL ORDER BY 1""", bind)]
        relations = [r[0] for r in db.execute(
            f"""SELECT DISTINCT json_extract(m.metadata,'$.relation') FROM memories m
                WHERE {condition} AND json_extract(m.metadata,'$.relation') IS NOT NULL ORDER BY 1""", bind)]
    return {"node_types": node_types, "relations": relations}


def graph_search_entities(core, query: str, filters: dict, *, top_k: int = 5) -> dict[str, Any]:
    limit = max(1, min(20, int(top_k or 5)))
    q = (query or "").strip()
    if not q:
        raise ValueError("请提供 query")
    from .visibility import where
    condition, bind = where(filters)
    condition, bind = f"({condition})", bind
    with core._store.read() as db:
        if db is None:
            return {"query": q, "count": 0, "entities": []}
        rows = db.execute(
            f"""SELECT id, name, kind, aliases, project FROM entities
                WHERE (name LIKE ? OR aliases LIKE ?) ORDER BY name LIMIT ?""",
            [f"%{q}%", f"%{q}%", limit]).fetchall()
        # 关系记忆里出现的名称即使还没进实体表也能查到。
        names = {row["name"] for row in rows}
        relation_names = db.execute(
            f"""SELECT DISTINCT m.subject FROM memories m
                WHERE {condition} AND json_extract(m.metadata,'$.relation') IS NOT NULL
                  AND m.subject LIKE ? LIMIT ?""", [*bind, f"%{q}%", limit]).fetchall()
    entities = [{"id": row["id"], "name": row["name"], "kind": row["kind"],
                 "aliases": json.loads(row["aliases"] or "[]"), "project": row["project"]} for row in rows]
    for (name,) in relation_names:
        if name and name not in names:
            names.add(name)
            entities.append({"id": f"name:{name}", "name": name, "kind": "entity", "aliases": [], "project": ""})
    return {"query": q, "count": len(entities[:limit]), "entities": entities[:limit]}


def _edges(core, filters: dict) -> list[dict]:
    return [{"subject": m["subject"], "relation": m["relation"], "object": m["object"],
             "confidence": m["confidence"], "memoryId": m["id"], "evidence": []}
            for m in _graph_memories(core, filters) if m["subject"] and m["object"]]


def _entity_name(core, name: str, filters: dict) -> str:
    """允许用实体 id 或名称作为起点。"""
    if not name.startswith(("ent_", "name:")):
        return name
    with core._store.read() as db:
        if db is not None and not name.startswith("name:"):
            row = db.execute("SELECT name FROM entities WHERE id=?", (name,)).fetchone()
            if row:
                return row[0]
    return name[2:] if name.startswith("name:") else name


def graph_neighbors(core, entity: str, filters: dict, *, direction: str = "both",
                    relation_filter: list | None = None, limit: int = 100) -> dict[str, Any]:
    if direction not in ("out", "in", "both"):
        raise ValueError("direction 只支持 out、in 或 both")
    name = _entity_name(core, entity, filters)
    relations = set(relation_filter or ())
    edges = []
    for edge in _edges(core, filters):
        if relations and edge["relation"] not in relations:
            continue
        if direction in ("out", "both") and edge["subject"] == name:
            edges.append(edge)
        elif direction in ("in", "both") and edge["object"] == name:
            edges.append(edge)
    limit = max(1, min(500, int(limit or 100)))
    truncated = len(edges) > limit
    return {"entity": name, "direction": direction, "count": min(len(edges), limit),
            "total_count": len(edges), "truncated": truncated, "next_cursor": limit if truncated else None,
            "edges": edges[:limit]}


def graph_traverse(core, start: str, filters: dict, *, max_hops: int = 2, relation_filter: list | None = None,
                   max_results: int = 100) -> dict[str, Any]:
    hops = max(1, min(5, int(max_hops or 2)))
    name = _entity_name(core, start, filters)
    edges = _edges(core, filters)
    relations = set(relation_filter or ())
    adjacency: dict[str, list[dict]] = {}
    for edge in edges:
        if relations and edge["relation"] not in relations:
            continue
        adjacency.setdefault(edge["subject"], []).append(edge)
        adjacency.setdefault(edge["object"], []).append(edge)
    paths: list[dict] = []
    frontier = [([name], [])]
    for _ in range(hops):
        next_frontier = []
        for nodes, path_edges in frontier:
            for edge in adjacency.get(nodes[-1], []):
                other = edge["object"] if edge["subject"] == nodes[-1] else edge["subject"]
                if other in nodes:
                    continue
                new_nodes, new_edges = [*nodes, other], [*path_edges, edge]
                paths.append({"nodes": new_nodes, "edges": new_edges,
                              "weight": sum(e["confidence"] for e in new_edges) / len(new_edges)})
                next_frontier.append((new_nodes, new_edges))
        frontier = next_frontier
        if not frontier:
            break
    paths.sort(key=lambda p: (-p["weight"], -len(p["nodes"])))
    limit = max(1, min(500, int(max_results or 100)))
    truncated = len(paths) > limit
    visible = paths[:limit]
    return {"start": name, "max_hops": hops, "count": len(visible), "total_count": len(paths),
            "truncated": truncated, "next_cursor": limit if truncated else None, "paths": visible}
