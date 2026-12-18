# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""Factory: EmbeddingConfig -> EmbeddingProvider instance."""
from __future__ import annotations

import os
import threading
from typing import Any, Sequence

from linkeemem.engine.config import EmbeddingConfig, LLMConfig
from linkeemem.engine.core.errors import CapabilityError
from linkeemem.engine.core.logging import get_logger
from linkeemem.engine.core.protocols import EmbeddingProvider
from linkeemem.engine.core.registry import embedding_registry

# Import providers so they register on module load.
from . import providers  # noqa: F401

_log = get_logger("embedding.factory")

# Providers that run a model in this process and need neither api_base nor a key.
LOCAL_PROVIDERS = frozenset({"local_onnx", "huggingface"})

# A data plane is assembled for every call and loading a local model takes
# seconds, so each one is built once and shared for the life of the process.
_shared: dict[tuple, EmbeddingProvider] = {}
_shared_lock = threading.Lock()
_reported: set[str] = set()


def _warn_once(event: str, summary: str, fields: dict[str, Any]) -> None:
    """Every call assembles a data plane, so a broken setting is reported once, not per call.

    The reason is part of the message: the MCP entries install no log formatter,
    and a bare event name would leave the operator to guess what is wrong.
    """
    key = f"{event}:{sorted(fields.items(), key=str)}"
    if key in _reported:
        return
    _reported.add(key)
    _log.warning(f"{event}: {summary}", extra=dict(fields))


def build_embedding(cfg: EmbeddingConfig, *, fallback_llm: LLMConfig | None = None):
    """Instantiate the embedding provider specified by `cfg`.

    If cfg.api_key / cfg.api_base aren't set but a `fallback_llm` is given
    and the provider needs credentials (openai_compatible), we reuse the
    LLM gateway credentials. This supports generic "one key, one gateway, two
    endpoints" deployments without baking environment-specific hosts into the
    library.

    A local provider is heavy to load and holds nothing for one request, so
    the same instance is returned for as long as the process runs.
    """
    kwargs: dict = {
        "model": cfg.model,
        "batch_size": cfg.batch_size,
    }
    if cfg.provider in {"openai", "openai_compatible"}:
        kwargs.update({
            "timeout_s": cfg.timeout_s,
            "connect_timeout_s": cfg.connect_timeout_s,
            "max_retries": cfg.max_retries,
            "backoff_base_s": cfg.backoff_base_s,
            "max_batch_tokens": cfg.max_batch_tokens,
        })

    api_key = cfg.api_key
    api_base = cfg.api_base
    if fallback_llm is not None:
        if api_key is None:
            api_key = fallback_llm.api_key
        if api_base is None:
            api_base = fallback_llm.api_base

    if api_key is not None:
        kwargs["api_key"] = api_key.get_secret_value() if hasattr(api_key, "get_secret_value") else api_key
    if api_base is not None:
        kwargs["api_base"] = str(api_base).rstrip("/")
    if cfg.dimension is not None:
        kwargs["dimension"] = cfg.dimension
    if cfg.provider not in LOCAL_PROVIDERS:
        return embedding_registry.create(cfg.provider, **kwargs)

    model = os.path.normcase(os.path.abspath(os.path.expanduser(str(cfg.model))))
    key = (cfg.provider, model, cfg.dimension, cfg.batch_size)
    with _shared_lock:
        if key not in _shared:
            _shared[key] = embedding_registry.create(cfg.provider, **kwargs)
        return _shared[key]


def build_memory_embedding(cfg: EmbeddingConfig) -> EmbeddingProvider | None:
    """The embedder for memory vector recall, or None when it is not configured.

    Memory uses vectors only when they were asked for: by naming a local
    provider, or by setting ``api_base`` for a remote one. Unlike
    ``build_embedding`` it never borrows the text model's gateway or key: a
    chat endpoint usually has no embedding model, and every save and recall
    would then wait on a failing request.
    """
    if not str(cfg.provider or "").strip():
        # An empty provider, as from a client that defines every setting as an empty string,
        # means none was asked for. That is keyword recall, not a setting worth reporting.
        return None
    if cfg.provider not in LOCAL_PROVIDERS:
        if cfg.api_base is None:
            if cfg.provider not in embedding_registry:
                known = embedding_registry.known()
                _warn_once(
                    "memory_embedding_unknown_provider",
                    f"memory recalls by keywords only; unknown embedding provider "
                    f"{cfg.provider!r}, choose one of {', '.join(known)}",
                    {"provider": cfg.provider, "known": known},
                )
            return None
        if cfg.api_key is None:
            cfg = cfg.model_copy(update={"api_key": ""})
    try:
        return build_embedding(cfg)
    except Exception as exc:  # noqa: BLE001 - recall still works by keywords
        _warn_once(
            "memory_embedding_unavailable",
            f"memory recalls by keywords only; {exc}",
            {"provider": cfg.provider, "err": repr(exc)},
        )
        return None


class UnavailableEmbedding:
    """Stands in for an embedder that could not be built.

    A service that needs an embedder to start can still be assembled; the
    first attempt to embed raises with the reason, and everything that does
    not embed keeps working.
    """

    name = "unavailable"
    dimension = 0

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        raise CapabilityError("embedding", self.reason)

    async def embed_query(self, query: str) -> list[float]:
        raise CapabilityError("embedding", self.reason)

    async def aclose(self) -> None:
        """Nothing is held, so there is nothing to release."""


def build_plane_embedding(cfg: EmbeddingConfig, *, fallback_llm: LLMConfig | None = None) -> EmbeddingProvider:
    """Like ``build_embedding``, but for assembling a data plane: it never raises.

    A provider that cannot be built (a misspelled name, a missing model
    directory or library) must not take every tool call down with it. It is
    replaced by one that explains the failure when something tries to embed.
    """
    if cfg.provider not in LOCAL_PROVIDERS:
        def _has_secret(value: Any) -> bool:
            if value is None:
                return False
            raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
            return bool(str(raw).strip())

        has_api_base = cfg.api_base is not None or bool(
            fallback_llm
            and fallback_llm.api_base
            and _has_secret(fallback_llm.api_key)
        )
        has_api_key = _has_secret(cfg.api_key) or bool(
            fallback_llm and _has_secret(fallback_llm.api_key)
        )
        if not has_api_base and not has_api_key:
            reason = (
                f"{cfg.provider} embedding has no api_base or api_key; "
                "keyword-only KB fallback is active"
            )
            _warn_once(
                "embedding_unavailable",
                reason,
                {"provider": cfg.provider, "err": reason},
            )
            return UnavailableEmbedding(reason)
    try:
        return build_embedding(cfg, fallback_llm=fallback_llm)
    except Exception as exc:  # noqa: BLE001 - embedding is optional for everything but search
        _warn_once(
            "embedding_unavailable",
            f"nothing can be embedded until the embedding setting is fixed; {exc}",
            {"provider": cfg.provider, "err": repr(exc)},
        )
        return UnavailableEmbedding(f"{cfg.provider} embedding is unavailable: {exc}")


__all__ = [
    "LOCAL_PROVIDERS",
    "UnavailableEmbedding",
    "build_embedding",
    "build_memory_embedding",
    "build_plane_embedding",
]
