from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Header, Query, Request
from pydantic import Field

from forgeagent.db.indexes import batches, builds, files, repos, versions
from forgeagent.indexing import build
from forgeagent.indexing.catalog import CATALOG
from forgeagent.indexing.search import resolve, search

from .auth import Actor, Input
from .common import Problem, missing, resources
from .projects import Size, authorized, page

router = APIRouter(prefix="/v1")
Key = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_.-]{1,100}$")]
Row = dict[str, Any]
Positive = Annotated[int, Query(ge=1, le=2147483647)]


class Source(Input):
    catalog_id: str = Field(max_length=48)
    revision: str = Field(max_length=64)


class Rebuild(Input):
    revision: str = Field(max_length=64)
    full: bool = False


class QueryBody(Input):
    version_id: UUID = Field(strict=False)
    generation: int | None = Field(None, ge=1, le=2147483647)
    question: str = Field(min_length=1, max_length=512, pattern=r"\S")
    top_k: int = Field(default=5, ge=1, le=20)


@router.get("/catalog")
async def catalog(who: Actor) -> Row:
    return {
        "items": [
            dict(catalog_id=name, revision=revision, snapshot=checksum)
            for name, items in CATALOG.items()
            for revision, checksum in items.items()
        ]
    }


@router.post("/projects/{pid}/repositories", status_code=202)
async def register(request: Request, who: Actor, pid: UUID, body: Source, key: Key) -> Row:
    await authorized(request, who, pid)
    return await build.submit(
        resources(request).db, pid, who.user, body.catalog_id, body.revision, key
    )


@router.get("/projects/{pid}/repositories")
async def listing(
    request: Request, who: Actor, pid: UUID, cursor: str | None = None, limit: Size = 20
) -> Row:
    await authorized(request, who, pid)
    async with resources(request).db.connect() as c:
        q = (
            sa.select(repos, versions.c.active, versions.c.revision)
            .outerjoin(versions, repos.c.current_version == versions.c.id)
            .where(repos.c.project_id == pid)
        )
        return await page(request, c, q, repos.c.id, f"repos:{pid}:{who.user}", cursor, limit)


async def repository(request: Request, who: Actor, rid: UUID) -> Row:
    async with resources(request).db.connect() as c:
        row = (await c.execute(sa.select(repos).where(repos.c.id == rid))).mappings().first()
    if not row:
        raise missing()
    await authorized(request, who, row["project_id"])
    return dict(row)


@router.get("/repositories/{rid}/versions")
async def history(
    request: Request, who: Actor, rid: UUID, cursor: str | None = None, limit: Size = 20
) -> Row:
    await repository(request, who, rid)
    async with resources(request).db.connect() as c:
        return await page(
            request,
            c,
            build.details.where(versions.c.repo_id == rid),
            builds.c.id,
            f"history:{rid}:{who.user}",
            cursor,
            limit,
        )


@router.post("/repositories/{rid}/reindex", status_code=202)
async def rebuild(request: Request, who: Actor, rid: UUID, body: Rebuild, key: Key) -> Row:
    repo = await repository(request, who, rid)
    async with resources(request).db.connect() as c:
        if not await c.scalar(
            sa.select(versions.c.id).where(
                versions.c.repo_id == rid, versions.c.revision == body.revision
            )
        ):
            raise missing()
    return await build.submit(
        resources(request).db,
        repo["project_id"],
        who.user,
        repo["catalog"],
        body.revision,
        key,
        body.full,
        reindex=True,
    )


@router.post("/versions/{vid}/activate/{generation}")
async def activate(request: Request, who: Actor, vid: UUID, generation: int) -> Row:
    if not 1 <= generation <= 2147483647:
        raise Problem(422, "INVALID_GENERATION", "代次无效")
    db = resources(request).db
    job = await resolve(db, who.user, vid, generation)
    await authorized(request, who, job["project_id"])
    await build.activate(db, job["project_id"], who.user, vid, generation)
    return dict(version_id=vid, generation=generation)


@router.get("/index-builds/{bid}")
async def status(request: Request, who: Actor, bid: UUID) -> Row:
    db = resources(request).db
    async with db.connect() as c:
        row = (await c.execute(build.details.where(builds.c.id == bid))).mappings().first()
    if not row:
        raise missing()
    await authorized(request, who, row["project_id"])
    async with db.connect() as c:
        progress = (
            (
                await c.execute(
                    sa.select(
                        batches.c.number,
                        batches.c.state,
                        batches.c.outputs,
                        batches.c.attempt,
                        batches.c.error,
                    )
                    .where(batches.c.build_id == bid)
                    .order_by(batches.c.number)
                )
            )
            .mappings()
            .all()
        )
    return dict(row, batches=[dict(b) for b in progress])


@router.get("/versions/{vid}/files")
async def tree(
    request: Request,
    who: Actor,
    vid: UUID,
    generation: Positive | None = None,
    cursor: str | None = None,
    limit: Size = 20,
) -> Row:
    db = resources(request).db
    job = await resolve(db, who.user, vid, generation)
    await authorized(request, who, job["project_id"])
    async with db.connect() as c:
        q = sa.select(files.c.id, files.c.path, files.c.checksum, files.c.fallback).where(
            files.c.build_id == job["id"]
        )
        result = await page(
            request, c, q, files.c.id, f"files:{job['id']}:{who.user}", cursor, limit
        )
    return result | {"generation": job["generation"], "revision": job["revision"]}


@router.get("/versions/{vid}/files/{fid}")
async def read_file(
    request: Request,
    who: Actor,
    vid: UUID,
    fid: UUID,
    generation: Positive | None = None,
    start: Positive = 1,
    end: Positive | None = None,
) -> Row:
    db = resources(request).db
    job = await resolve(db, who.user, vid, generation)
    await authorized(request, who, job["project_id"])
    async with db.connect() as c:
        row = (
            (
                await c.execute(
                    sa.select(files).where(files.c.build_id == job["id"], files.c.id == fid)
                )
            )
            .mappings()
            .first()
        )
    if not row:
        raise missing()
    lines = row["source"].splitlines(keepends=True)
    stop = end if end is not None else min(start + 199, len(lines))
    if start > stop or stop > len(lines) or stop - start >= 200:
        raise Problem(422, "RANGE", "行范围无效或超过 200 行")
    return dict(
        path=row["path"],
        file_id=fid,
        version_id=vid,
        generation=job["generation"],
        revision=job["revision"],
        start=start,
        end=stop,
        total=len(lines),
        text="".join(lines[start - 1 : stop]),
    )


@router.post("/projects/{pid}/search")
async def query(request: Request, who: Actor, pid: UUID, body: QueryBody) -> Row:
    await authorized(request, who, pid)
    return await search(
        resources(request).db,
        who.user,
        pid,
        body.version_id,
        body.generation,
        body.question,
        body.top_k,
    )
