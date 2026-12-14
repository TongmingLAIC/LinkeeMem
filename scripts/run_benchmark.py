"""Run the isolated benchmark CLI without loading service environment files."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.benchmark.cli import main

if __name__ == "__main__":
    main()
