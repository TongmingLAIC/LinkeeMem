"""Thin stdio JSON-RPC client for the LinKeeMem MCP server."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "scripts" / "run_mcp.py"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"


class McpError(RuntimeError):
    pass


class LinKeeMemClient:
    """One long-lived server process; every call is a tools/call round trip."""

    def __init__(self, profile: str = "linkeemem_eval") -> None:
        env = dict(os.environ)
        env.update(
            LINKEE_PROFILE=profile,
            PYTHONUNBUFFERED="1",
            PYTHONIOENCODING="utf-8",
        )
        model_dir = ROOT / "models" / "bge-small-en-v1.5"
        if model_dir.exists():
            env.update(
                LINKEE__EMBEDDING__PROVIDER="local_onnx",
                LINKEE__EMBEDDING__MODEL=str(model_dir),
            )
        self.proc = subprocess.Popen(
            [str(PYTHON), str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._id = 0
        self._roundtrips = 0
        self._total_call_seconds = 0.0
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "benchmark-harness", "version": "0.1.0"},
        })
        self._notify("notifications/initialized")

    # ------------------------------------------------------------- plumbing

    def _send(self, msg: dict) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg: dict = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        assert self.proc.stdout
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise McpError("server closed stdout")
            data = json.loads(line)
            if data.get("id") == self._id:
                if "error" in data:
                    raise McpError(f"{method}: {data['error']}")
                return data["result"]
            # ignore server notifications

    def _notify(self, method: str, params: dict | None = None) -> None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    # --------------------------------------------------------------- tools

    def call_tool(self, name: str, arguments: dict) -> dict:
        t0 = time.perf_counter()
        res = self._request("tools/call", {"name": name, "arguments": arguments})
        dt = time.perf_counter() - t0
        self._roundtrips += 1
        self._total_call_seconds += dt
        if res.get("isError"):
            raise McpError(f"{name} tool error: {res}")
        text = res["content"][0]["text"] if res.get("content") else "{}"
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"_raw": text}

    def save(self, content: str, *, profile: str | None = None, kind: str = "fact",
             metadata: dict | None = None) -> dict:
        args: dict = {"content": content, "kind": kind}
        if profile:
            args["profile"] = profile
        if metadata:
            args["metadata"] = metadata
        return self.call_tool("memory_save", args)

    def recall(self, query: str, *, profile: str | None = None, top_k: int = 8) -> dict:
        args: dict = {"query": query, "top_k": top_k}
        if profile:
            args["profile"] = profile
            args["scope_filter"] = ["profile"]
        return self.call_tool("memory_recall", args)

    def forget(self, item_id: str) -> dict:
        return self.call_tool("memory_forget", {"item_id": item_id, "hard": True})

    def status(self) -> dict:
        return self.call_tool("evolution_status", {})

    # ------------------------------------------------------------ stats

    @property
    def stats(self) -> dict:
        return {
            "roundtrips": self._roundtrips,
            "total_call_seconds": round(self._total_call_seconds, 2),
            "avg_call_ms": round(1000 * self._total_call_seconds / max(self._roundtrips, 1), 1),
        }

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=20)
        except Exception:  # noqa: BLE001
            self.proc.kill()
