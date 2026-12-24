"""Regression checks through a fresh MCP process and a local embedding endpoint."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
from jsonschema import validate
from mcp import Client, Implementation, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.engine.capabilities.kb.service import KBService
from linkeemem.engine.config import RetrievalConfig
from linkeemem.engine.core.errors import ConfigError


class DimensionRegressions(unittest.IsolatedAsyncioTestCase):
    async def test_actual_dimension_and_model_changes_are_still_rejected(self):
        for expected, stored, provider_dim, actual_dim in (
            ({"dimension": 0}, {"dimension": 3}, 0, 4),
            ({"dimension": 4}, {"dimension": 3}, 4, 4),
            ({"embedding_model": "new"}, {"embedding_model": "old"}, 3, 3),
        ):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "manifest.json"
                path.write_text(json.dumps(stored))
                retriever = SimpleNamespace(aretrieve=AsyncMock(return_value=[]))
                embedding = SimpleNamespace(dimension=provider_dim, embed_query=AsyncMock(return_value=[1.0] * actual_dim))
                service = KBService(
                    embedding=embedding, vector_store=SimpleNamespace(), retriever=retriever,
                    data_dir=Path(directory), retrieval_cfg=RetrievalConfig(),
                    manifest_path=path, manifest_base=expected,
                )
                with self.assertRaises(ConfigError):
                    await service.search("query")
                retriever.aretrieve.assert_not_awaited()


class EmbeddingsHandler(BaseHTTPRequestHandler):
    dimension = 3

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/embeddings":
            self.send_error(404)
            return
        data = [{"index": i, "embedding": [1.0] * self.dimension}
                for i, _ in enumerate(body["input"])]
        encoded = json.dumps({"data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_):
        pass


class MCPRegressions(unittest.TestCase):
    def test_schema_unknown_dimension_delete_and_frozen_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            endpoint = ThreadingHTTPServer(("127.0.0.1", 0), EmbeddingsHandler)
            thread = threading.Thread(target=endpoint.serve_forever, daemon=True)
            thread.start()
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("LINKEE", "SKILL_EVOLUTION"))}
            env.update({
                "PYTHONPATH": str(ROOT / "src"),
                "LINKEE_PROFILE": "regression",
                "LINKEE_CORE": "legacy",
                "LINKEE_DATA_ROOT": str(root / "memory"),
                "SKILL_EVOLUTION_DATA_DIR": str(root / "evolution"),
                "LINKEE_LLM_BASE_URL": "", "LINKEE_LLM_API_KEY": "", "LINKEE_LLM_MODEL": "",
                "LINKEE__EMBEDDING__PROVIDER": "openai_compatible",
                "LINKEE__EMBEDDING__API_BASE": f"http://127.0.0.1:{endpoint.server_port}/v1",
                "LINKEE__EMBEDDING__API_KEY": "",
                "LINKEE__EMBEDDING__MODEL": "unknown-regression-model",
                "LINKEE__EMBEDDING__DIMENSION": "0",
                "LINKEE__RETRIEVAL__STRATEGY": "simple",
                # 这里只测回归；stdio 进程顺带开的本机页面在 test_local_console.py 里测。
                "LINKEE_LOCAL_CONSOLE": "0",
            })
            params = StdioServerParameters(
                command=sys.executable, args=[str(ROOT / "scripts/run_mcp.py")], cwd=root, env=env,
            )

            async def exercise():
                with anyio.fail_after(90):
                    async with Client(params, client_info=Implementation(name="Regression", version="1")) as client:
                        async def call(name, args):
                            result = await client.call_tool(name, args)
                            self.assertFalse(result.is_error, (name, result.content))
                            data = result.structured_content
                            for receipt in data.get("results", []):
                                if "status" in receipt:
                                    self.assertNotEqual(receipt["status"], "failed", receipt)
                            return data

                        definitions = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
                        messages = [{"role": "user", "content": "Temporary regression check."}]
                        for name in ("evolution_ingest", "evolution_run"):
                            args = {"sessionKey": name, "messages": messages}
                            validate(args, definitions[name])
                            self.assertEqual(definitions[name]["properties"]["messages"]["items"]["type"], "object")
                            await call(name, args)

                        opened = await call("operation_begin", {"mode": "write", "pin_workspace": False})
                        op = {"operation_id": opened["operation_id"]}
                        profile = root / "memory/data/profiles/regression"
                        await call("kb_add_text", {**op, "text": "alpha sentinel", "source": "alpha.md"})
                        await call("kb_add_text", {**op, "text": "beta sentinel", "source": "beta.md"})
                        self.assertEqual((await call("kb_count", op))["chunks"], 2)
                        # Each tool rebuilds the KB provider, so dimension starts at zero again.
                        hits = await call("kb_search", {**op, "query": "sentinel", "top_k": 10})
                        self.assertEqual(hits["count"], 2)
                        deleted = await call("kb_delete_file", {**op, "path": str(profile / "notes/alpha.md")})
                        self.assertEqual(deleted["results"][0]["details"]["chunks_deleted"], 1)
                        self.assertEqual((await call("kb_count", op))["chunks"], 1)
                        self.assertFalse((profile / "notes/alpha.md").exists())
                        hits = await call("kb_search", {**op, "query": "beta sentinel"})
                        self.assertEqual(hits["count"], 1)
                        self.assertEqual(hits["results"][0]["text"], "beta sentinel")

                        # Absolute source metadata from direct file ingestion is
                        # removed too, without deleting the unrelated beta note.
                        uploaded = profile / "uploads/direct.md"
                        uploaded.parent.mkdir(parents=True, exist_ok=True)
                        uploaded.write_text("direct sentinel")
                        await call("kb_add_file", {**op, "path": str(uploaded), "copy_to_profile": False})
                        self.assertEqual((await call("kb_count", op))["chunks"], 2)
                        deleted = await call("kb_delete_file", {**op, "path": str(uploaded)})
                        self.assertEqual(deleted["results"][0]["details"]["chunks_deleted"], 1)
                        self.assertEqual((await call("kb_count", op))["chunks"], 1)

                        build = await call("build_start", {**op, "path": str(profile / "notes")})
                        build_args = {**op, "build_id": build["build_id"]}
                        await call("build_freeze", build_args)
                        self.assertTrue((await call("build_verify", build_args))["ok"])
                        exported = await call("build_export", {**build_args, "output_path": str(root / "export")})
                        self.assertGreater(exported["artifacts_exported"], 0)
                        (profile / "notes/beta.md").write_text("tampered\n")
                        changed = await call("build_verify", build_args)
                        self.assertFalse(changed["ok"])
                        self.assertIn("profile/notes/beta.md", changed["changed"])
                        rejected = await client.call_tool("build_export", {**build_args, "output_path": str(root / "bad-export")})
                        self.assertTrue(rejected.is_error)
                        await call("operation_close", op)
            try:
                anyio.run(exercise)
            finally:
                endpoint.shutdown()
                endpoint.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
