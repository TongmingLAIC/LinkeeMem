"""Stdio client for the sibling datamind-mcp process."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from queue import Empty, Queue
from typing import Any

from skill_evolution_datamind.config import child_environment


class DatamindError(RuntimeError):
    pass


def inner_payload(structured: dict[str, Any]) -> dict[str, Any]:
    """Unwrap datamind tool results.

    operation_begin returns the operation object itself.
    memory tools return {operation_id, result: {...}}.
    operation_close returns {closed: true}.
    """
    nested = structured.get("result")
    if isinstance(nested, dict) and "operation_id" in structured:
        return nested
    return structured


def datamind_python(root: Path) -> str:
    chosen = os.environ.get("DATAMIND_PYTHON", "").strip()
    if chosen:
        return chosen
    folder = "Scripts" if os.name == "nt" else "bin"
    name = "python.exe" if os.name == "nt" else "python"
    candidate = root / ".venv" / folder / name
    if candidate.is_file():
        return str(candidate)
    return sys.executable


class DatamindClient:
    def __init__(self, root: Path, timeout_s: float = 120) -> None:
        self.root = root
        self.timeout_s = timeout_s
        self._proc: subprocess.Popen[str] | None = None
        self._next = 1
        self._waiters: dict[int, Queue[dict[str, Any]]] = {}
        self._write_lock = threading.Lock()
        self._spawn_lock = threading.Lock()
        self._reader: threading.Thread | None = None

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.stdin:
            proc.stdin.close()
        proc.terminate()

    def tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._ensure()
        response = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if "error" in response:
            raise DatamindError(str(response["error"]))
        result = response.get("result")
        if not isinstance(result, dict):
            raise DatamindError(f"{name} 没有返回结果")
        if result.get("isError"):
            content = result.get("content")
            text = ""
            if isinstance(content, list) and content and isinstance(content[0], dict):
                text = str(content[0].get("text") or "")
            raise DatamindError(text or f"{name} 失败")
        structured = result.get("structuredContent")
        if not isinstance(structured, dict):
            raise DatamindError(f"{name} 没有 structuredContent")
        return inner_payload(structured)

    def _ensure(self) -> None:
        with self._spawn_lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            script = self.root / "scripts" / "run_mcp.py"
            if not script.is_file():
                raise DatamindError(f"找不到 datamind-mcp 启动脚本：{script}")
            env = child_environment()
            self._proc = subprocess.Popen(
                [datamind_python(self.root), str(script)],
                cwd=str(self.root),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self._reader = threading.Thread(target=self._read_loop, name="datamind-mcp", daemon=True)
            self._reader.start()
            self._rpc(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "skill-evolution-datamind", "version": "0.1.0"},
                },
            )

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise DatamindError("datamind-mcp 未启动")
        waiter: Queue[dict[str, Any]] = Queue(maxsize=1)
        with self._write_lock:
            request_id = self._next
            self._next += 1
            self._waiters[request_id] = waiter
            line = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
        try:
            return waiter.get(timeout=self.timeout_s)
        except Empty as exc:
            self._waiters.pop(request_id, None)
            raise DatamindError(f"datamind-mcp 超时：{method}") from exc

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            text = line.strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                print(f"[skill-evolution-datamind] 忽略 datamind 非 JSON 输出：{text[:160]}", file=sys.stderr)
                continue
            if not isinstance(message, dict):
                continue
            request_id = message.get("id")
            waiter = self._waiters.pop(request_id, None) if isinstance(request_id, int) else None
            if waiter is not None:
                waiter.put(message)
