"""Pure routing rules. Match user input locally and never infer a work write."""
from __future__ import annotations

from typing import Iterable

WRITES = frozenset({
    "memory_save", "memory_save_batch", "memory_import_conversation", "records_ingest",
    "evolution_ingest", "evolution_run", "session_checkpoint", "memory_share",
})
QUERIES = frozenset({"memory_recall", "memory_brief", "records_search"})
SINGLE = frozenset({
    "memory_get", "memory_forget", "memory_forget_topic", "event_read", "grants_list",
    "operation_begin", "operation_close", "term_lookup", "evolution_continue",
})


def routable(name: str) -> bool:
    return name in WRITES | QUERIES | SINGLE or name.startswith(("kb_", "db_", "graph_", "skill_", "memory_rollup"))


def _texts(data) -> Iterable[str]:
    if isinstance(data, str):
        yield data.casefold()
    elif isinstance(data, dict):
        for value in data.values():
            yield from _texts(value)
    elif isinstance(data, list):
        for value in data:
            yield from _texts(value)


def matches(args: dict, keywords: dict[str, tuple[str, ...]], rules: list[dict]) -> list[dict]:
    values = {k: v for k, v in args.items() if k not in {
        "domain", "team", "profile", "device", "session_key", "sessionKey", "operation_id",
    }}
    text = "\n".join(_texts(values))
    candidates = []
    for domain, words in keywords.items():
        own = [r for r in rules if r.get("domain") == domain]
        for word in (*(r.get("project") for r in own), *words):
            if word and word.casefold() in text:
                entry = {"domain": domain, "reason": f"命中“{word}”"}
                teams = {r["team"] for r in own if r.get("team") and r.get("project") == word}
                if len(teams) == 1:
                    entry["team"] = teams.pop()
                candidates.append(entry)
                break
    return candidates


def write_domain(args: dict, binding: dict, candidates: list[dict]) -> str | dict:
    if "domain" in args:
        if not isinstance(args["domain"], str) or not args["domain"]:
            raise ValueError("写入必须选定一个域")
        return args["domain"]
    work = binding.get("domain", "personal")
    if not candidates and not (args.get("team") and work == "personal"):
        return work
    if len(candidates) == 1 and candidates[0]["domain"] == work:
        return work
    options = candidates.copy()
    if work != "personal" and not any(c["domain"] == work for c in options):
        options.append({"domain": work, "team": binding.get("team", ""), "reason": "当前会话绑定"})
    options.append({"domain": "personal"})
    return {
        "needsDomain": True, "candidates": options,
        "instruction": "请询问用户这条内容属于哪个域，再指定 domain 和必要的 team 重试，或先调用 domain_bind。",
    }


def query_domains(args: dict, binding: dict, candidates: list[dict], domains: list[str],
                  default_query: str = "personal") -> tuple[list[str], str]:
    if "domain" in args:
        selection = args["domain"]
        if selection == "all":
            return ["personal", *domains], ""
        if isinstance(selection, str):
            selection = [selection]
        if not isinstance(selection, list) or not selection or not all(isinstance(n, str) and n for n in selection):
            raise ValueError("请选择有效的域")
        return list(dict.fromkeys(selection)), ""
    work = binding.get("domain", "personal")
    if work != "personal":
        return ["personal", work], ""
    if binding.get("source") == "explicit":
        return ["personal"], ""
    if default_query == "all":
        return ["personal", *domains], ""
    return ["personal"], ""
