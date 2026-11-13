"""Locate files inside this self-contained project."""
from __future__ import annotations

from pathlib import Path


def project_root() -> Path:
    """Project root: the directory that contains both runtimes."""
    return Path(__file__).resolve().parents[2]


def gateway_root() -> Path:
    return project_root()


def bundled_package() -> Path:
    """The DataMind runtime shipped inside this project."""
    package = project_root() / "datamind"
    if not (package / "mcp.py").is_file():
        raise FileNotFoundError(f"项目内缺少 DataMind 运行包：{package / 'mcp.py'}")
    return package
