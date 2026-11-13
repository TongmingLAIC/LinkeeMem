"""Persist user turns and recall them through datamind-mcp memory tools."""
from __future__ import annotations

import re
from typing import Any, Protocol

from skill_evolution_datamind.datamind_client import DatamindClient

SOURCE = "skill-evolution"
MAX_CONTENT_CHARS = 500


class MemoryPort(Protocol):
    def save_user_turns(self, *, agent_id: str, session_key: str, messages: list[dict[str, str]]) -> int: ...

    def recall(self, *, agent_id: str, query: str, exclude_session: str) -> list[dict[str, Any]]: ...


def profile_for(agent_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (agent_id or "main").strip()).strip("-") or "main"
    return f"agent-{cleaned}"[:80]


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


def _hit(item: dict[str, Any]) -> dict[str, Any]:
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    session_id = str(metadata.get("sessionKey") or item.get("session_id") or "")
    try:
        score = float(item.get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    return {
        "snippet": str(item.get("content") or ""),
        "score": score,
        "sessionId": session_id,
        "kind": str(item.get("kind") or ""),
    }


class DatamindMemory:
    def __init__(self, client: DatamindClient) -> None:
        self.client = client

    def save_user_turns(self, *, agent_id: str, session_key: str, messages: list[dict[str, str]]) -> int:
        contents = user_contents(messages)
        if not contents:
            return 0
        profile = profile_for(agent_id)
        begun = self.client.tool(
            "datamind_operation_begin",
            {"mode": "write", "profile": profile, "session_id": session_key},
        )
        operation_id = str(begun.get("operation_id") or "")
        if not operation_id:
            raise RuntimeError("datamind_operation_begin 没有返回 operation_id")
        try:
            for content in contents:
                self.client.tool(
                    "datamind_memory_save",
                    {
                        "operation_id": operation_id,
                        "profile": profile,
                        "content": content,
                        "scope": "profile",
                        "kind": "summary",
                        "metadata": {
                            "sessionKey": session_key,
                            "role": "user",
                            "source": SOURCE,
                        },
                    },
                )
        finally:
            self.client.tool(
                "datamind_operation_close",
                {"operation_id": operation_id, "profile": profile},
            )
        return len(contents)

    def recall(self, *, agent_id: str, query: str, exclude_session: str) -> list[dict[str, Any]]:
        del exclude_session
        profile = profile_for(agent_id)
        text = query.strip()[:500]
        if not text:
            return []
        begun = self.client.tool(
            "datamind_operation_begin",
            {
                "mode": "read",
                "profile": profile,
                "pin_workspace": False,
                "session_id": "skill-evolution-recall",
            },
        )
        operation_id = str(begun.get("operation_id") or "")
        if not operation_id:
            raise RuntimeError("datamind_operation_begin 没有返回 operation_id")
        try:
            payload = self.client.tool(
                "datamind_memory_recall",
                {
                    "operation_id": operation_id,
                    "profile": profile,
                    "query": text,
                    "top_k": 20,
                    "scope_filter": ["profile"],
                },
            )
        finally:
            self.client.tool(
                "datamind_operation_close",
                {"operation_id": operation_id, "profile": profile},
            )
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            return []
        return [_hit(item) for item in results if isinstance(item, dict)]
