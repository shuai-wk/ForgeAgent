"""PostgreSQL owns execution. Broker messages and snapshots never grant a lease."""

import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from forgeagent.api.common import Problem, missing
from forgeagent.db.schema import (
    attempts,
    budgets,
    checkpoints,
    events,
    members,
    operations,
    outbox,
    projects,
    records,
    tasks,
    users,
)
from forgeagent.runner.contracts import RunRequest
from forgeagent.runner.workspace import SPEC, digest

Row = dict[str, Any]
FINAL = ("SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT")
ACTIVE = ("RUNNING", "CANCELLING")
clock = sa.func.clock_timestamp


def seconds(n: int) -> timedelta:
    return timedelta(seconds=n)


class Lost(Exception):
    """The worker no longer owns the row."""


@dataclass
class Lease:
    task: UUID
    project: UUID
    attempt: int
    version: int
    revision: str
    checkpoint: UUID | None


async def role(c: AsyncConnection, pid: UUID, user: UUID) -> str | None:
    return await c.scalar(
        sa.select(members.c.role)
        .join(users)
        .where(members.c.user_id == user, members.c.project_id == pid, users.c.enabled)
    )


async def lock_project(c: AsyncConnection, pid: UUID) -> str:
    value = await c.scalar(
        sa.select(projects.c.status).where(projects.c.id == pid).with_for_update()
    )
    if not value:
        raise missing()
    return str(value)


async def locked(c: AsyncConnection, tid: UUID) -> Row:
    pid = await c.scalar(sa.select(tasks.c.project_id).where(tasks.c.id == tid))
    if not pid:
        raise missing()
    status = await lock_project(c, pid)
    row = dict(
        (await c.execute(sa.select(tasks).where(tasks.c.id == tid).with_for_update()))
        .mappings()
        .one()
    )
    row["allowed"] = status == "active" and await role(c, pid, row["creator"]) in (
        "Owner",
        "Developer",
    )
    return row


async def event(
    c: AsyncConnection,
    t: Row,
    state: str,
    phase: str,
    *,
    actor: UUID | None = None,
    request: UUID | None = None,
    dispatch: bool = False,
    **changes: Any,
) -> None:
    seq = t["seq"] + 1
    if t["state"] in FINAL:
        raise Lost()
    if state not in ACTIVE:
        changes["lease"] = None
        if t["state"] in ACTIVE:
            await c.execute(
                attempts.update()
                .where(attempts.c.task_id == t["id"], attempts.c.attempt == t["attempt"])
                .values(closed=clock())
            )
    if state in FINAL:
        await c.execute(
            records.update()
            .where(records.c.resource_id == t["id"])
            .values(expires_at=clock() + seconds(86400))
        )
    values = dict(state=state, phase=phase, seq=seq, **changes)
    update = tasks.update().where(tasks.c.id == t["id"], tasks.c.seq == t["seq"])
    if t["state"] == "RUNNING" and phase in {
        "reproduced",
        "planned",
        "candidate",
        "verified",
        "finished",
    }:
        update = update.where(
            tasks.c.state == "RUNNING",
            tasks.c.attempt == t["attempt"],
            tasks.c.lease > clock(),
            tasks.c.deadline > clock(),
        )
    result = await c.execute(update.values(**values))
    if result.rowcount != 1:
        raise Lost()
    t.update(values)
    await c.execute(
        events.insert().values(
            task_id=t["id"],
            seq=seq,
            state=state,
            phase=phase,
            attempt=t["attempt"],
            actor=actor,
            request_id=request or uuid4(),
        )
    )
    await c.execute(
        outbox.insert().values(
            id=uuid4(),
            task_id=t["id"],
            seq=seq,
            topic="repair" if dispatch else "notify",
            generation=t["generation"],
            available=t["due"] if dispatch else clock(),
        )
    )


async def cancel_locked(
    c: AsyncConnection, t: Row, user: UUID | None = None, request: UUID | None = None
) -> None:
    if t["state"] in FINAL or t["state"] == "CANCELLING":
        return
    running = t["state"] == "RUNNING"
    await event(
        c,
        t,
        "CANCELLING" if running else "CANCELLED",
        "cancel",
        actor=user,
        request=request,
        due=clock() + seconds(60),
    )


async def revoke(
    c: AsyncConnection, pid: UUID, creator: UUID | None, user: UUID, request: UUID
) -> None:
    """Caller already holds the project lock. Invalidate running writers atomically."""
    query = sa.select(tasks).where(tasks.c.project_id == pid, tasks.c.state.not_in(FINAL))
    if creator:
        query = query.where(tasks.c.creator == creator)
    for row in (await c.execute(query.with_for_update())).mappings():
        await cancel_locked(c, dict(row), user, request)


async def authorize(c: AsyncConnection, t: Row, user: UUID) -> None:
    member = await role(c, t["project_id"], user)
    if member != "Owner" and not (member == "Developer" and t["creator"] == user):
        raise missing()


async def guard(c: AsyncConnection, lease: Lease) -> Row:
    t = await locked(c, lease.task)
    now = (await c.execute(sa.select(clock()))).scalar_one()
    if (
        not t["allowed"]
        or t["project_id"] != lease.project
        or t["state"] != "RUNNING"
        or t["attempt"] != lease.attempt
        or t["seq"] != lease.version
        or min(t["lease"], t["deadline"]) <= now
    ):
        raise Lost()
    return t


def fingerprint(data: Row) -> str:
    return digest(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


class TaskService:
    def __init__(self, db: AsyncEngine):
        self.db = db

    async def create(self, pid: UUID, user: UUID, key: str, params: Row, request: UUID) -> UUID:
        async with self.db.begin() as c:
            status = await lock_project(c, pid)
            member = await role(c, pid, user)
            if not member:
                raise missing()
            if member == "Viewer":
                raise Problem(403, "FORBIDDEN", "需要修复权限")
            if status != "active":
                raise Problem(409, "READ_ONLY", "项目已停止写入")
            scope = dict(project_id=pid, user_id=user, operation="repair", key=key)
            previous = (await c.execute(sa.select(records).filter_by(**scope))).mappings().first()
            signature = fingerprint(params)
            now = (await c.execute(sa.select(clock()))).scalar_one()
            if previous:
                if previous["expires_at"] and previous["expires_at"] <= now:
                    await c.execute(
                        records.delete().where(records.c.resource_id == previous["resource_id"])
                    )
                elif previous["request_hash"] != signature:
                    raise Problem(409, "IDEMPOTENCY_CONFLICT", "相同键对应不同请求")
                else:
                    return UUID(str(previous["resource_id"]))
            if (
                params["revision"] not in (SPEC["revision"], SPEC["normal_revision"])
                or params["test_profile"] != SPEC["test_profile_id"]
                or params["instruction"] != SPEC["instruction"]
            ):
                raise Problem(422, "UNREGISTERED", "仅支持已登记的库存题及其正常对照")
            # Serialize admission across projects. Only newly committed rows count.
            await c.execute(sa.text("select pg_advisory_xact_lock(34001)"))
            recent = await c.scalar(
                sa.select(sa.func.count())
                .select_from(tasks)
                .where(tasks.c.creator == user, tasks.c.created_at > clock() - seconds(60))
            )
            if recent and recent >= 5:
                raise Problem(429, "CREATE_LIMIT", "每分钟最多新建五个修复任务", 60)
            waiting = (
                sa.select(sa.func.count())
                .select_from(tasks)
                .where(tasks.c.state.in_(("QUEUED", "RETRY_WAIT")))
            )
            if (await c.scalar(waiting) or 0) >= 100 or (
                await c.scalar(waiting.where(tasks.c.creator == user)) or 0
            ) >= 10:
                raise Problem(429, "QUEUE_FULL", "排队容量不足", 5)
            tid = uuid4()
            await c.execute(
                records.insert().values(
                    **scope, request_hash=signature, resource_id=tid, first_status=202
                )
            )
            await c.execute(
                budgets.insert().values(
                    project_id=pid, task_id=tid, max_calls=12, max_tokens=98304, max_cost=0
                )
            )
            t = dict(
                id=tid,
                project_id=pid,
                creator=user,
                revision=params["revision"],
                profile=params["test_profile"],
                state="QUEUED",
                phase="queued",
                seq=0,
                attempt=0,
                generation=1,
                deadline=now + seconds(1800),
                hard_deadline=now + seconds(4200),
                due=now,
            )
            await c.execute(tasks.insert().values(**t))
            await event(c, t, "QUEUED", "queued", actor=user, request=request, dispatch=True)
            return tid

    async def cancel(self, tid: UUID, user: UUID, request: UUID) -> str:
        async with self.db.begin() as c:
            t = await locked(c, tid)
            await authorize(c, t, user)
            await cancel_locked(c, t, user, request)
            return str(t["state"])

    async def claim(self, tid: UUID, generation: int, worker: str) -> Lease | None:
        async with self.db.begin() as c:
            t = await locked(c, tid)
            now = (await c.execute(sa.select(clock()))).scalar_one()
            if t["state"] != "QUEUED" or t["generation"] != generation or now < t["due"]:
                return None
            if not t["allowed"]:
                await cancel_locked(c, t)
                return None
            if now >= t["deadline"]:
                await event(c, t, "TIMED_OUT", "expired")
                return None
            await c.execute(sa.text("select pg_advisory_xact_lock(34002)"))
            busy = list(
                (
                    await c.scalars(sa.select(tasks.c.project_id).where(tasks.c.state.in_(ACTIVE)))
                ).all()
            )
            if len(busy) >= 2 or t["project_id"] in busy:
                await event(
                    c,
                    t,
                    "QUEUED",
                    "deferred",
                    generation=generation + 1,
                    due=now + seconds(2),
                    dispatch=True,
                )
                return None
            n = t["attempt"] + 1
            deadline = t["deadline"] if n > 1 else min(t["hard_deadline"], now + seconds(600))
            await c.execute(attempts.insert().values(task_id=tid, attempt=n, worker=worker))
            await event(
                c,
                t,
                "RUNNING",
                "claimed",
                attempt=n,
                lease=min(deadline, now + seconds(20)),
                deadline=deadline,
            )
            return Lease(tid, t["project_id"], n, t["seq"], t["revision"], t["checkpoint"])

    async def heartbeat(self, lease: Lease) -> None:
        async with self.db.begin() as c:
            t = await guard(c, lease)
            renewed = await c.execute(
                tasks.update()
                .where(
                    tasks.c.id == lease.task, tasks.c.lease > clock(), tasks.c.deadline > clock()
                )
                .values(lease=sa.func.least(t["deadline"], clock() + seconds(20)))
            )
            if renewed.rowcount != 1:
                raise Lost()

    async def start(self, lease: Lease, grant: RunRequest, stage: str) -> None:
        async with self.db.begin() as c:
            t = await guard(c, lease)
            if (
                grant.task_id,
                grant.project_id,
                grant.attempt_no,
                grant.revision,
                grant.test_profile_id,
            ) != (
                lease.task,
                lease.project,
                lease.attempt,
                lease.revision,
                t["profile"],
            ) or grant.expires_at <= (await c.execute(sa.select(clock()))).scalar_one():
                raise Lost()
            await c.execute(
                operations.insert().values(
                    id=grant.operation_id,
                    task_id=lease.task,
                    attempt=lease.attempt,
                    stage=stage,
                    workspace=grant.workspace_hash,
                )
            )

    async def save(self, lease: Lease, phase: str, payload: Row) -> None:
        cid = uuid4()
        async with self.db.begin() as c:
            t = await guard(c, lease)
            await c.execute(
                checkpoints.insert().values(
                    id=cid,
                    task_id=lease.task,
                    attempt=lease.attempt,
                    parent=t["checkpoint"],
                    payload=payload,
                    digest=fingerprint(payload),
                )
            )
            await event(c, t, "RUNNING", phase, checkpoint=cid)
        lease.version = t["seq"]
        lease.checkpoint = cid

    async def restore(self, lease: Lease) -> Row | None:
        async with self.db.begin() as c:
            t = await guard(c, lease)
            if not t["checkpoint"]:
                return None
            cp = (
                (
                    await c.execute(
                        sa.select(checkpoints).where(
                            checkpoints.c.id == t["checkpoint"], checkpoints.c.task_id == lease.task
                        )
                    )
                )
                .mappings()
                .one()
            )
            payload: Row = cp["payload"]
            if (
                fingerprint(payload) != cp["digest"]
                or payload["revision"] != lease.revision
                or payload["graph"] != "inventory-v1"
            ):
                raise ValueError("invalid checkpoint")
            return payload

    async def finish(self, lease: Lease, report: Row, patch: str | None = None) -> None:
        async with self.db.begin() as c:
            t = await guard(c, lease)
            if patch is not None:
                tests = report.get("tests", [])
                last = tests[-3:]
                if (
                    t["phase"] != "verified"
                    or not patch
                    or len(patch.encode()) > 102400
                    or digest(patch.encode()) != report.get("patch_sha256")
                    or report.get("attempt") != lease.attempt
                    or report.get("revision") != lease.revision
                    or len(tests) < 4
                    or tests[0]["stage"] != "baseline"
                    or tests[0]["result"] != "REPRODUCED"
                    or [x["stage"] for x in last] != ["candidate", "verify", "acceptance"]
                    or any(
                        x["result"] != "PASSED" or x["patch_hash"] != report["patch_sha256"]
                        for x in last
                    )
                    or len({x["workspace"] for x in last}) != 1
                ):
                    raise ValueError("invalid artifact")
                cp = await c.scalar(
                    sa.select(checkpoints.c.payload).where(
                        checkpoints.c.id == t["checkpoint"],
                        checkpoints.c.task_id == lease.task,
                        checkpoints.c.attempt == lease.attempt,
                    )
                )
                if (
                    not cp
                    or cp["patch_hash"] != report["patch_sha256"]
                    or cp["workspace"] != last[0]["workspace"]
                ):
                    raise ValueError("invalid evidence")
            state = "SUCCEEDED" if patch else "FAILED"
            await event(
                c,
                t,
                state,
                "finished",
                report=report,
                patch=patch,
                patch_hash=report.get("patch_sha256") if patch else None,
                error=report.get("error"),
            )

    async def cleaned(self, lease: Lease) -> None:
        async with self.db.begin() as c:
            t = await locked(c, lease.task)
            if t["state"] == "CANCELLING" and t["attempt"] == lease.attempt:
                await event(c, t, "CANCELLED", "cleaned")

    async def scan(self) -> None:
        async with self.db.connect() as c:
            ids = list(await c.scalars(sa.select(tasks.c.id).where(tasks.c.state.not_in(FINAL))))
        for tid in ids:
            async with self.db.begin() as c:
                t = await locked(c, tid)
                now = (await c.execute(sa.select(clock()))).scalar_one()
                state = t["state"]
                if state in FINAL:
                    continue
                if state == "CANCELLING":
                    if now >= t["due"]:
                        await event(c, t, "CANCELLED", "cleanup_pending", error="CLEANUP_PENDING")
                elif not t["allowed"]:
                    await cancel_locked(c, t)
                elif now >= t["deadline"]:
                    await event(c, t, "TIMED_OUT", "expired", error="TIMEOUT")
                elif state == "RUNNING" and now >= t["lease"]:
                    if t["attempt"] >= 3:
                        await event(c, t, "FAILED", "exhausted", error="LEASE_LOST")
                    else:
                        await event(
                            c, t, "RETRY_WAIT", "lease_lost", due=now + seconds(2 ** t["attempt"])
                        )
                elif state == "RETRY_WAIT" and now >= t["due"]:
                    await event(
                        c, t, "QUEUED", "retry", generation=t["generation"] + 1, dispatch=True
                    )
                elif state == "QUEUED" and now >= t["due"] + seconds(30):
                    sent = await c.scalar(
                        sa.select(outbox.c.sent).where(
                            outbox.c.task_id == tid, outbox.c.seq == t["seq"]
                        )
                    )
                    if sent and sent + seconds(30) <= now:
                        await event(
                            c,
                            t,
                            "QUEUED",
                            "redispatch",
                            due=now,
                            generation=t["generation"] + 1,
                            dispatch=True,
                        )
