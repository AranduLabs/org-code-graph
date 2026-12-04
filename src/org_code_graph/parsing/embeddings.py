"""Local embeddings (fastembed, default BAAI/bge-small-en-v1.5, 384 dims, L2-normalized).

Any fastembed text model works (``embeddings.model``); for code documented in other languages than English use
``sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`` (384 dims) or
``intfloat/multilingual-e5-large`` (1024 dims). Changing the model needs a new database (the vector index has a
fixed dimension) or at least ``sync --reindex`` when the dimension is the same.
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
from typing import Iterable, Protocol, Sequence

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
MULTILINGUAL_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIM = 384
# avoids importing fastembed (slow) for the common models
_KNOWN_DIMS = {DEFAULT_MODEL: 384, "BAAI/bge-small-en": 384, MULTILINGUAL_MODEL: 384,
               "sentence-transformers/paraphrase-multilingual-mpnet-base-v2": 768,
               "intfloat/multilingual-e5-large": 1024, "BAAI/bge-base-en-v1.5": 768,
               "jinaai/jina-embeddings-v2-base-code": 768}


def model_dim(model_name: str) -> int:
    """Embedding dimension of a fastembed model (without loading it)."""
    if model_name in _KNOWN_DIMS:
        return _KNOWN_DIMS[model_name]
    from fastembed import TextEmbedding

    for m in TextEmbedding.list_supported_models():
        if m["model"].lower() == model_name.lower():
            return int(m["dim"])
    raise ValueError(f"unknown fastembed model: {model_name!r} (see fastembed's TextEmbedding.list_supported_models())")


class Embedder(Protocol):
    dim: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def _normalize(vec: Iterable[float]) -> list[float]:
    v = [float(x) for x in vec]
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class FastEmbedder:
    """fastembed wrapper; the model is loaded lazily on first use."""

    def __init__(self, model_name: str = DEFAULT_MODEL, batch_size: int = 64, cache_dir: str | None = None):
        self.model_name = model_name
        self.batch_size = batch_size
        self.cache_dir = cache_dir
        self.dim = model_dim(model_name)
        self._model = None
        self._lock = threading.Lock()

    def _get_model(self):
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(model_name=self.model_name, cache_dir=self.cache_dir)
            return self._model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._get_model()
        return [_normalize(v) for v in model.embed(list(texts), batch_size=self.batch_size)]

    def embed_query(self, text: str) -> list[float]:
        model = self._get_model()
        # bge models recommend a query instruction for retrieval
        return [_normalize(v) for v in model.query_embed([text])][0]


class HashEmbedder:
    """Deterministic bag-of-tokens embedder for tests and offline demos."""

    def __init__(self, dim: int = DIM):
        self.dim = dim

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for tok in tokenize(text):
            h = int.from_bytes(hashlib.blake2b(tok.encode(), digest_size=8).digest(), "big")
            v[h % self.dim] += 1.0 if (h >> 32) & 1 else -1.0
        if not any(v):
            v[0] = 1.0
        return _normalize(v)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


def tokenize(text: str) -> list[str]:
    """Split identifiers (camelCase, snake_case) into lowercase words."""
    words = re.findall(r"[A-Za-z][a-z]*|[A-Z]+(?![a-z])|\d+", text)
    return [w.lower() for w in words if len(w) > 1]
