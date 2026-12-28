"""后台整理已有记忆（dreaming 的整理任务）。

规则类整理，不需要模型：
- expire：已过 validTo 的有效记忆归档；
- duplicate：同一 scope/kind/person/layer 下正文归一化后完全相同的多条，保留最新一条，其余归档并记 consolidatedInto；
- merge：个人层（member）同一分组内正文高度相近（相邻二字 Jaccard 达到阈值）的多条，保留最新一条，其余归档并记 consolidatedInto。
团队层（team）的近似条目不做自动合并，只处理精确重复和过期，避免模型或规则擅自改写团队记忆；团队层的语义合并留待审核流程。
待审核候选、已驳回记录、被成员标记的团队记忆、经验（experience）都不动。归档只改状态，不删正文，memory_get 仍可读。
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

from linkeemem.engine.capabilities.memory.search_text import normalize_content

# 近似合并的默认阈值：相邻二字集合的 Jaccard 相似度。
MERGE_THRESHOLD = 0.75
# 一次整理最多看多少条有效记忆、最多改多少条。
MAX_SCAN = 500
MAX_ACTIONS = 50


def _bigram_similarity(a: str, b: str) -> float:
    if len(a) < 2 or len(b) < 2:
        return 1.0 if a == b else 0.0
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    union = ga | gb
    return len(ga & gb) / len(union) if union else 0.0


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def _database(profile: str):
    from linkeemem.engine.mcp import load_settings

    path = load_settings(profile).data.storage_dir / "memory.db"
    return path if path.exists() else None


def consolidate_profile(
    profile: str,
    *,
    now: float | None = None,
    max_scan: int = MAX_SCAN,
    max_actions: int = MAX_ACTIONS,
    merge_threshold: float = MERGE_THRESHOLD,
) -> dict[str, Any]:
    """整理一个库里的有效记忆。返回本次扫描和归档的条数。"""
    database = _database(profile)
    if database is None:
        return {"profile": profile, "scanned": 0, "expired": 0, "duplicates": 0, "merged": 0}
    now = time.time() if now is None else float(now)
    now_iso = _iso(now)
    with sqlite3.connect(database) as connection:
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(memory_v2)")}
        if not {"id", "content", "kind", "scope", "status", "metadata", "created_at"} <= columns:
            return {"profile": profile, "scanned": 0, "expired": 0, "duplicates": 0, "merged": 0}
        occurred_expr = "occurred_at" if "occurred_at" in columns else "NULL"
        rows = connection.execute(
            f"""
            SELECT id, content, kind, scope, metadata, created_at, {occurred_expr}
            FROM memory_v2 WHERE status = 'active'
            ORDER BY COALESCE({occurred_expr}, created_at) DESC, created_at DESC
            LIMIT ?
            """,
            (max(1, int(max_scan)),),
        ).fetchall()

        scanned = 0
        expired = duplicates = merged = 0
        actions = 0

        def archive(item_id: str, metadata: dict[str, Any], reason: str, keep_id: str = "") -> bool:
            nonlocal actions
            if actions >= max_actions:
                return False
            metadata = dict(metadata)
            metadata["archivedReason"] = reason
            if keep_id:
                metadata["consolidatedInto"] = keep_id
            assignments = ["status = 'archived'", "metadata = ?", "updated_at = ?"]
            params: list[Any] = [json.dumps(metadata, ensure_ascii=False), now]
            if "archived_at" in columns:
                assignments.append("archived_at = ?")
                params.append(now)
            connection.execute(
                f"UPDATE memory_v2 SET {', '.join(assignments)} WHERE id = ? AND status = 'active'",
                (*params, item_id),
            )
            actions += 1
            return True

        # 分组：同 scope/kind/person/layer 才互相比较；顺序保持新到旧。
        groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
        for item_id, content, kind, scope, raw_meta, created_at, occurred_at in rows:
            scanned += 1
            try:
                metadata = json.loads(raw_meta or "{}")
            except json.JSONDecodeError:
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            if str(kind or "") == "experience":
                continue
            if str(metadata.get("reviewStatus") or "") in {"pending", "rejected"}:
                continue
            if isinstance(metadata.get("flags"), list) and metadata["flags"]:
                continue
            entry = {
                "id": str(item_id),
                "content": str(content or ""),
                "metadata": metadata,
                "created_at": float(created_at or 0),
                "occurred_at": str(occurred_at or ""),
            }
            valid_to = str(metadata.get("validTo") or "").strip()
            if valid_to and valid_to <= now_iso:
                if archive(entry["id"], metadata, "expired"):
                    expired += 1
                continue
            layer = str(metadata.get("layer") or "member")
            person = str(metadata.get("person") or metadata.get("agent") or "")
            key = (str(scope or ""), str(kind or ""), person, layer)
            groups.setdefault(key, []).append(entry)

        for (scope, kind, person, layer), items in groups.items():
            # 精确重复：所有层都处理；归一化后相同的内容只保留最新一条。
            seen_exact: dict[str, str] = {}
            remaining: list[dict[str, Any]] = []
            for entry in items:
                normalized = normalize_content(entry["content"])
                if not normalized:
                    remaining.append(entry)
                    continue
                keep_id = seen_exact.get(normalized)
                if keep_id:
                    if archive(entry["id"], entry["metadata"], "duplicate", keep_id):
                        duplicates += 1
                    continue
                seen_exact[normalized] = entry["id"]
                remaining.append(entry)
            # 近似合并只做个人层；团队层的近似条目留给审核人裁决。
            if layer != "member":
                continue
            representatives: list[tuple[str, str]] = []
            for entry in remaining:
                normalized = normalize_content(entry["content"])
                if not normalized:
                    continue
                matched = ""
                for rep_id, rep_text in representatives:
                    if _bigram_similarity(normalized, rep_text) >= merge_threshold:
                        matched = rep_id
                        break
                if matched:
                    if archive(entry["id"], entry["metadata"], "merged", matched):
                        merged += 1
                    continue
                representatives.append((entry["id"], normalized))
        connection.commit()
    return {"profile": profile, "scanned": scanned, "expired": expired, "duplicates": duplicates, "merged": merged}
