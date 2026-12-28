"""成员登录页的只读数据。

按令牌里的身份（工作空间、人、角色）直接读 memory.db，只返回这个人本来就能召回的记忆：
团队层里已通过审核、没被标记、在有效期内的，自己的个人记忆，以及被授权可读的同事的个人记忆。
管理员角色的令牌看全库有效记忆（含待审，不含已驳回和已过期）。不经过 MCP 工具，不写任何东西。
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

from linkeemem.admin_data import _audience_of, _columns, _device_info, _layer_expr, _object, _person_expr, memory_database
from linkeemem.memory_port import _open_perspectives

ROUTES = ("/member/me", "/member/overview", "/member/memories", "/member/memory")
MAX_ROWS = 5000
MAX_LIMIT = 500
EXPIRING_DAYS = 30
TREND_DAYS = 90
TOP_RECALLED = 8
RECENT = 8
EXPIRING = 10


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def _day(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d")


def read(auth: Any, store: Any, route: str, query: dict[str, list[str]] | None, now: float | None = None) -> dict[str, Any]:
    """按路由返回成员视图的数据。workspace 取自令牌，不读调用参数。"""
    if route not in ROUTES:
        raise ValueError("没有这个接口")
    if auth.role == "ingestor":
        raise PermissionError("这个身份不能查看记忆")
    now = time.time() if now is None else float(now)
    items = visible_memories(auth, store, now)
    if route == "/member/me":
        return identity(auth, store, len(items))
    if route == "/member/overview":
        return overview(auth, store, items, now)
    if route == "/member/memories":
        return list_memories(auth, items, query)
    item_id = _text(query, "id")
    for item in items:
        if item["id"] == item_id:
            return {"item": item}
    raise ValueError("没有这条记忆，或者你没有权限查看")


def identity(auth: Any, store: Any, visible: int) -> dict[str, Any]:
    readable = list(store.readable(auth.workspace, auth.person)) if auth.role == "member" else []
    return {
        "mode": auth.role,
        "workspace": auth.workspace,
        "person": auth.person,
        "readable": readable,
        "visible": visible,
    }


def visible_memories(auth: Any, store: Any, now: float) -> list[dict[str, Any]]:
    """这个身份能看到的所有有效记忆，新的在前。"""
    database = memory_database(auth.workspace)
    if not database.exists():
        return []
    now_iso = _iso(now)
    connection = sqlite3.connect(database)
    try:
        columns = _columns(connection)
        person_expr = _person_expr(columns)
        layer_expr = _layer_expr(columns)
        recall_expr = "COALESCE(recall_count, 0)" if "recall_count" in columns else "0"
        last_expr = "last_recalled_at" if "last_recalled_at" in columns else "NULL"
        updated_expr = "updated_at" if "updated_at" in columns else "created_at"
        occurred_expr = "occurred_at" if "occurred_at" in columns else "NULL"
        clauses = ["status = 'active'"]
        params: list[Any] = []
        team_ok = (
            f"({layer_expr} = 'team' AND COALESCE(json_extract(metadata, '$.reviewStatus'), '') NOT IN ('pending', 'rejected') "
            "AND COALESCE(json_array_length(json_extract(metadata, '$.flags')), 0) = 0)"
        )
        if auth.role == "admin":
            clauses.append("COALESCE(json_extract(metadata, '$.reviewStatus'), '') <> 'rejected'")
        elif auth.role == "team_bot":
            clauses.append(team_ok)
        elif auth.role == "member":
            persons = [auth.person, *store.readable(auth.workspace, auth.person)]
            marks = ",".join("?" for _ in persons)
            clauses.append(
                f"({team_ok} OR ({layer_expr} = 'member' AND {person_expr} IN ({marks})))"
            )
            params.extend(persons)
        else:
            return []
        clauses.append(
            "NOT (COALESCE(json_extract(metadata, '$.validTo'), '') <> '' AND json_extract(metadata, '$.validTo') <= ?)"
        )
        params.append(now_iso)
        clauses.append(
            "NOT (COALESCE(json_extract(metadata, '$.validFrom'), '') <> '' AND json_extract(metadata, '$.validFrom') > ?)"
        )
        params.append(now_iso)
        rows = connection.execute(
            f"""
            SELECT id, kind, content, metadata, created_at, {updated_expr}, {occurred_expr}, {recall_expr}, {last_expr},
                   {person_expr}, {layer_expr}
            FROM memory_v2
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE({occurred_expr}, created_at) DESC, created_at DESC
            LIMIT ?
            """,
            (*params, MAX_ROWS),
        ).fetchall()
    finally:
        connection.close()
    items = []
    for item_id, kind, content, raw_meta, created_at, updated_at, occurred_at, recalls, last_recall, person, layer in rows:
        metadata = _object(raw_meta)
        audience = _audience_of(metadata)
        if (
            str(layer or "member") == "team"
            and auth.role == "member"
            and (audience["persons"] or audience["groups"])
            and auth.person not in audience["persons"]
            and not (set(auth.groups) & set(audience["groups"]))
        ):
            # 这条团队记忆只面向某些人或某些小组，当前成员不在范围内。
            continue
        confirmations = metadata.get("confirmations") if isinstance(metadata.get("confirmations"), list) else []
        item: dict[str, Any] = {
            "id": str(item_id),
            "kind": str(kind or "fact"),
            "layer": str(layer or "member"),
            "person": str(person or metadata.get("person") or metadata.get("agent") or ""),
            "agent": str(metadata.get("agent") or ""),
            "origin": str(metadata.get("origin") or "agent"),
            "reviewStatus": str(metadata.get("reviewStatus") or ""),
            "content": str(content or ""),
            "createdAt": created_at,
            "updatedAt": updated_at,
            "occurredAt": str(metadata.get("occurredAt") or (occurred_at or "")),
            "validFrom": str(metadata.get("validFrom") or ""),
            "validTo": str(metadata.get("validTo") or ""),
            "supersedes": str(metadata.get("supersedes") or ""),
            "recallCount": int(recalls or 0),
            "lastRecalledAt": last_recall,
            "sourceCount": len(metadata.get("sourceIds") or []) if isinstance(metadata.get("sourceIds"), list) else 0,
            "confirmCount": len({str(c.get("person") or "") for c in confirmations if isinstance(c, dict) and str(c.get("person") or "")}),
            "perspectives": _open_perspectives(metadata),
        }
        if audience["persons"] or audience["groups"]:
            item["audience"] = audience
        dev = _device_info(metadata)
        if dev is not None:
            item["device"] = dev
        items.append(item)
    return items


def overview(auth: Any, store: Any, items: list[dict[str, Any]], now: float) -> dict[str, Any]:
    """仪表盘用的汇总：分布、趋势、召回排行、即将过期和最近写入。"""
    by_kind: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    by_person: dict[tuple[str, str], int] = {}
    days: dict[str, int] = {}
    since_day = _day(now - (TREND_DAYS - 1) * 86400)
    mine = team = others = 0
    recent_30 = 0
    for item in items:
        kind = item["kind"]
        by_kind[kind] = by_kind.get(kind, 0) + 1
        origin = item["origin"]
        by_origin[origin] = by_origin.get(origin, 0) + 1
        key = (item["person"], item["layer"])
        by_person[key] = by_person.get(key, 0) + 1
        if item["layer"] == "team":
            team += 1
        elif item["person"] == auth.person:
            mine += 1
        else:
            others += 1
        created = float(item["createdAt"] or 0)
        if created >= now - 30 * 86400:
            recent_30 += 1
        if created:
            day = _day(created)
            if day >= since_day:
                days[day] = days.get(day, 0) + 1
    trend = []
    for offset in range(TREND_DAYS - 1, -1, -1):
        day = _day(now - offset * 86400)
        trend.append({"day": day, "count": days.get(day, 0)})
    people = [
        {"person": person, "layer": layer, "count": count}
        for (person, layer), count in sorted(by_person.items(), key=lambda pair: (-pair[1], pair[0][0]))[:12]
    ]
    soon_limit = _iso(now + EXPIRING_DAYS * 86400)
    now_iso = _iso(now)
    expiring = sorted(
        (item for item in items if item["validTo"] and now_iso < item["validTo"] <= soon_limit),
        key=lambda item: item["validTo"],
    )[:EXPIRING]
    top_recalled = sorted(items, key=lambda item: (-item["recallCount"], -float(item["lastRecalledAt"] or 0)))[:TOP_RECALLED]
    recent = sorted(items, key=lambda item: -float(item["createdAt"] or 0))[:RECENT]
    return {
        "mode": auth.role,
        "workspace": auth.workspace,
        "person": auth.person,
        "readable": list(store.readable(auth.workspace, auth.person)) if auth.role == "member" else [],
        "generatedAt": now,
        "total": len(items),
        "layers": {"team": team, "mine": mine, "others": others},
        "recent30": recent_30,
        "byKind": by_kind,
        "byOrigin": by_origin,
        "byPerson": people,
        "trend": trend,
        "topRecalled": [_summary(item) for item in top_recalled],
        "expiring": [_summary(item) for item in expiring],
        "recent": [_summary(item) for item in recent],
    }


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item["id"],
        "kind": item["kind"],
        "layer": item["layer"],
        "person": item["person"],
        "excerpt": item["content"].replace("\n", " ")[:160],
        "recallCount": item["recallCount"],
        "lastRecalledAt": item["lastRecalledAt"],
        "createdAt": item["createdAt"],
        "validTo": item["validTo"],
        "audience": item.get("audience"),
        "perspectiveCount": len(item.get("perspectives") or []),
    }


def list_memories(auth: Any, items: list[dict[str, Any]], query: dict[str, list[str]] | None) -> dict[str, Any]:
    """按筛选条件列出可见记忆。q 在正文里做包含匹配；kind、layer、person 精确匹配。"""
    kind = _text(query, "kind")
    layer = _text(query, "layer")
    person = _text(query, "person")
    needle = _text(query, "q").lower()
    sort = _text(query, "sort") or "created"
    limit = _count(query, "limit", 100)
    offset = _count(query, "offset", 0)
    chosen = []
    for item in items:
        if kind and item["kind"] != kind:
            continue
        if layer and item["layer"] != layer:
            continue
        if person and item["person"] != person:
            continue
        if needle and needle not in item["content"].lower():
            continue
        chosen.append(item)
    if sort == "updated":
        chosen.sort(key=lambda item: -float(item["updatedAt"] or 0))
    elif sort == "recall":
        chosen.sort(key=lambda item: (-item["recallCount"], -float(item["lastRecalledAt"] or 0)))
    else:
        chosen.sort(key=lambda item: -float(item["createdAt"] or 0))
    page = chosen[offset:offset + limit]
    return {
        "total": len(chosen),
        "offset": offset,
        "limit": limit,
        "items": [
            {**_summary(item), "validFrom": item["validFrom"], "origin": item["origin"],
             "sourceCount": item["sourceCount"], "reviewStatus": item["reviewStatus"],
             "confirmCount": item["confirmCount"]}
            for item in page
        ],
    }


def _text(query: dict[str, list[str]] | None, key: str) -> str:
    values = (query or {}).get(key) or []
    return str(values[0]).strip() if values else ""


def _count(query: dict[str, list[str]] | None, key: str, default: int) -> int:
    raw = _text(query, key)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if key == "limit":
        return max(1, min(value, MAX_LIMIT))
    return max(0, value)
