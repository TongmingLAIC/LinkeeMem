"""Deployment configuration is loaded before any service settings are read."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.paths import prepare_environment


class EnvironmentTests(unittest.TestCase):
    def test_product_env_is_loaded_before_profile_paths_and_model_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # UTF-8 BOM is common in files written by Windows editors.
            (root / ".env").write_text(
                "LINKEE_PROFILE=deployment\n"
                "LINKEE_LLM_BASE_URL=https://chat.example/v1\n"
                "LINKEE_LLM_API_KEY=fixture-key\n"
                "LINKEE_LLM_MODEL=fixture-model\n"
                "LINKEE__EMBEDDING__API_BASE=https://vectors.example/v1\n",
                encoding="utf-8-sig",
            )
            with patch.dict(os.environ, {}, clear=True), patch(
                "linkeemem.paths.product_root", return_value=root
            ):
                prepare_environment()
                self.assertEqual(os.environ["LINKEE_PROFILE"], "deployment")
                self.assertEqual(Path(os.environ["LINKEE_DATA_ROOT"]), root / "data" / "memory")
                self.assertEqual(os.environ["SKILL_EVOLUTION_LLM_API_KEY"], "fixture-key")
                self.assertEqual(os.environ["SKILL_EVOLUTION_LLM_MODEL"], "fixture-model")
                self.assertEqual(
                    os.environ["LINKEE__EMBEDDING__API_BASE"], "https://vectors.example/v1"
                )

    def test_explicit_environment_including_empty_values_wins(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text(
                "LINKEE_PROFILE=file-profile\nLINKEE_LLM_API_KEY=file-key\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ, {"LINKEE_PROFILE": "process-profile", "LINKEE_LLM_API_KEY": ""},
                clear=True,
            ), patch("linkeemem.paths.product_root", return_value=root):
                prepare_environment()
                prepare_environment()
                self.assertEqual(os.environ["LINKEE_PROFILE"], "process-profile")
                self.assertEqual(os.environ["LINKEE_LLM_API_KEY"], "")
                self.assertNotIn("SKILL_EVOLUTION_LLM_API_KEY", os.environ)

    def test_missing_product_env_does_not_search_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "product"
            root.mkdir()
            (Path(directory) / ".env").write_text("LINKEE_PROFILE=unrelated\n")
            with patch.dict(os.environ, {}, clear=True), patch(
                "linkeemem.paths.product_root", return_value=root
            ):
                prepare_environment()
                self.assertEqual(os.environ["LINKEE_PROFILE"], "shared")

    def test_http_mode_drops_the_working_directory_from_ingest_roots(self):
        try:
            from linkeemem.engine.capabilities.ingest.service import default_allowed_roots
        except ModuleNotFoundError:
            self.skipTest("存储依赖未安装，跳过路径白名单检查")
        profile = Path("D:/data/alpha")
        with patch.dict(os.environ, {"LINKEE_REMOTE": "1"}, clear=False):
            remote = default_allowed_roots(profile)
        self.assertEqual(remote, [profile])
        local = default_allowed_roots(profile)
        self.assertIn(Path.cwd(), local)
        self.assertIn(Path.cwd().parent, local)

    def test_http_console_entry_reads_env_before_transport_configuration(self):
        from linkeemem import http_server

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text(
                "LINKEE_HTTP_HOST=127.0.0.2\nLINKEE_HTTP_PORT=9876\n"
                "LINKEE_MCP_TOKEN=fixture-token-0123456789\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True), patch(
                "linkeemem.paths.product_root", return_value=root
            ), patch.object(http_server, "build_app"), patch.object(
                http_server, "HttpTransport"
            ) as transport, patch.object(http_server, "serve") as serve:
                http_server.main()
                self.assertEqual(serve.call_args.args[1:], ("127.0.0.2", 9876))
                self.assertEqual(transport.call_args.args[1], "fixture-token-0123456789")
                self.assertEqual(os.environ["LINKEE_REMOTE"], "1")


if __name__ == "__main__":
    unittest.main()
