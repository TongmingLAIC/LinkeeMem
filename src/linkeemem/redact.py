"""兼容旧记录接口，统一复用核心的写前脱敏。"""

from .core.redact import clean_data, redact

__all__ = ["clean_data", "redact"]
