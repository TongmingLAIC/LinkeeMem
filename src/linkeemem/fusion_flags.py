"""读取融合功能的进程级开关。"""
from __future__ import annotations

import os


def dream_preferences() -> str:
    """默认核对引文。legacy 沿用旧版抽取与替换方式，off 关闭会话偏好抽取。"""
    mode = os.environ.get("LINKEE_DREAM_PREFERENCES", "").strip().lower()
    return mode if mode in {"legacy", "off"} else "strict"


def dream_skill_tokens() -> int:
    """成文预算独立于摘要和决策，错误配置使用默认值。"""
    try:
        value = int(os.environ.get("LINKEE_DREAM_SKILL_TOKENS", "8000"))
    except ValueError:
        value = 8000
    return min(32000, max(1000, value))


def plane_cache_enabled() -> bool:
    return os.environ.get("LINKEE_PLANE_CACHE", "1").strip() != "0"


def dream_score_enabled() -> bool:
    return os.environ.get("LINKEE_DREAM_SCORE", "1").strip() != "0"


def event_cards_enabled() -> bool:
    return os.environ.get("LINKEE_EVENT_CARDS", "0").strip().lower() in {"1", "true", "yes", "on"}


def tidy_enabled() -> bool:
    return os.environ.get("LINKEE_TIDY", "0").strip().lower() in {"1", "true", "yes", "on"}


def mineru_mode() -> str:
    """只有显式选择 auto 或 on 才允许把 PDF 交给外部服务。"""
    mode = os.environ.get("LINKEE_MINERU", "off").strip().lower()
    return mode if mode in {"auto", "on"} else "off"
