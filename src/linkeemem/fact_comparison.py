"""整理前核对事实的规则已并入核心，旧模块保留导出名。"""

from .core.facts import equivalent, same_time, trigger

__all__ = ["equivalent", "same_time", "trigger"]
