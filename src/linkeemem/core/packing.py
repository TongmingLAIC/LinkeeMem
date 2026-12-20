"""先放结论，再放可见的引文，最后用剩余预算展示原文。"""
from __future__ import annotations

import math
import re
from collections import Counter

from .search_text import query_terms

_BREAK = re.compile(r"(?<=[。！？；])|(?<=[.!?;])\s+")


def _centers(query: str, rows: list[dict]) -> dict[str, int]:
    """只从可见候选中选择匹配问题的原句。低频词优先，不缓存正文。"""
    wanted = set(query_terms(query))
    spans = []
    counts: Counter[str] = Counter()
    for row in rows:
        start = 0
        for line in row["content"].splitlines(keepends=True):
            bounds = [0]
            if len(line) > 200:
                bounds.extend(m.end() for m in _BREAK.finditer(line))
            bounds.append(len(line))
            for lo, hi in zip(bounds, bounds[1:]):
                width = hi - lo
                if not width:
                    continue
                parts = math.ceil(width / 160) if width > 200 else 1
                for i in range(parts):
                    a, b = lo + i * width // parts, lo + (i + 1) * width // parts
                    matched = wanted.intersection(query_terms(line[a:b]))
                    counts.update(matched)
                    spans.append((row["id"], start + (a + b) // 2, matched))
            start += len(line)
    weights = {word: 1 + math.log((1 + len(spans)) / (1 + n)) for word, n in counts.items()}
    centers, best = {}, {}
    for key, center, matched in spans:
        score = math.fsum(weights[word] for word in matched)
        if score > best.get(key, 0):
            centers[key], best[key] = center, score
    return centers


def pack(memories: list[dict], segments: list[dict], filters: dict, top_k: int,
         budget: int, *, note: str = "", query: str = "") -> dict:
    """正文按字符计数。results 是兼容视图，和分组结果共享同一份预算。"""
    top_k = max(1, min(top_k, 100))
    budget = max(1, min(budget, 50000))
    mixed = not filters.get("layer") and {r["layer"] for r in memories + segments} == {"team", "member"}
    team_cap = filters.get("team_cap")
    if team_cap is None:
        team_cap = max(1, top_k // 2)
    team_left = budget // 2 if mixed else budget
    left = budget
    counts = {"member": 0, "team": 0}
    selected: list[dict] = []
    records: list[dict] = []
    more = False

    def clip(text: str, layer: str, limit: int) -> str:
        nonlocal team_left, left
        n = min(limit, left, team_left if layer == "team" else left, len(text))
        left -= n
        if layer == "team":
            team_left -= n
        return text[:n]

    def collect(rows: list[dict], output: list[dict]) -> None:
        nonlocal more
        head = rows[:top_k - len(selected) - len(records)]
        tight = query and left and sum(len(row["content"]) for row in head) > left
        centers = _centers(query, head) if tight else {}
        # 紧张时保留首条的上下文，再把余量分给后面几条。能放下全文时不截取。
        slots = min(len(head), 5, max(1, left // 160)) if tight else 1
        for row in rows:
            if len(selected) + len(records) >= top_k or not left:
                more = True
                break
            layer = row["layer"]
            if mixed and layer == "team" and counts[layer] >= team_cap:
                more = True
                continue
            remaining = max(1, slots - len(output))
            room = math.ceil(left / remaining)
            if not output:
                room = max(room, left // 2)
            content = clip(row["content"], layer, room)
            if not content:
                more = True
                continue
            item = {**row, "content": content}
            if len(content) < len(row["content"]):
                item["truncated"] = more = True
                center = centers.get(row["id"], 0)
                start = max(0, min(center - len(content) // 2, len(row["content"]) - len(content)))
                item["content"] = row["content"][start:start + len(content)]
                item["offset"] = row.get("offset", 0) + start
            output.append(item)
            counts[layer] += 1

    collect(memories, selected)
    for item in selected:
        quotes = item.pop("_quotes", [])
        item.setdefault("evidenceIds", [q["id"] for q in quotes])
        if "evidence" not in filters.get("include", ()):
            continue
        # 多团队合并时只对各团队已经审核过的引文再次应用总预算。
        entries = item.get("evidence", []) or [
            {"source_kind": "segment", "source_ref": q["id"], "locator": q["locator"],
             "quote": q["content"]} for q in quotes
        ]
        item["evidence"] = []
        for entry in entries:
            text = clip(entry["quote"], item["layer"], 200)
            if not text:
                more = True
                break
            short = len(text) < len(entry["quote"])
            if len(text) < min(200, len(entry["quote"])):
                more = True
            item["evidence"].append({**entry, "quote": text, **({"truncated": True} if short else {})})
    collect(segments, records)
    for record in records:
        record["evidenceIds"] = []
    return {"results": selected + records, "count": len(selected) + len(records), "quota": counts,
            "memories": selected, "segments": records, "budget": budget, "chars": budget - left,
            "hasMore": more, "topK": top_k, **({"note": note} if note else {})}
