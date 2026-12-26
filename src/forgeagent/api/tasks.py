import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import Field
from redis.exceptions import RedisError

from forgeagent.db.schema import calls, events, tasks
from forgeagent.runner.workspace import PROFILES, digest, module_for
from forgeagent.tasks import storage
from forgeagent.tasks.service import FINAL, Row, TaskService, authorize
from forgeagent.telemetry import span

from .auth import Actor, Input, check_session
from .common import Problem, missing, resources
from .indexes import Key
from .projects import Size, authorized, page
from .streams import check_offset, connect

router = APIRouter(prefix="/v1")


class Repair(Input):
    require_approval: bool = False
    source_message_id: UUID | None = Field(None, strict=False)
    revision: str = Field(max_length=64)
    instruction: str = Field(max_length=500)
    test_profile: str = Field(max_length=80)


@router.post("/projects/{pid}/tasks", status_code=202)
async def create(
    request: Request,
    who: Actor,
    pid: UUID,
    body: Repair,
    key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_.-]{1,100}$")],
) -> Row:
    await authorized(request, who, pid)
    with span("repair.submit"):
        tid = await TaskService(resources(request).db).create(
            pid,
            who.user,
            key,
            body.model_dump(mode="json", exclude_defaults=True),
            request.state.request_id,
        )
    return {"task_id": tid}


@router.get("/projects/{pid}/metrics")
async def metrics(request: Request, who: Actor, pid: UUID) -> Row:
    project = await authorized(request, who, pid)
    if project["role"] != "Owner":
        raise Problem(403, "FORBIDDEN", "仅负责人可查看运行指标")
    async with resources(request).db.connect() as c:
        states = await c.execute(
            sa.select(tasks.c.state, sa.func.count())
            .where(tasks.c.project_id == pid)
            .group_by(tasks.c.state)
        )
        phases = await c.execute(
            sa.select(events.c.phase, sa.func.count())
            .join(tasks, events.c.task_id == tasks.c.id)
            .where(
                tasks.c.project_id == pid,
                events.c.phase.in_(
                    ("lease_lost", "fallback", "cleanup_pending", "approval_revoked", "expired")
                ),
            )
            .group_by(events.c.phase)
        )
        unknown = await c.scalar(
            sa.select(sa.func.count())
            .select_from(calls)
            .filter_by(project_id=pid, status="UNKNOWN")
        )
        return dict(
            states={k: n for k, n in states},
            recovery={k: n for k, n in phases},
            unknown_calls=unknown,
        )


@router.get("/projects/{pid}/tasks")
async def listing(
    request: Request,
    who: Actor,
    pid: UUID,
    state: str | None = None,
    cursor: str | None = None,
    limit: Size = 20,
) -> Row:
    p = await authorized(request, who, pid)
    if p["role"] == "Viewer":
        raise Problem(403, "FORBIDDEN", "需要修复权限")
    q = sa.select(
        tasks.c.id,
        tasks.c.state,
        tasks.c.phase,
        tasks.c.attempt,
        tasks.c.creator,
        tasks.c.created_at,
        tasks.c.error,
    ).where(tasks.c.project_id == pid)
    if p["role"] != "Owner":
        q = q.where(tasks.c.creator == who.user)
    if state:
        if state not in (
            *FINAL,
            "RUNNING",
            "QUEUED",
            "CANCELLING",
            "RETRY_WAIT",
            "WAITING_APPROVAL",
        ):
            raise Problem(422, "INVALID_STATE", "未知状态")
        q = q.where(tasks.c.state == state)
    async with resources(request).db.connect() as c:
        return await page(
            request,
            c,
            q,
            tasks.c.id,
            f"tasks:{pid}:{who.user}:{p['permission_version']}:{state}",
            cursor,
            limit,
        )


async def read(request: Request, who: Actor, tid: UUID) -> Row:
    async with resources(request).db.connect() as c:
        t = (await c.execute(sa.select(tasks).where(tasks.c.id == tid))).mappings().first()
        if not t:
            raise missing()
        await authorize(c, dict(t), who.user)
        expired = await c.scalar(
            sa.select(
                events.c.created_at + sa.text("interval '7 days'") <= sa.func.clock_timestamp()
            ).where(events.c.task_id == tid, events.c.seq == t["seq"])
        )
        result = dict(t, expired=expired)
    return result


@router.get("/tasks/{tid}")
async def detail(request: Request, who: Actor, tid: UUID) -> Row:
    t = await read(request, who, tid)
    if t["expired"] and t["state"] in FINAL:
        t.update(patch=None, report=None)
    else:
        await storage.check(t)
    async with resources(request).db.connect() as c:
        history = (
            await c.execute(
                sa.select(
                    events.c.seq,
                    events.c.phase,
                    events.c.state,
                    events.c.attempt,
                    events.c.created_at,
                )
                .where(events.c.task_id == tid, events.c.seq <= t["seq"])
                .order_by(events.c.seq)
            )
        ).mappings()
        usage = list((await c.execute(sa.select(calls).where(calls.c.task_id == tid))).mappings())
        count = len(usage)
        costs = []
        for mode in ("replay", "external"):
            group = [x for x in usage if (x["provider"] == "replay") == (mode == "replay")]
            if group:
                costs.append(
                    dict(
                        mode=mode,
                        calls=len(group),
                        settled=str(
                            sum(x["actual_cost"] for x in group if x["status"] == "SETTLED")
                        ),
                        unknown=sum(x["status"] == "UNKNOWN" for x in group),
                        pending=sum(x["status"] == "RESERVED" for x in group),
                        held=str(
                            sum(x["reserved_cost"] for x in group if x["status"] != "SETTLED")
                        ),
                        tokens=sum(
                            (x["input_tokens"] or 0) + (x["output_tokens"] or 0) for x in group
                        ),
                    )
                )

    return {
        key: t[key]
        for key in (
            "id",
            "project_id",
            "creator",
            "revision",
            "state",
            "phase",
            "seq",
            "attempt",
            "created_at",
            "deadline",
            "report",
            "error",
            "patch_hash",
            "patch",
        )
    } | {
        "trace_id": t["workflow"]["traceparent"].split("-")[1]
        if t["workflow"].get("traceparent")
        else None,
        "calls": count,
        "costs": costs,
        "timeline": [dict(x) for x in history],
        "expired": bool(t["expired"]),
        "can_cancel": t["state"] not in FINAL,
        "workflow": {
            k: v
            for k, v in t["workflow"].items()
            if k not in ("frozen", "versions", "object", "traceparent", "remote")
        },
    }


@router.post("/tasks/{tid}/cancel")
async def cancel(request: Request, who: Actor, tid: UUID) -> Row:
    return {
        "state": await TaskService(resources(request).db).cancel(
            tid, who.user, request.state.request_id
        )
    }


@router.get("/tasks/{tid}/events")
async def stream(
    request: Request,
    who: Actor,
    tid: UUID,
    last_event_id: Annotated[int | None, Header(ge=0)] = None,
    after: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    offset = after if last_event_id is None else last_event_id
    t = await read(request, who, tid)
    await check_offset(request, events, "task_id", tid, offset, t["seq"])
    r = resources(request)

    async def generate() -> AsyncIterator[str]:
        cursor = offset
        heartbeat = monotonic()
        channel = r.cache.client.pubsub()
        subscribed = False
        try:
            while True:
                try:
                    await check_session(r, who)
                    row = await read(request, who, tid)
                except Problem:
                    return
                async with r.db.connect() as c:
                    batch = (
                        (
                            await c.execute(
                                sa.select(events)
                                .where(
                                    events.c.task_id == tid,
                                    events.c.seq > cursor,
                                    events.c.seq <= row["seq"],
                                )
                                .order_by(events.c.seq)
                                .limit(100)
                            )
                        )
                        .mappings()
                        .all()
                    )
                for item in batch:
                    cursor = item["seq"]
                    payload = json.dumps(
                        dict(item, version=1, created_at=item["created_at"].isoformat()),
                        default=str,
                    )
                    yield f"id: {cursor}\nevent: task\ndata: {payload}\n\n"
                if cursor < row["seq"]:
                    continue
                if row["state"] in FINAL:
                    return
                yield ""
                if monotonic() - heartbeat >= 15:
                    yield ": heartbeat\n\n"
                    heartbeat = monotonic()
                try:
                    if not subscribed:
                        await channel.subscribe(f"fa:task:{tid}")
                        subscribed = True
                    await channel.get_message(ignore_subscribe_messages=True, timeout=1.0)
                except RedisError:
                    subscribed = False
                    await asyncio.sleep(1)
        finally:
            with suppress(RedisError):
                await channel.aclose()

    return await connect(request, who, generate(), offset == t["seq"] and t["state"] in FINAL)


class Decision(Input):
    version: int = Field(ge=1, le=3)
    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    approve: bool


@router.post("/tasks/{tid}/approval")
async def approval(request: Request, who: Actor, tid: UUID, body: Decision) -> Row:
    return dict(
        state=await TaskService(resources(request).db).approval(
            tid, who.user, request.state.request_id, body.plan_hash, body.approve, body.version
        )
    )


@router.get("/tasks/{tid}/steps")
async def steps(request: Request, who: Actor, tid: UUID) -> Row:
    t = await read(request, who, tid)
    return dict(items=t["workflow"].get("tools", []), plan=t["workflow"].get("plan"))


@router.get("/tasks/{tid}/patches")
async def versions(request: Request, who: Actor, tid: UUID) -> Row:
    t = await read(request, who, tid)
    return dict(
        items=[
            {k: v for k, v in item.items() if k != "patch"}
            for item in t["workflow"].get("versions", [])
        ],
        best=t["workflow"].get("best"),
    )


@router.get("/tasks/{tid}/patches/{number}")
async def candidate(request: Request, who: Actor, tid: UUID, number: int) -> Row:
    t = await read(request, who, tid)
    await storage.check(t)
    for item in t["workflow"].get("versions", []):
        if item["number"] == number:
            return dict(item)
    raise missing()


@router.get("/tasks/{tid}/artifacts/{kind}")
async def download(
    request: Request, who: Actor, tid: UUID, kind: Literal["patch", "report"]
) -> Response:
    t = await read(request, who, tid)
    if t["state"] not in FINAL:
        raise missing()
    await storage.check(t)
    if kind == "patch":
        if t["state"] != "SUCCEEDED":
            raise missing()
        data = t["patch"].encode()
        if digest(data) != t["patch_hash"]:
            raise Problem(409, "DIGEST_MISMATCH", "补丁校验失败")
        media, suffix = "text/x-diff", "patch"
    else:
        data = json.dumps(
            t["report"] or dict(state=t["state"], error=t["error"]),
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
        media, suffix = "application/json", "json"
    return Response(
        data,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{tid}.{suffix}"',
            "X-Content-SHA256": digest(data),
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/tasks/{tid}/reverify", status_code=202)
async def reverify(request: Request, who: Actor, tid: UUID, key: Key) -> Row:
    return await derive(request, who, tid, key, "reverify")


@router.post("/tasks/{tid}/rerun", status_code=202)
async def rerun(request: Request, who: Actor, tid: UUID, key: Key) -> Row:
    return await derive(request, who, tid, key, "rerun")


async def derive(request: Request, who: Actor, tid: UUID, key: str, mode: str) -> Row:
    t = await read(request, who, tid)
    if t["state"] not in FINAL:
        raise Problem(409, "NOT_FINISHED", "原任务未结束")
    spec = PROFILES[module_for(t["revision"])]
    params = dict(
        parent_task_id=str(tid),
        mode=mode,
        revision=t["revision"],
        instruction=spec["instruction"],
        test_profile=t["profile"],
        require_approval=mode == "rerun" and t["workflow"].get("approval", False),
    )
    return dict(
        task_id=await TaskService(resources(request).db).create(
            t["project_id"], who.user, key, params, request.state.request_id
        )
    )
