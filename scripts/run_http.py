"""Start LinKeeMem over HTTP. JSON-RPC is not written to stdout."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.http_server import main
from linkeemem.paths import prepare_environment


if __name__ == "__main__":
    try:
        prepare_environment()
        main()
    except FileNotFoundError as exc:
        print(f"LinKeeMem: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
