"""核心资料接入：文档切块检索、表格导入查询、图谱三元组。所有库都在临时目录中。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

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
