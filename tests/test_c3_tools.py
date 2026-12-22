"""从应用入口验证新核心的事件回执、事件块、事件读取和术语表。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from test_core_compat import application
from test_c3_events import STEPS
from test_device_awareness import PERSONAL_TOKEN

from linkeemem.core.entities import FIELDS
from linkeemem.core.search_text import index_terms
from linkeemem.core.store import CORE_VERSION, Store
from linkeemem.http_transport import HttpTransport
from linkeemem.terms import PACKS

PERSON = "tester"
WORD = {"term": "仓库管理系统", "aliases": ["WMS", "仓管平台"], "english": "warehouse-management",
        "kind": "系统", "definition": "管理仓库出入库的系统"}


def sms(n: int, text: str, **data) -> dict:
    return {"type": "sms", "id": f"synthetic-{n}", "timestamp": 1700000000000 + n * 1000,
            "data": {"sender": "shop", "text": text, **data}}


def at(n: int) -> str:
    return datetime.fromtimestamp(1700000000 + n, timezone.utc).isoformat()


def shown(n: int, text: str) -> str:
    """短信入库后带发件人前缀。"""
    return f"shop：{text}"


class _App(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "memory/storage/shared/core.db"
        self.app = self.enterContext(application(self.root, "core"))

    def call(self, tool: str, **args) -> dict:
        return self.app.call_tool(tool, args)

    def ingest(self, *records: dict, **args) -> dict:
        return self.call("records_ingest", records=list(records), **args)

    def add(self, n: int, text: str) -> tuple[str, str]:
        page = self.ingest(sms(n, text))
        return page["ids"][0], page["events"][0]


class EventReceiptTests(_App):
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


class EventBlockTests(_App):
    def setUp(self) -> None:
        super().setUp()
        self.paid, self.shipping = self.add(1, "订单号 JD7701 运单号 YT7701 已支付")
        self.picked, _ = self.add(2, "运单号 YT7701 已揽件")
        self.ticket, self.pickup = self.add(3, "订单号 TK8877 已取票")
        self.plain = self.ingest(sms(4, "没有单号的短信"))["ids"][0]

    def test_identifier_in_query_brings_its_event_with_every_member(self) -> None:
        page = self.call("memory_recall", query="JD7701 送到哪里了", include=["segments", "events"])
        event, = page["events"]
        self.assertEqual(event, {
            "id": self.shipping,
            "keys": [{"kind": "order_id", "value": "JD7701"}, {"kind": "tracking_id", "value": "YT7701"}],
            "start": at(1), "end": at(2), "memberCount": 2, "person": event["person"], "layer": "member",
            "project": "", "more": 0,
            "members": [{"id": self.paid, "type": "sms", "at": at(1), "text": shown(1, "订单号 JD7701 运单号 YT7701 已支付")},
                        {"id": self.picked, "type": "sms", "at": at(2), "text": shown(2, "运单号 YT7701 已揽件")}],
        })
        # 事件块不占 results 的名额：只取一条片段时，事件仍列出全部成员。
        narrow = self.call("memory_recall", query="JD7701", include=["segments", "events"], top_k=1)
        self.assertEqual(len(narrow["results"]), 1)
        self.assertEqual([m["id"] for m in narrow["events"][0]["members"]], [self.paid, self.picked])
        found = self.call("records_search", query="JD7701", include=["events"])
        self.assertEqual(([e["id"] for e in found["events"]], len(found["results"])), ([self.shipping], 1))
        # 不要求 events 时不带事件块，返回与之前相同。
        for tool in ("memory_recall", "records_search"):
            self.assertNotIn("events", self.call(tool, query="JD7701"))
        only = self.call("memory_recall", query="揽件", include=["events"])
        self.assertEqual((only["results"], [e["id"] for e in only["events"]]), ([], [self.shipping]))

    def test_block_follows_hit_segments_and_query_order(self) -> None:
        page = self.call("memory_recall", query="取票", include=["segments", "events"])
        self.assertEqual(([row["id"] for row in page["results"]], [e["id"] for e in page["events"]]),
                         ([self.ticket], [self.pickup]))
        # 命中的片段不属于任何事件时没有事件块。
        page = self.call("memory_recall", query="短信", include=["segments", "events"])
        self.assertEqual(([row["id"] for row in page["results"]], page["events"]), ([self.plain], []))
        with Store(self.path).read() as db:
            from linkeemem.core import events

            # 问题里的多个单号按先后排列；命中片段所属的事件排在其后，重复的只列一次。
            self.assertEqual([e["id"] for e in events.block(db, {}, "TK8877 之后是 JD7701", [self.picked])],
                             [self.pickup, self.shipping])
            self.assertEqual([e["id"] for e in events.block(db, {}, "都是关键词", [self.picked, self.ticket, self.paid])],
                             [self.shipping, self.pickup])
            # 过期的片段不再是成员。
            self.assertEqual(events.block(db, {"kinds": ["decision"]}, "JD7701", [self.paid]), [])

    def test_block_is_bounded_and_says_what_it_left_out(self) -> None:
        codes = [f"D10000{n}" for n in range(1, 7)]
        ids = [self.add(10 + n, f"订单号 {code} 已受理")[1] for n, code in enumerate(codes, 1)]
        # 最多五个事件，按问题里单号的先后。
        page = self.call("memory_recall", query=" ".join(reversed(codes)), include=["events"])
        self.assertEqual([e["id"] for e in page["events"]], ids[::-1][:5])
        for n in range(20, 30):
            self.add(n, f"订单号 E200001 步骤{n} " + "记录内容" * 24)
        event, = self.call("memory_recall", query="E200001", include=["events"])["events"]
        self.assertEqual((len(event["members"]), event["memberCount"], event["more"], "truncated" in event),
                         (8, 10, 2, False))
        # 整块不超过 1200 字：放得下的成员整段保留，放不下的截到剩余字数并标记。
        for n in range(40, 49):
            self.add(n, f"订单号 F30000{(n - 40) // 3 + 1} 步骤{n} " + "处理说明" * 36)
        page = self.call("memory_recall", query="F300001 F300002 F300003 F300004", include=["events"])
        self.assertEqual([e["memberCount"] for e in page["events"]], [3, 3, 3])
        self.assertEqual([len(e["members"]) for e in page["events"]], [3, 3, 2])
        self.assertNotIn("truncated", page["events"][0])
        self.assertNotIn("truncated", page["events"][1])
        self.assertIs(page["events"][2]["truncated"], True)
        self.assertEqual(sum(len(m["text"]) for e in page["events"] for m in e["members"]), 1200)
        # 剩余不足 20 字时不再截一段放进来。
        long_id, _ = self.add(60, "订单号 G400001 " + "长" * 1180)
        self.add(61, "订单号 G400001 后续说明" + "短" * 90)
        event, = self.call("memory_recall", query="G400001", include=["events"])["events"]
        self.assertEqual(([m["id"] for m in event["members"]], event["memberCount"], event["truncated"]),
                         ([long_id], 2, True))
        self.assertEqual(len(event["members"][0]["text"]), len(shown(60, "订单号 G400001 ")) + 1180)


class EventReadTests(_App):
    def setUp(self) -> None:
        super().setUp()
        self.paid, self.shipping = self.add(1, "订单号 JD7701 运单号 YT7701 已支付")
        self.picked, _ = self.add(2, "运单号 YT7701 已揽件")
        self.ticket, self.pickup = self.add(3, "订单号 TK8877 已取票")

    def test_reads_by_key_or_id_and_pages_members(self) -> None:
        for args in ({"key": "jd7701"}, {"key": " yt7701 "}, {"id": self.shipping}):
            with self.subTest(args=args):
                page = self.call("event_read", **args)
                self.assertEqual((page["cursor"], [e["id"] for e in page["events"]], page["events"][0]["memberCount"]),
                                 (None, [self.shipping], 2))
        first = self.call("event_read", key="JD7701", limit=1)
        self.assertEqual(([m["id"] for m in first["events"][0]["members"]], first["events"][0]["more"], first["cursor"]),
                         ([self.paid], 1, "1"))
        second = self.call("event_read", key="JD7701", limit=1, cursor=first["cursor"])
        self.assertEqual(([m["id"] for m in second["events"][0]["members"]], second["events"][0]["more"],
                          second["cursor"]), ([self.picked], 0, None))

    def test_reads_by_time_window_and_pages_across_events(self) -> None:
        # 只要有一段落在期间内就列出整件事的全部可见成员。
        page = self.call("event_read", between=[1700000002000, 1700000002000])
        self.assertEqual([(e["id"], [m["id"] for m in e["members"]]) for e in page["events"]],
                         [(self.shipping, [self.paid, self.picked])])
        window = ["2023-11-14T22:13:21+00:00", "2023-11-14T22:13:23+00:00"]
        page = self.call("event_read", between=window, limit=3)
        self.assertEqual(([(e["id"], e["memberCount"]) for e in page["events"]], page["cursor"]),
                         ([(self.shipping, 2), (self.pickup, 1)], None))
        page = self.call("event_read", between=window, limit=2)
        self.assertEqual(([(e["id"], e["memberCount"]) for e in page["events"]], page["cursor"]),
                         ([(self.shipping, 2)], "2"))
        page = self.call("event_read", between=window, limit=2, cursor="2")
        self.assertEqual(([(e["id"], e["memberCount"]) for e in page["events"]], page["cursor"]),
                         ([(self.pickup, 1)], None))

    def test_rejects_unclear_requests_and_corrects_counts(self) -> None:
        for args, message in (({}, "id、key 或 between"), ({"key": "JD7701", "id": self.shipping}, "id、key 或 between"),
                              ({"key": "JD7701", "between": [1, 2]}, "id、key 或 between"),
                              ({"key": "JD7701", "cursor": "后面"}, "游标"),
                              ({"between": [1700000001000]}, "两个时间"),
                              ({"between": [1700000003000, 1700000001000]}, "起始时间要早于")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, message):
                self.call("event_read", **args)
        page = self.call("event_read", key="JD7701", limit=999)
        self.assertEqual((len(page["events"][0]["members"]), page["cursor"]), (2, None))
        self.assertIn("limit=999", page["note"])
        self.assertEqual(len(self.call("event_read", key="JD7701", limit="abc")["events"][0]["members"]), 2)
        requested = self.call("event_read", key="JD7701", card=True)
        self.assertTrue(requested["needsModel"])
        self.assertEqual(requested["events"][0]["evidenceIds"], {"r1": requested["events"][0]["members"][0]["id"],
                                                                "r2": requested["events"][0]["members"][1]["id"]})
        self.assertNotIn("note", self.call("event_read", key="JD7701"))

    def test_unknown_or_fully_archived_events_return_nothing(self) -> None:
        self.assertEqual(self.call("event_read", key="ZZ0000"), {"events": [], "cursor": None})
        self.assertEqual(self.call("event_read", id="evt_missing"), {"events": [], "cursor": None})
        self.call("memory_forget", id=self.paid)
        # 只剩一条运单号的记录时，订单号不再指向这件事。
        self.assertEqual(self.call("event_read", key="JD7701"), {"events": [], "cursor": None})
        event, = self.call("event_read", key="YT7701")["events"]
        self.assertEqual((event["id"], event["memberCount"], [m["id"] for m in event["members"]], event["keys"]),
                         (self.shipping, 1, [self.picked], [{"kind": "tracking_id", "value": "YT7701"}]))
        self.assertEqual(self.call("event_read", id=self.shipping)["events"][0]["id"], self.shipping)
        self.call("memory_forget", id=self.picked)
        self.assertEqual(self.call("event_read", key="YT7701"), {"events": [], "cursor": None})
        self.assertEqual(self.call("memory_recall", query="YT7701", include=["events"])["events"], [])


class OldLibraryEventTests(unittest.TestCase):
    def test_reads_without_events_until_first_write(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "memory/storage/shared/core.db"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            for step in STEPS[3]:
                step(db)
            db.execute("UPDATE schema_meta SET value='3' WHERE key='core_version'")
            db.execute("INSERT INTO sources(id,kind,person) VALUES ('src','sms','alice')")
            db.executemany(
                """INSERT INTO segments(id,source_id,seq,kind,text,external_id,occurred_at,created_at,
                    content_key,terms,meta) VALUES (?, 'src', ?, 'sms', ?, ?, ?, ?, ?, ?, ?)""",
                [("seg_arrived", 1, "运单号 V10001 到达", "到达", "2026-02-03T00:00:00+00:00",
                  "2026-02-03T00:00:00+00:00", "k1", index_terms("运单号 V10001 到达"),
                  '{"anchors":[{"kind":"tracking_id","value":"V10001","quality":0.85}]}'),
                 ("seg_paid", 0, "订单号 D10001 运单号 V10001 已付", "已付", "2026-02-01T00:00:00+00:00",
                  "2026-02-01T00:00:00+00:00", "k0", index_terms("订单号 D10001 运单号 V10001 已付"),
                  '{"anchors":[{"kind":"order_id","value":"D10001","quality":0.85},'
                  '{"kind":"tracking_id","value":"V10001","quality":0.85}]}')])
        self.assertEqual(Store(path).version(), 3)
        with application(root, "core") as app:
            call = lambda tool, **args: app.call_tool(tool, args)
            # v3 及更早的库只读打开：其余内容照常返回，没有事件块，也不触发升级。
            self.assertEqual(call("event_read", key="V10001"), {"events": [], "cursor": None})
            page = call("memory_recall", query="D10001", include=["segments", "events"])
            self.assertEqual(([row["id"] for row in page["results"]], page["events"]), (["seg_paid"], []))
            self.assertEqual(Store(path).version(), 3)
            # 第一次写入时升级，已有片段按时间重放补成事件。
            call("records_ingest", records=[sms(70, "订单号 N500001 新单")])
            self.assertEqual(Store(path).version(), CORE_VERSION)
            event, = call("event_read", key="V10001")["events"]
            self.assertEqual([m["id"] for m in event["members"]], ["seg_paid", "seg_arrived"])


class TermToolTests(unittest.TestCase):
    """核心模式下术语表走管理接口和 term_lookup，行业包由产品层读出交给核心。"""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app = self.enterContext(application(self.root, "core"))
        self.transport = HttpTransport(self.app, PERSONAL_TOKEN, allow_mcp=False)

    def call(self, tool: str, **args) -> dict:
        return self.app.call_tool(tool, args)

    def request(self, path: str = "", data: dict | None = None, status: int = 200) -> dict:
        body = b"" if data is None else json.dumps({"workspace": "other", **data}).encode()
        result = self.transport.handle("GET" if data is None else "POST", "/admin/terms" + path, {
            "Authorization": "Bearer " + PERSONAL_TOKEN, "Content-Length": str(len(body)),
            "Content-Type": "application/json",
        }, body)
        self.assertEqual(result.status, status, result.body)
        return json.loads(result.body)

    def test_admin_routes_require_token_and_core_mode_guards_legacy_routes(self) -> None:
        headers = {"Authorization": "Bearer " + PERSONAL_TOKEN}
        self.assertEqual(self.transport.handle("GET", "/admin/terms", {}, b"").status, 401)
        # 核心模式已适配记忆管理页，旧版经验、事件等管理接口仍不提供。
        self.assertEqual(self.transport.handle("GET", "/admin/memories", headers, b"").status, 200)
        self.assertEqual(self.transport.handle("GET", "/admin/events", headers, b"").status, 400)
        listed = self.request()
        self.assertEqual((listed["workspace"], listed["items"], listed["written"], listed["packs"]),
                         ("shared", [], 0, list(PACKS)))
        self.assertFalse((self.root / "memory/storage/other").exists())

    def test_save_lookup_update_import_delete_and_packs(self) -> None:
        before = self.call("memory_save", content="本周 WMS 改版")["id"]
        first = self.request(data=WORD)["items"][0]
        self.assertEqual((first["term"], first["aliases"], first["kind"], first["english"], first["definition"]),
                         (WORD["term"], WORD["aliases"], WORD["kind"], WORD["english"], WORD["definition"]))
        self.assertEqual(self.call("term_lookup", text="使用 WMS")["terms"][0], {k: WORD[k] for k in FIELDS})
        self.assertEqual(self.call("term_lookup", list=True),
                         {"terms": [{"term": WORD["term"], "aliases": WORD["aliases"]}]})
        self.assertFalse(self.call("term_lookup", text="WMS", profile="other")["terms"])
        after = self.call("memory_save", content="仓库管理系统升级")["id"]
        for query, expected in (("WMS", after), ("仓库管理系统", before)):
            self.assertIn(expected, [m["id"] for m in self.call("memory_recall", query=query)["memories"]])
        self.request(data={**first, "aliases": "仓管、仓储程序"})
        self.assertFalse(self.call("term_lookup", text="WMS")["terms"])
        self.assertEqual(self.call("term_lookup", text="仓储程序")["terms"][0]["term"], WORD["term"])
        self.request("/import", {"rows": [{"术语": "私有项目", "别名": "专用;代号", "项目": "alpha"}]})
        self.assertFalse(self.call("term_lookup", text="代号")["terms"])
        self.assertEqual([row["term"] for row in self.call("term_lookup", list=True, project="alpha")["terms"]],
                         ["私有项目", WORD["term"]])
        self.request("/delete", {"id": first["id"]})
        self.assertFalse(self.call("term_lookup", text="仓储程序")["terms"])
        self.request("/import", {"rows": [{"term": "应撤销"}, {}]}, status=400)
        self.request(data={"term": "非法", "english": "ABC"}, status=400)
        self.assertEqual([row["term"] for row in self.request()["items"]], ["私有项目"])
        for pack in PACKS:
            with self.subTest(pack=pack):
                self.assertGreaterEqual(self.request("/import", {"pack": pack})["written"], 49)
                self.assertEqual(self.request("/import", {"pack": pack})["written"], 0)
        # 片段写入时按当前项目的术语补标准词，并记下提及。
        segment, = self.call("records_ingest", project="alpha", records=[
            {"type": "note", "data": {"text": "代号 今天验收"}, "timestamp": "2026-01-02"}])["ids"]
        found = self.call("records_search", query="私有项目", project="alpha")["results"]
        self.assertEqual([row["id"] for row in found], [segment])
        with Store(self.root / "memory/storage/shared/core.db").read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM mentions WHERE segment_id=?", (segment,)).fetchone()[0], 1)
            self.assertGreater(db.execute("SELECT count(*) FROM entities").fetchone()[0], 100)

    def test_term_lookup_rejects_unclear_requests(self) -> None:
        for args in ({}, {"list": False}, {"list": 1}, {"text": "WMS", "list": True}, {"text": 1}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.call("term_lookup", **args)
        self.request(data=WORD)
        page = self.call("term_lookup", text="WMS " + "说明" * 3000)
        self.assertEqual(page["terms"][0]["term"], WORD["term"])
        self.assertIn("4000", page["note"])


if __name__ == "__main__":
    unittest.main()
