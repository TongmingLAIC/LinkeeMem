"""Cloud entry point for the shared MCP tools."""
from __future__ import annotations

import os
import sys

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from linkeemem.http_transport import MAX_BODY, HttpAccess, read_settings
from linkeemem.mcp_adapter import create_server, streamable_http_app
from linkeemem.server import INSTRUCTIONS, Server, build_app


async def health(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def create_http_app(server: Server, token: str, origins: set[str]) -> HttpAccess:
    sdk = create_server("linkeemem", "0.1.0", INSTRUCTIONS, server.tool_definitions, server.call_tool)
    app = streamable_http_app(sdk, MAX_BODY, [Route("/health", health)])
    return HttpAccess(app, token, origins)


def main() -> None:
    try:
        host, port, token, origins = read_settings(os.environ)
    except (ValueError, OSError, TimeoutError) as exc:
        print(f"LinKeeMem: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    server = build_app()
    try:
        uvicorn.run(create_http_app(server, token, origins), host=host, port=port, proxy_headers=False)
    finally:
        server.evolution.store.close()


if __name__ == "__main__":
    main()
