"""Explicit, single-project paid inventory review. Never invoked by CI or Web workers."""

import argparse
import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from forgeagent.cli.repair import ORIGIN, profile, publish
from forgeagent.db.config import test_database_url
from forgeagent.db.ledger import PostgresLedger
from forgeagent.db.schema import budgets, calls, members, projects, tasks, users
from forgeagent.llm.adapters import OpenAICompatible
from forgeagent.llm.contracts import Grant
from forgeagent.llm.gateway import Gateway
from forgeagent.runner.workspace import ROOT, SPEC
from forgeagent.tasks.execution import consume
from forgeagent.tasks.service import TaskService


async def review(pid: UUID) -> None:
    adapter = OpenAICompatible(ORIGIN)
    adapter.check_ready()
    db = create_async_engine(test_database_url(), hide_parameters=True, pool_size=2, max_overflow=0)
    svc = TaskService(db)
    uid = uuid4()
    cap = dict(max_calls=6, max_tokens=49152, max_cost=Decimal("0.02"))
    try:
        async with db.begin() as c:
            await c.execute(
                users.insert().values(id=uid, username=uid.hex, password_hash="disabled-demo")
            )
            await c.execute(projects.insert().values(id=pid, name="D36 inventory review", **cap))
            await c.execute(members.insert().values(project_id=pid, user_id=uid, role="Owner"))
        tid = await svc.create(
            pid,
            uid,
            uuid4().hex,
            dict(
                revision=SPEC["revision"],
                instruction=SPEC["instruction"],
                test_profile=SPEC["test_profile_id"],
            ),
            uuid4(),
        )
        async with db.begin() as c:
            await c.execute(budgets.update().where(budgets.c.task_id == tid).values(**cap))
        grant = Grant(
            enabled=True,
            provider=ORIGIN,
            project_id=pid,
            repository="inventory",
            allowed=frozenset({"synthetic"}),
        )
        model = profile(True)
        gateway = Gateway(adapter, model, PostgresLedger(db), grant=grant, retries=0)
        await consume(svc, tid, 1, "review", review=gateway)
        async with db.connect() as c:
            t = (await c.execute(sa.select(tasks).where(tasks.c.id == tid))).mappings().one()
            usage = (
                (await c.execute(sa.select(calls).where(calls.c.task_id == tid))).mappings().all()
            )
        report = dict(
            task_id=str(tid),
            timestamp=datetime.now(UTC).isoformat(),
            case=SPEC["id"],
            status=t["state"],
            error=t["error"],
            model=model.model_dump(mode="json"),
            limits=dict(calls=6, usd="0.02"),
            patch_sha256=t["patch_hash"],
            report=t["report"],
            tools=t["workflow"]["tools"],
            calls=[
                {
                    k: str(r[k])
                    for k in (
                        "request_id",
                        "status",
                        "reserved_cost",
                        "actual_cost",
                        "input_tokens",
                        "output_tokens",
                        "elapsed_ms",
                        "error_code",
                    )
                }
                for r in usage
            ],
        )
        out = await asyncio.to_thread(publish, ROOT / ".forgeagent/runs", report, t["patch"])
        print(
            out,
            t["state"],
            t["error"],
            len(usage),
            sum(
                r["actual_cost"] if r["actual_cost"] is not None else r["reserved_cost"]
                for r in usage
            ),
        )
    finally:
        await db.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--authorized-inventory-review-6-calls-002-usd", type=UUID, required=True, dest="project"
    )
    asyncio.run(review(parser.parse_args().project))
