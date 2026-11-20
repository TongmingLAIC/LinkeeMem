"""Smoke-test LinKeeMem MCP server over stdio JSON-RPC (what ZCode will run)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "scripts" / "run_mcp.py"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"

env = dict(os.environ)
env.update(
    LINKEE_PROFILE="linkeemem_smoke_test",
    PYTHONUNBUFFERED="1",
    PYTHONIOENCODING="utf-8",
)
model_dir = ROOT / "models" / "bge-small-en-v1.5"
if model_dir.exists():
    env.update(
        LINKEE__EMBEDDING__PROVIDER="local_onnx",
        LINKEE__EMBEDDING__MODEL=str(model_dir),
    )


class Client:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [str(PYTHON), str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            encoding="utf-8",
        )
        self._id = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()  # type: ignore[union-attr]
        if not line:
            raise RuntimeError(f"server closed. stderr={self.proc.stderr.read() if self.proc.stderr else ''}")
        return json.loads(line)

    def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait(timeout=15)


def main() -> int:
    c = Client()
    init = c.request(
        "initialize",
        {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "zcode-smoke-test", "version": "0.1.0"},
        },
    )
    print("== initialize:", json.dumps(init.get("result", {}).get("serverInfo", {}), ensure_ascii=False))
    c.notify("notifications/initialized")

    tools = c.request("tools/list")
    names = [t["name"] for t in tools["result"]["tools"]]
    print(f"== tools/list: {len(names)} tools -> {', '.join(names)}")

    save = c.request(
        "tools/call",
        {
            "name": "memory_save",
            "arguments": {
                "content": "ZCode 集成冒烟测试：用户偏好中文回复，项目使用 LinKeeMem 共享记忆引擎。",
                "kind": "preference",
            },
        },
    )
    print("== memory_save:", json.dumps(save, ensure_ascii=False)[:200])

    recall = c.request(
        "tools/call",
        {"name": "memory_recall", "arguments": {"query": "用户偏好什么语言的回复"}},
    )
    print("== memory_recall:", json.dumps(recall, ensure_ascii=False)[:400])

    ok = "LinKeeMem" in json.dumps(recall, ensure_ascii=False)
    print("== recall-contains-answer:", ok)
    c.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
