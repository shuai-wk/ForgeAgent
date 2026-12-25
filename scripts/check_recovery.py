"""Dedicated worker death drill, invoked by check_database on a disposable stack."""

import asyncio
import json
import os
import sys
from pathlib import Path
from time import time
from uuid import UUID

import sqlalchemy as sa
from check_tasks import seed
from sqlalchemy.ext.asyncio import create_async_engine

from forgeagent.db.config import test_database_url
from forgeagent.db.schema import attempts, events, operations, tasks
from forgeagent.runner.client import Receipt, Runner
from forgeagent.tasks import storage
from forgeagent.tasks.execution import consume
from forgeagent.tasks.service import FINAL, TaskService


async def crash(svc, tid, point):
    def die():
        print(time(), flush=True)
        os._exit(71)

    if point == "claim":
        assert await svc.claim(tid, 1, "fault")
        die()
    if point == "tool":
        original = Runner.receive

        async def receive(self, kind):
            if kind is Receipt:
                await asyncio.sleep(0.5)
                die()
            return await original(self, kind)

        Runner.receive = receive
    if point == "disk":
        write = storage.put

        def staged(*args):
            write(*args)
            die()

        storage.put = staged
    await consume(svc, tid, 1, "fault")
    raise AssertionError("fault missed")


async def trial(svc, tid, point):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, __file__, point, str(tid), stdout=asyncio.subprocess.PIPE
    )
    output, _ = await proc.communicate()
    assert proc.returncode == 71, (point, proc.returncode)
    start = float(output.splitlines()[-1])

    async def row():
        async with svc.db.connect() as c:
            return (await c.execute(sa.select(tasks).where(tasks.c.id == tid))).one()

    expires = (await row()).lease.timestamp()

    async def cleanup():
        while True:
            docker = await asyncio.create_subprocess_exec(
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=forgeagent.task={tid}",
                "--filter",
                "label=forgeagent.attempt=1",
                stdout=asyncio.subprocess.PIPE,
            )
            out, _ = await docker.communicate()
            assert docker.returncode == 0
            if not out.strip():
                return round(time() - start, 3)
            await asyncio.sleep(1)

    while (await row()).state != "QUEUED":
        await svc.scan()
        await asyncio.sleep(0.5)
    cleared = await cleanup()
    await consume(svc, tid, 2, "recovery")
    t = await row()
    async with svc.db.connect() as c:
        claimed = await c.scalar(sa.select(attempts.c.created_at).filter_by(task_id=tid, attempt=2))
        ends = list(
            await c.scalars(
                sa.select(events.c.state).where(events.c.task_id == tid, events.c.state.in_(FINAL))
            )
        )
        runs = list(
            await c.scalars(sa.select(operations.c.stage).filter_by(task_id=tid, attempt=2))
        )
    record = dict(
        point=point,
        expired=round(expires - start, 3),
        claimed=round(claimed.timestamp() - start, 3),
        empty_by=cleared,
        ends=ends,
        runs=runs,
        error=t.error,
    )
    print(json.dumps(record), flush=True)
    return record


async def main():
    db = create_async_engine(test_database_url(), hide_parameters=True)
    svc = TaskService(db)
    try:
        if len(sys.argv) > 1:
            await crash(svc, UUID(sys.argv[2]), sys.argv[1])
            return
        points = ["disk", "tool", "claim"] * 5
        results = []
        for i in range(0, len(points), 2):
            batch = points[i : i + 2]
            await seed(svc, len(batch))
            async with db.connect() as c:
                ids = list(await c.scalars(sa.select(tasks.c.id).where(tasks.c.state == "QUEUED")))
            assert len(ids) == len(batch)
            async with asyncio.timeout(180):
                results.extend(
                    await asyncio.gather(
                        *(trial(svc, t, p) for t, p in zip(ids, batch, strict=True))
                    )
                )
            await asyncio.to_thread(
                Path(".forgeagent/recovery.json").write_text, json.dumps(results, indent=2)
            )
        assert all(
            r["claimed"] <= 35
            and r["empty_by"] <= 60
            and r["ends"] == ["SUCCEEDED"]
            and (r["point"] != "disk" or not r["runs"])
            for r in results
        )
    finally:
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(main())
