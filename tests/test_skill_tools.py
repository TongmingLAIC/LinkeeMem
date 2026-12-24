"""The skill file and the integration guides are what agents and integrators follow, so the tools
they name have to be the real ones.

The skill named three tools that do not exist, offered file-reading tools on the cloud entry where
they are hidden, and never said that document, table, graph and other tools need an operation id.
The two guides repeated the wrong names.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

FILES = (
    ROOT / "skills" / "linkeemem" / "SKILL.md",
    ROOT / "docs" / "开发者同步说明.md",
    ROOT / "docs" / "操作系统对接说明.md",
)
TOOL_PREFIXES = (
    "memory_", "evolution_", "dream_", "shortcut_", "kb_", "db_", "graph_", "skill_",
    "operation_", "workspace_", "build_", "raw_file_",
)
# The families described as needing an operation. If another family starts needing one, the
# sentence in the skill has to change with it.
OPERATED_FAMILIES = ("kb_", "db_", "graph_", "skill_", "build_", "workspace_", "raw_file_", "operation_close")
# Tool-shaped names that are parameters, not tools.
PARAMETERS = {"operation_id"}
# Tools of other systems that the guide names on purpose, as ones that should not trigger
# experience generation.
FOREIGN_TOOLS = {"skill_workshop"}


def tools_in(text: str) -> set[str]:
    return {
        token for token in re.findall(r"`([a-z0-9_]+)`", text)
        if token.startswith(TOOL_PREFIXES) and token not in PARAMETERS and token not in FOREIGN_TOOLS
    }


class SkillToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The real tool list, once for local stdio and once for the cloud entry. Nothing of a
        # developer's .env may reach this app, and the data goes to a throw-away directory.
        from linkeemem.server import build_app, current_remote

        cls.local_tools = {}
        cls.cloud = set()
        for mode in ("legacy", "core"):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                    mock.patch("linkeemem.paths.load_dotenv", return_value=False), \
                    mock.patch.dict(os.environ, {"LINKEE_DATA_ROOT": f"{tmp}/memory", "SKILL_EVOLUTION_DATA_DIR": f"{tmp}/evolution", "LINKEE_CORE": mode}):
                app = build_app()
                try:
                    for tool in app.tool_definitions():
                        cls.local_tools.setdefault(tool["name"], tool)
                    token = current_remote.set(True)
                    try:
                        cls.cloud |= {tool["name"] for tool in app.tool_definitions()}
                    finally:
                        current_remote.reset(token)
                finally:
                    app.evolution.close()
        cls.texts = {path: path.read_text(encoding="utf-8") for path in FILES}

    def test_every_tool_these_documents_name_exists(self):
        for path, text in self.texts.items():
            with self.subTest(document=path.name):
                self.assertEqual(sorted(tools_in(text) - set(self.local_tools)), [])

    def test_tools_hidden_on_the_cloud_entry_are_marked_as_local(self):
        hidden = set(self.local_tools) - self.cloud
        self.assertTrue(hidden)
        for path, text in self.texts.items():
            for number, line in enumerate(text.splitlines(), start=1):
                for tool in tools_in(line) & hidden:
                    with self.subTest(document=path.name, line=number, tool=tool):
                        self.assertIn("本地", line)

    def test_the_skill_explains_what_needs_an_operation(self):
        needing = {
            name for name, tool in self.local_tools.items()
            if "operation_id" in (tool.get("inputSchema") or {}).get("required", [])
        }
        self.assertTrue(needing)
        outside = sorted(name for name in needing if not name.startswith(OPERATED_FAMILIES))
        self.assertEqual(outside, [], "another tool family now needs an operation: update the skill")
        skill = self.texts[FILES[0]]
        for word in ("operation_begin", "operation_close", "operation_id"):
            self.assertIn(word, skill)

    def test_no_sentence_is_repeated(self):
        # Table rows, separators and lines inside code examples legitimately repeat;
        # a sentence that appears twice is a leftover.
        prose = [
            line for line in self.texts[FILES[0]].splitlines()
            if len(line) > 20 and not line.startswith((" ", "\t", "|", "#", "```"))
        ]
        self.assertEqual(len(prose), len(set(prose)))


if __name__ == "__main__":
    unittest.main()
