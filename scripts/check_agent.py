"""Exercise only registered synthetic problems on the temporary trusted test stack."""

import asyncio
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from forgeagent.db.config import test_database_url
from forgeagent.db.schema import calls, members, projects, tasks, users
from forgeagent.runner.workspace import PROFILES, SPEC, digest
from forgeagent.tasks.execution import consume
from forgeagent.tasks.service import TaskService


async def check(name: str, normal: bool = False) -> None:
    db = create_async_engine(test_database_url(), hide_parameters=True)
    svc = TaskService(db)
    owner, pid = uuid4(), uuid4()

    async def read():
        async with db.connect() as c:
            return (await c.execute(sa.select(tasks).where(tasks.c.id == tid))).mappings().one()

    try:
        async with db.begin() as c:
            await c.execute(
                users.insert().values(id=owner, username=owner.hex, password_hash="disabled-demo")
            )
            await c.execute(
                projects.insert().values(id=pid, name=name, max_calls=0, max_tokens=0, max_cost=0)
            )
            await c.execute(members.insert().values(project_id=pid, user_id=owner, role="Owner"))
        spec = PROFILES[name]
        approval = name == "dates"
        params = dict(
            revision=SPEC["normal_revision"] if normal else spec["revision"],
            instruction=spec["instruction"],
            test_profile=spec["test_profile_id"],
        )
        tid = await svc.create(
            pid, owner, uuid4().hex, dict(params, require_approval=approval), uuid4()
        )
        await consume(svc, tid, 1, "demo")
        t = await read()
        print("Agent", name, t["state"], t["error"], flush=True)
        if normal:
            assert t["error"] == "BASELINE_NOT_REPRODUCED" and not t["patch"]
            return
        if approval:
            assert t["state"] == "WAITING_APPROVAL" and not t["lease"]
            await svc.approval(
                tid,
                owner,
                uuid4(),
                t["workflow"]["plan_hash"],
                True,
                t["workflow"]["plan"]["version"],
            )
            await consume(svc, tid, 2, "resume")
            t = await read()
            print("Agent approval", t["state"], t["error"], flush=True)
        assert t["state"] == "SUCCEEDED" and digest(t["patch"].encode()) == t["patch_hash"]
        assert t["workflow"]["best"] == 1 and t["report"]["tests"][-1]["stage"] == "acceptance"
        async with db.connect() as c:
            assert (
                await c.scalar(
                    sa.select(sa.func.count()).select_from(calls).where(calls.c.task_id == tid)
                )
                == 1
            )
        if name == "pagination":
            tid = await svc.create(
                pid,
                owner,
                uuid4().hex,
                dict(params, parent_task_id=str(tid), mode="reverify"),
                uuid4(),
            )
            await consume(svc, tid, 1, "verification")
            checked = await read()
            print("Agent reverify", checked["state"], checked["error"], flush=True)
            assert checked["state"] == "SUCCEEDED" and checked["patch_hash"] == t["patch_hash"]
            async with db.connect() as c:
                assert not await c.scalar(
                    sa.select(calls.c.request_id).where(calls.c.task_id == tid)
                )
    finally:
        await db.dispose()


async def main() -> None:
    await asyncio.gather(check("dates"), check("pagination"))
    await asyncio.gather(check("inventory"), check("inventory", True))


if __name__ == "__main__":
    asyncio.run(main())
