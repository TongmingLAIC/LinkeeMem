"""直接写入的记忆及其持久化格式。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any


class MemoryKind(StrEnum):
    FACT = "fact"
    PREFERENCE = "preference"
    RULE = "rule"
    DECISION = "decision"
    EPISODE = "episode"
    PROCEDURE = "procedure"


_PUBLIC_KINDS = {
    "fact": MemoryKind.FACT,
    "preference": MemoryKind.PREFERENCE,
    "decision": MemoryKind.DECISION,
    "workflow": MemoryKind.RULE,
    "skill": MemoryKind.PROCEDURE,
    "experience": MemoryKind.PROCEDURE,
}


@dataclass(frozen=True, slots=True)
class MemoryDraft:
    """调用方已确认归属的输入，metadata 不参与身份或出处判断。"""

    text: str
    kind: str = "fact"
    scope: str = "profile"
    session_id: str = ""
    person: str = ""
    layer: str = "member"
    project: str = ""
    occurred_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    origin: str = "agent"
    supersedes: str = ""
    content_key: str = ""
    subject: str = ""
    evidence: tuple[str, ...] = ()
    # 证据是怎么来的：agent 直接引用、model 抽取（dream/图谱抽取）或 share 共享。
    evidence_method: str = "agent"

    def validate(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("记忆正文不能为空，请提供 text 文本")
        if self.kind == "summary":
            raise ValueError("summary 属于原话片段，当前核心暂不支持，请使用 legacy 模式")
        if not isinstance(self.kind, str) or self.kind not in _PUBLIC_KINDS:
            raise ValueError("不支持的 kind，请使用 fact、preference、decision、workflow、skill 或 experience")
        if self.scope not in ("global", "profile", "session"):
            raise ValueError("不支持的 scope，请使用 global、profile 或 session")
        if self.layer not in ("member", "team"):
            raise ValueError("不支持的 layer，请使用 member 或 team")
        if self.origin not in ("agent", "model", "import"):
            raise ValueError("origin 只支持 agent、model 或 import")
        for name in ("person", "project", "session_id", "occurred_at", "supersedes", "content_key", "subject"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"{name} 必须是字符串")
        if not isinstance(self.evidence, tuple) or any(
            not isinstance(ref, str) or not ref.strip() for ref in self.evidence
        ):
            raise ValueError("evidence 必须由非空片段 id 组成")
        if self.evidence_method not in ("agent", "model", "extract", "share", "import"):
            raise ValueError("evidence_method 只支持 agent、model、extract、share 或 import")
        if not isinstance(self.metadata, dict) or not all(isinstance(k, str) for k in self.metadata):
            raise ValueError("metadata 必须是 JSON 对象")

    @property
    def core_kind(self) -> MemoryKind:
        return _PUBLIC_KINDS[self.kind]


@dataclass(frozen=True, slots=True)
class Memory:
    """保留对外类型及双时态，取代和归档只更新状态与沿革。"""

    id: str
    text: str
    kind: MemoryKind
    public_kind: str
    subject: str
    scope: str
    session_id: str
    person: str
    layer: str
    project: str
    occurred_at: str
    valid_from: str
    valid_to: str
    recorded_at: str
    superseded_at: str
    status: str
    supersedes: str
    superseded_by: str
    confidence: float
    source_tier: str
    origin: str
    conflict_group: str
    terms: str
    metadata: dict[str, Any]
    updated_at: str
    content_key: str
    archived_at: str


def utc_time(value: str) -> str:
    """保留缺失的事件时间，无时区的日期或时间按 UTC 解释。"""
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise ValueError("occurred_at 格式不对，请使用 ISO 8601 日期或时间") from None
