"""后台沉淀写事务期间，另一个进程仍能读取已经提交的常用语。"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from linkeemem.evolution.store import EvolutionStore


class WalTests(unittest.TestCase):
    def test_reader_during_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EvolutionStore(Path(tmp))
            try:
                self.assertEqual(store._db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(store._db.execute("PRAGMA synchronous").fetchone()[0], 1)
                self.assertEqual(store._db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
                store.create_shortcut(agent_id="agent", session_key="s", description="测试")
                store._db.execute("BEGIN IMMEDIATE")
                store._db.execute("DELETE FROM shortcuts")
                script = """
import sqlite3, sys
with sqlite3.connect(sys.argv[1], timeout=0.1) as db:
    print(db.execute('SELECT count(*) FROM shortcuts').fetchone()[0])
"""
                count = subprocess.check_output(
                    [sys.executable, "-c", script, str(Path(tmp) / "evolution.sqlite")], timeout=15)
                self.assertEqual(count.strip(), b"1")
            finally:
                store.close()
