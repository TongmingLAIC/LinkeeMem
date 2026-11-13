"""产品目录与共享配置。"""
from __future__ import annotations

import os
from pathlib import Path

SHARED_AGENT = "shared"
DEFAULT_PROFILE = "shared"


def product_root() -> Path:
    return Path(__file__).resolve().parents[2]


def datamind_root() -> Path:
    raw = os.environ.get("LINKEE_DATAMIND_ROOT", "").strip()
    if raw:
        path = Path(raw).expanduser().resolve()
    else:
        path = product_root() / "runtime" / "datamind-mcp"
    if not (path / "datamind" / "mcp.py").is_file():
        raise FileNotFoundError(f"找不到打包的数据层：{path}")
    return path


def shared_profile() -> str:
    return os.environ.get("LINKEE_PROFILE", "").strip() or DEFAULT_PROFILE


def prepare_environment() -> None:
    """所有智能体读写同一份 profile 和同一份数据目录。"""
    root = product_root()
    profile = shared_profile()
    os.environ["LINKEE_PROFILE"] = profile
    os.environ["DATAMIND_PROFILE"] = profile
    os.environ.setdefault("DATAMIND_DATA_ROOT", str(root / "data" / "datamind"))
    os.environ.setdefault("SKILL_EVOLUTION_DATA_DIR", str(root / "data" / "evolution"))
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for source, target in (
        ("LINKEE_LLM_BASE_URL", "SKILL_EVOLUTION_LLM_BASE_URL"),
        ("LINKEE_LLM_API_KEY", "SKILL_EVOLUTION_LLM_API_KEY"),
        ("LINKEE_LLM_MODEL", "SKILL_EVOLUTION_LLM_MODEL"),
    ):
        if os.environ.get(source) and not os.environ.get(target):
            os.environ[target] = os.environ[source]
