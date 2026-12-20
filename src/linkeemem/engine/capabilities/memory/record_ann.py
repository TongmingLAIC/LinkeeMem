"""Optional in-memory HNSW candidate selection for a records_vec snapshot."""
from __future__ import annotations

import threading
from typing import Any

import numpy as np

from linkeemem.engine.core.logging import get_logger

_log = get_logger("records.ann")


class RecordIndex:
    """One index per immutable vector matrix. Never cache visibility decisions."""

    def __init__(self) -> None:
        self._building = threading.Lock()
        self._ready = False
        self._index: Any = None

    def _build(self, matrix: np.ndarray) -> Any:
        try:
            import hnswlib
        except ImportError:
            return None
        index = hnswlib.Index(space="cosine", dim=matrix.shape[1])
        index.init_index(max_elements=len(matrix), ef_construction=160, M=24, random_seed=42)
        # Integer labels are row positions in this exact matrix. No database
        # contents, labels or index files are persisted outside SQLite.
        index.add_items(matrix, num_threads=1)
        index.set_ef(256)
        return index

    def candidates(
        self, matrix: np.ndarray, query: np.ndarray, visible: list[int], limit: int,
    ) -> set[int] | None:
        """Return candidate labels or None to use the existing exhaustive path."""
        # The caller already over-fetches for hybrid ranking. For small or
        # highly selective searches the exact path is cheaper and complete.
        if len(visible) <= max(128, 2 * limit):
            return None
        budget = max(128, 2 * limit * len(matrix) // len(visible))
        if budget >= len(matrix) or budget > max(512, 8 * limit):
            return None
        try:
            if not self._ready:
                # Other readers can still use the matrix during construction.
                if not self._building.acquire(blocking=False):
                    return None
                try:
                    if not self._ready:
                        try:
                            self._index = self._build(matrix)
                        finally:
                            self._ready = True
                finally:
                    self._building.release()
            if self._index is None:
                return None
            labels, _ = self._index.knn_query(query, k=budget, num_threads=1)
            selected = set(labels[0].tolist()).intersection(visible)
            return selected if len(selected) >= limit else None
        except (RuntimeError, ValueError, OSError, MemoryError, AttributeError, TypeError) as exc:
            _log.warning("records_ann_fallback", extra={"err": type(exc).__name__})
            return None
