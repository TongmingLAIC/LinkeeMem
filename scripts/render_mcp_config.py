"""Write a WorkBuddy-ready mcp.json with this machine's absolute paths."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    python = Path(sys.executable).resolve()
    launcher = (ROOT / "scripts" / "run_mcp.ps1").resolve()
    config = {
        "mcpServers": {
            "linkeemem": {
                "command": "powershell.exe",
                "args": [
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(launcher),
                ],
                "env": {
                    "LINKEE_PROFILE": "shared",
                    "LINKEE_PYTHON": str(python),
                    "LINKEE_LLM_BASE_URL": "",
                    "LINKEE_LLM_API_KEY": "",
                    "LINKEE_LLM_MODEL": "",
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONIOENCODING": "utf-8",
                },
            }
        }
    }
    target = ROOT / "integrations"
    target.mkdir(exist_ok=True)
    path = target / "mcp.json"
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(path)


if __name__ == "__main__":
    main()
