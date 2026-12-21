"""Run relay and scan in independent processes."""

import argparse
import asyncio
import os
from uuid import uuid4

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from forgeagent.db.config import test_database_url
from forgeagent.db.schema import outbox

from .broker import Unroutable, publish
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


async def run(mode: str) -> None:
    engine = create_async_engine(
        test_database_url(), hide_parameters=True, pool_size=2, max_overflow=0, pool_timeout=3
    )
    redis = Redis(
        host="127.0.0.1", port=int(os.getenv("FORGEAGENT_REDIS_PORT", "56379")), socket_timeout=1
    )
    try:
        while True:
            try:
                if mode == "scan":
                    await TaskService(engine).scan()
                    await asyncio.sleep(5)
                elif not await pump(engine, redis):
                    await asyncio.sleep(0.25)
            except (SQLAlchemyError, OSError):
                await asyncio.sleep(2)
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["relay", "scan"])
    asyncio.run(run(parser.parse_args().mode))
