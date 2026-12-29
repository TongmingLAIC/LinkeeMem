"""把同一套 MCP 工具暴露成 Streamable HTTP，另外带上内置页面和管理接口。"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from filelock import FileLock

from linkeemem.auth import PROFILE_RE, AccessGate, AuthContext, AuthError, auth_configured, current_access, current_auth
from linkeemem.paths import product_root
from linkeemem.server import INSTRUCTIONS, Server

try:
    ENGINE_VERSION = version("linkeemem")
except PackageNotFoundError:
    ENGINE_VERSION = "0.4.0"

MAX_BODY = 8 * 1024 * 1024
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_HEADER_NAMES = {
    "content-type": "Content-Type",
    "mcp-session-id": "Mcp-Session-Id",
    "www-authenticate": "WWW-Authenticate",
}
CONSOLE_DIR = Path(__file__).resolve().parent / "console"
# 页面只有这五个地址，按名字取文件，不按路径拼。
CONSOLE_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/console": ("index.html", "text/html; charset=utf-8"),
    "/console/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/console/graph.js": ("graph.js", "text/javascript; charset=utf-8"),
    "/console/app.css": ("app.css", "text/css; charset=utf-8"),
}
# 页面不带任何数据，脚本和样式都只从本站加载；数据由页面带着令牌去 /admin 取。
CONSOLE_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes = b""


@dataclass
class HttpTransport:
    server: Server
    token: str
    allowed_origins: set[str] = field(default_factory=set)
    gate: AccessGate | None = None
    # stdio 进程顺带开的本机监听只给页面用，不提供 /mcp。
    allow_mcp: bool = True
    console_dir: Path = CONSOLE_DIR
    _bridge: "_ProtocolBridge | None" = field(init=False, repr=False)
    instance: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.console_dir = Path(self.console_dir)
        if self.gate is not None:
            if self.server.gateway.enabled:
                from linkeemem.gateway import Gateway
                self.server.gateway.close()
                self.server.gateway = Gateway.load(team_mode=True)
            self.server.evolution.access_store = self.gate.store
        self._bridge = _ProtocolBridge(self.server) if self.allow_mcp else None
        self.instance = instance_id(self.server.profile, self.gate is not None)

    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        header_map = {str(key).lower(): value for key, value in headers.items()}
        parsed = urlparse(path)
        route = parsed.path.rstrip("/") or "/"
        origin = header_map.get("origin", "").strip()
        if route == "/health" and method == "GET":
            if getattr(self.server, "core_mode", False):
                from linkeemem.memory_port import core_health
                return self._json(200, {
                    "ok": True, "instance": self.instance, "version": ENGINE_VERSION,
                    "gateway": self.server.gateway.health(), **core_health(),
                }, origin)
            from linkeemem.engine.capabilities.memory.providers import migrations
            return self._json(200, {
                "ok": True, "instance": self.instance, "version": ENGINE_VERSION,
                "fusion_version": migrations.FUSION_VERSION, "read_only_libraries": migrations.read_only_libraries(),
                "gateway": getattr(getattr(self.server, "gateway", None), "health", lambda: {
                    "enabled": False, "errors": [], "upstreams": {},
                })(),
            }, origin)
        if route.startswith("/admin"):
            return self._admin(method, route, header_map, body, origin, parse_qs(parsed.query))
        if route.startswith("/member"):
            return self._member(method, route, header_map, origin, parse_qs(parsed.query))
        if route == "/mcp" and not self.allow_mcp:
            return self._json(404, {"error": "not found"}, origin)
        if route in CONSOLE_FILES:
            return self._console(method, route)
        if route != "/mcp":
            return self._json(404, {"error": "not found"}, origin)
        if origin and not self._origin_allowed(origin):
            return self._json(403, {"error": "origin not allowed"}, origin)
        if method == "OPTIONS":
            return HttpResponse(204, self._cors(origin))
        auth = self._authenticate(header_map.get("authorization", ""))
        if auth is False:
            headers_out = self._cors(origin)
            headers_out["WWW-Authenticate"] = "Bearer"
            return self._json(401, {"error": "unauthorized"}, origin, headers_out)
        active = auth if isinstance(auth, AuthContext) else None
        auth_token = current_auth.set(active)
        access_token = current_access.set(self.gate.store if self.gate is not None and active is not None else None)
        try:
            if method == "POST":
                return self._post(header_map, body, origin)
            # 本服务只回 JSON，不提供服务端推送流：同步桥会把整个响应缓冲完才返回，跑不了不结束的 SSE 流。
            # GET 按规范回 405，客户端据此跳过推送流。不能转给协议桥：桥接层感知不到客户端断开，
            # SDK 的 SSE 断开监听会空转占满事件循环。
            if method == "GET":
                headers_out = self._cors(origin)
                headers_out["Allow"] = "POST, DELETE, OPTIONS"
                return self._json(405, {"error": "standalone SSE is not supported"}, origin, headers_out)
            if method == "DELETE":
                # 结束会话：SDK 是无状态的，没有会话可删；这里只清掉握手记录并确认。
                # 客户端之后带着旧会话编号再来也不会被拒绝，只是握手名要重新报。
                self._forget_handshake(header_map, active)
                return HttpResponse(200, self._cors(origin), b"")
            return self._json(405, {"error": "method not allowed"}, origin)
        finally:
            current_auth.reset(auth_token)
            current_access.reset(access_token)

    def _post(self, headers: dict[str, str], body: bytes, origin: str) -> HttpResponse:
        if media_type(headers.get("content-type", "")) != "application/json":
            return self._json(415, {"error": "content type must be application/json"}, origin)
        # 本服务只回 JSON。没带 Accept 的客户端按能收 JSON 处理，不再因为少了这个头就拒绝。
        if headers.get("accept", "").strip():
            accepted = accept_types(headers["accept"])
            if "*/*" in accepted or "application/*" in accepted:
                accepted.add("application/json")
            if "application/json" not in accepted:
                return self._json(406, {"error": "accept must include application/json"}, origin)
        else:
            headers = {**headers, "accept": "application/json"}
        # 请求体由外层 HTTP 服务读完后整体交进来，长度以实际读到的为准；
        # 分块传输（Transfer-Encoding: chunked）的请求没有 Content-Length，同样能收。
        if len(body) > MAX_BODY:
            return self._json(413, {"error": "body too large"}, origin)
        return self._forward("POST", headers, body, origin)

    def _forward(self, method: str, headers: dict[str, str], body: bytes, origin: str) -> HttpResponse:
        try:
            status, response_headers, payload = self._bridge.call(
                method,
                headers,
                body,
                current_auth.get(),
                current_access.get(),
            )
        except Exception as exc:
            print(f"LinkeeMem: {type(exc).__name__}: {exc}", file=sys.stderr)
            return self._json(500, {"error": "internal error"}, origin)
        extra = self._cors(origin)
        for key, value in response_headers:
            # 响应长度由外层按实际 body 统一设置；内层的 content-length 透传会形成重复头，
            # Node/undici 系客户端（如 MCP TypeScript SDK）会以 CONTENT_LENGTH_MISMATCH 拒绝
            if key.lower() == "content-length":
                continue
            extra[_HEADER_NAMES.get(key.lower(), key)] = value
        return HttpResponse(status, extra, payload)

    def _forget_handshake(self, headers: dict[str, str], auth: AuthContext | None) -> None:
        from linkeemem.mcp_adapter import SESSION_HEADER

        bridge = self._bridge
        if bridge is None:
            return
        session_id = str(headers.get(SESSION_HEADER) or "").strip()
        if session_id:
            bridge._handshakes.forget(session_id, str(getattr(auth, "jti", "") or ""))

    def _authenticate(self, header: str) -> AuthContext | None | bool:
        scheme, _, rest = header.strip().partition(" ")
        if scheme.lower() != "bearer" or not rest.strip():
            return False
        if self.gate is None:
            return None if hmac.compare_digest(rest.strip(), self.token) else False
        try:
            return self.gate.verify(rest.strip())
        except AuthError:
            return False

    def _member(
        self,
        method: str,
        route: str,
        headers: dict[str, str],
        origin: str,
        query: dict[str, list[str]] | None = None,
    ) -> HttpResponse:
        """成员登录页的数据接口：只接受团队令牌，按令牌里的身份只读。个人模式没有成员，返回 404。"""
        if self.gate is None:
            return self._json(404, {"error": "not found"}, origin)
        auth = self._authenticate(headers.get("authorization", ""))
        if not isinstance(auth, AuthContext):
            headers_out = self._cors(origin)
            headers_out["WWW-Authenticate"] = "Bearer"
            return self._json(401, {"error": "unauthorized"}, origin, headers_out)
        from linkeemem import member_views

        if route not in member_views.ROUTES:
            return self._json(404, {"error": "not found"}, origin)
        if method != "GET":
            return self._json(405, {"error": "method not allowed"}, origin)
        try:
            payload = member_views.read(auth, self.gate.store, route, query)
        except PermissionError as exc:
            return self._json(403, {"error": str(exc)}, origin)
        except ValueError as exc:
            return self._json(404, {"error": str(exc)}, origin)
        return self._json(200, payload, origin)

    def _admin(
        self,
        method: str,
        route: str,
        headers: dict[str, str],
        body: bytes,
        origin: str,
        query: dict[str, list[str]] | None = None,
    ) -> HttpResponse:
        personal = self.gate is None
        from . import tidy_tools
        if route in tidy_tools.READ or route in tidy_tools.WRITE:
            return tidy_tools.admin(self,method,route,headers,body,origin,query)
        # 沉淀时机是整个进程的设置。个人模式下持有共享令牌的人本来就能通过 dream_configure 改它，
        # 所以 /admin/dream 在个人模式也开着；团队模式下只有平台管理令牌能改。
        if personal and route in {
            "/admin/shares", "/admin/shares/approve", "/admin/shares/reject",
            "/admin/policy",
            "/admin/projects",
            "/admin/private-audit",
            "/admin/grants",
            "/admin/revocations",
            "/admin/team-proposals",
            "/admin/team-proposals/approve",
            "/admin/team-proposals/reject",
            "/admin/team-proposals/resolve-flag",
            "/admin/team-proposals/resolve-perspective",
            "/admin/materials",
            "/admin/materials/withdraw",
        }:
            return self._json(404, {"error": "not found"}, origin)
        if not self._admin_ok(headers.get("authorization", "")):
            headers_out = self._cors(origin)
            headers_out["WWW-Authenticate"] = "Bearer"
            return self._json(401, {"error": "unauthorized"}, origin, headers_out)
        if not getattr(self.server, "core_mode", False) and method in {"POST", "PUT", "DELETE"} and route.startswith((
            "/admin/memories/", "/admin/experiences/", "/admin/materials/", "/admin/terms", "/admin/records/", "/admin/shares/",
        )):
            from linkeemem.engine.capabilities.memory.providers.migrations import library_error
            from linkeemem.paths import memory_root
            from linkeemem.auth import _profile_name

            target = str((_json_object(body) or {}).get("workspace") or self.server.profile)
            if personal and route.startswith("/admin/experiences/"):
                target = self.server.profile
            if _profile_name(target):
                error = library_error(memory_root() / "storage" / target / "memory.db")
                if error:
                    return self._json(409, {"error": error}, origin)
        from linkeemem import admin_views

        if route in admin_views.ROUTES:
            # 只读的汇总接口，两种模式都有。
            if method != "GET":
                return self._json(405, {"error": "method not allowed"}, origin)
            try:
                return self._json(200, admin_views.read(self.server, route, self._workspace(query), query, not personal), origin)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
        core_mode = getattr(self.server, "core_mode", False)
        if core_mode and route.startswith((
            "/admin/experiences", "/admin/experience", "/admin/materials", "/admin/records",
            "/admin/events", "/admin/event",
        )) and route not in {
            "/admin/materials/pending", "/admin/materials/approve", "/admin/materials/reject",
        }:
            return self._json(400, {"error": "核心模式不提供这项管理接口，请使用记忆、整理或事件读取工具"}, origin)
        if route == "/admin/status" and method == "GET":
            return self._json(
                200,
                {
                    "mode": "personal" if personal else "enterprise",
                    "profile": self.server.profile,
                    **({"memoryMode": "core"} if core_mode else {}),
                },
                origin,
            )
        if route == "/admin/policy" and method == "GET":
            return self._json(200, self.gate.store.snapshot(), origin)
        if route == "/admin/experiences" and method == "GET":
            from linkeemem.admin_data import list_experiences

            # 个人审批只管理服务启动时绑定的库，忽略请求里另传的库名。
            workspace = self.server.profile if personal else self._workspace(query)
            try:
                items = list_experiences(workspace)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, {"workspace": workspace, "items": items}, origin)
        if route == "/admin/experience" and method == "GET":
            from linkeemem.admin_data import get_experience

            try:
                workspace = self.server.profile if personal else self._workspace(query)
                item = get_experience(workspace, _query_text(query, "id"))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, item, origin)
        if route == "/admin/memories" and method == "GET":
            from linkeemem.admin_data import list_memories

            workspace = self._workspace(query)
            raw_limit = _query_text(query, "limit") or "200"
            try:
                items = list_memories(
                    workspace,
                    int(raw_limit) if raw_limit.isdigit() else 200,
                    query=_query_text(query, "q"),
                    kind=_query_text(query, "kind"),
                    person=_query_text(query, "person"),
                    layer=_query_text(query, "layer"),
                    device=_query_text(query, "device"),
                    device_type=_query_text(query, "device_type"),
                    state=_query_text(query, "state") or "active",
                    since=_number(query, "since"),
                    until=_number(query, "until"),
                    sort=_query_text(query, "sort"),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            if not personal:
                from linkeemem.engine.capabilities.hooks.audit import audit_private
                audit_private(self._workspace(query), "admin", route, items)
            return self._json(200, {"workspace": workspace, "items": items}, origin)
        if route == "/admin/memory" and method == "GET":
            from linkeemem.admin_data import get_memory

            try:
                item = get_memory(self._workspace(query), _query_text(query, "id"))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            if not personal:
                from linkeemem.engine.capabilities.hooks.audit import audit_private
                audit_private(self._workspace(query), "admin", route, [item])
            return self._json(200, item, origin)
        if route == "/admin/team-proposals" and method == "GET":
            from linkeemem.admin_data import list_team_proposals

            workspace = self._workspace(query)
            state = _query_text(query, "state") or "pending"
            try:
                items = list_team_proposals(workspace, state)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, {"workspace": workspace, "items": items}, origin)
        if route == "/admin/team-proposals/resolve-flag" and method == "POST":
            from linkeemem.admin_data import resolve_flag

            flag_body = _json_object(body)
            if flag_body is None:
                return self._json(400, {"error": "invalid json"}, origin)
            try:
                resolved = resolve_flag(
                    str(flag_body.get("workspace") or ""),
                    str(flag_body.get("id") or ""),
                    str(flag_body.get("action") or ""),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, resolved, origin)
        if route == "/admin/team-proposals/approve" and method == "POST":
            from linkeemem.admin_data import approve_team_proposal

            approved_body = _json_object(body)
            if approved_body is None:
                return self._json(400, {"error": "invalid json"}, origin)
            audience = approved_body.get("audience")
            try:
                approved = approve_team_proposal(
                    str(approved_body.get("workspace") or ""),
                    str(approved_body.get("id") or ""),
                    str(approved_body.get("supersedes") or ""),
                    valid_from=str(approved_body.get("validFrom") or ""),
                    valid_to=str(approved_body.get("validTo") or ""),
                    audience=audience if isinstance(audience, dict) else None,
                    content=str(approved_body.get("content") or ""),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, approved, origin)
        if route == "/admin/team-proposals/resolve-perspective" and method == "POST":
            from linkeemem.admin_data import resolve_perspective

            view_body = _json_object(body)
            if view_body is None:
                return self._json(400, {"error": "invalid json"}, origin)
            try:
                resolved_view = resolve_perspective(
                    str(view_body.get("workspace") or ""),
                    str(view_body.get("id") or ""),
                    str(view_body.get("perspectiveId") or ""),
                    str(view_body.get("action") or ""),
                    content=str(view_body.get("content") or ""),
                    resolved_by=str(view_body.get("resolvedBy") or "admin"),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, resolved_view, origin)
        if route == "/admin/team-proposals/reject" and method == "POST":
            from linkeemem.admin_data import reject_team_proposal

            rejected_body = _json_object(body)
            if rejected_body is None:
                return self._json(400, {"error": "invalid json"}, origin)
            try:
                rejected = reject_team_proposal(
                    str(rejected_body.get("workspace") or ""),
                    str(rejected_body.get("id") or ""),
                    str(rejected_body.get("reason") or ""),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, rejected, origin)
        if route == "/admin/experiences/approve" and method == "POST":
            from linkeemem.admin_data import approve_experience

            approved_body = _json_object(body)
            if approved_body is None:
                return self._json(400, {"error": "invalid json"}, origin)
            try:
                # publishSkill 缺省为 true：评测通过的经验默认写进团队的技能库。
                approved = approve_experience(
                    self.server.profile if personal else str(approved_body.get("workspace") or ""),
                    str(approved_body.get("id") or ""),
                    approved_body.get("publishSkill", True) is not False,
                    project=approved_body.get("project"),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, approved, origin)
        if method in {"POST", "DELETE", "PUT"}:
            payload = _json_object(body)
            if payload is None:
                return self._json(400, {"error": "invalid json"}, origin)
        else:
            payload = None
        if route == "/admin/private-audit" and method == "GET":
            from linkeemem.admin_data import private_reads

            workspace = self._workspace(query)
            try:
                return self._json(200, {"workspace": workspace, "items": private_reads(workspace)}, origin)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
        if route == "/admin/projects" and method in {"GET", "PUT"}:
            try:
                workspace = self._workspace(query) if method == "GET" else self._payload_workspace(payload)
                if method == "PUT":
                    self.gate.store.set_projects(workspace, payload.get("projects"))
                projects = self.gate.store.projects(workspace)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, {"workspace": workspace, "projects": projects}, origin)
        if route == "/admin/revocations" and method == "POST" and payload is not None:
            jti = str(payload.get("jti") or "").strip()
            exp = payload.get("exp")
            if not jti or not isinstance(exp, int) or isinstance(exp, bool) or exp < 0:
                return self._json(400, {"error": "jti and exp required"}, origin)
            self.gate.store.revoke(jti, exp)
            return self._json(200, {"ok": True}, origin)
        if route == "/admin/grants" and method in {"POST", "DELETE"} and payload is not None:
            workspace = str(payload.get("workspace") or "").strip()
            reader = str(payload.get("reader") or "").strip()
            subject = str(payload.get("subject") or "").strip()
            if (
                not workspace
                or not reader
                or not subject
                or workspace in {".", ".."}
                or PROFILE_RE.fullmatch(workspace) is None
            ):
                return self._json(400, {"error": "workspace, reader and subject required"}, origin)
            if method == "POST":
                try:
                    options = {k: payload[k] for k in ("projects", "kinds", "expires_at", "reason") if k in payload}
                    self.gate.store.grant(workspace, reader, subject, **options)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)}, origin)
            else:
                self.gate.store.revoke_grant(workspace, reader, subject)
            return self._json(200, {"ok": True}, origin)
        if route == "/admin/policy" and method == "PUT" and payload is not None:
            revoked = payload.get("revoked")
            grants = payload.get("grants")
            if not isinstance(revoked, list) or not isinstance(grants, list):
                return self._json(400, {"error": "revoked and grants must be lists"}, origin)
            try:
                self.gate.store.replace(revoked, grants)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, self.gate.store.snapshot(), origin)
        if route == "/admin/experiences/update" and method == "POST" and payload is not None:
            from linkeemem.admin_data import update_experience

            try:
                updated = update_experience(
                    self.server.profile if personal else str(payload.get("workspace") or ""),
                    str(payload.get("id") or ""),
                    str(payload.get("content") or ""),
                    name=None if "name" not in payload else str(payload.get("name") or ""),
                    description=None if "description" not in payload else str(payload.get("description") or ""),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, updated, origin)
        if route == "/admin/experiences/rollback" and method == "POST" and payload is not None:
            from linkeemem.admin_data import rollback_experience

            try:
                workspace = self.server.profile if personal else str(payload.get("workspace") or "")
                restored = rollback_experience(workspace, str(payload.get("id") or ""))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, restored, origin)
        if route == "/admin/experiences/reject" and method == "POST" and payload is not None:
            from linkeemem.admin_data import reject_experience

            try:
                workspace = self.server.profile if personal else str(payload.get("workspace") or "")
                rejected = reject_experience(workspace, str(payload.get("id") or ""))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, rejected, origin)
        if route == "/admin/materials" and method == "GET":
            from linkeemem.admin_data import list_materials

            workspace = self._workspace(query)
            raw_limit = _query_text(query, "limit") or "200"
            try:
                items = list_materials(workspace, int(raw_limit) if raw_limit.isdigit() else 200)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, {"workspace": workspace, "items": items}, origin)
        if route == "/admin/materials/withdraw" and method == "POST" and payload is not None:
            from linkeemem.admin_data import withdraw_material

            try:
                withdrawn = withdraw_material(
                    str(payload.get("workspace") or ""),
                    str(payload.get("id") or ""),
                    bool(payload.get("hard")),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, withdrawn, origin)
        term_action = {
            ("GET", "/admin/terms"): "list", ("POST", "/admin/terms"): "save",
            ("POST", "/admin/terms/import"): "import", ("POST", "/admin/terms/delete"): "delete",
        }.get((method, route))
        if term_action:
            from linkeemem.terms import manage

            workspace = self._workspace(query) if method == "GET" else str((payload or {}).get("workspace") or "")
            profile = self.server.profile if personal else workspace
            try:
                if getattr(self.server, "core_mode", False):
                    result = self.server.plane.manage_terms(profile, term_action, payload or {})
                else:
                    result = manage(profile, term_action, payload or {})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, {**result, "workspace": profile}, origin)
        if route in {"/admin/events", "/admin/event"}:
            from . import events
            if method != "GET":
                return self._json(405, {"error": "method not allowed"}, origin)
            try:
                workspace = self.server.profile if personal else self._workspace(query)
                fetch = events.list_page if route == "/admin/events" else events.read
                page = fetch(workspace, id=_query_text(query, "id"), key=_query_text(query, "key"),
                             between=(query or {}).get("between"), cursor=_query_text(query, "cursor"),
                             limit=int(_query_text(query, "limit") or 50))
                if not personal:
                    from .engine.capabilities.hooks.audit import audit_private
                    audit_private(workspace, "admin", route, page["events"])
                return self._json(200, page, origin)
            except (ValueError, TypeError) as exc:
                return self._json(400, {"error": str(exc)}, origin)
        if route in {"/admin/records", "/admin/records/archive", "/admin/shares",
                     "/admin/shares/approve", "/admin/shares/reject"}:
            from linkeemem import records, proposals
            expected = "GET" if route in {"/admin/records", "/admin/shares"} else "POST"
            if method != expected:
                return self._json(405, {"error": "method not allowed"}, origin)
            data = payload or {}
            try:
                workspace = self.server.profile if personal else (
                    self._workspace(query) if method == "GET" else self._payload_workspace(data))
                if route == "/admin/records":
                    bounds = (query or {}).get("between")
                    result = records.list_page(workspace, person=_query_text(query, "person"),
                                               source_type=_query_text(query, "type") or None, between=bounds,
                                               cursor=_query_text(query, "cursor"),
                                               limit=int(_query_text(query, "limit") or 50))
                    if not personal:
                        from linkeemem.engine.capabilities.hooks.audit import audit_private
                        audit_private(workspace, "admin", route, result["records"])
                elif route == "/admin/records/archive":
                    result = records.archive(workspace, ids=data.get("ids"),
                                             source_type=data.get("source_type", ""), before=data.get("before"))
                elif route == "/admin/shares":
                    if getattr(self.server, "core_mode", False):
                        result = {"shares": self.server.plane.shares(workspace, _query_text(query, "status") or "open")}
                    else:
                        result = {"shares": proposals.shares(workspace, _query_text(query, "status") or "open")}
                elif getattr(self.server, "core_mode", False):
                    result = self.server.plane.decide_share(
                        workspace, str(data.get("id") or ""), route.endswith("/approve"))
                else:
                    result = proposals.decide_share(workspace, str(data.get("id") or ""), route.endswith("/approve"))
                return self._json(200, result, origin)
            except (ValueError, TypeError, PermissionError) as exc:
                return self._json(400, {"error": str(exc)}, origin)
        material_routes = {
            "/admin/kb/document", "/admin/kb/upload", "/admin/kb/document/update", "/admin/kb/document/delete",
            "/admin/kb/versions", "/admin/db/upload", "/admin/db/rows", "/admin/db/table/delete",
            "/admin/graph/triples", "/admin/graph/triples/delete", "/admin/graph/entity/delete",
            "/admin/graph/entity/merge", "/admin/audit", "/admin/audit/undo", "/admin/recycle",
            "/admin/materials/pending", "/admin/materials/approve", "/admin/materials/reject",
        }
        if route in material_routes:
            from linkeemem import admin_materials
            from linkeemem.uploads import decode_upload

            operator = str(headers.get("x-operator") or "")
            try:
                if method == "GET":
                    workspace = self.server.profile if personal else self._workspace(query)
                    if route == "/admin/kb/document":
                        result = admin_materials.kb_document(workspace, _query_text(query, "source") or _query_text(query, "name"))
                    elif route == "/admin/db/rows":
                        limit = int(_query_text(query, "limit") or "100")
                        offset = int(_query_text(query, "offset") or "0")
                        result = admin_materials.db_rows(workspace, _query_text(query, "table"),
                                                         limit=max(1, min(limit, 500)), offset=max(0, offset))
                    elif route == "/admin/audit":
                        limit = int(_query_text(query, "limit") or "100")
                        result = admin_materials.list_audit(workspace, limit=max(1, min(limit, 500)))
                    elif route == "/admin/kb/versions":
                        result = admin_materials.kb_versions(workspace, _query_text(query, "source") or "")
                    elif route == "/admin/recycle":
                        result = admin_materials.recycle_bin(workspace)
                    elif route == "/admin/materials/pending":
                        result = admin_materials.list_pending(workspace,
                                                              _query_text(query, "state") or "pending")
                    else:
                        return self._json(405, {"error": "method not allowed"}, origin)
                else:
                    if not isinstance(payload, dict):
                        raise ValueError("请提交 JSON 对象")
                    workspace = self.server.profile if personal else self._payload_workspace(payload)
                    if route == "/admin/kb/upload":
                        raw = decode_upload(payload)
                        filename = str(payload.get("filename") or "")
                        result = admin_materials.kb_upload(workspace, filename, raw,
                                                           layer=str(payload.get("layer") or "team"),
                                                           project=str(payload.get("project") or ""), operator=operator)
                    elif route == "/admin/kb/document/update":
                        result = admin_materials.kb_update(workspace, str(payload.get("source") or ""),
                                                           str(payload.get("text") or ""), operator=operator)
                    elif route == "/admin/kb/document/delete":
                        result = admin_materials.kb_delete(workspace, str(payload.get("source") or ""), operator=operator)
                    elif route == "/admin/db/upload":
                        raw = decode_upload(payload)
                        result = admin_materials.db_upload(workspace, str(payload.get("filename") or ""), raw,
                                                           table=str(payload.get("table") or ""),
                                                           if_exists=str(payload.get("if_exists") or "append"),
                                                           layer=str(payload.get("layer") or "team"),
                                                           project=str(payload.get("project") or ""), operator=operator)
                    elif route == "/admin/db/rows":
                        rowid = payload.get("rowid")
                        rowid = rowid if type(rowid) is int else None
                        result = admin_materials.db_row_action(
                            workspace, str(payload.get("table") or ""), str(payload.get("action") or ""),
                            rowid=rowid, values=payload.get("values") if isinstance(payload.get("values"), dict) else None,
                            records=payload.get("records") if isinstance(payload.get("records"), list) else None,
                            operator=operator)
                    elif route == "/admin/db/table/delete":
                        result = admin_materials.db_table_delete(workspace, str(payload.get("table") or ""),
                                                                 operator=operator)
                    elif route == "/admin/graph/triples":
                        result = admin_materials.graph_upsert(workspace, payload.get("triples"), operator=operator)
                    elif route == "/admin/graph/triples/delete":
                        result = admin_materials.graph_delete(workspace, str(payload.get("memoryId") or payload.get("id") or ""),
                                                              operator=operator)
                    elif route == "/admin/graph/entity/delete":
                        result = admin_materials.graph_entity_delete(workspace, str(payload.get("entity") or ""),
                                                                     operator=operator)
                    elif route == "/admin/graph/entity/merge":
                        result = admin_materials.graph_entity_merge(
                            workspace,
                            str(payload.get("source") or payload.get("from") or ""),
                            str(payload.get("target") or payload.get("into") or ""),
                            operator=operator)
                    elif route == "/admin/audit/undo":
                        result = admin_materials.undo_audit(workspace, payload.get("auditId"),
                                                            operator=operator)
                    elif route == "/admin/materials/approve":
                        result = admin_materials.approve_pending(workspace, payload.get("id"), operator=operator)
                    elif route == "/admin/materials/reject":
                        result = admin_materials.reject_pending(workspace, payload.get("id"), operator=operator,
                                                                reason=str(payload.get("reason") or ""))
                    else:
                        return self._json(405, {"error": "method not allowed"}, origin)
            except (ValueError, TypeError) as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, result, origin)
        if route == "/admin/settings" and method in {"GET", "POST"}:
            from linkeemem.settings_store import set_library_settings

            try:
                updates = {}
                workspace = self._workspace(query)
                if method == "POST":
                    if not isinstance(payload, dict):
                        raise ValueError("请提交 settings 对象")
                    workspace = self._payload_workspace(payload)
                    updates = payload.get("settings", payload.get("updates"))
                    if updates is None:
                        updates = {k: v for k, v in payload.items() if k != "workspace"}
                result = set_library_settings(self.server.profile if personal else workspace, updates)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, result, origin)
        if route == "/admin/memories/pin" and method == "POST" and payload is not None:
            from linkeemem.admin_data import pin_memory

            try:
                workspace = self.server.profile if personal else self._payload_workspace(payload)
                result = pin_memory(workspace, str(payload.get("id") or ""), payload.get("pinned"))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, result, origin)
        if route == "/admin/memories/update" and method == "POST" and payload is not None:
            from linkeemem.admin_data import update_memory

            try:
                updated = update_memory(
                    self._payload_workspace(payload),
                    str(payload.get("id") or ""),
                    str(payload.get("content") or ""),
                )
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, updated, origin)
        if route in {"/admin/memories/archive", "/admin/memories/restore"} and method == "POST" and payload is not None:
            from linkeemem.admin_data import set_memory_status

            status = "archived" if route.endswith("/archive") else "active"
            try:
                changed = set_memory_status(self._payload_workspace(payload), str(payload.get("id") or ""), status)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, changed, origin)
        if route == "/admin/memories/delete" and method == "POST" and payload is not None:
            from linkeemem.admin_data import delete_memory

            try:
                deleted = delete_memory(self._payload_workspace(payload), str(payload.get("id") or ""))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, deleted, origin)
        if route == "/admin/dream" and method == "GET":
            return self._json(200, self.server.evolution.status()["dream"], origin)
        if route == "/admin/dream" and method == "POST" and payload is not None:
            try:
                configured = self.server.evolution.configure_dream(payload)
            except ValueError as exc:
                return self._json(400, {"error": str(exc)}, origin)
            return self._json(200, configured, origin)
        return self._json(404, {"error": "not found"}, origin)

    def _admin_ok(self, header: str) -> bool:
        scheme, _, rest = header.strip().partition(" ")
        if scheme.lower() != "bearer" or not rest.strip():
            return False
        token = rest.strip()
        if self.gate is not None:
            return self.gate.admin_ok(header)
        return hmac.compare_digest(token, self.token)

    def _workspace(self, query: dict[str, list[str]] | None) -> str:
        return _query_text(query, "workspace") or self.server.profile

    def _payload_workspace(self, payload: dict[str, Any]) -> str:
        return str(payload.get("workspace") or "").strip() or self.server.profile

    def _origin_allowed(self, origin: str) -> bool:
        key = origin_key(origin)
        if not key:
            return False
        if key in {origin_key(item) for item in self.allowed_origins}:
            return True
        host = (urlparse(origin).hostname or "").lower()
        scheme = (urlparse(origin).scheme or "").lower()
        return scheme in {"http", "https"} and host in LOCAL_HOSTS

    def _cors(self, origin: str) -> dict[str, str]:
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if origin and self._origin_allowed(origin):
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            headers["Access-Control-Allow-Headers"] = (
                "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, "
                "X-Linkee-Device-Id, X-Linkee-Device-Type, X-Linkee-Device-Name, X-Linkee-Device-Platform, X-Linkee-Agent"
            )
            headers["Access-Control-Expose-Headers"] = "Mcp-Session-Id"
            headers["Vary"] = "Origin"
        return headers

    def _json(self, status: int, payload: dict[str, Any], origin: str, headers: dict[str, str] | None = None) -> HttpResponse:
        extra = headers if headers is not None else self._cors(origin)
        extra["Content-Type"] = "application/json; charset=utf-8"
        return HttpResponse(status, extra, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _console(self, method: str, route: str) -> HttpResponse:
        """内置页面。静态文件里没有数据，每次请求都重新读，改了文件不用重启。"""
        if method != "GET":
            return self._json(405, {"error": "method not allowed"}, "")
        name, content_type = CONSOLE_FILES[route]
        try:
            body = (self.console_dir / name).read_bytes()
        except OSError:
            print(f"LinkeeMem: 内置页面的文件读不到：{self.console_dir / name}", file=sys.stderr)
            return self._json(404, {"error": "console not found"}, "")
        return HttpResponse(
            200,
            {
                "Content-Type": content_type,
                "Cache-Control": "no-cache",
                "Content-Security-Policy": CONSOLE_POLICY,
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
            body,
        )


def instance_id(profile: str, team_mode: bool) -> str:
    """哪个进程在为哪一份数据提供页面。数据目录、库名、模式都相同的进程算同一个实例。

    同一个数据目录会同时被几个进程打开（每个智能体客户端各起一个 stdio 进程），它们可以共用一个页面。
    这里只放哈希，不把路径带到接口上。
    """
    root = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    material = json.dumps(
        [
            str(Path(root).expanduser().resolve()) if root else str(product_root() / "data" / "memory"),
            profile,
            os.environ.get("SKILL_EVOLUTION_DATA_DIR", "").strip(),
            bool(team_mode),
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

def media_type(value: str) -> str:
    return value.split(";", 1)[0].strip().lower()


def accept_types(value: str) -> set[str]:
    return {media_type(part) for part in value.split(",") if part.strip()}


def _query_text(query: dict[str, list[str]] | None, key: str) -> str:
    return str((query or {}).get(key, [""])[0]).strip()


def _number(query: dict[str, list[str]] | None, key: str) -> float | None:
    """查询串里的一个数字；没传就是 None，传了但不是数字就报错。"""
    raw = _query_text(query, key)
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{key} 要是数字") from exc
    if value != value or value in {float("inf"), float("-inf")}:
        raise ValueError(f"{key} 要是数字")
    return value


def _json_object(body: bytes) -> dict[str, Any] | None:
    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def origin_key(origin: str) -> str:
    parsed = urlparse(origin.strip())
    host = (parsed.hostname or "").lower()
    if not parsed.scheme or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme.lower()}://{host}{port}"


class _ProtocolBridge:
    """在一条常驻事件循环里跑官方 SDK，让同步 HTTP 入口也能协商协议版本。"""

    def __init__(self, server: Server) -> None:
        import uuid

        from linkeemem.mcp_adapter import HandshakeRegistry, create_mcp_server, streamable_http_app

        # 每个传输实例各记各的握手，测试里多个实例并存时互不串扰。
        self._server = server
        self._handshakes = HandshakeRegistry()
        sdk = create_mcp_server(server, instructions=getattr(server, "instructions", INSTRUCTIONS),
                                handshakes=self._handshakes)
        self._app = streamable_http_app(sdk, MAX_BODY, [])
        self._new_session_id = lambda: uuid.uuid4().hex
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._portal: Any = None
        self._thread = threading.Thread(target=self._thread_main, name="linkeemem-mcp", daemon=True)
        self._thread.start()
        if not self._ready.wait(15) or self._error is not None:
            raise RuntimeError("MCP 协议服务没有启动") from self._error

    def _thread_main(self) -> None:
        import anyio

        try:
            anyio.run(self._serve)
        except Exception as exc:
            self._error = exc
            self._ready.set()

    async def _serve(self) -> None:
        from anyio.from_thread import BlockingPortal

        async with self._app.router.lifespan_context(self._app):
            async with BlockingPortal() as portal:
                self._portal = portal
                self._ready.set()
                await portal.sleep_until_stopped()

    def call(
        self,
        method: str,
        headers: Mapping[str, str],
        body: bytes,
        auth: AuthContext | None,
        access: Any,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        if self._portal is None:
            raise RuntimeError("MCP 协议服务没有启动")
        return self._portal.call(self._invoke, method, dict(headers), body, auth, access)

    async def _invoke(
        self,
        method: str,
        headers: dict[str, str],
        body: bytes,
        auth: AuthContext | None,
        access: Any,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        from linkeemem.mcp_adapter import SESSION_HEADER, parse_client_info

        status = 500
        response_headers: list[tuple[str, str]] = []
        chunks: list[bytes] = []
        credential = str(getattr(auth, "jti", "") or "")
        session_id = str(headers.get(SESSION_HEADER) or headers.get("Mcp-Session-Id") or "").strip()
        client_info = parse_client_info(body) if method == "POST" else None

        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            # 请求体只投递一次。之后再被调用，说明 SDK 在等客户端断开（http.disconnect）；
            # 同步桥感知不到断开，只能挂起等待。每次都立刻返回会把事件循环空转占满。
            import anyio

            await anyio.sleep_forever()

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                response_headers.extend(
                    (key.decode("latin-1"), value.decode("latin-1")) for key, value in message.get("headers") or []
                )
            elif message["type"] == "http.response.body":
                chunk = message.get("body") or b""
                if chunk:
                    chunks.append(chunk)

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "query_string": b"",
            "headers": [
                (str(key).lower().encode("latin-1", "replace"), str(value).encode("latin-1", "replace"))
                for key, value in headers.items()
            ],
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 80),
            "state": {},
            "linkee.auth": auth,
            "linkee.access": access,
            "linkee.remote": True,
            "linkee.headers": dict(headers),
        }
        await self._app(scope, receive, send)
        payload = b"".join(chunks)
        if status < 400 and client_info is not None:
            # SDK 是无状态的，不下发会话编号；这里补一个，并记下这次握手报上来的客户端信息。
            issued = session_id or self._new_session_id()
            self._handshakes.remember(issued, client_info, credential)
            if not session_id:
                response_headers.append((_HEADER_NAMES[SESSION_HEADER], issued))
            payload = await self._with_brief(payload, auth, access)
        return status, response_headers, payload

    async def _with_brief(self, payload: bytes, auth: AuthContext | None, access: Any) -> bytes:
        """LINKEE_BRIEF_IN_INSTRUCTIONS 打开时，把最近的偏好和决定接在握手说明后面。

        握手是谁发起的就取谁可见的那一份，所以放在这里做：此时请求的身份已经在手上了。
        摘要是读记忆，放到线程里做，不占协议服务的事件循环。读不到就照常握手，只是不带摘要。
        """
        import anyio

        from linkeemem.server import brief_in_instructions

        if not brief_in_instructions():
            return payload
        try:
            message = json.loads(payload.decode("utf-8")) if payload else None
            result = message.get("result") if isinstance(message, dict) else None
            if not isinstance(result, dict) or "instructions" not in result:
                return payload
            read = partial(self._server.handshake_brief_for, auth=auth, access=access)
            extra = await anyio.to_thread.run_sync(read)
            if not extra:
                return payload
            result["instructions"] = f"{result['instructions']}{extra}"
            return json.dumps(message, ensure_ascii=False).encode("utf-8")
        except Exception:
            return payload


def load_token(environ: Mapping[str, str]) -> str:
    token = str(environ.get("LINKEE_MCP_TOKEN", "")).strip()
    if token:
        if len(token) < 16:
            raise ValueError("LINKEE_MCP_TOKEN 至少需要 16 个字符")
        return token
    raw_path = str(environ.get("LINKEE_MCP_TOKEN_FILE", "")).strip()
    path = (Path(raw_path).expanduser() if raw_path else product_root() / "data" / "http" / "mcp_token").resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=10):
        if path.exists():
            token = path.read_text(encoding="utf-8").strip()
            if len(token) < 16:
                raise ValueError(f"令牌文件无效：{path}；请修复文件或设置 LINKEE_MCP_TOKEN")
        else:
            token = secrets.token_urlsafe(32)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(token + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    print(f"LinkeeMem: HTTP 令牌文件：{path}（客户端 Bearer 令牌请读取此文件）", file=sys.stderr)
    return token


def read_settings(environ: Mapping[str, str]) -> tuple[str, int, str, set[str]]:
    host = str(environ.get("LINKEE_HTTP_HOST", "127.0.0.1")).strip() or "127.0.0.1"
    raw_port = str(environ.get("LINKEE_HTTP_PORT", "8765")).strip() or "8765"
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError("LINKEE_HTTP_PORT 必须是端口号") from exc
    if port < 1 or port > 65535:
        raise ValueError("LINKEE_HTTP_PORT 必须是端口号")
    origins = {
        item.strip()
        for item in str(environ.get("LINKEE_HTTP_ALLOWED_ORIGINS", "")).split(",")
        if item.strip()
    }
    if auth_configured(environ):
        admin = str(environ.get("LINKEE_ADMIN_TOKEN", "")).strip()
        if len(admin) < 16:
            raise ValueError("LINKEE_ADMIN_TOKEN 至少需要 16 个字符")
        token = str(environ.get("LINKEE_MCP_TOKEN", "")).strip()
    else:
        token = load_token(environ)
    return host, port, token, origins
