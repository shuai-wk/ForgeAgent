import asyncio
from time import monotonic
from uuid import uuid4

import httpx
from pydantic import BaseModel, ValidationError

from .contracts import (
    ChatAdapter,
    ChatRequest,
    GatewayError,
    Grant,
    Ledger,
    Profile,
    Reservation,
    Usage,
)


class Gateway:
    """One trusted, immutable model profile per route. Deadlines use loop.time()."""

    def __init__(
        self,
        adapter: ChatAdapter,
        profile: Profile,
        ledger: Ledger,
        *,
        grant: Grant | None = None,
        retries: int = 2,
    ) -> None:
        if not 0 <= retries <= 2:
            raise ValueError("at most two extra attempts")
        if profile.provider != adapter.provider:
            raise GatewayError("PROVIDER_MISMATCH")
        self.adapter = adapter
        self.profile = profile
        self.ledger = ledger
        self.grant = grant
        self.retries = retries
        self.slots = asyncio.Semaphore(2)

    def _authorize(self, request: ChatRequest) -> None:
        if not self.adapter.capabilities.chat or not self.adapter.capabilities.structured:
            raise GatewayError("UNSUPPORTED_CAPABILITY")
        if not self.adapter.external:
            return
        grant = self.grant
        if not grant or not grant.enabled:
            raise GatewayError("EXTERNAL_DISABLED")
        if (
            grant.provider != self.adapter.provider
            or grant.project_id != request.project_id
            or grant.repository != request.repository
            or request.content_kind not in grant.allowed
        ):
            raise GatewayError("NOT_AUTHORIZED")
        if min(self.profile.input_per_million, self.profile.output_per_million) <= 0:
            raise GatewayError("PRICE_REQUIRED")

    async def complete[T: BaseModel](
        self, request: ChatRequest, schema: type[T], *, deadline: float | None = None
    ) -> T:
        self._authorize(request)
        # Conservative byte bound plus the fixed chat envelope. Never accept a caller's count.
        inputs = len(request.prompt.encode()) + 128
        if inputs + self.profile.max_output > self.profile.window:
            raise GatewayError("WINDOW_EXCEEDED")
        loop = asyncio.get_running_loop()
        until = loop.time() + self.profile.timeout_s
        if deadline is not None:
            until = min(until, deadline)
        if until <= loop.time():
            raise GatewayError("TIMEOUT")
        try:
            async with asyncio.timeout_at(until):
                for attempt in range(1, self.retries + 2):
                    try:
                        async with self.slots:
                            return await self._send(request, schema, inputs, attempt)
                    except GatewayError as exc:
                        if str(exc) != "TRANSIENT" or attempt > self.retries:
                            raise
                        await asyncio.sleep(0.25 * 2 ** (attempt - 1))
        except TimeoutError:
            raise GatewayError("TIMEOUT") from None
        raise AssertionError("unreachable")

    async def _send[T: BaseModel](
        self, request: ChatRequest, schema: type[T], inputs: int, attempt: int
    ) -> T:
        p = self.profile
        self.adapter.check_ready()
        entry = Reservation(
            request_id=uuid4(),
            project_id=request.project_id,
            task_id=request.task_id,
            logical_id=request.logical_id,
            attempt=attempt,
            provider=p.provider,
            model=p.model,
            price_version=p.price_version,
            prompt_version=request.prompt_version,
            config_hash=p.digest,
            reserved_input=inputs,
            reserved_output=p.max_output,
            reserved_cost=p.cost(inputs, p.max_output),
        )
        await self.ledger.reserve(entry)
        start = monotonic()
        usage: Usage | None = None
        error = None
        try:
            try:
                reply = await self.adapter.generate(request, p)
            except httpx.TimeoutException:
                raise GatewayError("TIMEOUT") from None
            except httpx.TransportError:
                raise GatewayError("TRANSIENT") from None
            usage = reply.usage
            if usage.input_tokens > inputs or usage.output_tokens > p.max_output:
                raise GatewayError("USAGE_EXCEEDED")
            try:
                return schema.model_validate_json(reply.text, strict=True, extra="forbid")
            except ValidationError:
                raise GatewayError("INVALID_OUTPUT") from None
        except GatewayError as exc:
            error = str(exc)
            raise
        except asyncio.CancelledError:
            error = "INTERRUPTED"
            raise
        finally:
            cost = p.cost(usage.input_tokens, usage.output_tokens) if usage else None
            await self.ledger.finish(
                entry.request_id, usage, cost, int((monotonic() - start) * 1000), error
            )
