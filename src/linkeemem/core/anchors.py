# Adapted from OS-Memory hypermem/standardization.py and grounding.py (Apache-2.0); modified.
"""记录中的具名标识符。手机号和邮箱只参与检索。"""
from __future__ import annotations

import re

STRONG = frozenset({"order_id", "transaction_id", "tracking_id", "reservation_id"})
_LABELS = {
    "order_id": r"order[_\s]*(?:id|number|no\.?)|order(?=\s*#)|订单(?:号|编号)",
    "transaction_id": r"transaction[_\s]*(?:id|number|no\.?)|交易(?:号|编号)|流水号",
    "tracking_id": r"tracking[_\s]*(?:id|number|no\.?)|运单号|快递单号",
    "reservation_id": r"reservation[_\s]*(?:id|number|no\.?)|预订号|预定号|订座号",
}
PATTERNS = {
    kind: re.compile(r"(?<![A-Za-z])(?:" + label + r")\s*[:：#=]?\s*([A-Za-z0-9][A-Za-z0-9_-]{3,})", re.I)
    for kind, label in _LABELS.items()
}
PATTERNS.update({
    "phone": re.compile(r"(?<!\d)(?:\+86[- ]?)?(1[3-9]\d{9})(?!\d)"),
    "email": re.compile(r"(?<![A-Za-z0-9.+_-])([A-Za-z0-9.+_-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"),
})


def extract(record_text: str, given: list[dict] | None = None) -> list[dict]:
    found = {}
    for item in given if isinstance(given, list) else ():
        if not isinstance(item, dict):
            continue
        kind, value = item.get("kind"), item.get("value")
        if isinstance(kind, str) and kind in PATTERNS and isinstance(value, str) and value.strip():
            value = value.strip().upper()
            found[kind, value] = dict(kind=kind, value=value, quality=0.95, method="given")
    for kind, pattern in PATTERNS.items():
        for match in pattern.finditer(record_text):
            value = match[1].upper()
            found.setdefault((kind, value), dict(kind=kind, value=value, quality=0.85, method="regex"))
    return list(found.values())


def identity_anchors(anchors: list[dict]) -> list[tuple[str, str]]:
    values: dict[str, set[str]] = {}
    eligible = set()
    for anchor in anchors:
        kind, value = anchor["kind"], anchor["value"]
        if kind in STRONG:
            values.setdefault(kind, set()).add(value)
            if anchor["quality"] >= 0.8:
                eligible.add((kind, value))
    return sorted((kind, value) for kind, value in eligible if len(values[kind]) == 1)
