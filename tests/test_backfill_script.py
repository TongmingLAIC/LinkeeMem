"""scripts/backfill_memory_vectors.py must find the same library the server writes to.

The README runs the script from the project directory with no LINKEE_DATA_ROOT set. The script
used to skip the environment preparation the server does, so it opened an empty library under
./storage instead, reported 0 memories and backfilled nothing.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hybrid_recall import _EmbeddingHandler  # noqa: E402


def load_script():
    spec = importlib.util.spec_from_file_location("backfill_memory_vectors", ROOT / "scripts" / "backfill_memory_vectors.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackfillScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), _EmbeddingHandler)
        cls.url = f"http://127.0.0.1:{cls.http.server_address[1]}/v1"
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()
        cls.script = load_script()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def setUp(self):
        # The engine's own settings must not read a developer's .env; the script loads it explicitly below.
        from linkeemem.engine.config import Settings as EngineSettings

        settings_env = mock.patch.dict(EngineSettings.model_config, {"env_file": None})
        settings_env.start()
        self.addCleanup(settings_env.stop)
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def environment(self, **values):
        """The process environment without any LinkeeMem setting, plus the given ones."""
        kept = {key: value for key, value in os.environ.items() if not key.startswith(("LINKEE_", "SKILL_EVOLUTION_"))}
        return mock.patch.dict(os.environ, {"LINKEE_CORE": "legacy", **kept, **values}, clear=True)

    def save_without_vectors(self, *contents):
        from linkeemem.server import build_app

        app = build_app()
        try:
            for content in contents:
                app.call_tool("memory_save", {"content": content}, "test")
        finally:
            app.evolution.close()

    def run_script(self, *arguments):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.script.main(list(arguments))
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def embedding_service(self):
        return {
            "LINKEE__EMBEDDING__API_BASE": self.url,
            "LINKEE__EMBEDDING__API_KEY": "test-embedding-key",
            "LINKEE__EMBEDDING__MODEL": "concepts",
            "LINKEE__EMBEDDING__MAX_RETRIES": "0",
        }

    def test_it_backfills_the_library_in_the_default_data_directory(self):
        # The project stands in for the checkout: its data directory is <project>/data/memory.
        dotenv = mock.patch("linkeemem.paths.load_dotenv", return_value=False)
        dotenv.start()
        self.addCleanup(dotenv.stop)
        with mock.patch("linkeemem.paths.product_root", return_value=self.root), self.environment():
            self.save_without_vectors("周会改到周四下午三点", "发布前先跑迁移脚本")
            with self.environment(**self.embedding_service()):  # the README's way: no LINKEE_DATA_ROOT
                before = self.run_script("--status")
                self.assertEqual((before["active"], before["missing"]), (2, 2))
                self.assertEqual(os.environ["LINKEE_DATA_ROOT"], str(self.root / "data" / "memory"))
                done = self.run_script()
                self.assertEqual((done["embedded"], done["missing"]), (2, 0))
                self.assertFalse((self.root / "storage").exists(), "the script built a library of its own")

    def test_it_reads_the_project_env_file_like_the_server_does(self):
        # The profile is only set in the project's .env: the server reads it and so must the script.
        self.root.joinpath(".env").write_text("LINKEE_PROFILE=team-b\n", encoding="utf-8")
        with mock.patch("linkeemem.paths.product_root", return_value=self.root):
            with self.environment(LINKEE_PROFILE="team-b"):  # no embedding model while the memory is saved
                self.save_without_vectors("接口评审安排在周四")
            with self.environment(**self.embedding_service()):
                status = self.run_script("--status")
                self.assertEqual((status["profile"], status["active"], status["missing"]), ("team-b", 1, 1))
                self.assertEqual(self.run_script()["missing"], 0)


if __name__ == "__main__":
    unittest.main()
