import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from time import monotonic
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import Field
from redis.exceptions import RedisError

from forgeagent.db.schema import calls, events, tasks
from forgeagent.tasks.service import FINAL, Row, TaskService, authorize

from .auth import Actor, Input, check_session
from .common import Problem, missing, resources
from .projects import Size, authorized, page
from .streams import check_offset, connect

router = APIRouter(prefix="/v1")


class Repair(Input):
    revision: str = Field(max_length=64)
    instruction: str = Field(max_length=500)
    test_profile: str = Field(max_length=80)


@router.post("/projects/{pid}/tasks", status_code=202)
async def create(
    request: Request,
    who: Actor,
    pid: UUID,
    body: Repair,
    key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_.-]{1,100}$")],
) -> Row:
    await authorized(request, who, pid)
    tid = await TaskService(resources(request).db).create(
        pid, who.user, key, body.model_dump(), request.state.request_id
    )
    return {"task_id": tid}


@router.get("/projects/{pid}/tasks")
async def listing(
    request: Request,
    who: Actor,
    pid: UUID,
    state: str | None = None,
    cursor: str | None = None,
    limit: Size = 20,
) -> Row:
    p = await authorized(request, who, pid)
    if p["role"] == "Viewer":
        raise Problem(403, "FORBIDDEN", "需要修复权限")
    q = sa.select(
        tasks.c.id,
        tasks.c.state,
        tasks.c.phase,
        tasks.c.attempt,
        tasks.c.creator,
        tasks.c.created_at,
        tasks.c.error,
    ).where(tasks.c.project_id == pid)
    if p["role"] != "Owner":
        q = q.where(tasks.c.creator == who.user)
    if state:
        if state not in (*FINAL, "RUNNING", "QUEUED", "CANCELLING", "RETRY_WAIT"):
            raise Problem(422, "INVALID_STATE", "未知状态")
        q = q.where(tasks.c.state == state)
    async with resources(request).db.connect() as c:
        return await page(
            request,
            c,
            q,
            tasks.c.id,
            f"tasks:{pid}:{who.user}:{p['permission_version']}:{state}",
            cursor,
            limit,
        )


async def read(request: Request, who: Actor, tid: UUID) -> Row:
    async with resources(request).db.connect() as c:
        t = (await c.execute(sa.select(tasks).where(tasks.c.id == tid))).mappings().first()
        if not t:
            raise missing()
        await authorize(c, dict(t), who.user)
        return dict(t)


@router.get("/tasks/{tid}")
async def detail(request: Request, who: Actor, tid: UUID) -> Row:
    t = await read(request, who, tid)
    async with resources(request).db.connect() as c:
        count = await c.scalar(
            sa.select(sa.func.count()).select_from(calls).where(calls.c.task_id == tid)
        )
    return {
        key: t[key]
        for key in (
            "id",
            "project_id",
            "creator",
            "revision",
            "state",
            "phase",
            "seq",
            "attempt",
            "created_at",
            "deadline",
            "report",
            "error",
            "patch_hash",
            "patch",
        )
    } | {"calls": count, "can_cancel": t["state"] not in FINAL}


@router.post("/tasks/{tid}/cancel")
async def cancel(request: Request, who: Actor, tid: UUID) -> Row:
    return {
        "state": await TaskService(resources(request).db).cancel(
            tid, who.user, request.state.request_id
        )
    }


@router.get("/tasks/{tid}/events")
async def stream(
    request: Request,
    who: Actor,
    tid: UUID,
    last_event_id: Annotated[int | None, Header(ge=0)] = None,
    after: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    offset = after if last_event_id is None else last_event_id
    t = await read(request, who, tid)
    await check_offset(request, events, "task_id", tid, offset, t["seq"])
    r = resources(request)

    async def generate() -> AsyncIterator[str]:
        cursor = offset
        heartbeat = monotonic()
        channel = r.cache.client.pubsub()
        subscribed = False
        try:
            while True:
                try:
                    await check_session(r, who)
                    row = await read(request, who, tid)
                except Problem:
                    return
                async with r.db.connect() as c:
                    batch = (
                        (
                            await c.execute(
                                sa.select(events)
                                .where(
                                    events.c.task_id == tid,
                                    events.c.seq > cursor,
                                    events.c.seq <= row["seq"],
                                )
                                .order_by(events.c.seq)
                                .limit(100)
                            )
                        )
                        .mappings()
                        .all()
                    )
                for item in batch:
                    cursor = item["seq"]
                    payload = json.dumps(
                        dict(item, version=1, created_at=item["created_at"].isoformat()),
                        default=str,
                    )
                    yield f"id: {cursor}\nevent: task\ndata: {payload}\n\n"
                if cursor < row["seq"]:
                    continue
                if row["state"] in FINAL:
                    return
                yield ""
                if monotonic() - heartbeat >= 15:
                    yield ": heartbeat\n\n"
                    heartbeat = monotonic()
                try:
                    if not subscribed:
                        await channel.subscribe(f"fa:task:{tid}")
                        subscribed = True
                    await channel.get_message(ignore_subscribe_messages=True, timeout=1.0)
                except RedisError:
                    subscribed = False
                    await asyncio.sleep(1)
        finally:
            with suppress(RedisError):
                await channel.aclose()

    return await connect(request, who, generate(), offset == t["seq"] and t["state"] in FINAL)
