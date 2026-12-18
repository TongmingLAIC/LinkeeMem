# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""交给智能体的结果里不带本机上的路径：绝对路径只留文件名。

库里的记录（索引、台账、证据文件）不动，只改交出去的那一份。知识库的搜索结果和图谱的查询结果共用这一条。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def is_local_path(value: Any) -> bool:
    """本机上的绝对路径。网址、相对路径和单独一个文件名都不算。"""
    return isinstance(value, str) and bool(value) and Path(value).is_absolute()


def file_name(value: Any) -> Any:
    """绝对路径只留文件名，其余原样返回。"""
    return Path(value).name if is_local_path(value) else value
