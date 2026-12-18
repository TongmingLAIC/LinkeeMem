"""读取融合功能的进程级开关。"""
from __future__ import annotations

import os


def dream_preferences() -> str:
    """默认核对引文。legacy 沿用旧版抽取与替换方式，off 关闭会话偏好抽取。"""
    mode = os.environ.get("LINKEE_DREAM_PREFERENCES", "").strip().lower()
    return mode if mode in {"legacy", "off"} else "strict"
