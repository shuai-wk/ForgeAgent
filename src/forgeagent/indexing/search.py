"""Exact cosine, snapshot BM25 and symbol search with reproducible ranks."""

import asyncio
import json
import math
import os
from collections import Counter
from time import perf_counter
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from forgeagent.api.common import Problem, missing
from forgeagent.db.indexes import Vector, builds, chunks, files, repos, versions
from forgeagent.llm.embedding import MODEL, embed, tokens
from forgeagent.tasks.service import role

from .build import details

Row = dict[str, Any]


async def resolve(
    db: AsyncEngine, uid: UUID, vid: UUID, generation: int | None = None, pid: UUID | None = None
) -> Row:
    q = details.where(
        versions.c.id == vid,
        builds.c.generation == (versions.c.active if generation is None else generation),
        builds.c.state == "READY",
    )
    async with db.connect() as c:
        resource = (
            await c.execute(
                sa.select(repos.c.project_id)
                .select_from(versions.join(repos))
                .where(versions.c.id == vid)
            )
        ).scalar()
        if (
            not resource
            or (pid is not None and pid != resource)
            or not await role(c, resource, uid)
        ):
            raise missing()
        job = (await c.execute(q)).mappings().first()
        if not job:
            if generation is not None:
                raise missing()
            raise Problem(409, "NOT_READY", "索引尚未发布，请查看构建状态")
        if job["model"] != MODEL:
            raise Problem(409, "MODEL_MISMATCH", "向量配置不兼容")
        return dict(job)


def vector_query(bid: UUID, vector: list[float]) -> sa.Select[Any]:
    param = sa.cast(sa.literal(json.dumps(vector), type_=sa.Text), Vector())
    distance = chunks.c.embedding.op("<=>", return_type=sa.Float)(param)
    return (
        sa.select(chunks.c.id, distance.label("distance"))
        .join(files)
        .where(chunks.c.build_id == bid, distance < 1)
        .order_by(distance, files.c.path.collate("C"), chunks.c.first_line, chunks.c.first_column)
        .limit(20)
    )


def lexical(rows: list[Row], query: str) -> dict[str, list[UUID]]:
    terms = set(tokens(query))
    counts: list[Counter[str]] = [Counter(r["terms"]) for r in rows]
    df = Counter(t for count in counts for t in count)
    avg = sum(c.total() for c in counts) / max(len(rows), 1) or 1
    bm = {}
    symbols = {}
    for r, count in zip(rows, counts, strict=True):
        score = 0.0
        for token in sorted(terms.intersection(count)):
            freq = count[token]
            idf = math.log(1 + (len(rows) - df[token] + 0.5) / (df[token] + 0.5))
            score += idf * freq * 2.2 / (freq + 1.2 * (0.25 + 0.75 * count.total() / avg))
        if score:
            bm[r["id"]] = score
        name = r["symbol"].lower()
        if name:
            overlap = len(set(tokens(name)) & terms)
            if overlap:
                symbols[r["id"]] = (
                    overlap + 5 * (name in query.lower()) + 2 * (name.split(".")[-1] in terms)
                )
    return {
        "bm25": sorted(bm, key=bm.__getitem__, reverse=True)[:20],
        "symbol": sorted(symbols, key=symbols.__getitem__, reverse=True)[:10],
    }


def fuse(rows: list[Row], channels: dict[str, list[UUID]], top_k: int) -> list[Row]:
    result = []
    for r in rows:
        ranks = {name: ids.index(r["id"]) + 1 for name, ids in channels.items() if r["id"] in ids}
        if ranks:
            result.append(
                {k: v for k, v in r.items() if k != "terms"}
                | dict(ranks=ranks, score=sum(1 / (60 + i) for i in ranks.values()))
            )
    result.sort(key=lambda r: -r["score"])
    # Extend a hit to its parent class and imported definitions in this same snapshot.
    for hit in result[:top_k]:
        names = set(tokens(" ".join(hit["imports"])))
        parent = hit["symbol"].rpartition(".")[0]
        hit["related"] = [
            dict(
                file_id=r["file_id"],
                path=r["path"],
                symbol=r["symbol"],
                first_line=r["first_line"],
                last_line=r["last_line"],
            )
            for r in rows
            if r["symbol"]
            and (
                (r["path"] == hit["path"] and r["symbol"] == parent)
                or (
                    r["path"] != hit["path"]
                    and r["symbol"].lower() in names
                    and r["path"].removesuffix(".py").lower() in names
                )
            )
        ][:4]
    return result[:top_k]


async def search(
    db: AsyncEngine, uid: UUID, pid: UUID, vid: UUID, generation: int | None, query: str, top_k: int
) -> Row:
    start = perf_counter()
    job = await resolve(db, uid, vid, generation, pid)
    bid = job["id"]
    async with db.connect() as c:
        q = (
            sa.select(
                files.c.path,
                chunks.c.id,
                chunks.c.file_id,
                chunks.c.first_line,
                chunks.c.first_column,
                chunks.c.syntax,
                chunks.c.last_line,
                chunks.c.symbol,
                chunks.c.kind,
                chunks.c.text,
                chunks.c.imports,
                chunks.c.signature,
                chunks.c.terms,
            )
            .join(chunks)
            .where(files.c.build_id == bid)
            .order_by(files.c.path.collate("C"), chunks.c.first_line, chunks.c.first_column)
        )
        rows = [dict(r) for r in (await c.execute(q)).mappings()]

    async def vector() -> list[UUID] | None:
        try:
            values = await embed([query])
        except (TimeoutError, ValueError):
            return None
        async with db.connect() as c:
            return list(await c.scalars(vector_query(bid, values[0])))

    channels, ids = await asyncio.gather(asyncio.to_thread(lexical, rows, query), vector())
    if ids is not None:
        channels["vector"] = ids
    from forgeagent.llm.rerank import refine

    enabled = os.getenv("FORGEAGENT_RERANK") == "1"
    items = fuse(rows, channels, max(top_k, 12) if enabled else top_k)
    metadata: Row = dict(mode="disabled", elapsed_ms=0)
    if enabled:
        items, metadata = await refine(items, query)
    return dict(
        rerank=metadata,
        version_id=vid,
        generation=job["generation"],
        revision=job["revision"],
        mode="hybrid" if ids is not None else "lexical_only",
        items=items[:top_k],
        elapsed_ms=round((perf_counter() - start) * 1000, 3),
    )
