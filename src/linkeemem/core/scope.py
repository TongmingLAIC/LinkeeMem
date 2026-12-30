"""可见范围对象：把筛选字典变成结构化条件，再按方言生成 SQL。

调用方只构造 Scope 并交给存储后端；目前 SQLite 直接在进程内执行生成的 SQL。
"""
from __future__ import annotations

from typing import Any

from .dialect import SQLITE, SqlDialect


def _in(column: str, values: list | tuple, bind: list, placeholder: str = "?") -> str:
    """列名均由本模块给定。明确给空集合时不放宽条件。"""
    if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
        raise ValueError("筛选范围需要字符串数组")
    if not values:
        return "0"
    bind.extend(values)
    return f"{column} IN ({','.join(placeholder for _ in values)})"


def _access(filters: dict, owner: str, kind: str, bind: list, p: str = "?") -> list[str]:
    """项目限制与个人授权取交集。团队机器人只传 include_team，没有成员列表。"""
    clauses = []
    projects = filters.get("projects")
    if projects is not None:
        clauses.append(_in(f"{owner}.project", projects, bind, p))
    people = filters.get("member_persons")
    grants = filters.get("member_scopes")
    team = filters.get("include_team") is True
    if people is None and grants is None and not team:
        return clauses
    allowed = [f"{owner}.layer='team'"] if team else []
    if people is not None:
        names = _in(f"{owner}.person", people, bind, p)
        allowed.append(f"({owner}.layer='member' AND {owner}.person<>'' AND {names})")
    for person, grant in (grants or {}).items():
        if not person or not isinstance(grant, dict):
            continue
        checks = [f"{owner}.layer='member'", f"{owner}.person={p}"]
        bind.append(person)
        for key, column in (("projects", f"{owner}.project"), ("kinds", kind)):
            if grant.get(key):
                checks.append(_in(column, grant[key], bind, p))
        allowed.append("(" + " AND ".join(checks) + ")")
    clauses.append("(" + " OR ".join(allowed) + ")" if allowed else "0")
    return clauses


class Scope:
    """一次查询的可见范围：归属、项目、时效、时间窗与设备等筛选条件。"""

    def __init__(self, filters: dict[str, Any], *, segment: bool = False) -> None:
        self.filters = filters
        self.segment = segment

    def sql(self, dialect: SqlDialect = SQLITE) -> tuple[str, list]:
        """记忆用 m，片段用 s JOIN sources src。"""
        return build_where(self.filters, segment=self.segment, dialect=dialect)


def build_where(filters: dict, *, segment: bool = False, dialect: SqlDialect = SQLITE) -> tuple[str, list]:
    p = dialect.placeholder
    owner = "src" if segment else "m"
    kind = "s.kind" if segment else "m.public_kind"
    bind: list[Any] = []
    clauses = _access(filters, owner, kind, bind, p)
    session = filters.get("sessionKey") or filters.get("session_id") or filters.get("session_key")
    scopes = filters.get("scope_filter")
    if scopes is None:
        scopes = ["profile", "global", "session"]
    if not isinstance(scopes, (tuple, list)) or any(s not in ("profile", "global", "session") for s in scopes):
        raise ValueError("scope_filter 只支持 profile、global、session")
    if segment:
        clauses.extend([
            "s.status='active' AND s.archived_at=''",
            f"(s.expires_at='' OR {dialect.time_after_now('s.expires_at')})",
            "(coalesce(json_extract(s.meta,'$.checkpoint'),0)<>1 "
            f"OR (src.layer='member' AND src.person<>'' AND src.person={p}))",
        ])
        bind.append(filters.get("owner") or "")
        if "profile" not in scopes:
            clauses.append("0")
        if session:
            clauses.append(f"src.session_key={p}")
            bind.append(session)
        sources = filters.get("source_type")
        if sources is not None:
            clauses.append(_in("s.kind", [sources] if isinstance(sources, str) else sources, bind, p))
        time_col = "coalesce(nullif(s.occurred_at,''),s.created_at)"
    else:
        as_of = filters.get("as_of")
        if isinstance(as_of, str) and as_of:
            # 按过去某个时刻看：当时有效的版本（含后来被取代的）都算，之后才生效的不算。
            clauses.extend([
                "m.status IN ('active','superseded') AND m.archived_at=''",
                dialect.time_lte("coalesce(nullif(m.valid_from,''),m.recorded_at)", p),
                f"(m.valid_to='' OR {dialect.time_gt('m.valid_to', p)})",
            ])
            bind.extend([as_of, as_of])
        else:
            clauses.extend(["m.status='active' AND m.archived_at=''",
                            f"(m.valid_to='' OR {dialect.time_after_now('m.valid_to')})"])
        scope = _in("m.scope", [s for s in scopes if s != "session"], bind, p)
        if "session" in scopes and session:
            scope = f"({scope} OR (m.scope='session' AND m.session_id={p}))"
            bind.append(session)
        clauses.append(scope)
        time_col = "coalesce(nullif(m.occurred_at,''),m.recorded_at)"
    kinds = filters.get("kinds")
    if kinds and not (segment and "record" in kinds):
        clauses.append(_in(kind, kinds, bind, p))
    if filters.get("origins"):
        clauses.append(_in("'import'" if segment else "m.origin", filters["origins"], bind, p))
    for field in ("layer", "person"):
        if filters.get(field):
            clauses.append(f"{owner}.{field}={p}")
            bind.append(filters[field])
    if filters.get("section") == "member":
        clauses.append(f"{owner}.layer='member' AND {owner}.person<>'' AND {owner}.person={p}")
        bind.append(filters.get("owner") or "")
    elif filters.get("section") == "team":
        clauses.append(f"{owner}.layer='team'")
    device = filters.get("device_id")
    if device:
        if segment:
            clauses.append(f"src.device_id={p}")
            bind.append(device)
        else:
            # 历史记忆未绑定设备时，设备名曾记在 agent 或 person 中。
            device_id = dialect.json_extract("m.metadata", "$.device.id")
            agent = dialect.json_extract("m.metadata", "$.agent")
            clauses.append(
                f"({device_id}={p} OR "
                f"(coalesce({device_id},'')='' AND "
                f"({agent}={p} OR m.person={p})))"
            )
            bind.extend([device, device, device])
    if filters.get("device_type"):
        clauses.append(f"src.device_type={p}" if segment
                       else f"{dialect.json_extract('m.metadata', '$.device.type')}={p}")
        bind.append(filters["device_type"])
    between = filters.get("between")
    if between is not None:
        if not isinstance(between, (tuple, list)) or len(between) != 2 or not all(isinstance(t, str) for t in between):
            raise ValueError("between 需要两个 UTC 时间")
        if segment:
            clauses.append(dialect.time_between(time_col))
        else:
            # 长期有效的偏好、规则和技能，以及没有发生时间的稳定事实，不按时间窗筛掉。
            clauses.append(
                f"((m.kind IN ('preference','rule','procedure') AND m.valid_to='') "
                f"OR (m.kind='fact' AND m.occurred_at='' AND m.valid_to='') "
                f"OR {dialect.time_between(time_col)})")
        bind.extend(between)
    return " AND ".join(clauses), bind
