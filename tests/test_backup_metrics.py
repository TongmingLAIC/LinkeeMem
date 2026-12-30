"""备份恢复脚本与请求指标汇总。"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import isolated_env  # noqa: E402

from linkeemem import admin_views  # noqa: E402
from linkeemem.core import Core, MemoryDraft  # noqa: E402
from linkeemem.paths import memory_root  # noqa: E402
from linkeemem import request_trace  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def load_script():
    spec = importlib.util.spec_from_file_location("backup_memory", ROOT / "scripts" / "backup_memory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.enterContext(isolated_env({"LINKEE_CORE": "core"}))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.script = load_script()
        self.db = memory_root() / "storage" / "shared" / "core.db"
        self.core = Core(self.db)
        self.core.remember(MemoryDraft("发布窗口在周四", person="甲", project="望舒"))

    def test_backup_restore_and_vacuum_round_trip(self) -> None:
        out = Path(self.tmp) / "backups"
        self.assertEqual(self.script.backup(out), 0)
        folders = [p for p in out.iterdir() if p.is_dir()]
        self.assertEqual(len(folders), 1)
        manifest = json.loads((folders[0] / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(all(entry["integrity"] for entry in manifest["files"]))
        # 备份后新增的记忆，恢复后应消失。
        self.core.remember(MemoryDraft("备份之后才写的", person="甲", project="望舒"))
        self.assertEqual(len(self.core.recall("发布", {"include": ["memory"], "projects": ["望舒"]})["results"]), 1)
        self.assertEqual(self.script.restore(folders[0], force=False), 2)
        self.assertEqual(self.script.restore(folders[0], force=True), 0)
        self.assertEqual(self.core.recall("备份之后", {"include": ["memory"], "projects": ["望舒"]})["results"], [])
        self.assertEqual(self.script.vacuum(), 0)

    def test_restore_rejects_tampered_backup(self) -> None:
        out = Path(self.tmp) / "backups"
        self.script.backup(out)
        folder = next(p for p in out.iterdir() if p.is_dir())
        target = next((folder / "memory").rglob("*.db"))
        target.write_bytes(b"not a database")
        self.assertEqual(self.script.restore(folder, force=True), 2)


class MetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.enterContext(isolated_env({"LINKEE_CORE": "core"}))

    def test_summary_aggregates_requests_and_lock_wait(self) -> None:
        with request_trace.database() as conn:
            for i, (tool, duration, status) in enumerate([
                ("memory_save", 10.0, "success"), ("memory_save", 30.0, "success"),
                ("memory_recall", 50.0, "success"), ("memory_recall", 90.0, "error"),
            ]):
                conn.execute(
                    "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"t{i}", tool, "shared", "c", "甲", "python", "2026-01-01T00:00:00.000+00:00",
                     "2026-01-01T00:00:01.000+00:00", duration, status, None, 1, "host"))
                if tool == "memory_save":
                    conn.execute(
                        "INSERT INTO spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"s{i}", f"t{i}", None, "store.write.wait", "io", "2026-01-01T00:00:00.000+00:00",
                         "2026-01-01T00:00:00.010+00:00", 0.0, 5.0 * (i + 1), "recorded", None, None))
        summary = request_trace.summary("shared", {"hours": ["24"]}, now=1767225600 + 3600)
        self.assertEqual((summary["total"], summary["errors"]), (4, 1))
        self.assertEqual(summary["errorRate"], 0.25)
        self.assertEqual(summary["p95Ms"], 90.0)
        self.assertEqual({row["tool"] for row in summary["byTool"]}, {"memory_save", "memory_recall"})
        self.assertEqual(summary["lockWaitMs"]["count"], 2)
        self.assertEqual(summary["lockWaitMs"]["max"], 10.0)
        via_route = admin_views.read(None, "/admin/metrics", "shared", {"hours": ["24"]}, False)
        self.assertIn("total", via_route)


if __name__ == "__main__":
    unittest.main()
