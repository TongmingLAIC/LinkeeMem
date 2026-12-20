"""设备记账不能在核心库旁抢建旧库，也不能改写只读的旧库。"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem import device
from linkeemem.core.store import Store


class CoreDeviceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, LINKEE_DATA_ROOT=str(root), LINKEE_REQUEST_TIMING="0",
                                     LINKEE_TEAM_GRAPH_DEVICES="0", PYTHON_DOTENV_DISABLED="1"))
        self.addCleanup(device.reset_registry_cache)
        self.path = root / "storage" / "shared" / "memory.db"
        self.core = self.path.with_name("core.db")
        self.graph = self.path.with_name("graph.json")

    def touch(self) -> bool:
        return device.touch_device("shared", device.DeviceContext("合成终端", "pc"), owner_person="tester")

    def mark_future(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO schema_meta VALUES ('fusion_version','99')")

    def test_core_prevents_side_effects_of_legacy_read(self) -> None:
        with Store(self.core).write() as db:
            db.execute("INSERT INTO memories(id,text) VALUES ('a','保留原文')")
        before = self.core.read_bytes()
        self.assertFalse(self.touch())
        self.assertFalse(self.path.exists())
        self.assertFalse(self.graph.exists())
        self.assertEqual(self.core.read_bytes(), before)

    def test_future_legacy_is_untouched(self) -> None:
        self.mark_future()
        before = self.path.read_bytes()
        self.assertFalse(self.touch())
        self.assertFalse(self.graph.exists())
        self.assertEqual(self.path.read_bytes(), before)

    def test_core_marker_inside_legacy_file_is_untouched(self) -> None:
        with Store(self.core).write():
            pass
        self.core.rename(self.path)
        before = self.path.read_bytes()
        self.assertFalse(self.touch())
        self.assertFalse(self.graph.exists())
        self.assertEqual(self.path.read_bytes(), before)

    def test_device_waits_for_core_publication_before_checking_mode(self) -> None:
        requested = Event()

        def observed_lock(path: str, **kwargs: object) -> FileLock:
            self.assertEqual(Path(path), self.path.with_name("memory.db.schema.lock"))
            requested.set()
            return FileLock(path, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(device, "FileLock", observed_lock):
            with Store(self.core).write():
                waiting = pool.submit(self.touch)
                self.assertTrue(requested.wait(10))
            self.assertFalse(waiting.result(timeout=10))
        self.assertFalse(self.path.exists())
        self.assertFalse(self.graph.exists())

    def test_version_rechecked_after_graph_projection(self) -> None:
        def project(**kwargs: object) -> bool:
            # 投影步骤不占用建库锁。模拟另一进程在两次记账之间将旧库升级。
            with FileLock(f"{self.path}.schema.lock", timeout=0):
                self.mark_future()
            return True

        with patch.object(device, "_project_device_to_graph", project):
            self.assertTrue(self.touch())
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT graph_synced FROM devices").fetchall(), [(0,)])

    def test_regular_legacy_keeps_device_updates_and_throttling(self) -> None:
        self.assertTrue(self.touch())
        self.assertTrue(self.graph.is_file())
        with patch.object(device, "FileLock", side_effect=AssertionError("命中节流时不应获取文件锁")):
            self.assertFalse(self.touch())
        self.assertEqual(len(device.list_devices("shared")), 1)
