"""Backup, restore and reset through scripts/data_admin.py, against throw-away directories."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class DataAdminTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self._tmp.name)
        self.env = {
            **os.environ,
            "LINKEE_DATA_ROOT": str(base / "memory"),
            "SKILL_EVOLUTION_DATA_DIR": str(base / "evolution"),
            "LINKEE_BACKUP_DIR": str(base / "backups"),
            "PYTHONIOENCODING": "utf-8",
        }
        self.env.pop("LINKEE_MEMORY_DEDUP", None)
        self.backups = base / "backups"

    def tearDown(self):
        self._tmp.cleanup()

    def admin(self, *args, check=True):
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "data_admin.py"), *args],
            env=self.env, capture_output=True, text=True, encoding="utf-8",
        )
        if check:
            self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
        return (json.loads(lines[-1]) if lines else {}), done

    def tool(self, name, arguments):
        """Call a tool in a fresh process, like an agent starting the server."""
        code = (
            "import json,sys; from linkeemem.server import build_app; app=build_app(); "
            f"r=app.call_tool({name!r}, json.loads(sys.argv[1]), 'test'); app.evolution.store.close(); "
            "print(json.dumps(r, ensure_ascii=False))"
        )
        done = subprocess.run(
            [sys.executable, "-c", code, json.dumps(arguments, ensure_ascii=False)],
            env={**self.env, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return json.loads(done.stdout.strip().splitlines()[-1])

    def recall(self, query):
        return [hit["content"] for hit in self.tool("memory_recall", {"query": query})["results"]]

    def test_backup_then_restore_brings_back_the_old_data(self):
        self.tool("memory_save", {"content": "备份前的记录：王五每周三去健身房", "person": "王五"})
        saved, _ = self.admin("backup", "--label", "demo")
        self.assertTrue(saved["backup"].endswith("-demo"))
        self.tool("memory_save", {"content": "备份后的记录：李四喜欢喝绿茶", "person": "李四"})
        restored, _ = self.admin("restore", saved["backup"], "--yes")
        self.assertEqual(self.recall("王五健身房"), ["备份前的记录：王五每周三去健身房"])
        # These checks read the deployment .env. With vector recall on, a loosely related
        # record may come back for a query, so what is asserted is whether the record
        # itself is there, not that the query returns exactly this and nothing else.
        self.assertNotIn("备份后的记录：李四喜欢喝绿茶", self.recall("李四绿茶"))
        # The state before the restore was backed up and can be restored in turn.
        self.admin("restore", restored["previous"], "--yes")
        self.assertIn("备份后的记录：李四喜欢喝绿茶", self.recall("李四绿茶"))

    def test_reset_with_seed_loads_starting_data_and_keeps_a_backup(self):
        self.tool("memory_save", {"content": "旧数据：彩排时随手写的记录", "person": "测试"})
        result, _ = self.admin("reset", "--seed", str(ROOT / "scripts" / "seed_example.json"), "--yes")
        self.assertEqual(result["seeded"], {"memories": 4, "turns": 2})
        self.assertNotIn("旧数据：彩排时随手写的记录", self.recall("彩排随手写"))
        self.assertIn("李四：好的，周末值班轮到我", self.recall("周末值班"))
        self.assertTrue(Path(result["previous"], "backup.json").exists())

    def test_destructive_commands_need_confirmation(self):
        self.tool("memory_save", {"content": "不能被误删的记录", "person": "张三"})
        _, done = self.admin("reset", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--yes", done.stderr)
        self.assertEqual(self.recall("不能被误删"), ["不能被误删的记录"])
        _, done = self.admin("restore", str(self.backups / "nope"), "--yes", check=False)
        self.assertNotEqual(done.returncode, 0)

    def test_list_shows_backups(self):
        self.admin("backup")
        _, done = self.admin("list")
        self.assertIn(str(self.backups), done.stdout)


if __name__ == "__main__":
    unittest.main()
