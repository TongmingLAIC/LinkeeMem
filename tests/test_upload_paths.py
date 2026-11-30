"""上传本地文件：上传记录留下，路径不进沉淀，也不回给智能体。"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from linkeemem.auth import current_auth
from linkeemem.memory_port import EnginePlane
from test_linkeemem import build

MARK = "LOCALPATH-MARKER-7731"


def rows(database: Path, sql: str) -> list:
    """只读打开一个 sqlite 文件，取出查询结果。"""
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


class UploadPathTests(unittest.TestCase):
    def setUp(self):
        # 引擎在 Windows 上要到对象回收才放开 sqlite 和索引文件，临时目录留着也无妨。
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        # 读本地文件只允许当前目录和库目录；把工作目录换到临时目录，别往仓库里写。
        self.enterContext(contextlib.chdir(self.root))
        env = {key: value for key, value in os.environ.items() if not key.startswith(("LINKEE", "SKILL_EVOLUTION"))}
        env.update(
            {
                "LINKEE_PROFILE": "shared",
                "LINKEE_DATA_ROOT": str(self.root / "memory"),
                "SKILL_EVOLUTION_DATA_DIR": str(self.root / "evolution"),
                "LINKEE__DB__DIALECT": "sqlite",
                "LINKEE__DB__DSN": "",
                "ANONYMIZED_TELEMETRY": "False",
            }
        )
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        token = current_auth.set(None)
        self.addCleanup(current_auth.reset, token)
        # build() 配的模型是“已配置”的假模型，所以素材一排进去就会被 dream_once 交给它。
        self.server, _plane = build(str(self.root / "evolution"), plane=EnginePlane())
        self.addCleanup(self.server.evolution.store.close)
        self.storage = self.root / "memory" / "storage" / "shared"
        self.store = self.server.evolution.store
        marked = self.root / MARK
        (marked / "合同").mkdir(parents=True)
        self.doc = marked / "合同" / "考勤制度.md"
        self.doc.write_text("# 考勤制度\n\n弹性上下班：核心工作时间为 10 点到 16 点。\n", encoding="utf-8")
        self.outside = marked / "合同" / "second.md"
        self.outside.write_text("Second document about quarterly backup drills.\n", encoding="utf-8")
        self.table = marked / "data" / "employees.csv"
        self.table.parent.mkdir(parents=True)
        self.table.write_text("id,name\n1,张三\n", encoding="utf-8")

    def call(self, name: str, **arguments) -> dict:
        return self.server.call_tool(name, arguments)

    def through(self, name: str, mode: str = "write", **arguments) -> dict:
        """数据面工具要先开一个操作。"""
        operation = self.call("operation_begin", mode=mode, pin_workspace=False)["operation_id"]
        try:
            return self.call(name, operation_id=operation, **arguments)
        finally:
            self.call("operation_close", operation_id=operation)

    def upload(self) -> None:
        self.through("kb_add_file", path=str(self.doc))
        self.through("kb_add_file", path=str(self.outside), copy_to_profile=False)
        self.through("db_import_path", path=str(self.table))

    def search(self, query: str) -> list[dict]:
        operation = self.call("operation_begin", mode="read", pin_workspace=False)["operation_id"]
        try:
            return self.call("kb_search", operation_id=operation, query=query, top_k=5)["results"]
        finally:
            self.call("operation_close", operation_id=operation)

    def stored_chunks(self) -> list[dict]:
        """索引里每一块的元数据。"""
        return [json.loads(row[0]) for row in rows(self.storage / "keyword" / "kb_default.sqlite3", "SELECT metadata FROM chunks")]

    def receipts(self) -> list[dict]:
        return [json.loads(row[0]) for row in rows(self.storage / "ingest_ledger.sqlite3", "SELECT payload FROM receipts")]

    def test_uploads_leave_a_record_but_queue_nothing_for_sedimentation(self):
        self.upload()
        # 上传记录留着：台账里有三次上传，各自记着文件的绝对路径。
        receipts = self.receipts()
        self.assertEqual([receipt["source"]["uri"] for receipt in receipts], [str(self.doc), str(self.outside), str(self.table)])
        self.assertEqual(receipts[2]["results"][0]["details"]["tables"][0]["source_file"], str(self.table))
        audit = (self.storage / "audit.jsonl").read_text(encoding="utf-8")
        entries = [json.loads(line) for line in audit.splitlines() if line.strip()]
        self.assertEqual([entry["args"]["path"] for entry in entries], [str(self.doc), str(self.outside), str(self.table)])
        self.assertEqual([row[0] for row in rows(self.storage / "demo.db", "SELECT _source_file FROM employees")], [str(self.table)])
        self.assertEqual(sorted(metadata["source_file"] for metadata in self.stored_chunks()), sorted([str(self.doc), str(self.outside)]))
        # 路径不进沉淀：配了模型也不会为这三次上传排素材。
        self.assertEqual(self.store.dream_counts()["materials"], 0)
        self.through("kb_add_text", text="发布前必须先跑迁移", source="policy.md")
        self.assertEqual(self.store.dream_counts()["materials"], 1)

    def test_search_results_carry_no_local_path(self):
        self.upload()
        copied = self.search("弹性上下班")
        loose = self.search("quarterly backup drills")
        self.assertEqual((len(copied), len(loose)), (1, 1))
        for hit in (copied[0], loose[0]):
            self.assertNotIn(MARK, json.dumps(hit, ensure_ascii=False))
            self.assertNotIn("source_file", hit["metadata"])
        # 复制进库的那份用库内相对路径，没复制的那份只留文件名。
        self.assertTrue(copied[0]["source"].replace("\\", "/").startswith("uploads/"))
        self.assertFalse(Path(copied[0]["source"]).is_absolute())
        self.assertEqual((loose[0]["source"], loose[0]["metadata"]["source"]), ("second.md", "second.md"))
        # 库里的索引没动：更新和删除还靠它认文件。改了文件再传一次，旧的那块被替换掉。
        self.assertEqual({metadata["source_file"] for metadata in self.stored_chunks()}, {str(self.doc), str(self.outside)})
        self.doc.write_text("# 考勤制度\n\n弹性上下班：核心工作时间为 10 点到 15 点。\n", encoding="utf-8")
        self.through("kb_add_file", path=str(self.doc))
        hits = self.search("弹性上下班")
        self.assertEqual((len(hits), "10 点到 15 点" in hits[0]["text"]), (1, True))

    def test_the_model_never_sees_the_path(self):
        prompts: list[str] = []

        class Recorder:
            configured = True

            def complete(self, prompt, *, max_tokens=1500):
                prompts.append(prompt)
                return '{"items": []}'

        self.upload()
        with mock.patch.object(self.server.evolution, "llm", Recorder()):
            self.server.evolution.dream_once()
        self.assertEqual(prompts, [])
        self.through("kb_add_text", text="发布前必须先跑迁移", source="policy.md")
        with mock.patch.object(self.server.evolution, "llm", Recorder()):
            self.server.evolution.dream_once()
        self.assertEqual(len(prompts), 1)
        self.assertNotIn(MARK, prompts[0])
        self.assertIn("发布前必须先跑迁移", prompts[0])


if __name__ == "__main__":
    unittest.main()
