"""Start the bundled MCP server on Windows, macOS or Linux."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from datamind_mcp_gateway.launch import prepare
from datamind_mcp_gateway.server import serve


def main() -> None:
    try:
        prepare()
    except FileNotFoundError as exc:
        print(f"datamind-mcp: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    serve()


if __name__ == "__main__":
    main()
