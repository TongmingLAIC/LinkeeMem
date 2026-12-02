"""把现有工具接到官方 MCP 传输。握手和 2026-07-28 的 server/discover 都由 SDK 协商。"""
from __future__ import annotations

import json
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


def create_server(
    name: str,
    version: str,
    instructions: str,
    tool_definitions: Callable[[], Iterable[dict[str, Any]]],
    call_tool: Callable[[str, dict[str, Any], str], dict[str, Any]],
) -> Server:
    # 不同团队的召回可以并行；SQLite WAL 和每个工具自己开的操作会话负责串写。
    # 以前容量为 1 时，一次经验生成在等模型，其他团队的召回也会卡住。
    limiter = anyio.CapacityLimiter(32)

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
        client = ctx.session.client_params
        info = client.client_info if client is not None else None
        caller = (info.name.strip() if info is not None and info.name else "") or "agent"
        client_info_dict = _client_info_dict(info)
        auth, access, remote, headers = _attached(ctx)

        def run() -> dict[str, Any]:
            auth_token = current_auth.set(auth)
            access_token = current_access.set(access)
            remote_token = _mark_remote(remote)
            headers_token = current_request_headers.set(headers)
            info_token = current_client_info.set(client_info_dict)
            try:
                return call_tool(params.name, params.arguments or {}, caller)
            finally:
                current_client_info.reset(info_token)
                current_request_headers.reset(headers_token)
                _reset_remote(remote_token)
                current_auth.reset(auth_token)
                current_access.reset(access_token)

        try:
            value = await anyio.to_thread.run_sync(run, limiter=limiter)
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception as exc:
            return types.CallToolResult(
                is_error=True,
                content=[types.TextContent(text=f"{type(exc).__name__}: {exc}")],
            )
        return types.CallToolResult(content=[types.TextContent(text=text)], structured_content=value)

    return Server(name, version=version, instructions=instructions, on_list_tools=list_tools, on_call_tool=invoke)


def create_mcp_server(server: Any, *, instructions: str) -> Server:
    """stdio 和 HTTP 两个入口共用：给这个实例带上域的身份，再交给官方 SDK。

    工具名不动，客户端给工具加的前缀也就不变；变的是模型看得到的三处：握手说明、每个工具的描述、
    每个工具的返回。同时接入个人域和企业域的智能体靠它们分辨哪一套工具通向哪一份记忆。
    """
    from linkeemem import identity

    return create_server(
        identity.server_name(),
        "0.1.0",
        identity.instructions(instructions),
        lambda: identity.tagged_tools(server.tool_definitions()),
        lambda name, arguments, caller="agent": identity.tagged_result(server.call_tool(name, arguments, caller)),
    )


def streamable_http_app(server: Server, max_body_size: int, routes: list[Route]) -> Starlette:
    return server.streamable_http_app(
        json_response=True,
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
