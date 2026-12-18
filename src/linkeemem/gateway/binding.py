"""Resolve one gateway session without sharing its binding across clients."""
from __future__ import annotations

import contextvars
import fnmatch
import os
import threading
from collections import OrderedDict
from urllib.parse import unquote, urlsplit

from linkeemem.device import current_client_info, current_request_headers

current_binding: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar("gateway_binding", default=None)
current_roots: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("gateway_roots", default=())


def _path(value: str) -> str:
    if value.startswith("file://"):
        uri = urlsplit(value)
        value = ("//" + uri.netloc if uri.netloc else "") + uri.path
        if len(value) >= 3 and value[0] == "/" and value[2] == ":":
            value = value[1:]
    return os.path.normcase(unquote(value)).replace("\\", "/").rstrip("/")


def _match(root: str, pattern: str) -> bool:
    path, glob = _path(root), _path(pattern)
    return fnmatch.fnmatchcase(path, glob) or (glob.endswith("/**") and path == glob[:-3])


def _binding(values: dict, source: str) -> dict[str, str]:
    return {"domain": values.get("domain", "personal"), "team": values.get("team", ""),
            "project": values.get("project", ""), "source": source}


class Bindings:
    def __init__(self, rules: list[dict[str, str]]) -> None:
        self.rules = rules
        self._sessions: OrderedDict[tuple[bool, str, str], dict[str, str]] = OrderedDict()
        self._lock = threading.Lock()

    def resolve(self, args: dict, caller: str, *, bind: bool = False) -> dict[str, str]:
        request_headers = current_request_headers.get()
        headers = {k.lower(): v for k, v in (request_headers or {}).items()}
        is_http = request_headers is not None
        session = headers.get("mcp-session-id", "")
        key = str(args.get("session_key") or args.get("sessionKey") or "")
        if bind and is_http and not session and not key:
            raise ValueError("HTTP 绑定需要 MCP 会话号或 session_key")
        with self._lock:
            if bind:
                if not all(isinstance(args.get(k, ""), str) for k in ("domain", "team", "project")):
                    raise ValueError("domain、team、project 应为字符串")
                # An explicit unbind suppresses automatic client/path matches too.
                values = {} if args["domain"] == "personal" else args
                self._sessions[is_http, session, key] = _binding(values, "explicit")
                self._sessions.move_to_end((is_http, session, key))
                if len(self._sessions) > 4096:
                    self._sessions.popitem(last=False)
            for candidate in ((is_http, session, key), (is_http, session, "")):
                if candidate in self._sessions:
                    self._sessions.move_to_end(candidate)
                    return dict(self._sessions[candidate])
        roots = (*current_roots.get(), os.getenv("LINKEE_CLIENT_CWD", ""), headers.get("x-linkee-cwd", ""))
        for rule in self.rules:
            if rule.get("path") and any(_match(path, rule["path"]) for path in roots if path):
                return _binding(rule, "path")
        client = (current_client_info.get() or {}).get("name") or caller
        for rule in self.rules:
            if rule.get("client") and fnmatch.fnmatchcase(client, rule["client"]):
                return _binding(rule, "client")
        return _binding({}, "none")
