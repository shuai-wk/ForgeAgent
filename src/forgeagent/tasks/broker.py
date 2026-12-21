"""Celery delivery adapter. Only IDs cross the durable broker."""

import asyncio
import os
import socket
from typing import Any
from urllib.parse import quote
from uuid import UUID

from celery import Celery
from celery.exceptions import Reject
from kombu import Exchange, Producer, Queue
from sqlalchemy.ext.asyncio import create_async_engine

from forgeagent.api.common import Problem
from forgeagent.db.config import test_database_url

from .execution import consume
from .service import TaskService


def url() -> str:
    password = quote(os.environ["FORGEAGENT_TEST_PASSWORD"], safe="")
    port = int(os.getenv("FORGEAGENT_AMQP_PORT", "55672"))
    return f"amqp://forgeagent:{password}@127.0.0.1:{port}//"


exchange = Exchange("fa.work", type="direct", durable=True)
dead = Queue(
    "fa.dead", Exchange("fa.dlx", type="direct", durable=True), routing_key="dead", durable=True
)
queues = {
    name: Queue(
        "fa." + name,
        exchange,
        routing_key=name,
        durable=True,
        queue_arguments={"x-dead-letter-exchange": "fa.dlx", "x-dead-letter-routing-key": "dead"},
    )
    for name in ("repair", "index", "embed", "chat", "cleanup")
}
app = Celery("forgeagent", broker=url())
app.conf.update(
    task_queues=tuple(queues.values()),
    task_default_queue="fa.repair",
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_serializer="json",
    accept_content=["json"],
    worker_prefetch_multiplier=1,
    broker_transport_options={"confirm_publish": True},
    broker_connection_timeout=3,
    broker_connection_retry_on_startup=True,
    worker_enable_remote_control=False,
)


class Unroutable(Exception):
    pass


def publish(mid: UUID, tid: UUID, generation: int, route: str = "repair") -> None:
    with app.connection_for_write(connect_timeout=3) as connection:
        connection.ensure_connection(max_retries=0)
        channel = connection.channel()
        dead(channel).declare()
        target = route if route in ("embed", "index", "chat") else "repair"
        queues[target](channel).declare()
        returned = []

        def failed(*args: Any) -> None:
            returned.append(True)

        producer = Producer(channel, exchange, on_return=failed)
        msg = app.amqp.create_task_message(
            str(mid),
            "forgeagent.build" if target in ("embed", "index") else f"forgeagent.{target}",
            args=(str(tid), generation),
        )
        producer.publish(
            msg.body,
            headers=msg.headers,
            **msg.properties,
            serializer="json",
            routing_key=route,
            delivery_mode=2,
            mandatory=True,
            retry=False,
            timeout=3,
            confirm_timeout=3,
        )
        if returned:
            raise Unroutable()


async def run_one(tid: UUID, generation: int) -> None:
    db = create_async_engine(
        test_database_url(), hide_parameters=True, pool_size=2, max_overflow=0, pool_timeout=3
    )
    try:
        await consume(TaskService(db), tid, generation, f"{socket.gethostname()}:{os.getpid()}")
    finally:
        await db.dispose()


def repair(*args: Any, **kwargs: Any) -> None:
    try:
        if (
            kwargs
            or len(args) != 2
            or not isinstance(args[0], str)
            or type(args[1]) is not int
            or not 1 <= args[1] <= 2147483647
        ):
            raise ValueError
        tid = UUID(args[0])
    except ValueError:
        raise Reject("INVALID_ENVELOPE", requeue=False) from None
    try:
        asyncio.run(run_one(tid, args[1]))
    except Problem:
        raise Reject("UNKNOWN_TASK", requeue=False) from None
    except Exception:
        # Scanner reconciles unclaimed dispatches and expired leases.
        raise Reject("EXECUTION_INTERRUPTED", requeue=False) from None


app.task(name="forgeagent.repair", typing=False)(repair)


async def build_one(batch: UUID, attempt: int) -> None:
    from forgeagent.indexing.build import run_batch

    db = create_async_engine(test_database_url(), hide_parameters=True, pool_size=1, max_overflow=0)
    try:
        await run_batch(db, batch, attempt)
    finally:
        await db.dispose()


def build(*args: Any, **kwargs: Any) -> None:
    if (
        kwargs
        or len(args) != 2
        or not isinstance(args[0], str)
        or type(args[1]) is not int
        or not 1 <= args[1] <= 4
    ):
        raise Reject("INVALID_ENVELOPE", requeue=False)
    try:
        asyncio.run(build_one(UUID(args[0]), args[1]))
    except Exception:
        raise Reject("INDEX_INTERRUPTED", requeue=False) from None


app.task(name="forgeagent.build", typing=False)(build)


async def chat_one(mid: UUID) -> None:
    from forgeagent.qa.worker import consume as answer

    db = create_async_engine(
        test_database_url(), hide_parameters=True, pool_size=1, max_overflow=0, pool_timeout=3
    )
    try:
        await answer(db, mid)
    finally:
        await db.dispose()


def chat(*args: Any, **kwargs: Any) -> None:
    if (
        kwargs
        or len(args) != 2
        or not isinstance(args[0], str)
        or type(args[1]) is not int
        or args[1] != 1
    ):
        raise Reject("INVALID_ENVELOPE", requeue=False)
    try:
        asyncio.run(chat_one(UUID(args[0])))
    except Exception:
        raise Reject("CHAT_INTERRUPTED", requeue=False) from None


app.task(name="forgeagent.chat", typing=False)(chat)
