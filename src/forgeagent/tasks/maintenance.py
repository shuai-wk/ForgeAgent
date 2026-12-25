"""Reentrant project erasure and orphan collection for the local volume."""

import asyncio
import logging
import re
from time import time
from uuid import UUID, uuid4

import sqlalchemy as sa
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncEngine

from forgeagent.db import chat
from forgeagent.db import indexes as ix
from forgeagent.db.schema import (
    attempts,
    audit,
    budgets,
    calls,
    checkpoints,
    events,
    members,
    operations,
    outbox,
    projects,
    records,
    tasks,
)

from .service import FINAL, clock, lock_project, seconds
from .storage import root


def collect(pid: UUID, keep: set[str], before: float) -> int:
    directory = root() / pid.hex
    if directory.resolve() != directory:
        raise OSError("invalid volume")
    removed = 0
    if directory.exists():
        for path in directory.iterdir():
            if (
                re.fullmatch("[0-9a-f]{32}", path.name)
                and path.name not in keep
                and not path.is_symlink()
                and path.is_file()
                and path.stat().st_mtime < before
            ):
                path.unlink(missing_ok=True)
                removed += 1
    return removed


async def purge(db: AsyncEngine, pid: UUID) -> None:
    async with db.begin() as c:
        if await lock_project(c, pid) != "deleting":
            return
        request = (
            await c.execute(sa.select(records).filter_by(project_id=pid, operation="delete"))
        ).first()
        if not request or await c.scalar(
            sa.select(tasks.c.id).where(tasks.c.project_id == pid, tasks.c.state.not_in(FINAL))
        ):
            return
        tid = sa.select(tasks.c.id).filter_by(project_id=pid)
        rid = sa.select(ix.repos.c.id).filter_by(project_id=pid)
        vid = sa.select(ix.versions.c.id).where(ix.versions.c.repo_id.in_(rid))
        bid = sa.select(ix.builds.c.id).where(ix.builds.c.version_id.in_(vid))
        thread = sa.select(chat.threads.c.id).where(chat.threads.c.build_id.in_(bid))
        mid = sa.select(chat.messages.c.id).where(chat.messages.c.conversation_id.in_(thread))
        for table, col, ids in (
            (chat.events, "message_id", mid),
            (chat.messages, "conversation_id", thread),
            (chat.threads, "build_id", bid),
            (ix.chunks, "build_id", bid),
            (ix.files, "build_id", bid),
            (ix.batches, "build_id", bid),
            (ix.builds, "version_id", vid),
            (ix.versions, "repo_id", rid),
            (outbox, "task_id", tid),
            (events, "task_id", tid),
            (operations, "task_id", tid),
            (checkpoints, "task_id", tid),
            (attempts, "task_id", tid),
        ):
            await c.execute(table.delete().where(table.c[col].in_(ids)))
        for table in (ix.repos, tasks, calls, budgets, records, members):
            await c.execute(table.delete().where(table.c.project_id == pid))
        await c.execute(projects.update().where(projects.c.id == pid).values(name="[deleted]"))
        await c.execute(
            audit.insert().values(
                id=uuid4(),
                project_id=pid,
                actor=request.user_id,
                action="cleanup_complete",
                target=request.resource_id,
                request_id=uuid4(),
                result="ok",
            )
        )


async def maintain(db: AsyncEngine, redis: Redis) -> None:
    async with db.connect() as c:
        ids = list(await c.scalars(sa.select(projects.c.id)))
    for pid in ids:
        before = time() - 3600
        async with db.connect() as c:
            deleting = await c.scalar(sa.select(projects.c.status).filter_by(id=pid)) == "deleting"
            if deleting and await c.scalar(
                sa.select(tasks.c.id).where(tasks.c.project_id == pid, tasks.c.state.not_in(FINAL))
            ):
                continue
            keys = await c.scalars(
                sa.select(tasks.c.workflow["object"].as_string())
                .join(events, sa.and_(events.c.task_id == tasks.c.id, events.c.seq == tasks.c.seq))
                .where(
                    tasks.c.project_id == pid,
                    tasks.c.state == "SUCCEEDED",
                    events.c.created_at > clock() - seconds(604800),
                )
            )
            keep = set(keys)
        try:
            n = await asyncio.to_thread(
                collect, pid, set() if deleting else keep, float("inf") if deleting else before
            )
            if n:
                logging.info("artifacts_removed count=%d", n)
            if deleting:
                async for key in redis.scan_iter(match=f"fa:symbol:{pid}:*"):
                    await redis.unlink(key)
                await redis.unlink(f"fa:bucket:project:{pid}")
                await purge(db, pid)
        except (OSError, RedisError):
            logging.warning("cleanup_pending project=%s", pid)
