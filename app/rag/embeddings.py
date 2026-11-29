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
