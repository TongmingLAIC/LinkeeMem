"""C1 在临时核心库验证片段、来源、写前脱敏、可见范围和整批事务。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core.anchors import identity_anchors
from linkeemem.core.ingest import insert, prepare
from linkeemem.core.store import Store


def record(kind: str, data: dict, **extra: object) -> dict:
    return {"type": kind, "data": data, "timestamp": "2026-01-01T08:00:00+08:00", **extra}


class SegmentTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(tmp / "shared" / "core.db")

    def save(self, rows: list, **options: object) -> list[str]:
        prepared, rejected, _ = prepare(rows, **{"person": "tester", **options})
        self.assertFalse(rejected)
        with self.store.write() as db:
            return insert(db, prepared, raw_turn=bool(options.get("raw_turn")))

    def test_types_text_and_batch_provenance(self) -> None:
        samples = [
            ("screen", {"app": "A", "title": "B", "ocr": "C"}, "A B C"),
            ("gallery", {"caption": "白鹭", "location": "北湖"}, "白鹭 北湖"),
            ("sms", {"sender": "站点", "text": "提醒"}, "站点：提醒"),
            ("push", {"app": "日程", "text": "复习"}, "日程 复习"),
            ("calendar", {"title": "会议", "start": 1200, "participants": ["甲", "乙"]}, "会议 1200 甲 乙"),
            ("clipboard", {"text": "复制"}, "复制"),
            ("position", {"place": "北湖"}, "北湖"),
            ("chat", {"app": "A", "peer": "B", "text": "C"}, "A B：C"),
            ("recording", {"transcript": "录音"}, "录音"),
            ("note", {"title": "检查", "text": "场地"}, "检查 场地"),
            ("conversation", {"role": "user", "content": "我来处理"}, "我来处理"),
            ("trajectory", {"role": "assistant", "content": "开始"}, "开始"),
            ("custom", {"a": "一次", "b": "操作"}, "一次 操作"),
            ("new", {"text": "补充"}, "补充"),
        ]
        rows = [record(k, d) for k, d, _ in samples]
        prepared, rejected, notes = prepare(rows, person="tester", session_key="s", agent="a",
                                             project="p", device={"id": "d", "type": "pc"})
        self.assertEqual(rejected, [])
        self.assertIn("custom", "".join(notes))
        with self.store.write() as db:
            ids = insert(db, prepared)
            self.assertEqual(ids, [r["id"] for r in prepared])
            self.assertEqual(insert(db, prepared), ids)
        with self.store.read() as db:
            sources = db.execute("SELECT * FROM sources").fetchall()
            self.assertEqual(len(sources), 13)
            for source in sources:
                self.assertTrue(source["content_hash"])
                self.assertEqual(tuple(source[k] for k in ("person", "layer", "project", "agent", "session_key",
                                                          "device_id", "device_type")),
                                 ("tester", "member", "p", "a", "s", "d", "pc"))
            segments = db.execute("SELECT * FROM segments ORDER BY seq").fetchall()
            self.assertEqual([s["text"] for s in segments], [s[2] for s in samples])
            for index, seg in enumerate(segments):
                self.assertTrue(seg["id"].startswith("seg_"))
                self.assertEqual(seg["seq"], index)
                self.assertEqual(json.loads(seg["locator"])["index"], index)
                self.assertEqual(seg["occurred_at"], "2026-01-01T00:00:00+00:00")
                days = {"conversation": 90, "trajectory": 30}.get(seg["kind"], 180)
                self.assertEqual(datetime.fromisoformat(seg["expires_at"]) - datetime.fromisoformat(seg["created_at"]),
                                 timedelta(days=days))
            self.assertEqual(json.loads(segments[11]["locator"])["role"], "assistant")
            self.assertEqual(segments[-1]["source_id"], segments[-2]["source_id"])
            self.assertEqual(db.execute("SELECT count(*) FROM segments_fts WHERE segments_fts MATCH '场地'").fetchone()[0], 1)

    def test_rejected_rows_limit_and_retention(self) -> None:
        bad = [None, {}, record("note", {}), record("conversation", {"role": "user"}),
               record("sms", {"sender": "s"}), record("position", {"lat": 1}), record("custom", {"a": 1}),
               record("note", {"text": "x"}, id=1), record("note", {"text": "x"}, timestamp=False),
               record("note", {"text": "x", "score": float("nan")}),
               record("conversation", {"checkpoint": True, "role": "user", "content": "x"})]
        rows, failed, _ = prepare(bad, person="tester")
        self.assertFalse(rows)
        self.assertEqual([r["index"] for r in failed], list(range(len(bad))))
        self.assertTrue(all(r["reason"] for r in failed))
        self.assertFalse(self.store.path.exists())
        with self.assertRaises(ValueError):
            prepare([], person=" ")
        with self.assertRaises(ValueError):
            prepare([], person="tester", layer="wrong")
        batch = [bad[0], record("note", {"text": "甲" * 6001})] + [record("custom", {"a": "b"})] * 499
        rows, failed, notes = prepare(batch, person="tester", retention={"retention.system_days": 0})
        self.assertEqual(len(rows), 499)
        self.assertEqual(failed[0]["index"], 0)
        self.assertEqual((len(rows[0]["text"]), rows[0]["seq"], rows[0]["expires_at"]), (6000, 1, ""))
        for marker in ("500", "6000"):
            self.assertIn(marker, "".join(notes))

    def test_redaction_is_before_storage_search_and_anchor_extraction(self) -> None:
        secret = "sk-synthetic-key"
        phrase = "验证码 345678 4111111111111111 11010519491231002X 订单号 AB1200 北湖 13800138000"
        raw = record("position", {"place": phrase, "lat": 3, "nested": [{"longitude": 12, "key": secret}]},
                     anchors=[{"kind": "order_id", "value": "ab1200"},
                              {"kind": "tracking_id", "value": secret}], id=secret)
        options = {"words": ({"term": "北湖水库", "aliases": ["北湖"]},)}
        ids = self.save([raw, {**raw, "id": "sk-other-synthetic"}], **options)
        self.assertNotEqual(*ids)
        self.assertEqual(self.save([raw], **options), [ids[0]])
        self.assertEqual(raw["data"]["place"], phrase)
        with self.store.read() as db:
            row = db.execute("SELECT * FROM segments WHERE id=?", (ids[0],)).fetchone()
            saved = json.dumps(dict(row), ensure_ascii=False)
            for value in (secret, "345678", "4111111111111111", "11010519491231002X", "longitude"):
                self.assertNotIn(value, saved)
            data = json.loads(row["meta"])
            self.assertEqual(data["data"]["_redacted"], 8)
            self.assertNotIn("lat", data["data"])
            self.assertIn("北湖水库", row["terms"])
            identifiers = {r["kind"]: r for r in data["anchors"]}
            self.assertEqual(identifiers["term"]["value"], "北湖水库")
            self.assertEqual(identifiers["time"]["value"], row["occurred_at"])
            self.assertEqual(identifiers["order_id"]["method"], "given")
            self.assertEqual(identifiers["phone"]["value"], "13800138000")
            self.assertEqual(identity_anchors(data["anchors"]), [("order_id", "AB1200")])

    def test_nested_data_and_vocabulary_do_not_restore_sensitive_values(self) -> None:
        raw = record("note", {"text": "北湖", "extra": {"code": "654321", "card": 4111111111111111,
                                                     "sk-synthetic": "字段名也要清理"}})
        rows, failed, _ = prepare([raw], person="tester", words=({"term": "sk-demo", "aliases": ["北湖"]},))
        self.assertFalse(failed)
        extra = json.loads(rows[0]["meta"])["data"]["extra"]
        self.assertEqual(extra, {"code": "<验证码>", "card": "<卡号>"})
        self.assertNotIn("demo", rows[0]["terms"])
        self.assertNotIn("sk-demo", rows[0]["meta"])

    def test_identity_does_not_cross_visibility_and_session_boundaries(self) -> None:
        for external in ("", "client-id"):
            entry = record("clipboard", {"text": "相同正文"}, id=external)
            first = self.save([entry, entry])
            self.assertEqual(first[0], first[1])
            self.assertEqual(self.save([{**entry, "timestamp": 1767225600000}]), first[:1])
            for changed in ({"person": "other"}, {"layer": "team"}, {"project": "p"}, {"session_key": "s"}):
                self.assertNotEqual(self.save([entry], **changed), first[:1])
            retry = self.save([{**entry, "timestamp": 1}])
            self.assertEqual(retry == first[:1], bool(external))

    def test_raw_turn_preserves_roles_and_is_idempotent_during_replay(self) -> None:
        row = record("conversation", {"role": "user", "content": "收到", "speaker": "甲", "turn": 4}, id="msg-a")
        other = record("conversation", {"role": "assistant", "content": "收到"}, id="msg-a")
        ids = self.save([row, other], session_key="s", raw_turn=True)
        self.assertNotEqual(*ids)
        retry = {**row, "id": "msg-b", "timestamp": 1}
        self.assertEqual(self.save([retry], session_key="s", raw_turn=True), [ids[0]])
        self.assertNotEqual(self.save([retry], session_key="another", raw_turn=True), [ids[0]])
        with self.store.read() as db:
            locator = db.execute("SELECT locator FROM segments WHERE id=?", (ids[0],)).fetchone()[0]
            self.assertEqual(json.loads(locator), {"index": 0, "role": "user", "speaker": "甲", "turn": 4})

    def test_batch_uses_caller_transaction_and_rolls_back_on_error(self) -> None:
        rows, _, _ = prepare([record("note", {"text": "甲"}), record("note", {"text": "乙"})], person="tester")
        rows[1]["id"] = rows[0]["id"]
        with self.store.write():
            pass
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.write() as db:
                insert(db, rows)
        with self.store.read() as db:
            for table in ("segments", "sources", "segments_fts"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_concurrent_retries_do_not_leave_empty_sources(self) -> None:
        entry = record("note", {"text": "重试"}, id="one")
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(lambda _: self.save([entry])[0], range(12)))
        self.assertEqual(len(set(ids)), 1)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM segments").fetchone()[0], 1)
