"""Local MCP gateway. Only an explicit destination or binding can send a write."""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
from pathlib import Path

from linkeemem import identity

from .binding import Bindings, current_binding
from .config import Config, load_config
from .merge import merge, tagged
from .route import QUERIES, WRITES, matches, query_domains, routable, write_domain
from .upstream import ToolRejected, Unavailable, Upstream

_LOG = logging.getLogger("linkeemem.gateway")
_TEXT = {"type": "string"}
_LIST = {"anyOf": [_TEXT, {"type": "array", "items": _TEXT, "minItems": 1}]}
_PROJECT_TOOLS = {"memory_save", "memory_save_batch", "memory_recall", "records_ingest",
                  "records_search", "db_import_records", "db_import_path", "kb_add_text",
                  "kb_add_file", "kb_add_path"}


class Gateway:
    def __init__(self, config: Config, *, transport=None):
        self.config = config
        self.upstreams = {name: Upstream(item, transport=transport) for name, item in config.upstreams.items()}
        self.enabled = bool(self.upstreams)
        self.bindings = Bindings(config.bindings)
        # Remote workers do not inherit a personal trace, credentials or context.
        self._pool = ThreadPoolExecutor(max_workers=max(1, min(16, len(self.upstreams))),
                                        thread_name_prefix="linkee-gateway") if self.enabled else None

    @classmethod
    def load(cls, *, team_mode: bool | None = None, path: Path | None = None) -> Gateway:
        return cls(load_config(team_mode=identity.enterprise() if team_mode is None else team_mode, path=path))

    def close(self) -> None:
        if self._pool:
            self._pool.shutdown(wait=False, cancel_futures=True)
        for client in self.upstreams.values():
            client.close()

    def health(self) -> dict:
        return {"enabled": self.enabled, "errors": list(self.config.errors),
                "upstreams": {name: client.status for name, client in self.upstreams.items()}}

    def instructions(self, base: str) -> str:
        if not self.enabled:
            return identity.instructions(base)
        return ("这是记忆网关，连接了个人域和以下工作域：" + "、".join(self.upstreams)
                + "。开始工作会话时先调 domain_bind 绑定工作域。收到 needsDomain 时请先问用户归属，再指定域写入。"
                + "回答时说明每条记忆的来源。 " + base)

    def tools(self, definitions: list[dict]) -> list[dict]:
        if not self.enabled:
            return definitions
        tools = deepcopy(definitions)
        for item in tools:
            name = item["name"]
            if routable(name):
                props = item.setdefault("inputSchema", {}).setdefault("properties", {})
                for field in ("domain", "team"):
                    props[field] = deepcopy(_LIST if name in QUERIES else _TEXT)
                props.setdefault("session_key", dict(_TEXT))
        for name, description, fields in (
            ("domains_list", "列出可用的域、团队和当前绑定。", ("session_key",)),
            ("domain_bind", "绑定本次会话的域、团队和项目。指定 personal 解除工作域绑定。",
             ("domain", "team", "project", "session_key")),
        ):
            tools.append({"name": name, "description": description, "inputSchema": {
                "type": "object", "properties": {key: dict(_TEXT) for key in fields},
                "required": ["domain"] if name == "domain_bind" else [], "additionalProperties": False,
            }})
        for tool in tools:
            description = str(tool.get("description") or "").removeprefix(identity.tag())
            tool["description"] = "【记忆网关】" + description
        return tools

    def _validate(self, domain: str) -> None:
        if not isinstance(domain, str) or domain != "personal" and domain not in self.upstreams:
            raise ValueError("无效或不可用的工作域，请调用 domains_list 确认")

    def _remote(self, domain: str, name: str, args: dict, binding: dict) -> dict:
        client = self.upstreams[domain]
        payload = dict(args)
        payload.pop("profile", None)
        if domain == binding["domain"] and ("team" not in args or args["team"] == binding.get("team")):
            if binding["team"]:
                payload.setdefault("team", binding["team"])
            if binding["project"] and name in _PROJECT_TOOLS:
                payload.setdefault("project", binding["project"])
        start = time.monotonic()
        count = 0
        try:
            page = client.call(name, payload)
            if name in QUERIES and not isinstance(page.get("results"), list):
                raise Unavailable("上游未返回有效结果")
            count = len(page["results"]) if isinstance(page.get("results"), list) else 1
            team = payload.get("team", "")
            if team == "*" or not isinstance(team, str):
                team = ""
            if name in QUERIES:
                return page
            return tagged(page, domain, team or page.get("team") or page.get("profile", ""), name)
        finally:
            _LOG.info("domain=%s tool=%s elapsed_ms=%.1f count=%d",
                      domain, name or "initialize", (time.monotonic() - start) * 1000, count)

    def _parallel(self, domains, name, args, binding, local):
        start = time.monotonic()
        pending = {d: self._pool.submit(self._remote, d, name, args, binding)
                   for d in domains if d != "personal"}
        pages, notes = {}, []
        if "personal" in domains:
            pages["personal"] = local()
        for domain, task in pending.items():
            timeout = self.upstreams[domain].endpoint.timeout_seconds
            wait([task], timeout=max(0, start + timeout - time.monotonic()))
            if not task.done():
                task.cancel()
                notes.append(f"{domain} 超时，已跳过")
                continue
            try:
                pages[domain] = task.result()
            except (ToolRejected, Unavailable) as exc:
                notes.append(f"{domain} {exc}")
        return pages, notes

    def _list(self, binding: dict) -> dict:
        pages, notes = self._parallel(list(self.upstreams), "", {}, binding, None)
        domains = [{"name": "personal", "description": identity.domain_description(),
                    "teams": [], "status": "ready"}]
        for name, client in self.upstreams.items():
            team_schema = client.tools.get("memory_recall", {}).get("properties", {}).get("team", {})
            selectors = team_schema.get("oneOf") or [team_schema]
            available = [team for team in selectors[0].get("enum", []) if team != "*"]
            teams = client.server_info.get("teams") or available or sorted({
                rule["team"] for rule in self.config.bindings if rule["domain"] == name and rule.get("team")
            })
            domains.append({"name": name, "description": client.description, "teams": teams,
                            "serverInfo": client.server_info, "status": client.status if name in pages else "unavailable"})
        return {"domains": domains, **({"note": "；".join(notes)} if notes else {})}

    def dispatch(self, name: str, arguments: dict, caller: str, local) -> dict:
        if not self.enabled:
            return local(name, arguments, caller)
        if not isinstance(arguments, dict):
            raise ValueError("arguments 必须是对象")
        if name == "domain_bind":
            self._validate(arguments.get("domain"))
        binding = self.bindings.resolve(arguments, caller, bind=name == "domain_bind")
        token = current_binding.set(binding)
        try:
            result = self._dispatch(name, dict(arguments), binding, caller, local)
            return {"binding": binding, **{key: value for key, value in result.items() if key != "binding"}}
        finally:
            current_binding.reset(token)

    def _dispatch(self, name, args, binding, caller, local):
        if name == "domain_bind":
            return {}
        if name == "domains_list":
            return self._list(binding)
        if not routable(name):
            return local(name, args, caller)

        candidates = []
        if name in WRITES and "domain" not in args:
            candidates = matches(args, {key: u.keywords for key, u in self.upstreams.items()}, self.config.bindings)
        args.pop("session_key", None)

        def personal():
            payload = {key: value for key, value in args.items() if key not in ("domain", "team")}
            return tagged(local(name, payload, caller), "personal", "", name)

        if name in QUERIES:
            domains, reason = query_domains(args, binding, candidates, list(self.upstreams), self.config.default_query)
            for domain in domains:
                self._validate(domain)
            args.pop("domain", None)
            if name == "memory_brief":
                args.setdefault("sections", ["member", "team", "session"])
            pages, notes = self._parallel(domains, name, args, binding, personal)
            if reason:
                notes.append(reason)
            default = 8 if name == "memory_recall" else 20
            try:
                limit = max(1, int(args.get("limit") or args.get("top_k") or default))
            except (ValueError, TypeError, OverflowError):
                limit = default
            key = "limit" if name == "memory_brief" else "topK"
            if type(pages.get("personal", {}).get(key)) is int:
                limit = pages["personal"][key]
            return merge(name, pages, binding, min(limit, 50 if name == "memory_brief" else 100), notes)

        explicit = "domain" in args
        if name in WRITES:
            destination = write_domain(args, binding, candidates)
            if isinstance(destination, dict):
                return destination
        else:
            destination = args.get("domain", binding["domain"])
        if name in {"memory_get", "memory_forget"} and "::" in str(args.get("id") or ""):
            encoded, _, raw = str(args["id"]).partition("::")
            if not raw or explicit and destination != encoded:
                raise ValueError("记忆编号与指定域不匹配")
            destination, args["id"] = encoded, raw
        args.pop("domain", None)
        self._validate(destination)
        if destination != "personal":
            return self._remote(destination, name, args, binding)
        result = personal()
        if name in WRITES and not explicit:
            result["routed"] = {"domain": "personal", "reason": "没有命中任何工作域的关键词"}
        return result
