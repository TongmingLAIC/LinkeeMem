"""把现有工具接到官方 MCP 传输。握手和 2026-07-28 的 server/discover 都由 SDK 协商。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from typing import Any

import anyio
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Route

from linkeemem.auth import current_access, current_auth
from linkeemem.device import current_client_info, current_request_headers, current_stdio_auto_device
from linkeemem.gateway.binding import current_roots

SESSION_HEADER = "mcp-session-id"
# 握手名最多记这么多条；超过后最久没用的先丢。
HANDSHAKE_CACHE_SIZE = 4096
# 一条握手记录闲置这么久后丢弃，和过去 SDK 有状态会话的空闲时限一致，只是超时后不再报错。
HANDSHAKE_TTL_SECONDS = 7 * 24 * 3600


class HandshakeRegistry:
    """握手时报上来的客户端信息，按会话编号记住。

    HTTP 入口把 SDK 跑成无状态：每个请求自成一体，会话过期或服务重启都不会让客户端吃 404。
    代价是 SDK 不再替我们跨请求保留 clientInfo，所以握手时自己记一份，后面的请求按会话编号找回来。
    """

    def __init__(self, *, capacity: int = HANDSHAKE_CACHE_SIZE, ttl: float = HANDSHAKE_TTL_SECONDS) -> None:
        self._capacity = max(1, int(capacity))
        self._ttl = float(ttl)
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def remember(self, session_id: str, client_info: dict[str, Any] | None, credential: str = "") -> None:
        if not session_id or not client_info:
            return
        key = self._key(session_id, credential)
        with self._lock:
            self._items[key] = (time.monotonic(), dict(client_info))
            self._items.move_to_end(key)
            while len(self._items) > self._capacity:
                self._items.popitem(last=False)

    def lookup(self, session_id: str, credential: str = "") -> dict[str, Any] | None:
        if not session_id:
            return None
        key = self._key(session_id, credential)
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            stamped, info = item
            if self._ttl > 0 and time.monotonic() - stamped > self._ttl:
                del self._items[key]
                return None
            self._items[key] = (time.monotonic(), info)
            self._items.move_to_end(key)
            return dict(info)

    def forget(self, session_id: str, credential: str = "") -> None:
        if not session_id:
            return
        with self._lock:
            self._items.pop(self._key(session_id, credential), None)

    @staticmethod
    def _key(session_id: str, credential: str) -> tuple[str, str]:
        # 会话编号要和创建它的凭据配对，换个令牌就不能借别人的握手名。
        return (session_id, credential)


HTTP_HANDSHAKES = HandshakeRegistry()


def create_server(
    name: str,
    version: str,
    instructions: str,
    tool_definitions: Callable[[], Iterable[dict[str, Any]]],
    call_tool: Callable[[str, dict[str, Any], str], dict[str, Any]],
    *,
    handshakes: HandshakeRegistry | None = None,
    gateway: Any = None,
) -> Server:
    # 不同团队的召回可以并行；SQLite WAL 和每个工具自己开的操作会话负责串写。
    # 以前容量为 1 时，一次经验生成在等模型，其他团队的召回也会卡住。
    limiter = anyio.CapacityLimiter(32)
    registry = handshakes if handshakes is not None else HTTP_HANDSHAKES

    async def list_tools(_ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        auth, access, remote, headers = _attached(_ctx)
        auth_token = current_auth.set(auth)
        access_token = current_access.set(access)
        remote_token = _mark_remote(remote)
        headers_token = current_request_headers.set(headers)
        try:
            tools = [types.Tool.model_validate(tool) for tool in tool_definitions()]
        finally:
            current_request_headers.reset(headers_token)
            _reset_remote(remote_token)
            current_auth.reset(auth_token)
            current_access.reset(access_token)
        return types.ListToolsResult(tools=tools)

    async def invoke(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        client_info_dict = _client_info(ctx, registry)
        caller = str(client_info_dict.get("name") or "").strip() if client_info_dict else ""
        auth, access, remote, headers = _attached(ctx)
        header_agent = ""
        if headers:
            for key, value in headers.items():
                if str(key).lower() == "x-linkee-agent" and str(value).strip():
                    header_agent = str(value).strip()[:80]
                    break
        caller = header_agent or caller or "agent"

        roots: tuple[str, ...] = ()
        client_params = ctx.session.client_params
        capabilities = getattr(client_params, "capabilities", None)
        if (gateway is not None and gateway.enabled and getattr(capabilities, "roots", None)
                and ctx.session.can_send_request):
            try:
                listed = await ctx.session.send_request(
                    types.ListRootsRequest(), types.ListRootsResult, request_read_timeout_seconds=0.5,
                )
                roots = tuple(str(root.uri) for root in listed.roots if getattr(root, "uri", ""))
            except Exception:
                # roots/list 是可选能力，客户端未实现时继续使用环境变量和请求头。
                roots = ()

        def run() -> dict[str, Any]:
            auth_token = current_auth.set(auth)
            access_token = current_access.set(access)
            remote_token = _mark_remote(remote)
            headers_token = current_request_headers.set(headers)
            info_token = current_client_info.set(client_info_dict)
            roots_token = current_roots.set(roots)
            try:
                return call_tool(params.name, params.arguments or {}, caller)
            finally:
                current_roots.reset(roots_token)
                current_client_info.reset(info_token)
                current_request_headers.reset(headers_token)
                _reset_remote(remote_token)
                current_auth.reset(auth_token)
                current_access.reset(access_token)

        from linkeemem.paths import shared_profile
        from linkeemem.request_trace import request, span

        profile = auth.workspace if auth is not None else str((params.arguments or {}).get("profile") or shared_profile())
        try:
            with request(params.name, profile, caller, person=auth.person if auth else "", transport="http" if remote else "stdio"):
                with span("queue"):
                    await limiter.acquire()
                try:
                    value = await anyio.to_thread.run_sync(run)
                    with span("response"):
                        text = json.dumps(value, ensure_ascii=False, default=str)
                        result = types.CallToolResult(content=[types.TextContent(text=text)], structured_content=value)
                finally:
                    limiter.release()
        except Exception as exc:
            return types.CallToolResult(
                is_error=True,
                content=[types.TextContent(text=f"{type(exc).__name__}: {exc}")],
            )
        return result

    return Server(name, version=version, instructions=instructions, on_list_tools=list_tools, on_call_tool=invoke)


def _session_credential(ctx: ServerRequestContext) -> str:
    """这份握手的持有者：团队模式下是令牌编号，个人模式下所有人共用一把令牌，留空即可。"""
    auth, _access, _remote, _headers = _attached(ctx)
    return str(getattr(auth, "jti", "") or "")


def _client_info(ctx: ServerRequestContext, registry: HandshakeRegistry | None) -> dict[str, Any] | None:
    """这次请求对应的客户端信息。

    stdio 上 SDK 自己跨请求保留握手信息；HTTP 上 SDK 是无状态的，会话里的握手信息为空，
    改为按请求头里的会话编号到握手记录里找。
    """
    client = ctx.session.client_params
    info = client.client_info if client is not None else None
    if info is not None and info.name:
        return _client_info_dict(info)
    if registry is None:
        return _client_info_dict(info)
    session_id = _request_session_id(ctx)
    if not session_id:
        return _client_info_dict(info)
    return registry.lookup(session_id, _session_credential(ctx))


def create_mcp_server(server: Any, *, instructions: str, handshakes: HandshakeRegistry | None = None) -> Server:
    """stdio 和 HTTP 两个入口共用：给这个实例带上域的身份，再交给官方 SDK。

    工具名不动，客户端给工具加的前缀也就不变；变的是模型看得到的三处：握手说明、每个工具的描述、
    每个工具的返回。同时接入个人域和企业域的智能体靠它们分辨哪一套工具通向哪一份记忆。
    """
    from linkeemem import __version__, identity

    active_gateway = getattr(server, "gateway", None)
    gateway_enabled = bool(active_gateway and active_gateway.enabled)
    shown_instructions = active_gateway.instructions(instructions) if active_gateway else identity.instructions(instructions)
    list_tools = server.tool_definitions if gateway_enabled else lambda: identity.tagged_tools(server.tool_definitions())
    if gateway_enabled:
        call_tool = lambda name, arguments, caller="agent": server.call_tool(name, arguments, caller)
    else:
        call_tool = lambda name, arguments, caller="agent": identity.tagged_result(
            server.call_tool(name, arguments, caller),
        )
    return create_server(
        identity.server_name(),
        __version__,
        shown_instructions,
        list_tools,
        call_tool,
        handshakes=handshakes,
        gateway=active_gateway,
    )


def streamable_http_app(server: Server, max_body_size: int, routes: list[Route]) -> Starlette:
    # 无状态：每个请求自成一体。以前用 SDK 的有状态会话，空闲 30 分钟或服务重启后会话就没了，
    # 客户端带着旧会话编号再来会收到 404，而不少客户端（DSH 就是）不会重新握手，表现为“连接不上”。
    # 本服务只回 JSON、不提供服务端推送，本来也不需要跨请求的会话。
    return server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        max_request_body_size=max_body_size,
        max_sessions=4096,
        # 来源校验由外层 HTTP 访问控制负责，这里不再做 DNS 重绑定拦截。
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        custom_starlette_routes=routes,
    )


def run_stdio(server: Server) -> None:
    async def serve() -> None:
        token = current_stdio_auto_device.set(True)
        try:
            async with stdio_server() as (reader, writer):
                await server.run(reader, writer, server.create_initialization_options())
        finally:
            current_stdio_auto_device.reset(token)

    anyio.run(serve)


def _request_session_id(ctx: ServerRequestContext) -> str:
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        return ""
    try:
        return str(headers.get(SESSION_HEADER) or "").strip()
    except Exception:  # noqa: BLE001 - 非标准请求对象，当作没有会话编号
        return ""


def parse_client_info(body: bytes) -> dict[str, Any] | None:
    """从 initialize 请求体里取 clientInfo；不是握手请求或格式不对时返回 None。"""
    try:
        message = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(message, dict) or message.get("method") != "initialize":
        return None
    params = message.get("params")
    info = params.get("clientInfo") if isinstance(params, dict) else None
    return _client_info_dict(info)


def _client_info_dict(info: Any) -> dict[str, Any] | None:
    if info is None:
        return None
    if isinstance(info, dict):
        return dict(info)
    dumper = getattr(info, "model_dump", None)
    if callable(dumper):
        try:
            dumped = dumper(exclude_none=True)
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    name = getattr(info, "name", None)
    version = getattr(info, "version", None)
    result: dict[str, Any] = {}
    if name:
        result["name"] = str(name)
    if version:
        result["version"] = str(version)
    return result or None


def _attached(ctx: ServerRequestContext) -> tuple[Any, Any, bool, dict[str, str] | None]:
    request = ctx.request
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None, None, False, None
    headers = scope.get("linkee.headers")
    return (
        scope.get("linkee.auth"),
        scope.get("linkee.access"),
        bool(scope.get("linkee.remote")),
        headers if isinstance(headers, dict) else None,
    )


def _mark_remote(remote: bool):
    from linkeemem.server import current_remote

    return current_remote.set(remote)


def _reset_remote(token) -> None:
    from linkeemem.server import current_remote

    current_remote.reset(token)
