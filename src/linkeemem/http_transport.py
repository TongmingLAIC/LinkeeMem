"""把同一套 MCP 工具暴露成 Streamable HTTP。"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import tempfile
import sys
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from filelock import FileLock

from linkeemem.paths import product_root
from linkeemem.server import Server

MAX_BODY = 8 * 1024 * 1024
MAX_SESSIONS = 4096
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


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
    sessions: dict[str, str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        header_map = {str(key).lower(): value for key, value in headers.items()}
        route = urlparse(path).path.rstrip("/") or "/"
        origin = header_map.get("origin", "").strip()
        if route == "/health" and method == "GET":
            return self._json(200, {"ok": True}, origin)
        if route != "/mcp":
            return self._json(404, {"error": "not found"}, origin)
        if origin and not self._origin_allowed(origin):
            return self._json(403, {"error": "origin not allowed"}, origin)
        if method == "OPTIONS":
            return HttpResponse(204, self._cors(origin))
        if not self._authorized(header_map.get("authorization", "")):
            headers_out = self._cors(origin)
            headers_out["WWW-Authenticate"] = "Bearer"
            return self._json(401, {"error": "unauthorized"}, origin, headers_out)
        if method == "GET":
            headers_out = self._cors(origin)
            headers_out["Allow"] = "POST, DELETE, OPTIONS"
            return self._json(405, {"error": "method not allowed"}, origin, headers_out)
        if method == "DELETE":
            return self._delete(header_map, origin)
        if method != "POST":
            return self._json(405, {"error": "method not allowed"}, origin)
        return self._post(header_map, body, origin)

    def _post(self, headers: dict[str, str], body: bytes, origin: str) -> HttpResponse:
        if media_type(headers.get("content-type", "")) != "application/json":
            return self._json(415, {"error": "content type must be application/json"}, origin)
        accepted = accept_types(headers.get("accept", ""))
        if "*/*" in accepted:
            accepted.update({"application/json", "text/event-stream"})
        if not accepted.intersection({"application/json", "text/event-stream"}):
            return self._json(406, {"error": "accept must include application/json or text/event-stream"}, origin)
        if "content-length" not in headers:
            return self._json(411, {"error": "content length required"}, origin)
        try:
            length = int(headers["content-length"])
        except ValueError:
            return self._json(400, {"error": "invalid content length"}, origin)
        if length < 0 or length > MAX_BODY or len(body) > MAX_BODY:
            return self._json(413, {"error": "body too large"}, origin)
        protocol = headers.get("mcp-protocol-version", "").strip()
        if protocol and protocol not in SUPPORTED_PROTOCOLS:
            return self._rpc(400, None, -32600, "Unsupported protocol version", origin, accepted)
        try:
            message = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._rpc(400, None, -32700, str(exc), origin, accepted)
        if not isinstance(message, dict):
            return self._rpc(400, None, -32600, "Invalid request", origin, accepted)
        session_id = headers.get("mcp-session-id", "").strip()
        method = str(message.get("method") or "")
        with self.lock:
            if method != "initialize":
                if session_id not in self.sessions:
                    return self._json(404, {"error": "session not found"}, origin)
                self.server.client_name = self.sessions[session_id]
            elif session_id in self.sessions:
                self.server.client_name = self.sessions[session_id]
            else:
                self.server.client_name = "agent"
            try:
                response = self.server.handle(message)
            except Exception as exc:
                print(f"LinKeeMem: {type(exc).__name__}: {exc}", file=sys.stderr)
                return self._rpc(500, message.get("id"), -32603, "Internal error", origin, accepted)
            if response is None:
                return HttpResponse(202, self._cors(origin))
            if method == "initialize" and "result" in response:
                if session_id not in self.sessions:
                    session_id = uuid.uuid4().hex
                    self._remember(session_id)
                else:
                    self.sessions[session_id] = self.server.client_name
        extra = self._cors(origin)
        if method == "initialize" and "result" in response:
            extra["Mcp-Session-Id"] = session_id
        status = 200
        payload = response
        if "application/json" in accepted:
            return self._json(status, payload, origin, extra)
        return self._sse(payload, extra)

    def _delete(self, headers: dict[str, str], origin: str) -> HttpResponse:
        session_id = headers.get("mcp-session-id", "").strip()
        with self.lock:
            if session_id not in self.sessions:
                return self._json(404, {"error": "session not found"}, origin)
            del self.sessions[session_id]
        return HttpResponse(204, self._cors(origin))

    def _remember(self, session_id: str) -> None:
        if len(self.sessions) >= MAX_SESSIONS:
            self.sessions.pop(next(iter(self.sessions)))
        self.sessions[session_id] = self.server.client_name

    def _authorized(self, header: str) -> bool:
        scheme, _, rest = header.strip().partition(" ")
        if scheme.lower() != "bearer" or not rest.strip():
            return False
        return hmac.compare_digest(rest.strip(), self.token)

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
            headers["Access-Control-Allow-Methods"] = "POST, DELETE, OPTIONS"
            headers["Access-Control-Allow-Headers"] = (
                "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version"
            )
            headers["Access-Control-Expose-Headers"] = "Mcp-Session-Id"
            headers["Vary"] = "Origin"
        return headers

    def _json(self, status: int, payload: dict[str, Any], origin: str, headers: dict[str, str] | None = None) -> HttpResponse:
        extra = headers if headers is not None else self._cors(origin)
        extra["Content-Type"] = "application/json; charset=utf-8"
        return HttpResponse(status, extra, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _sse(self, payload: dict[str, Any], headers: dict[str, str]) -> HttpResponse:
        headers["Content-Type"] = "text/event-stream; charset=utf-8"
        data = json.dumps(payload, ensure_ascii=False)
        body = f"event: message\ndata: {data}\n\n".encode("utf-8")
        return HttpResponse(200, headers, body)

    def _rpc(
        self,
        status: int,
        request_id: Any,
        code: int,
        message: str,
        origin: str,
        accepted: set[str],
    ) -> HttpResponse:
        payload = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
        if "application/json" in accepted or "text/event-stream" not in accepted:
            return self._json(status, payload, origin)
        return self._sse(payload, self._cors(origin))


def media_type(value: str) -> str:
    return value.split(";", 1)[0].strip().lower()


def accept_types(value: str) -> set[str]:
    return {media_type(part) for part in value.split(",") if part.strip()}


def origin_key(origin: str) -> str:
    parsed = urlparse(origin.strip())
    host = (parsed.hostname or "").lower()
    if not parsed.scheme or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme.lower()}://{host}{port}"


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
