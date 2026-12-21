import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_identity import P, login
from test_identity import client as client
from test_tasks import PARAMS, setup

from forgeagent.db.schema import attempts, tasks
from forgeagent.tasks.service import Lost, Paused, clock, fingerprint, seconds


async def test_approval(client):
    svc, pid, user, h = await setup(client)
    name, dev, d, _ = await login(client)
    await client.post(f"{P}/{pid}/members", headers=h, json=dict(username=name, role="Developer"))
    plan = dict(version=1, files=["inventory.py"], intent="fix")

    async def paused():
        r = await client.post(
            f"{P}/{pid}/tasks",
            headers={**d, "Idempotency-Key": uuid4().hex},
            json=dict(PARAMS, require_approval=True),
        )
        from uuid import UUID

        tid = UUID(r.json()["task_id"])
        lease = await svc.claim(tid, 1, "demo")
        with pytest.raises(Paused):
            await svc.save(
                lease, "planned", dict(plan=plan, graph="repair-v2", revision=lease.revision)
            )
        with pytest.raises(Lost):
            await svc.heartbeat(lease)
        async with svc.db.connect() as c:
            assert not await c.scalar(
                sa.select(attempts.c.task_id).where(
                    attempts.c.task_id == tid, attempts.c.closed.is_(None)
                )
            )
        return tid

    tid = await paused()

    async def decide(tid, headers=h, approve=True, token=None):
        return await client.post(
            f"/v1/tasks/{tid}/approval",
            headers=headers,
            json=dict(version=1, approve=approve, plan_hash=token or fingerprint(plan)),
        )

    assert (await decide(tid, d)).status_code == 403
    assert (await decide(tid, token="f" * 64)).status_code == 409
    assert sorted(r.status_code for r in await asyncio.gather(decide(tid), decide(tid))) == [
        200,
        409,
    ]
    assert not await svc.claim(tid, 1, "stale")
    resume = await svc.claim(tid, 2, "accepted")
    assert resume.attempt == 2 and (await svc.restore(resume))["plan"] == plan
    await svc.finish(resume, dict(error="CONTROL"))
    second = await paused()
    assert (await decide(second, approve=False)).json()["state"] == "CANCELLED"
    assert (await client.get(f"/v1/tasks/{second}/artifacts/patch", headers=h)).status_code == 404
    report = await client.get(f"/v1/tasks/{second}/artifacts/report", headers=h)
    assert report.json()["error"] == "APPROVAL_REJECTED"
    third = await paused()
    async with svc.db.begin() as c:
        await c.execute(
            tasks.update().where(tasks.c.id == third).values(deadline=clock() - seconds(1))
        )
    assert (await decide(third)).status_code == 409
    await svc.scan()
    assert (await client.get(f"/v1/tasks/{third}", headers=h)).json()["state"] == "TIMED_OUT"


async def test_abandoned_reservation_and_replay(client):
    from decimal import Decimal

    from test_postgres import entry

    from forgeagent.db.ledger import PostgresLedger
    from forgeagent.db.schema import calls
    from forgeagent.llm.contracts import GatewayError

    svc, pid, user, h = await setup(client)
    tid = await svc.create(pid, user, "abandoned", PARAMS, uuid4())
    lease = await svc.claim(tid, 1, "worker")
    reservation = entry(pid, tid).model_copy(
        update=dict(provider="replay", reserved_cost=Decimal(0))
    )
    await PostgresLedger(svc.db, lease).reserve(reservation)
    async with svc.db.begin() as c:
        await c.execute(tasks.update().where(tasks.c.id == tid).values(lease=clock() - seconds(1)))
    await svc.scan()
    async with svc.db.begin() as c:
        assert (
            await c.scalar(
                sa.select(calls.c.status).where(calls.c.request_id == reservation.request_id)
            )
            == "UNKNOWN"
        )
        await c.execute(tasks.update().where(tasks.c.id == tid).values(due=clock() - seconds(1)))
    await svc.scan()
    new = await svc.claim(tid, 2, "replacement")
    with pytest.raises(GatewayError, match="DUPLICATE_REQUEST"):
        await PostgresLedger(svc.db, new).reserve(reservation)
    await svc.finish(new, dict(error="CONTROL"))
    path = f"/v1/tasks/{tid}"
    headers = {**h, "Idempotency-Key": "rerun"}
    assert (await client.post(path + "/reverify", headers=headers)).status_code == 409
    rerun = await client.post(path + "/rerun", headers=headers)
    assert rerun.status_code == 202 and rerun.json()["task_id"] != str(tid)
    assert (await client.post(path + "/rerun", headers=headers)).json() == rerun.json()
    await client.post("/v1/tasks/" + rerun.json()["task_id"] + "/cancel", headers=h)
