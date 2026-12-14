"""数据校验、固定抽样与无答案标注的历史转换。"""
from __future__ import annotations

import hashlib
import json
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATASET_REPO = "xiaowu0162/longmemeval-cleaned"
DATASET_FILE = "longmemeval_s_cleaned.json"
QUESTION_TYPES = {"single-session-user", "single-session-assistant", "single-session-preference",
                  "multi-session", "temporal-reasoning", "knowledge-update"}


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def date(value: str) -> str:
    """原数据无时区时固定按 UTC 解释，不借用评测机器时区。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("history and question timestamps must be non-empty strings")
    normalized = re.sub(r"\s*\([A-Za-z]+\)", "", value.strip())
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        parsed = datetime.strptime(normalized, "%Y/%m/%d %H:%M")
    return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat()


def load(path: Path) -> list[dict[str, Any]]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("dataset must be a non-empty JSON array")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("each dataset item must be an object")
        qid = row.get("question_id")
        if not isinstance(qid, str) or not qid or qid in seen:
            raise ValueError("question IDs must be non-empty and unique")
        seen.add(qid)
        if row.get("question_type") not in QUESTION_TYPES:
            raise ValueError(f"unknown question type for {qid}")
        if not isinstance(row.get("question"), str) or not row["question"].strip() or "answer" not in row:
            raise ValueError(f"missing question or answer for {qid}")
        date(row.get("question_date", ""))
        ids, dates, sessions = (row.get(key) for key in ("haystack_session_ids", "haystack_dates", "haystack_sessions"))
        if not all(isinstance(item, list) for item in (ids, dates, sessions)) or not (len(ids) == len(dates) == len(sessions)):
            raise ValueError(f"history fields have different lengths for {qid}")
        if any(not isinstance(item, str) or not item for item in ids):
            raise ValueError(f"invalid session IDs for {qid}")
        evidence = row.get("answer_session_ids", [])
        if not isinstance(evidence, list) or any(not isinstance(item, str) for item in evidence) or (not qid.endswith("_abs") and not set(evidence).issubset(ids)):
            raise ValueError(f"invalid evidence sessions for {qid}")
        for when, turns in zip(dates, sessions):
            date(when)
            if not isinstance(turns, list):
                raise ValueError(f"invalid history for {qid}")
            for turn in turns:
                if not isinstance(turn, dict) or turn.get("role") not in {"user", "assistant", "system"} or not isinstance(turn.get("content"), str):
                    raise ValueError(f"invalid history turn for {qid}")
    return rows


def select(rows: list[dict[str, Any]], limit: int, seed: int) -> list[dict[str, Any]]:
    """固定种子、分类轮询抽样，拒答题作为独立类别。"""
    if limit <= 0:
        raise ValueError("limit must be positive")
    rng = random.Random(seed)
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(rows, key=lambda item: item["question_id"]):
        groups.setdefault("abstention" if row["question_id"].endswith("_abs") else row["question_type"], []).append(row)
    for values in groups.values():
        rng.shuffle(values)
    chosen = []
    while len(chosen) < min(limit, len(rows)):
        for key in sorted(groups):
            if groups[key] and len(chosen) < limit:
                chosen.append(groups[key].pop())
    return chosen


def public_case(row: dict[str, Any]) -> dict[str, Any]:
    """白名单转换：答案、has_answer 和证据位置永不进入记忆进程。"""
    sessions = [{"id": sid, "index": index, "date": date(when), "turns": [
        {"role": turn["role"], "content": turn["content"]} for turn in turns
    ]} for index, (sid, when, turns) in enumerate(zip(row["haystack_session_ids"], row["haystack_dates"], row["haystack_sessions"]))]
    return {"question_id": row["question_id"], "question": row["question"],
            "question_date": date(row["question_date"]), "sessions": sorted(sessions, key=lambda item: item["date"])}


def batches(case: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for session in case["sessions"]:
        messages, sources = [], []
        for index, turn in enumerate(session["turns"]):
            if not turn["content"].strip():
                continue
            # 给 speaker 前缀留足空间；不触发产品层的 4000 字截断。
            for part, start in enumerate(range(0, len(turn["content"]), 3800)):
                text = turn["content"][start:start + 3800]
                if not text.strip():
                    continue
                messages.append({"content": text, "role": turn["role"], "occurredAt": session["date"]})
                sources.append({"session_id": session["id"], "session_index": session["index"], "date": session["date"], "turn_index": index, "part": part})
        for offset in range(0, len(messages), 100):
            result.append({"session_id": session["id"], "date": session["date"],
                           "messages": messages[offset:offset + 100], "sources": sources[offset:offset + 100]})
    return result


def retrieval_metrics(row: dict[str, Any], retrieved: list[dict[str, Any]]) -> dict[str, Any]:
    if row["question_id"].endswith("_abs"):
        return {"evidence_session_coverage": None, "any_evidence_hit": None, "abstention": True}
    gold = set(row.get("answer_session_ids", []))
    found = {source["session_id"] for hit in retrieved for source in hit["sources"]}
    return {"evidence_session_coverage": len(gold & found) / len(gold) if gold else None,
            "any_evidence_hit": bool(gold & found) if gold else None, "abstention": False}
