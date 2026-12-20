"""隔离库内验证整理租约、手工触发和关闭时的并发行为。"""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_device_awareness import isolated_env, make_server
from linkeemem import tidy
from linkeemem.settings_store import set_library_settings


def _claim(path: Path, barrier: Any, results: Any, index: int) -> None:
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        barrier.wait(timeout=30)
        results[index] = tidy._acquire(db, str(index), 100)


class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"LINKEE_TIDY": "1"}))
        root = self.enterContext(isolated_env())
        self.app = make_server(root)
        self.addCleanup(self.app.evolution.close)
        self.addCleanup(self.app.close)
        self.service = self.app.tidy
        self.path = tidy.ensure_library("shared")

    def test_processes_take_one_lease_and_renew_before_failover(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM schema_meta WHERE key='tidy_lease'")
        ctx = multiprocessing.get_context("spawn")
        barrier, results = ctx.Barrier(3), ctx.Array("i", 3)
        workers = [ctx.Process(target=_claim, args=(self.path, barrier, results, i)) for i in range(3)]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(60)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(5)
        self.assertEqual(sum(results), 1)
        holder = str(results[:].index(1))
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertTrue(tidy._acquire(db, holder, 399))
            self.assertFalse(tidy._acquire(db, "other", 400))
            self.assertTrue(tidy._acquire(db, "other", 699))
            self.assertFalse(tidy._acquire(db, holder, 700))

    def test_close_while_scheduler_is_processing_a_row(self) -> None:
        self.app.memory.save_records(items=[{"content": "临时数据"}], person="alice")
        started, release = threading.Event(), threading.Event()
        original = tidy._candidates

        def paused(db: sqlite3.Connection, *args: Any) -> list:
            if db.in_transaction:
                started.set()
            release.wait(10)
            return original(db, *args)

        with patch.object(tidy, "_candidates", paused):
            self.service.start()
            scheduler = self.service._scheduler
            self.assertTrue(scheduler.daemon)
            try:
                self.assertTrue(started.wait(10))
                closer = threading.Thread(target=self.service.close)
                closer.start()
                self.assertTrue(self.service._stop.wait(5))
            finally:
                release.set()
            closer.join(5)
            self.assertFalse(closer.is_alive())
            self.assertFalse(scheduler.is_alive())
        self.service.close()
        self.assertFalse(tidy.status("shared")["running"])
        self.assertIsNone(tidy.status("shared")["lastRunAt"], "中断的整理不应延迟下一轮")
        self.assertFalse(self.service.request_run("shared")["queued"])

    def test_manual_trigger_and_lease_change_during_model_wait(self) -> None:
        self.app.memory.save_records(
            items=[{"content": "仓储预算500元"}, {"content": "仓储预算700元用于新增耗材和运输"}], person="alice"
        )
        set_library_settings("shared", {"tidy.model_judge": True})
        started, release = threading.Event(), threading.Event()

        class Judge:
            configured = True

            def complete(self, prompt: str, *, max_tokens: int) -> str:
                started.set()
                release.wait(15)
                return '{"relation":"unrelated"}'

        self.service.llm = Judge()
        self.assertTrue(self.service.request_run("shared")["queued"])
        try:
            self.assertTrue(started.wait(10))
            with self.service._lock:
                (worker,) = self.service._threads
            self.assertTrue(tidy.status("shared")["running"])
            self.assertEqual(self.service.run("shared"), {"skipped": "lease"})
            with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
                self.assertTrue(tidy._acquire(db, "successor", time.time() + 301))
        finally:
            release.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertTrue(tidy.status("shared")["running"])
        self.assertIsNone(tidy.status("shared")["lastRunAt"])
        self.assertEqual(len(tidy.list_proposals("shared", kind="conflict")["items"]), 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT value FROM schema_meta WHERE key='tidy_cursor'").fetchone())
