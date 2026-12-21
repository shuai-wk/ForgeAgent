"""Index jobs use their own durable batch rows as a transactional outbox."""

import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from forgeagent.api.common import Problem, missing
from forgeagent.db.indexes import batches, builds, chunks, files, repos, versions
from forgeagent.db.schema import records
from forgeagent.llm.embedding import BATCH, MODEL, embed, tokens
from forgeagent.runner.workspace import SPEC, RunError, digest
from forgeagent.tasks.service import clock, fingerprint, lock_project, role, seconds

from .catalog import CATALOG, load
from .parser import PARSER, parse

Row = dict[str, Any]
scope = builds.join(versions).join(repos)
details = sa.select(
    builds,
    versions.c.repo_id,
    versions.c.revision,
    versions.c.latest,
    versions.c.active,
    versions.c.snapshot,
    repos.c.project_id,
    repos.c.catalog,
    repos.c.desired_build,
    repos.c.current_version,
).select_from(scope)


async def writer(c: AsyncConnection, pid: UUID, user: UUID) -> None:
    status = await lock_project(c, pid)
    r = await role(c, pid, user)
    if not r:
        raise missing()
    if r == "Viewer":
        raise Problem(403, "FORBIDDEN", "需要导入权限")
    if status != "active":
        raise Problem(409, "READ_ONLY", "项目只读")


async def submit(
    db: AsyncEngine,
    pid: UUID,
    user: UUID,
    catalog: str,
    revision: str,
    key: str,
    full: bool = False,
    *,
    reindex: bool = False,
) -> Row:
    async with db.begin() as c:
        await writer(c, pid, user)
        identity = dict(
            project_id=pid, user_id=user, operation="reindex" if reindex else "import", key=key
        )
        signature = fingerprint(dict(catalog=catalog, revision=revision, full=full))
        previous = (await c.execute(sa.select(records).filter_by(**identity))).mappings().first()
        if previous:
            if previous["request_hash"] != signature:
                raise Problem(409, "IDEMPOTENCY_CONFLICT", "相同键对应不同请求")
            job = (
                (await c.execute(details.where(builds.c.id == previous["resource_id"])))
                .mappings()
                .one()
            )
            return result(dict(job))
        checksum = CATALOG.get(catalog, {}).get(revision)
        if not checksum:
            raise Problem(422, "UNREGISTERED", "目录或提交未登记")
        rid = await c.scalar(
            sa.select(repos.c.id).where(repos.c.project_id == pid, repos.c.catalog == catalog)
        )
        if not rid:
            rid = uuid4()
            await c.execute(repos.insert().values(id=rid, project_id=pid, catalog=catalog))
        current = (
            (
                await c.execute(
                    sa.select(versions).where(
                        versions.c.repo_id == rid, versions.c.revision == revision
                    )
                )
            )
            .mappings()
            .first()
        )
        vid = current["id"] if current else uuid4()
        gen = current["latest"] + 1 if current else 1
        if current:
            await c.execute(versions.update().where(versions.c.id == vid).values(latest=gen))
            await c.execute(
                builds.update()
                .where(builds.c.version_id == vid, builds.c.state == "BUILDING")
                .values(state="SUPERSEDED")
            )
        else:
            await c.execute(
                versions.insert().values(
                    id=vid, repo_id=rid, revision=revision, snapshot=checksum, latest=1
                )
            )
        bid = uuid4()
        # A retry of the desired version can replace a failed first import.
        # Rebuilding historical versions must not redirect another pending import.
        desired = await c.scalar(
            sa.select(builds.c.version_id)
            .join_from(repos, builds, repos.c.desired_build == builds.c.id)
            .where(repos.c.id == rid)
        )
        if not reindex or desired == vid:
            await c.execute(repos.update().where(repos.c.id == rid).values(desired_build=bid))
        await c.execute(
            builds.insert().values(
                id=bid,
                version_id=vid,
                generation=gen,
                creator=user,
                state="BUILDING",
                model=MODEL,
                parser=PARSER,
                incremental=not full,
            )
        )
        await c.execute(
            batches.insert().values(
                id=uuid4(), build_id=bid, number=0, state="QUEUED", checksum=checksum
            )
        )
        await c.execute(
            records.insert().values(
                **identity, resource_id=bid, request_hash=signature, first_status=202
            )
        )
        return result(dict(id=bid, version_id=vid, generation=gen, repo_id=rid))


def result(job: Row) -> Row:
    return dict(
        task_id=job["id"],
        repository_id=job["repo_id"],
        version_id=job["version_id"],
        generation=job["generation"],
    )


async def activate(db: AsyncEngine, pid: UUID, uid: UUID, vid: UUID, generation: int) -> None:
    async with db.begin() as c:
        await writer(c, pid, uid)
        job = (
            (
                await c.execute(
                    details.where(
                        repos.c.project_id == pid,
                        builds.c.version_id == vid,
                        builds.c.generation == generation,
                        builds.c.state == "READY",
                    )
                )
            )
            .mappings()
            .first()
        )
        if not job:
            raise missing()
        await c.execute(
            builds.update()
            .where(builds.c.version_id == vid, builds.c.state == "BUILDING")
            .values(state="SUPERSEDED")
        )
        await c.execute(versions.update().where(versions.c.id == vid).values(active=generation))
        await c.execute(
            repos.update()
            .where(repos.c.id == job["repo_id"])
            .values(current_version=vid, desired_build=job["id"])
        )


def prepare(job: Row) -> tuple[list[Row], list[Row], Row]:
    snapshot = load(job["catalog"], job["revision"])
    if snapshot.checksum != job["snapshot"]:
        raise ValueError("SNAPSHOT_MISMATCH")
    entries = []
    parts = []
    for path, source in snapshot.files.items():
        fid = uuid4()
        parsed = parse(path, source)
        entries.append(
            dict(
                id=fid,
                build_id=job["id"],
                path=path,
                checksum=digest(source.encode()),
                source=source,
                fallback=any(p["kind"] == "fallback" for p in parsed),
            )
        )
        for p in parsed:
            parts.append(
                dict(
                    **p,
                    id=uuid4(),
                    build_id=job["id"],
                    file_id=fid,
                    terms=tokens(path + " " + p["symbol"] + " " + p["text"]),
                    embedding=None,
                    batch_id=None,
                )
            )
    manifest = dict(
        files={f["path"]: f["checksum"] for f in entries},
        excluded=snapshot.excluded,
        lexical=fingerprint({"terms": [p["terms"] for p in parts]}),
        snapshot=snapshot.checksum,
    )
    if job["catalog"] == "inventory":
        manifest.update(test_profile=SPEC["test_profile_id"], base_image=SPEC["base_image"])
    return entries, parts, manifest


def batch_hash(rows: list[Row]) -> str:
    return fingerprint(dict(model=MODEL, parser=PARSER, items=sorted(x["checksum"] for x in rows)))


async def stage(c: AsyncConnection, job: Row, prepared: tuple[list[Row], list[Row], Row]) -> None:
    entries, parts, manifest = prepared
    if not parts:
        raise ValueError("EMPTY_INDEX")
    cache: dict[str, str] = {}
    if job["incremental"]:
        query = (
            sa.select(chunks.c.checksum, chunks.c.embedding.cast(sa.Text))
            .select_from(chunks.join(builds, chunks.c.build_id == builds.c.id).join(versions))
            .where(
                versions.c.repo_id == job["repo_id"],
                builds.c.state == "READY",
                builds.c.parser == PARSER,
                builds.c.model == MODEL,
                chunks.c.checksum.in_([p["checksum"] for p in parts]),
            )
        )
        cache = {r[0]: r[1] for r in await c.execute(query)}
    pending = []
    for p in parts:
        if p["checksum"] in cache:
            p["embedding"] = cache[p["checksum"]]
        else:
            pending.append(p)
    for i in range(0, len(pending), BATCH):
        group = pending[i : i + BATCH]
        batch = uuid4()
        for p in group:
            p["batch_id"] = batch
        await c.execute(
            batches.insert().values(
                id=batch,
                build_id=job["id"],
                number=i // BATCH + 1,
                checksum=batch_hash(group),
                state="QUEUED",
            )
        )
    await c.execute(files.insert(), entries)
    await c.execute(chunks.insert(), parts)
    await c.execute(
        builds.update()
        .where(builds.c.id == job["id"])
        .values(manifest=manifest, count=len(parts), reused=len(parts) - len(pending))
    )


async def publish(c: AsyncConnection, job: Row) -> None:
    bid = job["id"]
    if await c.scalar(
        sa.select(batches.c.id).where(batches.c.build_id == bid, batches.c.state != "DONE")
    ):
        return
    build = (await c.execute(sa.select(builds).where(builds.c.id == bid))).mappings().one()
    manifest = build["manifest"]
    rows = (
        await c.execute(sa.select(files.c.path, files.c.checksum).where(files.c.build_id == bid))
    ).all()
    terms = list(
        await c.scalars(
            sa.select(chunks.c.terms)
            .join(files)
            .where(chunks.c.build_id == bid, sa.func.vector_dims(chunks.c.embedding) == 256)
            .order_by(files.c.path.collate("C"), chunks.c.first_line, chunks.c.first_column)
        )
    )
    if (
        {r[0]: r[1] for r in rows} != manifest["files"]
        or len(terms) != build["count"]
        or fingerprint({"terms": terms}) != manifest["lexical"]
    ):
        raise ValueError("INCOMPLETE")
    sample = await c.scalar(
        sa.select(chunks.c.id)
        .where(
            chunks.c.build_id == bid,
            chunks.c.embedding.op("<=>", return_type=sa.Float)(chunks.c.embedding) < 0.0001,
        )
        .limit(1)
    )
    if not sample:
        raise ValueError("VECTOR_PROBE")
    await c.execute(builds.update().where(builds.c.id == bid).values(state="READY"))
    await c.execute(
        versions.update()
        .where(versions.c.id == job["version_id"], versions.c.latest == job["generation"])
        .values(active=job["generation"])
    )
    await c.execute(
        repos.update()
        .where(repos.c.id == job["repo_id"], repos.c.desired_build == bid)
        .values(current_version=job["version_id"])
    )


async def next_batch(c: AsyncConnection, batch: UUID) -> tuple[Row, Row] | None:
    b = (await c.execute(sa.select(batches).where(batches.c.id == batch))).mappings().first()
    if not b:
        return None
    pid = await c.scalar(
        sa.select(repos.c.project_id).select_from(scope).where(builds.c.id == b["build_id"])
    )
    if not pid:
        return None
    status = await lock_project(c, pid)
    job = (
        (await c.execute(details.where(builds.c.id == b["build_id"]).with_for_update(of=builds)))
        .mappings()
        .one()
    )
    if job["state"] != "BUILDING" or job["latest"] != job["generation"]:
        return None
    if (
        status != "active"
        or await role(c, pid, job["creator"]) not in ("Owner", "Developer")
        or job["model"] != MODEL
        or job["parser"] != PARSER
    ):
        await c.execute(
            builds.update()
            .where(builds.c.id == job["id"])
            .values(state="FAILED", error="INVALID_CONTEXT")
        )
        return None
    b = (
        (await c.execute(sa.select(batches).where(batches.c.id == batch).with_for_update()))
        .mappings()
        .one()
    )
    return dict(job), dict(b)


async def run_batch(db: AsyncEngine, batch: UUID, attempt: int) -> None:
    target = batches.update().where(batches.c.id == batch)
    async with db.begin() as c:
        pair = await next_batch(c, batch)
        if not pair:
            return
        job, b = pair
        now = (await c.execute(sa.select(clock()))).scalar_one()
        if b["state"] not in ("QUEUED", "RUNNING") or b["attempt"] + 1 != attempt or b["due"] > now:
            return
        if attempt > 3:
            await c.execute(target.values(state="FAILED", error="EXHAUSTED"))
            await c.execute(
                builds.update()
                .where(builds.c.id == job["id"])
                .values(state="FAILED", error="EXHAUSTED")
            )
            return
        await c.execute(target.values(state="RUNNING", attempt=attempt, due=clock() + seconds(30)))
        group = [
            dict(r)
            for r in (
                await c.execute(
                    sa.select(chunks.c.id, chunks.c.checksum, chunks.c.text)
                    .where(chunks.c.batch_id == batch)
                    .order_by(chunks.c.id)
                )
            ).mappings()
        ]
    try:
        prepared = None
        vectors = []
        if b["number"] == 0:
            prepared = await asyncio.to_thread(prepare, job)
        else:
            if not group or batch_hash(group) != b["checksum"]:
                raise ValueError("BATCH_MISMATCH")
            vectors = await embed([p["text"] for p in group])
        async with db.begin() as c:
            pair = await next_batch(c, batch)
            if not pair:
                return
            job, b = pair
            if (
                b["state"] != "RUNNING"
                or b["attempt"] != attempt
                or b["due"] <= (await c.execute(sa.select(clock()))).scalar_one()
            ):
                return
            if prepared:
                await stage(c, job, prepared)
            else:
                for row, vector in zip(group, vectors, strict=True):
                    await c.execute(
                        chunks.update()
                        .where(chunks.c.id == row["id"])
                        .values(embedding=json.dumps(vector))
                    )
            await c.execute(target.values(state="DONE", outputs=len(vectors), error=None))
            await publish(c, job)
    except (ValueError, TimeoutError, OSError, RunError) as exc:
        async with db.begin() as c:
            pair = await next_batch(c, batch)
            if not pair or pair[1]["attempt"] != attempt or pair[1]["state"] != "RUNNING":
                return
            retry = isinstance(exc, TimeoutError) and attempt < 3
            error = "EMBED_TIMEOUT" if isinstance(exc, TimeoutError) else "INVALID_INDEX"
            if str(exc) in (
                "INCOMPLETE",
                "VECTOR_PROBE",
                "BATCH_MISMATCH",
                "INVALID_VECTOR",
                "SNAPSHOT_MISMATCH",
                "EMPTY_INDEX",
                "REVISION_MISMATCH",
            ):
                error = str(exc)
            await c.execute(
                target.values(
                    state="QUEUED" if retry else "FAILED",
                    sent=None,
                    error=error,
                    due=clock() + seconds(2**attempt),
                )
            )
            if not retry:
                await c.execute(
                    builds.update()
                    .where(builds.c.id == job["id"])
                    .values(state="FAILED", error=error)
                )
