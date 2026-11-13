"""Cross-platform startup and MCP config for Windows, macOS and Linux."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from datamind_mcp_gateway.paths import project_root

PLATFORMS = {"win32": "windows", "darwin": "macos", "linux": "linux"}
PROJECT_TOKEN = "__PROJECT_ROOT__"


def venv_python(venv: Path, platform: str | None = None) -> Path:
    system = sys.platform if platform is None else platform
    if system == "win32":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def selected_python(venv: Path) -> Path | None:
    chosen = os.environ.get("DATAMIND_PYTHON", "").strip()
    if chosen:
        path = Path(chosen).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"DATAMIND_PYTHON 不存在：{path}")
        return path
    candidate = venv_python(venv)
    return candidate if candidate.is_file() else None


def reexec_if_needed(python: Path | None) -> None:
    if python is None or os.environ.get("DATAMIND_MCP_NO_REEXEC") == "1":
        return
    if Path(sys.executable).resolve() == python.resolve():
        return
    os.execv(str(python), [str(python), *sys.argv])


def prepare() -> None:
    root = project_root()
    os.chdir(root)
    for path in (root / "src", root):
        text = str(path)
        if text in sys.path:
            sys.path.remove(text)
        sys.path.insert(0, text)
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    reexec_if_needed(selected_python(root / ".venv"))


def _launcher(project: Path, platform: str, *, real: bool) -> tuple[str, list[str]]:
    if platform == "win32":
        command = "powershell.exe"
        script = f"{PROJECT_TOKEN}/scripts/run_mcp.ps1" if not real else (project / "scripts" / "run_mcp.ps1").as_posix()
        return command, ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]
    script = f"{PROJECT_TOKEN}/scripts/run_mcp.sh" if not real else (project / "scripts" / "run_mcp.sh").as_posix()
    return "bash", [script]


def mcp_config(project: Path, platform: str, *, current: str) -> dict:
    command, args = _launcher(project, platform, real=platform == current)
    return {
        "mcpServers": {
            "datamind": {
                "command": command,
                "args": args,
                "env": {
                    "DATAMIND_PROFILE": "default",
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONIOENCODING": "utf-8",
                },
            }
        }
    }


def render(project: Path | None = None, platform: str | None = None) -> dict[str, Path]:
    root = project or project_root()
    current = platform or sys.platform
    if current not in PLATFORMS:
        raise ValueError(f"不支持的系统：{current}")
    target = root / "integrations"
    target.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    current_text = ""
    for system, name in PLATFORMS.items():
        text = json.dumps(mcp_config(root, system, current=current), ensure_ascii=False, indent=2) + "\n"
        path = target / f"mcp.{name}.json"
        path.write_text(text, encoding="utf-8")
        written[name] = path
        if system == current:
            current_text = text
    active = target / "mcp.json"
    active.write_text(current_text, encoding="utf-8")
    written["active"] = active
    return written
