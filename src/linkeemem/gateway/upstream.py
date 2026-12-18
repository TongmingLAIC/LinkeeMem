"""A lazy, memory-only MCP client for a single configured work domain."""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any
from uuid import uuid4

import httpx

from .config import Endpoint


class Unavailable(RuntimeError):
    """A transport or protocol error. Never include the remote response here."""


class ToolRejected(RuntimeError):
    """A reachable server declined the call. Do not retry or fall back to local."""


class _Expired(Exception):
    pass


class Upstream:
    def __init__(self, endpoint: Endpoint, *, transport: httpx.BaseTransport | None = None):
        self.endpoint = endpoint
        self._client = httpx.Client(transport=transport, trust_env=False, follow_redirects=False,
                                    timeout=endpoint.timeout_seconds)
        self._lock = threading.Lock()
        self._session = ""
        self._ready = False
        self._protocol = "2025-06-18"
        self._failures = 0
        self._retry_after = 0.0
        self.server_info: dict[str, Any] = {}
        self.instructions = ""
        self.description = ""
        self.tools: dict[str, dict] = {}
        self.terms: tuple[str, ...] = ()
        self._refresh_terms_at = 0.0

    def close(self) -> None:
        self._client.close()

    @property
    def status(self) -> str:
        if self._retry_after > time.monotonic():
            return "unavailable"
        if self._failures:
            return "degraded"
        return "ready" if self._ready else "idle"

    @property
    def keywords(self) -> tuple[str, ...]:
        words = self.endpoint.keywords or tuple(
            part.strip() for part in re.split(r"[，,、。；;：:\s]+", self.description) if part.strip()
        )
        return tuple(dict.fromkeys((*words, *self.terms)))

    def _rpc(self, method: str, params: dict, deadline: float, *, notify: bool = False) -> dict:
        left = deadline - time.monotonic()
        if left <= 0:
            raise Unavailable("上游超时")
        headers = {"Accept": "application/json, text/event-stream",
                   "Authorization": "Bearer " + self.endpoint.token}
        if method != "initialize":
            headers["MCP-Protocol-Version"] = self._protocol
            if self._session:
                headers["Mcp-Session-Id"] = self._session
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            body["id"] = uuid4().hex
        with self._client.stream("POST", self.endpoint.url, headers=headers, json=body, timeout=left) as response:
            if response.status_code == 404 and self._session:
                raise _Expired
            if response.status_code in (401, 403):
                raise ToolRejected("上游拒绝授权")
            response.raise_for_status()
            if method == "initialize":
                self._session = response.headers.get("Mcp-Session-Id", "")
            if notify:
                return {}
            if response.headers.get("content-type", "").lower().startswith("text/event-stream"):
                lines = []
                for line in response.iter_lines():
                    if time.monotonic() >= deadline:
                        raise Unavailable("上游超时")
                    if line.startswith("data:"):
                        lines.append(line[5:].lstrip())
                    elif not line and lines:
                        event = json.loads("\n".join(lines))
                        lines.clear()
                        if isinstance(event, dict) and event.get("id") == body["id"]:
                            break
                else:
                    raise Unavailable("上游未返回结果")
            else:
                response.read()
                event = response.json()
        if time.monotonic() >= deadline:
            raise Unavailable("上游超时")
        if not isinstance(event, dict) or event.get("id") != body["id"]:
            raise Unavailable("上游响应编号错误")
        if event.get("error"):
            raise ToolRejected("上游拒绝请求")
        result = event.get("result")
        if not isinstance(result, dict) or self.endpoint.token in json.dumps(result, ensure_ascii=False):
            raise Unavailable("上游响应无效")
        return result

    def _initialize(self, deadline: float) -> None:
        hello = self._rpc("initialize", {
            "protocolVersion": self._protocol, "capabilities": {},
            "clientInfo": {"name": "linkeemem-gateway", "version": "0.3.0"},
        }, deadline)
        self._protocol = hello.get("protocolVersion") or self._protocol
        self._rpc("notifications/initialized", {}, deadline, notify=True)
        tools = self._rpc("tools/list", {}, deadline)
        self.tools = {t["name"]: t.get("inputSchema", {}) for t in tools["tools"]}
        self.server_info = hello.get("serverInfo") or {}
        if not isinstance(self.server_info, dict):
            raise Unavailable("上游握手格式错误")
        self.instructions = str(hello.get("instructions") or "")
        label = re.search(r"存放[：:]([^。\n]+)", self.instructions)
        self.description = str(hello.get("domain_description")
                               or self.server_info.get("domain_description")
                               or (label.group(1) if label else ""))[:200]
        self._ready = True

    def _tool(self, name: str, args: dict, deadline: float) -> dict:
        response = self._rpc("tools/call", {"name": name, "arguments": args}, deadline)
        if response.get("isError"):
            raise ToolRejected(f"上游拒绝执行 {name}")
        value = response.get("structuredContent")
        if value is None:
            value = json.loads(response["content"][0]["text"])
        if not isinstance(value, dict) or self.endpoint.token in json.dumps(value, ensure_ascii=False):
            raise Unavailable("上游结果格式错误")
        return value

    def _terms(self, deadline: float) -> None:
        if (time.monotonic() < self._refresh_terms_at
                or "list" not in self.tools.get("term_lookup", {}).get("properties", {})):
            return
        self._refresh_terms_at = time.monotonic() + 600
        try:
            entries = self._tool("term_lookup", {"list": True}, deadline).get("terms", [])
        except ToolRejected:
            return
        self.terms = tuple(
            word for item in entries if isinstance(item, dict)
            for word in (item.get("term"), *item.get("aliases", [])) if isinstance(word, str) and word
        )

    def call(self, name: str = "", args: dict | None = None) -> dict:
        deadline = time.monotonic() + self.endpoint.timeout_seconds
        if not self._lock.acquire(timeout=self.endpoint.timeout_seconds):
            raise Unavailable("上游超时")
        try:
            if time.monotonic() < self._retry_after:
                raise Unavailable("上游暂不可用")
            try:
                for attempt in range(2):
                    try:
                        if not self._ready:
                            self._initialize(deadline)
                        self._terms(deadline)
                        result = self._tool(name, args or {}, deadline) if name else {}
                        break
                    except _Expired:
                        self._session, self._ready = "", False
                        if attempt:
                            raise Unavailable("上游会话已失效")
                self._failures = 0
                self._retry_after = 0.0
                return result
            except ToolRejected:
                self._failures = 0
                raise
            except (httpx.HTTPError, ValueError, TypeError, AttributeError, LookupError, Unavailable) as exc:
                self._failures += 1
                if self._failures >= 3:
                    self._retry_after = time.monotonic() + 60
                if isinstance(exc, (httpx.TimeoutException, Unavailable)):
                    raise Unavailable("上游超时或暂不可用") from None
                raise Unavailable("上游不可用") from None
        finally:
            self._lock.release()
