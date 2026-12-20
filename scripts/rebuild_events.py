"""在所选 LinkeeMem 库里按发生时间重建事件索引。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", help="要重建的库名")
    parser.add_argument("--core", action="store_true", help="重建新核心预览库的 core.db，而不是旧引擎的 memory.db")
    options = parser.parse_args()
    if options.core:
        from linkeemem.memory_port import CorePlane

        result = CorePlane.library(options.profile).rebuild_events()
    else:
        from linkeemem.events import rebuild

        result = rebuild(options.profile)
    print(json.dumps(result, ensure_ascii=False))
