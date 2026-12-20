"""独立核心的直接写入、显式取代和历史读取。所有库都在临时目录中。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, Memory, MemoryDraft


class CoreApiTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "虚构团队" / "core.db"
        self.core = Core(self.path)
        self.draft = MemoryDraft("周报使用 Word", person="甲", project="望舒", kind="preference")

    def count(self) -> int:
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]

    def test_direct_write_survives_reopen_and_untrusted_metadata(self) -> None:
        self.assertIsNone(self.core.get("未建库"))
        self.assertFalse(self.path.exists())
        metadata = {
            "person": "乙", "project": "别的项目", "layer": "team", "origin": "model",
            "no_evidence": False, "source_tier": "doc", "evidence": ["不存在"], "_evidence": [{}],
            "supersedes": "别人的记忆", "occurredAt": "伪造时间", "sessionKey": "伪造会话",
            "device": {"id": "测试设备"}, "version": "1.1",
        }
        item_id, duplicate = self.core.remember(replace(self.draft, metadata=metadata))
        self.assertFalse(duplicate)
        self.assertEqual(metadata["person"], "乙")
        memory = Core(self.path).get(item_id)
        self.assertIsInstance(memory, Memory)
        self.assertEqual((memory.id, memory.text, memory.status), (item_id, self.draft.text, "active"))
        self.assertEqual((memory.person, memory.project, memory.layer), ("甲", "望舒", "member"))
        self.assertEqual((memory.origin, memory.source_tier, memory.confidence), ("agent", "direct", 1.0))
        self.assertEqual((memory.occurred_at, memory.valid_to, memory.superseded_at), ("", "", ""))
        self.assertEqual(datetime.fromisoformat(memory.recorded_at).tzinfo, timezone.utc)
        self.assertEqual(memory.recorded_at, memory.updated_at)
        self.assertTrue(memory.metadata["no_evidence"])
        for key in ("person", "project", "layer", "origin", "source_tier"):
            self.assertEqual(memory.metadata[key], getattr(memory, key))
        for key in ("_evidence", "evidence", "supersedes", "occurredAt", "sessionKey"):
            self.assertNotIn(key, memory.metadata)
        self.assertEqual(memory.metadata["device"], {"id": "测试设备"})
        self.assertEqual(memory.metadata["version"], "1.1")
        self.assertFalse(self.path.with_name("memory.db").exists())

    def test_public_kinds_map_to_core_and_stay_distinct(self) -> None:
        kinds = {"fact": "fact", "preference": "preference", "decision": "decision",
                 "workflow": "rule", "skill": "procedure", "experience": "procedure"}
        for public_kind, kind in kinds.items():
            item_id, duplicate = self.core.remember(replace(self.draft, kind=public_kind))
            self.assertFalse(duplicate)
            memory = self.core.get(item_id)
            self.assertEqual((memory.public_kind, memory.kind), (public_kind, kind))

    def test_invalid_drafts_cannot_leak_into_db_even_on_duplicate_match(self) -> None:
        self.core.remember(self.draft)
        invalid = [
            {"text": "  "}, {"text": None}, {"kind": "summary"}, {"kind": "other"},
            {"scope": "unknown"}, {"layer": "other"}, {"origin": "model"}, {"origin": "import"},
            {"occurred_at": "没有日期"}, {"project": None}, {"metadata": []},
            {"metadata": {"x": object()}}, {"metadata": {"x": float("nan")}},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.core.remember(replace(self.draft, **overrides))
        self.assertEqual(self.count(), 1)

    def test_dedup_distinguishes_owner_project_layer_scope_session_and_event_time(self) -> None:
        original = replace(self.draft, content_key="同文", occurred_at="2026-12-16T08:00:00+08:00")
        item_id, _ = self.core.remember(original)
        equivalent = replace(original, text="周报使用 Word。", occurred_at="2026-12-16T00:00:00Z")
        self.assertEqual(self.core.remember(equivalent), (item_id, True))
        self.assertEqual(self.core.get(item_id).text, self.draft.text)
        variations = [
            {"person": "乙"}, {"project": "星河"}, {"layer": "team"}, {"kind": "fact"},
            {"scope": "global"}, {"scope": "session"}, {"scope": "session", "session_id": "另一会话"},
            {"occurred_at": ""}, {"occurred_at": "2026-12-17"},
        ]
        for overrides in variations:
            with self.subTest(overrides=overrides):
                draft = replace(original, **overrides)
                other, duplicate = self.core.remember(draft)
                self.assertFalse(duplicate)
                self.assertEqual(self.core.remember(draft), (other, True))
        another, repeated = self.core.remember(original, deduplicate=False)
        self.assertFalse(repeated)
        self.assertNotEqual(another, item_id)
        self.assertEqual(self.count(), len(variations) + 2)

    def test_explicit_replacement_records_both_timelines_and_preserves_text(self) -> None:
        old_id, _ = self.core.remember(replace(self.draft, occurred_at="2026-12-15"))
        new = replace(self.draft, text="周报改用 Markdown", supersedes=old_id, occurred_at="2026-12-16")
        new_id, _ = self.core.remember(new)
        old = self.core.get(old_id)
        current = self.core.get(new_id)
        self.assertEqual((old.status, old.text, old.superseded_by), ("superseded", self.draft.text, new_id))
        self.assertEqual((current.status, current.supersedes), ("active", old_id))
        self.assertEqual(old.valid_from, "2026-12-15T00:00:00+00:00")
        self.assertEqual(old.valid_to, "2026-12-16T00:00:00+00:00")
        self.assertEqual(old.valid_to, current.valid_from)
        self.assertEqual(old.superseded_at, current.recorded_at)
        self.assertEqual(old.updated_at, current.recorded_at)
        self.assertFalse(self.core.archive(old_id))
        with self.assertRaises(ValueError):
            self.core.remember(new)
        self.assertEqual(self.count(), 2)

    def test_profile_and_global_keep_original_session_without_splitting_duplicates(self) -> None:
        for scope in ("profile", "global"):
            with self.subTest(scope=scope):
                draft = replace(self.draft, scope=scope, session_id="周一会议")
                first, _ = self.core.remember(draft)
                other = replace(draft, session_id="周二会议")
                self.assertEqual(self.core.remember(other), (first, True))
                self.assertEqual(self.core.get(first).metadata["sessionKey"], "周一会议")

    def test_replacement_checks_original_even_if_new_text_is_a_duplicate(self) -> None:
        old_id, _ = self.core.remember(self.draft)
        new = replace(self.draft, text="周报用 Markdown")
        target, _ = self.core.remember(new)
        for overrides in ({"person": "乙"}, {"project": ""}, {"layer": "team"}, {"supersedes": "错号"}):
            invalid = replace(replace(new, supersedes=old_id), **overrides)
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.core.remember(invalid)
        self.assertEqual(self.core.get(old_id).status, "active")
        self.assertEqual(self.core.remember(replace(new, supersedes=old_id)), (target, True))
        self.assertEqual(self.core.get(old_id).superseded_by, target)
        self.assertEqual(self.core.get(target).supersedes, old_id)
        self.assertEqual(self.count(), 2)

    def test_batch_preserves_multiplicity_and_rolls_back_including_replacement(self) -> None:
        ids = self.core.remember_many([self.draft, self.draft, MemoryDraft("虚构记录")])
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([self.core.get(i).text for i in ids], [self.draft.text, self.draft.text, "虚构记录"])
        original = self.core.get(ids[0])
        change = replace(self.draft, text="周报改用 Markdown", supersedes=ids[0])
        with self.assertRaises(ValueError):
            self.core.remember_many([change, MemoryDraft("失败前已插入"), change])
        self.assertEqual(self.core.get(ids[0]), original)
        self.assertEqual(self.count(), 3)

    def test_all_mutations_go_through_one_write_context_per_request(self) -> None:
        with patch.object(self.core, "write", wraps=self.core.write) as write:
            first, _ = self.core.remember(self.draft)
            second, _ = self.core.remember(replace(self.draft, text="改用表格", supersedes=first))
            self.core.remember_many([MemoryDraft("甲"), MemoryDraft("乙")])
            self.core.get(first)
            self.core.archive(second)
            self.core.archive(second, hard=True)
        self.assertEqual(write.call_count, 5)

    def test_archive_preserves_history_and_hard_delete_removes_it(self) -> None:
        item_id, _ = self.core.remember(self.draft)
        self.assertTrue(self.core.archive(item_id))
        self.assertFalse(self.core.archive(item_id))
        archived = self.core.get(item_id)
        self.assertEqual((archived.status, archived.text), ("archived", self.draft.text))
        self.assertTrue(archived.archived_at)
        with self.assertRaises(ValueError):
            self.core.remember(replace(self.draft, supersedes=item_id))
        active_id, duplicate = self.core.remember(self.draft)
        self.assertFalse(duplicate)
        self.assertNotEqual(active_id, item_id)
        self.assertTrue(self.core.archive(item_id, hard=True))
        self.assertIsNone(self.core.get(item_id))
        self.assertFalse(self.core.archive(item_id, hard=True))

    def test_32_concurrent_writers_check_and_insert_once(self) -> None:
        ready = Barrier(32, timeout=30)

        def write(_: int) -> tuple[str, bool]:
            ready.wait()
            return Core(self.path).remember(self.draft)

        with ThreadPoolExecutor(max_workers=32) as pool:
            saved = list(pool.map(write, range(32)))
        self.assertEqual(len({key for key, _ in saved}), 1)
        self.assertEqual(sum(duplicate for _, duplicate in saved), 31)
        self.assertEqual(self.count(), 1)

    def test_concurrent_replacements_cannot_both_win(self) -> None:
        old_id, _ = self.core.remember(self.draft)
        ready = Barrier(2, timeout=30)

        def change(text: str) -> str:
            ready.wait()
            try:
                return Core(self.path).remember(replace(self.draft, text=text, supersedes=old_id))[0]
            except ValueError as exc:
                self.assertIn("已被替换", str(exc))
                return ""

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(change, ["改用表格", "改用纯文本"]))
        self.assertEqual(results.count(""), 1)
        self.assertEqual(self.core.get(old_id).superseded_by, next(result for result in results if result))
        self.assertEqual(self.count(), 2)
