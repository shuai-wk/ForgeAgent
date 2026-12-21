import asyncio
import json
from collections.abc import AsyncIterator
from time import monotonic
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import Field

from forgeagent.db.chat import events, messages, threads
from forgeagent.db.indexes import repos
from forgeagent.qa import service as qa
from forgeagent.qa.context import Row
from forgeagent.runner.workspace import SPEC

from .auth import Actor, Input, check_session
from .common import Problem, resources
from .indexes import Key
from .projects import Size, authorized, page
from .streams import check_offset, connect

router = APIRouter(prefix="/v1")


class Thread(Input):
    version_id: UUID = Field(strict=False)
    generation: int | None = Field(None, ge=1, le=2147483647)
    title: str = Field("代码问答", min_length=1, max_length=100, pattern=r"\S")


class Question(Input):
    question: str = Field(min_length=1, max_length=512, pattern=r"\S")


@router.post("/projects/{pid}/conversations", status_code=201)
async def create(request: Request, who: Actor, pid: UUID, body: Thread) -> Row:
    await authorized(request, who, pid)
    return await qa.create(
        resources(request).db, who.user, pid, body.version_id, body.generation, body.title
    )


@router.get("/projects/{pid}/conversations")
async def conversations(
    request: Request, who: Actor, pid: UUID, cursor: str | None = None, limit: Size = 20
) -> Row:
    await authorized(request, who, pid)
    async with resources(request).db.connect() as c:
        return await page(
            request,
            c,
            qa.details.where(threads.c.owner == who.user, repos.c.project_id == pid),
            threads.c.id,
            f"chat:{pid}:{who.user}",
            cursor,
            limit,
        )


@router.get("/conversations/{cid}/messages")
async def history(
    request: Request, who: Actor, cid: UUID, cursor: str | None = None, limit: Size = 20
) -> Row:
    async with resources(request).db.connect() as c:
        thread = await qa.access(c, who.user, cid)
        result = await page(
            request,
            c,
            sa.select(messages).where(messages.c.conversation_id == cid),
            messages.c.position,
            f"messages:{cid}:{who.user}",
            cursor,
            limit,
            position=True,
        )
        return dict(result, thread=thread)


@router.post("/conversations/{cid}/messages", status_code=202)
async def ask(request: Request, who: Actor, cid: UUID, body: Question, key: Key) -> Row:
    return dict(
        message_id=await qa.submit(resources(request).db, who.user, cid, key, body.question)
    )


@router.get("/messages/{mid}")
async def snapshot(request: Request, who: Actor, mid: UUID) -> Row:
    async with resources(request).db.connect() as c:
        t, m = await qa.lookup(c, who.user, mid)
        return dict(m, thread=t)


@router.post("/messages/{mid}/retry", status_code=202)
async def retry(request: Request, who: Actor, mid: UUID, key: Key) -> Row:
    m = await snapshot(request, who, mid)
    return dict(
        message_id=await qa.submit(
            resources(request).db, who.user, m["conversation_id"], key, "", mid
        )
    )


@router.post("/messages/{mid}/cancel")
async def cancel(request: Request, who: Actor, mid: UUID) -> Row:
    return dict(status=await qa.cancel(resources(request).db, who.user, mid))


@router.get("/messages/{mid}/draft")
async def draft(request: Request, who: Actor, mid: UUID) -> Row:
    m = await snapshot(request, who, mid)
    t = m["thread"]
    p = await authorized(request, who, t["project_id"])
    if p["role"] == "Viewer":
        raise Problem(403, "FORBIDDEN", "需要修复权限")
    if (
        p["status"] != "active"
        or t["catalog"] != "inventory"
        or t["revision"] != SPEC["revision"]
        or m["status"] != "COMPLETE"
        or not any(x["symbol"] == "cancel" for x in m["citations"])
    ):
        raise Problem(409, "NO_PROFILE", "仅支持有取消库存引用的已登记练习")
    return dict(
        source_message_id=mid,
        citations=m["citations"],
        params=dict(
            revision=t["revision"],
            test_profile=SPEC["test_profile_id"],
            instruction=SPEC["instruction"],
        ),
    )


@router.get("/messages/{mid}/events")
async def stream(
    request: Request,
    who: Actor,
    mid: UUID,
    last_event_id: Annotated[int | None, Header(ge=0)] = None,
    after: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    offset = after if last_event_id is None else last_event_id
    current = await snapshot(request, who, mid)
    await check_offset(request, events, "message_id", mid, offset, current["seq"])
    r = resources(request)

    async def generate() -> AsyncIterator[str]:
        cursor = offset
        heartbeat = monotonic()
        while True:
            try:
                await check_session(r, who)
                async with r.db.connect() as c:
                    _, m = await qa.lookup(c, who.user, mid)
                    batch = (
                        (
                            await c.execute(
                                sa.select(events)
                                .where(
                                    events.c.message_id == mid,
                                    events.c.seq > cursor,
                                    events.c.seq <= m["seq"],
                                )
                                .order_by(events.c.seq)
                                .limit(32)
                            )
                        )
                        .mappings()
                        .all()
                    )
            except Problem:
                return
            if not batch and cursor < m["seq"]:
                return
            for item in batch:
                cursor = item["seq"]
                data = json.dumps(
                    dict(item, version=1, created_at=item["created_at"].isoformat()), default=str
                )
                yield f"id: {cursor}\nevent: answer\ndata: {data}\n\n"
            if cursor < m["seq"]:
                continue
            if m["status"] not in qa.OPEN:
                return
            if monotonic() - heartbeat >= 15:
                yield ": heartbeat\n\n"
                heartbeat = monotonic()
            await asyncio.sleep(0.3)
            yield ""

    return await connect(
        request, who, generate(), offset == current["seq"] and current["status"] not in qa.OPEN
    )
