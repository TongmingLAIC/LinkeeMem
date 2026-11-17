"""HTTP access policy and settings for the MCP endpoint."""
from __future__ import annotations

import hmac
import os
import secrets
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

from filelock import FileLock
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from linkeemem.paths import product_root

MAX_BODY = 8 * 1024 * 1024
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class HttpAccess:
    def __init__(self, app: ASGIApp, token: str, allowed_origins: set[str]) -> None:
        self.app = app
        self.token = token.encode("utf-8")
        self.allowed_origins = {origin_key(origin) for origin in allowed_origins}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        origin = headers.get("origin", "").strip()
        allowed = self._origin_allowed(origin)
        endpoint = scope["path"].rstrip("/")
        if endpoint in {"/mcp", "/health"} and scope["path"] != endpoint:
            scope = {**scope, "path": endpoint}

        async def send_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers["Cache-Control"] = "no-store"
                response_headers["X-Content-Type-Options"] = "nosniff"
                if allowed:
                    response_headers["Access-Control-Allow-Origin"] = origin
                    response_headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
                    response_headers["Access-Control-Allow-Headers"] = (
                        "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Mcp-Method, Mcp-Name"
                    )
                    response_headers["Access-Control-Expose-Headers"] = "Mcp-Session-Id"
                    response_headers.add_vary_header("Origin")
            await send(message)

        handler = self.app
        if endpoint == "/mcp":
            if origin and not allowed:
                handler = JSONResponse({"error": "origin not allowed"}, status_code=403)
            elif scope["method"] == "OPTIONS":
                handler = Response(status_code=204)
            elif not self._authorized(headers.get("authorization", "")):
                handler = JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"},
                )
        await handler(scope, receive, send_headers)

    def _authorized(self, header: str) -> bool:
        scheme, _, token = header.strip().partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode("utf-8"), self.token)

    def _origin_allowed(self, origin: str) -> bool:
        key = origin_key(origin)
        if not key:
            return False
        parsed = urlparse(key)
        return key in self.allowed_origins or (parsed.scheme in {"http", "https"} and parsed.hostname in LOCAL_HOSTS)


def origin_key(origin: str) -> str:
    try:
        parsed = urlparse(origin.strip())
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return ""
    if not parsed.scheme or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}" + (f":{port}" if port else "")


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
                # NamedTemporaryFile creates a private file (0600 on POSIX).
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(token + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    print(f"LinKeeMem: HTTP 令牌文件：{path}（客户端 Bearer 令牌请读取此文件）", file=sys.stderr)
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
    return host, port, load_token(environ), origins
