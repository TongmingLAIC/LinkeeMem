# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""Local ONNX embedding provider — no network, no key, no torch.

Runs a model in-process with onnxruntime and tokenizers, so semantic recall
works offline on a base install (both libraries come with chromadb). `model`
is a directory holding `model.onnx` (or `model_quantized.onnx`) and
`tokenizer.json`. Loading takes seconds, so the factory builds one provider
per model for the whole process; it keeps no per-request state.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from linkeemem.engine.core.errors import ConfigError
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.registry import embedding_registry

_log = get_logger("embedding.local_onnx")

# BGE models were trained with this instruction in front of a query.
_BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

_MAX_TOKENS = 512


@embedding_registry.register("local_onnx")
class LocalOnnxEmbedding:
    """Embed with an ONNX model on the CPU."""

    name = "local_onnx"

    def __init__(
        self,
        *,
        model: str = "",
        batch_size: int = 32,
        dimension: int | None = None,
        # Accepted for interface symmetry with the remote providers.
        api_key: Any = None,
        api_base: Any = None,
    ) -> None:
        if not model:
            raise ConfigError(
                "local_onnx embedding requires model=<directory with model.onnx and tokenizer.json>"
            )
        root = Path(model).expanduser()
        if not root.is_dir():
            raise ConfigError(f"local_onnx embedding: model directory not found: {root}")
        onnx_path = next(
            (root / name for name in ("model.onnx", "model_quantized.onnx") if (root / name).is_file()),
            None,
        )
        tok_path = root / "tokenizer.json"
        if onnx_path is None or not tok_path.is_file():
            raise ConfigError(
                f"local_onnx embedding: {root} must contain "
                "model.onnx (or model_quantized.onnx) and tokenizer.json"
            )
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise ConfigError(
                "local_onnx embedding requires the onnxruntime and tokenizers packages "
                "(both come with chromadb)"
            ) from exc

        self._tok = Tokenizer.from_file(str(tok_path))
        self._tok.no_padding()
        self._rt = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
        inputs = self._rt.get_inputs()
        self._input_names = {item.name for item in inputs}
        self._input_name = "input_ids" if "input_ids" in self._input_names else inputs[0].name
        length = inputs[0].shape[1] if len(inputs[0].shape) > 1 else _MAX_TOKENS
        self._tok.enable_truncation(max_length=min(length, _MAX_TOKENS) if isinstance(length, int) else _MAX_TOKENS)
        self._pad_id = self._tok.token_to_id("[PAD]") or 0
        self._batch = max(int(batch_size), 1)

        # One real call tells the output size and loads the model now rather
        # than during the first save or recall.
        probe = self._encode_sync(["dimension"])[0]
        if dimension and int(dimension) != len(probe):
            _log.warning(
                "local_onnx_dimension_mismatch", extra={"configured": dimension, "actual": len(probe)}
            )
        self.dimension = len(probe)
        self._model = f"{root.name}@{onnx_path.stat().st_size}"
        self._query_prefix = ""
        try:
            if "bge" in (root / "config.json").read_text(encoding="utf-8").lower():
                self._query_prefix = _BGE_QUERY_PREFIX
        except OSError:
            pass
        _log.info("local_onnx_embedding_loaded", extra={"model": str(onnx_path), "dim": self.dimension})

    @property
    def model(self) -> str:
        """The model directory and file size: memory only compares vectors of the same model."""
        return self._model

    def _encode_sync(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for start in range(0, len(texts), self._batch):
            # The model rejects an empty sequence, so a blank text becomes one space.
            chunk = [text if text.strip() else " " for text in texts[start : start + self._batch]]
            encoded = self._tok.encode_batch(chunk)
            length = max(len(item.ids) for item in encoded)
            ids = np.full((len(encoded), length), self._pad_id, dtype=np.int64)
            mask = np.zeros((len(encoded), length), dtype=np.int64)
            for row, item in enumerate(encoded):
                ids[row, : len(item.ids)] = item.ids
                mask[row, : len(item.attention_mask)] = item.attention_mask
            feeds = {self._input_name: ids, "attention_mask": mask}
            if "token_type_ids" in self._input_names:
                feeds["token_type_ids"] = np.zeros_like(ids)
            feeds = {name: value for name, value in feeds.items() if name in self._input_names}
            vectors = np.asarray(self._rt.run(None, feeds)[0], dtype=np.float32)
            if vectors.ndim == 3:  # one vector per token -> masked mean, one per text
                weights = mask[:, :, None].astype(np.float32)
                vectors = (vectors * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
            vectors /= np.clip(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9, None)
            out.extend(vector.tolist() for vector in vectors)
        return out

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        return await asyncio.to_thread(self._encode_sync, list(texts))

    async def embed_query(self, query: str) -> list[float]:
        return (await self.embed_texts([self._query_prefix + query]))[0]

    async def aclose(self) -> None:
        """Releases nothing: one provider serves every request until the process exits."""
