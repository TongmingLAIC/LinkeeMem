"""C2 同一只读快照内的候选、归组和本地扩展，不启动外部服务。"""
from __future__ import annotations

import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, MemoryDraft
from linkeemem.core.recall import rank
from linkeemem.core.search_text import index_terms
from linkeemem.core.store import Store, _create_v1, _segments_v2


def vector(x: float, y: float) -> tuple[str, int, bytes]:
    return ("fake:unit", 2, struct.pack("<2f", x, y))


class RecallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "core.db"
        self.store = Store(self.path)
        self.core = Core(self.path)

    def save(self, text: str, **values: object) -> str:
        return self.core.remember(MemoryDraft(text, **{"person": "tester", **values}))[0]

    def record(self, text: str, *, person: str = "tester", project: str = "",
               anchors: list | None = None, at: str = "2026-01-01") -> str:
        row = {"type": "note", "timestamp": at, "data": {"text": text}, "anchors": anchors}
        return self.core.ingest([row], person=person, project=project)["ids"][0]

    def ranked(self, query: str, *, filters: dict | None = None, **options: object) -> tuple[list, list]:
        with self.store.read() as db:
            return rank(db, query, filters or {}, **{"top_k": 8, **options})

    def test_fts_coverage_time_order_and_lookahead(self) -> None:
        older = self.save("夜班 旧组", occurred_at="2026-01-02")
        newer = self.save("夜班 新组", occurred_at="2026-01-03")
        hits, segments = self.ranked("夜班", top_k=1)
        self.assertEqual([h["id"] for h in hits], [newer, older])
        self.assertEqual({h["matchSource"] for h in hits}, {"keyword"})
        self.assertEqual(segments, [])
        self.assertEqual(self.ranked("夜班 alpha bravo charlie delta echo"), ([], []))
        self.assertEqual(self.ranked("！？"), ([], []))

    def test_visibility_before_keyword_and_vector_cutoff(self) -> None:
        visible = self.save("预审 物业 合同", project="p")
        allowed = self.record("可见 物业", project="p")
        with self.store.write() as db:
            db.executemany("""INSERT INTO memories(id,text,person,terms,project)
                              VALUES (?,'物业','other',?,'p')""",
                           [(f"hidden-{n}", index_terms("物业")) for n in range(110)])
            db.execute("INSERT INTO sources(id,kind,person,project) VALUES('src','note','tester','other')")
            db.executemany("""INSERT INTO segments(id,source_id,seq,kind,text,terms)
                              VALUES (?,'src',?,'note','物业',?)""",
                           [(f"unseen-{n}", n, index_terms("物业")) for n in range(110)])
            for table, vecs, key in (("memories", "memory_vec", visible), ("segments", "segment_vec", allowed)):
                db.execute(f"INSERT INTO {vecs} SELECT id,?,?,?,0 FROM {table}", vector(1, 0))
                db.execute(f"UPDATE {vecs} SET vec=? WHERE id=?", (vector(0.5, 0.8)[2], key))
        filters = {"member_persons": ["tester"], "projects": ["p"]}
        hits, segments = self.ranked("物业", filters=filters, vector=vector(1, 0))
        self.assertEqual([h["id"] for h in hits + segments], [visible, allowed])
        self.assertTrue(all(h["matchSource"] == "keyword+vector" and h["score"] == 1 for h in hits + segments))
        for no_access in ({"member_persons": []}, {"projects": []}):
            self.assertEqual(self.ranked("物业", filters=no_access, vector=vector(1, 0)), ([], []))

    def test_reciprocal_rank_and_invalid_vector_fallback(self) -> None:
        both = self.save("green tea kettle")
        lexical = self.save("green tea")
        semantic = self.save("matcha")
        weak = self.save("sports")
        with self.store.write() as db:
            for item, xy in ((both, (1, 0)), (semantic, (0.8, 0.6)), (weak, (0.1, 0.99))):
                db.execute("INSERT INTO memory_vec VALUES (?,?,?,?,0)", (item, *vector(*xy)))
        hits, _ = self.ranked("green tea", vector=vector(1, 0))
        self.assertEqual([h["id"] for h in hits], [both, lexical, semantic])
        self.assertEqual(hits[0]["score"], round((1 / 62 + 1 / 61) / (2 / 61), 4))
        self.assertEqual([h["matchSource"] for h in hits], ["keyword+vector", "keyword", "vector"])
        for invalid in (None, ("other", 2, vector(1, 0)[2]), vector(0, 0), vector(float("nan"), 0),
                        ("fake:unit", 3, b"")):
            hits, _ = self.ranked("green tea", vector=invalid)
            self.assertEqual([h["id"] for h in hits], [lexical, both])

    def test_anchor_alias_and_evidence_promote_associated_memory(self) -> None:
        seg = self.record("已送达门口", anchors=[{"kind": "order_id", "value": "A00123"}])
        mid = self.save("签收人是小李", evidence=(seg,))
        self.record("另一个人的订单号 A00123", person="other")
        self.save("不能见到的签收结论", person="other")
        filters = {"member_persons": ["tester"]}
        hits, rows = self.ranked("订单号 A00123", filters=filters)
        self.assertEqual([h["id"] for h in hits], [mid])
        self.assertEqual([h["id"] for h in rows], [seg])
        self.assertEqual(rows[0]["matchSource"], "anchor")
        self.assertEqual(hits[0]["matchSource"], "evidence")
        self.assertEqual([q["id"] for q in hits[0]["_quotes"]], [seg])
        self.assertEqual(self.ranked("A00123", filters={**filters, "include": ["segments"]})[0], [])
        self.assertEqual(self.ranked("A00123", filters={**filters, "include": ["memory", "evidence"]})[1], [])
        alias = self.save("负责人是小杨", subject="仓储系统")
        terms = ({"term": "仓储系统", "aliases": ["WMS"]},)
        hits, _ = self.ranked("WMS", filters=filters, words=terms)
        self.assertEqual([h["id"] for h in hits], [alias])
        self.assertEqual(hits[0]["matchSource"], "subject")

    def test_evidence_checked_both_directions_and_by_scope(self) -> None:
        valid = self.record("北方物流", project="p")
        expired = self.record("北方物流已过期", project="p")
        withdrawn = self.record("北方物流已撤回", project="p")
        other = self.record("北方物流跨库", project="q")
        mid = self.save("周末取件", project="p", evidence=(valid, expired, withdrawn))
        with self.store.write() as db:
            db.execute("UPDATE segments SET expires_at='2000-01-01' WHERE id=?", (expired,))
            db.execute("UPDATE evidence SET withdrawn_at='2026-01-02' WHERE segment_id=?", (withdrawn,))
            db.execute("INSERT INTO evidence(memory_id,segment_id) VALUES (?,?)", (mid, other))
        hits, _ = self.ranked("周末取件")
        self.assertEqual([h["id"] for h in hits[0]["_quotes"]], [valid])
        self.assertEqual(self.ranked("跨库")[0], [])
        self.assertEqual(self.ranked("撤回")[0], [])
        grants = {"tester": {"projects": ["p"], "kinds": ["fact"]}}
        hits, _ = self.ranked("周末取件", filters={"member_scopes": grants})
        self.assertEqual(hits[0]["_quotes"], [])
        self.assertEqual(self.ranked("北方物流", filters={"member_scopes": grants}), ([], []))

    def test_time_words_and_explicit_bounds(self) -> None:
        today = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
        last = today - timedelta(days=7)
        mid = self.save("打球", occurred_at=last.isoformat())
        sid = self.record("打球", at=last.isoformat())
        current = self.save("打球周末", occurred_at=today.isoformat())
        for query in ("上周打球", "上周发生了什么"):
            a, b = self.ranked(query)
            self.assertEqual([h["id"] for h in a + b], [mid, sid])
        a, b = self.ranked("打球", filters={"between": [today.isoformat(), today.isoformat()]})
        self.assertEqual([h["id"] for h in a + b], [current])

    def test_expansion_uses_only_visible_names_and_same_filters(self) -> None:
        self.save("林海项目由 Alice Parker 负责。")
        self.save("林海项目由 Carol Smith 负责。", person="other")
        expected = self.save("Alice Parker 住在郑州。")
        blocked = self.save("Alice Parker 曾在广州工作。", person="other")
        hidden_seed = self.save("Carol Smith 在武汉工作。")
        filters = {"member_persons": ["tester"]}
        self.assertNotIn(expected, [h["id"] for h in self.ranked("林海项目", filters=filters)[0]])
        hits, _ = self.ranked("林海项目", filters=filters, expand=1)
        ids = [h["id"] for h in hits]
        self.assertIn(expected, ids)
        self.assertTrue({blocked, hidden_seed}.isdisjoint(ids))
        self.assertEqual(len(ids), len(set(ids)))

    def test_rerank_conflict_within_subject_can_be_disabled(self) -> None:
        reliable = self.save("交接流程正常", subject="交接", occurred_at="2026-01-01")
        uncertain = self.save("交接流程复查", subject="交接", occurred_at="2026-01-02")
        with self.store.write() as db:
            db.execute("UPDATE memories SET conflict_group='' WHERE id=?", (reliable,))
            db.execute("UPDATE memories SET conflict_group='pending',confidence=.6 WHERE id=?", (uncertain,))
        self.assertEqual(self.ranked("交接", rerank=False)[0][0]["id"], uncertain)
        hits = self.ranked("交接")[0]
        self.assertEqual(hits[0]["id"], reliable)
        self.assertTrue(hits[1]["conflict"])

    def test_expansion_finds_subject_when_name_is_absent_from_text(self) -> None:
        seed = self.save("林海项目由张明负责。")
        linked = self.save("值班办公室在南楼。", subject="张明")
        self.save("另一项目办公室在西楼。", subject="张明", project="other")
        hits, _ = self.ranked("林海项目", filters={"projects": [""]}, expand=1)
        self.assertEqual([h["id"] for h in hits], [seed, linked])
        self.assertEqual(hits[1]["matchSource"], "subject")

    def test_v1_v2_read_fallback_does_not_migrate(self) -> None:
        for v in (1, 2):
            with self.subTest(version=v), closing(sqlite3.connect(":memory:")) as db:
                db.row_factory = sqlite3.Row
                _create_v1(db)
                if v == 2:
                    _segments_v2(db)
                    db.execute("UPDATE schema_meta SET value='2' WHERE key='core_version'")
                    db.execute("INSERT INTO sources(id,kind,person) VALUES ('src','note','tester')")
                    db.execute("""INSERT INTO segments(id,source_id,kind,text,meta) VALUES
                        ('s','src','note','已送达','{"anchors":[{"kind":"order_id","value":"WX0012"}]}')""")
                db.execute("INSERT INTO memories(id,text) VALUES ('m','旧库项目')")
                db.execute("PRAGMA query_only=ON")
                hits, segments = rank(db, "旧库", {}, top_k=5, vector=vector(1, 0))
                self.assertEqual([h["id"] for h in hits], ["m"])
                self.assertEqual(segments, [])
                if v == 2:
                    _, segments = rank(db, "WX0012", {}, top_k=5)
                    self.assertEqual([h["id"] for h in segments], ["s"])
                self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='core_version'").fetchone()[0], str(v))
