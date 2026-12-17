"""Deterministic stand-in for Titan Text Embeddings V2, for tests only.

Hashes words, word pairs and character trigrams of the normalized text into 1024 signed
buckets and scales the result to unit length, like Titan with ``normalize: true``. Texts that
share words land close together, which is enough to test the search, the ranking and the
database. It knows nothing about meaning ("throw" and "blanket" are strangers here), so the
similarity numbers it gives are not Titan's. Real ones come from scripts/live_titan.py.
"""
from __future__ import annotations

import hashlib
import math

from truemargin import item_text

DIMENSIONS = 1024
MODEL_ID = "test-hashing-embedder-v1"


class HashingEmbedder:
    model_id = MODEL_ID
    dimensions = DIMENSIONS

    def __init__(self):
        self.calls: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        return embed(text)


def _features(text: str):
    words = item_text.normalize(text).split()
    for w in words:
        yield "w:" + w, 1.0
        padded = f"#{w}#"
        for i in range(len(padded) - 2):
            yield "c:" + padded[i:i + 3], 0.35
    for a, b in zip(words, words[1:]):
        yield f"p:{a} {b}", 0.5


def embed(text: str) -> list[float]:
    vec = [0.0] * DIMENSIONS
    for feat, weight in _features(text):
        h = hashlib.sha256(feat.encode()).digest()
        idx = int.from_bytes(h[:4], "big") % DIMENSIONS
        vec[idx] += weight if h[4] & 1 else -weight
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))
