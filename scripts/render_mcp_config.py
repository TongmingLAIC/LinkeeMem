"""按当前系统创建缺失的 integrations/mcp.json，并刷新三份平台模板。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.launch import render


if __name__ == "__main__":
    for name, path in render(ROOT).items():
        print(f"{name}: {path}")
