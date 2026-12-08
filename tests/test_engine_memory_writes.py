"""Memory writes against the real storage engine: nothing the caller sends may be silently dropped."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.server import build_app


class EngineMemoryWriteTests(unittest.TestCase):
    def setUp(self):
        # The engine may keep SQLite handles open on Windows; leftover temp files are harmless.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "LINKEE_DATA_ROOT": str(root / "memory"),
            "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution"),
        })
        self._env.start()
        os.environ.pop("LINKEE_MEMORY_DEDUP", None)
        self.app = build_app()

    def tearDown(self):
        self.app.evolution.store.close()
        self._env.stop()
        self._tmp.cleanup()

    def call(self, name, arguments):
        return self.app.call_tool(name, arguments, "engine-test")

    def test_experience_kind_reaches_the_store(self):
        # 经验生成最后一步按 kind=experience 写入；存储引擎的工具校验曾漏掉这一类。
        saved = self.call("memory_save", {"content": "签发令牌前先检测记忆服务连接", "kind": "experience", "person": "张三"})
        self.assertTrue(saved["id"])
        self.assertEqual(self.call("memory_get", {"id": saved["id"]})["item"]["kind"], "experience")

    def test_rewrite_after_hard_delete_is_stored(self):
        first = self.call("memory_save", {"content": "王五每周三下午健身", "person": "王五"})
        self.call("memory_forget", {"id": first["id"], "hard": True})
        again = self.call("memory_save", {"content": "王五每周三下午健身", "person": "王五"})
        self.assertTrue(again["id"])
        self.assertNotEqual(again["id"], first["id"])
        self.assertTrue(self.call("memory_get", {"id": again["id"]})["found"])

    def test_rewrite_after_soft_delete_is_stored(self):
        first = self.call("memory_save", {"content": "赵六喜欢喝茶", "person": "赵六"})
        self.call("memory_forget", {"id": first["id"]})
        again = self.call("memory_save", {"content": "赵六喜欢喝茶", "person": "赵六"})
        self.assertTrue(again["id"])
        self.assertEqual(self.call("memory_get", {"id": again["id"]})["item"]["status"], "active")

    def test_identical_saves_are_both_stored_when_dedup_is_off(self):
        with mock.patch.dict(os.environ, {"LINKEE_MEMORY_DEDUP": "0"}):
            first = self.call("memory_save", {"content": "周一开会", "person": "张三"})
            second = self.call("memory_save", {"content": "周一开会", "person": "张三"})
        self.assertTrue(first["id"])
        self.assertTrue(second["id"])
        self.assertNotEqual(first["id"], second["id"])

    def test_superseding_with_previously_written_content_keeps_a_record(self):
        original = self.call("memory_save", {"content": "张三用 A 方案", "kind": "preference", "person": "张三"})
        changed = self.call("memory_save", {"content": "张三改用 B 方案", "kind": "preference", "person": "张三",
                                             "supersedes": original["id"]})
        back = self.call("memory_save", {"content": "张三用 A 方案", "kind": "preference", "person": "张三",
                                          "supersedes": changed["id"]})
        self.assertTrue(back["id"])
        self.assertEqual(self.call("memory_get", {"id": back["id"]})["item"]["status"], "active")
        self.assertEqual(self.call("memory_get", {"id": changed["id"]})["item"]["status"], "archived")


if __name__ == "__main__":
    unittest.main()
