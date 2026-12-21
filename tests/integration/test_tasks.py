import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_identity import P, login
from test_identity import client as client

from forgeagent.api.main import app
from forgeagent.db.schema import attempts, budgets, events, outbox, records, tasks
from forgeagent.runner.workspace import SPEC
from forgeagent.tasks.service import Lost, TaskService, clock, seconds

PARAMS = dict(
    revision=SPEC["revision"], test_profile=SPEC["test_profile_id"], instruction=SPEC["instruction"]
)


async def setup(c):
    _, uid, h, _ = await login(c)
    pid = (await c.post(P, headers=h, json={"name": "demo"})).json()["id"]
    return TaskService(app.state.resources.db), UUID(pid), UUID(uid), h


async def test_admission(client):
    svc, pid, user, h = await setup(client)
    path = f"{P}/{pid}/tasks"

    async def submit(key="same", actor=h, body=PARAMS):
        return await client.post(path, headers=actor | {"Idempotency-Key": key}, json=body)

    responses = await asyncio.gather(*(submit() for _ in range(20)))
    assert all(r.status_code == 202 for r in responses)
    assert len({r.json()["task_id"] for r in responses}) == 1
    tid = UUID(responses[0].json()["task_id"])
    async with svc.db.connect() as c:
        for table in (events, outbox, budgets):
            assert (
                await c.scalar(
                    sa.select(sa.func.count()).select_from(table).where(table.c.task_id == tid)
                )
                == 1
            )
    assert (await submit(body=dict(PARAMS, instruction="different"))).status_code == 409
    assert (
        await submit("invalid", body=dict(PARAMS, instruction="unregistered"))
    ).status_code == 422
    name, _, d, _ = await login(client)
    path2 = f"/v1/tasks/{tid}"
    assert (await client.get(path2, headers=d)).status_code == 404
    await client.post(f"{P}/{pid}/members", headers=h, json=dict(username=name, role="Developer"))
    other = await submit(actor=d)
    assert other.status_code == 202 and other.json()["task_id"] != str(tid)
    assert (await client.get(path2, headers=d)).status_code == 404
    assert len((await client.get(path, headers=d)).json()["items"]) == 1
    for i in range(4):
        assert (await submit(str(i))).status_code == 202
    assert (await submit("overflow")).status_code == 429
    assert (await submit()).json() == responses[0].json()
    assert (await client.post(path2 + "/cancel", headers=h)).json()["state"] == "CANCELLED"
    async with svc.db.begin() as c:
        await c.execute(
            records.update()
            .where(records.c.resource_id == tid)
            .values(expires_at=clock() - seconds(1))
        )
        await c.execute(
            tasks.update().where(tasks.c.id == tid).values(created_at=clock() - seconds(65))
        )
    assert (await submit()).json()["task_id"] != str(tid)
    await client.patch(f"{P}/{pid}", headers=h, json={"archive": True})


async def test_rollback(client, monkeypatch):
    svc, pid, user, _ = await setup(client)
    from forgeagent.tasks import service

    async def fail(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(service, "event", fail)
    with pytest.raises(RuntimeError):
        await svc.create(pid, user, "key", PARAMS, uuid4())
    async with svc.db.connect() as c:
        for table in (tasks, records, budgets):
            assert not await c.scalar(
                sa.select(sa.func.count()).select_from(table).where(table.c.project_id == pid)
            )


async def test_reclaim_and_events(client):
    svc, pid, user, h = await setup(client)
    tid = await svc.create(pid, user, "one", PARAMS, uuid4())
    results = await asyncio.gather(*(svc.claim(tid, 1, "worker") for _ in range(6)))
    assert results.count(None) == 5
    old = next(x for x in results if x)
    await svc.heartbeat(old)
    cp = dict(graph="inventory-v1", revision=old.revision)
    await svc.save(old, "reproduced", cp)

    async def expire(**changes):
        async with svc.db.begin() as c:
            await c.execute(tasks.update().where(tasks.c.id == tid).values(**changes))

    await expire(lease=clock() - seconds(1))
    with pytest.raises(Lost):
        await svc.heartbeat(old)
    await svc.scan()
    assert not await svc.claim(tid, 1, "late")
    await expire(due=clock() - seconds(1))
    await svc.scan()
    new = await svc.claim(tid, 2, "new")
    assert new.attempt == 2 and await svc.restore(new) == cp
    with pytest.raises(Lost):
        await svc.save(old, "late", cp)
    with pytest.raises(Lost):
        await svc.finish(old, {"error": "late"})
    with pytest.raises(Lost):
        await svc.start(old, None, "verify")
    await svc.finish(new, {"error": "CONTROL"})
    async with svc.db.connect() as c:
        assert not await c.scalar(
            sa.select(attempts.c.task_id).where(
                attempts.c.task_id == tid, attempts.c.closed.is_(None)
            )
        )
    path = f"/v1/tasks/{tid}/events"

    async def ids(offset):
        res = await client.get(path, headers=h | {"Last-Event-ID": str(offset)})
        assert res.headers["content-type"].startswith("text/event-stream")
        return [int(line[4:]) for line in res.text.splitlines() if line.startswith("id: ")]

    assert await ids(0) == list(range(1, 8))
    assert await ids(5) == [6, 7] and await ids(7) == []
    assert (await client.get(path, headers=h | {"Last-Event-ID": "99"})).status_code == 410


async def test_cancel_slots_and_timeout(client):
    svc, pid, user, h = await setup(client)
    a, b, d = [await svc.create(pid, user, key, PARAMS, uuid4()) for key in "abd"]
    lease = await svc.claim(a, 1, "w")
    assert not await svc.claim(b, 1, "other")
    assert await svc.cancel(a, user, uuid4()) == "CANCELLING"
    with pytest.raises(Lost):
        await svc.finish(lease, {"error": "late"})
    await svc.cleaned(lease)
    assert await svc.cancel(a, user, uuid4()) == "CANCELLED"
    async with svc.db.begin() as c:
        await c.execute(tasks.update().where(tasks.c.id == b).values(deadline=clock() - seconds(1)))
    await svc.scan()
    assert (await client.get(f"/v1/tasks/{b}", headers=h)).json()["state"] == "TIMED_OUT"
    lease = await svc.claim(d, 1, "w")
    await client.patch(f"{P}/{pid}", headers=h, json={"archive": True})
    with pytest.raises(Lost):
        await svc.heartbeat(lease)
    await svc.cleaned(lease)


async def test_developer_loses_write_access(client):
    svc, pid, owner, h = await setup(client)
    name, uid, d, _ = await login(client)
    path = f"{P}/{pid}/members"
    assert (
        await client.post(path, headers=h, json=dict(username=name, role="Developer"))
    ).status_code == 201
    tid = await svc.create(pid, UUID(uid), "demo", PARAMS, uuid4())
    lease = await svc.claim(tid, 1, "w")
    with pytest.raises(ValueError):
        await svc.finish(lease, {}, "unverified")
    assert (
        await client.patch(path + "/" + uid, headers=h, json={"role": "Viewer"})
    ).status_code == 200
    with pytest.raises(Lost):
        await svc.save(lease, "verified", {})
    assert (await client.get(f"/v1/tasks/{tid}/events", headers=d)).status_code == 404
    await svc.cleaned(lease)
    data = (await client.get(f"/v1/tasks/{tid}", headers=h)).json()
    assert data["state"] == "CANCELLED" and not data["patch"]


async def test_terminal_race_and_retry_expiry(client):
    svc, pid, owner, h = await setup(client)
    tid = await svc.create(pid, owner, "race", PARAMS, uuid4())
    lease = await svc.claim(tid, 1, "w")
    result, state = await asyncio.gather(
        svc.finish(lease, {"error": "CONTROL"}),
        svc.cancel(tid, owner, uuid4()),
        return_exceptions=True,
    )
    assert (state == "FAILED" and result is None) or (
        state == "CANCELLING" and isinstance(result, Lost)
    )
    await svc.cleaned(lease)
    async with svc.db.connect() as c:
        assert (
            await c.scalar(
                sa.select(sa.func.count())
                .select_from(events)
                .where(events.c.task_id == tid, events.c.state.in_(["FAILED", "CANCELLED"]))
            )
            == 1
        )
    tid = await svc.create(pid, owner, "retry", PARAMS, uuid4())
    for n in range(1, 4):
        lease = await svc.claim(tid, n, "w")
        assert lease.attempt == n
        async with svc.db.begin() as c:
            await c.execute(
                tasks.update().where(tasks.c.id == tid).values(lease=clock() - seconds(1))
            )
        await svc.scan()
        if n < 3:
            async with svc.db.begin() as c:
                await c.execute(
                    tasks.update().where(tasks.c.id == tid).values(due=clock() - seconds(1))
                )
            await svc.scan()
    assert (await client.get(f"/v1/tasks/{tid}", headers=h)).json()["error"] == "LEASE_LOST"
