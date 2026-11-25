"""Embedding providers. Concrete classes land in `providers/`."""

from .factory import LOCAL_PROVIDERS, build_embedding

__all__ = ["LOCAL_PROVIDERS", "build_embedding"]
