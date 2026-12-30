"""核心召回与简报共用的 SQL 可见范围和公开字段。"""
from __future__ import annotations

import json
import sqlite3


def where(filters: dict, *, segment: bool = False) -> tuple[str, list]:
    """在候选截断前过滤。记忆用 m，片段用 s JOIN sources src。"""
    from .scope import Scope

    return Scope(filters, segment=segment).sql()


def _common(row: sqlite3.Row, created: str, device: dict | None) -> dict:
    hit = {
        "id": row["id"], "content": row["text"], "score": 0.0, "matchSource": "",
        "person": row["person"], "layer": row["layer"], "project": row["project"],
        "createdAt": created, "occurredAt": row["occurred_at"] or created,
        "recallCount": 0, "lastRecalledAt": "",
    }
    if isinstance(device, dict) and device.get("id"):
        hit["device"] = {"id": str(device["id"]), "type": str(device.get("type") or "unknown"),
                         "name": str(device.get("name") or device["id"])}
        if device.get("platform"):
            hit["device"]["platform"] = str(device["platform"])
    return hit


_FORMS = {"rule": "instruction", "workflow": "instruction", "skill": "instruction",
          "experience": "instruction"}


def form_of(kind: str) -> str:
    """注入形态：instruction 按规则执行，statement 作为事实参考。"""
    return _FORMS.get(kind, "statement")


def memory_hit(row: sqlite3.Row) -> dict:
    """只投影公开字段，归属、状态和来源以列为准。"""
    meta = json.loads(row["metadata"])
    hit = _common(row, row["recorded_at"], meta.get("device"))
    kind = row["public_kind"] or row["kind"]
    hit.update(
        kind=kind, scope=row["scope"], origin=row["origin"],
        agent=str(meta.get("agent") or ""), sessionKey=row["session_id"], subject=row["subject"],
        sourceTier=row["source_tier"], confidence=row["confidence"], conflict=bool(row["conflict_group"]),
        conflictGroup=row["conflict_group"], validFrom=row["valid_from"], validTo=row["valid_to"],
        form=form_of(kind), trust="user" if row["origin"] in ("agent", "import") else "model",
    )
    # v7 之前的库只读打开时还没有召回计数字段。
    if "recall_count" in row.keys():
        hit["recallCount"] = int(row["recall_count"] or 0)
        hit["lastRecalledAt"] = row["last_recalled_at"] or ""
    if isinstance(meta.get("validFrom"), str) and isinstance(meta.get("validTo"), str):
        hit.update(validFrom=meta["validFrom"], validTo=meta["validTo"])
    # 取代链：这条接替了谁、又被谁接替。只有核心库 v7 之后的列才有。
    keys = row.keys()
    if "supersedes" in keys and row["supersedes"]:
        hit["supersedes"] = row["supersedes"]
    if "superseded_by" in keys and row["superseded_by"]:
        hit["supersededBy"] = row["superseded_by"]
    if "superseded_at" in keys and row["superseded_at"]:
        hit["supersededAt"] = row["superseded_at"]
    # 经验待评测或已通过时，沉淀流程靠名称和状态找到它；其他记忆不带这些字段。
    if hit["kind"] in ("experience", "skill"):
        for key, label in (("name", "name"), ("status", "reviewStatus"), ("taskKey", "taskKey")):
            value = meta.get(key)
            if isinstance(value, str) and value:
                hit[label] = value
    return hit


def segment_hit(row: sqlite3.Row) -> dict:
    """原文只返回已脱敏正文和定位，不展开原始 data 或锚点。"""
    device = {"id": row["device_id"], "type": row["device_type"]}
    hit = _common(row, row["created_at"], device)
    hit.update(
        kind="record", type="record", surface="record", scope="profile", origin="import",
        sourceType=row["kind"], sourceTier="direct", agent=row["agent"], sessionKey=row["session_key"],
        deviceId=row["device_id"], deviceType=row["device_type"], locator=row["locator"],
        subject="", confidence=1.0, conflict=False, conflictGroup="",
        form="reference", trust="external",
    )
    return hit
