import asyncio
import secrets
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
import pytest_asyncio
import sqlalchemy as sa
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from forgeagent.api.common import Cache, Problem
from forgeagent.api.main import app
from forgeagent.api.projects import symbol_metadata
from forgeagent.db.schema import audit, users

BASE = "https://test"
AUTH = "/v1/auth/"
P = "/v1/projects"


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setenv("FORGEAGENT_JWT_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("FORGEAGENT_DEMO_REGISTER", "1")
    monkeypatch.setenv("FORGEAGENT_ORIGIN", BASE)
    transport = httpx.ASGITransport(app=app, client=(uuid4().hex, 123))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
            yield c


async def account(c):
    body = {"username": uuid4().hex, "password": secrets.token_urlsafe(18)}
    assert (await c.post(AUTH + "register", json=body)).status_code == 201
    return body


def bearer(data):
    return {"Authorization": "Bearer " + data["access_token"]}


async def login(c):
    body = await account(c)
    response = await c.post(AUTH + "login", json=body)
    assert response.status_code == 200
    data = response.json()
    return body["username"], data["user_id"], bearer(data), data


async def test_credentials(client, caplog):
    r = app.state.resources
    body = await account(client)
    async with r.db.connect() as conn:
        value = await conn.scalar(
            sa.select(users.c.password_hash).where(users.c.username == body["username"])
        )
        assert value.startswith("$argon2id$")
    r.registration = False
    assert (await client.post(AUTH + "register", json=body)).status_code == 403
    failures = []
    for name in [body["username"], uuid4().hex]:
        res = await client.post(
            AUTH + "login", json=dict(body, username=name, password="incorrect!")
        )
        assert res.status_code == 401
        failures.append(res.json()["message"])
    assert failures[0] == failures[1]
    bad = await client.post(AUTH + "login", json=dict(body, role="Owner"))
    assert bad.status_code == 422 and body["password"] not in bad.text
    tokens = (await client.post(AUTH + "login", json=body)).json()
    for secret in [body["password"], tokens["access_token"], tokens["refresh_token"]]:
        assert secret not in caplog.text


async def test_rotation(client):
    _, _, header, data = await login(client)
    key = app.state.resources.key
    claims = jwt.decode(data["access_token"], key, algorithms=["HS256"], audience="forgeagent-api")
    for change in [dict(exp=1), dict(iss="another"), dict(aud="another")]:
        token = jwt.encode(claims | change, key, algorithm="HS256")
        assert (await client.get(P, headers=bearer({"access_token": token}))).status_code == 401

    async def rotate(token):
        return await client.post(AUTH + "refresh", json={"refresh_token": token})

    responses = await asyncio.gather(*(rotate(data["refresh_token"]) for _ in range(2)))
    assert sorted(x.status_code for x in responses) == [200, 401]
    new = next(x.json() for x in responses if x.status_code == 200)
    assert new["access_token"] != data["access_token"]
    for h in [header, bearer(new)]:
        assert (await client.get(P, headers=h)).status_code == 401
    assert (await rotate(new["refresh_token"])).status_code == 401
    _, _, h, other = await login(client)
    assert (await client.post(AUTH + "logout", headers=h)).status_code == 200
    assert (await rotate(other["refresh_token"])).status_code == 401


async def test_browser(client):
    assert "ForgeAgent" in (await client.get("/")).text
    body = await account(client)
    headers = {"Origin": BASE}
    res = await client.post(AUTH + "login?browser=true", headers=headers, json=body)
    assert "access_token" not in res.text and "refresh_token" not in res.text
    cookies = res.headers.get_list("set-cookie")
    assert len(cookies) == 2
    for cookie in cookies:
        assert all(word in cookie for word in ("Secure", "HttpOnly", "SameSite=strict"))
    assert (await client.post(P, json={"name": "demo"}, headers=headers)).status_code == 403
    headers["X-CSRF-Token"] = res.json()["csrf"]
    assert (
        await client.post(P, json={"name": "demo"}, headers=dict(headers, Origin="https://wrong"))
    ).status_code == 403
    assert (await client.post(P, json={"name": "demo"}, headers=headers)).status_code == 201
    assert (await client.post(AUTH + "refresh")).status_code == 403
    assert (await client.post(AUTH + "refresh", headers=headers)).status_code == 200
    assert (await client.get(AUTH + "me")).json()["csrf"] == headers["X-CSRF-Token"]
    assert (await client.post(AUTH + "logout", headers=headers)).status_code == 200
    assert not client.cookies


async def test_roles(client):
    _, owner, h, _ = await login(client)
    dev, uid, d, _ = await login(client)
    viewer, vid, v, _ = await login(client)
    _, _, outside, _ = await login(client)
    project = (await client.post(P, headers=h, json={"name": "one"})).json()
    path = P + "/" + project["id"]
    second = (await client.post(P, headers=outside, json={"name": "two"})).json()
    m = path + "/members"
    assert (await client.get(P + "/" + second["id"], headers=h)).status_code == 404
    assert (await client.get(m + "/" + uid, headers=h)).status_code == 404
    for name, role in [(dev, "Developer"), (viewer, "Viewer")]:
        assert (
            await client.post(m, headers=h, json=dict(username=name, role=role))
        ).status_code == 201
    assert (await client.get(m + "/" + uid, headers=h)).json()["role"] == "Developer"
    for actor, status in [(d, 403), (v, 403), (outside, 404)]:
        assert (await client.delete(m + "/" + owner, headers=actor)).status_code == status
        assert (
            await client.patch(path, headers=actor, json={"archive": True})
        ).status_code == status
    assert (await client.get(path, headers=d)).json()["permissions"]["repair"]
    assert not (await client.get(path, headers=v)).json()["permissions"]["repair"]
    first = (await client.get(m + "?limit=1", headers=v)).json()
    url = m + "?cursor=" + first["next_cursor"]
    assert len((await client.get(url, headers=v)).json()["items"]) == 2
    assert (await client.get(url, headers=d)).status_code == 400
    change = await client.patch(m + "/" + uid, headers=h, json={"role": "Viewer"})
    assert change.status_code == 200
    assert not (await client.get(path, headers=d)).json()["permissions"]["repair"]
    assert (await client.get(m + "/" + uid, headers=h)).json()["role"] == "Viewer"
    assert (await client.delete(m + "/" + vid, headers=h)).status_code == 200
    assert (await client.get(m, headers=v)).status_code == 404
    assert (await client.get(path, headers=h)).json()["permission_version"] == project[
        "permission_version"
    ] + 4
    async with app.state.resources.db.connect() as conn:
        assert await conn.scalar(
            sa.select(audit.c.target).where(
                audit.c.request_id == UUID(change.headers["x-request-id"])
            )
        ) == UUID(uid)


async def test_last_owner_and_delete(client):
    _, uid, h, _ = await login(client)
    name, other, d, _ = await login(client)
    path = P + "/" + (await client.post(P, headers=h, json={"name": "demo"})).json()["id"]
    m = path + "/members"
    assert (await client.delete(m + "/" + uid, headers=h)).status_code == 409
    assert (
        await client.post(m, headers=h, json=dict(username=name, role="Owner"))
    ).status_code == 201
    results = await asyncio.gather(
        *(
            client.patch(m + "/" + user, headers=actor, json={"role": "Viewer"})
            for user, actor in [(uid, h), (other, d)]
        )
    )
    assert sorted(x.status_code for x in results) == [200, 409]
    owner, former = (h, d) if results[0].status_code == 409 else (d, h)
    assert (await client.patch(path, headers=former, json={"archive": True})).status_code == 403
    assert (await client.patch(path, headers=owner, json={"archive": True})).status_code == 200
    assert (await client.patch(path, headers=owner, json={"name": "new"})).status_code == 409

    async def delete(confirm):
        return await client.request(
            "DELETE",
            path,
            headers=owner | {"Idempotency-Key": "test"},
            json={"confirm_name": confirm},
        )

    assert (await delete("wrong")).status_code == 409
    a, b = await asyncio.gather(delete("demo"), delete("demo"))
    assert a.status_code == b.status_code == 202 and a.json() == b.json()
    assert (await delete("wrong")).json()["code"] == "IDEMPOTENCY_CONFLICT"


async def test_cache(client):
    r = app.state.resources
    key = uuid4().hex
    results = await asyncio.gather(
        *(r.cache.limit(key, 3) for _ in range(20)), return_exceptions=True
    )
    assert results.count(None) == 3
    assert all(
        x is None or (isinstance(x, Problem) and x.status == 429 and x.wait > 0) for x in results
    )
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return None

    await asyncio.gather(*(r.cache.lookup(key, load) for _ in range(20)))
    assert calls == 1
    assert await r.cache.lookup(key, load) is None and calls == 1
    _, _, h, _ = await login(client)
    async with Redis(
        host="127.0.0.1", port=1, retry=Retry(NoBackoff(), 0), socket_connect_timeout=0.05
    ) as unavailable:
        original = r.cache
        r.cache = Cache(unavailable)
        try:
            assert (await client.get(P, headers=h)).status_code == 200
            assert await r.cache.lookup(key, load) is None and calls == 2
            with pytest.raises(Problem) as error:
                await r.cache.limit(key, 3, required=True)
            assert error.value.status == 503
        finally:
            r.cache = original


async def test_http_limit(client):
    app.state.resources.registration = False
    body = {"username": "test", "password": secrets.token_hex(10)}
    results = await asyncio.gather(*(client.post(AUTH + "register", json=body) for _ in range(21)))
    limited = [x for x in results if x.status_code == 429]
    assert len(limited) == 1
    assert int(limited[0].headers["Retry-After"]) > 0
    assert limited[0].json()["retryable"]
    assert limited[0].headers["X-Request-ID"] == limited[0].json()["request_id"]


async def test_authorize_before_symbol_cache(client):
    _, _, h, _ = await login(client)
    name, uid, _, _ = await login(client)
    pid = (await client.post(P, headers=h, json={"name": "cache"})).json()["id"]
    path = P + "/" + pid + "/members"
    assert (
        await client.post(path, headers=h, json=dict(username=name, role="Developer"))
    ).status_code == 201
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        return {"line": calls}

    revision = uuid4()

    async def read(generation):
        return await symbol_metadata(
            app.state.resources, UUID(pid), UUID(uid), revision, generation, "cancel", load
        )

    assert await read(1) == await read(1) == {"line": 1}
    assert await read(2) == {"line": 2}
    assert (
        await client.patch(path + "/" + uid, headers=h, json={"role": "Viewer"})
    ).status_code == 200
    assert await read(2) == {"line": 3}
    assert (await client.delete(path + "/" + uid, headers=h)).status_code == 200
    with pytest.raises(Problem) as err:
        await read(2)
    assert err.value.status == 404 and calls == 3
