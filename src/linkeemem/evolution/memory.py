"""Shared helpers for turning a conversation into memory text."""
from __future__ import annotations

from typing import Any, Protocol

MAX_CONTENT_CHARS = 500


class MemoryPort(Protocol):
    def save_user_turns(self, *, agent_id: str, session_key: str, messages: list[dict[str, str]]) -> int: ...

    def save_record(
        self,
        *,
        content: str,
        kind: str = "fact",
        scope: str = "profile",
        session_id: str = "",
        metadata: dict[str, Any] | None = None,
        supersedes: str = "",
    ) -> dict[str, Any]: ...

    def lookup(self, item_id: str) -> dict[str, Any] | None: ...

    def recall(self, *, agent_id: str, query: str, exclude_session: str) -> list[dict[str, Any]]: ...

    def forget(self, item_id: str, *, hard: bool = False) -> dict[str, Any]: ...


def user_contents(messages: list[dict[str, str]]) -> list[str]:
    contents: list[str] = []
    for message in messages:
        if message.get("role") != "user":
            continue
        text = str(message.get("content") or "").strip()
        if text:
            contents.append(text[:MAX_CONTENT_CHARS])
    return contents


def count_other_sessions(hits: list[dict[str, Any]], exclude: str) -> int:
    sessions = {
        str(hit.get("sessionId") or "")
        for hit in hits
        if str(hit.get("sessionId") or "") and str(hit.get("sessionId")) != exclude
    }
    return len(sessions)
