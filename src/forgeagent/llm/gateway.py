import asyncio
from threading import Lock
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


class Circuit:
    """Share across gateways using the same provider in this worker process."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.failures = 0
        self.until = 0.0
        self.epoch = 0

    def enter(self) -> int:
        with self.lock:
            if self.until:
                if monotonic() < self.until:
                    raise GatewayError("CIRCUIT_OPEN")
                self.until = float("inf")
            return self.epoch

    def leave(self, epoch: int, failure: bool | None) -> None:
        with self.lock:
            if epoch != self.epoch:
                return
            if failure is False:
                self.failures = 0
                self.until = 0
            elif failure:
                self.failures += 1
            if self.failures >= 5:
                self.epoch += 1
                self.until = monotonic() + 30


_circuits: dict[str, Circuit] = {}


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
        self.circuit = (
            _circuits.setdefault(profile.provider, Circuit()) if adapter.external else Circuit()
        )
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
                            return await self._send(request, schema, inputs, attempt, until)
                    except GatewayError as exc:
                        if str(exc) != "TRANSIENT" or attempt > self.retries:
                            raise
                        await asyncio.sleep(0.25 * 2 ** (attempt - 1))
        except TimeoutError:
            raise GatewayError("TIMEOUT") from None
        raise AssertionError("unreachable")

    async def _send[T: BaseModel](
        self, request: ChatRequest, schema: type[T], inputs: int, attempt: int, until: float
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
        epoch = self.circuit.enter()
        failure: bool | None = None
        try:
            await self.ledger.reserve(entry)
            try:
                result = await self._generate(request, p, entry, inputs, schema, until)
            except GatewayError as e:
                failure = str(e) in ("TRANSIENT", "TIMEOUT")
                raise
            except asyncio.CancelledError:
                if asyncio.current_task() and (asyncio.get_running_loop().time() >= until):
                    failure = True
                raise
            failure = False
            return result
        finally:
            self.circuit.leave(epoch, failure)

    async def _generate[T: BaseModel](
        self,
        request: ChatRequest,
        p: Profile,
        entry: Reservation,
        inputs: int,
        schema: type[T],
        until: float,
    ) -> T:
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
            error = "TIMEOUT" if asyncio.get_running_loop().time() >= until else "INTERRUPTED"
            raise
        finally:
            cost = p.cost(usage.input_tokens, usage.output_tokens) if usage else None
            await self.ledger.finish(
                entry.request_id, usage, cost, int((monotonic() - start) * 1000), error
            )
