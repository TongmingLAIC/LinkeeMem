"""读取调用方交给事件库的记录文件。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator


def jsonl_records(path: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    """(标签, 记录)：每行一条，空行跳过。逐行读取，大文件不整体放进内存。"""
    with open(path, encoding="utf-8-sig") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"第 {number} 行不是合法的 JSON：{exc}") from None
            if not isinstance(record, dict):
                raise ValueError(f"第 {number} 行不是一个对象")
            yield f"第 {number} 行", record
