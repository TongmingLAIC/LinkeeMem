"""Shortcuts live here. Generated experiences are written into shared memory."""
from __future__ import annotations

from contextlib import contextmanager

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from linkeemem.request_trace import timed, span


def _now() -> int:
    return int(time.time() * 1000)


# Background generation retries a conversation or material this many times after
# a temporary model failure (rate limit, timeout, server error), then gives up.
MAX_DREAM_ATTEMPTS = 3
# A claim older than this belongs to a process that died mid-generation.
STALE_CLAIM_MS = 30 * 60 * 1000


def safe_skill_name(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:60]
    if slug:
        return slug
    digest = uuid.uuid5(uuid.NAMESPACE_URL, raw or "skill").hex[:8]
    return f"auto-skill-{digest}"


def safe_filename(raw: str) -> str | None:
    if "/" in raw or "\\" in raw or raw in {"", ".", ".."}:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]+", raw):
        return None
    return raw


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def messages_hash(messages: list[dict[str, str]]) -> str:
    normalized = [(m["role"].strip().lower(), m["content"].strip().replace("\r\n", "\n")) for m in messages]
    return hashlib.sha256(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class EvolutionStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.data_dir / "evolution.sqlite", check_same_thread=False)
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.row_factory = sqlite3.Row
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS skills (
              id TEXT PRIMARY KEY,
              name TEXT NOT NULL,
              description TEXT NOT NULL,
              shortcut TEXT NOT NULL DEFAULT '',
              content TEXT NOT NULL,
              agent_id TEXT NOT NULL,
              session_key TEXT NOT NULL,
              status TEXT NOT NULL,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_skills_agent_name ON skills(agent_id, name);
            CREATE TABLE IF NOT EXISTS pending_generations (
              session_key TEXT PRIMARY KEY,
              agent_id TEXT NOT NULL,
              step TEXT NOT NULL,
              prompt TEXT NOT NULL,
              payload TEXT NOT NULL,
              updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS shortcuts (
              id TEXT PRIMARY KEY,
              description TEXT NOT NULL,
              scene_summary TEXT NOT NULL DEFAULT '',
              tags TEXT NOT NULL DEFAULT '[]',
              agent_id TEXT NOT NULL,
              session_key TEXT NOT NULL,
              status TEXT NOT NULL,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dream_settings (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dream_sessions (
              session_key TEXT PRIMARY KEY,
              agent_id TEXT NOT NULL,
              messages TEXT NOT NULL,
              rounds INTEGER NOT NULL,
              chars INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dream_materials (
              id TEXT PRIMARY KEY,
              source TEXT NOT NULL,
              content TEXT NOT NULL,
              created_at INTEGER NOT NULL,
              status TEXT NOT NULL
            );
            """
        )
        # Older databases: claimed work is kept until it finishes, so a model
        # failure or a crash can hand it back instead of losing it.
        self._add_columns("dream_sessions", {
            "content_sha256": "TEXT NOT NULL DEFAULT ''",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "claimed_at": "INTEGER",
            "inflight": "TEXT",
            # 入队时的身份。后台线程没有请求上下文，靠这几列写回原来的团队和人。
            "workspace": "TEXT NOT NULL DEFAULT ''",
            "person": "TEXT NOT NULL DEFAULT ''",
            "role": "TEXT NOT NULL DEFAULT ''",
            "visible_persons": "TEXT NOT NULL DEFAULT ''",
            "caller": "TEXT NOT NULL DEFAULT ''",
            "device_json": "TEXT NOT NULL DEFAULT ''",
            # evolution_run 赶上后台正在沉淀同一条会话时，这次提交的轮次先排队，并在当前这一轮结束后
            # 不等凑轮次、不等空闲，紧接着沉淀。
            "run_now": "INTEGER NOT NULL DEFAULT 0",
        })
        self._add_columns("dream_materials", {
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "claimed_at": "INTEGER",
            # 一份资料是什么（文档名、表名），以及它的长度和哈希。正文在处理完或放弃时清掉，
            # 抽出来的记忆靠素材编号找回来源，所以撤回不需要正文。
            "label": "TEXT NOT NULL DEFAULT ''",
            "content_sha256": "TEXT NOT NULL DEFAULT ''",
            "content_chars": "INTEGER NOT NULL DEFAULT 0",
        })
        for table in ("dream_sessions", "dream_materials"):
            self._add_columns(table, {"last_error": "TEXT", "last_attempt_at": "REAL"})
        self._add_columns("shortcuts", {"click_count": "INTEGER NOT NULL DEFAULT 0",
                                        "last_click_at": "REAL", "sort_order": "INTEGER"})
        self._forget_processed_materials()
        self._db.execute("""CREATE TABLE IF NOT EXISTS dream_ingests (
            session_key TEXT NOT NULL, content_sha256 TEXT NOT NULL, PRIMARY KEY(session_key,content_sha256))""")
        self._db.commit()

    def _add_columns(self, table: str, columns: dict[str, str]) -> None:
        present = {row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")}
        for name, ddl in columns.items():
            if name not in present:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    def _forget_processed_materials(self) -> None:
        """Older databases kept the text of materials that were already processed. Drop it now."""
        rows = self._db.execute(
            "SELECT id, content, content_sha256 FROM dream_materials "
            "WHERE status IN ('done', 'failed', 'withdrawn') AND content != ''"
        ).fetchall()
        for row in rows:
            self._db.execute(
                "UPDATE dream_materials SET content = '', content_sha256 = ?, content_chars = ? WHERE id = ?",
                (_content_hash(row["content"]) if not row["content_sha256"] else row["content_sha256"],
                 len(row["content"]), row["id"]),
            )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with span("evolution.lock_wait"):
            self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    def close(self) -> None:
        # Take the lock like every other method. The dream thread may be in the middle
        # of a statement on this connection, and a connection closed underneath a
        # running statement is a native crash, not an exception. Closing twice is harmless.
        with self._locked():
            self._db.close()

    @timed("evolution.pending_write")
    def save_pending(self, *, session_key: str, agent_id: str, step: str, prompt: str, payload: dict[str, Any]) -> None:
        now = _now()
        encoded = json.dumps(payload, ensure_ascii=False)
        with self._locked():
            self._db.execute(
                """
                INSERT INTO pending_generations (session_key, agent_id, step, prompt, payload, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                  agent_id = excluded.agent_id,
                  step = excluded.step,
                  prompt = excluded.prompt,
                  payload = excluded.payload,
                  updated_at = excluded.updated_at
                """,
                (session_key, agent_id, step, prompt, encoded, now),
            )
            self._db.commit()

    @timed("evolution.pending_read")
    def load_pending(self, session_key: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                "SELECT session_key, agent_id, step, prompt, payload FROM pending_generations WHERE session_key = ?",
                (session_key,),
            ).fetchone()
        if not row:
            return None
        return {
            "session_key": row["session_key"],
            "agent_id": row["agent_id"],
            "step": row["step"],
            "prompt": row["prompt"],
            "payload": json.loads(row["payload"]),
        }

    def save_rollup(self, profile: str, sources: dict[str, str]) -> str:
        """团队汇总只缓存编号映射，不保留提示词和来源正文。"""
        key = f"team-rollup:{profile}:{uuid.uuid4().hex}"
        self.save_pending(session_key=key, agent_id=profile, step="team", prompt="", payload=sources)
        return key

    def rollup_sources(self, profile: str, rollup_id: str) -> dict[str, str]:
        """只接受当前库的汇总，拒绝其它库和普通会话的待续跑记录。"""
        pending = self.load_pending(rollup_id) if rollup_id.startswith(f"team-rollup:{profile}:") else None
        if not pending or pending["step"] != "team" or pending["agent_id"] != profile:
            raise ValueError("rollupId 无效，请在当前库先调 memory_rollup 拿到 rollupId")
        return pending["payload"]

    @timed("evolution.pending_delete")
    def delete_pending(self, session_key: str) -> None:
        with self._locked():
            self._db.execute("DELETE FROM pending_generations WHERE session_key = ?", (session_key,))
            self._db.commit()

    def count_skills(self) -> int:
        return self._count("skills")

    def count_shortcuts(self) -> int:
        return self._count("shortcuts")

    def _count(self, table: str) -> int:
        with self._locked():
            row = self._db.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE status = 'active'").fetchone()
        return int(row["n"])

    def list_skills(self, agent_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._locked():
            rows = self._db.execute(
                """
                SELECT id, name, description FROM skills
                WHERE agent_id = ? AND status = 'active'
                ORDER BY updated_at DESC LIMIT ?
                """,
                (agent_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_skill_by_name(self, agent_id: str, name: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                "SELECT * FROM skills WHERE agent_id = ? AND name = ? AND status = 'active'",
                (agent_id, name),
            ).fetchone()
        return dict(row) if row else None

    @timed("skill.persist")
    def save_skill(
        self,
        *,
        agent_id: str,
        session_key: str,
        name: str,
        description: str,
        shortcut: str,
        content: str,
        scripts: list[dict[str, str]],
        references: list[dict[str, str]],
    ) -> dict[str, Any]:
        skill_name = safe_skill_name(name)
        now = _now()
        existing = self.get_skill_by_name(agent_id, skill_name)
        skill_id = existing["id"] if existing else uuid.uuid4().hex
        action = "update" if existing else "create"
        with self._locked():
            if existing:
                self._db.execute(
                    """
                    UPDATE skills
                    SET description = ?, shortcut = ?, content = ?, session_key = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (description, shortcut, content, session_key, now, skill_id),
                )
            else:
                self._db.execute(
                    """
                    INSERT INTO skills (
                      id, name, description, shortcut, content, agent_id, session_key, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (skill_id, skill_name, description, shortcut, content, agent_id, session_key, now, now),
                )
            self._db.commit()
        directory = self._write_files(agent_id, skill_name, content, scripts, references)
        return {
            "id": skill_id,
            "name": skill_name,
            "action": action,
            "path": str(directory / "SKILL.md"),
        }

    def _write_files(
        self,
        agent_id: str,
        name: str,
        content: str,
        scripts: list[dict[str, str]],
        references: list[dict[str, str]],
    ) -> Path:
        agent = re.sub(r"[^A-Za-z0-9._-]+", "-", agent_id).strip("-") or "main"
        directory = self.data_dir / "skills" / agent / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(content, encoding="utf-8")
        self._write_support(directory / "scripts", scripts)
        self._write_support(directory / "references", references)
        return directory

    def _write_support(self, directory: Path, files: list[dict[str, str]]) -> None:
        wrote = False
        for item in files:
            filename = safe_filename(str(item.get("filename") or ""))
            body = item.get("content")
            if not filename or not isinstance(body, str) or not body:
                continue
            directory.mkdir(parents=True, exist_ok=True)
            (directory / filename).write_text(body, encoding="utf-8")
            wrote = True
        if not wrote and directory.exists():
            return

    @timed("shortcut.list")
    def list_shortcuts(self, agent_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._locked():
            rows = self._db.execute(
                """
                SELECT id, description, scene_summary, tags, agent_id, status, created_at, updated_at,
                       click_count, last_click_at, sort_order
                FROM shortcuts
                WHERE agent_id = ? AND status = 'active'
                ORDER BY sort_order ASC NULLS LAST, click_count DESC, updated_at DESC LIMIT ?
                """,
                (agent_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def invoke_shortcut(self, agent_id: str, shortcut_id: str) -> dict[str, Any]:
        """按当前库的所有权原子累加使用次数。"""
        with self._locked(), self._db:
            args = (agent_id, shortcut_id)
            cursor = self._db.execute(
                "UPDATE shortcuts SET click_count=click_count+1,last_click_at=? "
                "WHERE agent_id=? AND id=? AND status='active'", (_now(), *args))
            if cursor.rowcount != 1:
                raise ValueError("常用语不存在，请先调用 shortcut_list 获取当前库的 id")
            row = self._db.execute(
                "SELECT description,click_count FROM shortcuts WHERE agent_id=? AND id=?", args).fetchone()
            return {"id": shortcut_id, "content": row["description"], "clickCount": row["click_count"]}

    def shortcut_owner(self, shortcut_id: str) -> str | None:
        with self._locked():
            row = self._db.execute(
                "SELECT agent_id FROM shortcuts WHERE id = ? AND status = 'active'",
                (shortcut_id,),
            ).fetchone()
        return str(row["agent_id"]) if row else None

    @timed("shortcut.lookup")
    def find_shortcut(self, agent_id: str, description: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                """
                SELECT * FROM shortcuts
                WHERE agent_id = ? AND description = ? AND status = 'active'
                """,
                (agent_id, description.strip()),
            ).fetchone()
        return dict(row) if row else None

    @timed("shortcut.create")
    def create_shortcut(
        self,
        *,
        agent_id: str,
        session_key: str,
        description: str,
        scene_summary: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        text = description.strip()
        existing = self.find_shortcut(agent_id, text)
        if existing:
            return {"id": existing["id"], "description": existing["description"], "created": False}
        now = _now()
        shortcut_id = uuid.uuid4().hex
        with self._locked():
            self._db.execute(
                """
                INSERT INTO shortcuts (
                  id, description, scene_summary, tags, agent_id, session_key, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    shortcut_id,
                    text,
                    scene_summary,
                    json.dumps(tags or [], ensure_ascii=False),
                    agent_id,
                    session_key,
                    now,
                    now,
                ),
            )
            self._db.commit()
        return {"id": shortcut_id, "description": text, "created": True}

    @timed("shortcut.update")
    def update_shortcut(self, shortcut_id: str, *, description: str | None = None, scene_summary: str | None = None) -> bool:
        fields: list[str] = []
        values: list[Any] = []
        if description is not None:
            fields.append("description = ?")
            values.append(description.strip())
        if scene_summary is not None:
            fields.append("scene_summary = ?")
            values.append(scene_summary)
        if not fields:
            return False
        fields.append("updated_at = ?")
        values.append(_now())
        values.append(shortcut_id)
        with self._locked():
            cursor = self._db.execute(
                f"UPDATE shortcuts SET {', '.join(fields)} WHERE id = ? AND status = 'active'",
                values,
            )
            self._db.commit()
        return cursor.rowcount > 0

    def ensure_dream_timing(self, defaults: dict[str, str]) -> None:
        with self._locked():
            for key, value in defaults.items():
                self._db.execute(
                    "INSERT OR IGNORE INTO dream_settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
            self._db.commit()

    @timed("evolution.config_read")
    def dream_timing(self) -> dict[str, Any]:
        with self._locked():
            rows = self._db.execute("SELECT key, value FROM dream_settings").fetchall()
        raw = {row["key"]: row["value"] for row in rows}
        return {
            "idleSeconds": int(raw.get("idleSeconds", "60")),
            "accumulateRounds": int(raw.get("accumulateRounds", "1")),
            "accumulateMaxChars": int(raw.get("accumulateMaxChars", "16000")),
            "intervalSeconds": int(raw.get("intervalSeconds", "15")),
            "enabled": raw.get("enabled", "1") != "0",
            "consolidateEnabled": raw.get("consolidateEnabled", "1") != "0",
            "lastRunAt": int(raw["lastRunAt"]) if raw.get("lastRunAt") else None,
            "lastConsolidate": raw.get("lastConsolidate") or None,
        }

    @timed("evolution.config_write")
    def update_dream_timing(self, updates: dict[str, str]) -> dict[str, Any]:
        with self._locked():
            for key, value in updates.items():
                self._db.execute(
                    """
                    INSERT INTO dream_settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )
            self._db.commit()
        return self.dream_timing()

    @timed("evolution.enqueue")
    def append_dream_session(
        self,
        *,
        session_key: str,
        agent_id: str,
        messages: list[dict[str, str]],
        workspace: str = "",
        person: str = "",
        role: str = "",
        visible_persons: str = "",
        caller: str = "",
        device_json: str = "",
        run_now: bool = False,
        digest: str = "",
    ) -> dict[str, Any]:
        """Queue turns for the background.

        While the background is settling this conversation, the same turns handed in again (evolution_run
        with what is already queued or being settled) add nothing and are not queued a second time.
        Outside a pass every call is a round, as before: the same line sent again is another occurrence.
        run_now marks the session to be settled as soon as the current pass ends, without waiting
        for the round threshold or the idle time.
        """
        now = _now()
        actor = (workspace, person, role, visible_persons, caller, device_json)
        with self._locked(), self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT messages, rounds, chars, inflight, run_now, updated_at FROM dream_sessions WHERE session_key = ?",
                (session_key,),
            ).fetchone()
            if digest:
                added = self._db.execute("INSERT OR IGNORE INTO dream_ingests VALUES (?,?)", (session_key, digest))
                if not added.rowcount:
                    return {"rounds": int(row["rounds"]) if row else 0, "chars": int(row["chars"]) if row else 0,
                            "updatedAt": int(row["updated_at"]) if row else now, "added": 0, "duplicate": True}
            if row:
                queued = json.loads(row["messages"])
                settling = json.loads(row["inflight"])["messages"] if row["inflight"] else []
                if settling:
                    seen = {(item["role"], item["content"]) for item in [*queued, *settling]}
                    fresh = [item for item in messages if (item["role"], item["content"]) not in seen]
                else:
                    fresh = list(messages)
                if not fresh:
                    return {"rounds": int(row["rounds"]), "chars": int(row["chars"]), "added": 0, "updatedAt": int(row["updated_at"])}
                stored = [*queued, *fresh]
                rounds = int(row["rounds"]) + 1
                chars = int(row["chars"]) + sum(len(message["content"]) for message in fresh)
                self._db.execute(
                    """
                    UPDATE dream_sessions
                    SET agent_id = ?, messages = ?, rounds = ?, chars = ?, updated_at = ?, status = 'pending',
                        workspace = ?, person = ?, role = ?, visible_persons = ?, caller = ?, device_json = ?, run_now = ?
                    WHERE session_key = ?
                    """,
                    (agent_id, json.dumps(stored, ensure_ascii=False), rounds, chars, now, *actor,
                     1 if run_now or row["run_now"] else 0, session_key),
                )
            else:
                fresh = list(messages)
                stored = list(messages)
                rounds = 1
                chars = sum(len(message["content"]) for message in messages)
                self._db.execute(
                    """
                    INSERT INTO dream_sessions (
                      session_key, agent_id, messages, rounds, chars, updated_at, status,
                      workspace, person, role, visible_persons, caller, device_json, run_now
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (session_key, agent_id, json.dumps(stored, ensure_ascii=False), rounds, chars, now, *actor, 1 if run_now else 0),
                )
            if digest:
                self._db.execute("UPDATE dream_sessions SET content_sha256=? WHERE session_key=?", (digest, session_key))
        return {"rounds": rounds, "chars": chars, "added": len(fresh), "updatedAt": now}

    def claim_due_sessions(self, *, now: int, idle_ms: int, rounds: int, chars: int) -> list[dict[str, Any]]:
        with self._locked():
            self._recover_stale_sessions(now)
            rows = self._db.execute(
                """
                SELECT session_key, agent_id, messages, rounds, chars, updated_at, attempts,
                       workspace, person, role, visible_persons, caller, device_json, run_now
                FROM dream_sessions
                WHERE status = 'pending' AND inflight IS NULL
                  AND (run_now = 1 OR ((? - updated_at) >= ? AND (rounds >= ? OR chars >= ?)))
                """,
                (now, idle_ms, rounds, chars),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for row in rows:
                run_now = bool(row["run_now"])
                updated = self._db.execute(
                    """
                    UPDATE dream_sessions
                    SET inflight = ?, messages = '[]', rounds = 0, chars = 0, status = 'running', claimed_at = ?,
                        run_now = 0
                    WHERE session_key = ? AND status = 'pending' AND updated_at = ?
                    """,
                    (
                        json.dumps({"messages": json.loads(row["messages"]), "rounds": row["rounds"], "chars": row["chars"],
                                    "runNow": run_now}, ensure_ascii=False),
                        now,
                        row["session_key"],
                        row["updated_at"],
                    ),
                )
                if updated.rowcount != 1:
                    continue
                claimed.append(
                    {
                        "session_key": row["session_key"],
                        "agent_id": row["agent_id"],
                        "messages": json.loads(row["messages"]),
                        "updated_at": int(row["updated_at"]),
                        "attempts": int(row["attempts"] or 0),
                        "workspace": str(row["workspace"] or ""),
                        "person": str(row["person"] or ""),
                        "role": str(row["role"] or ""),
                        "visible_persons": str(row["visible_persons"] or ""),
                        "caller": str(row["caller"] or ""),
                        "device_json": str(row["device_json"] or ""),
                        "run_now": run_now,
                    }
                )
            self._db.commit()
        return claimed

    def record_failure(self, kind: str, key: str, error: str) -> None:
        """仅接收已分类的诊断信息，不存模型响应或正文。"""
        table, column = {"session": ("dream_sessions", "session_key"),
                         "material": ("dream_materials", "id")}[kind]
        with self._locked(), self._db:
            self._db.execute(
                f"UPDATE {table} SET last_error=?, last_attempt_at=? WHERE {column}=?",
                (error[:500], _now(), key),
            )

    def recent_failures(self, workspace: str = "", person: str = "") -> list[dict[str, Any]]:
        prefix = f"ws:{workspace}:"
        with self._locked():
            rows = self._db.execute(
                """
                SELECT 'session' AS kind, session_key AS id, last_error AS error, last_attempt_at AS at
                FROM dream_sessions WHERE last_error IS NOT NULL AND workspace=?
                  AND (?='' OR person=?)
                UNION ALL
                SELECT 'material', id, last_error, last_attempt_at FROM dream_materials
                WHERE last_error IS NOT NULL AND ((?='' AND substr(source,1,3)!='ws:')
                      OR (?!='' AND substr(source,1,length(?))=?))
                ORDER BY at DESC, id LIMIT 5
                """, (workspace, person, person, workspace, workspace, prefix, prefix),
            ).fetchall()
        return [dict(row) for row in rows]

    def finish_dream_session(self, session_key: str, claimed_updated_at: int, *, failed: bool = False) -> None:
        with self._locked():
            if failed:
                self._db.execute(
                    "UPDATE dream_sessions SET status='failed', messages='[]', device_json='' "
                    "WHERE session_key=? AND status='running' AND rounds=0", (session_key,))
            self._db.execute(
                """
                DELETE FROM dream_sessions
                WHERE session_key = ? AND status = 'running' AND updated_at = ? AND rounds = 0
                """,
                (session_key, claimed_updated_at),
            )
            # New turns arrived while generating: keep them, drop the finished part.
            self._db.execute(
                "UPDATE dream_sessions SET inflight = NULL, attempts = 0, claimed_at = NULL WHERE session_key = ?",
                (session_key,),
            )
            self._db.commit()

    def retry_dream_session(self, session_key: str) -> bool:
        """Hand a claimed conversation back after a temporary model failure.

        Returns False once it has failed MAX_DREAM_ATTEMPTS times; it is then
        dropped so a permanently failing model does not retry it forever.
        """
        with self._locked():
            kept = self._release_session(session_key)
            self._db.commit()
        return kept

    def _release_session(self, session_key: str) -> bool:
        row = self._db.execute(
            "SELECT messages, rounds, chars, attempts, inflight, run_now FROM dream_sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if row is None or not row["inflight"]:
            return False
        attempts = int(row["attempts"] or 0) + 1
        if attempts >= MAX_DREAM_ATTEMPTS:
            self._db.execute(
                "UPDATE dream_sessions SET inflight = NULL, claimed_at = NULL, attempts = 0 WHERE session_key = ?",
                (session_key,),
            )
            self._db.execute(
                "UPDATE dream_sessions SET status='failed', messages='[]', device_json='' "
                "WHERE session_key = ? AND status = 'running' AND rounds = 0",
                (session_key,),
            )
            return False
        inflight = json.loads(row["inflight"])
        messages = [*inflight["messages"], *json.loads(row["messages"])]
        self._db.execute(
            """
            UPDATE dream_sessions
            SET messages = ?, rounds = ?, chars = ?, status = 'pending', attempts = ?, inflight = NULL, claimed_at = NULL,
                run_now = ?
            WHERE session_key = ?
            """,
            (
                json.dumps(messages, ensure_ascii=False),
                int(row["rounds"]) + int(inflight["rounds"]),
                int(row["chars"]) + int(inflight["chars"]),
                attempts,
                1 if row["run_now"] or inflight.get("runNow") else 0,
                session_key,
            ),
        )
        return True

    def _recover_stale_sessions(self, now: int) -> None:
        """Return conversations claimed by a process that died before finishing."""
        stale = self._db.execute(
            "SELECT session_key FROM dream_sessions WHERE inflight IS NOT NULL AND claimed_at < ?",
            (now - STALE_CLAIM_MS,),
        ).fetchall()
        for row in stale:
            self._release_session(row["session_key"])
        # Claims made before this version kept nothing to hand back.
        self._db.execute(
            "DELETE FROM dream_sessions WHERE status = 'running' AND inflight IS NULL AND claimed_at IS NULL AND rounds = 0"
        )

    def take_pending_session(self, session_key: str) -> str:
        """立刻生成前独占这条会话。running 表示后台已经领走，不能再生成一次。"""
        return self.claim_for_run(session_key)["state"]

    @timed("evolution.claim")
    def claim_for_run(self, session_key: str) -> dict[str, Any]:
        """立刻生成前独占这条会话，并把排队的轮次一并取走，让它们和这次提交的一起生成。

        state 是 running（后台已经领走，不能再生成一次）、idle（没有排队）或 taken（已取走）；
        messages 是取走的轮次，只在 taken 时非空。
        """
        with self._locked(), self._db:
            self._recover_stale_sessions(_now())
            row = self._db.execute(
                "SELECT status, inflight, messages FROM dream_sessions WHERE session_key = ?",
                (session_key,),
            ).fetchone()
            if row is None:
                return {"state": "idle", "messages": []}
            if row["status"] == "running" or row["inflight"]:
                return {"state": "running", "messages": []}
            removed = self._db.execute(
                "DELETE FROM dream_sessions WHERE session_key = ? AND status = 'pending'",
                (session_key,),
            )
            self._db.commit()
            if removed.rowcount != 1:
                return {"state": "running", "messages": []}
            return {"state": "taken", "messages": json.loads(row["messages"])}

    @timed("evolution.material_write")
    def enqueue_material(self, *, source: str, content: str, label: str = "", limit: int = 200) -> bool:
        text = content.strip()
        if not text:
            return False
        with self._locked():
            existing = self._db.execute(
                """
                SELECT id FROM dream_materials
                WHERE status = 'pending' AND source = ? AND content = ?
                """,
                (source, text),
            ).fetchone()
            if existing:
                return False
            pending = self._db.execute(
                "SELECT COUNT(*) AS n FROM dream_materials WHERE status = 'pending'"
            ).fetchone()
            if int(pending["n"]) >= limit:
                return False
            self._db.execute(
                """
                INSERT INTO dream_materials
                  (id, source, content, created_at, status, label, content_sha256, content_chars)
                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (uuid.uuid4().hex, source, text[:4000], _now(), label[:200], _content_hash(text), len(text)),
            )
            self._db.commit()
        return True

    def claim_materials(self, limit: int = 5) -> list[dict[str, Any]]:
        with self._locked():
            self._db.execute(
                "UPDATE dream_materials SET status = 'pending', claimed_at = NULL "
                "WHERE status = 'running' AND (claimed_at IS NULL OR claimed_at < ?)",
                (_now() - STALE_CLAIM_MS,),
            )
            rows = self._db.execute(
                """
                SELECT id, source, content FROM dream_materials
                WHERE status = 'pending' ORDER BY created_at LIMIT ?
                """,
                (limit,),
            ).fetchall()
            claimed = [dict(row) for row in rows]
            for item in claimed:
                self._db.execute(
                    "UPDATE dream_materials SET status = 'running', claimed_at = ? WHERE id = ?", (_now(), item["id"]),
                )
            self._db.commit()
        return claimed

    def finish_material(self, material_id: str, *, failed: bool = False) -> None:
        """The material has been used: keep its length and hash, drop its text."""
        with self._locked():
            # A material withdrawn while it was being processed stays withdrawn.
            self._db.execute(
                "UPDATE dream_materials SET status = ?, content = '', last_error=CASE WHEN ? THEN last_error END "
                "WHERE id = ? AND status != 'withdrawn'",
                ("failed" if failed else "done", failed, material_id),
            )
            self._db.execute("UPDATE dream_materials SET content = '' WHERE id = ?", (material_id,))
            self._db.commit()

    def retry_material(self, material_id: str) -> bool:
        """Put a material back after a temporary model failure; give up after MAX_DREAM_ATTEMPTS."""
        with self._locked():
            row = self._db.execute("SELECT attempts FROM dream_materials WHERE id = ?", (material_id,)).fetchone()
            attempts = int(row["attempts"] or 0) + 1 if row else MAX_DREAM_ATTEMPTS
            status = "pending" if attempts < MAX_DREAM_ATTEMPTS else "failed"
            self._db.execute(
                "UPDATE dream_materials SET status = ?, attempts = ?, claimed_at = NULL WHERE id = ?",
                (status, attempts, material_id),
            )
            if status == "failed":
                # Nobody will read this text again.
                self._db.execute("UPDATE dream_materials SET content = '' WHERE id = ?", (material_id,))
            self._db.commit()
        return status == "pending"

    def dream_counts(self) -> dict[str, int]:
        with self._locked():
            # A claimed session is still being settled. It stops counting when it is finished, so a
            # reader waiting for zero is not told "done" the moment the background picks the work up.
            sessions = self._db.execute(
                "SELECT COUNT(*) AS n FROM dream_sessions WHERE rounds > 0 OR inflight IS NOT NULL"
            ).fetchone()
            materials = self._db.execute(
                "SELECT COUNT(*) AS n FROM dream_materials WHERE status = 'pending'"
            ).fetchone()
        return {"sessions": int(sessions["n"]), "materials": int(materials["n"])}

    def mark_dream_run(self, now: int | None = None) -> None:
        self.update_dream_timing({"lastRunAt": str(now if now is not None else _now())})

    def mark_consolidate(self, summary: str = "", now: int | None = None) -> None:
        stamp = str(now if now is not None else _now())
        self.update_dream_timing({"lastConsolidate": stamp, "lastConsolidateSummary": summary})

    @timed("shortcut.delete")
    def delete_shortcut(self, shortcut_id: str) -> bool:
        with self._locked():
            cursor = self._db.execute("DELETE FROM shortcuts WHERE id = ?", (shortcut_id,))
            self._db.commit()
        return cursor.rowcount > 0
