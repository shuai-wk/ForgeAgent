"""Claim once. A disconnect never invokes the worker. Expired claims need explicit retry."""

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from forgeagent.api.common import Problem
from forgeagent.db.chat import messages as m
from forgeagent.db.chat import threads
from forgeagent.db.ledger import PostgresLedger
from forgeagent.db.schema import calls
from forgeagent.indexing.search import search
from forgeagent.llm.adapters import Replay
from forgeagent.llm.contracts import ChatRequest, GatewayError
from forgeagent.llm.gateway import Gateway
from forgeagent.tasks.service import clock, seconds

from .context import PROFILE, TEMPLATE, Answer, Row, offline_answer, pack, rewrite, validate
from .service import close, event, lookup


async def fragments(text: str) -> AsyncIterator[str]:
    for start in range(0, len(text), 24):
        yield text[start : start + 24]


async def generate(
    db: AsyncEngine, uid: UUID, mid: UUID, t: Row, question: str, history: list[Row]
) -> None:
    query = rewrite(question, history)
    async with asyncio.timeout(8):
        result = await search(db, uid, t["project_id"], t["version_id"], t["generation"], query, 20)
    prompt, hits, context = pack(question, history, result["items"])
    context.update(
        query=query,
        retrieval=result["mode"],
        generation_mode="replay",
        candidate_ids=[str(h["id"]) for h in hits],
    )
    req = ChatRequest(
        project_id=t["project_id"],
        task_id=mid,
        logical_id=mid,
        repository=t["catalog"],
        content_kind="question",
        prompt=prompt,
        prompt_version=TEMPLATE,
    )
    gateway = Gateway(
        Replay(offline_answer(query, hits).model_dump_json()),
        PROFILE,
        PostgresLedger(db, offline_message=mid),
        retries=0,
    )
    answer = await gateway.complete(req, Answer)
    try:
        citations = validate(answer, hits, t)
    except GatewayError as exc:
        if str(exc) not in ("MISSING_CITATION", "INVALID_CITATION"):
            raise
        context["warning"] = str(exc)
        answer = Answer(text="当前版本的证据不足，引用校验失败，无法确认。", sources=[])
        citations = []
    async with db.begin() as c:
        _, row = await lookup(c, uid, mid, write=True)
        if row["status"] != "GENERATING":
            return
        call = (await c.execute(sa.select(calls).where(calls.c.task_id == mid))).mappings().one()
        usage = dict(
            request_id=str(call["request_id"]),
            unit="utf8_bytes",
            input=call["input_tokens"],
            output=call["output_tokens"],
            status=call["status"],
            cost="0",
        )
        await event(
            c,
            mid,
            "citations",
            dict(items=citations, mode=result["mode"]),
            context=context,
            citations=citations,
            usage=usage,
        )
    offset = 0
    async for part in fragments(answer.text):
        if not part or not answer.text.startswith(part, offset):
            raise GatewayError("INVALID_STREAM")
        async with db.begin() as c:
            _, row = await lookup(c, uid, mid, write=True)
            if row["status"] != "GENERATING":
                return
            if await c.scalar(sa.select(clock() >= row["deadline"])):
                raise TimeoutError
            await event(
                c,
                mid,
                "delta",
                dict(text=part),
                content=m.c.content + part,
                first_delta=sa.func.coalesce(m.c.first_delta, clock()),
            )
        offset += len(part)
    if offset != len(answer.text):
        raise GatewayError("TRUNCATED")
    async with db.begin() as c:
        _, row = await lookup(c, uid, mid, write=True)
        if row["status"] == "GENERATING":
            await event(c, mid, "usage", usage)
            await close(c, mid, "COMPLETE")


async def consume(db: AsyncEngine, mid: UUID) -> None:
    async with db.begin() as c:
        uid = await c.scalar(
            sa.select(threads.c.owner)
            .select_from(m.join(threads))
            .where(m.c.id == mid, m.c.status == "QUEUED", m.c.deadline > clock())
        )
        if not uid:
            return
        t, row = await lookup(c, uid, mid, write=True)
        if row["status"] != "QUEUED" or await c.scalar(sa.select(clock() >= row["deadline"])):
            return
        await event(
            c,
            mid,
            "progress",
            dict(stage="retrieval"),
            status="GENERATING",
            due=None,
            deadline=clock() + seconds(60),
        )
        parent = (await c.execute(sa.select(m).where(m.c.id == row["parent"]))).mappings().one()
        prev = (
            (
                await c.execute(
                    sa.select(m)
                    .where(
                        m.c.conversation_id == t["id"],
                        m.c.position < parent["position"],
                        m.c.status == "COMPLETE",
                    )
                    .order_by(m.c.position.desc())
                    .limit(10)
                )
            )
            .mappings()
            .all()
        )
    try:
        async with asyncio.timeout(55):
            await generate(db, uid, mid, t, parent["content"], [dict(p) for p in reversed(prev)])
        return
    except TimeoutError:
        code = "TIMEOUT"
    except GatewayError as e:
        code = str(e)
    except Problem as e:
        code = e.code
    except Exception:
        code = "GENERATION_FAILED"
    async with db.begin() as c:
        active = await c.scalar(
            sa.select(m.c.id).where(m.c.id == mid, m.c.status == "GENERATING").with_for_update()
        )
        if active:
            await close(c, mid, "INCOMPLETE", code)
