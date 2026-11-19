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


def create_server(
    name: str,
    version: str,
    instructions: str,
    tool_definitions: Callable[[], Iterable[dict[str, Any]]],
    call_tool: Callable[[str, dict[str, Any], str], dict[str, Any]],
) -> Server:
    # 记忆库是进程内状态，工具调用仍然串行。
    limiter = anyio.CapacityLimiter(1)

    async def list_tools(_ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        auth, access = _attached(_ctx)
        auth_token = current_auth.set(auth)
        access_token = current_access.set(access)
        try:
            tools = [types.Tool.model_validate(tool) for tool in tool_definitions()]
        finally:
            current_auth.reset(auth_token)
            current_access.reset(access_token)
        return types.ListToolsResult(tools=tools)

    async def invoke(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        client = ctx.session.client_params
        info = client.client_info if client is not None else None
        caller = (info.name.strip() if info is not None and info.name else "") or "agent"
        auth, access = _attached(ctx)

        def run() -> dict[str, Any]:
            auth_token = current_auth.set(auth)
            access_token = current_access.set(access)
            try:
                return call_tool(params.name, params.arguments or {}, caller)
            finally:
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
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    anyio.run(serve)


def _attached(ctx: ServerRequestContext) -> tuple[Any, Any]:
    request = ctx.request
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None, None
    return scope.get("linkee.auth"), scope.get("linkee.access")
