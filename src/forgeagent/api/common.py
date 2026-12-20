import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncEngine


class Problem(Exception):
    def __init__(self, status: int, code: str, message: str, wait: int = 0):
        self.status, self.code, self.message, self.wait = status, code, message, wait


BUCKET = """
local t=redis.call('TIME')
local now=tonumber(t[1])+tonumber(t[2])/1000000
local cap=tonumber(ARGV[1])
local state=redis.call('HMGET',KEYS[1],'tokens','last')
local tokens=math.min(cap,(tonumber(state[1]) or cap)+math.max(0,now-(tonumber(state[2]) or now))*cap/60)
local wait=0
if tokens>=1 then tokens=tokens-1 else wait=math.ceil((1-tokens)*60/cap) end
redis.call('HSET',KEYS[1],'tokens',tokens,'last',now)
redis.call('EXPIRE',KEYS[1],120)
return wait
"""


class Cache:
    def __init__(self, client: Redis):
        self.client = client
        self.pending: dict[str, asyncio.Task[dict[str, Any] | None]] = {}
        self.slots = asyncio.Semaphore(8)

    async def limit(self, key: str, capacity: int, *, required: bool = False) -> None:
        try:
            wait = await self.client.eval(BUCKET, 1, "fa:bucket:" + key, capacity)
        except RedisError:
            if required:
                raise Problem(503, "LIMIT_UNAVAILABLE", "暂时无法验证登录额度") from None
            return
        if wait:
            raise Problem(429, "RATE_LIMIT", "请求过于频繁", int(wait))

    async def lookup(
        self, key: str, loader: Callable[[], Awaitable[dict[str, Any] | None]]
    ) -> dict[str, Any] | None:
        async def load() -> dict[str, Any] | None:
            try:
                raw = await self.client.get(key)
                if raw is not None:
                    value: dict[str, Any] | None = json.loads(raw)
                    return value
            except (RedisError, ValueError):
                pass
            async with self.slots:
                value = await loader()
            try:
                await self.client.set(
                    key, json.dumps(value), ex=5 if value is None else 30 + secrets.randbelow(10)
                )
            except RedisError:
                pass
            return value

        if key not in self.pending:
            task = asyncio.create_task(load())
            self.pending[key] = task
            task.add_done_callback(lambda _: self.pending.pop(key, None))
        return await asyncio.shield(self.pending[key])


@dataclass
class Resources:
    db: AsyncEngine
    cache: Cache
    key: str
    origin: str
    registration: bool


def resources(request: Request) -> Resources:
    state: Resources | None = getattr(request.app.state, "resources", None)
    if not state:
        raise Problem(503, "NOT_CONFIGURED", "未配置本地服务")
    return state


def missing() -> Problem:
    return Problem(404, "NOT_FOUND", "资源不存在或不可见")


@dataclass(frozen=True)
class Identity:
    user: UUID
    session: UUID
    browser: bool
