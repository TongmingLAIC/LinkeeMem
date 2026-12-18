# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""AuditLogHook — append-only, tamper-evident tool-call audit log.

Every tool dispatch produces (at most) two records:

    pre  — emitted in pre_tool_use, captures tool_name + args + decision
    post — emitted in post_tool_use, captures result hash + error + ts

A Merkle-style hash chain links records: each record carries
`prev_hash` = hash of the previous record's canonical-JSON encoding,
and `record_hash` = hash of (prev_hash || this_record_minus_record_hash).
Tampering with any prior record (or removing one) breaks every
subsequent record's `record_hash`, which `verify_audit_log` detects.

Format: one JSON object per line at `storage/<profile>/audit.jsonl`,
UTF-8, LF-terminated.

Secret redaction: arg values whose KEY matches a redaction regex
(`api_key`, `password`, `token`, `secret`, ...) are replaced with
`"[REDACTED]"` before logging. Credential-shaped values in exception
text are redacted as well because provider and transport errors commonly
include the rejected request detail.

Request bodies (the text a memory, document, table row or graph triple is
made of) are not written to the log either: by default a body is recorded as
its length and hash, so forgetting a memory leaves no copy of it here. Set
`LINKEE_AUDIT_CONTENT=full` to log bodies verbatim. Paths, ids, kinds and
other short arguments are logged as before. Two more count as bodies: the
query of an exact lookup, which is how the server checks whether a memory
already exists and so carries the memory's whole text, and a string of 64
characters or more inside `metadata`.

Concurrency: appenders lock each audit file across hooks and processes.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from filelock import FileLock

from linkeemem.engine.plane_cache import plane_cache
from linkeemem.engine.core.context import RequestContext
from linkeemem.engine.core.hooks import Allow, AskUser, Deny, HookDecision, Rewrite
from linkeemem.engine.timing import report_event

# Field names whose VALUES will be redacted before logging. Match is
# case-insensitive on the full key. We prefer false positives (over-
# redact a non-secret field) to false negatives (leak a secret).
_REDACT_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|password|passwd|token|secret|authorization|bearer|access[_-]?key|client[_-]?secret)"
)
_REDACTED = "[REDACTED]"
_BEARER_TEXT_RE = re.compile(r"(?i)\bBearer\s+([^\s,;]+)")
_SECRET_TEXT_RE = re.compile(
    r"(?i)([\"']?"
    r"(?:api[_-]?key|password|passwd|token|secret|authorization|access[_-]?key|client[_-]?secret)"
    r"[\"']?\s*[:=]\s*)([\"']?)([^\s,;}\"']+)([\"']?)"
)
_RAW_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")

_HASH_HEX_LEN = 16  # truncated SHA-256 hex; 64 bits of collision resistance


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(obj: Any) -> str:
    """JSON encode with sorted keys + no extra whitespace, for hashing."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _short_hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:_HASH_HEX_LEN]


def _redact(value: Any) -> Any:
    """Return a copy of `value` with secret-shaped keys redacted."""
    if isinstance(value, dict):
        return {
            k: (_REDACTED if _REDACT_KEY_RE.search(str(k)) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _redact_text(value: str) -> str:
    """Redact common credential formats embedded in diagnostic text."""
    value = _BEARER_TEXT_RE.sub(f"Bearer {_REDACTED}", value)
    value = _SECRET_TEXT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{_REDACTED}{match.group(4)}",
        value,
    )
    return _RAW_SECRET_RE.sub(_REDACTED, value)


# Arguments that carry what a call wrote: the text of a memory, a document, a
# table's rows, graph triples, a conversation. They are kept as a length and a
# hash unless LINKEE_AUDIT_CONTENT=full.
_BODY_KEYS = frozenset(
    {
        "content",
        "text",
        "items",
        "records",
        "triples",
        "messages",
        "output",
        "rows",
        "chunks",
        "evidence",
        "markdown",
        "body",
        "documents",
    }
)
# A string this long under any other key is treated as a body as well.
_BODY_MIN_CHARS = 512
# What the server itself puts in a memory's metadata is names, ids and flags, all short. A caller
# can put anything there, so a string in metadata counts as a body from this length on.
_METADATA_MIN_CHARS = 64


def keep_audit_content() -> bool:
    """True when request bodies should be logged verbatim (LINKEE_AUDIT_CONTENT=full)."""
    return os.environ.get("LINKEE_AUDIT_CONTENT", "").strip().lower() == "full"


def _body_summary(value: Any) -> dict[str, Any]:
    """Length and hash of a request body, in place of the body itself."""
    if isinstance(value, str):
        encoded = value
    else:
        try:
            encoded = _canonical(value)
        except Exception:
            encoded = str(value)
    return {"redacted": True, "chars": len(encoded), "sha256": _short_hash(encoded)}


def _without_bodies(
    value: Any, *, is_body: bool = False, min_chars: int = _BODY_MIN_CHARS
) -> Any:
    """Copy of the arguments where every request body is replaced by its length and hash."""
    if is_body:
        return None if value is None else _body_summary(value)
    if isinstance(value, dict):
        # Before it writes a memory the server looks the same text up to see whether it already
        # exists (memory_recall with exact). That query is the memory, not a question someone asked.
        exact_lookup = bool(value.get("exact"))
        return {
            k: _without_bodies(
                v,
                is_body=str(k) in _BODY_KEYS or (exact_lookup and k == "query"),
                min_chars=_METADATA_MIN_CHARS if str(k) == "metadata" else min_chars,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_without_bodies(v, min_chars=min_chars) for v in value]
    if isinstance(value, str) and len(value) >= min_chars:
        return _body_summary(value)
    return value


def _audit_args(args: dict[str, Any]) -> dict[str, Any]:
    """The arguments as they go into the log: secrets redacted, bodies summarized unless asked for."""
    redacted = _redact(args)
    return redacted if keep_audit_content() else _without_bodies(redacted)


def _decision_to_record(decision: HookDecision) -> dict[str, Any]:
    if isinstance(decision, Allow):
        return {"kind": "allow"}
    if isinstance(decision, Deny):
        return {"kind": "deny", "reason": decision.reason}
    if isinstance(decision, AskUser):
        return {
            "kind": "ask_user",
            "prompt": decision.prompt,
            "details": _redact(decision.details),
        }
    if isinstance(decision, Rewrite):
        # Don't log full rewritten args twice — but record that a rewrite
        # happened. (post-record will log the args actually used.)
        return {"kind": "rewrite"}
    return {"kind": "unknown"}


def _result_summary(result: Any) -> dict[str, Any]:
    """Produce a compact result fingerprint for the post record."""
    if result is None:
        return {"hash": None, "size": 0}
    try:
        encoded = _canonical(result)
    except Exception:
        encoded = str(result)
    return {"hash": _short_hash(encoded), "size": len(encoded)}


class AuditLogHook:
    """Both pre and post hooks; emits one record on each call."""

    name = "audit_log"

    def __init__(self, audit_path: Path | str) -> None:
        self._path = Path(audit_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._prev_hash: str | None = None

    # ------------------------------------------------------ public hooks

    async def pre_tool_use(
        self,
        ctx: RequestContext,
        tool_name: str,
        args: dict[str, Any],
    ) -> HookDecision:
        # We don't actually decide anything; we *will* log the eventual
        # decision in `post_tool_use`. Returning Allow keeps us out of
        # the way of policy hooks.
        #
        # NOTE: AuditLogHook is intentionally placed LAST in the chain,
        # so by the time it runs, prior policy hooks have already either
        # vetoed (we won't see post for that call from this hook because
        # the loop already short-circuited and called HookChain.post,
        # which DOES run us — see HookChain.post in core/hooks.py).
        return Allow()

    async def post_tool_use(
        self,
        ctx: RequestContext,
        tool_name: str,
        args: dict[str, Any],
        result: Any,
        error: Exception | None,
    ) -> None:
        # `result` is the handler's return value, OR the structured
        # short-circuit dict produced by HookChain.pre when a prior
        # hook returned Deny / AskUser. We tag those distinctly.
        decision_kind = "allow"
        if isinstance(result, dict) and result.get("kind") in ("denied", "asks_user"):
            decision_kind = result["kind"]

        record = {
            "ts": _now_iso(),
            "trace_id": ctx.trace_id,
            "session_id": ctx.session_id,
            "profile": ctx.profile,
            "tool": tool_name,
            "args": _audit_args(args),
            "decision": decision_kind,
            "result": _result_summary(result if error is None else None),
            "error": (
                None
                if error is None
                else _redact_text(f"{type(error).__name__}: {error}")
            ),
        }
        await self._append(record)

    # ------------------------------------------------------ chain logic

    async def _append(self, record: dict[str, Any]) -> None:
        await asyncio.to_thread(self._append_sync, record)

    def _append_sync(self, record: dict[str, Any]) -> None:
        # Every request creates a fresh hook. Lock across instances and
        # processes, including cancellation of a thread's async waiter.
        key = (self._path.resolve(),)
        with FileLock(str(self._path) + ".lock", timeout=30).acquire(poll_interval=0.003):
            try:
                stat = self._path.stat()
                stamp = (stat.st_size, stat.st_mtime_ns)
            except FileNotFoundError:
                stamp = (0, 0)
            previous = plane_cache.get("audit_tail", key, stamp)
            if previous is None:
                started = time.perf_counter()
                previous = _load_tail_hash(self._path)
                report_event("audit_tail_load", (time.perf_counter() - started) * 1000, bytes=stamp[0])
            record["prev_hash"] = previous
            record_hash = _short_hash(_canonical(record))
            record["record_hash"] = record_hash
            line = _canonical(record) + "\n"
            started = time.perf_counter()
            _append_line(self._path, line)
            report_event("audit_append", (time.perf_counter() - started) * 1000, size=len(line))
            stat = self._path.stat()
            self._prev_hash = plane_cache.put("audit_tail", key, (stat.st_size, stat.st_mtime_ns), record_hash)


# ============================================================ verification


def audit_private(workspace: str, reader: str, tool: str, items: list[dict[str, Any]]) -> None:
    """Record only the owners and counts in the workspace hash chain."""
    from linkeemem.admin_data import memory_database

    subjects: dict[str, int] = {}
    for item in items:
        person = str(item.get("person") or "")
        if item.get("layer") == "member" and person and person != reader:
            subjects[person] = subjects.get(person, 0) + 1
    if subjects:
        now = _now_iso()
        AuditLogHook(memory_database(workspace).with_name("audit.jsonl"))._append_sync({
            "action": "admin.read_private", "reader": reader, "subjects": subjects,
            "tool": tool, "at": now, "ts": now, "profile": workspace,
        })


def verify_audit_log(path: Path | str) -> tuple[bool, str | None, int]:
    """Re-check the hash chain end-to-end.

    Returns (ok, first_bad_record_or_None, total_records).
    `first_bad` is a human-readable description, e.g.
    "line 17: prev_hash mismatch (expected abc..., got xyz...)".
    """
    p = Path(path)
    if not p.exists():
        return True, None, 0

    prev: str | None = None
    n = 0
    with p.open("r", encoding="utf-8") as fh:
        for i, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError as exc:
                return False, f"line {i}: malformed JSON ({exc})", n
            stored = rec.get("record_hash")
            if not isinstance(stored, str):
                return False, f"line {i}: missing record_hash", n
            if rec.get("prev_hash") != prev:
                return (
                    False,
                    f"line {i}: prev_hash mismatch (expected {prev!r}, got {rec.get('prev_hash')!r})",
                    n,
                )
            # Reconstruct the input that was hashed: the record minus its
            # own record_hash.
            recompute = {k: v for k, v in rec.items() if k != "record_hash"}
            if _short_hash(_canonical(recompute)) != stored:
                return False, f"line {i}: record_hash mismatch", n
            prev = stored
            n += 1
    return True, None, n


# ============================================================ helpers


# How many bytes to read from the end of the log when resuming the chain.
# One record is ~1-2 KB, so 1 MiB covers hundreds of records; a bigger
# value only matters when single records approach this size.
_TAIL_WINDOW_BYTES = 1 << 20


def _hash_from_jsonl_line(raw: str | bytes) -> str | None:
    """Parse one JSONL record and return its record_hash, if readable."""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        rec = json.loads(raw)
    except json.JSONDecodeError:
        return None
    h = rec.get("record_hash")
    return h if isinstance(h, str) else None


def _load_tail_hash(path: Path) -> str | None:
    """Read the last record's record_hash so we can resume the chain.

    The log grows without bound while every tool call rebuilds the hook and
    reloads the tail, so a full pass makes writes slower over time. Instead
    read a fixed window from the end of the file and take the last complete
    line; a torn final line (crash mid-write, no trailing newline) is
    ignored in favour of the last complete record. Only when the window
    holds no complete line at all (records larger than the window, or a
    fresh small file) do we fall back to scanning the whole file.
    """
    if not path.exists() or path.stat().st_size == 0:
        return None
    with path.open("rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        window = min(size, _TAIL_WINDOW_BYTES)
        fh.seek(size - window)
        data = fh.read(window)
    parts = data.split(b"\n")
    if window < size:
        parts = parts[1:]  # drop the fragment cut by the window start
    # The final element is either empty (file ends with a newline) or a
    # torn line without one; neither is a complete record.
    for raw in reversed(parts[:-1]):
        raw = raw.strip()
        if raw:
            return _hash_from_jsonl_line(raw)
    if window >= size:
        return None  # the whole file was read and holds no complete record
    # Pathological case: every line in the window was longer than it. Take
    # the slow path once instead of failing to resume the chain.
    last = None
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                last = line
    return _hash_from_jsonl_line(last) if last else None


def _append_line(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


__all__ = ["AuditLogHook", "verify_audit_log"]
