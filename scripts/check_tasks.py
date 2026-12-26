"""Opt-in fault injection, run only through check_database.py on its disposable stack."""

import asyncio
import os
import secrets
import sys
from contextlib import asynccontextmanager
from time import monotonic
from uuid import uuid4

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine

from forgeagent.db.config import test_database_url
from forgeagent.db.schema import attempts, calls, members, outbox, projects, tasks, users
from forgeagent.runner.workspace import SPEC, digest
from forgeagent.tasks import broker
from forgeagent.tasks.relay import pump
from forgeagent.tasks.service import FINAL, TaskService, clock


async def seed(svc: TaskService, n: int) -> None:
    for i in range(n):
        uid, pid = uuid4(), uuid4()
        async with svc.db.begin() as c:
            if i % 5 == 0:
                owner = uid
                await c.execute(
                    users.insert().values(
                        id=owner, username=owner.hex, password_hash="disabled-demo"
                    )
                )
            await c.execute(
                projects.insert().values(id=pid, name="test", max_calls=0, max_tokens=0, max_cost=0)
            )
            await c.execute(members.insert().values(project_id=pid, user_id=owner, role="Owner"))
        params = dict(
            revision=SPEC["revision"],
            instruction=SPEC["instruction"],
            test_profile=SPEC["test_profile_id"],
        )
        await svc.create(pid, owner, uuid4().hex, params, uuid4())


@asynccontextmanager
async def workers(*kinds: str):
    processes = []
    try:
        for kind in kinds:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, __file__, kind, stdout=asyncio.subprocess.DEVNULL
            )
            processes.append(proc)
        yield processes
    finally:
        for proc in processes:
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()


async def drain(svc: TaskService, redis: Redis, limit: int) -> None:
    start = monotonic()
    scan = start
    while monotonic() - start < limit:
        if monotonic() >= scan:
            await svc.scan()
            scan = monotonic() + 5
        if not await pump(svc.db, redis):
            async with svc.db.connect() as c:
                states = list(
                    await c.scalars(sa.select(tasks.c.state).where(tasks.c.state.not_in(FINAL)))
                )
            if not states:
                return
            await asyncio.sleep(0.2)
    async with svc.db.connect() as c:
        print(
            (
                await c.execute(
                    sa.select(tasks.c.state, tasks.c.phase, tasks.c.attempt, tasks.c.error).limit(6)
                )
            ).all(),
            flush=True,
        )
    raise TimeoutError("backlog")


async def check(mode: str) -> None:
    db = create_async_engine(test_database_url(), hide_parameters=True)
    svc = TaskService(db)
    redis = Redis(host="127.0.0.1", port=int(os.getenv("FORGEAGENT_REDIS_PORT", "56379")))
    try:
        if mode == "interrupt":
            await seed(svc, 1)
            while await pump(db, redis):
                pass
            async with workers("exit_after_plan") as children:
                assert await asyncio.wait_for(children[0].wait(), 100) == 71
            async with db.connect() as c:
                assert (await c.execute(sa.select(tasks.c.state, tasks.c.phase))).one() == (
                    "RUNNING",
                    "planned",
                )
            print("Interrupted active repair at committed plan", flush=True)
            return
        if mode == "resume":
            from forgeagent.db.schema import events
            from forgeagent.tasks.storage import check as verify

            async with workers("repair"):
                await drain(svc, redis, 180)
            async with db.connect() as c:
                row = (await c.execute(sa.select(tasks))).mappings().one()
                assert (
                    row["state"] == "SUCCEEDED"
                    and row["attempt"] == 2
                    and row["report"]["restored"]
                )
                assert list(
                    await c.scalars(sa.select(events.c.state).where(events.c.state.in_(FINAL)))
                ) == ["SUCCEEDED"]
                assert await c.scalar(sa.select(sa.func.count()).select_from(calls)) == 1
            await verify(dict(row, expired=False))
            print("Recovered active repair, one decision and one publication", flush=True)
            return
        if mode == "offline":
            await seed(svc, 1)
            await seed(svc, 1)
            assert await pump(db, redis)
            async with db.connect() as c:
                assert await c.scalar(
                    sa.select(outbox.c.id).where(
                        outbox.c.error == "DELIVERY_FAILED", outbox.c.sent.is_(None)
                    )
                )
            print("Broker offline: 2 committed, failed delivery retained", flush=True)
            return
        async with db.begin() as c:
            row = (
                (await c.execute(sa.select(outbox).order_by(outbox.c.created_at)))
                .mappings()
                .first()
            )
            await c.execute(outbox.update().values(available=clock()))
        args = (row["id"], row["task_id"], 1)
        try:
            await asyncio.to_thread(broker.publish, *args, "no-route")
        except broker.Unroutable:
            print("Mandatory return detected", flush=True)
        else:
            raise AssertionError("missing mandatory return")
        # Confirm at the broker, lose the local acknowledgement, deliver the same ID again.
        await asyncio.to_thread(broker.publish, *args)
        bad_id = uuid4()
        await asyncio.to_thread(broker.publish, bad_id, row["task_id"], 0)
        while await pump(db, redis):
            pass
        async with workers("exit_after_plan", "repair") as procs:
            async with asyncio.timeout(80):
                assert await procs[0].wait() == 71
            print("Worker exited after accepted decision", flush=True)
            start = monotonic()
            async with workers("repair"):
                await drain(svc, redis, 150)
            async with db.connect() as c:
                rows = (await c.execute(sa.select(tasks))).mappings().all()
                print(
                    "Recovery and verification",
                    round(monotonic() - start, 2),
                    [(x["state"], x["attempt"], x["error"]) for x in rows],
                    flush=True,
                )
                assert sorted(x["attempt"] for x in rows) == [1, 2]
                assert await c.scalar(sa.select(sa.func.count()).select_from(calls)) == 2
                for item in rows:
                    assert item["state"] == "SUCCEEDED"
                    assert digest(item["patch"].encode()) == item["patch_hash"]
                    assert item["report"]["restored"] == (item["attempt"] == 2)
                    assert [test["result"] for test in item["report"]["tests"]] == [
                        "REPRODUCED",
                        "PASSED",
                        "PASSED",
                        "PASSED",
                    ]

        def check_dead() -> None:
            with broker.app.connection_for_read() as connection:
                message = broker.dead(connection.channel()).get(no_ack=True)
                assert message and message.headers["id"] == str(bad_id)
                assert message.headers["x-death"][0]["reason"] == "rejected"

        await asyncio.to_thread(check_dead)
        print("Invalid generation dead-lettered", flush=True)
        await seed(svc, 30)
        async with workers("short", "short"):
            await drain(svc, redis, 100)
        async with db.connect() as c:
            trials = (
                await c.execute(
                    sa.select(attempts.c.worker, attempts.c.attempt)
                    .join(tasks, attempts.c.task_id == tasks.c.id)
                    .where(tasks.c.error == "SHORT_CONTROL")
                )
            ).all()
            assert len(trials) == 30 and all(x.attempt == 1 for x in trials)
            assert len({x.worker for x in trials}) == 2
            print("30 short controls, two workers, 30 claims", flush=True)
    finally:
        await redis.aclose()
        await db.dispose()


def worker(kind: str) -> None:
    from forgeagent.tasks import execution

    if kind == "short":

        async def short(service, lease):
            await asyncio.sleep(0.2)
            await service.finish(lease, {"error": "SHORT_CONTROL"})

        execution.execute = short
    if kind == "exit_after_plan":
        original = TaskService.save

        async def crash(self, lease, phase, payload):
            await original(self, lease, phase, payload)
            if phase == "planned":
                os._exit(71)

        TaskService.save = crash
    broker.app.worker_main(
        [
            "worker",
            "-P",
            "solo",
            "-c",
            "1",
            "-Q",
            "fa.repair",
            "-n",
            secrets.token_hex(5) + "@%h",
            "--without-mingle",
            "--without-gossip",
            "--without-heartbeat",
            "-l",
            "ERROR",
        ]
    )


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode in ("offline", "recover", "interrupt", "resume"):
        asyncio.run(check(mode))
    else:
        worker(mode)
