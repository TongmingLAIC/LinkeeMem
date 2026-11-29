"""技能生成的运行参数。记忆读写走同一份 LinKeeMem 数据。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from linkeemem.paths import product_root


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    # One evolution_ingest is enough: agents hand in a finished task in one call. A deployment that
    # stored another value keeps it (dream_settings in evolution.sqlite).
    accumulate_rounds: int = 1
    accumulate_max_chars: int = 16000
    history_threshold: int = 3
    capabilities: str = "both"

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)

    def capability_flags(self) -> tuple[bool, bool]:
        if self.capabilities == "skills":
            return True, False
        if self.capabilities == "shortcuts":
            return False, True
        return True, True


def _int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def load_settings(env: dict[str, str] | None = None) -> Settings:
    source = os.environ if env is None else env
    data_raw = source.get("SKILL_EVOLUTION_DATA_DIR", "").strip()
    data_dir = Path(data_raw).expanduser().resolve() if data_raw else product_root() / "data" / "evolution"
    capabilities = source.get("SKILL_EVOLUTION_CAPABILITIES", "both").strip() or "both"
    return Settings(
        data_dir=data_dir,
        llm_base_url=source.get("SKILL_EVOLUTION_LLM_BASE_URL", "").strip().rstrip("/"),
        llm_api_key=source.get("SKILL_EVOLUTION_LLM_API_KEY", "").strip(),
        llm_model=source.get("SKILL_EVOLUTION_LLM_MODEL", "").strip(),
        accumulate_rounds=max(1, _int(source, "SKILL_EVOLUTION_ACCUMULATE_ROUNDS", 1)),
        accumulate_max_chars=max(1, _int(source, "SKILL_EVOLUTION_ACCUMULATE_MAX_CHARS", 16000)),
        history_threshold=max(1, _int(source, "SKILL_EVOLUTION_HISTORY_THRESHOLD", 3)),
        capabilities=capabilities,
    )
