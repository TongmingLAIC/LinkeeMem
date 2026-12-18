"""事件归并、重建、可见范围和分页均使用合成输入。"""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from linkeemem import events, records


class EventTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "LINKEE_DATA_ROOT": str(tmp/"memory"), "SKILL_EVOLUTION_DATA_DIR": str(tmp/"evolution")
        }, clear=True))
        self.path = tmp/"memory"/"storage"/"shared"/"memory.db"

    def add(self, n, text, person="alice", **opts):
        return records.ingest("shared", [{"type": "sms", "id": f"synthetic-{n}",
            "timestamp": 1700000000000+n*1000, "data": {"sender": "shop", "text": text}}], person=person, **opts)

    def test_shipping_anchor_rebuild_out_of_order_archive_and_unrelated(self):
        self.add(3, "运单号 YT77001 快递抵达", project="x")
        self.add(1, "订单号 JD77001 运单号 YT77001 已支付", project="x")
        self.add(4, "运单号 YT77001 签收", project="x")
        self.add(2, "运单号 YT77001 已揽件", project="x")
        self.add(8, "订单号 TK88770 窗口取票")
        self.add(9, "订单号 TK88771 窗口取票")
        self.add(10, "订单号 TK88772 窗口取票")
        self.add(11, "附近 19223222 独立记录")
        page = events.read("shared", key="jd77001")
        self.assertEqual(len(page["events"]), 1)
        event = page["events"][0]
        self.assertEqual(event["memberCount"], 4)
        self.assertEqual([m["at"] for m in event["members"]], sorted(m["at"] for m in event["members"]))
        self.assertEqual(events.rebuild("shared"), {"events": 4, "members": 7})
        self.assertEqual(events.read("shared", id=event["id"]), page)
        first = events.read("shared", id=event["id"], limit=2)
        next_page = events.read("shared", id=event["id"], cursor=first["cursor"], limit=2)
        self.assertIsNone(next_page["cursor"])
        self.assertEqual(first["events"][0]["members"] + next_page["events"][0]["members"], event["members"])
        matched = events.block("shared", "TK88772", [{"id": event["members"][0]["id"]}])
        self.assertEqual(matched[0]["keys"], [{"kind": "order_id", "value": "TK88772"}])
        self.assertEqual(matched[1]["id"], event["id"])
        self.assertFalse(events.block("shared", "天气", []))
        records.archive("shared", ids=[m["id"] for m in event["members"]])
        self.assertFalse(events.read("shared", key="JD77001")["events"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status,member_count FROM events WHERE id=?", (event["id"],)).fetchone(), ("archived", 0))

    def test_bridge_proposes_merge_and_replay_keeps_partition(self):
        a = self.add(1, "订单号 A12345 首条")
        b = self.add(2, "交易号 B12345 首条")
        bridge = self.add(3, "订单号 A12345 交易号 B12345 已处理")
        self.assertEqual(bridge["events"], a["events"])
        self.assertNotEqual(bridge["events"], b["events"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tidy_proposals WHERE kind='event_merge'").fetchone()[0], 1)
        before = events.list_page("shared")["events"]
        self.assertEqual(events.rebuild("shared")["events"], 2)
        self.assertEqual(events.list_page("shared")["events"], before)
        # 两条单号各自的记录先到，再补一条发生时间更早的记录，结果要和按时间重建相同。
        self.add(0, "订单号 A12345 交易号 B12345 提前付款")
        incremental = events.list_page("shared")["events"]
        self.assertEqual(len(incremental), 1)
        events.rebuild("shared")
        self.assertEqual(events.list_page("shared")["events"], incremental)

    def test_hidden_members_keys_cards_and_block_limits(self):
        self.add(1, "订单号 M12345 运单号 H12345 private", project="secret")
        public = self.add(2, "订单号 M12345 public", project="shown")
        self.add(3, "订单号 M12345 other person", person="bob", project="shown")
        allowed = {"member_persons": ["alice"], "projects": ["shown"]}
        expected = [{"kind": "order_id", "value": "M12345"}]
        seen = events.block("shared", "M12345", [], visibility=allowed)[0]
        self.assertEqual(seen["keys"], expected)
        self.assertEqual([m["id"] for m in seen["members"]], public["ids"])
        self.assertFalse(events.read("shared", key="H12345", visibility=allowed)["events"])
        self.assertFalse(events.block("shared", "M12345", [], visibility={"include_team": True}))
        for i in range(10, 20):
            self.add(i, "订单号 M12345 " + "长" * 250, project="shown")
        seen = events.block("shared", "M12345", [], visibility=allowed)[0]
        self.assertEqual(len(seen["members"]), 8)
        self.assertEqual(seen["more"], 3)
        self.assertTrue(seen["truncated"])
        self.assertLessEqual(sum(len(m["text"]) for m in seen["members"]), 1200)
