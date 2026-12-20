"""从应用入口验证新核心的事件回执、事件块和事件读取。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from test_core_compat import application
from linkeemem.core.store import Store

PERSON = "tester"


def sms(n: int, text: str, **data) -> dict:
    return {"type": "sms", "id": f"synthetic-{n}", "timestamp": 1700000000000 + n * 1000,
            "data": {"sender": "shop", "text": text, **data}}


class EventToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "memory/storage/shared/core.db"
        self.app = self.enterContext(application(self.root, "core"))

    def call(self, tool: str, **args) -> dict:
        return self.app.call_tool(tool, args)

    def ingest(self, *records: dict, **args) -> dict:
        return self.call("records_ingest", records=list(records), **args)

    def test_records_ingest_reports_events_and_unmerged_bridge(self) -> None:
        paid = self.ingest(sms(1, "订单号 A12345 运单号 B12345 已支付"))
        picked = self.ingest(sms(2, "运单号 B12345 已揽件"), sms(3, "没有单号的短信"))
        self.assertEqual(picked["events"], paid["events"])
        self.assertEqual((picked["written"], picked["duplicates"]), (2, 0))
        # 重试同一条记录不重复写入，回执仍指出它所属的事件。
        again = self.ingest(sms(1, "订单号 A12345 运单号 B12345 已支付"))
        self.assertEqual((again["written"], again["duplicates"], again["events"]), (0, 1, paid["events"]))
        other = self.ingest(sms(4, "订单号 C77777 交易号 D99999 另一笔"))
        self.assertNotEqual(other["events"], paid["events"])
        bridge = self.ingest(sms(5, "订单号 A12345 交易号 D99999 合并支付"))
        self.assertEqual(bridge["events"], paid["events"])
        self.assertIn("1 条记录同时带着多个事件的单号，已挂到成员最早的事件，未合并", bridge["note"])
        self.assertNotIn("同时带着", picked["note"])
        with Store(self.path).read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE status='active'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM segments").fetchone()[0], 5)
        # 归档一个成员后事件仍在；全部归档后事件归档。
        self.call("memory_forget", id=picked["ids"][0])
        self.call("memory_forget", id=bridge["ids"][0])
        self.call("memory_forget", id=paid["ids"][0])
        with Store(self.path).read() as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT member_count,status FROM events ORDER BY member_count")], [(0, "archived"), (1, "active")])
        # 一个批次里既有拒绝项也有带单号的记录时，回执照常给出事件。
        mixed = self.call("records_ingest", records=[sms(6, "订单号 E65432 新单"), {"type": "sms", "data": {}}])
        self.assertEqual(len(mixed["rejected"]), 1)
        self.assertEqual(len(mixed["events"]), 1)
        self.assertFalse(self.ingest()["events"])


if __name__ == "__main__":
    unittest.main()
