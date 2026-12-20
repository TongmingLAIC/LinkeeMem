"""C1 用临时库验证片段引用、重复、改口和未决冲突。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, MemoryDraft
from linkeemem.core.store import _create_v1


class RememberTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "core.db"
        self.core = Core(self.path)
        self.draft = MemoryDraft("周报用 Word", subject="周报格式", person="甲", project="望舒",
                                 kind="preference", occurred_at="2026-01-02")

    def segment(self, ref: str, text: str = "周报用 Word", *, person: str = "甲", layer: str = "member",
                project: str = "望舒", occurred: str = "", status: str = "active", expires: str = "") -> str:
        with self.core.write() as db:
            db.execute("INSERT INTO sources(id, kind, person, layer, project) VALUES (?, 'session', ?, ?, ?)",
                       (ref, person, layer, project))
            db.execute("""INSERT INTO segments(id, source_id, kind, text, occurred_at, status, expires_at)
                          VALUES (?, ?, 'conversation', ?, ?, ?, ?)""", (ref, ref, text, occurred, status, expires))
        return ref

    def scalar(self, sql: str) -> int:
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql).fetchone()[0]

    def test_empty_and_version_one_reads_do_not_create_or_upgrade(self) -> None:
        self.assertEqual(self.core.evidence("old"), [])
        self.assertFalse(self.path.exists())
        with closing(sqlite3.connect(self.path)) as db, db:
            _create_v1(db)
            db.execute("INSERT INTO memories(id, text) VALUES ('old', '历史记录')")
        before = self.path.read_bytes()
        self.assertEqual(self.core.evidence("old"), [])
        self.assertEqual(self.core.get("old").text, "历史记录")
        self.assertEqual(self.path.read_bytes(), before)

    def test_duplicate_confirms_original_and_adds_sources_in_first_seen_order(self) -> None:
        mid, _ = self.core.remember(self.draft)
        self.assertTrue(self.core.get(mid).metadata["no_evidence"])
        a, b = self.segment("甲段"), self.segment("乙段")
        new = replace(self.draft, text="周报用 word。", occurred_at="2026-02-01", evidence=(b, a, b))
        self.assertEqual(self.core.remember_detailed(new), (mid, True, [], []))
        self.assertEqual(self.core.remember(new), (mid, True))
        self.assertEqual(self.core.evidence(mid), [b, a])
        memory = self.core.get(mid)
        self.assertFalse(memory.metadata.get("no_evidence"))
        self.assertEqual(memory.subject, self.draft.subject)
        self.assertEqual(memory.text, self.draft.text)
        self.assertEqual(memory.occurred_at, "2026-01-02T00:00:00+00:00")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM evidence WHERE method='agent' AND confidence=1"), 2)

    def test_bad_citation_cannot_retire_or_change_anything_even_via_duplicate(self) -> None:
        mid, _ = self.core.remember(self.draft)
        good = self.segment("ok")
        invalid = [
            "missing", self.segment("other", person="乙"), self.segment("team", layer="team"),
            self.segment("foreign", project="别的项目"), self.segment("inactive", status="archived"),
            self.segment("expired", expires="2000-01-01T00:00:00+00:00"),
        ]
        before = self.core.get(mid)
        for ref in invalid:
            with self.subTest(ref=ref):
                bad = replace(self.draft, evidence=(good, ref))
                with self.assertRaisesRegex(ValueError, "evidence"):
                    self.core.remember(bad)
                with self.assertRaisesRegex(ValueError, "evidence"):
                    self.core.remember_many([
                        replace(self.draft, text="周报改成 PDF", occurred_at="2026-01-10", evidence=(good,)), bad,
                    ])
                self.assertEqual(self.core.get(mid), before)
                self.assertEqual(self.core.evidence(mid), [])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM memories"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM evidence"), 0)

    def test_write_rejects_invalid_evidence_shape_and_false_provenance(self) -> None:
        for invalid in (None, "", "seg-1", ("",), (" ",), (None,), ({"segment_id": "x"},)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "evidence"):
                self.core.remember(replace(self.draft, evidence=invalid))
        forged = {"subject": "伪造", "conflict_group": "指定分组", "no_evidence": False, "evidence": ["x"]}
        mid, _ = self.core.remember(replace(self.draft, subject="", metadata=forged))
        item = self.core.get(mid)
        self.assertTrue(item.metadata["no_evidence"])
        self.assertEqual((item.subject, item.conflict_group, self.core.evidence(mid)), ("", "", []))
        self.assertNotIn("subject", item.metadata)
        self.assertNotIn("conflict_group", item.metadata)

    def test_evidence_read_rechecks_visibility_lifetime_and_withdrawal(self) -> None:
        refs = tuple(self.segment(str(i)) for i in range(4))
        self.segment("foreign", person="乙")
        mid, _ = self.core.remember(replace(self.draft, evidence=refs))
        with self.core.write() as db:
            db.execute("UPDATE segments SET status = 'archived' WHERE id = '0'")
            db.execute("UPDATE segments SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = '1'")
            db.execute("UPDATE evidence SET withdrawn_at = '2026-01-01T00:00:00+00:00' WHERE segment_id = '2'")
            # 模拟历史程序曾经写错关联。只读接口也不能传出其他人的片段 id。
            db.execute("INSERT INTO evidence(memory_id, segment_id) VALUES (?, 'foreign')", (mid,))
        self.assertEqual(self.core.evidence(mid), ["3"])
        with self.assertRaisesRegex(ValueError, "撤回"):
            self.core.remember(replace(self.draft, evidence=("2",)))
        self.assertEqual(self.core.evidence(mid), ["3"])
        self.assertTrue(self.core.archive(mid, hard=True))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM evidence"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM segments"), 5)

    def test_concurrent_confirmations_preserve_all_sources(self) -> None:
        drafts = [replace(self.draft, evidence=(self.segment(str(i)),)) for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self.core.remember, drafts))
        self.assertEqual(len({mid for mid, _ in results}), 1)
        self.assertEqual(sum(duplicate for _, duplicate in results), 7)
        self.assertCountEqual(self.core.evidence(results[0][0]), map(str, range(8)))

    def test_only_explicit_value_subjects_compete_within_same_scope(self) -> None:
        first, _ = self.core.remember(self.draft)
        for changes in ({"subject": ""}, {"subject": "月报格式"}, {"person": "乙"}, {"layer": "team"},
                        {"project": "别处"}, {"scope": "global"}, {"scope": "session", "session_id": "a"},
                        {"scope": "session", "session_id": "b"}, {"kind": "decision"}, {"kind": "fact"}):
            with self.subTest(changes=changes):
                result = self.core.remember_detailed(replace(self.draft, **changes))
                self.assertEqual(result[1:], (False, [], []))
        self.assertEqual(self.core.get(first).conflict_group, "")
        for changes in ({"subject": ""}, {"subject": "", "kind": "fact"}, {"kind": "workflow"},
                        {"kind": "skill"}, {"kind": "experience"}):
            original = replace(self.draft, **changes)
            self.core.remember(original)
            revised = replace(original, text="改成 PDF", occurred_at="2026-01-10")
            self.assertEqual(self.core.remember_detailed(revised)[1:], (False, [], []))

    def test_unresolved_conflict_groups_survive_additions_and_clear_after_resolution(self) -> None:
        a, b, c = self.core.remember_many_detailed([
            self.draft, replace(self.draft, text="周报用 Excel"), replace(self.draft, text="周报用 PDF"),
        ])
        self.assertEqual(a[1:], (False, [], []))
        self.assertEqual(b[1:], (False, [], [a[0]]))
        self.assertCountEqual(c[3], [a[0], b[0]])
        group = self.core.get(a[0]).conflict_group
        self.assertTrue(group)
        for mid in (a[0], b[0], c[0]):
            self.assertEqual((self.core.get(mid).status, self.core.get(mid).conflict_group), ("active", group))
        self.core.archive(b[0])
        self.assertEqual(self.core.get(a[0]).conflict_group, group)
        self.core.archive(c[0], hard=True)
        self.assertEqual(self.core.get(a[0]).conflict_group, "")

    def test_clear_correction_retires_prior_values_and_keeps_both_timelines(self) -> None:
        for kind in ("fact", "preference", "decision"):
            with self.subTest(kind=kind):
                original = replace(self.draft, kind=kind)
                a, b = self.core.remember_many([original, replace(original, text="周报用 Excel")])
                new = replace(original, text="周报改用 PDF", occurred_at="2026-02-01T09:15:00+08:00")
                mid, duplicate, retired, conflicts = self.core.remember_detailed(new)
                self.assertFalse(duplicate)
                self.assertCountEqual(retired, [a, b])
                self.assertEqual(conflicts, [])
                current = self.core.get(mid)
                self.assertIn(current.supersedes, retired)
                self.assertEqual(current.valid_from, "2026-02-01T01:15:00+00:00")
                for old_id in retired:
                    old = self.core.get(old_id)
                    self.assertEqual((old.status, old.superseded_by, old.conflict_group), ("superseded", mid, ""))
                    self.assertEqual(old.valid_to, current.valid_from)
                    self.assertEqual(old.superseded_at, current.recorded_at)

    def test_change_can_be_supported_by_the_cited_statement(self) -> None:
        old, _ = self.core.remember(self.draft)
        ref = self.segment("quote", "周报改成 Markdown。", occurred="2026-02-03T00:00:00+00:00")
        new = replace(self.draft, text="周报用 Markdown", evidence=(ref,), occurred_at="")
        result = self.core.remember_detailed(new)
        self.assertEqual(result[1:], (False, [old], []))
        self.assertEqual(self.core.get(old).valid_to, "2026-02-03T00:00:00+00:00")
        self.assertEqual(self.core.evidence(result[0]), [ref])

    def test_negations_questions_and_unrelated_quotes_do_not_overwrite(self) -> None:
        cases = [
            ("周报不要改成 PDF", ""), ("是否改用 PDF？", ""), ("准备改成 PDF", ""),
            ("周报用 PDF", "月报改成 PDF"), ("周报用 PDF", "周报改成 Excel"),
            ("周报不要改成 PDF", "周报改成 PDF"),
            ("预算 128", "预算改成 28"), ("周报用 PDF", "周报不要改成 PDF"),
        ]
        for i, (text, quote) in enumerate(cases):
            with self.subTest(text=text, quote=quote):
                original = replace(self.draft, project=str(i))
                old, _ = self.core.remember(original)
                refs = (self.segment(str(i), quote, project=str(i)),) if quote else ()
                new = replace(original, text=text, occurred_at="2026-02-01", evidence=refs)
                self.assertEqual(self.core.remember_detailed(new)[1:], (False, [], [old]))
                self.assertEqual(self.core.get(old).status, "active")

    def test_delayed_change_does_not_reverse_history_or_destroy_newer_value(self) -> None:
        old, _ = self.core.remember(self.draft)
        late = replace(self.draft, text="周报改用 PDF", occurred_at="2026-01-01")
        with self.assertRaisesRegex(ValueError, "occurredAt"):
            self.core.remember(replace(late, supersedes=old))
        self.assertEqual(self.core.remember_detailed(late)[1:], (False, [], [old]))
        original = self.core.get(old)
        self.assertEqual((original.status, original.valid_to, original.superseded_by), ("active", "", ""))

    def test_old_quote_with_no_explicit_date_does_not_look_like_a_new_change(self) -> None:
        old, _ = self.core.remember(self.draft)
        ref = self.segment("late", "周报已改用 PDF", occurred="2025-12-31T00:00:00+00:00")
        incoming = replace(self.draft, text="周报改用 PDF", occurred_at="", evidence=(ref,))
        self.assertEqual(self.core.remember_detailed(incoming)[1:], (False, [], [old]))
        self.assertEqual(self.core.get(old).status, "active")

    def test_delayed_correction_between_confirmations_cannot_retire_reconfirmed_value(self) -> None:
        old, _ = self.core.remember(self.draft)
        for when in ("2026-02-15", "2026-01-20"):
            self.assertEqual(self.core.remember(replace(self.draft, occurred_at=when)), (old, True))
        incoming = replace(self.draft, text="周报改用 PDF", occurred_at="2026-02-01")
        self.assertEqual(self.core.remember_detailed(incoming)[1:], (False, [], [old]))
        self.assertEqual(self.core.get(old).status, "active")
        self.assertEqual(self.core.get(old).valid_from, "2026-01-02T00:00:00+00:00")
