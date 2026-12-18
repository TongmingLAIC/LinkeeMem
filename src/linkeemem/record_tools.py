"""记录、交接点和共享工具的参数与身份上下文。"""
from __future__ import annotations

from typing import Any

from . import events, handoff, proposals, records
from .auth import current_access, current_auth, current_project, project_filter, stamp_save, visible_to
from .device import current_device
from .memory_port import _resolve_owner, current_agent
from .settings_store import library_setting

TEXT = {"type": "string"}
STRINGS = {"type": "array", "items": TEXT}
TIME = {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": ["string", "number"]}}
SELECTION = {"oneOf": [TEXT, STRINGS]}
EVIDENCE = {"type": "array", "items": {"type": "object", "properties": {
    "source_kind": TEXT, "source_ref": TEXT, "locator": TEXT}, "required": ["source_kind", "source_ref"]}}


def tool(name: str, description: str, properties: dict, required: list) -> dict:
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False}}


TOOLS = {item["name"]: item for item in [
    tool("records_ingest", "批量接入系统记录、对话或操作轨迹。重复记录返回已有编号。", {
        "records": {"type": "array", "items": {"type": "object", "properties": {
            "id": TEXT, "type": TEXT, "timestamp": {"type": ["string", "number"]},
            "data": {"type": "object"}, "anchors": {"type": "array", "items": {"type": "object"}}},
            "required": ["type", "timestamp", "data"]}}, "person": TEXT, "project": TEXT,
        "device": {"type": "object"}, "session_key": TEXT}, ["records"]),
    tool("records_search", "按内容、时间和来源查找可见的原始记录。", {
        "query": TEXT, "top_k": {"type": "integer"}, "person": TEXT, "project": SELECTION,
        "between": TIME, "source_type": SELECTION, "include": STRINGS}, ["query"]),
    tool("event_read", "按单号、事件编号或时间段读取可见事件成员。", {
        "key": TEXT, "id": TEXT, "between": TIME, "limit": {"type": "integer"}, "cursor": TEXT,
        "card": {"type": "boolean"}, "project": SELECTION}, []),
    tool("session_checkpoint", "为本人当前会话保存交接要点，下次简报可读。", {
        "session_key": TEXT, "note": TEXT, "items": {"type": "array", "items": {"type": "object"}},
        "project": TEXT}, ["session_key", "note"]),
    tool("memory_share", "把本人的一条有效记忆提交给团队共享。", {"id": TEXT, "note": TEXT}, ["id"]),
]}


def owner(requested: str = "") -> str:
    return _resolve_owner(requested, current_device.get(), current_agent.get())[0]


def visibility(profile: str, args: dict) -> dict | None:
    auth, access = current_auth.get(), current_access.get()
    if auth is not None and access is None:
        return None
    allowed = visible_to(auth, access) if auth is not None else {}
    if allowed is None:
        return None
    requested = args.get("project")
    if requested is None and current_project.get() and library_setting(profile, "recall.project_default", "current") == "all":
        requested = "*"
    return {**allowed, "projects": project_filter(requested, allowed.get("projects"))}


def search(profile: str, args: dict, limit: int) -> dict:
    allowed = visibility(profile, args)
    if allowed is None:
        return {"results": [], "hasMore": False, **({"events": []} if "events" in (args.get("include") or []) else {})}
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("请提供要查的 query")
    page = records.search(profile, query, top_k=limit, visibility=allowed,
                          person=str(args.get("person") or ""), layer=str(args.get("layer") or ""),
                          source_type=args.get("source_type"), between=args.get("between"),
                          device_id=str(args.get("device") or ""), device_type=str(args.get("deviceType") or ""))
    if isinstance(args.get("include"), list) and "events" in args["include"]:
        page["events"] = events.block(profile, query, page["results"], visibility=allowed,
                                     person=str(args.get("person") or ""), layer=str(args.get("layer") or ""))
    auth = current_auth.get()
    if auth and auth.role == "admin":
        from .engine.capabilities.hooks.audit import audit_private
        audit_private(profile, auth.person, "records_search", page["results"])
    return page


def call(app: Any, name: str, args: dict) -> dict:
    from .server import _count
    profile = app.memory.profile
    if name == "event_read":
        allowed = visibility(profile, args)
        if allowed is None:
            return {"events": [], "cursor": None}
        limit, note = _count(args, "limit", 50, 200)
        page = events.read(profile, id=args.get("id"), key=args.get("key"), between=args.get("between"),
                           cursor=args.get("cursor"), limit=limit, visibility=allowed)
        if args.get("card") is True:
            from . import event_cards
            for event in page["events"]:
                if not event.get("card") and event["members"]:
                    request = event_cards.host_request(event["members"])
                    if request:
                        event.update(request)
                        page.update(request)
                        break
        auth = current_auth.get()
        if auth and auth.role == "admin":
            from .engine.capabilities.hooks.audit import audit_private
            audit_private(profile, auth.person, name, page["events"])
        if note:
            page["note"] = note
        return page
    if name == "records_search":
        limit, note = _count(args, "top_k", 20, 100)
        answer = search(profile, args, limit)
        if note:
            answer["note"] = note
        return {**answer, "profile": profile, "count": len(answer["results"]), "topK": limit}
    key = str(args.get("session_key") or "")
    if name == "session_checkpoint":
        return handoff.checkpoint(profile, owner(), key, args.get("note"), args.get("items"), current_project.get())
    if name == "memory_share":
        return proposals.share(profile, owner(), str(args.get("id") or ""), str(args.get("note") or ""))
    auth = current_auth.get()
    stamped = stamp_save(auth, args) if auth else args
    person = owner(str(stamped.get("person") or ""))
    device = current_device.get()
    def queue(messages: list[dict]) -> None:
        app.evolution.ingest(session_key=app._scoped_session(key, person), agent_id=app._pool(),
                             messages=messages, source="trajectory")
    return records.ingest(profile, args.get("records"), person=person, project=current_project.get(),
                          device=device.to_public() if device else {}, agent=current_agent.get(),
                          session_key=key, on_trajectory=queue if key else None)
