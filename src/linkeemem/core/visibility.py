"""核心召回与简报共用的 SQL 可见范围和公开字段。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any


def _in(column: str, values: list | tuple, bind: list) -> str:
    """列名均由本模块给定。明确给空集合时不放宽条件。"""
    if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
        raise ValueError("筛选范围需要字符串数组")
    if not values:
        return "0"
    bind.extend(values)
    return f"{column} IN ({','.join('?' for _ in values)})"


def _access(filters: dict, owner: str, kind: str, bind: list) -> list[str]:
    """项目限制与个人授权取交集。团队机器人只传 include_team，没有成员列表。"""
    clauses = []
    projects = filters.get("projects")
    if projects is not None:
        clauses.append(_in(f"{owner}.project", projects, bind))
    people = filters.get("member_persons")
    grants = filters.get("member_scopes")
    team = filters.get("include_team") is True
    if people is None and grants is None and not team:
        return clauses
    allowed = [f"{owner}.layer='team'"] if team else []
    if people is not None:
        names = _in(f"{owner}.person", people, bind)
        allowed.append(f"({owner}.layer='member' AND {owner}.person<>'' AND {names})")
    for person, grant in (grants or {}).items():
        if not person or not isinstance(grant, dict):
            continue
        checks = [f"{owner}.layer='member'", f"{owner}.person=?"]
        bind.append(person)
        for key, column in (("projects", f"{owner}.project"), ("kinds", kind)):
            if grant.get(key):
                checks.append(_in(column, grant[key], bind))
        allowed.append("(" + " AND ".join(checks) + ")")
    clauses.append("(" + " OR ".join(allowed) + ")" if allowed else "0")
    return clauses


def where(filters: dict, *, segment: bool = False) -> tuple[str, list]:
    """在候选截断前过滤。记忆用 m，片段用 s JOIN sources src。"""
    owner = "src" if segment else "m"
    kind = "s.kind" if segment else "m.public_kind"
    bind: list[Any] = []
    clauses = _access(filters, owner, kind, bind)
    session = filters.get("sessionKey") or filters.get("session_id") or filters.get("session_key")
    scopes = filters.get("scope_filter")
    if scopes is None:
        scopes = ["profile", "global", "session"]
    if not isinstance(scopes, (tuple, list)) or any(s not in ("profile", "global", "session") for s in scopes):
        raise ValueError("scope_filter 只支持 profile、global、session")
    if segment:
        clauses.extend([
            "s.status='active' AND s.archived_at=''",
            "(s.expires_at='' OR julianday(s.expires_at)>julianday('now'))",
            "(coalesce(json_extract(s.meta,'$.checkpoint'),0)<>1 "
            "OR (src.layer='member' AND src.person<>'' AND src.person=?))",
        ])
        bind.append(filters.get("owner") or "")
        if "profile" not in scopes:
            clauses.append("0")
        if session:
            clauses.append("src.session_key=?")
            bind.append(session)
        sources = filters.get("source_type")
        if sources is not None:
            clauses.append(_in("s.kind", [sources] if isinstance(sources, str) else sources, bind))
        time_col = "coalesce(nullif(s.occurred_at,''),s.created_at)"
    else:
        as_of = filters.get("as_of")
        if isinstance(as_of, str) and as_of:
            # 按过去某个时刻看：当时有效的版本（含后来被取代的）都算，之后才生效的不算。
            clauses.extend([
                "m.status IN ('active','superseded') AND m.archived_at=''",
                "julianday(coalesce(nullif(m.valid_from,''),m.recorded_at))<=julianday(?)",
                "(m.valid_to='' OR julianday(m.valid_to)>julianday(?))",
            ])
            bind.extend([as_of, as_of])
        else:
            clauses.extend(["m.status='active' AND m.archived_at=''",
                            "(m.valid_to='' OR julianday(m.valid_to)>julianday('now'))"])
        scope = _in("m.scope", [s for s in scopes if s != "session"], bind)
        if "session" in scopes and session:
            scope = f"({scope} OR (m.scope='session' AND m.session_id=?))"
            bind.append(session)
        clauses.append(scope)
        time_col = "coalesce(nullif(m.occurred_at,''),m.recorded_at)"
    kinds = filters.get("kinds")
    if kinds and not (segment and "record" in kinds):
        clauses.append(_in(kind, kinds, bind))
    if filters.get("origins"):
        clauses.append(_in("'import'" if segment else "m.origin", filters["origins"], bind))
    for field in ("layer", "person"):
        if filters.get(field):
            clauses.append(f"{owner}.{field}=?")
            bind.append(filters[field])
    if filters.get("section") == "member":
        clauses.append(f"{owner}.layer='member' AND {owner}.person<>'' AND {owner}.person=?")
        bind.append(filters.get("owner") or "")
    elif filters.get("section") == "team":
        clauses.append(f"{owner}.layer='team'")
    device = filters.get("device_id")
    if device:
        if segment:
            clauses.append("src.device_id=?")
            bind.append(device)
        else:
            # 历史记忆未绑定设备时，设备名曾记在 agent 或 person 中。
            clauses.append(
                "(json_extract(m.metadata,'$.device.id')=? OR "
                "(coalesce(json_extract(m.metadata,'$.device.id'),'')='' AND "
                "(json_extract(m.metadata,'$.agent')=? OR m.person=?)))"
            )
            bind.extend([device, device, device])
    if filters.get("device_type"):
        clauses.append("src.device_type=?" if segment else "json_extract(m.metadata,'$.device.type')=?")
        bind.append(filters["device_type"])
    between = filters.get("between")
    if between is not None:
        if not isinstance(between, (tuple, list)) or len(between) != 2 or not all(isinstance(t, str) for t in between):
            raise ValueError("between 需要两个 UTC 时间")
        if segment:
            clauses.append(f"{time_col} BETWEEN ? AND ?")
        else:
            # 长期有效的偏好、规则和技能，以及没有发生时间的稳定事实，不按时间窗筛掉。
            clauses.append(
                f"((m.kind IN ('preference','rule','procedure') AND m.valid_to='') "
                f"OR (m.kind='fact' AND m.occurred_at='' AND m.valid_to='') "
                f"OR {time_col} BETWEEN ? AND ?)")
        bind.extend(between)
    return " AND ".join(clauses), bind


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
