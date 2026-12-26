"""Offline symbol and query coverage reranker with a bounded diversity penalty."""

import asyncio
from threading import Lock
from time import perf_counter
from typing import Any

from .embedding import tokens

Row = dict[str, Any]
_slot = Lock()


def score(items: list[Row], query: str) -> list[Row]:
    if not _slot.acquire(blocking=False):
        raise RuntimeError("BUSY")
    try:
        terms = set(tokens(query))

        def relevance(x: Row) -> float:
            symbol = x["symbol"].casefold()
            coverage = len(
                terms.intersection(tokens(x["signature"] + " " + x["text"][:1024]))
            ) / max(1, len(terms))
            exact = bool(symbol and symbol in query.casefold())
            return float(x["score"]) + 0.025 * coverage + 0.04 * exact

        pool = [(relevance(x), x) for x in items[:12]]
        ranked: list[Row] = []
        seen: dict[str, int] = {}
        while pool:
            best = max(pool, key=lambda pair: pair[0] - 0.012 * seen.get(pair[1]["path"], 0))
            pool.remove(best)
            value, item = best
            path = item["path"]
            ranked.append(dict(item, rerank_score=value - 0.012 * seen.get(path, 0)))
            seen[path] = seen.get(path, 0) + 1
        return ranked + items[12:]
    finally:
        _slot.release()


async def refine(items: list[Row], query: str) -> tuple[list[Row], Row]:
    start = perf_counter()
    try:
        ranked = await asyncio.wait_for(asyncio.to_thread(score, items, query), 0.15)
        mode = "local-v1"
    except (TimeoutError, RuntimeError) as exc:
        ranked = items
        mode = "timeout" if isinstance(exc, TimeoutError) else "busy"
    return ranked, dict(mode=mode, elapsed_ms=round((perf_counter() - start) * 1000, 3))
