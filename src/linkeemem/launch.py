"""Windows、macOS、Linux 共用的 MCP 启动配置。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PLATFORMS = {"win32": "windows", "darwin": "macos", "linux": "linux"}
PROJECT_TOKEN = "__PROJECT_ROOT__"

ENV = {
    "LINKEE_PROFILE": "shared",
    "LINKEE_PYTHON": "",
    "LINKEE_LLM_BASE_URL": "",
    "LINKEE_LLM_API_KEY": "",
    "LINKEE_LLM_MODEL": "",
    "PYTHONUNBUFFERED": "1",
    "PYTHONIOENCODING": "utf-8",
}


def launcher(project: Path, platform: str, *, real: bool) -> tuple[str, list[str]]:
    if platform == "win32":
        script = (
            f"{PROJECT_TOKEN}/scripts/run_mcp.ps1"
            if not real
            else (project / "scripts" / "run_mcp.ps1").resolve().as_posix()
        )
        return "powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]
    script = (
        f"{PROJECT_TOKEN}/scripts/run_mcp.sh"
        if not real
        else (project / "scripts" / "run_mcp.sh").resolve().as_posix()
    )
    return "bash", [script]


def mcp_config(project: Path, platform: str, *, real: bool, python: str = "") -> dict:
    command, args = launcher(project, platform, real=real)
    env = dict(ENV)
    if real and python:
        env["LINKEE_PYTHON"] = Path(python).resolve().as_posix()
    return {
        "mcpServers": {
            "linkeemem": {
                "command": command,
                "args": args,
                "env": env,
            }
        }
    }


def render(project: Path, platform: str | None = None, python: str | None = None) -> dict[str, Path]:
    current = platform or sys.platform
    if current not in PLATFORMS:
        raise ValueError(f"不支持的系统：{current}")
    interpreter = sys.executable if python is None else python
    target = project / "integrations"
    target.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for system, name in PLATFORMS.items():
        text = json.dumps(mcp_config(project, system, real=False), ensure_ascii=False, indent=2) + "\n"
        path = target / f"mcp.{name}.json"
        path.write_text(text, encoding="utf-8")
        written[name] = path
    active = target / "mcp.json"
    active.write_text(
        json.dumps(mcp_config(project, current, real=True, python=interpreter), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    written["active"] = active
    return written
