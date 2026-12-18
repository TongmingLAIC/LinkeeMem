"""Merge per-domain ranked pages without moving their content to storage."""
from __future__ import annotations


def _item(item: dict, domain: str, team: str) -> dict:
    row = {**item, "domain": domain, "team": item.get("team") or team}
    if domain != "personal" and row.get("id"):
        row["id"] = f"{domain}::{row['id']}"
    for field in ("events", "evidence"):
        if field in row:
            row[field] = _tag(row[field], domain)
    return row


def _tag(value, domain: str):
    if isinstance(value, list):
        return [_tag(v, domain) for v in value]
    return {**value, "domain": domain} if isinstance(value, dict) else value


def tagged(page: dict, domain: str, team: str, name: str) -> dict:
    result = {**page, "domain": domain}
    if domain != "personal":
        if team:
            result.setdefault("team", team)
        if name.startswith("memory_") and result.get("id"):
            result["id"] = f"{domain}::{result['id']}"
        if name.startswith("memory_") and isinstance(result.get("item"), dict):
            result["item"] = _item(result["item"], domain, team)
        if name.startswith("memory_") and isinstance(result.get("ids"), list):
            result["ids"] = [f"{domain}::{v}" for v in result["ids"]]
    for field in ("results", "items"):
        if isinstance(page.get(field), list):
            result[field] = [
                _item(row, domain, team) if isinstance(row, dict) else row for row in page[field]
            ]
    for field in ("events", "evidence"):
        if field in result:
            result[field] = _tag(result[field], domain)
    if isinstance(page.get("sections"), dict):
        result["sections"] = {
            key: {**section, "items": [_item(row, domain, team) for row in section.get("items", [])]}
            for key, section in page["sections"].items() if isinstance(section, dict)
        }
    return result


def merge(name: str, pages: dict[str, dict], binding: dict, limit: int, notes: list[str]) -> dict:
    work = [domain for domain in pages if domain != "personal"]
    bound = binding["domain"] if binding["domain"] in work else None
    capped = bound or (work[0] if len(work) == 1 else None)
    source = pages.get("personal") or next(iter(pages.values()), {})
    result = {**source, "domain": next(iter(pages)) if len(pages) == 1 else "gateway"}
    rows = []
    has_more = False
    for index, (domain, page) in enumerate(pages.items()):
        has_more |= bool(page.get("hasMore"))
        if page.get("note"):
            notes.append(str(page["note"]))
        seen = set()
        for rank, item in enumerate(page.get("results", []), 1):
            if not isinstance(item, dict):
                continue
            key = (item.get("team"), item.get("id"))
            if item.get("id") and key in seen:
                continue
            seen.add(key)
            # IDs are scoped to the source domain and team. No cross-domain
            # deduplication by text, so one contribution per ranked item.
            if domain == capped and len(pages) > 1 and rank > max(1, limit // 2):
                has_more = True
                continue
            team = str(item.get("team") or page.get("team") or "")
            rows.append((1 / (60 + rank), index, _item(item, domain, team)))
    rows.sort(key=lambda entry: (-entry[0], entry[1]))
    hits = [item for _, _, item in rows[:limit]]
    result.update(results=hits, count=len(hits), hasMore=has_more or len(rows) > limit)
    if name == "memory_brief":
        result["limit"] = limit
    else:
        result["topK"] = limit
    if "quota" in result:
        result["quota"] = {layer: sum(row.get("layer") == layer for row in hits) for layer in ("team", "member")}
    for key in ("events", "evidence"):
        if any(key in page for page in pages.values()):
            result[key] = [
                _tag(row, domain)
                for domain, page in pages.items() if key in page
                for row in (page[key] if isinstance(page[key], list) else [page[key]])
            ]
    if name == "memory_brief":
        sections = pages.get("personal", {}).get("sections", {})
        selected = ({"member": {**sections["member"], "items": [
            _item(row, "personal", "") for row in sections["member"].get("items", [])
        ]}} if "member" in sections else {})
        if bound:
            selected.update({key: {**block, "items": [
                _item(row, bound, str(row.get("team") or pages[bound].get("team") or ""))
                for row in block.get("items", [])
            ]} for key, block in pages[bound].get("sections", {}).items() if key in ("team", "session")})
        if any("sections" in page for page in pages.values()):
            result["sections"] = selected
    if notes:
        result["note"] = "；".join(dict.fromkeys(notes))
    return result
