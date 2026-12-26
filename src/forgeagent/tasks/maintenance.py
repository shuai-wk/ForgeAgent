"""Reentrant project erasure and orphan collection for the local volume."""

import asyncio
import logging
import os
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
    if os.getenv("FORGEAGENT_S3_ENDPOINT"):
        from .objects import collect_remote

        removed += collect_remote(pid, keep, before)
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


async def expire_content(db: AsyncEngine, pid: UUID) -> None:
    """Erase all copies of expired repair content, retaining hashes and final cursors."""
    async with db.begin() as c:
        await lock_project(c, pid)
        final = (
            sa.select(tasks.c.id)
            .join(events, sa.and_(events.c.task_id == tasks.c.id, events.c.seq == tasks.c.seq))
            .where(
                tasks.c.project_id == pid,
                tasks.c.state.in_(FINAL),
                events.c.created_at <= clock() - seconds(604800),
                tasks.c.workflow["redacted"].as_boolean().is_(None),
            )
            .limit(50)
        )
        ids = list(await c.scalars(final))
        remote_ids = (
            list(
                await c.scalars(
                    sa.select(tasks.c.id).where(
                        tasks.c.id.in_(ids), tasks.c.workflow["object"].as_string().like("s3:%")
                    )
                )
            )
            if ids
            else []
        )
        if ids:
            await c.execute(checkpoints.delete().where(checkpoints.c.task_id.in_(ids)))
            await c.execute(
                tasks.update()
                .where(tasks.c.id.in_(ids))
                .values(
                    patch=sa.case((tasks.c.state == "SUCCEEDED", ""), else_=None),
                    report=None,
                    checkpoint=None,
                    workflow={"redacted": True},
                )
            )
        if remote_ids:
            await c.execute(
                tasks.update()
                .where(tasks.c.id.in_(remote_ids))
                .values(workflow={"redacted": True, "remote": True})
            )
        old = (
            sa.select(events.c.task_id, events.c.seq)
            .join(tasks)
            .where(
                tasks.c.project_id == pid,
                tasks.c.state.in_(FINAL),
                events.c.seq < tasks.c.seq,
                events.c.created_at < clock() - seconds(2592000),
            )
            .limit(500)
        )
        pairs = (await c.execute(old)).tuples().all()
        if pairs:
            for table in (outbox, events):
                await c.execute(
                    table.delete().where(sa.tuple_(table.c.task_id, table.c.seq).in_(pairs))
                )
        await c.execute(
            audit.delete().where(
                audit.c.project_id == pid, audit.c.created_at < clock() - seconds(2592000)
            )
        )


async def maintain(db: AsyncEngine, redis: Redis) -> None:
    async with db.connect() as c:
        ids = list(await c.scalars(sa.select(projects.c.id)))
    for pid in ids:
        await expire_content(db, pid)
        before = time() - 3600
        async with db.connect() as c:
            deleting = await c.scalar(sa.select(projects.c.status).filter_by(id=pid)) == "deleting"
            if deleting and await c.scalar(
                sa.select(tasks.c.id).where(tasks.c.project_id == pid, tasks.c.state.not_in(FINAL))
            ):
                continue
            if (
                deleting
                and not os.getenv("FORGEAGENT_S3_ENDPOINT")
                and await c.scalar(
                    sa.select(tasks.c.id).where(
                        tasks.c.project_id == pid,
                        sa.or_(
                            tasks.c.workflow["object"].as_string().like("s3:%"),
                            tasks.c.workflow["remote"].as_boolean().is_(True),
                        ),
                    )
                )
            ):
                logging.warning("remote_cleanup_pending project=%s", pid)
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
