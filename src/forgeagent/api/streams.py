"""Database-wide SSE limits shared by tasks and messages."""

import asyncio
from collections.abc import AsyncIterator
from time import monotonic, time
from uuid import UUID, uuid4

import anyio
import sqlalchemy as sa
from fastapi import Request, Response
from starlette.responses import StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from forgeagent.db.chat import streams
from forgeagent.tasks.service import clock, seconds

from .common import Identity, Problem, resources

WRITE_TIMEOUT = 10
MEDIA = "text/event-stream"


class Bounded(StreamingResponse):
    async def stream_response(self, send: Send) -> None:
        async def write(item: Message) -> None:
            async with asyncio.timeout(WRITE_TIMEOUT):
                await send(item)

        try:
            await super().stream_response(write)
        except TimeoutError:
            return


async def check_offset(
    request: Request, table: sa.Table, resource: str, key: UUID, offset: int, latest: int
) -> None:
    if offset < latest:
        async with resources(request).db.connect() as c:
            next_seq = await c.scalar(
                sa.select(table.c.seq).where(table.c[resource] == key, table.c.seq == offset + 1)
            )
        if next_seq:
            return
    if offset != latest:
        raise Problem(410, "INVALID_OFFSET", "事件游标不可用，请重新读取快照")


async def connect(
    request: Request, who: Identity, source: AsyncIterator[str], done: bool
) -> Response:
    if done:
        return Response(status_code=204, media_type=MEDIA)
    db = resources(request).db
    key = uuid4()
    async with db.begin() as c:
        await c.execute(sa.text("select pg_advisory_xact_lock(512898271)"))
        await c.execute(streams.delete().where(streams.c.expires <= clock()))
        count = sa.select(sa.func.count()).select_from(streams)
        if (await c.scalar(count) or 0) >= 60 or (
            await c.scalar(count.where(streams.c.owner == who.user)) or 0
        ) >= 3:
            raise Problem(429, "STREAM_LIMIT", "事件连接过多", 5)
        await c.execute(
            streams.insert().values(id=key, owner=who.user, expires=clock() + seconds(45))
        )

    async def guarded() -> AsyncIterator[str]:
        renewed = monotonic()
        while True:
            if request.state.access_exp - time() <= 30:
                yield "event: reauth\ndata: {}\n\n"
                return
            if monotonic() - renewed >= 15:
                async with db.begin() as c:
                    if not await c.scalar(
                        streams.update()
                        .where(streams.c.id == key, streams.c.expires > clock())
                        .values(expires=clock() + seconds(45))
                        .returning(streams.c.id)
                    ):
                        return
                renewed = monotonic()
            item = await anext(source, None)
            if item is None:
                return
            if item:
                yield item

    class LeaseResponse(Bounded):
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                with anyio.CancelScope(shield=True):
                    async with db.begin() as c:
                        await c.execute(streams.delete().where(streams.c.id == key))
                    if hasattr(source, "aclose"):
                        await source.aclose()

    return LeaseResponse(
        guarded(),
        media_type=MEDIA,
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )
