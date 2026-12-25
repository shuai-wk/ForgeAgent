"""Run relay and scan in independent processes."""

import argparse
import asyncio
import os
from uuid import uuid4

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from forgeagent.db.chat import messages
from forgeagent.db.config import test_database_url
from forgeagent.db.schema import outbox
from forgeagent.qa.service import expire

from .broker import Unroutable, publish
from .maintenance import maintain
from .service import TaskService, clock, seconds


async def pump(db: AsyncEngine, redis: Redis) -> bool:
    ticket = uuid4()
    async with db.begin() as c:
        row = (
            (
                await c.execute(
                    sa.select(outbox)
                    .where(outbox.c.sent.is_(None), outbox.c.available <= clock())
                    .order_by(outbox.c.available)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return False
        target = outbox.update().where(outbox.c.id == row["id"])
        n = row["tries"] + 1
        await c.execute(target.values(available=clock() + seconds(20), ticket=ticket, tries=n))
    error = None
    try:
        if row["topic"] == "repair":
            await asyncio.to_thread(publish, row["id"], row["task_id"], row["generation"])
        else:
            await redis.publish(f"fa:task:{row['task_id']}", str(row["seq"]))
    except Unroutable:
        error = "UNROUTABLE"
    except Exception:
        error = "DELIVERY_FAILED"
    async with db.begin() as c:
        stmt = target.where(outbox.c.ticket == ticket)
        if error:
            stmt = stmt.values(error=error, available=clock() + seconds(min(60, 2 ** min(n, 6))))
        else:
            stmt = stmt.values(sent=clock(), error=None)
        await c.execute(stmt)
    return True


async def dispatch_chat(db: AsyncEngine) -> bool:
    async with db.begin() as c:
        mid = await c.scalar(
            sa.select(messages.c.id)
            .where(
                messages.c.status == "QUEUED",
                messages.c.due <= clock(),
                messages.c.deadline > clock(),
            )
            .order_by(messages.c.due)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not mid:
            return False
        await c.execute(
            messages.update().where(messages.c.id == mid).values(due=clock() + seconds(30))
        )
    try:
        await asyncio.to_thread(publish, uuid4(), mid, 1, "chat")
    except Exception:
        # Unknown confirmation: the pending row becomes eligible again after its lease.
        return False
    return True


async def dispatch_index(db: AsyncEngine) -> bool:
    from forgeagent.db.indexes import batches, builds

    async with db.begin() as c:
        row = (
            (
                await c.execute(
                    sa.select(batches)
                    .join(builds)
                    .where(
                        builds.c.state == "BUILDING",
                        batches.c.state.in_(("QUEUED", "RUNNING")),
                        batches.c.due <= clock(),
                        sa.or_(batches.c.sent.is_(None), batches.c.sent <= clock() - seconds(30)),
                    )
                    .order_by(batches.c.due)
                    .limit(1)
                    .with_for_update(of=batches, skip_locked=True)
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return False
        target = batches.update().where(
            batches.c.id == row["id"], batches.c.attempt == row["attempt"]
        )
        await c.execute(target.values(sent=clock()))
    try:
        await asyncio.to_thread(
            publish,
            uuid4(),
            row["id"],
            row["attempt"] + 1,
            "index" if row["number"] == 0 else "embed",
        )
    except Exception:
        async with db.begin() as c:
            await c.execute(
                target.values(sent=None, due=clock() + seconds(3), error="DELIVERY_FAILED")
            )
    return True


async def maintenance_loop(engine: AsyncEngine, redis: Redis) -> None:
    while True:
        try:
            await maintain(engine, redis)
        except (SQLAlchemyError, OSError):
            await asyncio.sleep(2)
        else:
            await asyncio.sleep(30)


async def run(mode: str) -> None:
    engine = create_async_engine(
        test_database_url(), hide_parameters=True, pool_size=2, max_overflow=0, pool_timeout=3
    )
    redis = Redis(
        host="127.0.0.1", port=int(os.getenv("FORGEAGENT_REDIS_PORT", "56379")), socket_timeout=1
    )
    cleanup = asyncio.create_task(maintenance_loop(engine, redis)) if mode == "scan" else None
    try:
        while True:
            try:
                if mode == "scan":
                    await TaskService(engine).scan()
                    await expire(engine)
                    await asyncio.sleep(5)
                else:
                    dispatched = await dispatch_index(engine)
                    chat_sent = await dispatch_chat(engine)
                    if not await pump(engine, redis) and not dispatched and not chat_sent:
                        await asyncio.sleep(0.25)
            except (SQLAlchemyError, OSError):
                await asyncio.sleep(2)
    finally:
        if cleanup:
            cleanup.cancel()
            await asyncio.gather(cleanup, return_exceptions=True)
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["relay", "scan"])
    asyncio.run(run(parser.parse_args().mode))
