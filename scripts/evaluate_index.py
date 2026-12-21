"""Recompute the offline debug ranking in the disposable integration database."""

import asyncio
import json
import math
import os
import platform
import re
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from forgeagent.db.config import test_database_url
from forgeagent.db.indexes import batches, builds
from forgeagent.db.schema import members, projects, users
from forgeagent.indexing.build import run_batch, submit
from forgeagent.indexing.catalog import CATALOG, load
from forgeagent.indexing.parser import PARSER
from forgeagent.indexing.search import search, vector_query
from forgeagent.llm.embedding import MODEL, encode
from forgeagent.runner.workspace import ROOT, digest

Row = dict[str, Any]


async def prepare(db: AsyncEngine, pid: UUID, user: UUID) -> dict[str, Row]:
    async with db.begin() as c:
        await c.execute(users.insert().values(id=user, username=user.hex, password_hash="offline"))
        await c.execute(
            projects.insert().values(
                id=pid, name="retrieval", max_cost=0, max_calls=0, max_tokens=0
            )
        )
        await c.execute(members.insert().values(project_id=pid, user_id=user, role="Owner"))
    jobs = {}
    for name, versions in CATALOG.items():
        for rev in versions:
            job = await submit(db, pid, user, name, rev, rev, True)
            bid = job["task_id"]
            for _ in range(2):
                async with db.connect() as c:
                    ids = list(
                        await c.scalars(
                            sa.select(batches.c.id).where(
                                batches.c.build_id == bid, batches.c.state == "QUEUED"
                            )
                        )
                    )
                for batch in ids:
                    await run_batch(db, batch, 1)
            async with db.connect() as c:
                assert (
                    await c.scalar(sa.select(builds.c.state).where(builds.c.id == bid)) == "READY"
                )
            jobs[rev] = job
    return jobs


def score(row: Row, hits: list[Row]) -> Row:
    raw = load(row["repository"], row["revision"]).files
    refs = []
    for ref in row["refs"]:
        path, span = ref.split(":")
        first, _, last = span.partition("-")
        last = last or first
        assert 1 <= int(first) <= int(last) <= len(raw[path].splitlines())
        refs.append((path, int(first), int(last)))
    ranking = []
    for item in hits:
        a, b = item["first_line"], item["last_line"]
        matched = [
            i for i, (name, x, y) in enumerate(refs) if name == item["path"] and a <= y and b >= x
        ]
        ranking.append(
            dict(
                span=f"{item['path']}:{a}-{b}",
                matches=matched,
                ranks=item["ranks"],
                score=round(item["score"], 8),
            )
        )
    return dict(
        id=row["id"],
        ranking=ranking,
        recall5=len({i for hit in ranking[:5] for i in hit["matches"]}) / len(refs)
        if refs
        else None,
        rr10=next((1 / i for i, x in enumerate(ranking[:10], 1) if x["matches"]), 0)
        if refs
        else None,
    )


async def evaluate(db: AsyncEngine) -> Row:
    pid, user = uuid4(), uuid4()
    jobs = await prepare(db, pid, user)
    # Labels are only opened after all published snapshots have been built.
    source = ROOT / "eval/qa-dev.jsonl"
    questions = [json.loads(s) for s in source.read_text("utf8").splitlines()]
    assert len({q["id"] for q in questions}) == len(questions) == 30
    plans = {}
    async with db.connect() as c:
        for rev, job in jobs.items():
            query = vector_query(job["task_id"], encode("Parcel.units"))
            sql = str(
                query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
            )
            lines = await c.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + sql)
            plans[rev] = [
                re.sub(r"'\[.*?\]'::vector", "'<query>'::vector", line[0]).replace(
                    str(job["task_id"]), "<build>"
                )
                for line in lines
            ]
    results = []
    for row in questions:
        job = jobs[row["revision"]]
        hits = await search(db, user, pid, job["version_id"], 1, row["question"], 10)
        results.append(score(row, hits["items"]) | {"elapsed_ms": hits["elapsed_ms"]})
    judged = [r for r in results if r["recall5"] is not None]
    summary = {
        metric: round(sum(r[metric] for r in judged) / len(judged), 5)
        for metric in ("recall5", "rr10")
    }
    summary.update(
        p95_ms=sorted(r["elapsed_ms"] for r in results)[math.ceil(0.95 * len(results)) - 1],
        answerable=len(judged),
        unanswerable_with_hits=sum(r["recall5"] is None and bool(r["ranking"]) for r in results),
    )
    print(summary)
    return dict(
        model=MODEL,
        parser=PARSER,
        python=platform.python_version(),
        system=platform.system(),
        architecture=platform.machine(),
        logical_cpus=os.cpu_count(),
        settings=dict(top_k=10, concurrency=1, warmup=0, rerank=False, rrf_k=60),
        catalog=CATALOG,
        qa_hash=digest(source.read_bytes()),
        lock_hash=digest((ROOT / "uv.lock").read_bytes()),
        summary=summary,
        plans=plans,
        results=results,
    )


async def main() -> None:
    db = create_async_engine(test_database_url(), hide_parameters=True)
    try:
        report = await evaluate(db)
        path = Path("docs/evidence/phase4/ranking.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(
            path.write_text,
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf8",
            newline="\n",
        )
    finally:
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(main())
