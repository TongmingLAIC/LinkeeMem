import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from test_linkeemem import build
from linkeemem.auth import ROLE_SCOPES


class ShortcutInvokeTests(unittest.TestCase):
    def test_concurrent_use_and_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app, _ = build(directory)
            try:
                first = app.call_tool("shortcut_create", {"description": "检查发布"})["id"]
                app.call_tool("shortcut_create", {"description": "交付清单"})
                with ThreadPoolExecutor(8) as pool:
                    calls = list(pool.map(lambda _: app.call_tool("shortcut_invoke", {"id": first}), range(16)))
                self.assertEqual(sorted(x["clickCount"] for x in calls), list(range(1, 17)))
                self.assertEqual(calls[0]["content"], "检查发布")
                self.assertEqual(app.call_tool("shortcut_list", {})["items"][0]["id"], first)
                self.assertEqual({r for r, scopes in ROLE_SCOPES.items() if "shortcut_invoke" in scopes},
                                 {"member", "admin"})
                with self.assertRaises(ValueError):
                    app.call_tool("shortcut_invoke", {"id": "missing"})
            finally:
                app.evolution.close()
