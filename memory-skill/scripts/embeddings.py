#!/usr/bin/env python3
"""Optional local embedding helpers for memory-skill (Ollama /api/embed, bge-m3)."""

from __future__ import annotations

import array
import json
import math
import os
import urllib.error
import urllib.request


def get_model(model: str | None = None) -> str:
    return model or os.environ.get("MEMORY_EMBED_MODEL") or "bge-m3"


def get_base_url(base_url: str | None = None) -> str:
    return (base_url or os.environ.get("MEMORY_EMBED_BASE_URL") or "http://localhost:11434").rstrip("/")


def embed_texts(texts, model: str | None = None, base_url: str | None = None):
    texts = list(texts)
    if not texts:
        return []
    model = get_model(model)
    base = get_base_url(base_url)
    payload = json.dumps({"model": model, "input": texts}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/api/embed",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(f"local embedding service unavailable ({base}): {exc}") from exc
    embeddings = data.get("embeddings")
    if not isinstance(embeddings, list) or len(embeddings) != len(texts):
        raise RuntimeError("embedding service returned an unexpected payload")
    return embeddings


def pack_vector(vector) -> bytes:
    return array.array("f", (float(x) for x in vector)).tobytes()


def unpack_vector(blob) -> list[float]:
    values = array.array("f")
    values.frombytes(blob)
    return values.tolist()


def cosine(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = math.fsum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(math.fsum(x * x for x in a))
    norm_b = math.sqrt(math.fsum(y * y for y in b))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)
