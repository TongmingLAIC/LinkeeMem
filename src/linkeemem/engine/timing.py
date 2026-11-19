"""Per-call timing for storage tools, to find where time goes when the library slows down.

Every tool call is split into phases (setup, operation, assemble, call, close).
A call slower than ``LINKEE_SLOW_MS`` (default 1000, 0 turns it off) prints one
JSON line to stderr, prefixed with ``[linkeemem slow]``. When
``LINKEE_TIMING_FILE`` names a file, every call is appended to it as JSON lines
for later analysis.

Only names, sizes and durations are recorded, never tool arguments or results:
memory content stays out of logs.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

_WRITE_LOCK = threading.Lock()
DEFAULT_SLOW_MS = 1000.0


def slow_threshold_ms() -> float:
    """Calls at or above this many milliseconds are reported; 0 or less disables the report."""
    raw = os.environ.get("LINKEE_SLOW_MS", "").strip()
    try:
        return float(raw) if raw else DEFAULT_SLOW_MS
    except ValueError:
        return DEFAULT_SLOW_MS


class CallTimer:
    """Collects phase durations for one tool call."""

    def __init__(self, tool: str) -> None:
        self.tool = tool
        self.fields: dict[str, Any] = {}
        self.phases: dict[str, float] = {}
        self._started = time.perf_counter()

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.phases[name] = self.phases.get(name, 0.0) + (time.perf_counter() - started) * 1000

    def note(self, **fields: Any) -> None:
        self.fields.update({key: value for key, value in fields.items() if value is not None})

    def finish(self, *, error: str | None = None) -> dict[str, Any]:
        total = (time.perf_counter() - self._started) * 1000
        threshold = slow_threshold_ms()
        entry: dict[str, Any] = {
            "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "tool": self.tool,
            **self.fields,
            "total_ms": round(total, 1),
            "phases_ms": {name: round(value, 1) for name, value in self.phases.items()},
            "ok": error is None,
        }
        if error:
            entry["error"] = error
        entry["slow"] = threshold > 0 and total >= threshold
        _report(entry)
        return entry


def result_size(result: Any) -> int | None:
    """Number of items a read returned, when the result says so."""
    if isinstance(result, dict):
        for key in ("results", "items", "rows"):
            value = result.get(key)
            if isinstance(value, list):
                return len(value)
    return None


def _report(entry: dict[str, Any]) -> None:
    line = json.dumps(entry, ensure_ascii=False)
    if entry["slow"]:
        # stdout carries the MCP protocol; diagnostics go to stderr only.
        print(f"[linkeemem slow] {line}", file=sys.stderr, flush=True)
    path = os.environ.get("LINKEE_TIMING_FILE", "").strip()
    if not path:
        return
    try:
        with _WRITE_LOCK, open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass  # Timing must never fail a tool call.
