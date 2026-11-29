"""Local, deterministic embeddings.

A hashing bag-of-words embedder: each token is hashed into a fixed-dimension
vector, counts are accumulated and the result is L2-normalised. It needs no
model download and no network, runs identically everywhere, and is honestly
good enough to demonstrate retrieval mechanics (chunking, cosine ranking,
citations) in a portfolio project.

What it is NOT: semantic. "car" and "automobile" land in different buckets.
At production scale this module is the one seam to swap for a real embedding
model (OpenAI/Voyage/local sentence-transformers) — the store and API do not
change, because everything speaks `list[float]` + cosine.
"""
from __future__ import annotations

import hashlib
import math
import os
import re

DIM = 256
_TOKEN = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def embed(text: str) -> list[float]:
    vec = [0.0] * DIM
    for token in tokenize(text):
        bucket = int(hashlib.md5(token.encode()).hexdigest()[:8], 16) % DIM
        vec[bucket] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# ---------------------------------------------------------------------------
# Real embedding providers (Phase 2)
#
# The hashing embedder above stays the offline default — zero keys, zero
# network, identical behaviour in tests and CI. When a Gemini key is
# present, `build_embedder()` swaps in Gemini's embedding model, which is
# genuinely semantic. Both expose the same shape: an object with `.dim`
# and `.embed(text) -> list[float]`, which is all the stores consume.
# ---------------------------------------------------------------------------


class HashingEmbedder:
    """Adapter giving the module-level hashing embedder the embedder shape."""

    dim = DIM

    def embed(self, text: str) -> list[float]:
        return embed(text)


class GeminiEmbedder:
    """Gemini embeddings via the REST API (model `gemini-embedding-001`).

    Output dimensionality is pinned to 768 via `output_dimensionality` so
    the Qdrant collection size is a config constant, not a surprise.
    """

    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent"
    MODEL = "gemini-embedding-001"

    def __init__(self, api_key: str | None = None, dim: int = 768):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY (or GOOGLE_API_KEY) is not set")
        import httpx

        resp = httpx.post(
            self.URL.format(model=self.MODEL),
            params={"key": self.api_key},
            json={
                "content": {"parts": [{"text": text}]},
                "output_dimensionality": self.dim,
            },
            timeout=30.0,
        )
        resp.raise_for_status()
        values = resp.json()["embedding"]["values"]
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        return [v / norm for v in values]


def build_embedder():
    """Gemini embeddings when a key exists, the hashing embedder otherwise."""
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return GeminiEmbedder()
    return HashingEmbedder()
