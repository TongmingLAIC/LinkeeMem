"""按当前系统写出 integrations/mcp.json，并刷新其他系统的占位配置。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.launch import render


if __name__ == "__main__":
    for name, path in render(ROOT).items():
        print(f"{name}: {path}")
