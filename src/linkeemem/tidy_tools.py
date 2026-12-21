"""整理 MCP 工具和管理端路由，所有范围都来自当前身份。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .http_transport import HttpResponse, HttpTransport
    from .server import Server

from . import tidy
from .auth import AuthError, _profile_name, current_access, current_auth, visible_projects
from .record_tools import TEXT, STRINGS, owner, tool, visibility

TOOLS = {
    item["name"]: item
    for item in (
        tool("conflict_list", "想知道哪些记忆互相矛盾时，查看待处理的冲突单。默认 status=open。本人可查自己的建议，管理员可查本库。", {"status": TEXT}, []),
        tool(
            "conflict_resolve",
            "用户已确认如何处理本人的个人层冲突时，按冲突单 id 提交裁决。保留一方用 pick 和 winner，合并用 merge 和 content，区分范围用 scope 和 scopes，忽略用 dismiss，撤回用 undo。",
            {"id": TEXT, "action": TEXT, "winner": TEXT, "content": TEXT, "scopes": {"type": "object"}},
            ["id", "action"],
        ),
        tool(
            "memory_forget_topic",
            "用户要忘掉整个主题时，先传 query 预览本人相关记忆和记录。展示清单，等用户选定，再带原 query、选定的 ids、一次性 confirm_token 和 dry_run=false 归档。确认码五分钟有效。",
            {"query": TEXT, "dry_run": {"type": "boolean"}, "confirm_token": TEXT, "ids": STRINGS},
            ["query"],
        ),
    )
}


def _core_call(app: Server, name: str, args: dict) -> dict:
    profile = app.memory.profile
    auth = current_auth.get()
    person = auth.person if auth else owner()
    projects = visible_projects(auth, current_access.get())
    plane = app.plane
    if name == "memory_forget_topic":
        dry = args.get("dry_run", True)
        allowed = visibility(profile, args)
        if allowed is None:
            raise PermissionError("请使用有权访问当前库的本人令牌。")
        result = plane.forget_topic(
            profile, person, str(args.get("query") or ""), dry_run=dry is not False,
            confirm_token=str(args.get("confirm_token") or ""), ids=args.get("ids"), visibility=allowed)
        if type(dry) is not bool:
            result["note"] = "dry_run 需要布尔值，本次仅预演。"
        return result
    if name == "conflict_list":
        return plane.tidy_list(
            profile, kind="conflict", status=args.get("status") or "open",
            person=None if auth and auth.role == "admin" else person, projects=projects)
    if auth and auth.role != "member":
        raise ValueError("请使用本人令牌处理个人冲突。")
    return plane.tidy_decide(
        profile, str(args.get("id") or ""), str(args.get("action") or ""), actor=person, person=person,
        winner=args.get("winner", ""), content=args.get("content", ""), scopes=args.get("scopes"),
        required_kind="conflict", projects=projects)


def call(app: Server, name: str, args: dict) -> dict:
    from . import lifecycle

    if getattr(app, "core_mode", False):
        return _core_call(app, name, args)
    profile = app.memory.profile
    auth = current_auth.get()
    person = auth.person if auth else owner()
    projects = visible_projects(auth, current_access.get())
    if name == "memory_forget_topic":
        dry = args.get("dry_run", True)
        allowed = visibility(profile, args)
        if allowed is None:
            raise PermissionError("请使用有权访问当前库的本人令牌。")
        result = lifecycle.forget_topic(
            profile,
            person,
            str(args.get("query") or ""),
            dry_run=dry is not False,
            confirm_token=str(args.get("confirm_token") or ""),
            ids=args.get("ids"),
            visibility=allowed,
        )
        if type(dry) is not bool:
            result["note"] = "dry_run 需要布尔值，本次仅预演。"
        return result
    if name == "conflict_list":
        result = tidy.list_proposals(
            profile,
            kind="conflict",
            status=args.get("status") or "open",
            person=None if auth and auth.role == "admin" else person,
            projects=projects,
        )
        return result
    if auth and auth.role != "member":
        raise ValueError("请使用本人令牌处理个人冲突。")
    return tidy.decide(
        profile,
        str(args.get("id") or ""),
        str(args.get("action") or ""),
        actor=person,
        person=person,
        winner=args.get("winner", ""),
        content=args.get("content", ""),
        scopes=args.get("scopes"),
        required_kind="conflict",
        projects=projects,
    )


READ = {
    "/admin/tidy/status",
    "/admin/tidy/proposals",
    "/admin/conflict",
    "/admin/conflicts",
    "/admin/conflicts/stats",
    "/admin/departures/export",
}
WRITE = {
    "/admin/tidy/run",
    "/admin/tidy/proposals/apply",
    "/admin/tidy/proposals/undo",
    "/admin/tidy/proposals/dismiss",
    "/admin/conflicts/resolve",
    "/admin/conflicts/undo",
    "/admin/conflicts/dismiss",
    "/admin/departures",
    "/admin/departures/transfer",
    "/admin/departures/purge",
}


def admin(
    transport: HttpTransport,
    method: str,
    route: str,
    headers: dict[str, str],
    raw: bytes,
    origin: str,
    query: dict[str, list[str]] | None,
) -> HttpResponse:
    from .http_transport import HttpResponse, _json_object, _query_text
    from . import lifecycle

    personal = transport.gate is None
    if personal and route.startswith("/admin/departures"):
        return transport._json(404, {"error": "not found"}, origin)
    if method != ("GET" if route in READ else "POST"):
        return transport._json(405, {"error": "method not allowed"}, origin)
    auth = None
    header = headers.get("authorization", "")
    if not transport._admin_ok(header):
        if not transport.gate or not route.startswith("/admin/conflict"):
            return transport._json(401, {"error": "unauthorized"}, origin)
        scheme, _, token = header.partition(" ")
        try:
            if scheme.lower() != "bearer":
                raise AuthError("需要 Bearer 凭据")
            auth = transport.gate.verify(token)
        except AuthError:
            return transport._json(401, {"error": "unauthorized"}, origin)
        if auth.role not in {"member", "admin"} or not auth.allows(
            "conflict_list" if method == "GET" else "conflict_resolve"
        ):
            return transport._json(403, {"error": "权限不足"}, origin)
    data = _json_object(raw) if method == "POST" else {k: _query_text(query, k) for k in (query or {})}
    if not isinstance(data, dict):
        return transport._json(400, {"error": "请提交 JSON 对象"}, origin)
    profile = (
        transport.server.profile
        if personal
        else str(data.get("workspace") or (auth.workspace if auth else transport.server.profile))
    )
    if not _profile_name(profile):
        return transport._json(400, {"error": "请提供有效的 workspace 库名"}, origin)
    if auth and auth.workspace != profile:
        return transport._json(403, {"error": "库不在令牌范围内"}, origin)
    person = project = None
    actor = auth.person if auth else "admin"
    if auth and auth.role != "admin":
        project = str(data.get("project") or auth.proj or "")
        if project and transport.gate.store.projects(profile).get(project, {}).get("owner") == actor:
            if auth.proj and auth.proj != project:
                return transport._json(403, {"error": "项目不在令牌范围内"}, origin)
        else:
            person, project = actor, None
    if personal and route not in ("/admin/tidy/status", "/admin/tidy/run"):
        from .device import default_personal_owner

        person = default_personal_owner(has_device=True)
        actor = person
    if auth and auth.role != "admin" and route == "/admin/conflicts/stats":
        return transport._json(403, {"error": "库统计需要管理员身份"}, origin)
    projects = visible_projects(auth, transport.gate.store if transport.gate else None)
    scopes = {"person": person, "project": project, "projects": projects}
    id = str(data.get("id") or "")
    ctx = current_auth.set(auth)
    acl = current_access.set(transport.gate.store if transport.gate else None)
    try:
        if getattr(transport.server, "core_mode", False):
            plane = transport.server.plane
            if route == "/admin/tidy/status":
                result = plane.tidy_status(profile)
            elif route == "/admin/tidy/run":
                result = transport.server.tidy.request_run(profile)
            elif route == "/admin/conflicts/stats":
                result = plane.tidy_stats(profile, person=person)
            elif route in {"/admin/tidy/proposals", "/admin/conflicts"}:
                conflicts = route == "/admin/conflicts"
                result = plane.tidy_list(
                    profile, kind="conflict" if conflicts else data.get("kind", ""),
                    status=data.get("status") or "open", **scopes,
                    filter_project=data.get("project", ""), layer=data.get("layer", ""),
                    detector=data.get("detector", ""), memory_kind=data.get("kind", "") if conflicts else "",
                    limit=data.get("limit") or 200, sort=data.get("sort", "age"), cursor=data.get("cursor"))
            elif route == "/admin/conflict":
                result = plane.tidy_detail(profile, id, **scopes, required_kind="conflict")
            elif route.startswith(("/admin/tidy/proposals/", "/admin/conflicts/")):
                action = route.rsplit("/", 1)[-1]
                if action in ("apply", "resolve"):
                    action = data.get("action") or action
                result = plane.tidy_decide(
                    profile, id, action, actor=actor, **scopes, winner=data.get("winner", ""),
                    content=data.get("content", ""), scopes=data.get("scopes"), to=data.get("to", ""),
                    required_kind="conflict" if route.startswith("/admin/conflicts/") else "")
            elif route == "/admin/departures":
                result = plane.depart(profile, str(data.get("person") or ""))
            elif route == "/admin/departures/export":
                content = plane.export_departure(profile, str(data.get("person") or ""))
                return HttpResponse(200, {**transport._cors(origin),
                                          "Content-Type": "application/x-ndjson; charset=utf-8"},
                                    content.encode("utf-8"))
            elif route == "/admin/departures/transfer":
                result = plane.transfer_departure(profile, str(data.get("person") or ""), str(data.get("to") or ""))
            else:
                result = plane.purge_departure(profile, str(data.get("person") or ""))
            return transport._json(200, result, origin)
        if route == "/admin/tidy/status":
            result = tidy.status(profile)
        elif route == "/admin/tidy/run":
            result = transport.server.tidy.request_run(profile)
        elif route == "/admin/conflicts/stats":
            result = tidy.stats(profile, person=person)
        elif route in {"/admin/tidy/proposals", "/admin/conflicts"}:
            conflicts = route == "/admin/conflicts"
            result = tidy.list_proposals(
                profile,
                kind="conflict" if conflicts else data.get("kind", ""),
                status=data.get("status") or "open",
                **scopes,
                filter_project=data.get("project", ""),
                layer=data.get("layer", ""),
                detector=data.get("detector", ""),
                memory_kind=data.get("kind", "") if conflicts else "",
                limit=data.get("limit") or 200,
                sort=data.get("sort", "age"),
                cursor=data.get("cursor"),
            )
        elif route == "/admin/conflict":
            result = tidy.detail(profile, id, **scopes, required_kind="conflict", reader=actor)
        elif route.startswith(("/admin/tidy/proposals/", "/admin/conflicts/")):
            action = route.rsplit("/", 1)[-1]
            if action in ("apply", "resolve"):
                action = data.get("action") or action
            result = tidy.decide(
                profile,
                id,
                action,
                actor=actor,
                **scopes,
                winner=data.get("winner", ""),
                content=data.get("content", ""),
                scopes=data.get("scopes"),
                to=data.get("to", ""),
                required_kind="conflict" if route.startswith("/admin/conflicts/") else "",
            )
        elif route == "/admin/departures":
            result = lifecycle.depart(profile, str(data.get("person") or ""), access=transport.gate.store)
        elif route == "/admin/departures/export":
            content = lifecycle.export_departure(profile, str(data.get("person") or ""))
            return HttpResponse(
                200,
                {**transport._cors(origin), "Content-Type": "application/x-ndjson; charset=utf-8"},
                content.encode("utf-8"),
            )
        elif route == "/admin/departures/transfer":
            result = lifecycle.transfer(profile, str(data.get("person") or ""), str(data.get("to") or ""))
        else:
            result = lifecycle.purge_departure(profile, str(data.get("person") or ""))
        return transport._json(200, result, origin)
    except (ValueError, TypeError, PermissionError) as exc:
        return transport._json(403 if isinstance(exc, PermissionError) else 400, {"error": str(exc)}, origin)
    finally:
        current_access.reset(acl)
        current_auth.reset(ctx)
