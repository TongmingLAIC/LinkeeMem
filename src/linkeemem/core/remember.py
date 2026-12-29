"""直接写记忆、核对证据及值型记忆取代。调用方负责包在一次写事务里。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

from . import entities
from .model import MemoryDraft, utc_time
from .search_text import content_key, index_terms

WriteResult = tuple[str, bool, list[str], list[str]]

_ACTIVE = """s.status = 'active' AND s.archived_at = ''
             AND (s.expires_at = '' OR julianday(s.expires_at) > julianday(?))"""


def _citations(db: sqlite3.Connection, draft: MemoryDraft, now: str) -> list[sqlite3.Row]:
    """每条出处均按记忆的归属复核，不能仅凭知道片段 id 建立关联。"""
    rows = []
    for ref in dict.fromkeys(draft.evidence):
        row = db.execute(
            f"""SELECT s.id, s.text, s.occurred_at FROM segments s JOIN sources src ON src.id = s.source_id
                WHERE s.id = ? AND src.person = ? AND src.layer = ? AND src.project = ? AND {_ACTIVE}""",
            (ref, draft.person, draft.layer, draft.project, now),
        ).fetchone()
        if row is None:
            raise ValueError("evidence 中有不可用片段，请选择同人、同层、同项目下有效的片段 id")
        rows.append(row)
    return rows


def _link(db: sqlite3.Connection, item_id: str, citations: list[sqlite3.Row], now: str,
          method: str = "agent") -> None:
    for segment in citations:
        existing = db.execute(
            "SELECT withdrawn_at FROM evidence WHERE memory_id = ? AND segment_id = ?",
            (item_id, segment["id"]),
        ).fetchone()
        if existing:
            if existing["withdrawn_at"]:
                raise ValueError("evidence 中的引用已撤回，请提供新的片段")
            continue
        db.execute(
            "INSERT INTO evidence(memory_id, segment_id, method, created_at) VALUES (?, ?, ?, ?)",
            (item_id, segment["id"], method, now),
        )


def _metadata(draft: MemoryDraft) -> str:
    # 归属、时间、证据及取代关系以专用字段为准。保留经验自身的审批状态等扩展信息。
    extra = dict(draft.metadata)
    for key in ("_evidence", "evidence", "supersedes", "superseded_by", "occurredAt", "occurred_at",
                "sessionKey", "session_id", "scope", "profile", "content_key", "confidence", "subject",
                "conflict_group", "conflictGroup", "no_evidence", "last_confirmed_at"):
        extra.pop(key, None)
    extra.update(
        person=draft.person, layer=draft.layer, project=draft.project, origin=draft.origin,
        source_tier="direct",
    )
    if not draft.evidence:
        extra["no_evidence"] = True
    if draft.occurred_at:
        extra["occurredAt"] = draft.occurred_at
    if draft.session_id:
        extra["sessionKey"] = draft.session_id
    if draft.supersedes:
        extra["supersedes"] = draft.supersedes
    try:
        return json.dumps(extra, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("metadata 必须是可序列化的 JSON 对象") from None


def _check_replacement(db: sqlite3.Connection, draft: MemoryDraft) -> sqlite3.Row:
    old = db.execute(
        "SELECT id, status, person, layer, project, conflict_group, valid_from, public_kind, metadata "
        "FROM memories WHERE id = ?",
        (draft.supersedes,),
    ).fetchone()
    if old is None:
        raise ValueError("supersedes 指向的记忆不存在，请确认原记忆 id")
    if old["status"] != "active":
        raise ValueError("supersedes 指向的记忆已被替换或删除，请指定有效记忆")
    if old["project"] != draft.project:
        raise ValueError("supersedes 不能跨项目替换，请指定原项目")
    if old["person"] != draft.person:
        raise ValueError("supersedes 只能替换同一个人的记忆")
    if old["layer"] != draft.layer:
        # 已通过的团队经验由其作者修订时，新版本先写回作者自己的层等待再评测。
        approved = old["public_kind"] == "experience" and _approved(old["metadata"])
        if not approved:
            raise ValueError("supersedes 不能跨个人记忆和团队记忆替换")
    return old


def _approved(metadata: str) -> bool:
    try:
        return json.loads(metadata or "{}").get("status") == "approved"
    except (TypeError, ValueError):
        return False


_CHANGE = re.compile(
    r"改成|改为|改用|改回|换成|换用|调整为|更正为|变更为|更新为|切换到|"
    r"\b(?:switched to|changed to|now use|instead use)\b", re.IGNORECASE,
)
_UNCERTAIN = re.compile(
    r"不|没有|没打算|没改|别|未|不要|无须|计划|拟|考虑|打算|准备|建议|可能|如果|是否|能否|要不要|"
    r"\b(?:not|never|maybe|should|might|don't|didn't|if)\b", re.IGNORECASE,
)


def _changes(text: str) -> list[tuple[str, str]]:
    """改口必须是明确陈述；否定、计划、提问只提示冲突。"""
    changes = []
    for part in re.split(r"[。；;！!\n]+", text):
        if re.search(r"[?？]|吗|么[，,]?$", part):
            continue
        for clause in re.split(r"[，,]", part):
            match = _CHANGE.search(clause)
            if not match or _UNCERTAIN.search(clause):
                continue
            target = clause[match.end():].strip(" \t：:。.!“”「」‘’'\"")
            if target:
                changes.append((clause[:match.start()].strip(), target))
    return changes


def _citation_changes(draft: MemoryDraft, quote: str) -> bool:
    """引用里改的是同一项，且新值要和断言相符。不能借另一件事的改口覆盖旧值。"""
    text = draft.text.casefold().strip(" \t。.!！")
    for topic, target in _changes(quote):
        target = target.casefold()
        # 只认完整的值，避免把 128、28 或 v10、v1 当作同一项。
        if not re.search(r"(?<![a-z0-9.])" + re.escape(target) + r"(?![a-z0-9.])", text):
            continue
        topic = re.sub(r"^(?:请|现在|以后|已经|从今天起|把|将|我们|我)+", "", topic).casefold()
        topic = re.sub(r"(?:已经|已|现|现在|统一)$", "", topic)
        if not topic or topic in text or topic in draft.subject.casefold():
            return True
    return False


def _correction_time(draft: MemoryDraft, citations: list[sqlite3.Row], now: str) -> str:
    direct = _changes(draft.text)
    if not direct and (_UNCERTAIN.search(draft.text) or re.search(r"[?？]|吗", draft.text)):
        return ""
    quotes = [row for row in citations if _citation_changes(draft, row["text"])]
    if not quotes and not direct:
        return ""
    # 有日期的改口原话迟到时，不可按今天的写入时间覆盖新值。
    latest = max((utc_time(row["occurred_at"]) for row in quotes), default="")
    return draft.occurred_at or latest or now


def _values(db: sqlite3.Connection, draft: MemoryDraft) -> list[sqlite3.Row]:
    # 未指明主题时无法判断两条偏好是不是在谈同一件事。过程类记忆也允许多个版本并存。
    if not draft.subject or draft.kind not in ("fact", "preference", "decision"):
        return []
    return db.execute(
        """SELECT id, valid_from, content_key, conflict_group,
                  max(valid_from, coalesce(json_extract(metadata, '$.last_confirmed_at'), '')) AS last_known
           FROM memories
           WHERE person = ? AND layer = ? AND project = ? AND subject = ? AND subject <> ''
             AND kind = ? AND scope = ? AND (scope <> 'session' OR session_id = ?)
             AND status = 'active' AND id <> ? ORDER BY recorded_at DESC, rowid DESC""",
        (draft.person, draft.layer, draft.project, draft.subject, draft.core_kind,
         draft.scope, draft.session_id, draft.supersedes),
    ).fetchall()


def _duplicate(db: sqlite3.Connection, draft: MemoryDraft, values: list[sqlite3.Row]) -> str:
    # 不同时间再次确认同一值时只补出处。一般记忆仍需事件时间一致才能折叠。
    if values and not draft.supersedes:
        return next((r["id"] for r in values if r["content_key"] == draft.content_key), "")
    row = db.execute(
        """SELECT id FROM memories
           WHERE content_key = ? AND public_kind = ? AND scope = ? AND subject = ?
             AND (scope <> 'session' OR session_id = ?)
             AND person = ? AND layer = ? AND project = ? AND occurred_at = ?
             AND status = 'active' AND id <> ? ORDER BY recorded_at DESC, id LIMIT 1""",
        (draft.content_key, draft.kind, draft.scope, draft.subject, draft.session_id, draft.person,
         draft.layer, draft.project, draft.occurred_at, draft.supersedes),
    ).fetchone()
    return row["id"] if row else ""


def _save(db: sqlite3.Connection, draft: MemoryDraft, duplicate: str, now: str) -> str:
    metadata = _metadata(draft)
    if not duplicate:
        item_id = uuid4().hex
        terms = index_terms(draft.text, entities.words(db, draft.project))
        db.execute(
            """INSERT INTO memories
               (id, text, kind, public_kind, subject, scope, session_id, person, layer, project, occurred_at,
                valid_from, recorded_at, supersedes, origin, metadata, updated_at, content_key, terms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (item_id, draft.text, draft.core_kind, draft.kind, draft.subject, draft.scope, draft.session_id,
             draft.person, draft.layer, draft.project, draft.occurred_at, draft.occurred_at, now,
             draft.supersedes, draft.origin, metadata, now, draft.content_key, terms),
        )
        return item_id
    if draft.evidence:
        db.execute(
            """UPDATE memories SET metadata = json_remove(metadata, '$.no_evidence'), updated_at = ?
               WHERE id = ?""", (now, duplicate),
        )
    if draft.subject and draft.occurred_at:
        # 再次确认不移动生效起点，但两次确认之间发生的旧改口不能反过来覆盖它。
        db.execute(
            """UPDATE memories SET metadata = json_set(metadata, '$.last_confirmed_at', ?), updated_at = ?
               WHERE id = ? AND valid_from < ? AND coalesce(json_extract(metadata, '$.last_confirmed_at'), '') < ?""",
            (draft.occurred_at, now, duplicate, draft.occurred_at, draft.occurred_at),
        )
    if draft.supersedes:
        # 同一结论可取代多条旧值。保留已有前驱，所有旧值都能查到后继。
        db.execute(
            """UPDATE memories SET supersedes = ?, updated_at = ?,
               metadata = json_set(metadata, '$.supersedes', ?)
               WHERE id = ? AND supersedes = ''""",
            (draft.supersedes, now, draft.supersedes, duplicate),
        )
    return duplicate


def remember(db: sqlite3.Connection, draft: MemoryDraft, deduplicate: bool, *, batch_time: str = "") -> WriteResult:
    draft.validate()
    now = batch_time or datetime.now(timezone.utc).isoformat()
    # 显式主题使用核心的归一化键。无主题的独立 API 保持与 v1 的回退键一致。
    text = draft.text.strip()
    key = draft.content_key or (content_key(text) if draft.subject.strip() else "")
    draft = replace(
        draft, text=text, subject=draft.subject.strip(),
        content_key=key or hashlib.sha256(text.encode("utf-8")).hexdigest(),
        session_id=draft.session_id or ("shared" if draft.scope == "session" else ""),
        occurred_at=utc_time(draft.occurred_at),
    )
    citations = _citations(db, draft, now)
    retiring = [_check_replacement(db, draft)] if draft.supersedes else []
    values = _values(db, draft)
    duplicate = _duplicate(db, draft, values) if deduplicate else ""
    different = [r for r in values if r["content_key"] != draft.content_key]
    end = draft.occurred_at or now
    if different and not retiring and not duplicate:
        # 旧记录迟到或同一时刻给出相反的断言，保留双方供裁决，避免负的有效区间。
        when = _correction_time(draft, citations, now)
        if when and all(r["last_known"] < when for r in different):
            retiring, different = different, []
            end = when
            draft = replace(draft, supersedes=retiring[0]["id"], occurred_at=draft.occurred_at or when)
    if any(row["valid_from"] > end for row in retiring):
        raise ValueError("supersedes 的生效时间早于原记忆，请核对 occurredAt")
    item_id = _save(db, draft, duplicate, now)
    _link(db, item_id, citations, now, draft.evidence_method)
    if retiring:
        db.executemany(
            """UPDATE memories SET status = 'superseded', superseded_by = ?, valid_to = ?,
               superseded_at = ?, updated_at = ?, conflict_group = '' WHERE id = ?""",
            [(item_id, end, now, now, row["id"]) for row in retiring],
        )
        for group in {r["conflict_group"] for r in retiring if r["conflict_group"]}:
            clear_resolved_group(db, group, now)
    if different:
        group = next((r["conflict_group"] for r in values if r["conflict_group"]), "") or uuid4().hex
        db.executemany(
            """UPDATE memories SET conflict_group = ?, updated_at = ?
               WHERE id = ? AND conflict_group <> ?""",
            [(group, now, mid, group) for mid in {item_id, *(r["id"] for r in values)}],
        )
    return item_id, bool(duplicate), [r["id"] for r in retiring], [r["id"] for r in different]


def active_evidence(db: sqlite3.Connection, item_id: str, filters: dict | None = None) -> list[str]:
    from .visibility import where

    now = datetime.now(timezone.utc).isoformat()
    condition, bind = where(filters, segment=True) if filters is not None else ("1", [])
    rows = db.execute(
        f"""SELECT e.segment_id FROM evidence e
           JOIN memories m ON m.id = e.memory_id
           JOIN segments s ON s.id = e.segment_id
           JOIN sources src ON src.id = s.source_id
           WHERE e.memory_id = ? AND e.withdrawn_at = ''
             AND src.person = m.person AND src.layer = m.layer AND src.project = m.project
             AND {_ACTIVE} AND ({condition})
           ORDER BY e.rowid""", (item_id, now, *bind),
    )
    return [row[0] for row in rows]


def clear_resolved_group(db: sqlite3.Connection, group: str, now: str) -> None:
    """归档、硬删或显式取代后，已无分歧的记录不再提示冲突。"""
    if not group:
        return
    db.execute(
        """UPDATE memories SET conflict_group = '', updated_at = ?
           WHERE conflict_group = ? AND status = 'active'
             AND (SELECT COUNT(DISTINCT content_key) FROM memories
                  WHERE conflict_group = ? AND status = 'active') < 2""", (now, group, group),
    )
