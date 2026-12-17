"""Amazon Titan Text Embeddings V2 on Bedrock, through InvokeModel.

Request and response follow the documented shape for ``amazon.titan-embed-text-v2:0``:

    request   {"inputText": "...", "dimensions": 1024, "normalize": true, "embeddingTypes": ["float"]}
    response  {"embedding": [...], "inputTextTokenCount": 12, "embeddingsByType": {"float": [...]}}

1024 dimensions matches ``vector(1024)`` in the database. ``normalize`` makes every vector
unit length, so cosine distance and inner product rank the same way.
"""
from __future__ import annotations

import json
import math
from typing import Protocol

MODEL_ID = "amazon.titan-embed-text-v2:0"
DIMENSIONS = 1024
MAX_CHARS = 50_000       # the model's documented input limit; item descriptions are far below it


class Embedder(Protocol):
    model_id: str
    dimensions: int

    def embed(self, text: str) -> list[float]: ...


class EmbeddingError(RuntimeError):
    pass


class TitanEmbedder:
    def __init__(self, client, model_id: str = MODEL_ID, dimensions: int = DIMENSIONS):
        if dimensions not in (256, 512, 1024):
            raise ValueError("Titan V2 returns 256, 512 or 1024 dimensions")
        self.client = client
        self.model_id = model_id
        self.dimensions = dimensions
        self.tokens_used = 0

    def request_body(self, text: str) -> str:
        text = (text or "").strip()
        if not text:
            raise EmbeddingError("nothing to embed: the description is empty")
        if len(text) > MAX_CHARS:
            raise EmbeddingError(f"description is {len(text)} characters, the model takes {MAX_CHARS}")
        return json.dumps({"inputText": text, "dimensions": self.dimensions, "normalize": True,
                           "embeddingTypes": ["float"]})

    def embed(self, text: str) -> list[float]:
        resp = self.client.invoke_model(modelId=self.model_id, body=self.request_body(text),
                                        contentType="application/json", accept="application/json")
        payload = json.loads(resp["body"].read())
        vec = (payload.get("embeddingsByType") or {}).get("float") or payload.get("embedding")
        if not isinstance(vec, list) or len(vec) != self.dimensions:
            raise EmbeddingError(f"expected {self.dimensions} numbers from {self.model_id}, "
                                 f"got {len(vec) if isinstance(vec, list) else type(vec).__name__}")
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vec):
            raise EmbeddingError("the embedding holds a value that is not a finite number")
        self.tokens_used += int(payload.get("inputTextTokenCount") or 0)
        return [float(v) for v in vec]


def from_env():
    import os

    import boto3
    return TitanEmbedder(boto3.client("bedrock-runtime"), os.environ.get("EMBED_MODEL_ID", MODEL_ID))


def vector_literal(vec: list[float]) -> str:
    """pgvector's text form, '[0.0123,-0.04,...]'. Sent as a string and cast in SQL: the executors
    refuse floats as parameters (they would be money's worst enemy), and the Data API has no
    vector type."""
    if not vec or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vec):
        raise ValueError("a vector is a non-empty list of finite numbers")
    return "[" + ",".join(f"{v:.7g}" for v in vec) + "]"
