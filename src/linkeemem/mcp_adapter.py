"""Bind LinKeeMem's tool interface to the official MCP transports."""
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


def create_server(
    name: str,
    version: str,
    instructions: str,
    tool_definitions: Callable[[], Iterable[dict[str, Any]]],
    call_tool: Callable[[str, dict[str, Any], str], dict[str, Any]],
) -> Server:
    # Existing tools share process-local state and were executed serially.
    limiter = anyio.CapacityLimiter(1)

    async def list_tools(_ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[types.Tool.model_validate(tool) for tool in tool_definitions()])

    async def invoke(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        client = ctx.session.client_params
        caller = (client.client_info.name.strip() if client else "") or "agent"
        try:
            value = await anyio.to_thread.run_sync(
                call_tool, params.name, params.arguments or {}, caller, limiter=limiter,
            )
            content = json.dumps(value, ensure_ascii=False, default=str)
        except Exception as exc:
            return types.CallToolResult(
                is_error=True, content=[types.TextContent(text=f"{type(exc).__name__}: {exc}")],
            )
        return types.CallToolResult(content=[types.TextContent(text=content)], structured_content=value)

    return Server(name, version=version, instructions=instructions, on_list_tools=list_tools, on_call_tool=invoke)


def streamable_http_app(server: Server, max_body_size: int, routes: list[Route]) -> Starlette:
    return server.streamable_http_app(
        json_response=True,
        max_request_body_size=max_body_size,
        max_sessions=4096,
        # HttpAccess validates Origin and supports the existing HTTPS proxy.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        custom_starlette_routes=routes,
    )


def run_stdio(server: Server) -> None:
    async def serve() -> None:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    anyio.run(serve)
