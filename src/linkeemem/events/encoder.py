"""把 LinKeeMem 的嵌入模型交给事件记忆的引擎用。"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Sequence

from linkeemem.events.engine.model_service import normalized_vector


class ProviderEncoder:
    """引擎要的编码器：encode(list[str]) -> list[list[float]]。

    LinKeeMem 的嵌入模型按批异步计算，引擎是同步的，还会从自己的线程池里
    并发调用。这里直接用模型的同步实现，一批一批算；调用之间排队，模型不会被
    几条线程同时抢着用。
    """

    def __init__(self, provider: Any, *, batch_size: int = 32) -> None:
        self._provider = provider
        self._batch = max(1, int(batch_size))
        self._lock = threading.Lock()
        self.calls = 0
        self.dimension = int(getattr(provider, "dimension", 0) or 0)
        # 与记忆条目的向量用的是同一个模型标识，一个库据此认出自己的向量。
        self.model = str(getattr(provider, "model", "") or type(provider).__name__)

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        texts = list(texts)
        if not texts:
            return []
        vectors: list[list[float]] = []
        with self._lock:
            for start in range(0, len(texts), self._batch):
                vectors.extend(self._embed(texts[start : start + self._batch]))
                self.calls += 1
        if len(vectors) != len(texts):
            raise ValueError(f"嵌入模型返回了 {len(vectors)} 条向量，应为 {len(texts)} 条")
        width = len(vectors[0])
        if not width or any(len(vector) != width for vector in vectors):
            raise ValueError("嵌入模型返回的向量维度不一致")
        if self.dimension and width != self.dimension:
            raise ValueError(f"嵌入模型返回的向量是 {width} 维，应为 {self.dimension} 维")
        self.dimension = width
        return [normalized_vector(vector) for vector in vectors]

    def _embed(self, batch: list[str]) -> list[list[float]]:
        sync = getattr(self._provider, "_encode_sync", None)
        if callable(sync):
            return [list(map(float, vector)) for vector in sync(batch)]
        # 没有同步实现的模型：在这条线程上现起一个事件循环跑异步接口。库线程和
        # 引擎的线程池里都没有正在运行的事件循环，asyncio.run 可以用。
        return [list(map(float, vector)) for vector in asyncio.run(self._provider.embed_texts(batch))]
