"""Runtime settings. Memory connection details stay on the datamind-mcp side."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_datamind_root(module_file: Path, env: dict[str, str]) -> Path:
    raw = env.get("DATAMIND_MCP_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (module_file.resolve().parents[3] / "datamind-mcp").resolve()


def child_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    """datamind-mcp must not be pinned to one profile; each call passes agent profile."""
    env = dict(os.environ if base is None else base)
    env.pop("DATAMIND_PROFILE", None)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    datamind_root: Path
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    accumulate_rounds: int = 3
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


def load_settings(env: dict[str, str] | None = None) -> Settings:
    source = os.environ if env is None else env
    data_raw = source.get("SKILL_EVOLUTION_DATA_DIR", "").strip()
    data_dir = Path(data_raw).expanduser().resolve() if data_raw else project_root() / "data"
    capabilities = source.get("SKILL_EVOLUTION_CAPABILITIES", "both").strip() or "both"
    return Settings(
        data_dir=data_dir,
        datamind_root=resolve_datamind_root(Path(__file__), source),
        llm_base_url=source.get("SKILL_EVOLUTION_LLM_BASE_URL", "").strip().rstrip("/"),
        llm_api_key=source.get("SKILL_EVOLUTION_LLM_API_KEY", "").strip(),
        llm_model=source.get("SKILL_EVOLUTION_LLM_MODEL", "").strip(),
        accumulate_rounds=max(1, _int(source, "SKILL_EVOLUTION_ACCUMULATE_ROUNDS", 3)),
        accumulate_max_chars=max(1, _int(source, "SKILL_EVOLUTION_ACCUMULATE_MAX_CHARS", 16000)),
        history_threshold=max(1, _int(source, "SKILL_EVOLUTION_HISTORY_THRESHOLD", 3)),
        capabilities=capabilities,
    )
