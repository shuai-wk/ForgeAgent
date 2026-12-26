import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import create_async_engine

from forgeagent.db.config import test_database_url as database_url
from forgeagent.db.ledger import PostgresLedger
from forgeagent.db.schema import budgets, calls, projects
from forgeagent.db.trial import trial
from forgeagent.llm.adapters import Replay
from forgeagent.llm.contracts import ChatRequest, GatewayError, Profile, Reservation
from forgeagent.llm.gateway import Gateway


@pytest_asyncio.fixture
async def engine():
    db = create_async_engine(database_url())
    try:
        async with db.connect() as conn:
            assert await conn.scalar(sa.text("select current_database()")) == "forgeagent_test"
            assert await conn.scalar(sa.text("select version_num from alembic_version")) == "0007"
        yield db
    finally:
        await db.dispose()


async def seed(engine, *, project_limit=10, task_limit=10, tokens=5000, cost="1"):
    project = uuid4()
    task = uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            projects.insert().values(
                id=project,
                name="fixture",
                max_calls=project_limit,
                max_tokens=5000,
                max_cost=Decimal("1"),
            )
        )
        await conn.execute(
            budgets.insert().values(
                task_id=task,
                project_id=project,
                max_calls=task_limit,
                max_tokens=tokens,
                max_cost=Decimal(cost),
            )
        )
    return project, task


def entry(project, task):
    return Reservation(
        request_id=uuid4(),
        project_id=project,
        task_id=task,
        logical_id=uuid4(),
        attempt=1,
        provider="probe",
        model="m",
        price_version="v1",
        prompt_version="v1",
        config_hash="a" * 64,
        reserved_input=100,
        reserved_output=50,
        reserved_cost=Decimal("0.5"),
    )


@pytest.mark.parametrize(
    "limits", [{"project_limit": 1}, {"task_limit": 1}, {"tokens": 150}, {"cost": "0.5"}]
)
async def test_race_and_unknown_remain_charged(engine, limits):
    project, task = await seed(engine, **limits)
    ledger = PostgresLedger(engine)
    results = await asyncio.gather(
        *(ledger.reserve(entry(project, task)) for _ in range(2)), return_exceptions=True
    )
    assert results.count(None) == 1 and any(str(e) == "BUDGET_EXHAUSTED" for e in results)
    async with engine.connect() as conn:
        request_id = (
            await conn.execute(sa.select(calls.c.request_id).where(calls.c.task_id == task))
        ).scalar_one()
    await ledger.finish(request_id, None, None, 50, "TIMEOUT")
    with pytest.raises(GatewayError, match="BUDGET_EXHAUSTED"):
        await PostgresLedger(engine).reserve(entry(project, task))
    with pytest.raises(GatewayError, match="RESERVATION_NOT_OPEN"):
        await ledger.finish(request_id, None, None, 50, "TIMEOUT")


async def test_foreign_project_negative_and_duplicate_rollback(engine):
    project, task = await seed(engine)
    other, _ = await seed(engine)
    ledger = PostgresLedger(engine)
    with pytest.raises(GatewayError, match="MISSING_BUDGET"):
        await ledger.reserve(entry(other, task))
    row = entry(project, task).model_dump() | {"status": "RESERVED"}
    for bad in [{"project_id": other}, {"reserved_cost": -1}, {}]:
        with pytest.raises(sa.exc.IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(calls.insert().values(**row))
                await conn.execute(
                    calls.insert().values(
                        **(
                            row
                            | bad
                            | {
                                "request_id": uuid4(),
                                "logical_id": uuid4() if bad else row["logical_id"],
                            }
                        )
                    )
                )
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    sa.select(sa.func.count()).select_from(calls).where(calls.c.task_id == task)
                )
                == 0
            )


async def test_replay_settles_and_releases_unused_reservation(engine):
    class Answer(BaseModel):
        ok: bool

    project, task = await seed(engine, tokens=220)
    profile = Profile(
        provider="replay",
        model="fixed",
        window=512,
        max_output=64,
        price_version="fake",
        input_per_million=Decimal("1"),
        output_per_million=Decimal("2"),
    )
    gateway = Gateway(Replay('{"ok":true}'), profile, PostgresLedger(engine))
    for _ in range(2):
        prompt = ChatRequest(
            project_id=project,
            task_id=task,
            logical_id=uuid4(),
            repository="inventory",
            content_kind="synthetic",
            prompt="test",
            prompt_version="v1",
        )
        assert (await gateway.complete(prompt, Answer)).ok
    async with engine.connect() as conn:
        rows = (
            (await conn.execute(sa.select(calls).where(calls.c.task_id == task))).mappings().all()
        )
        assert len(rows) == 2
        assert all(
            r["status"] == "SETTLED" and r["actual_cost"] == Decimal("0.000026") for r in rows
        )


async def test_restart_cannot_reuse_unconfirmed_reservation(engine):
    project, task = await seed(engine, project_limit=2)
    first = entry(project, task)
    await PostgresLedger(engine).reserve(first)
    restarted = PostgresLedger(engine)
    with pytest.raises(GatewayError, match="DUPLICATE_REQUEST"):
        await restarted.reserve(first.model_copy(update={"request_id": uuid4()}))
    await restarted.reserve(entry(project, task))
    with pytest.raises(GatewayError, match="BUDGET_EXHAUSTED"):
        await restarted.reserve(entry(project, task))


async def test_trial_preserves_authorization_across_runs(engine):
    project, task = uuid4(), uuid4()
    async with trial(project, task, 1, Decimal("0.02")) as ledger:
        item = entry(project, task).model_copy(update={"reserved_cost": Decimal("0.01")})
        await ledger.reserve(item)
    another = uuid4()
    async with trial(project, another, 1, Decimal("0.02")) as ledger:
        with pytest.raises(GatewayError, match="BUDGET_EXHAUSTED"):
            await ledger.reserve(
                item.model_copy(update={"task_id": another, "request_id": uuid4()})
            )
    with pytest.raises(GatewayError, match="GRANT_MISMATCH"):
        async with trial(project, uuid4(), 2, Decimal("0.02")):
            pytest.fail("increasing an existing grant should fail")


async def test_provider_circuit(engine):
    from forgeagent.db.schema import circuits

    provider = uuid4().hex

    def request(pair):
        return entry(*pair).model_copy(update=dict(provider=provider, reserved_cost=Decimal("0")))

    a, b = await seed(engine), await seed(engine)
    ledger = PostgresLedger(engine)
    for _ in range(5):
        item = request(a)
        await ledger.reserve(item)
        await ledger.finish(item.request_id, None, None, 2, "TRANSIENT")
    with pytest.raises(GatewayError, match="CIRCUIT_OPEN"):
        await PostgresLedger(engine).reserve(request(b))
    async with engine.begin() as c:
        await c.execute(
            circuits.update().where(circuits.c.provider == provider).values(until=sa.func.now())
        )
    candidates = [request(a), request(b)]
    outcomes = await asyncio.gather(
        *(PostgresLedger(engine).reserve(x) for x in candidates), return_exceptions=True
    )
    assert sorted(map(str, outcomes)) == ["CIRCUIT_OPEN", "None"]
    await ledger.finish(
        candidates[outcomes.index(None)].request_id, None, None, 2, "INVALID_OUTPUT"
    )
    await ledger.reserve(request(b))
