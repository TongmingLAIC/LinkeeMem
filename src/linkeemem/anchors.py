"""兼容旧记录接口，统一复用核心的锚点提取。"""

from .core.anchors import PATTERNS, STRONG, extract, identity_anchors

__all__ = ["PATTERNS", "STRONG", "extract", "identity_anchors"]
