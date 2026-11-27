# Copyright (C) 2026 Xiaomi Corporation.
#
# OS-Memory is an open source project by Xiaomi Corporation,
# supported by Beijing Tongming Lake Information Technology Application
# Innovation Center (TLAIC).
#
# This product is licensed under the Apache License, Version 2.0.
# You may obtain a copy of the License in the LICENSE file at
# http://www.apache.org/licenses/LICENSE-2.0
#
# Modified by the LinKeeMem project on 2026-11-27: this file was moved into
# LinKeeMem (linkeemem.events.engine) and renamed. The local changes are
# listed in linkeemem/events/CHANGES.md.

"""LinKeeMem 事件记忆的引擎：把带时间的记录归并成事件，再由模型写出标题、摘要和事实。

导入本包不需要模型服务。数据层在导入时就加载；对外的库接口
``EventLibrary``（连同 ``format_memories`` 和 ``ModelServiceError``）在第一次用到时才加载，
这样只用数据层的调用方不会连带载入归并和撰写模块。接口说明见 ``library.py``。
"""

from linkeemem.events.engine.memory import EventMemory
from linkeemem.events.engine.schema import (
    AtomicObservation,
    CanonicalEvent,
    EventRelation,
    ObservationFeatures,
    Provenance,
    TimeRange,
)

__all__ = [
    "AtomicObservation", "CanonicalEvent", "EventLibrary", "EventMemory", "EventRelation",
    "LibraryLockedError", "LibraryNotBuiltError", "LibraryStateError", "ModelServiceError",
    "ObservationFeatures", "Provenance", "TimeRange", "format_memories",
]

_LAZY = {"EventLibrary", "LibraryLockedError", "LibraryNotBuiltError", "LibraryStateError",
         "ModelServiceError", "format_memories"}


def __getattr__(name):
    # PEP 562: load the library interface only when actually requested, so the
    # bare data layer stays importable without the online/SAGE dependencies.
    if name in _LAZY:
        from linkeemem.events.engine import library
        return getattr(library, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(__all__)
