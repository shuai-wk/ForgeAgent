"""PostgreSQL state and storage boundaries. Synthetic receipts exercise publication only."""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from test_chat import key, ready
from test_identity import P
from test_identity import client as client
from test_tasks import PARAMS, setup

from forgeagent.api.main import app
from forgeagent.db import chat, indexes
from forgeagent.db.schema import audit, checkpoints, events, members, tasks
from forgeagent.runner.workspace import digest
from forgeagent.tasks import storage
from forgeagent.tasks.maintenance import maintain
from forgeagent.tasks.service import FINAL, Lost, Paused, TaskService, clock, seconds


@pytest.fixture(autouse=True)
def volume(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGEAGENT_VOLUME", str(tmp_path))
    monkeypatch.delenv("FORGEAGENT_S3_ENDPOINT", raising=False)


async def control(svc, pid, owner):
    tid = await svc.create(pid, owner, uuid4().hex, PARAMS, uuid4())
    lease = await svc.claim(tid, 1, "control")
    patch = "synthetic publication control"
    sha = digest(patch.encode())
    tests = [dict(stage="baseline", result="REPRODUCED")] + [
        dict(stage=x, result="PASSED", patch_hash=sha, workspace="control")
        for x in ("candidate", "verify", "acceptance")
    ]
    report = dict(
        attempt=1, revision=lease.revision, tests=tests, patch_sha256=sha, image="control"
    )
    await svc.save(
        lease,
        "verified",
        dict(
            graph="repair-v2",
            revision=lease.revision,
            patch_hash=sha,
            workspace="control",
            next_node="publish",
            tests=tests,
            image="control",
        ),
    )
    return lease, report, patch


async def test_races(client):
    results = []
    for i in range(20):
        if i % 5 == 0:
            svc, pid, owner, h = await setup(client)
        lease, report, patch = await control(svc, pid, owner)
        tid = lease.task

        async def publish(i=i, svc=svc, lease=lease, report=report, patch=patch):
            if i % 2:
                await asyncio.sleep(0.01)
            await svc.finish(lease, report, patch)

        async def cancel(i=i, svc=svc, tid=tid, owner=owner):
            if not i % 2:
                await asyncio.sleep(0.02)
            return await svc.cancel(tid, owner, uuid4())

        outcome, state = await asyncio.gather(publish(), cancel(), return_exceptions=True)
        await svc.cleaned(lease)
        async with svc.db.connect() as c:
            t = (await c.execute(sa.select(tasks).filter_by(id=tid))).one()
            ends = list(
                await c.scalars(
                    sa.select(events.c.state).where(
                        events.c.task_id == tid, events.c.state.in_(FINAL)
                    )
                )
            )
        assert ends == [t.state]
        if state == "CANCELLING":
            assert (
                isinstance(outcome, Lost)
                and t.state == "CANCELLED"
                and not t.patch
                and "object" not in t.workflow
            )
        else:
            assert outcome is None and state == t.state == "SUCCEEDED" and t.patch == patch
        results.append(
            dict(n=i + 1, cancel=state, final=t.state, artifacts=int(bool(t.patch)), ends=len(ends))
        )
    if os.getenv("FORGEAGENT_CHECK_RECOVERY") == "1":
        await asyncio.to_thread(
            Path(".forgeagent/races.json").write_text, json.dumps(results, indent=2)
        )


async def test_volume(client, monkeypatch):
    svc, pid, owner, h = await setup(client)
    lease, report, patch = await control(svc, pid, owner)
    await svc.finish(lease, report, patch)
    path = f"/v1/tasks/{lease.task}"
    download = path + "/artifacts/patch"
    assert (await client.get(download, headers=h)).text == patch
    obj = next((storage.root() / pid.hex).iterdir())
    await asyncio.to_thread(obj.write_bytes, b"corrupt")
    assert (await client.get(download, headers=h)).status_code == 409
    assert (await client.post(path + "/reverify", headers=key(h))).status_code == 409
    await asyncio.to_thread(obj.unlink)
    assert (await client.get(download, headers=h)).status_code == 503
    async with svc.db.begin() as c:
        await c.execute(
            events.update()
            .where(events.c.task_id == lease.task)
            .values(created_at=clock() - seconds(604801))
        )
    assert (await client.get(download, headers=h)).status_code == 410
    assert (await client.get(path, headers=h)).json()["patch"] is None
    await maintain(svc.db, app.state.resources.cache.client)
    async with svc.db.connect() as c:
        row = (await c.execute(sa.select(tasks).filter_by(id=lease.task))).one()
        assert (
            row.patch == ""
            and row.patch_hash == digest(patch.encode())
            and row.workflow == {"redacted": True}
            and not row.report
        )
        assert not await c.scalar(sa.select(checkpoints.c.id).filter_by(task_id=lease.task))
    async with svc.db.begin() as c:
        await c.execute(
            events.update()
            .where(events.c.task_id == lease.task)
            .values(created_at=clock() - seconds(2592001))
        )
    await maintain(svc.db, app.state.resources.cache.client)
    async with svc.db.connect() as c:
        assert list(await c.scalars(sa.select(events.c.state).filter_by(task_id=lease.task))) == [
            "SUCCEEDED"
        ]
    lease, report, patch = await control(svc, pid, owner)

    def full(*args):
        raise OSError(28, "disk full")

    monkeypatch.setattr(storage, "put", full)
    await svc.finish(lease, report, patch)
    data = (await client.get(f"/v1/tasks/{lease.task}", headers=h)).json()
    assert (
        data["state"] == "FAILED" and data["error"] == "STORAGE_UNAVAILABLE" and not data["patch"]
    )


async def test_fallback_and_backoff(client):
    svc, pid, owner, h = await setup(client)
    tid = await svc.create(pid, owner, "recover", PARAMS, uuid4())
    lease = await svc.claim(tid, 1, "old")
    cp = dict(graph="repair-v2", revision=lease.revision)
    await svc.save(lease, "reproduced", cp)
    parent = lease.checkpoint
    await svc.workflow(lease, dict(tool="read_file"))
    await svc.save(lease, "planned", dict(cp, plan=dict(version=1)))
    async with svc.db.begin() as c:
        await c.execute(
            checkpoints.update().where(checkpoints.c.id == lease.checkpoint).values(payload={})
        )
        await c.execute(tasks.update().where(tasks.c.id == tid).values(lease=clock() - seconds(1)))
    await svc.scan()
    async with svc.db.begin() as c:
        await c.execute(tasks.update().where(tasks.c.id == tid).values(due=clock() - seconds(1)))
    await svc.scan()
    new = await svc.claim(tid, 2, "new")
    assert await svc.restore(new) == cp and new.checkpoint == parent
    assert len((await svc.workflow(new))["tools"]) == 1
    with pytest.raises(Lost):
        await svc.save(lease, "planned", cp)
    async with svc.db.begin() as c:
        await c.execute(tasks.update().where(tasks.c.id == tid).values(lease=clock() - seconds(1)))
    await svc.scan()
    assert await svc.cancel(tid, owner, uuid4()) == "CANCELLED"
    assert await svc.claim(tid, 3, "late") is None
    data = (await client.get(f"{P}/{pid}/metrics", headers=h)).json()
    assert data == dict(
        states={"CANCELLED": 1}, recovery={"lease_lost": 2, "fallback": 1}, unknown_calls=0
    )


async def test_pool(client):
    svc, pid, owner, h = await setup(client)
    tid = await svc.create(pid, owner, "one", PARAMS, uuid4())
    worker = create_async_engine(svc.db.url, pool_size=1, max_overflow=0, pool_timeout=2)
    try:
        maintenance = TaskService(worker)
        lease = await maintenance.claim(tid, 1, "separate")
        async with AsyncExitStack() as stack:
            for _ in range(5):
                await stack.enter_async_context(svc.db.connect())
            async with asyncio.timeout(6):
                a, b, _ = await asyncio.gather(
                    client.get(f"/v1/tasks/{tid}", headers=h),
                    client.post(f"{P}/{pid}/tasks", headers=key(h), json=PARAMS),
                    maintenance.heartbeat(lease),
                )
                assert a.status_code == b.status_code == 503
        assert (await client.get(f"/v1/tasks/{tid}", headers=h)).status_code == 200
        assert svc.db.pool.checkedout() == 0
        await maintenance.finish(lease, dict(error="CONTROL"))
    finally:
        await worker.dispose()


async def test_purge(client):
    db, pid, owner, h, cid = await ready(client)
    svc = TaskService(db)
    redis = app.state.resources.cache.client
    cache = f"fa:symbol:{pid}:control"
    await redis.set(cache, "test")
    lease, report, patch = await control(svc, pid, owner)
    await svc.finish(lease, report, patch)
    tid = await svc.create(pid, owner, "approval", dict(PARAMS, require_approval=True), uuid4())
    waiting = await svc.claim(tid, 1, "worker")
    with pytest.raises(Paused):
        await svc.save(
            waiting,
            "planned",
            dict(plan=dict(version=1), graph="repair-v2", revision=waiting.revision),
        )
    active = await svc.create(pid, owner, "active", PARAMS, uuid4())
    running = await svc.claim(active, 1, "worker")
    path = f"{P}/{pid}"
    assert (await client.patch(path, headers=h, json=dict(archive=True))).status_code == 200
    assert (
        await client.request("DELETE", path, headers=key(h), json=dict(confirm_name="demo"))
    ).status_code == 202
    with pytest.raises(Lost):
        await svc.heartbeat(running)
    await maintain(db, redis)
    assert await redis.exists(cache)
    await svc.cleaned(running)
    proc = await asyncio.create_subprocess_exec(sys.executable, __file__, str(pid))
    try:
        assert await asyncio.wait_for(proc.wait(), 30) == 72
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert not await redis.exists(cache)
    assert not list((storage.root() / pid.hex).iterdir())
    async with db.connect() as c:
        assert await c.scalar(sa.select(tasks.c.id).filter_by(id=active)) == active
        assert not await c.scalar(
            sa.select(audit.c.id).filter_by(project_id=pid, action="cleanup_complete")
        )
    await maintain(db, redis)
    await maintain(db, redis)
    assert not await redis.exists(cache)
    assert not list((storage.root() / pid.hex).iterdir())
    async with db.connect() as c:
        for table in (tasks, members, indexes.repos):
            assert not await c.scalar(sa.select(table.c.project_id).filter_by(project_id=pid))
        assert not await c.scalar(sa.select(chat.threads.c.id).filter_by(id=cid))
        assert (
            len(
                list(
                    await c.scalars(
                        sa.select(audit.c.id).filter_by(project_id=pid, action="cleanup_complete")
                    )
                )
            )
            == 1
        )
    assert (await client.get(path, headers=h)).status_code == 404


async def test_approval_lost_after_resume(client):
    from test_identity import login

    from forgeagent.tasks.service import fingerprint

    svc, pid, owner, h = await setup(client)
    name, uid, d, _ = await login(client)
    path = f"{P}/{pid}/members"
    assert (
        await client.post(path, headers=h, json=dict(username=name, role="Owner"))
    ).status_code == 201
    tid = await svc.create(pid, owner, "approval", dict(PARAMS, require_approval=True), uuid4())
    lease = await svc.claim(tid, 1, "first")
    plan = dict(version=1)
    with pytest.raises(Paused):
        await svc.save(
            lease, "planned", dict(plan=plan, graph="repair-v2", revision=lease.revision)
        )
    assert (
        await client.post(
            f"/v1/tasks/{tid}/approval",
            headers=d,
            json=dict(version=1, plan_hash=fingerprint(plan), approve=True),
        )
    ).status_code == 200
    resumed = await svc.claim(tid, 2, "resume")
    assert (
        await client.patch(path + "/" + uid, headers=h, json=dict(role="Developer"))
    ).status_code == 200
    with pytest.raises(Lost):
        await svc.finish(resumed, dict(error="late"))
    async with svc.db.begin() as c:
        await c.execute(tasks.update().where(tasks.c.id == tid).values(due=clock() - seconds(1)))
    await svc.scan()
    row = (await client.get(f"/v1/tasks/{tid}", headers=h)).json()
    assert row["state"] == "CANCELLED" and row["error"] == "CLEANUP_PENDING"


async def test_failed_commit_collects_orphan(client, monkeypatch):
    import forgeagent.tasks.service as service

    svc, pid, owner, h = await setup(client)
    lease, report, patch = await control(svc, pid, owner)
    original = service.event

    async def fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("rollback")

    with monkeypatch.context() as m:
        m.setattr(service, "event", fail)
        with pytest.raises(RuntimeError, match="rollback"):
            await svc.finish(lease, report, patch)
    async with svc.db.connect() as c:
        t = (await c.execute(sa.select(tasks).filter_by(id=lease.task))).one()
        assert t.state == "RUNNING" and not t.patch and "object" not in t.workflow
    orphan = next((storage.root() / pid.hex).iterdir())
    await asyncio.to_thread(os.utime, orphan, (1, 1))
    await svc.finish(lease, report, patch)
    await maintain(svc.db, app.state.resources.cache.client)
    assert not await asyncio.to_thread(orphan.exists)
    assert (await client.get(f"/v1/tasks/{lease.task}/artifacts/patch", headers=h)).text == patch


async def test_two_projects_stream_revocation(client):
    from uuid import UUID

    from test_identity import login

    svc, pid, owner, h = await setup(client)
    _, other, outsider, external = await setup(client)
    dev, uid, d, _ = await login(client)
    viewer, _, v, _ = await login(client)
    members = f"{P}/{pid}/members"
    for name, role in [(dev, "Developer"), (viewer, "Viewer")]:
        assert (
            await client.post(members, headers=h, json=dict(username=name, role=role))
        ).status_code == 201
    one, two = await asyncio.gather(control(svc, pid, UUID(uid)), control(svc, other, outsider))
    await asyncio.gather(svc.finish(*one), svc.finish(*two))
    path = f"/v1/tasks/{one[0].task}"
    for actor in (v, external):
        for suffix in (
            "",
            "/events",
            "/artifacts/report",
            "/artifacts/patch",
            "/patches/1",
            "/steps",
        ):
            assert (await client.get(path + suffix, headers=actor)).status_code == 404
    for actor, status in ((d, 403), (v, 403), (external, 404)):
        assert (await client.get(f"{P}/{pid}/metrics", headers=actor)).status_code == status
    assert (await client.get(path + "/artifacts/patch", headers=d)).status_code == 200
    tid = await svc.create(pid, UUID(uid), "stream", PARAMS, uuid4())
    stream = f"/v1/tasks/{tid}/events"
    delivered = []

    async def send(message):
        if message.get("body"):
            delivered.append(message["body"])
            if len(delivered) == 1:
                assert (await client.delete(members + "/" + uid, headers=h)).status_code == 200

    async def receive():
        await asyncio.Event().wait()

    scope = dict(
        type="http",
        asgi={"spec_version": "2.3"},
        method="GET",
        scheme="https",
        path=stream,
        query_string=b"",
        headers=[(b"authorization", d["Authorization"].encode())],
        client=("test", 123),
    )
    await asyncio.wait_for(app(scope, receive, send), 5)
    assert len(delivered) == 1 and b"id: 1" in delivered[0]
    assert (await client.get(stream, headers=d)).status_code == 404
    assert (await client.get(path + "/artifacts/patch", headers=d)).status_code == 404
    assert (await client.get(f"/v1/tasks/{tid}", headers=h)).json()["state"] == "CANCELLED"


async def crash_during_cleanup():
    from redis.asyncio import Redis

    from forgeagent.db.config import test_database_url

    db = create_async_engine(test_database_url(), hide_parameters=True)
    redis = Redis(host="127.0.0.1", port=int(os.getenv("FORGEAGENT_REDIS_PORT", "56379")))

    @sa.event.listens_for(db.sync_engine, "after_cursor_execute")
    def exit_before_commit(conn, cursor, statement, parameters, context, many):
        if context.isinsert and context.compiled.statement.table.name == audit.name:
            row = context.compiled_parameters[0]
            if str(row["project_id"]) == sys.argv[1] and row["action"] == "cleanup_complete":
                os._exit(72)

    try:
        await maintain(db, redis)
    finally:
        await redis.aclose()
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(crash_during_cleanup())


async def test_observation(client, monkeypatch):
    monkeypatch.setenv("FORGEAGENT_METRICS_TOKEN", "synthetic")
    monkeypatch.setenv("FORGEAGENT_OBSERVE", "1")
    assert (await client.get("/v1/health/ready")).status_code == 200
    assert (await client.get("/internal/metrics")).status_code == 404
    svc, pid, owner, h = await setup(client)
    lease, report, patch = await control(svc, pid, owner)
    await svc.finish(lease, report, patch)
    metrics = await client.get("/internal/metrics", headers={"Authorization": "Bearer synthetic"})
    assert (
        metrics.status_code == 200 and "SUCCEEDED" in metrics.text and str(pid) not in metrics.text
    )
    body = (await client.get(f"/v1/tasks/{lease.task}", headers=h)).json()
    assert [x["phase"] for x in body["timeline"]][-2:] == ["verified", "finished"]
    assert body["costs"] == [] and "object" not in body["workflow"]
