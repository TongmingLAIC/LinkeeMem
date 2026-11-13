"""MCP stdio server. stdout carries only JSON-RPC."""
from __future__ import annotations

import json
import sys
from typing import Any

from skill_evolution_datamind.config import load_settings
from skill_evolution_datamind.datamind_client import DatamindClient
from skill_evolution_datamind.llm import ChatClient
from skill_evolution_datamind.memory import DatamindMemory
from skill_evolution_datamind.pipeline import EvolutionService, normalize_messages
from skill_evolution_datamind.store import EvolutionStore

INSTRUCTIONS = (
    "从对话里沉淀可复用技能和常用语。"
    "对话记忆的写入和检索只通过 datamind-mcp 完成，本服务不保存对话原文。"
    "每轮结束调用 evolution_ingest；需要立刻处理时调用 evolution_run。"
    "常用语的查看和手工修改使用 shortcut_list、shortcut_create、shortcut_update、shortcut_delete。"
)

TOOLS: dict[str, dict[str, Any]] = {
    "evolution_ingest": {
        "name": "evolution_ingest",
        "description": "提交一轮对话。用户原话写入 datamind 记忆。攒够轮次或字符数后运行自进化，并返回技能或常用语。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sessionKey": {"type": "string"},
                "agentId": {"type": "string"},
                "messages": {"type": "array"},
            },
            "required": ["sessionKey", "messages"],
            "additionalProperties": False,
        },
    },
    "evolution_run": {
        "name": "evolution_run",
        "description": "立刻对给出的对话运行一次自进化，不等待累积轮次。用户原话仍会写入 datamind 记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sessionKey": {"type": "string"},
                "agentId": {"type": "string"},
                "messages": {"type": "array"},
            },
            "required": ["sessionKey", "messages"],
            "additionalProperties": False,
        },
    },
    "evolution_status": {
        "name": "evolution_status",
        "description": "查看已沉淀的技能数、常用语数，以及 LLM 与 datamind 目录是否已配置。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "shortcut_list": {
        "name": "shortcut_list",
        "description": "列出某个智能体的常用语。",
        "inputSchema": {
            "type": "object",
            "properties": {"agentId": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    "shortcut_create": {
        "name": "shortcut_create",
        "description": "手工新增一条常用语。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agentId": {"type": "string"},
                "description": {"type": "string"},
                "sceneSummary": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["description"],
            "additionalProperties": False,
        },
    },
    "shortcut_update": {
        "name": "shortcut_update",
        "description": "修改一条常用语。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "description": {"type": "string"},
                "sceneSummary": {"type": "string"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    "shortcut_delete": {
        "name": "shortcut_delete",
        "description": "删除一条常用语。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}


def build_service() -> EvolutionService:
    settings = load_settings()
    store = EvolutionStore(settings.data_dir)
    memory = DatamindMemory(DatamindClient(settings.datamind_root))
    llm = ChatClient(settings.llm_base_url, settings.llm_api_key, settings.llm_model)
    return EvolutionService(store, memory, llm, settings)


class Server:
    def __init__(self, service: EvolutionService | None = None) -> None:
        self._service = service

    @property
    def service(self) -> EvolutionService:
        if self._service is None:
            self._service = build_service()
        return self._service

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        request_id = message.get("id")
        if request_id is None:
            return None
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "skill-evolution-datamind", "version": "0.1.0"},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(TOOLS.values())}
            elif method == "tools/call":
                value = self._call(str(params.get("name") or ""), params.get("arguments") or {})
                result = {
                    "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                    "structuredContent": value,
                }
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "Method not found"},
                }
        except Exception as exc:
            result = {"isError": True, "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}]}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call(self, name: str, arguments: Any) -> dict[str, Any]:
        if name not in TOOLS:
            raise ValueError(f"未知工具 {name}")
        if not isinstance(arguments, dict):
            raise ValueError("arguments 必须是对象")
        if name == "evolution_status":
            return self.service.status()
        if name in {"evolution_ingest", "evolution_run"}:
            session_key = str(arguments.get("sessionKey") or "").strip()
            if not session_key:
                raise ValueError("缺少 sessionKey")
            messages = normalize_messages(arguments.get("messages"))
            if not messages:
                raise ValueError("缺少有效消息")
            agent_id = str(arguments.get("agentId") or "main").strip() or "main"
            if name == "evolution_run":
                return self.service.run_now(session_key=session_key, agent_id=agent_id, messages=messages)
            return self.service.ingest(session_key=session_key, agent_id=agent_id, messages=messages)
        if name == "shortcut_list":
            agent_id = str(arguments.get("agentId") or "main").strip() or "main"
            items = self.service.store.list_shortcuts(agent_id)
            return {"items": items, "total": len(items)}
        if name == "shortcut_create":
            description = str(arguments.get("description") or "").strip()
            if not description:
                raise ValueError("缺少 description")
            tags = arguments.get("tags")
            return self.service.store.create_shortcut(
                agent_id=str(arguments.get("agentId") or "main").strip() or "main",
                session_key="",
                description=description[:4000],
                scene_summary=str(arguments.get("sceneSummary") or ""),
                tags=[str(tag) for tag in tags if str(tag).strip()] if isinstance(tags, list) else [],
            )
        if name == "shortcut_update":
            shortcut_id = str(arguments.get("id") or "").strip()
            if not shortcut_id:
                raise ValueError("缺少 id")
            updated = self.service.store.update_shortcut(
                shortcut_id,
                description=None if "description" not in arguments else str(arguments.get("description") or ""),
                scene_summary=None if "sceneSummary" not in arguments else str(arguments.get("sceneSummary") or ""),
            )
            if not updated:
                raise ValueError("常用语不存在")
            return {"ok": True}
        shortcut_id = str(arguments.get("id") or "").strip()
        if not shortcut_id:
            raise ValueError("缺少 id")
        if not self.service.store.delete_shortcut(shortcut_id):
            raise ValueError("常用语不存在")
        return {"ok": True}


def main() -> None:
    server = Server()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": str(exc)},
            }
        else:
            response = server.handle(message) if isinstance(message, dict) else {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid request"},
            }
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)
