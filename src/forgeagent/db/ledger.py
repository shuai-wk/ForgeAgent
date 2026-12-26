"""Short transactions around a provider call. No model I/O under row locks."""

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from forgeagent.llm.contracts import GatewayError, Reservation, Usage
from forgeagent.tasks.service import Lease, guard

from .schema import budgets, calls, circuits, projects


class PostgresLedger:
    def __init__(
        self,
        engine: AsyncEngine,
        lease: Lease | None = None,
        *,
        offline_message: UUID | None = None,
        review: bool = False,
    ) -> None:
        self.engine = engine
        self.review = review
        self.lease = lease
        self.offline_message = offline_message

    async def reserve(self, entry: Reservation) -> None:
        c = calls.c
        scope = c.project_id == entry.project_id
        totals = (
            sa.select(
                sa.func.count(),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.func.coalesce(
                            c.input_tokens + c.output_tokens, c.reserved_input + c.reserved_output
                        )
                    ),
                    0,
                ),
                sa.func.coalesce(sa.func.sum(sa.func.coalesce(c.actual_cost, c.reserved_cost)), 0),
            )
            .select_from(calls)
            .where(scope)
        )
        async with self.engine.begin() as conn:
            # READ COMMITTED: lock first, then count using a fresh statement snapshot.
            project = (
                (
                    await conn.execute(
                        sa.select(projects)
                        .where(projects.c.id == entry.project_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            task = (
                (
                    await conn.execute(
                        sa.select(budgets)
                        .where(
                            budgets.c.project_id == entry.project_id,
                            budgets.c.task_id == entry.task_id,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if self.offline_message:
                from .chat import messages

                if (
                    entry.task_id != self.offline_message
                    or entry.provider != "replay"
                    or entry.reserved_cost
                    or not await conn.scalar(
                        sa.select(messages.c.id)
                        .where(
                            messages.c.id == entry.task_id,
                            messages.c.status == "GENERATING",
                            messages.c.deadline > sa.func.clock_timestamp(),
                        )
                        .with_for_update()
                    )
                ):
                    raise GatewayError("CHAT_INACTIVE")
            if project is None or task is None:
                raise GatewayError("MISSING_BUDGET")
            if self.lease:
                await guard(conn, self.lease)
                if (
                    entry.task_id != self.lease.task
                    or (not self.review and (entry.provider != "replay" or entry.reserved_cost))
                    or (
                        self.review
                        and (
                            entry.provider != "https://api.deepseek.com"
                            or entry.model != "deepseek-flash"
                        )
                    )
                ):
                    raise GatewayError("MISSING_BUDGET")
            for limit, query in (
                (project, totals),
                (task, totals.where(c.task_id == entry.task_id)),
            ):
                if not self.review and (self.lease or self.offline_message) and limit is project:
                    # Local scripted replay consumes only the task's non-billable budget.
                    continue
                count, tokens, cost = (await conn.execute(query)).one()
                if (
                    count >= limit["max_calls"]
                    or tokens + entry.reserved_input + entry.reserved_output > limit["max_tokens"]
                    or cost + entry.reserved_cost > limit["max_cost"]
                ):
                    raise GatewayError("BUDGET_EXHAUSTED")
            if entry.provider != "replay":
                await conn.execute(
                    insert(circuits).values(provider=entry.provider).on_conflict_do_nothing()
                )
                route = circuits.c.provider == entry.provider
                state = (
                    await conn.execute(sa.select(circuits).where(route).with_for_update())
                ).one()
                if state.until:
                    now = (await conn.execute(sa.select(sa.func.clock_timestamp()))).scalar_one()
                    if now < state.until:
                        raise GatewayError("CIRCUIT_OPEN")
                    await conn.execute(
                        circuits.update()
                        .where(route)
                        .values(probe=entry.request_id, until=now + timedelta(seconds=90))
                    )
            statement = insert(calls).values(**entry.model_dump(), status="RESERVED")
            inserted = await conn.scalar(statement.on_conflict_do_nothing().returning(c.request_id))
            if inserted is None:
                raise GatewayError("DUPLICATE_REQUEST")

    async def finish(
        self,
        request_id: UUID,
        usage: Usage | None,
        cost: Decimal | None,
        elapsed_ms: int,
        error: str | None,
    ) -> None:
        async with self.engine.begin() as conn:
            if self.lease:
                await guard(conn, self.lease)
            result = await conn.execute(
                calls.update()
                .returning(calls.c.provider, calls.c.created_at)
                .where(
                    calls.c.request_id == request_id,
                    calls.c.status == "RESERVED",
                )
                .values(
                    status="SETTLED" if usage else "UNKNOWN",
                    actual_cost=cost,
                    input_tokens=usage.input_tokens if usage else None,
                    output_tokens=usage.output_tokens if usage else None,
                    elapsed_ms=elapsed_ms,
                    error_code=error,
                )
            )
            record = result.first()
            if not record:
                raise GatewayError("RESERVATION_NOT_OPEN")
            if record.provider == "replay":
                return
            route = circuits.c.provider == record.provider
            state = (await conn.execute(sa.select(circuits).where(route).with_for_update())).first()
            if (
                not state
                or (state.until and state.probe != request_id)
                or (state.opened and record.created_at < state.opened)
            ):
                return
            if error == "INTERRUPTED" and not state.probe:
                return
            failures = state.failures + 1 if error in ("TIMEOUT", "TRANSIENT", "INTERRUPTED") else 0
            now = sa.func.clock_timestamp()
            await conn.execute(
                circuits.update()
                .where(route)
                .values(
                    failures=failures,
                    probe=None,
                    until=now + timedelta(seconds=30) if failures >= 5 else None,
                    opened=now if failures >= 5 or state.probe else state.opened,
                )
            )
