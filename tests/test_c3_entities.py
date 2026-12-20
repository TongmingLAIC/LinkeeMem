"""C3 术语表进实体：存储、增删改、重算索引、召回别名和旧库升级。全部使用合成内容和临时库。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from test_c3_events import STEPS
from linkeemem.core import Core, MemoryDraft
from linkeemem.core.entities import FIELDS
from linkeemem.core.search_text import index_terms
from linkeemem.core.store import CORE_VERSION, Store

PERSON = "alice"
WORD = {"term": "仓库管理系统", "aliases": ["WMS", "仓管平台"], "english": "warehouse-management",
        "kind": "系统", "definition": "管理仓库出入库的系统"}


def sms(n: int, text: str) -> dict:
    return {"type": "sms", "id": f"synthetic-{n}", "timestamp": 1700000000000 + n * 1000,
            "data": {"sender": "shop", "text": text}}


class EntityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "core.db"
        self.core = Core(self.path)
        self.store = Store(self.path)

    def add(self, n: int, text: str, **options) -> str:
        return self.core.ingest([sms(n, text)], person=PERSON, **options)["ids"][0]

    def rows(self, sql: str, *args) -> list:
        with self.store.read() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            return [tuple(row) for row in db.execute(sql, args)]

    def test_saved_term_reaches_existing_and_new_content_in_both_directions(self) -> None:
        before = self.core.remember(MemoryDraft("本周 WMS 改版", person=PERSON))[0]
        old = self.add(1, "WMS 明日停机")
        self.assertEqual((self.core.vocabulary(), self.core.lookup_terms("使用 WMS")), ([], []))
        self.assertEqual(self.rows("SELECT count(*) FROM mentions"), [(0,)])
        page = self.core.manage_terms("save", WORD)
        self.assertEqual((page["written"], page["segments"], page["memories"]), (1, 1, 1))
        item = page["items"][0]
        self.assertEqual((item["term"], item["aliases"], item["kind"], item["english"], item["definition"],
                          item["project"], item["pack"]), (WORD["term"], WORD["aliases"], WORD["kind"],
                                                           WORD["english"], WORD["definition"], "", ""))
        # 已有片段的检索词、术语锚点和提及补上了；原文和写入时的锚点快照不变。
        self.assertEqual(self.rows("SELECT value FROM segment_anchors WHERE segment_id=? AND kind='term'", old),
                         [("仓库管理系统",)])
        self.assertEqual(self.rows("SELECT entity_id FROM mentions WHERE segment_id=?", old), [(item["id"],)])
        self.assertIn("仓库管理系统", self.rows("SELECT terms FROM segments WHERE id=?", old)[0][0])
        self.assertNotIn("仓库管理系统", self.rows("SELECT meta FROM segments WHERE id=?", old)[0][0])
        # 新写入的内容同样带上标准词、锚点和提及。
        new = self.add(2, "仓管平台 已经恢复")
        after = self.core.remember(MemoryDraft("仓库管理系统升级", person=PERSON))[0]
        self.assertIn('"kind":"term","value":"仓库管理系统"', self.rows("SELECT meta FROM segments WHERE id=?", new)[0][0])
        self.assertEqual(self.rows("SELECT entity_id FROM mentions WHERE segment_id=?", new), [(item["id"],)])
        # 术语保存前写入的记忆补上了标准词，正文本身没有这个词。
        self.assertIn("仓库管理系统", self.rows("SELECT terms FROM memories WHERE id=?", before)[0][0])

        def ids(query: str) -> tuple[list, list]:
            page = self.core.recall(query)
            return [m["id"] for m in page["memories"]], [s["id"] for s in page["segments"]]

        # 别名查标准词、标准词查别名都找得到旧内容和新内容。
        self.assertEqual(ids("WMS")[0], [before, after])
        self.assertCountEqual(ids("WMS")[1], [old, new])
        self.assertEqual([set(found) for found in ids("仓管平台")], [{before, after}, {old, new}])
        self.assertIn(before, ids("仓库管理系统")[0])
        self.assertIn(old, ids("仓库管理系统")[1])
        page = self.core.recall("WMS")
        self.assertTrue({s["matchSource"] for s in page["segments"]} & {"anchor", "anchor+keyword"})
        self.assertEqual(self.core.lookup_terms("使用 WMS"), [{k: WORD[k] for k in FIELDS}])

    def test_project_terms_only_apply_within_their_project(self) -> None:
        self.core.manage_terms("save", WORD)
        self.core.manage_terms("save", {"term": "望舒", "aliases": ["WS"], "project": "alpha", "kind": ""})
        self.assertEqual([row["term"] for row in self.core.vocabulary()], ["仓库管理系统"])
        self.assertEqual([row["term"] for row in self.core.vocabulary("alpha")], ["望舒", "仓库管理系统"])
        self.assertEqual(self.core.lookup_terms("WS"), [])
        self.assertEqual(self.core.lookup_terms("WS", "alpha")[0]["term"], "望舒")
        self.assertEqual([row["term"] for row in self.core.terms()], ["望舒", "仓库管理系统"])
        inside = self.add(1, "WS 开始巡检", project="alpha")
        outside = self.add(2, "WS 开始巡检", project="beta")
        self.assertEqual(self.rows("SELECT value FROM segment_anchors WHERE segment_id=? AND kind='term'", inside),
                         [("望舒",)])
        self.assertEqual(self.rows("SELECT value FROM segment_anchors WHERE segment_id=? AND kind='term'", outside), [])
        for project, segment_id in (("alpha", inside), ("beta", outside)):
            page = self.core.recall("WS", {"projects": [project], "project": project})
            self.assertEqual([s["id"] for s in page["segments"]], [segment_id])
        # 同名时项目术语优先，通用术语在项目里照常可用。
        self.core.manage_terms("save", {"term": "望舒", "aliases": ["青峦"], "kind": "通用"})
        self.assertEqual(self.core.lookup_terms("望舒", "alpha")[0]["kind"], "")
        self.assertEqual(self.core.lookup_terms("青峦", "alpha")[0]["kind"], "通用")
        self.assertEqual(self.core.lookup_terms("望舒")[0]["kind"], "通用")
        self.assertEqual(self.core.lookup_terms("WMS", "alpha")[0]["term"], "仓库管理系统")

    def test_save_import_and_delete_rules(self) -> None:
        item = self.core.manage_terms("save", WORD)["items"][0]
        # 重复保存同名术语是更新，不新增。
        page = self.core.manage_terms("save", {**WORD, "aliases": "仓管、仓储程序", "kind": "平台"})
        self.assertEqual((page["written"], len(page["items"])), (1, 1))
        self.assertEqual((page["items"][0]["id"], page["items"][0]["aliases"], page["items"][0]["kind"]),
                         (item["id"], ["仓管", "仓储程序"], "平台"))
        # 带编号时按编号更新；改名撞上同项目的术语会拒绝。
        page = self.core.manage_terms("save", {"term": "波分复用器", "aliases": ["BWM"]})
        other = next(row for row in page["items"] if row["term"] == "波分复用器")
        page = self.core.manage_terms("save", {**other, "term": "光分路器", "english": "split-er"})
        self.assertEqual(page["written"], 1)
        renamed = next(row for row in page["items"] if row["id"] == other["id"])
        self.assertEqual((renamed["term"], renamed["english"], renamed["aliases"]), ("光分路器", "split-er", ["BWM"]))
        self.assertEqual(sorted(row["term"] for row in page["items"]), ["仓库管理系统", "光分路器"])
        with self.assertRaisesRegex(ValueError, "同名术语"):
            self.core.manage_terms("save", {**other, "term": WORD["term"]})
        with self.assertRaisesRegex(ValueError, "术语不存在"):
            self.core.manage_terms("save", {**WORD, "id": "ent_missing"})
        with self.assertRaisesRegex(ValueError, "术语不存在"):
            self.core.manage_terms("delete", {"id": "ent_missing"})
        for bad, message in (({"term": ""}, "单行术语"), ({"term": "甲" * 121}, "单行术语"),
                             ({"term": "甲\n乙"}, "单行术语"), ({"term": "甲", "english": "ABC"}, "小写英文"),
                             ({"term": "甲", "aliases": ["乙" * 121]}, "别名"),
                             ({"term": "甲", "aliases": [1]}, "别名"), ("甲", "对象")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                self.core.manage_terms("save", bad)
        self.assertEqual(len(self.core.terms()), 2)
        # 导入接受表格的列名，任一行不合法时整批不写入。
        page = self.core.manage_terms("import", {"entries": [
            {"术语": "私有项目", "别名": "专用;代号", "类型": "项目", "项目": "alpha"}, {"term": "青松", "别名": "QS"}]})
        self.assertEqual((page["written"], len(page["items"])), (2, 4))
        with self.assertRaisesRegex(ValueError, "请提供 1 到 120 字"):
            self.core.manage_terms("import", {"entries": [({"term": "应撤销"}, ""), ({}, "")]})
        self.assertFalse(self.core.lookup_terms("应撤销"))
        for action, payload in (("import", {"entries": []}), ("import", {"entries": "x"}), ("merge", {})):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.core.manage_terms(action, payload)
        # 行业包里的同一条不覆盖手工内容；手工导入的同名条目覆盖行业包并清掉来源。
        pack = lambda term, aliases: {"entries": [({"term": term, "aliases": aliases}, "应急")]}
        self.assertEqual(self.core.manage_terms("import", pack("青松", ["QS"]))["written"], 0)
        self.assertEqual(self.core.manage_terms("import", pack("应答", ["HD"]))["written"], 1)
        self.assertEqual(self.core.manage_terms("import", {"entries": [({"term": "应答", "aliases": ["回应"]}, "")]})["written"], 1)
        self.assertEqual([(row["term"], row["aliases"], row["pack"]) for row in self.core.terms() if row["term"] in {"青松", "应答"}],
                         [("应答", ["回应"], ""), ("青松", ["QS"], "")])
        # 删除后，只靠别名建立的联系随之消失。
        self.assertEqual(self.core.manage_terms("delete", {"id": item["id"]})["written"], 1)
        self.assertEqual(self.rows("SELECT count(*) FROM mentions"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM segment_anchors WHERE kind='term'"), [(0,)])

    def test_deleting_a_term_removes_its_alias_links(self) -> None:
        item = self.core.manage_terms("save", WORD)["items"][0]
        memory = self.core.remember(MemoryDraft("仓管平台升级完成", person=PERSON))[0]
        segment = self.add(1, "仓管平台升级完成")
        self.assertIn(memory, [m["id"] for m in self.core.recall("WMS")["memories"]])
        self.assertIn(segment, [s["id"] for s in self.core.recall("WMS")["segments"]])
        self.core.manage_terms("delete", {"id": item["id"]})
        self.assertNotIn(memory, [m["id"] for m in self.core.recall("WMS")["memories"]])
        self.assertNotIn(segment, [s["id"] for s in self.core.recall("WMS")["segments"]])
        # 再存一次，已有的内容重新接上。
        self.core.manage_terms("save", WORD)
        self.assertIn(memory, [m["id"] for m in self.core.recall("WMS")["memories"]])
        self.assertEqual(self.rows("SELECT count(*) FROM mentions"), [(1,)])

    def test_unchanged_content_is_not_rewritten(self) -> None:
        self.add(1, "WMS 明日停机")
        self.add(2, "没有别名的内容")
        self.core.remember(MemoryDraft("与术语无关", person=PERSON))
        page = self.core.manage_terms("save", WORD)
        self.assertEqual((page["segments"], page["memories"]), (1, 0))
        with self.store.read() as db:
            before = {row[0]: (row[1], row[2]) for row in db.execute("SELECT id, terms, meta FROM segments")}
        page = self.core.manage_terms("save", {**WORD, "definition": "改了释义"})
        self.assertEqual((page["segments"], page["memories"]), (0, 0))
        with self.store.read() as db:
            after = {row[0]: (row[1], row[2]) for row in db.execute("SELECT id, terms, meta FROM segments")}
        self.assertEqual(before, after)

    def test_v4_library_reads_without_terms_and_upgrades_on_first_save(self) -> None:
        path = self.root / "v4.db"
        with closing(sqlite3.connect(path)) as db, db:
            for step in STEPS[4]:
                step(db)
            db.execute("UPDATE schema_meta SET value='4' WHERE key='core_version'")
            db.execute("INSERT INTO sources(id,kind,person) VALUES ('src','sms','alice')")
            db.execute(
                """INSERT INTO segments(id,source_id,seq,kind,text,external_id,occurred_at,created_at,
                    content_key,terms,meta) VALUES ('seg_old','src',0,'sms','shop：WMS 明日停机','停机',
                    '2026-02-01T00:00:00+00:00','2026-02-01T00:00:00+00:00','k0',?,?)""",
                (index_terms("shop：WMS 明日停机"), '{"anchors":[]}'))
            db.execute("INSERT INTO memories(id,text,terms,person) VALUES ('mem','本周 WMS 改版',?,'alice')",
                       (index_terms("本周 WMS 改版"),))
        core = Core(path)
        self.assertEqual(Store(path).version(), 4)
        self.assertEqual((core.terms(), core.vocabulary(), core.lookup_terms("WMS")), ([], [], []))
        self.assertEqual([m["id"] for m in core.recall("WMS")["memories"]], ["mem"])
        self.assertEqual(Store(path).version(), 4)
        # 内容不合法时在开写事务前拒绝，不升级也不备份。
        with self.assertRaisesRegex(ValueError, "小写英文"):
            core.manage_terms("save", {"term": "无效", "english": "ABC"})
        self.assertEqual((Store(path).version(), list((self.root / "backup").glob("*"))), (4, []))
        page = core.manage_terms("save", WORD)
        self.assertEqual(Store(path).version(), CORE_VERSION)
        self.assertEqual((page["written"], page["segments"], page["memories"]), (1, 1, 1))
        backup, = (self.root / "backup").glob("*-core-v4/*/v4.db")
        self.assertEqual(Store(backup).version(), 4)
        # 升级前的内容按新术语重算，别名的两个方向都能查到。
        self.assertIn("seg_old", [s["id"] for s in core.recall("仓管平台")["segments"]])
        self.assertIn("mem", [m["id"] for m in core.recall("仓库管理系统")["memories"]])
        with Store(path).read() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT segment_id FROM mentions")], ["seg_old"])


if __name__ == "__main__":
    unittest.main()
