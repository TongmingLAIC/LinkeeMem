"""在所选 LinkeeMem 库里按发生时间重建事件索引。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from linkeemem.events import rebuild


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", help="要重建的库名")
    options = parser.parse_args()
    print(json.dumps(rebuild(options.profile), ensure_ascii=False))
