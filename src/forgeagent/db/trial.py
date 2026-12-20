"""Local paid trial. The authorization UUID identifies a shared, non-resetting project cap."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import create_async_engine

from forgeagent.llm.contracts import GatewayError

from .config import test_database_url
from .ledger import PostgresLedger
from .schema import budgets, projects


@asynccontextmanager
async def trial(
    project: UUID, task: UUID, calls: int, usd: Decimal
) -> AsyncIterator[PostgresLedger]:
    limits = {"max_calls": calls, "max_cost": usd, "max_tokens": calls * 8192}
    engine = create_async_engine(test_database_url())
    try:
        async with engine.begin() as conn:
            await conn.execute(
                insert(projects)
                .values(id=project, name="D8 inventory", **limits)
                .on_conflict_do_nothing()
            )
            record = (
                (await conn.execute(select(projects).where(projects.c.id == project)))
                .mappings()
                .one()
            )
            if record["name"] != "D8 inventory" or any(record[k] != v for k, v in limits.items()):
                raise GatewayError("GRANT_MISMATCH")
            await conn.execute(budgets.insert().values(task_id=task, project_id=project, **limits))
        yield PostgresLedger(engine)
    finally:
        await engine.dispose()
