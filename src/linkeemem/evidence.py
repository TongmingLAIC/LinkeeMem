"""记忆出处。保存和回填共用同一张表，返回前重新检查原始来源的可见性。"""
from __future__ import annotations

import json
import sqlite3
import contextvars
from contextlib import closing, contextmanager
from typing import Any


pending_evidence = contextvars.ContextVar("linkee_write_evidence", default=())


@contextmanager
def writing_evidence(rows):
    token = pending_evidence.set(rows)
    try:
        yield
    finally:
        pending_evidence.reset(token)


def insert_evidence(conn: sqlite3.Connection, memory_id: str, items: list[dict], now: float) -> None:
    conn.executemany(
        """INSERT OR IGNORE INTO memory_evidence
           (memory_id,source_kind,source_ref,source_version,locator,method,created_at)
           VALUES (?,?,?,?,?,?,?)""",
        [(memory_id, item["source_kind"], item["source_ref"], item.get("source_version"),
          item.get("locator"), item.get("method", "agent"), now) for item in items],
    )


def migrate_evidence(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_evidence (
        memory_id TEXT NOT NULL, source_kind TEXT NOT NULL, source_ref TEXT NOT NULL,
        source_version TEXT, locator TEXT, method TEXT NOT NULL, created_at REAL NOT NULL,
        withdrawn_at REAL, PRIMARY KEY(memory_id,source_kind,source_ref))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_evi_source ON memory_evidence(source_kind,source_ref)")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS memory_evidence_ad AFTER DELETE ON memory_v2 BEGIN
        DELETE FROM memory_evidence WHERE memory_id=old.id;
        UPDATE memory_evidence SET withdrawn_at=CAST(strftime('%s','now') AS REAL)
        WHERE source_kind='memory' AND source_ref=old.id AND withdrawn_at IS NULL;
        END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS memory_evidence_archive AFTER UPDATE OF status ON memory_v2
        WHEN old.status='active' AND new.status='archived' BEGIN
        UPDATE memory_evidence SET withdrawn_at=CAST(strftime('%s','now') AS REAL)
        WHERE source_kind='memory' AND source_ref=old.id AND withdrawn_at IS NULL;
        END""")
    for memory_id, raw, created in conn.execute(
        "SELECT id,metadata,created_at FROM memory_v2 WHERE metadata LIKE '%dreamMaterialId%' OR metadata LIKE '%sources%'"
    ):
        try:
            meta = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(meta, dict):
            continue
        refs = meta.get("sources")
        rows = [{"source_kind": "memory", "source_ref": ref, "method": "import"}
                for ref in refs if isinstance(ref, str) and ref] if isinstance(refs, list) else []
        material = meta.get("dreamMaterialId")
        if isinstance(material, str) and material:
            rows.append({"source_kind": "material", "source_ref": material, "method": "model"})
        insert_evidence(conn, memory_id, rows, created)


def quote_locator(text: str, quote: Any) -> str | None:
    """按忽略空白后的原文匹配，返回未归一化正文中左闭右开的字符偏移。"""
    if not isinstance(quote, str) or not 20 <= len(quote.strip()) <= 200:
        return None
    needle = "".join(quote.split())
    if not needle:
        return None
    positions = [i for i, char in enumerate(text) if not char.isspace()]
    start = "".join(text[i] for i in positions).find(needle)
    if start < 0:
        return None
    return f"{positions[start]}:{positions[start + len(needle) - 1] + 1}"


def _external_visible(profile: str, kind: str, ref: str) -> bool:
    from .admin_data import memory_database
    from .engine.capabilities.db.access import TableAccess
    from .engine.capabilities.material_access import audience
    storage = memory_database(profile).parent
    if kind == "kb_chunk":
        from .admin_views import _kb_backend
        backend, _, _ = _kb_backend(storage)
        keyword = storage / "keyword" / "kb_default.sqlite3"
        if backend == "keyword" and keyword.exists():
            with closing(sqlite3.connect(keyword.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT metadata FROM chunks WHERE id=?", (ref,)).fetchone()
            if row:
                return audience().allows(json.loads(row[0]))
        chroma = storage / "chroma" / "chroma.sqlite3"
        if backend == "chroma" and chroma.exists():
            with closing(sqlite3.connect(chroma.as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute("""SELECT m.key,m.string_value FROM embeddings e JOIN segments s
                         ON s.id=e.segment_id AND s.scope='METADATA' JOIN collections c ON c.id=s.collection
                         JOIN databases d ON d.id=c.database_id LEFT JOIN embedding_metadata m
                         ON m.id=e.id AND m.key IN ('visibility','owner','project') WHERE c.name='kb_default'
                         AND d.name='default_database' AND d.tenant_id='default_tenant' AND e.embedding_id=?""",
                         (ref,)).fetchall()
            return bool(rows) and audience().allows(dict(rows))
        if backend == "lancedb" and (storage / "lancedb" / "kb_default.lance").exists():
            try:
                import lancedb
            except ImportError:
                return False
            with closing(lancedb.connect(storage / "lancedb")) as database:
                table = database.open_table("kb_default")
                literal = "'" + ref.replace("'", "''") + "'"
                rows = table.search().where(f"id = {literal}").select(["metadata"]).limit(1).to_list()
            if rows:
                metadata = rows[0]["metadata"]
                return audience().allows(json.loads(metadata) if isinstance(metadata, str) else metadata)
    if kind == "db_row":
        table, separator, key = ref.partition(":")
        if not separator or not key or table.casefold().startswith("sqlite_"):
            return False
        path = storage / "demo.db"
        if not path.is_file() or table.casefold() in TableAccess(memory_database(profile)).denied():
            return False
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return False
            pk = [row[1] for row in db.execute("SELECT * FROM pragma_table_info(?) ORDER BY pk", (table,)) if row[5]]
            if len(pk) > 1:
                return False
            # 标识符来自 sqlite_master / pragma_table_info，引用时仍转义内嵌引号。
            name = '"' + table.replace('"','""') + '"'
            column = '"' + (pk[0] if pk else "rowid").replace('"','""') + '"'
            return bool(db.execute(f"SELECT 1 FROM {name} WHERE {column}=? LIMIT 1", (key,)).fetchone())
    if kind == "graph_edge":
        path = storage / "graph.json"
        if path.is_file():
            graph = json.loads(path.read_text(encoding="utf-8"))
            for edge in graph.get("edges", []):
                identity = edge.get("id") or ":".join(str(edge.get(k, "")) for k in ("src","rel","dst"))
                if ref == identity:
                    props = edge.get("props") or {}
                    labels = {key: props.get("p_" + key, props.get(key, default))
                              for key, default in (("visibility", "team"), ("owner", ""), ("project", ""))}
                    return audience().allows(labels)
    return False


def source_visible(conn: sqlite3.Connection, profile: str, kind: str, ref: str, visibility: Any) -> bool:
    from .memory_port import _DENY, _visible_memory
    if visibility is _DENY:
        return False
    if kind in ("memory", "record"):
        query = ("SELECT person,layer,project,kind FROM memory_v2 WHERE id=? AND status='active'"
                 if kind == "memory" else
                 "SELECT person,layer,project,source_type FROM records WHERE id=? AND status='active'")
        row = conn.execute(query, (ref,)).fetchone()
        if not row:
            return False
        return _visible_memory(dict(zip(("person", "layer", "project", "kind"), row)), visibility)
    if kind == "material":
        from .admin_data import evolution_database
        from .auth import current_auth
        from .paths import shared_profile
        path = evolution_database()
        # 企业库共用队列表并用 ws 前缀隔离；个人模式的非默认库另有自己的队列表。
        paths = [path] if current_auth.get() or profile == shared_profile() else [path.parent / profile / path.name, path]
        for queue in paths:
            if not queue.is_file():
                continue
            with closing(sqlite3.connect(queue.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT source,status FROM dream_materials WHERE id=?", (ref,)).fetchone()
            if row is None or row[1] == "withdrawn":
                continue
            if row[0].startswith(f"ws:{profile}:"):
                return not visibility or visibility.get("include_team", False)
            if (queue != path or profile == shared_profile()) and not current_auth.get():
                return not visibility and not row[0].startswith("ws:")
        return False
    try:
        return _external_visible(profile, kind, ref)
    except (sqlite3.Error, ValueError, OSError):
        return False


def validated(profile: str, declared: Any) -> tuple[list[dict], int]:
    from .engine.capabilities.memory.providers.migrations import ensure_library
    from .memory_port import _recall_visibility
    if not declared:
        return [], 0
    if not isinstance(declared, list):
        return [], 1
    path = ensure_library(profile)
    visibility = _recall_visibility()
    accepted = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for item in declared:
            if not isinstance(item, dict):
                continue
            kind, ref = item.get("source_kind"), item.get("source_ref")
            if isinstance(ref, str) and source_visible(conn, profile, kind, ref, visibility):
                accepted.append({"source_kind": kind, "source_ref": ref, "locator": str(item.get("locator") or "")})
    return accepted, len(declared) - len(accepted)


def enrich_hits(profile: str, hits: list[dict], *, include_evidence: bool = False) -> None:
    """只为已召回的记忆添加开放冲突及当前调用方可见的出处。"""
    from .admin_data import memory_database
    from .memory_port import _recall_visibility
    ids = [hit["id"] for hit in hits if hit.get("id") and hit.get("surface", "memory") == "memory"]
    path = memory_database(profile)
    if not ids or not path.is_file():
        return
    visibility = _recall_visibility()
    by_id = {hit["id"]: hit for hit in hits if hit.get("id") in ids}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_evidence'").fetchone():
            return
        conn.row_factory = sqlite3.Row
        slots = ",".join("?" for _ in ids)
        if include_evidence:
            for hit in by_id.values():
                hit["evidence"] = []
            for row in conn.execute(f"SELECT * FROM memory_evidence WHERE memory_id IN ({slots}) AND withdrawn_at IS NULL", ids):
                if source_visible(conn, profile, row["source_kind"], row["source_ref"], visibility):
                    by_id[row["memory_id"]]["evidence"].append({k: row[k] for k in (
                        "source_kind", "source_ref", "source_version", "locator", "method", "created_at")})
        for row in conn.execute(f"""SELECT m.id,p.id,p.targets FROM memory_v2 m JOIN tidy_proposals p
                                   ON p.id=m.conflict_id WHERE p.status='open' AND m.id IN ({slots})""", ids):
            other = next((i for i in json.loads(row[2]) if i != row[0]), None)
            if other and source_visible(conn, profile, "memory", other, visibility):
                by_id[row[0]]["conflict"] = {"id": row[1], "status": "open", "other": other}
