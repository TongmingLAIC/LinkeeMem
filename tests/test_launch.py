"""MCP 配置按 Windows、macOS、Linux 选择启动命令。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.launch import PROJECT_TOKEN, mcp_config, render


class LaunchTests(unittest.TestCase):
    def test_windows_uses_powershell(self):
        config = mcp_config(Path("/proj"), "win32", real=False)
        server = config["mcpServers"]["linkeemem"]
        self.assertEqual(server["command"], "powershell.exe")
        self.assertEqual(server["args"][-1], f"{PROJECT_TOKEN}/scripts/run_mcp.ps1")

    def test_unix_uses_bash(self):
        for platform in ("linux", "darwin"):
            config = mcp_config(Path("/proj"), platform, real=False)
            server = config["mcpServers"]["linkeemem"]
            self.assertEqual(server["command"], "bash")
            self.assertEqual(server["args"], [f"{PROJECT_TOKEN}/scripts/run_mcp.sh"])

    def test_real_path_uses_this_checkout(self):
        root = Path(__file__).resolve().parents[1]
        config = mcp_config(root, "linux", real=True, python=sys.executable)
        server = config["mcpServers"]["linkeemem"]
        self.assertEqual(server["args"], [(root / "scripts" / "run_mcp.sh").resolve().as_posix()])
        self.assertEqual(config["mcpServers"]["linkeemem"]["env"]["LINKEE_PYTHON"], Path(sys.executable).resolve().as_posix())

    def test_render_keeps_other_systems_as_templates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            written = render(root, platform="win32", python=sys.executable)
            active = json.loads(written["active"].read_text(encoding="utf-8"))
            windows = json.loads(written["windows"].read_text(encoding="utf-8"))
            macos = json.loads(written["macos"].read_text(encoding="utf-8"))
            linux = json.loads(written["linux"].read_text(encoding="utf-8"))
            self.assertEqual(active["mcpServers"]["linkeemem"]["command"], "powershell.exe")
            self.assertTrue(active["mcpServers"]["linkeemem"]["args"][-1].endswith("/scripts/run_mcp.ps1"))
            self.assertNotIn(PROJECT_TOKEN, active["mcpServers"]["linkeemem"]["args"][-1])
            self.assertEqual(windows["mcpServers"]["linkeemem"]["args"][-1], f"{PROJECT_TOKEN}/scripts/run_mcp.ps1")
            self.assertEqual(macos["mcpServers"]["linkeemem"]["args"], [f"{PROJECT_TOKEN}/scripts/run_mcp.sh"])
            self.assertEqual(linux["mcpServers"]["linkeemem"]["command"], "bash")
            self.assertNotIn("LINKEE_PYTHON", macos["mcpServers"]["linkeemem"]["env"])

    def test_generated_config_leaves_settings_to_the_env_file(self):
        # An empty or fixed value here would win over .env: process variables take precedence,
        # empty strings included, so a model set in .env must not be overridden by the client config.
        with tempfile.TemporaryDirectory() as directory:
            written = render(Path(directory), platform="linux", python=sys.executable)
            for name, path in written.items():
                env = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["linkeemem"]["env"]
                with self.subTest(file=name):
                    self.assertEqual({key: value for key, value in env.items() if not value}, {})
                    self.assertFalse({key for key in env if key.startswith("LINKEE_LLM") or key == "LINKEE_PROFILE"})
                    self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
                    self.assertEqual(env["LINKEE_DEFAULT_TOOL_PROFILE"], "compact")
                    self.assertNotIn("LINKEE_TOOL_PROFILE", env)
                    self.assertEqual("LINKEE_PYTHON" in env, name == "active")

    def test_render_preserves_custom_local_config_even_after_a_platform_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "integrations" / "mcp.json"
            path.parent.mkdir()
            original = b'{"mcpServers":{"linkeemem":{"command":"local","env":{"LINKEE_TOOL_PROFILE":"full"}}}}\r\n'
            path.write_bytes(original)
            written = render(root, platform="linux")
            self.assertEqual(written["active"].read_bytes(), original)
            self.assertTrue(written["windows"].exists())

    def test_generated_config_defaults_to_compact_and_respects_feature_and_profile_overrides(self):
        from test_linkeemem import build

        with tempfile.TemporaryDirectory() as directory:
            path = render(Path(directory))["active"]
            env = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["linkeemem"]["env"]
            with mock.patch.dict(os.environ, env):
                os.environ.pop("LINKEE_RECORDS", None)
                os.environ.pop("LINKEE_TOOL_PROFILE", None)
                app, _ = build(directory)
                try:
                    names = {tool["name"] for tool in app.tool_definitions()}
                    self.assertTrue({"records_search", "session_checkpoint", "event_read", "memory_forget_topic"} <= names)
                    self.assertNotIn("conflict_list", names)
                    self.assertNotIn("records_ingest", names)
                    os.environ["LINKEE_RECORDS"] = "0"
                    self.assertEqual({t["name"] for t in app.tool_definitions()},
                                     names - {"records_search", "event_read"})
                    os.environ["LINKEE_RECORDS"] = "1"
                    self.assertEqual({t["name"] for t in app.tool_definitions()}, names)
                    os.environ["LINKEE_TOOL_PROFILE"] = "full"
                    self.assertIn("conflict_list", {tool["name"] for tool in app.tool_definitions()})
                finally:
                    app.close()
                    app.evolution.close()

    def test_unknown_platform_is_rejected(self):
        with self.assertRaises(ValueError):
            render(Path("."), platform="freebsd")


if __name__ == "__main__":
    unittest.main()
