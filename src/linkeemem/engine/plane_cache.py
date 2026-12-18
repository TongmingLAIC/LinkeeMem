"""Bounded, process-wide cache for read-only data-plane snapshots."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from pathlib import Path
from typing import Any, TypeVar

from linkeemem.fusion_flags import plane_cache_enabled

T = TypeVar("T")


class PlaneCache:
    def __init__(self, capacity: int = 8, ttl: float = 600) -> None:
        self.capacity = capacity
        self.ttl = ttl
        self._lock = threading.Lock()
        self._items: dict[str, OrderedDict[tuple, tuple[float, Hashable, Any]]] = {}

    def get(self, kind: str, key: tuple, stamp: Hashable) -> Any:
        if not plane_cache_enabled():
            return None
        with self._lock:
            bucket = self._items.setdefault(kind, OrderedDict())
            now = time.monotonic()
            while bucket and now - next(iter(bucket.values()))[0] >= self.ttl:
                bucket.popitem(last=False)
            entry = bucket.get(key)
            if entry is None or entry[1] != stamp:
                return None
            bucket.move_to_end(key)
            bucket[key] = (now, stamp, entry[2])
            return entry[2]

    def put(self, kind: str, key: tuple, stamp: Hashable, value: T) -> T:
        if plane_cache_enabled():
            with self._lock:
                bucket = self._items.setdefault(kind, OrderedDict())
                bucket[key] = (time.monotonic(), stamp, value)
                bucket.move_to_end(key)
                if len(bucket) > self.capacity:
                    bucket.popitem(last=False)
        return value

    def get_or_build(self, kind: str, key: tuple, stamp: Hashable, build: Callable[[], T]) -> T:
        # No process lock across disk I/O, ranking, or provider calls.
        value = self.get(kind, key, stamp)
        return value if value is not None else self.put(kind, key, stamp, build())


def kb_generation(directory: Path) -> int:
    try:
        return int((directory / "kb_generation").read_text(encoding="ascii"))
    except (OSError, ValueError):
        return 0


plane_cache = PlaneCache()
