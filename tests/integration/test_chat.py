import asyncio
import json
from uuid import UUID, uuid4

import sqlalchemy as sa
from test_identity import P, login
from test_identity import client as client
from test_index import drain, setup

from forgeagent.api.main import app
from forgeagent.db.chat import events, messages, streams
from forgeagent.db.schema import calls
from forgeagent.indexing import build
from forgeagent.indexing.catalog import V1, V2
from forgeagent.qa import service, worker
from forgeagent.tasks.service import clock


async def ready(client):
    db, pid, user, h = await setup(client)
    job = await build.submit(db, pid, user, "shipping", V1, uuid4().hex)
    b = await drain(db, job["task_id"])
    r = await client.post(
        f"{P}/{pid}/conversations", headers=h, json={"version_id": str(b["version_id"])}
    )
    assert r.status_code == 201, r.text
    return db, pid, user, h, r.json()["id"]


def key(h):
    return {**h, "Idempotency-Key": uuid4().hex}


async def test_chat_resume(client):
    db, pid, user, h, cid = await ready(client)
    path = f"/v1/conversations/{cid}/messages"
    k = key(h)

    async def ask():
        return await client.post(path, headers=k, json={"question": "Parcel.units 计重规则？"})

    a, b = await asyncio.gather(ask(), ask())
    assert a.status_code == 202 and a.json() == b.json(), a.text
    mid = UUID(a.json()["message_id"])
    root = f"/v1/messages/{mid}"
    await asyncio.gather(worker.consume(db, mid), worker.consume(db, mid))
    snap = (await client.get(root, headers=h)).json()
    assert snap["status"] == "COMPLETE" and "500" in snap["content"], snap
    assert snap["citations"][0]["revision"] == V1
    s = root + "/events"
    closed = asyncio.Event()
    delivered = []

    async def receive():
        await closed.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body"):
            delivered.append(json.loads(message["body"].split(b"data: ")[1]))
            if len(delivered) == 5:
                closed.set()
                await asyncio.Event().wait()

    scope = dict(
        type="http",
        asgi={"spec_version": "2.3"},
        method="GET",
        scheme="https",
        path=s,
        query_string=b"",
        headers=[(b"authorization", h["Authorization"].encode())],
        client=("test", 123),
    )
    await asyncio.wait_for(app(scope, receive, send), 4)
    assert [e["seq"] for e in delivered] == [1, 2, 3, 4, 5]
    res = await client.get(s + "?after=1", headers={**h, "Last-Event-ID": "5"})
    data = [json.loads(x[6:]) for x in res.text.splitlines() if x.startswith("data: ")]
    assert [d["seq"] for d in data] == list(range(6, snap["seq"] + 1))
    assert data[-1]["kind"] == "end"
    assert (
        "".join(e["payload"]["text"] for e in delivered + data if e["kind"] == "delta")
        == snap["content"]
    )
    async with db.begin() as c:
        await c.execute(events.delete().where(events.c.message_id == mid, events.c.seq <= 3))
    assert (await client.get(s, headers=h)).status_code == 410
    assert (await client.get(root, headers=h)).json() == snap
    assert (await client.get(s + "?after=" + str(snap["seq"]), headers=h)).status_code == 204
    assert (await client.get(s + "?after=999", headers=h)).status_code == 410
    async with db.connect() as c:
        assert (
            await c.scalar(
                sa.select(sa.func.count()).select_from(calls).where(calls.c.task_id == mid)
            )
            == 1
        )
        assert not await c.scalar(sa.select(streams.c.id).where(streams.c.owner == user))
    job = await build.submit(db, pid, user, "shipping", V2, uuid4().hex)
    await drain(db, job["task_id"])
    follow = await service.submit(db, user, UUID(cid), uuid4().hex, "那零克呢？")
    await worker.consume(db, follow)
    m = (await client.get(f"/v1/messages/{follow}", headers=h)).json()
    assert "Parcel.units" in m["context"]["query"] and m["citations"][0]["revision"] == V1
    assert m["context"]["history_ids"][-1] == str(mid)
    _, other, alt, _ = await login(client)
    assert (await client.get(root, headers=alt)).status_code == 404
    assert (
        await client.post(path, headers=key(h), json={"question": "password=example"})
    ).status_code == 422


async def test_interrupted(client, monkeypatch):
    db, pid, user, h, cid = await ready(client)
    mid = await service.submit(db, user, UUID(cid), uuid4().hex, "quote 续重")

    async def truncated(text):
        yield text[:4]

    with monkeypatch.context() as patch:
        patch.setattr(worker, "fragments", truncated)
        await worker.consume(db, mid)
    path = f"/v1/messages/{mid}"
    m = (await client.get(path, headers=h)).json()
    assert m["error"] == "TRUNCATED" and m["content"] == "quot", m
    new = UUID((await client.post(path + "/retry", headers=key(h))).json()["message_id"])
    await worker.consume(db, new)
    retry = (await client.get(f"/v1/messages/{new}", headers=h)).json()
    assert new != mid and retry["retry_of"] == str(mid) and "200" in retry["content"]
    assert (await client.get(path, headers=h)).json() == m
    lost = await service.submit(db, user, UUID(cid), uuid4().hex, "队列部署")
    async with db.begin() as c:
        await c.execute(messages.update().where(messages.c.id == lost).values(deadline=clock()))
    await service.expire(db)
    await worker.consume(db, lost)
    assert (await client.get(f"/v1/messages/{lost}", headers=h)).json()[
        "error"
    ] == "GENERATION_EXPIRED"


async def test_scope_and_limits(client, monkeypatch):
    from forgeagent.api import streams as sse
    from forgeagent.runner.workspace import SPEC

    db, pid, user, h, cid = await ready(client)
    second = UUID((await client.post(P, headers=h, json={"name": "second"})).json()["id"])
    build2 = await build.submit(db, second, user, "inventory", SPEC["revision"], uuid4().hex)
    inventory = await drain(db, build2["task_id"])
    body = {"version_id": str(inventory["version_id"])}
    assert (await client.post(f"{P}/{pid}/conversations", headers=h, json=body)).status_code == 404
    inventory_cid = (await client.post(f"{P}/{second}/conversations", headers=h, json=body)).json()[
        "id"
    ]
    mid = await service.submit(
        db, user, UUID(inventory_cid), uuid4().hex, "为什么取消订单重复退库存？"
    )
    await worker.consume(db, mid)
    draft = await client.get(f"/v1/messages/{mid}/draft", headers=h)
    assert draft.status_code == 200 and draft.json()["params"]["revision"] == SPEC["revision"], (
        draft.text
    )
    job = await build.submit(db, pid, user, "shipping", V2, uuid4().hex)
    new = await drain(db, job["task_id"])

    async def thread(headers):
        return (
            await client.post(
                f"{P}/{pid}/conversations",
                headers=headers,
                json={"version_id": str(new["version_id"])},
            )
        ).json()["id"]

    next_id = await thread(h)
    old = await service.submit(db, user, UUID(cid), uuid4().hex, "quote 续重")
    latest = await service.submit(db, user, UUID(next_id), uuid4().hex, "quote 续重")
    blocked = await client.post(
        f"/v1/conversations/{inventory_cid}/messages", headers=key(h), json={"question": "cancel"}
    )
    assert blocked.status_code == 429 and blocked.headers["Retry-After"]
    await worker.consume(db, latest)
    assert "250" in (await client.get(f"/v1/messages/{latest}", headers=h)).json()["content"]
    path = f"/v1/messages/{old}/events"
    with monkeypatch.context() as patch:
        patch.setattr(sse, "time", lambda: 10**12)
        assert "event: reauth" in (await client.get(path, headers=h)).text
    requests = [asyncio.create_task(client.get(path, headers=h)) for _ in range(3)]
    try:
        for _ in range(100):
            async with db.connect() as c:
                if (
                    await c.scalar(
                        sa.select(sa.func.count())
                        .select_from(streams)
                        .where(streams.c.owner == user)
                    )
                    == 3
                ):
                    break
            await asyncio.sleep(0.03)
        else:
            raise AssertionError("no leases")
        assert (await client.get(path, headers=h)).status_code == 429
    finally:
        await client.post(f"/v1/messages/{old}/cancel", headers=h)
    for result in await asyncio.wait_for(asyncio.gather(*requests), 5):
        assert "CANCELLED" in result.text
    name, uid, v, _ = await login(client)
    members = f"{P}/{pid}/members"
    await client.post(members, headers=h, json={"username": name, "role": "Viewer"})
    own = await thread(v)
    mid = await service.submit(db, UUID(uid), UUID(own), uuid4().hex, "quote")
    root = f"/v1/messages/{mid}"
    assert (await client.get(root, headers=h)).status_code == 404
    assert (await client.get(root + "/draft", headers=v)).status_code == 403
    stream = asyncio.create_task(client.get(root + "/events", headers=v))
    for _ in range(100):
        async with db.connect() as c:
            if await c.scalar(sa.select(streams.c.id).where(streams.c.owner == UUID(uid))):
                break
        await asyncio.sleep(0.03)
    await client.delete(members + "/" + uid, headers=h)
    assert (await asyncio.wait_for(stream, 4)).status_code == 200
    assert (await client.get(root, headers=v)).status_code == 404
    async with db.connect() as c:
        assert (
            await c.scalar(sa.select(messages.c.status).where(messages.c.id == mid)) == "CANCELLED"
        )
        assert not await c.scalar(
            sa.select(streams.c.id).where(streams.c.owner.in_([user, UUID(uid)]))
        )


async def test_degradation_and_grounding(client, monkeypatch):
    import importlib

    from forgeagent.qa.context import Answer

    db, pid, user, h, cid = await ready(client)

    async def timeout(*args):
        raise TimeoutError()

    monkeypatch.setattr(importlib.import_module("forgeagent.indexing.search"), "embed", timeout)

    async def ask(q):
        mid = await service.submit(db, user, UUID(cid), uuid4().hex, q)
        await worker.consume(db, mid)
        return (await client.get(f"/v1/messages/{mid}", headers=h)).json()

    a = await ask("普通地区 501 克运费多少？")
    assert "1000" in a["content"] and len(a["citations"]) == 2, a
    b = await ask("那偏远地区呢？")
    assert b["context"]["retrieval"] == "lexical_only" and "1500" in b["content"], b
    no = await ask("运费由哪家快递公司计算？")
    assert not no["citations"] and "证据不足" in no["content"]
    monkeypatch.setattr(
        worker, "offline_answer", lambda *args: Answer(text="不得展示", sources=[99])
    )
    bad = await ask("quote")
    assert bad["context"]["warning"] == "INVALID_CITATION" and "不得展示" not in bad["content"]
    monkeypatch.setattr(worker, "search", timeout)
    failed = await ask("quote")
    assert failed["status"] == "INCOMPLETE" and failed["error"] == "TIMEOUT"
