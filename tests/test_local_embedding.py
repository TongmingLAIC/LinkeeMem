"""Local ONNX embedding: the provider, sharing it across calls, wrong settings, and recall through the real entry."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import zlib
from contextlib import closing
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.engine.capabilities.embedding import factory
from linkeemem.engine.capabilities.embedding.factory import (
    UnavailableEmbedding,
    build_embedding,
    build_memory_embedding,
    build_plane_embedding,
)
from linkeemem.engine.capabilities.embedding.providers.local_onnx import LocalOnnxEmbedding
from linkeemem.engine.capabilities.memory import build_memory_service
from linkeemem.engine.capabilities.memory.providers.sqlite_store import SQLiteMemoryStore
from linkeemem.engine.config import EmbeddingConfig
from linkeemem.engine.core.errors import CapabilityError
from linkeemem.engine.core.registry import embedding_registry
from linkeemem.engine.mcp import load_settings
from linkeemem.engine.runtime import assemble_data_plane

DIM = 4096


class _Encoded:
    def __init__(self, ids: list[int]) -> None:
        self.ids = ids
        self.attention_mask = [1] * len(ids)


class _FakeTokenizer:
    """One token per character, so the model sees characters but never text."""

    loads = 0

    def __init__(self, path: str) -> None:
        self.path = path
        self.max_length = None

    @classmethod
    def from_file(cls, path: str) -> "_FakeTokenizer":
        cls.loads += 1
        return cls(path)

    def no_padding(self) -> None:
        pass

    def enable_truncation(self, max_length: int) -> None:
        self.max_length = max_length

    def token_to_id(self, token: str) -> None:
        return None

    def encode(self, text: str) -> _Encoded:
        return _Encoded([1 + zlib.crc32(char.encode("utf-8")) % 100000 for char in text] or [0])

    def encode_batch(self, texts: list[str]) -> list[_Encoded]:
        return [self.encode(text) for text in texts]


class _Tensor:
    def __init__(self, name: str, shape: list) -> None:
        self.name = name
        self.shape = shape


class _FakeSession:
    """Each token becomes a one-hot vector; padded positions carry noise the provider must ignore."""

    runs = 0
    feeds: set[str] = set()
    with_token_types = True

    def __init__(self, path: str, providers=None) -> None:
        self.path = path

    def get_inputs(self) -> list[_Tensor]:
        inputs = [_Tensor("input_ids", ["batch_size", "sequence_length"]),
                  _Tensor("attention_mask", ["batch_size", "sequence_length"])]
        if type(self).with_token_types:
            inputs.append(_Tensor("token_type_ids", ["batch_size", "sequence_length"]))
        return inputs

    def get_outputs(self) -> list[_Tensor]:
        return [_Tensor("last_hidden_state", ["batch_size", "sequence_length", "hidden"])]

    def run(self, names, feeds: dict) -> list[np.ndarray]:
        type(self).feeds = set(feeds)
        type(self).runs += 1
        ids, mask = feeds["input_ids"], feeds["attention_mask"]
        out = np.full(ids.shape + (DIM,), 7.0, dtype=np.float32)
        for (row, col), token in np.ndenumerate(ids):
            if mask[row, col]:
                out[row, col] = 0.0
                out[row, col, int(token) % DIM] = 1.0
        return [out]


def fake_libraries() -> dict[str, types.ModuleType]:
    onnxruntime = types.ModuleType("onnxruntime")
    onnxruntime.InferenceSession = _FakeSession
    tokenizers = types.ModuleType("tokenizers")
    tokenizers.Tokenizer = _FakeTokenizer
    return {"onnxruntime": onnxruntime, "tokenizers": tokenizers}


def make_model(root: Path) -> Path:
    """A directory that looks like a model to everything but the (faked) model libraries."""
    root.mkdir(parents=True)
    (root / "model_quantized.onnx").write_bytes(b"\x00" * 64)
    (root / "tokenizer.json").write_text("{}", encoding="utf-8")
    return root


def run(coro):
    return asyncio.run(coro)


def load_script():
    script = Path(__file__).resolve().parents[1] / "scripts" / "backfill_memory_vectors.py"
    spec = importlib.util.spec_from_file_location("backfill_memory_vectors", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, script


class _FakeModelCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.model_dir = make_model(self.root / "onnx_model")
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(sys.modules, fake_libraries()))
        self.reset()

    def tearDown(self):
        self.reset()
        self._tmp.cleanup()

    @staticmethod
    def reset():
        factory._shared.clear()
        factory._reported.clear()
        _FakeTokenizer.loads = 0
        _FakeSession.runs = 0
        _FakeSession.with_token_types = True

    def use_clean_environment(self, stack: contextlib.ExitStack) -> None:
        """Deployment .env files and variables must not leak into a test."""
        from linkeemem.engine.config import Settings as EngineSettings

        stack.enter_context(mock.patch.dict(os.environ, {}))
        stack.enter_context(mock.patch("linkeemem.paths.load_dotenv", return_value=False))
        stack.enter_context(mock.patch.dict(EngineSettings.model_config, {"env_file": None}))
        for name in list(os.environ):
            if name.startswith(("LINKEE__EMBEDDING__", "LINKEE__LLM__")):
                os.environ.pop(name)


class LocalEmbeddingTests(_FakeModelCase):
    def local(self, **overrides) -> EmbeddingConfig:
        return EmbeddingConfig(**{"provider": "local_onnx", "model": str(self.model_dir), **overrides})

    def test_local_model_is_a_registered_choice(self):
        self.assertIn("local_onnx", embedding_registry)
        embedding = build_memory_embedding(self.local())
        self.assertIsInstance(embedding, LocalOnnxEmbedding)
        self.assertEqual(embedding.dimension, DIM)
        self.assertEqual(embedding.model, "onnx_model@64")

    def test_nothing_configured_still_means_no_vectors(self):
        self.assertIsNone(build_memory_embedding(EmbeddingConfig()))
        self.assertIsNone(build_memory_embedding(EmbeddingConfig(provider="openai_compatible", model="x")))
        # A remote provider is chosen by its address instead.
        self.assertIsNotNone(
            build_memory_embedding(EmbeddingConfig(api_base="https://example.invalid/v1", model="x"))
        )
        self.assertEqual(_FakeTokenizer.loads, 0)

    def test_an_empty_provider_means_no_vectors_and_is_not_reported(self):
        # A client may define the setting as an empty string; that is not a provider to warn about.
        with self.assertNoLogs("linkeemem.embedding.factory", level="WARNING"):
            self.assertIsNone(build_memory_embedding(EmbeddingConfig(provider="")))
            self.assertIsNone(build_memory_embedding(EmbeddingConfig(provider="  ")))
        unknown = f"no_such_provider_{time.time_ns()}"
        with self.assertLogs("linkeemem.embedding.factory", level="WARNING") as shown:
            self.assertIsNone(build_memory_embedding(EmbeddingConfig(provider=unknown)))
        self.assertIn("unknown embedding provider", "\n".join(shown.output))

    def test_one_provider_serves_every_call_and_survives_closing(self):
        first = build_memory_embedding(self.local())
        self.assertIs(first, build_memory_embedding(self.local()))
        self.assertEqual(_FakeTokenizer.loads, 1)
        # Each call closes its data plane; that must not disable the shared model.
        store = SQLiteMemoryStore(db_path=self.root / "memory.db", embedding=first)
        run(store.aclose())
        self.assertEqual(len(run(first.embed_query("李四"))), DIM)

    def test_another_model_directory_is_another_provider(self):
        make_model(self.root / "second_model")
        other = build_memory_embedding(self.local(model=str(self.root / "second_model")))
        self.assertIsNot(other, build_memory_embedding(self.local()))
        self.assertEqual(other.model, "second_model@64")
        written_differently = self.local(model=str(self.root / "." / "onnx_model"))
        self.assertIs(build_memory_embedding(written_differently), build_memory_embedding(self.local()))

    def test_wrong_directory_or_missing_file_means_no_vectors(self):
        self.assertIsNone(build_memory_embedding(self.local(model=str(self.root / "nowhere"))))
        self.assertIsNone(build_memory_embedding(self.local(model="")))
        self.assertIsNone(build_memory_embedding(EmbeddingConfig(provider="local_onnx")))
        (self.model_dir / "tokenizer.json").unlink()
        self.assertIsNone(build_memory_embedding(self.local()))
        self.assertEqual(_FakeTokenizer.loads, 0)

    def test_missing_libraries_mean_no_vectors(self):
        with mock.patch.dict(sys.modules, {"onnxruntime": None}):
            self.assertIsNone(build_memory_embedding(self.local()))

    def test_a_misspelled_provider_name_means_no_vectors_and_says_which_exist(self):
        with self.assertLogs("linkeemem.embedding.factory", level="WARNING") as logs:
            self.assertIsNone(build_memory_embedding(self.local(provider="local-onx")))
        # The reason is in the message, so it shows even without the JSON log formatter.
        self.assertIn("local-onx", logs.output[0])
        self.assertIn("local_onnx", logs.output[0])
        self.assertIn("keywords only", logs.output[0])

    def test_a_broken_setting_is_reported_once_not_on_every_call(self):
        with self.assertLogs("linkeemem.embedding.factory", level="WARNING") as logs:
            for _ in range(3):
                self.assertIsNone(build_memory_embedding(self.local(model=str(self.root / "nowhere"))))
        self.assertEqual(len(logs.output), 1)

    def test_wrong_dimension_is_corrected_to_the_models(self):
        with self.assertLogs("linkeemem.embedding.local_onnx", level="WARNING") as logs:
            embedding = build_embedding(self.local(dimension=999))
        self.assertEqual(embedding.dimension, DIM)
        self.assertIn("local_onnx_dimension_mismatch", logs.output[0])

    def test_padded_positions_are_ignored_and_vectors_are_normalized(self):
        embedding = build_memory_embedding(self.local())
        alone = run(embedding.embed_texts(["ab"]))[0]
        short, _ = run(embedding.embed_texts(["ab", "abcdefg"]))
        self.assertEqual(short, alone)
        self.assertAlmostEqual(sum(x * x for x in alone), 1.0, places=5)
        self.assertEqual(run(embedding.embed_texts([])), [])
        self.assertEqual(len(run(embedding.embed_texts(["", " "]))[0]), DIM)

    def test_the_model_receives_the_inputs_it_declares(self):
        run(build_memory_embedding(self.local()).embed_query("李四"))
        self.assertEqual(_FakeSession.feeds, {"input_ids", "attention_mask", "token_type_ids"})
        factory._shared.clear()
        _FakeSession.with_token_types = False
        run(build_memory_embedding(self.local()).embed_query("李四"))
        self.assertEqual(_FakeSession.feeds, {"input_ids", "attention_mask"})

    def test_services_that_need_an_embedder_can_still_start(self):
        """A broken setting is reported when something embeds, instead of when the services are assembled."""
        embedding = build_plane_embedding(self.local(model=str(self.root / "nowhere")))
        self.assertIsInstance(embedding, UnavailableEmbedding)
        with self.assertRaises(CapabilityError) as caught:
            run(embedding.embed_texts(["李四"]))
        self.assertIn("model directory not found", str(caught.exception))
        self.assertIn("nowhere", str(caught.exception))
        self.assertIs(build_plane_embedding(self.local()), build_memory_embedding(self.local()))


class LocalVectorRecallTests(_FakeModelCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"LINKEE_RECALL_MIN_SIMILARITY": "0.1"})
        patch.start()
        self.addCleanup(patch.stop)
        self.embedding = build_memory_embedding(
            EmbeddingConfig(provider="local_onnx", model=str(self.model_dir))
        )
        self.store = SQLiteMemoryStore(db_path=self.root / "memory.db", embedding=self.embedding)

    def vectors(self) -> dict:
        with closing(sqlite3.connect(self.root / "memory.db")) as conn:
            return dict(conn.execute("SELECT id, model FROM memory_vec").fetchall())

    def test_paraphrase_is_found_by_the_local_model_and_tagged_with_it(self):
        tea = run(self.store.save("李四喜欢喝绿茶", scope="profile", profile="shared", metadata={"person": "李四"}))
        self.assertEqual(self.vectors(), {tea: "local_onnx:onnx_model@64"})
        keywords_only = SQLiteMemoryStore(db_path=self.root / "memory.db")
        self.assertEqual(run(keywords_only.recall("李四爱喝什么茶", profile="shared")), [])
        self.assertEqual([hit.id for hit in run(self.store.recall("李四爱喝什么茶", profile="shared"))], [tea])

    def test_unrelated_text_is_not_returned(self):
        run(self.store.save("李四喜欢喝绿茶", scope="profile", profile="shared"))
        self.assertEqual(run(self.store.recall("明天天气怎么样", profile="shared")), [])

    def test_service_built_without_an_embedder_uses_the_configured_local_model(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.use_clean_environment(stack)
        stack.enter_context(mock.patch.dict(os.environ, {"LINKEE_DATA_ROOT": str(self.root / "data")}))
        plain = load_settings()
        self.assertIsNone(build_memory_service(plain, llm_client=None).long_term._embedding)
        os.environ.update({"LINKEE__EMBEDDING__PROVIDER": "local_onnx",
                           "LINKEE__EMBEDDING__MODEL": str(self.model_dir)})
        local = load_settings()
        self.assertIs(
            build_memory_service(local, llm_client=None).long_term._embedding,
            build_memory_embedding(local.embedding),
        )

    def test_knowledge_base_plane_starts_with_an_unusable_model(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.use_clean_environment(stack)
        os.environ.update({"LINKEE_DATA_ROOT": str(self.root / "data"),
                           "LINKEE__EMBEDDING__PROVIDER": "local_onnx",
                           "LINKEE__EMBEDDING__MODEL": str(self.root / "nowhere")})
        plane = run(assemble_data_plane(load_settings(), enable={"kb", "memory"}))
        try:
            self.assertIsInstance(plane.services.embedding, UnavailableEmbedding)
            self.assertIsNone(plane.services.memory.long_term._embedding)
            self.assertIsNotNone(plane.services.kb)
        finally:
            run(plane.aclose())


class LocalEmbeddingServerTests(_FakeModelCase):
    """The public entry: every call assembles its own services, and the model is loaded once for all of them."""

    def start(self, **env):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.use_clean_environment(stack)
        os.environ.update({
            "LINKEE_DATA_ROOT": str(self.root / "memory"),
            "SKILL_EVOLUTION_DATA_DIR": str(self.root / "evolution"),
            "LINKEE__EMBEDDING__PROVIDER": "local_onnx",
            "LINKEE__EMBEDDING__MODEL": str(self.model_dir),
            "LINKEE_RECALL_MIN_SIMILARITY": "0.1",
            **env,
        })
        from linkeemem.server import build_app

        self.app = build_app()

    def call(self, name, arguments):
        return self.app.call_tool(name, arguments, "local-embedding-test")

    def test_local_model_enables_paraphrase_recall_and_loads_once(self):
        self.start()
        saved = self.call("memory_save", {"content": "李四喜欢喝绿茶", "person": "李四"})
        self.call("memory_save", {"content": "王五每周三下午去健身房", "person": "王五"})
        hits = self.call("memory_recall", {"query": "李四爱喝什么茶"})["results"]
        self.assertEqual([hit["id"] for hit in hits], [saved["id"]])
        self.assertEqual(_FakeTokenizer.loads, 1)
        self.assertEqual(_FakeSession.runs, 4)  # size probe, two saves, one query

    def test_remote_provider_without_an_address_stays_off(self):
        self.start(LINKEE__EMBEDDING__PROVIDER="openai")
        self.call("memory_save", {"content": "王五每周三下午去健身房", "person": "王五"})
        self.assertEqual(_FakeTokenizer.loads, 0)
        self.assertEqual(len(self.call("memory_recall", {"query": "王五健身"})["results"]), 1)

    def test_wrong_model_directory_leaves_memory_on_keywords(self):
        self.start(LINKEE__EMBEDDING__MODEL=str(self.root / "nowhere"))
        saved = self.call("memory_save", {"content": "王五每周三下午去健身房", "person": "王五"})
        self.assertTrue(saved["id"])
        hits = self.call("memory_recall", {"query": "王五健身"})["results"]
        self.assertEqual([hit["id"] for hit in hits], [saved["id"]])
        self.assertEqual(self.call("memory_recall", {"query": "李四爱喝什么茶"})["results"], [])

    def test_backfill_script_reports_the_local_model(self):
        # 回填脚本只回填旧引擎的 memory.db 向量，按旧模式建库。
        self.start(LINKEE_CORE="legacy")
        self.call("memory_save", {"content": "李四喜欢喝绿茶", "person": "李四"})
        module, script = load_script()
        out = io.StringIO()
        with mock.patch.object(sys, "argv", [str(script), "--status"]), contextlib.redirect_stdout(out):
            code = module.main()
        status = json.loads(out.getvalue())
        self.assertEqual((code, status["enabled"], status["withVector"], status["missing"]), (0, True, 1, 0))
        self.assertEqual(status["model"], "local_onnx:onnx_model@64")

    def test_backfill_script_says_how_to_configure_a_model(self):
        self.start(LINKEE__EMBEDDING__PROVIDER="openai")
        module, script = load_script()
        err = io.StringIO()
        with mock.patch.object(sys, "argv", [str(script)]), contextlib.redirect_stderr(err):
            code = module.main()
        self.assertEqual(code, 2)
        self.assertIn("local_onnx", err.getvalue())


if __name__ == "__main__":
    unittest.main()
