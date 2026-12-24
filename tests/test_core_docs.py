"""核心资料接入：文档切块检索、表格导入查询、图谱三元组。所有库都在临时目录中。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.core import Core, docs


class CoreDocsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "虚构团队" / "core.db"
        self.core = Core(self.path)

    def sql(self, query: str, args=()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, args).fetchall()
            db.commit()
            return rows

    def test_kb_add_search_list_count_delete(self) -> None:
        text = "报销需要在每月五号前提交。" * 3 + "\n\n" + "差旅住宿标准为每晚四百元。" * 40
        added = docs.add_text(self.core, text, "报销制度.md", person="乙", layer="team", project="望舒")
        self.assertEqual(added["source"], "报销制度.md")
        self.assertGreater(added["chunks_added"], 1)
        self.assertTrue(added["persisted"])
        self.assertEqual(docs.count_documents(self.core, {"include_team": True, "projects": ["望舒"]})["chunks"],
                         added["chunks_added"])
        listed = docs.list_documents(self.core, {"include_team": True, "projects": ["望舒"]})
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["chunks"], added["chunks_added"])
        self.assertEqual(listed["items"][0]["source"], "报销制度.md")
        self.assertEqual(listed["items"][0]["chunks"], added["chunks_added"])
        found = docs.search(self.core, "差旅住宿标准", {"include_team": True, "projects": ["望舒"]}, top_k=3)
        self.assertGreaterEqual(found["count"], 1)
        self.assertEqual(found["results"][0]["source"], "报销制度.md")
        self.assertIn("住宿", found["results"][0]["text"])
        deleted = docs.delete_document(self.core, "报销制度.md", {"include_team": True, "projects": ["望舒"]})
        self.assertEqual(deleted["deleted"], added["chunks_added"])
        self.assertEqual(docs.count_documents(self.core, {"include_team": True, "projects": ["望舒"]})["chunks"], 0)
        with self.assertRaises(ValueError):
            docs.add_text(self.core, "  ", person="乙")
        with self.assertRaises(ValueError):
            docs.add_text(self.core, "内容", "../逃逸.md", person="乙")
        self.assertEqual(docs.add_text(self.core, "内容", "", person="乙")["source"].endswith(".md"), True)

    def test_kb_add_text_same_content_is_not_duplicated(self) -> None:
        first = docs.add_text(self.core, "报销需要在每月五号前提交。", "报销制度.md", person="乙")
        again = docs.add_text(self.core, "报销需要在每月五号前提交。", "报销制度.md", person="乙")
        self.assertEqual((again["chunks_added"], again["ids"]), (0, first["ids"]))
        self.assertIn("没有重复写入", again["note"])
        self.assertEqual(docs.count_documents(self.core, {"include_team": True})["chunks"], 1)
        # 内容变了就是替换：旧片段归档，新片段写入。
        changed = docs.add_text(self.core, "报销需要在每月三号前提交。", "报销制度.md", person="乙")
        self.assertEqual(changed["chunks_added"], 1)
        self.assertIn("沿用未变的 0 块，归档 1 块，新写入 1 块", changed["note"])
        old = self.sql("SELECT status, archived_by FROM segments WHERE id=?", (first["ids"][0],))[0]
        self.assertEqual((old["status"], old["archived_by"]), ("archived", "source_withdrawn"))
        self.assertEqual(docs.count_documents(self.core, {"include_team": True})["chunks"], 1)
        # 换了项目就是另一份文档。
        other = docs.add_text(self.core, "报销需要在每月三号前提交。", "报销制度.md", person="乙", project="望舒")
        self.assertEqual((other["chunks_added"], other["note"]), (1, ""))
        # 内容里有会被脱敏的信息时，比对的是脱敏后的文本，同样不重复。
        text = "接口密钥是 sk-abcdefghijklmnopqrstuvwxyz0123456789，请妥善保管。"
        keyed = docs.add_text(self.core, text, "接口说明.md", person="乙")
        self.assertEqual(keyed["chunks_added"], 1)
        self.assertIn("<密钥>", self.sql("SELECT text FROM segments WHERE kind='doc' AND id=?", (keyed["ids"][0],))[0]["text"])
        self.assertEqual(docs.add_text(self.core, text, "接口说明.md", person="乙")["chunks_added"], 0)

    def test_reimport_keeps_unchanged_chunks_and_settles_only_what_lost_evidence(self) -> None:
        from linkeemem.core.model import MemoryDraft

        def paragraph(label: str, rule: str) -> str:
            return label + rule * 50

        def handbook(second: str) -> str:
            return "\n\n".join([paragraph("甲条款。", "住宿四百元。"), paragraph("乙条款。", second),
                                paragraph("丙条款。", "请假提前一天。")])

        scope = {"person": "乙", "layer": "team", "project": "望舒"}
        first = docs.add_text(self.core, handbook("报销五号前提交。"), "制度汇编.md", **scope)
        self.assertEqual(first["chunks_added"], 3)
        stays, gone = first["ids"][0], first["ids"][1]
        # 证据要挂在同人、同层、同项目的片段上。
        lost, _ = self.core.remember(
            MemoryDraft("报销每月五号前提交", person="乙", layer="team", project="望舒", evidence=(gone,)))
        kept_memory, _ = self.core.remember(
            MemoryDraft("住宿标准每晚四百元", person="乙", layer="team", project="望舒", evidence=(stays,)))
        # 只有中间一块变了。
        result = docs.add_text(self.core, handbook("报销三号前提交。"), "制度汇编.md", **scope)
        self.assertEqual(result["chunks_added"], 1)
        self.assertIn("沿用未变的 2 块，归档 1 块，新写入 1 块", result["note"])
        self.assertIn("转待复核 1 条", result["note"])
        row = self.sql("SELECT status, archived_by FROM segments WHERE id=?", (gone,))[0]
        self.assertEqual((row["status"], row["archived_by"]), ("archived", "source_withdrawn"))
        self.assertEqual(self.sql("SELECT status FROM segments WHERE id=?", (stays,))[0]["status"], "active")
        filters = {"include_team": True, "projects": ["望舒"]}
        self.assertEqual(docs.count_documents(self.core, filters)["chunks"], 3)
        texts = [hit["text"] for hit in docs.search(self.core, "报销", filters, top_k=10)["results"]]
        self.assertFalse(any("五号" in hit for hit in texts))
        self.assertTrue(any("三号" in hit for hit in texts))
        # 证据在没变的块上的记忆不受牵连；证据全部撤回的直接写的记忆转待复核。
        self.assertEqual(self.core.evidence(kept_memory), [stays])
        self.assertFalse(self.core.get(kept_memory).metadata.get("no_evidence"))
        self.assertTrue(self.core.get(lost).metadata.get("no_evidence"))
        self.assertTrue(any(p["targets"] == [lost] for p in self.core.tidy_list(kind="review")["items"]))
        # 新内容原样再导入不重复；删掉一段再导入只归档、不新增。
        again = docs.add_text(self.core, handbook("报销三号前提交。"), "制度汇编.md", **scope)
        self.assertEqual((again["chunks_added"], again["note"]), (0, "内容与已导入的相同，没有重复写入"))
        shorter = "\n\n".join([paragraph("甲条款。", "住宿四百元。"), paragraph("丙条款。", "请假提前一天。")])
        removed = docs.add_text(self.core, shorter, "制度汇编.md", **scope)
        self.assertEqual((removed["chunks_added"], len(removed["ids"])), (0, 2))
        self.assertIn("沿用未变的 2 块，归档 1 块，新写入 0 块", removed["note"])
        self.assertEqual(docs.count_documents(self.core, filters)["chunks"], 2)

    def test_reimport_archives_model_memory_whose_evidence_is_gone(self) -> None:
        from linkeemem.core.model import MemoryDraft

        first = docs.add_text(self.core, "报销需要在每月五号前提交。", "报销制度.md", person="乙")
        mid, _ = self.core.remember(
            MemoryDraft("报销每月五号前提交", person="乙", layer="team", evidence=tuple(first["ids"])))
        self.sql("UPDATE memories SET origin='model', source_tier='model' WHERE id=?", (mid,))
        changed = docs.add_text(self.core, "报销需要在每月三号前提交。", "报销制度.md", person="乙")
        self.assertIn("归档 1 条", changed["note"])
        self.assertEqual(self.core.get(mid).status, "archived")
        self.assertEqual(self.core.get(mid).metadata.get("archivedBy"), "source_withdrawn")

    def test_reimport_archives_duplicates_left_by_earlier_imports(self) -> None:
        # 修复之前原样再导入会留下重复片段；现在重新导入一次就把多余的归档。
        for stamp in ("2026-12-20T08:00:00+00:00", "2026-12-21T08:00:00+00:00"):
            self.core.ingest([{"type": "doc", "timestamp": stamp,
                               "data": {"title": "报销制度.md", "source": "报销制度.md", "ordinal": 0,
                                        "text": "报销需要在每月五号前提交。"}}],
                             person="乙", layer="team", retention={})
        filters = {"include_team": True}
        self.assertEqual(docs.count_documents(self.core, filters)["chunks"], 2)
        result = docs.add_text(self.core, "报销需要在每月五号前提交。", "报销制度.md", person="乙")
        self.assertEqual((result["chunks_added"], len(result["ids"])), (0, 1))
        self.assertIn("沿用未变的 1 块，归档 1 块，新写入 0 块", result["note"])
        self.assertEqual(docs.count_documents(self.core, filters)["chunks"], 1)

    def test_kb_add_file(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in tmp.iterdir()] and tmp.rmdir())
        path = tmp / "流程.txt"
        path.write_text("请假需提前一天申请。", encoding="utf-8")
        added = docs.add_file(self.core, str(path), person="乙", layer="team")
        self.assertEqual(added["source"], "流程.txt")
        self.assertEqual(added["chunks_added"], 1)
        with self.assertRaises(ValueError):
            docs.add_file(self.core, str(tmp / "没有.pdf"), person="乙")

    def test_kb_add_file_stays_inside_allowed_roots(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "流程.txt").write_text("请假需提前一天申请。", encoding="utf-8")
        (folder / "制度.txt").write_text("报销需要在每月五号前提交。", encoding="utf-8")
        # 显式指定范围时以它为准；范围之外的路径不去看文件在不在。
        for outside in (folder / "流程.txt", folder / ".." / "流程.txt", folder / ".." / ".." / "流程.txt"):
            with self.assertRaisesRegex(ValueError, "不在允许导入的目录内"):
                docs.add_file(self.core, outside, person="乙", allowed_roots=[folder / "别的目录"])
        added = docs.add_file(self.core, str(folder / "流程.txt"), person="乙", allowed_roots=[folder])
        self.assertEqual(added["source"], "流程.txt")
        # 相对路径按进程工作目录解析。
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(folder)
        self.assertEqual(docs.add_file(self.core, "制度.txt", person="乙")["source"], "制度.txt")

    def test_kb_add_file_default_roots_follow_the_entry(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "流程.txt").write_text("请假需提前一天申请。", encoding="utf-8")
        data = self.core._store.path.parent
        data.mkdir(parents=True, exist_ok=True)
        (data / "数据目录里的说明.txt").write_text("核心库所在的数据目录总是允许。", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LINKEE_REMOTE": "1"}):
            # HTTP 入口只允许数据目录，临时目录也不行。
            with self.assertRaisesRegex(ValueError, "不在允许导入的目录内"):
                docs.add_file(self.core, str(folder / "流程.txt"), person="乙")
            self.assertEqual(docs.add_file(self.core, str(data / "数据目录里的说明.txt"), person="乙")["chunks_added"], 1)
        with mock.patch.dict(os.environ):
            os.environ.pop("LINKEE_REMOTE", None)
            self.assertEqual(docs.add_file(self.core, str(folder / "流程.txt"), person="乙")["chunks_added"], 1)

    def test_extra_path_roots_setting_extends_the_range(self) -> None:
        from linkeemem import paths

        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "流程.txt").write_text("请假需提前一天申请。", encoding="utf-8")
        data = self.core._store.path.parent
        setting = "LINKEE__HOOKS__PATH_ALLOWLIST_EXTRA"
        with mock.patch.dict(os.environ, {"LINKEE_REMOTE": "1", setting: json.dumps([str(folder), "", 3, "   "])}):
            self.assertEqual(paths.allowed_path_roots(data), [data, folder])
            self.assertEqual(docs.add_file(self.core, str(folder / "流程.txt"), person="乙")["chunks_added"], 1)
        with mock.patch.dict(os.environ, {"LINKEE_REMOTE": "1", setting: "不是 JSON"}):
            self.assertEqual(paths.allowed_path_roots(data), [data])

    def test_kb_add_file_keeps_the_file_name(self) -> None:
        from openpyxl import Workbook

        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        book = Workbook()
        sheet = book.active
        sheet.append(["任务", "截止日期"])
        sheet.append(["导出课件备份", "12-24"])
        book.save(folder / "讲座待办.xlsx")
        path = str(folder / "讲座待办.xlsx")
        added = docs.add_file(self.core, path, person="乙", layer="team")
        self.assertEqual(added["source"], "讲座待办.xlsx")
        found = docs.search(self.core, "课件备份", {"include_team": True}, top_k=3)
        self.assertEqual(found["results"][0]["source"], "讲座待办.xlsx")
        # 同一个文件原样再导入一次不产生重复片段。
        self.assertEqual(docs.add_file(self.core, path, person="乙", layer="team")["chunks_added"], 0)
        filters = {"include_team": True}
        listed = docs.list_documents(self.core, filters)["items"]
        self.assertEqual([item["source"] for item in listed], ["讲座待办.xlsx"])
        self.assertEqual(listed[0]["chunks"], added["chunks_added"])
        deleted = docs.delete_document(self.core, "讲座待办.xlsx", filters)
        self.assertEqual(deleted["deleted"], added["chunks_added"])
        self.assertEqual(docs.count_documents(self.core, filters)["chunks"], 0)
        # 删除以后重新导入，就是一份新的文档。
        fresh = docs.add_file(self.core, path, person="乙", layer="team")
        self.assertEqual((fresh["chunks_added"], fresh["note"]), (1, ""))

    def test_db_import_describe_query(self) -> None:
        records = [{"姓名": "张三", "部门": "研发", "预算": 100}, {"姓名": "李四", "部门": "财务", "预算": 200}]
        result = docs.import_records(self.core, "tbl_budget", records, person="乙", layer="team", project="望舒")
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["columns"], ["姓名", "部门", "预算"])
        self.assertEqual(len(result["ids"]), 2)
        tables = docs.list_tables(self.core)["tables"]
        self.assertEqual(tables, ["tbl_budget"])
        described = docs.describe_table(self.core, "tbl_budget")
        self.assertEqual(described["row_count"], 2)
        self.assertEqual([c["name"] for c in described["columns"]], ["_rowid", "姓名", "部门", "预算"])
        queried = docs.query_sql(self.core, "SELECT 姓名, 预算 FROM tbl_budget ORDER BY 预算 DESC")
        self.assertEqual(queried["columns"], ["姓名", "预算"])
        self.assertEqual(queried["rows"][0], ["李四", "200"])  # 列类型为 TEXT，与旧表格库一致
        self.assertEqual(queried["returned_count"], 2)
        self.assertFalse(queried["truncated"])
        # 每行同时是一条可检索的片段。
        segments = self.sql("SELECT kind, text FROM segments WHERE kind='db_row'")
        self.assertEqual(len(segments), 2)
        self.assertIn("姓名=张三", segments[0]["text"])
        # 追加时新列自动补齐。
        docs.import_records(self.core, "tbl_budget", [{"姓名": "王五", "备注": "新员工"}], person="乙", layer="team")
        self.assertEqual(docs.describe_table(self.core, "tbl_budget")["row_count"], 3)
        with self.assertRaises(ValueError):
            docs.import_records(self.core, "tbl_budget", [{"a": 1}], person="乙", if_exists="fail")
        replaced = docs.import_records(self.core, "tbl_budget", [{"a": 1}], person="乙", if_exists="replace")
        self.assertEqual(replaced["columns"], ["a"])
        with self.assertRaises(ValueError):
            docs.import_records(self.core, "memories", [{"a": 1}], person="乙")
        with self.assertRaises(ValueError):
            docs.import_records(self.core, "tbl_x", [], person="乙")
        with self.assertRaises(ValueError):
            docs.import_records(self.core, "tbl_x", [{"a": 1}], person="乙", if_exists="bad")
        with self.assertRaises(ValueError):
            docs.describe_table(self.core, "tbl_missing")

    def test_db_query_sql_is_read_only(self) -> None:
        docs.import_records(self.core, "tbl_a", [{"x": 1}], person="乙")
        for bad in ("DELETE FROM tbl_a", "DROP TABLE tbl_a", "SELECT 1; DELETE FROM tbl_a", ""):
            with self.assertRaises(ValueError):
                docs.query_sql(self.core, bad)
        with self.assertRaises(ValueError):
            docs.query_sql(self.core, "SELECT * FROM no_such_table")
        docs.import_records(self.core, "tbl_many", [{"x": i} for i in range(500)], person="乙")
        docs.import_records(self.core, "tbl_many", [{"x": i} for i in range(500, 600)], person="乙")
        with self.assertRaises(ValueError):
            docs.import_records(self.core, "tbl_many", [{"x": i} for i in range(501)], person="乙")
        page = docs.query_sql(self.core, "SELECT x FROM tbl_many")
        self.assertTrue(page["truncated"])
        self.assertEqual(len(page["rows"]), 500)
        # 写入后核心表仍然正常。
        self.assertEqual(self.core.ingest([{"type": "note", "timestamp": "2026-12-16T08:00:00+00:00",
                                            "data": {"text": "测试"}}], person="乙")["written"], 1)

    def test_graph_upsert_search_neighbors_traverse_schema(self) -> None:
        triples = [
            {"subject": "周报", "relation": "使用", "object": "Word", "confidence": 0.9},
            {"subject": "Word", "relation": "属于", "object": "Office"},
            {"subject": "周报", "relation": "提交给", "object": "主管"},
            {"subject": "缺字段", "relation": "使用"},
        ]
        result = docs.upsert_triples(self.core, triples, person="甲", layer="team", project="望舒")
        self.assertEqual(result["upserted"], 3)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["index"], 3)
        filters = {"include_team": True, "projects": ["望舒"]}
        schema = docs.graph_schema(self.core, filters)
        self.assertEqual(sorted(schema["relations"]), sorted(["使用", "属于", "提交给"]))
        found = docs.graph_search_entities(self.core, "周", filters)
        self.assertEqual(found["entities"][0]["name"], "周报")
        out = docs.graph_neighbors(self.core, "周报", filters, direction="out")
        self.assertEqual(out["count"], 2)
        only = docs.graph_neighbors(self.core, "周报", filters, relation_filter=["使用"])
        self.assertEqual(only["edges"][0]["object"], "Word")
        incoming = docs.graph_neighbors(self.core, "Office", filters, direction="in")
        self.assertEqual(incoming["edges"][0]["subject"], "Word")
        paths = docs.graph_traverse(self.core, "周报", filters, max_hops=2)
        self.assertTrue(any(p["nodes"] == ["周报", "Word", "Office"] for p in paths["paths"]))
        # 其他项目看不到。
        self.assertEqual(docs.graph_neighbors(self.core, "周报", {"include_team": True, "projects": ["别的"]})["count"], 0)
        self.assertEqual(docs.graph_schema(self.core, {"include_team": True, "projects": ["别的"]})["relations"], [])
        with self.assertRaises(ValueError):
            docs.graph_neighbors(self.core, "周报", filters, direction="sideways")
        with self.assertRaises(ValueError):
            docs.upsert_triples(self.core, [], person="甲")
        with self.assertRaises(ValueError):
            docs.graph_search_entities(self.core, "", filters)

    def test_chunk_text(self) -> None:
        self.assertEqual(docs.chunk_text(""), [])
        self.assertEqual(docs.chunk_text("短句。"), ["短句。"])
        chunks = docs.chunk_text("甲" * 1200)
        self.assertTrue(all(len(c) <= 512 for c in chunks))
        self.assertGreaterEqual(len(chunks), 3)
        self.assertEqual(docs.chunk_text("第一段\n\n第二段"), ["第一段\n第二段"])


if __name__ == "__main__":
    unittest.main()
