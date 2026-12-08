"""产品目录与共享配置。"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

SHARED_AGENT = "shared"
DEFAULT_PROFILE = "shared"


def product_root() -> Path:
    return Path(__file__).resolve().parents[2]


def memory_root() -> Path:
    raw = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    root = product_root()
    current = root / "data" / "memory"
    previous = root / "data" / "datamind"
    if previous.exists() and not current.exists():
        return previous
    return current


def shared_profile() -> str:
    return os.environ.get("LINKEE_PROFILE", "").strip() or DEFAULT_PROFILE


def prepare_environment() -> None:
    """所有智能体读写同一份 profile 和同一份数据目录。"""
    root = product_root()
    # Resolve against the product, not the MCP client's working directory.
    # Explicit process settings (including empty values) take precedence.
    load_dotenv(root / ".env", override=False, encoding="utf-8-sig")
    profile = shared_profile()
    os.environ["LINKEE_PROFILE"] = profile
    os.environ["LINKEE_DATA_ROOT"] = str(memory_root())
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
