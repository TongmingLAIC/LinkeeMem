"""MCP 配置按 Windows、macOS、Linux 选择启动命令。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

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
        self.assertEqual(server["env"]["LINKEE_PYTHON"], Path(sys.executable).resolve().as_posix())
        self.assertEqual(server["env"]["LINKEE_PROFILE"], "shared")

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
            self.assertEqual(macos["mcpServers"]["linkeemem"]["env"]["LINKEE_PYTHON"], "")

    def test_unknown_platform_is_rejected(self):
        with self.assertRaises(ValueError):
            render(Path("."), platform="freebsd")


if __name__ == "__main__":
    unittest.main()
