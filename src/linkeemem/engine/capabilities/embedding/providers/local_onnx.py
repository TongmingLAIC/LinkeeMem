"""Local ONNX embedding provider — no torch, no network.

Uses onnxruntime + tokenizers (both ship as chromadb dependencies), so a
base install can run semantic recall offline. `model` points at a directory
containing `model.onnx` (or `model_quantized.onnx`) and `tokenizer.json`
(e.g. a snapshot of Xenova/bge-small-en-v1.5).
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Sequence

from linkeemem.engine.core.errors import ConfigError
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.registry import embedding_registry

_log = get_logger("embedding.local_onnx")


@embedding_registry.register("local_onnx")
class LocalOnnxEmbedding:
    name = "local_onnx"

    def __init__(
        self,
        *,
        model: str = "",
        batch_size: int = 32,
        # Accepted for interface symmetry; ignored.
        api_key: Any = None,
        api_base: Any = None,
        dimension: int | None = None,
    ) -> None:
        if not model:
            raise ConfigError("local_onnx embedding requires model=<directory with model.onnx + tokenizer.json>")
        root = Path(model).expanduser()
        onnx_path = root / "model.onnx"
        if not onnx_path.exists():
            onnx_path = root / "model_quantized.onnx"
        tok_path = root / "tokenizer.json"
        if not onnx_path.exists() or not tok_path.exists():
            raise ConfigError(
                f"local_onnx embedding: {root} must contain model.onnx (or model_quantized.onnx) and tokenizer.json"
            )
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:  # pragma: no cover
            raise ConfigError("local_onnx requires onnxruntime and tokenizers") from exc

        self._tok = Tokenizer.from_file(str(tok_path))
        self._tok.no_padding()
        self._rt = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
        inp = self._rt.get_inputs()[0]
        self._input_name = inp.name
        max_len = inp.shape[1] if len(inp.shape) > 1 and isinstance(inp.shape[1], int) else 512
        self._tok.enable_truncation(max_length=min(max_len, 512))
        out_shape = self._rt.get_outputs()[0].shape  # [batch, seq, dim] or [batch, dim]
        self.dimension = dimension or int(out_shape[-1] or 384)
        self._batch = max(batch_size, 1)
        # BGE-family models are trained with this prefix on the query side.
        self._query_prefix = ""
        try:
            cfg_text = (root / "config.json").read_text(encoding="utf-8")
            if "bge" in cfg_text.lower():
                self._query_prefix = "Represent this sentence for searching relevant passages: "
        except OSError:
            pass
        _log.info("local_onnx_embedding_loaded", extra={"model": str(onnx_path), "dim": self.dimension})

    def _encode_sync(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self._batch):
            chunk = [t if t.strip() else " " for t in texts[i : i + self._batch]]
            enc = self._tok.encode_batch(chunk)
            ids = [e.ids for e in enc]
            mask = [e.attention_mask for e in enc]
            import numpy as np

            maxlen = max(len(x) for x in ids)
            pad = self._tok.token_to_id("[PAD]") or 0
            ids_np = np.full((len(ids), maxlen), pad, dtype=np.int64)
            mask_np = np.zeros((len(ids), maxlen), dtype=np.int64)
            for r, (row_ids, row_mask) in enumerate(zip(ids, mask)):
                ids_np[r, : len(row_ids)] = row_ids
                mask_np[r, : len(row_mask)] = row_mask
            feeds = {
                self._input_name: ids_np,
                "attention_mask": mask_np,
            }
            input_names = {i2.name for i2 in self._rt.get_inputs()}
            if "token_type_ids" in input_names:
                feeds["token_type_ids"] = np.zeros_like(ids_np)
            feeds = {k: v for k, v in feeds.items() if k in input_names}
            logits = self._rt.run(None, feeds)[0]
            vecs = np.asarray(logits, dtype="float32")
            if vecs.ndim == 3:  # token embeddings -> mean pool with mask
                mask_f = mask_np[:, :, None].astype("float32")
                summed = (vecs * mask_f).sum(axis=1)
                counts = np.clip(mask_f.sum(axis=1), 1e-9, None)
                vecs = summed / counts
            vecs = vecs / np.clip(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9, None)
            out.extend(v.tolist() for v in vecs)
        return out

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        return await asyncio.to_thread(self._encode_sync, list(texts))

    async def embed_query(self, query: str) -> list[float]:
        vecs = await self.embed_texts([self._query_prefix + query])
        return vecs[0]
