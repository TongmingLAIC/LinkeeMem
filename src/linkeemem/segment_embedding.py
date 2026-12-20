"""产品层提供片段嵌入服务。沿用显式配置的记忆向量服务，不借用对话模型的配置。"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from .core.embedding import SegmentProvider
from .engine.capabilities.embedding.factory import build_memory_embedding
from .engine.capabilities.memory.providers.sqlite_store import embed_timeout
from .engine.config import Settings
from .engine.core.protocols import EmbeddingProvider

_LOG = logging.getLogger(__name__)


class _Provider:
    def __init__(self, backend: EmbeddingProvider, batch_size: int):
        self._backend = backend
        self._batch_size = max(1, batch_size)
        self.name = backend.name
        self.model = getattr(backend, "model", None) or getattr(backend, "_model_name", "")

    @property
    def dimension(self) -> int:
        # API 服务可能在首次调用后才知道实际维度。
        return self._backend.dimension

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        from .memory_port import run_on_own_loop

        batches = max(1, (len(texts) + self._batch_size - 1) // self._batch_size)
        return run_on_own_loop(asyncio.wait_for(self._backend.embed_texts(texts), embed_timeout() * batches))

    def embed_query(self, query: str) -> list[float]:
        from .memory_port import run_on_own_loop

        return run_on_own_loop(asyncio.wait_for(self._backend.embed_query(query), embed_timeout()))


@contextmanager
def segment_provider() -> Iterator[SegmentProvider | None]:
    """未配置或工厂不可用时保留关键词索引。请求结束时释放本次 API 客户端。"""
    from .memory_port import run_on_own_loop

    backend = None
    try:
        cfg = Settings(_env_file=None).embedding
        backend = build_memory_embedding(cfg)
        provider = _Provider(backend, cfg.batch_size) if backend is not None else None
    except Exception as exc:
        # 校验错误可能含配置原文，日志只留类别。
        _LOG.warning("片段向量配置不可用，保留关键词索引 (%s)", type(exc).__name__)
        provider = None
    try:
        yield provider
    finally:
        # 清理失败不能覆盖原业务错误，也不能让已提交的操作被误判为可重试。
        try:
            close = getattr(backend, "aclose", None)
            if close is not None:
                run_on_own_loop(close())
        except Exception as exc:
            _LOG.warning("片段向量客户端关闭失败 (%s)", type(exc).__name__)
