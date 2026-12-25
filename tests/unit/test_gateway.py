import asyncio
import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from pydantic import BaseModel

from forgeagent.llm.adapters import OpenAICompatible, Replay
from forgeagent.llm.contracts import ChatRequest, GatewayError, Grant, Profile
from forgeagent.llm.gateway import Gateway


class Answer(BaseModel):
    count: int


class Spy:
    def __init__(self):
        self.entries = []
        self.receipts = []

    async def reserve(self, entry):
        self.entries.append(entry)

    async def finish(self, *receipt):
        self.receipts.append(receipt)


ORIGIN = "https://model.example.invalid"
REQUEST = ChatRequest(
    project_id=uuid4(),
    task_id=uuid4(),
    logical_id=uuid4(),
    repository="inventory",
    content_kind="synthetic",
    prompt="test",
    prompt_version="probe-v1",
)
GRANT = Grant(
    project_id=REQUEST.project_id,
    repository="inventory",
    provider=ORIGIN,
    allowed=frozenset({"synthetic"}),
    enabled=True,
)
PROFILE = Profile(
    model="test",
    provider=ORIGIN,
    window=512,
    max_output=64,
    price_version="example",
    input_per_million=Decimal("1"),
    output_per_million=Decimal("2"),
)
BODY = {
    "choices": [
        {"finish_reason": "stop", "message": {"role": "assistant", "content": '{"count":2}'}}
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
}


@pytest.fixture(autouse=True)
def dummy_key(monkeypatch):
    monkeypatch.setenv("FORGEAGENT_MODEL_KEY", "fake-key")


@pytest.mark.parametrize(
    "grant",
    [
        None,
        GRANT.model_copy(update={"enabled": False}),
        GRANT.model_copy(update={"project_id": uuid4()}),
        GRANT.model_copy(update={"provider": "other"}),
        GRANT.model_copy(update={"allowed": frozenset()}),
        GRANT.model_copy(update={"repository": "other"}),
    ],
)
async def test_disabled_means_no_network_or_reservation(grant):
    spy = Spy()
    adapter = OpenAICompatible(ORIGIN, httpx.MockTransport(lambda _: pytest.fail("sent")))
    with pytest.raises(GatewayError, match="EXTERNAL_DISABLED|NOT_AUTHORIZED"):
        await Gateway(adapter, PROFILE, spy, grant=grant).complete(REQUEST, Answer)
    assert spy.entries == []


@pytest.mark.parametrize("text", ["{}", "not JSON", '{"count":"2"}', '{"count":2,"extra":true}'])
async def test_invalid_output_is_charged_but_not_returned(text):
    spy = Spy()
    gateway = Gateway(Replay(text), PROFILE.model_copy(update={"provider": "replay"}), spy)
    with pytest.raises(GatewayError, match="INVALID_OUTPUT"):
        await gateway.complete(REQUEST, Answer)
    assert spy.receipts[0][2] > 0
    assert spy.receipts[0][-1] == "INVALID_OUTPUT"


async def test_transient_retry_reserves_again_and_settles_actual():
    spy = Spy()

    def handler(request):
        assert request.url == ORIGIN + "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer fake-key"
        assert json.loads(request.content)["max_completion_tokens"] == 64
        if len(spy.entries) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json=BODY)

    adapter = OpenAICompatible(ORIGIN, httpx.MockTransport(handler))
    result = await Gateway(adapter, PROFILE, spy, grant=GRANT).complete(REQUEST, Answer)
    assert result.count == 2
    a, b = spy.entries
    assert a.logical_id == b.logical_id and a.request_id != b.request_id
    assert a.reserved_cost == Decimal("0.000260")
    assert spy.receipts[0][2] is None
    assert spy.receipts[1][2] == Decimal("0.000020")


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, {}, "PROVIDER_REJECTED"),
        (302, {}, "PROVIDER_REJECTED"),
        (200, {"choices": []}, "INVALID_RESPONSE"),
        (200, BODY | {"usage": {}}, "INVALID_RESPONSE"),
        (
            200,
            BODY | {"choices": [BODY["choices"][0] | {"finish_reason": "length"}]},
            "INVALID_RESPONSE",
        ),
    ],
)
async def test_do_not_retry_or_follow_redirects(status, body, expected):
    spy = Spy()
    adapter = OpenAICompatible(
        ORIGIN, httpx.MockTransport(lambda _: httpx.Response(status, json=body))
    )
    with pytest.raises(GatewayError, match=expected):
        await Gateway(adapter, PROFILE, spy, grant=GRANT).complete(REQUEST, Answer)
    assert len(spy.entries) == 1
    assert spy.receipts[0][2] is None


async def test_deadline_and_unknown_charge():
    async def wait(request):
        await asyncio.sleep(10)

    adapter = OpenAICompatible(ORIGIN, httpx.MockTransport(wait))
    spy = Spy()
    gateway = Gateway(adapter, PROFILE, spy, grant=GRANT)
    loop = asyncio.get_running_loop()
    with pytest.raises(GatewayError, match="TIMEOUT"):
        await gateway.complete(REQUEST, Answer, deadline=loop.time() - 1)
    assert not spy.entries
    with pytest.raises(GatewayError, match="TIMEOUT"):
        await gateway.complete(REQUEST, Answer, deadline=loop.time() + 0.05)
    assert len(spy.entries) == 1
    assert spy.receipts[0][2] is None


@pytest.mark.parametrize(
    "origin", ["http://a.invalid", "https://key@a.invalid", "https://a.invalid/v1"]
)
def test_reject_unsafe_origins(origin):
    with pytest.raises(ValueError):
        OpenAICompatible(origin)


async def test_price_and_window_preflight():
    spy = Spy()
    adapter = OpenAICompatible(
        ORIGIN, httpx.MockTransport(lambda _: pytest.fail("unexpected network"))
    )
    for change, code in [
        ({"input_per_million": Decimal("0")}, "PRICE_REQUIRED"),
        ({"window": 100}, "WINDOW_EXCEEDED"),
    ]:
        with pytest.raises(GatewayError, match=code):
            await Gateway(adapter, PROFILE.model_copy(update=change), spy, grant=GRANT).complete(
                REQUEST, Answer
            )
    assert not spy.entries


async def test_missing_key_does_not_freeze_quota(monkeypatch):
    monkeypatch.delenv("FORGEAGENT_MODEL_KEY")
    spy = Spy()
    adapter = OpenAICompatible(ORIGIN, httpx.MockTransport(lambda _: pytest.fail("sent")))
    with pytest.raises(GatewayError, match="MISSING_KEY"):
        await Gateway(adapter, PROFILE, spy, grant=GRANT).complete(REQUEST, Answer)
    assert not spy.entries


async def test_retry_limit_is_per_logical_call():
    spy = Spy()
    adapter = OpenAICompatible(ORIGIN, httpx.MockTransport(lambda _: httpx.Response(503)))
    with pytest.raises(GatewayError, match="TRANSIENT"):
        await Gateway(adapter, PROFILE, spy, grant=GRANT).complete(REQUEST, Answer)
    assert [r.attempt for r in spy.entries] == [1, 2, 3]
    assert all(receipt[2] is None for receipt in spy.receipts)


async def test_breaker_single_probe(monkeypatch):
    from forgeagent.llm import gateway

    monkeypatch.setattr(gateway, "_circuits", {})
    now = 100.0
    monkeypatch.setattr(gateway, "monotonic", lambda: now)
    started, release = asyncio.Event(), asyncio.Event()
    spy = Spy()

    async def respond(request):
        if len(spy.entries) <= 5:
            return httpx.Response(429)
        started.set()
        await release.wait()
        return httpx.Response(200, json=BODY)

    def route():
        return Gateway(
            OpenAICompatible(ORIGIN, httpx.MockTransport(respond)),
            PROFILE,
            spy,
            grant=GRANT,
            retries=0,
        )

    for _ in range(5):
        with pytest.raises(GatewayError, match="TRANSIENT"):
            await route().complete(REQUEST, Answer)
    now += 29
    with pytest.raises(GatewayError, match="CIRCUIT_OPEN"):
        await route().complete(REQUEST, Answer)
    assert len(spy.entries) == 5
    now += 1
    probe = asyncio.create_task(route().complete(REQUEST, Answer))
    await asyncio.wait_for(started.wait(), 1)
    with pytest.raises(GatewayError, match="CIRCUIT_OPEN"):
        await route().complete(REQUEST, Answer)
    release.set()
    assert (await probe).count == 2
    assert (await route().complete(REQUEST, Answer)).count == 2
    assert len(spy.entries) == len(spy.receipts) == 7
