"""Deterministic local embedding gateway for offline retrieval tests only."""

import asyncio
import hashlib
import math
import re
from collections.abc import Awaitable, Callable

MODEL = "local-token-hash-v1-256"
DIM = 256
BATCH = 4
Adapter = Callable[[list[str]], Awaitable[list[list[float]]]]


def tokens(text: str) -> list[str]:
    result: list[str] = []
    for word in re.findall(r"[a-zA-Z0-9_]+|[\u3400-\u9fff]+", text):
        if ord(word[0]) >= 0x3400:
            result.extend(word[i : i + 2] for i in range(max(1, len(word) - 1)))
        else:
            result.append(word.lower())
            parts = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", word).lower().split("_")
            if len(parts) > 1:
                result.extend(p for p in parts if p)
    return result


def encode(text: str) -> list[float]:
    v = [0.0] * DIM
    for token in tokens(text) or ["<empty>"]:
        v[hashlib.sha256(token.encode()).digest()[0]] += 1
    return v


async def offline(texts: list[str]) -> list[list[float]]:
    return await asyncio.to_thread(lambda: [encode(t) for t in texts])


async def embed(
    texts: list[str], adapter: Adapter = offline, *, limit: float = 5
) -> list[list[float]]:
    if not texts:
        return []
    if len(texts) > BATCH or any(len(t.encode()) > 204800 for t in texts):
        raise ValueError("BATCH_SIZE")
    async with asyncio.timeout(limit):
        vectors = await adapter(texts)
    if len(vectors) != len(texts) or any(
        len(v) != DIM or not all(math.isfinite(x) for x in v) or not any(v) for v in vectors
    ):
        raise ValueError("INVALID_VECTOR")
    return vectors
