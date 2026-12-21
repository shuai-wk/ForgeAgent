from uuid import UUID, uuid4

import sqlalchemy as sa
from test_identity import P, login
from test_identity import client as client

from forgeagent.api.main import app
from forgeagent.db.indexes import batches, builds, chunks, files, versions
from forgeagent.indexing import build
from forgeagent.indexing.catalog import V1, V2
from forgeagent.tasks.service import clock


async def setup(c):
    _, user, h, _ = await login(c)
    pid = UUID((await c.post(P, headers=h, json={"name": "demo"})).json()["id"])
    return app.state.resources.db, pid, UUID(user), h


async def drain(db, bid):
    for _ in range(8):
        async with db.connect() as c:
            remaining = (
                (
                    await c.execute(
                        sa.select(batches).where(
                            batches.c.build_id == bid, batches.c.state == "QUEUED"
                        )
                    )
                )
                .mappings()
                .all()
            )
            job = (await c.execute(build.details.where(builds.c.id == bid))).mappings().one()
        if not remaining or job["state"] != "BUILDING":
            return job
        for b in remaining:
            if b["attempt"]:
                async with db.begin() as c:
                    await c.execute(
                        batches.update().where(batches.c.id == b["id"]).values(due=clock())
                    )
            await build.run_batch(db, b["id"], b["attempt"] + 1)
            await build.run_batch(db, b["id"], b["attempt"] + 1)
    raise AssertionError("stalled")


async def test_incremental(client):
    db, pid, user, h = await setup(client)

    async def index(revision, full=False):
        job = await build.submit(db, pid, user, "shipping", revision, uuid4().hex, full)
        ready = await drain(db, job["task_id"])
        assert ready["state"] == "READY", ready["error"]
        return ready

    old = await index(V1)
    new = await index(V2)
    assert new["reused"] > 0 and old["reused"] == 0
    full = await index(V2, True)
    assert full["reused"] == 0 and full["manifest"] == new["manifest"]

    async def dump(bid):
        async with db.connect() as c:
            return (
                await c.execute(
                    sa.select(
                        files.c.path,
                        chunks.c.first_line,
                        chunks.c.checksum,
                        chunks.c.embedding.cast(sa.Text),
                    )
                    .join(chunks)
                    .where(files.c.build_id == bid)
                    .order_by(files.c.path, chunks.c.first_line)
                )
            ).all()

    assert await dump(new["id"]) == await dump(full["id"])
    assert "legacy.py" not in new["manifest"]["files"]
    assert "labels.py" in new["manifest"]["files"]
    await build.activate(db, pid, user, new["version_id"], 1)
    async with db.connect() as c:
        assert (
            await c.scalar(sa.select(versions.c.active).where(versions.c.id == new["version_id"]))
            == 1
        )


async def test_search_and_isolation(client, monkeypatch):
    db, pid, user, h = await setup(client)
    name, _, d, _ = await login(client)
    parent = f"{P}/{pid}"
    headers = h | {"Idempotency-Key": "one"}
    path = parent + "/repositories"
    payload = dict(catalog_id="shipping", revision=V1)
    for bad in [
        dict(payload, catalog_id="../private"),
        dict(payload, revision="HEAD"),
        dict(payload, path="/tmp"),
    ]:
        assert (await client.post(path, headers=headers, json=bad)).status_code == 422
    job = (await client.post(path, headers=headers, json=payload)).json()
    assert (await client.post(path, headers=headers, json=payload)).json() == job
    assert (
        await client.post(path, headers=headers, json=dict(payload, revision=V2))
    ).status_code == 409
    vid = job["version_id"]
    body = dict(version_id=vid, question="Parcel.units", top_k=4)

    async def query(actor=h):
        return await client.post(parent + "/search", headers=actor, json=body)

    assert (await query()).status_code == 409
    await drain(db, UUID(job["task_id"]))
    res = (await query()).json()
    assert res["mode"] == "hybrid" and "vector" in res["items"][0]["ranks"]
    hit = next(x for x in res["items"] if x["symbol"] == "Parcel.units")
    url = f"/v1/versions/{vid}/files"
    file = url + "/" + hit["file_id"]
    assert (await client.get(file, headers=d)).status_code == 404
    assert (await query(d)).status_code == 404
    assert (
        await client.post(parent + "/members", headers=h, json=dict(username=name, role="Viewer"))
    ).status_code == 201
    assert (
        await client.post(path, headers=d | {"Idempotency-Key": "other"}, json=payload)
    ).status_code == 403
    assert (await query(d)).status_code == 200
    other = (await client.post(P, headers=h, json={"name": "second"})).json()["id"]
    assert (await client.post(f"{P}/{other}/search", headers=h, json=body)).status_code == 404
    assert len((await client.get(url, headers=d)).json()["items"]) == 4
    assert (await client.get(file + "?start=1&end=999", headers=h)).status_code == 422
    rebuild = await client.post(
        "/v1/repositories/" + job["repository_id"] + "/reindex",
        headers=h | {"Idempotency-Key": "two"},
        json=dict(revision=V1),
    )
    await drain(db, UUID(rebuild.json()["task_id"]))
    assert (await query()).json()["generation"] == 2
    assert (await client.get(file, headers=h)).status_code == 404
    params = dict(start=hit["first_line"], end=hit["last_line"], generation=1)
    assert (await client.get(file, headers=h, params=params)).json()["text"] == hit["text"]
    assert (await client.post(f"/v1/versions/{vid}/activate/1", headers=h)).status_code == 200
    assert (await query()).json()["generation"] == 1

    async def timeout(*args):
        raise TimeoutError

    monkeypatch.setattr("forgeagent.indexing.search.embed", timeout)
    degraded = (await query()).json()
    assert degraded["mode"] == "lexical_only" and degraded["items"]


async def test_interrupted_build(client, monkeypatch):
    db, pid, user, h = await setup(client)

    async def submit():
        return (await build.submit(db, pid, user, "shipping", V1, uuid4().hex, True))["task_id"]

    initial = await drain(db, await submit())
    late = await submit()
    async with db.connect() as c:
        coordinator = await c.scalar(sa.select(batches.c.id).where(batches.c.build_id == late))
    await build.run_batch(db, coordinator, 1)
    current = await submit()
    async with db.connect() as c:
        child = await c.scalar(
            sa.select(batches.c.id).where(batches.c.build_id == late, batches.c.number == 1)
        )
    await build.run_batch(db, child, 1)

    async def timeout(*args):
        raise TimeoutError

    monkeypatch.setattr(build, "embed", timeout)
    failed = await drain(db, current)
    assert failed["state"] == "FAILED" and failed["error"] == "EMBED_TIMEOUT"
    async with db.connect() as c:
        assert await c.scalar(sa.select(builds.c.state).where(builds.c.id == late)) == "SUPERSEDED"
        assert (
            await c.scalar(
                sa.select(versions.c.active).where(versions.c.id == initial["version_id"])
            )
            == 1
        )


async def test_first_failure_retry_and_old_publish(client, monkeypatch):
    db, pid, user, h = await setup(client)

    async def start(rev, reindex=False):
        return await build.submit(
            db, pid, user, "shipping", rev, uuid4().hex, True, reindex=reindex
        )

    first = await start(V1)

    async def invalid(texts):
        raise ValueError("INVALID_VECTOR")

    with monkeypatch.context() as m:
        m.setattr(build, "embed", invalid)
        failed = await drain(db, first["task_id"])
    assert failed["state"] == "FAILED" and failed["active"] is None
    retry = await start(V1, True)
    ready = await drain(db, retry["task_id"])
    assert ready["current_version"] == first["version_id"] and ready["active"] == 2
    old = await start(V1, True)
    newer = await start(V2)
    await drain(db, newer["task_id"])
    history = await drain(db, old["task_id"])
    assert history["current_version"] == newer["version_id"]
    info = await client.get("/v1/index-builds/" + str(old["task_id"]), headers=h)
    assert info.status_code == 200 and all(b["state"] == "DONE" for b in info.json()["batches"])
    assert sum(b["outputs"] for b in info.json()["batches"]) == history["count"]
