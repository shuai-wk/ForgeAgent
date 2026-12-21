"""Private, immutable-build conversations. Message rows are the durable dispatch log."""

from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from forgeagent.api.common import Problem, missing
from forgeagent.db.chat import events, messages, threads
from forgeagent.db.indexes import builds, repos, versions
from forgeagent.db.schema import budgets, records
from forgeagent.indexing.search import resolve
from forgeagent.tasks.service import clock, fingerprint, lock_project, role, seconds

from .context import MODEL, PROFILE, Row, sensitive

OPEN = ("QUEUED", "GENERATING")
scope = threads.join(builds).join(versions).join(repos)
details = sa.select(
    threads,
    builds.c.version_id,
    builds.c.generation,
    versions.c.revision,
    repos.c.catalog,
    repos.c.project_id,
).select_from(scope)


async def access(c: AsyncConnection, uid: UUID, cid: UUID, *, write: bool = False) -> Row:
    row = (
        (await c.execute(details.where(threads.c.id == cid, threads.c.owner == uid)))
        .mappings()
        .first()
    )
    if not row:
        raise missing()
    pid = row["project_id"]
    state = await lock_project(c, pid) if write else None
    if not await role(c, pid, uid):
        raise missing()
    if write and state != "active":
        raise Problem(409, "READ_ONLY", "项目已停止写入")
    return dict(row)


async def create(
    db: AsyncEngine, uid: UUID, pid: UUID, vid: UUID, generation: int | None, title: str
) -> Row:
    if sensitive(title):
        raise Problem(422, "SENSITIVE", "请移除敏感信息")
    job = await resolve(db, uid, vid, generation, pid)
    async with db.begin() as c:
        if await lock_project(c, pid) != "active":
            raise Problem(409, "READ_ONLY", "项目已停止写入")
        if not await role(c, pid, uid):
            raise missing()
        cid = uuid4()
        await c.execute(threads.insert().values(id=cid, owner=uid, title=title, build_id=job["id"]))
        return await access(c, uid, cid)


async def event(c: AsyncConnection, mid: UUID, kind: str, payload: Row, **changes: object) -> None:
    seq = await c.scalar(
        messages.update()
        .where(messages.c.id == mid)
        .values(seq=messages.c.seq + 1, **changes)
        .returning(messages.c.seq)
    )
    await c.execute(events.insert().values(message_id=mid, seq=seq, kind=kind, payload=payload))


async def close(c: AsyncConnection, mid: UUID, status: str, error: str | None = None) -> None:
    if error:
        await event(c, mid, "error", {"code": error})
    await event(c, mid, "end", dict(status=status), status=status, error=error, due=None)
    await c.execute(
        records.update()
        .where(records.c.resource_id == mid)
        .values(expires_at=clock() + seconds(86400))
    )


async def revoke(c: AsyncConnection, pid: UUID, uid: UUID | None) -> None:
    q = sa.select(threads.c.id).select_from(scope).where(repos.c.project_id == pid)
    if uid:
        q = q.where(threads.c.owner == uid)
    for mid in await c.scalars(
        sa.select(messages.c.id)
        .where(messages.c.conversation_id.in_(q), messages.c.status.in_(OPEN))
        .with_for_update()
    ):
        await close(c, mid, "CANCELLED", "ACCESS_REVOKED")


async def lookup(
    c: AsyncConnection, uid: UUID, mid: UUID, *, write: bool = False
) -> tuple[Row, Row]:
    cid = await c.scalar(
        sa.select(messages.c.conversation_id).where(
            messages.c.id == mid, messages.c.role == "assistant"
        )
    )
    if not cid:
        raise missing()
    thread = await access(c, uid, cid, write=write)
    query = sa.select(messages).where(messages.c.id == mid)
    row = (await c.execute(query.with_for_update() if write else query)).mappings().one()
    return thread, dict(row)


async def submit(
    db: AsyncEngine, uid: UUID, cid: UUID, key: str, question: str, retry: UUID | None = None
) -> UUID:
    if sensitive(question):
        raise Problem(422, "SENSITIVE", "请移除密钥、口令或令牌")
    async with db.begin() as c:
        t = await access(c, uid, cid, write=True)
        pid = t["project_id"]
        identity = dict(user_id=uid, project_id=pid, operation="question", key=key)
        signature = fingerprint(dict(thread=str(cid), question=question, retry=str(retry)))
        prior = (await c.execute(sa.select(records).filter_by(**identity))).mappings().first()
        if prior:
            if prior["request_hash"] != signature:
                raise Problem(409, "IDEMPOTENCY_CONFLICT", "幂等键冲突")
            return UUID(str(prior["resource_id"]))
        await c.execute(sa.text("select pg_advisory_xact_lock(hashtext(:uid))"), {"uid": str(uid)})
        mine = (
            sa.select(sa.func.count())
            .select_from(messages.join(threads))
            .where(threads.c.owner == uid, messages.c.role == "assistant")
        )
        active = mine.where(messages.c.status.in_(OPEN))
        if await c.scalar(active.where(threads.c.id == cid)):
            raise Problem(409, "ANSWER_PENDING", "本会话正在回答")
        if (await c.scalar(active) or 0) >= 2:
            raise Problem(429, "CHAT_BUSY", "最多同时生成两条回答", 2)
        if (await c.scalar(mine.where(messages.c.created_at > clock() - seconds(60))) or 0) >= 20:
            raise Problem(429, "CHAT_RATE", "问答每分钟最多 20 次", 60)
        pos = (
            await c.scalar(
                sa.select(sa.func.max(messages.c.position)).where(messages.c.conversation_id == cid)
            )
            or 0
        ) + 1
        base = dict(conversation_id=cid, citations=[], usage={}, context={})
        if retry:
            old = (
                (
                    await c.execute(
                        sa.select(messages).where(
                            messages.c.id == retry, messages.c.conversation_id == cid
                        )
                    )
                )
                .mappings()
                .first()
            )
            if not old or old["status"] != "INCOMPLETE":
                raise Problem(409, "NOT_INTERRUPTED", "只能重试已中断的回答")
            parent = old["parent"]
        else:
            parent = uuid4()
            await c.execute(
                messages.insert().values(
                    **base,
                    id=parent,
                    position=pos,
                    role="user",
                    status="COMPLETE",
                    content=question,
                )
            )
            pos += 1
        mid = uuid4()
        await c.execute(
            messages.insert().values(
                **base,
                id=mid,
                position=pos,
                parent=parent,
                retry_of=retry,
                role="assistant",
                status="QUEUED",
                model=MODEL,
                content="",
                due=clock(),
                deadline=clock() + seconds(300),
            )
        )
        await c.execute(
            records.insert().values(
                **identity, resource_id=mid, request_hash=signature, first_status=202
            )
        )
        await c.execute(
            budgets.insert().values(
                project_id=pid, task_id=mid, max_calls=1, max_tokens=PROFILE.window, max_cost=0
            )
        )
        await event(c, mid, "progress", dict(stage="queued"))
        return mid


async def cancel(db: AsyncEngine, uid: UUID, mid: UUID) -> str:
    async with db.begin() as c:
        _, m = await lookup(c, uid, mid, write=True)
        if m["status"] in OPEN:
            await close(c, mid, "CANCELLED")
            return "CANCELLED"
        return str(m["status"])


async def expire(db: AsyncEngine) -> None:
    async with db.connect() as c:
        ids = list(
            await c.scalars(
                sa.select(messages.c.id)
                .where(messages.c.status.in_(OPEN), messages.c.deadline <= clock())
                .limit(100)
            )
        )
    for mid in ids:
        async with db.begin() as c:
            m = await c.scalar(
                sa.select(messages.c.id)
                .where(
                    messages.c.id == mid,
                    messages.c.status.in_(OPEN),
                    messages.c.deadline <= clock(),
                )
                .with_for_update()
            )
            if m:
                await close(c, mid, "INCOMPLETE", "GENERATION_EXPIRED")
