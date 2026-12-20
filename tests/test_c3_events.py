"""C3 事件的归并、重放、归档和升级。全部使用合成记录和临时库，不启动外部服务。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, MemoryDraft
from linkeemem.core.search_text import index_terms
from linkeemem.core.store import (
    CORE_VERSION, Store, _create_v1, _events_v4, _recall_v3, _segments_v2,
)

PERSON = "alice"
STEPS = {1: (_create_v1,), 2: (_create_v1, _segments_v2), 3: (_create_v1, _segments_v2, _recall_v3),
         4: (_create_v1, _segments_v2, _recall_v3, _events_v4)}


def sms(n: int, text: str) -> dict:
    return {"type": "sms", "id": f"synthetic-{n}", "timestamp": 1700000000000 + n * 1000,
            "data": {"sender": "shop", "text": text}}


class EventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "core.db"
        self.core = Core(self.path)
        self.store = Store(self.path)

    def add(self, n: int, text: str, person: str = PERSON, **options) -> dict:
        return self.core.ingest([sms(n, text)], person=person, **options)

    def state(self, path: Path | None = None) -> dict:
        """事件成员的外部编号 → 事件状态。归档后没有成员的事件键是空元组。"""
        with Store(path or self.path).read() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            rows = db.execute("""
                SELECT e.id,e.status,e.member_count,s.external_id FROM events e
                LEFT JOIN event_segments es ON es.event_id=e.id AND es.revoked_at=''
                LEFT JOIN segments s ON s.id=es.segment_id ORDER BY e.id,s.external_id""").fetchall()
            groups: dict[str, list] = {}
            for event, status, count, external in rows:
                group = groups.setdefault(event, [status, count, []])
                if external:
                    group[2].append(external)
            for status, count, members in groups.values():
                self.assertEqual(count, len(members), "member_count 与成员不一致")
                self.assertEqual(status == "active", bool(members), "没有成员的事件应当归档")
            return {tuple(sorted(members)): status for status, _, members in groups.values()}

    def keys(self, path: Path | None = None) -> set[tuple]:
        with Store(path or self.path).read() as db:
            return {tuple(row) for row in db.execute("SELECT person,key_kind,key_value FROM event_keys")}

    def test_shipping_anchor_out_of_order_rebuild_and_archive(self) -> None:
        pages = [self.add(3, "运单号 YT77001 快递抵达", project="x"),
                 self.add(1, "订单号 JD77001 运单号 YT77001 已支付", project="x"),
                 self.add(4, "运单号 YT77001 签收", project="x"),
                 self.add(2, "运单号 YT77001 已揽件", project="x")]
        # 第一条的回执发生在重放之前，它记下的事件编号已被重放换掉；之后的回执指向同一个事件。
        self.assertEqual(len({page["events"][0] for page in pages[1:]}), 1)
        tickets = [self.add(n, f"订单号 TK8877{d} 窗口取票") for n, d in ((8, 0), (9, 1), (10, 2))]
        self.assertEqual(len({page["events"][0] for page in tickets}), 3)
        self.assertEqual(self.add(11, "附近 19223222 独立记录")["events"], [])
        shipping = ("synthetic-1", "synthetic-2", "synthetic-3", "synthetic-4")
        expected = {shipping: "active", ("synthetic-8",): "active", ("synthetic-9",): "active",
                    ("synthetic-10",): "active"}
        self.assertEqual(self.state(), expected)
        self.assertEqual(self.keys(), {(PERSON, "order_id", "JD77001"), (PERSON, "tracking_id", "YT77001"),
                                      *((PERSON, "order_id", f"TK8877{d}") for d in (0, 1, 2))})
        with self.store.read() as db:
            event, = db.execute("SELECT id,start_at,end_at FROM events WHERE member_count=4").fetchall()
            times = [row[0] for row in db.execute(
                "SELECT s.occurred_at FROM event_segments es JOIN segments s ON s.id=es.segment_id "
                "WHERE es.event_id=? ORDER BY s.occurred_at,s.id", (event[0],))]
        self.assertEqual((event[1], event[2]), (times[0], times[-1]))
        self.assertEqual(self.core.rebuild_events(), {"events": 4, "members": 7})
        self.assertEqual(self.state(), expected)
        with self.store.read() as db:
            self.assertEqual(db.execute("SELECT id FROM events WHERE member_count=4").fetchone()[0], event[0])
        # 归档一个成员后事件仍在，重放不会把已归档的片段算回来。
        self.core.archive_segment(pages[3]["ids"][0])
        self.assertEqual(self.core.rebuild_events(), {"events": 4, "members": 6})
        self.assertEqual(self.state(), {("synthetic-1", "synthetic-3", "synthetic-4"): "active",
                                        ("synthetic-8",): "active", ("synthetic-9",): "active",
                                        ("synthetic-10",): "active"})
        for page in pages[:3]:
            self.core.archive_segment(page["ids"][0])
        after = self.state()
        self.assertEqual(after[()], "archived")
        self.assertEqual({name: status for name, status in after.items() if name}, {
            ("synthetic-8",): "active", ("synthetic-9",): "active", ("synthetic-10",): "active"})
        self.assertNotIn((PERSON, "order_id", "JD77001"), self.keys())
        self.assertNotIn((PERSON, "tracking_id", "YT77001"), self.keys())
        self.assertIn((PERSON, "order_id", "TK88770"), self.keys())
        # 原来的事件已经没有任何成员支持它的单号，同一个单号再来一条会另起一个事件。
        self.assertEqual(len(self.add(20, "订单号 JD77001 再次下单", project="x")["events"]), 1)
        self.assertIn(("synthetic-20",), self.state())

    def test_bridge_attaches_to_earliest_and_replay_keeps_partition(self) -> None:
        a = self.add(1, "订单号 A12345 首条")
        b = self.add(2, "交易号 B12345 首条")
        bridge = self.add(3, "订单号 A12345 交易号 B12345 已处理")
        self.assertEqual(bridge["events"], a["events"])
        self.assertNotEqual(bridge["events"], b["events"])
        self.assertIn("1 条记录同时带着多个事件的单号", bridge["note"])
        two = {("synthetic-1", "synthetic-3"): "active", ("synthetic-2",): "active"}
        self.assertEqual(self.state(), two)
        self.assertEqual(self.core.rebuild_events(), {"events": 2, "members": 3})
        self.assertEqual(self.state(), two)
        # 两个单号各自的记录先到，再补一条发生时间更早的记录，结果要和按时间重建相同。
        self.add(0, "订单号 A12345 交易号 B12345 提前付款")
        one = {("synthetic-0", "synthetic-1", "synthetic-2", "synthetic-3"): "active"}
        self.assertEqual(self.state(), one)
        self.core.rebuild_events()
        self.assertEqual(self.state(), one)
        later = self.add(4, "交易号 B12345 退款到账")
        self.assertEqual(later["events"], self.add(5, "订单号 A12345 完成")["events"])
        self.assertNotIn("同时带着", later["note"])

    def test_bridge_keeps_both_events_reachable_by_either_key(self) -> None:
        order = self.add(1, "订单号 K11111 已下单")
        payment = self.add(2, "交易号 T22222 已收款")
        bridge = self.add(3, "订单号 K11111 交易号 T22222 合并支付")
        self.assertEqual(bridge["events"], order["events"])
        # 两件事不合并。合并那条记录挂在先发生的事上，之后用对方的事的单号也能查到它；
        # 一个单号连着两件事时先发生的排前面。
        page = self.core.event_read({}, key="K11111")
        self.assertEqual([(e["memberCount"], [k["value"] for k in e["keys"]]) for e in page["events"]],
                         [(2, ["K11111", "T22222"])])
        for page in (self.core.event_read({}, key="T22222"), None):
            events = page["events"] if page else self.core.recall("T22222", {"include": ["events"]})["events"]
            self.assertEqual([(e["memberCount"], [k["value"] for k in e["keys"]]) for e in events],
                             [(2, ["K11111", "T22222"]), (1, ["T22222"])])
        # 单号原属的那件事归档后，单号改挂到仍带着它的另一件事上；重建结果相同。
        self.core.archive_segment(payment["ids"][0])
        page = self.core.event_read({}, key="T22222")
        self.assertEqual([(e["id"], e["memberCount"]) for e in page["events"]], [(order["events"][0], 2)])
        self.assertEqual(self.keys(), {(PERSON, "order_id", "K11111"), (PERSON, "transaction_id", "T22222")})
        self.core.rebuild_events()
        self.assertEqual(self.core.event_read({}, key="T22222")["events"][0]["memberCount"], 2)
        # 都归档后单号随之删除。
        self.core.archive_segment(bridge["ids"][0])
        self.core.archive_segment(order["ids"][0])
        self.assertEqual(self.keys(), set())
        self.assertEqual(self.core.event_read({}, key="K11111"), {"events": [], "cursor": None})

    def test_people_projects_and_unlabelled_numbers_stay_apart(self) -> None:
        mine = self.add(1, "订单号 M12345 本人的", project="secret")
        other = self.add(2, "订单号 M12345 别人的", person="bob")
        self.assertNotEqual(mine["events"], other["events"])
        # 同一个人在不同项目里的记录按单号归到一起。
        self.assertEqual(self.add(3, "订单号 M12345 另一个项目", project="shown")["events"], mine["events"])
        self.assertEqual(self.state(), {("synthetic-1", "synthetic-3"): "active", ("synthetic-2",): "active"})
        # 一条记录里同一类单号有两个取值时无法判断归属，不归并。
        self.assertEqual(self.add(4, "订单号 M12345 和订单号 M99999 合单")["events"], [])
        # 没有标签的号码不算单号。
        self.assertEqual(self.add(5, "单号 12345678 已处理")["events"], [])
        self.assertEqual(len(self.state()), 2)

    def test_concurrent_ingest_of_one_order_leaves_a_single_event(self) -> None:
        def write(n: int) -> dict:
            return Core(self.path).ingest([sms(n, f"订单号 P77777 第 {n} 条")], person=PERSON)

        with ThreadPoolExecutor(max_workers=8) as pool:
            pages = list(pool.map(write, range(16)))
        self.assertEqual(len({page["events"][0] for page in pages}), 1)
        self.assertEqual(self.state(), {tuple(sorted(f"synthetic-{n}" for n in range(16))): "active"})
        self.assertEqual(self.core.rebuild_events(), {"events": 1, "members": 16})

    def test_archiving_one_member_keeps_supported_keys_only(self) -> None:
        both = self.add(1, "订单号 K55555 运单号 H33333 已发货")
        self.add(2, "订单号 K55555 已签收")
        self.assertIn((PERSON, "tracking_id", "H33333"), self.keys())
        self.core.archive_segment(both["ids"][0])
        self.assertEqual(self.state(), {("synthetic-2",): "active"})
        self.assertNotIn((PERSON, "tracking_id", "H33333"), self.keys())
        self.assertIn((PERSON, "order_id", "K55555"), self.keys())
        with self.store.read() as db:
            self.assertEqual(db.execute(
                "SELECT reason FROM event_segments WHERE segment_id=?", (both["ids"][0],)).fetchone()[0],
                "segment archived")

    def old_library(self, version: int) -> Path:
        """在磁盘上按旧版表结构建库，放入两条带单号的片段，顺序故意打乱。"""
        path = self.root / f"v{version}.db"
        with closing(sqlite3.connect(path)) as db, db:
            for step in STEPS[version]:
                step(db)
            db.execute("UPDATE schema_meta SET value=? WHERE key='core_version'", (str(version),))
            db.execute("INSERT INTO memories(id,text,terms) VALUES ('old','原有决定',?)", (index_terms("原有决定"),))
            if version >= 2:
                db.execute("INSERT INTO sources(id,kind,person) VALUES ('src','sms','alice')")
                db.executemany(
                    """INSERT INTO segments(id,source_id,seq,kind,text,external_id,occurred_at,created_at,
                        content_key,terms,meta) VALUES (?, 'src', ?, 'sms', ?, ?, ?, ?, ?, ?, ?)""",
                    [("seg_arrived", 1, "运单号 V10001 到达", "到达", "2026-02-03T00:00:00+00:00",
                      "2026-02-03T00:00:00+00:00", "k1", "",
                      '{"anchors":[{"kind":"tracking_id","value":"V10001","quality":0.85}]}'),
                     ("seg_paid", 0, "订单号 D10001 运单号 V10001 已付", "已付", "2026-02-01T00:00:00+00:00",
                      "2026-02-01T00:00:00+00:00", "k0", "",
                      '{"anchors":[{"kind":"order_id","value":"D10001","quality":0.85},'
                      '{"kind":"tracking_id","value":"V10001","quality":0.85}]}')])
        return path

    def test_old_library_upgrades_on_first_write_and_backfills_like_replay(self) -> None:
        for version in (1, 2, 3):
            with self.subTest(version=version):
                path = self.old_library(version)
                backups = self.root / "backup"
                self.assertEqual(Store(path).version(), version)
                self.assertEqual(Core(path).recall("原有")["memories"][0]["id"], "old")
                # 只读访问不升级，也不为这个库备份。
                self.assertEqual(Store(path).version(), version)
                self.assertFalse(list(backups.glob(f"*-core-v{version}/{self.root.name}/{path.name}")))
                core = Core(path)
                page = core.ingest([{"type": "sms", "id": "派送中", "timestamp": "2026-02-02T00:00:00Z",
                                     "data": {"sender": "shop", "text": "运单号 V10001 派送"}}], person=PERSON)
                self.assertEqual(Store(path).version(), CORE_VERSION)
                backup, = (self.root / "backup").glob(f"*-core-v{version}/{self.root.name}/{path.name}")
                self.assertEqual(Store(backup).version(), version)
                self.assertEqual(len(page["events"]), 1)
                if version == 1:
                    # v1 没有片段表，升级后只有这一次写入的片段。
                    self.assertEqual(self.state(path), {("派送中",): "active"})
                else:
                    # 升级时按时间重放已有片段，新片段发生在这两条之间，归并结果与重建相同。
                    self.assertEqual(self.state(path), {("到达", "已付", "派送中"): "active"})
                    self.assertEqual(core.rebuild_events(), {"events": 1, "members": 3})
                    self.assertEqual(self.state(path), {("到达", "已付", "派送中"): "active"})
                self.assertEqual(core.get("old").text, "原有决定")

    def test_failed_upgrade_leaves_old_library_untouched(self) -> None:
        from linkeemem.core import store

        path = self.old_library(3)
        migrate = store._events_v4

        def fail(db: sqlite3.Connection) -> None:
            migrate(db)
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1)
            raise sqlite3.OperationalError("模拟重放失败")

        with patch.object(store, "_events_v4", fail), self.assertRaisesRegex(sqlite3.OperationalError, "模拟"):
            Core(path).remember(MemoryDraft("不能留下"))
        self.assertEqual(Store(path).version(), 3)
        with Store(path).read() as db:
            self.assertFalse(db.execute("SELECT name FROM sqlite_schema WHERE name='events'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM memories WHERE text='不能留下'").fetchone())
        Core(path).remember(MemoryDraft("允许重试"))
        self.assertEqual(Store(path).version(), CORE_VERSION)
        self.assertEqual(self.state(path), {("到达", "已付"): "active"})
        # 失败的那次和成功的重试各在升级前留了一份备份，成功之后的写入不再备份。
        self.assertEqual(len(list((self.root / "backup").glob(f"*-core-v3/*/{path.name}"))), 2)
        Core(path).remember(MemoryDraft("升级之后的写入"))
        self.assertEqual(len(list((self.root / "backup").glob(f"*/*/{path.name}"))), 2)


if __name__ == "__main__":
    unittest.main()
