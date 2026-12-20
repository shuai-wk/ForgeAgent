from decimal import ROUND_CEILING, Decimal
from hashlib import sha256
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class GatewayError(Exception):
    """Only stable codes, never upstream bodies or prompt variables."""


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


Name = Annotated[str, StringConstraints(min_length=1, max_length=128, strip_whitespace=True)]
Content = Literal["synthetic", "source", "question"]


class ChatRequest(Frozen):
    project_id: UUID
    task_id: UUID
    logical_id: UUID
    repository: Name
    content_kind: Content
    prompt: str = Field(min_length=1, max_length=100_000, repr=False)
    prompt_version: Name


class Profile(Frozen):
    provider: Name
    model: Name
    window: int = Field(gt=0)
    max_output: int = Field(gt=0)
    temperature: float = Field(default=0, ge=0, le=2)
    timeout_s: float = Field(default=60, gt=0, le=60)
    price_version: Name
    input_per_million: Decimal = Field(ge=0, max_digits=12, decimal_places=6)
    output_per_million: Decimal = Field(ge=0, max_digits=12, decimal_places=6)

    def cost(self, inputs: int, outputs: int) -> Decimal:
        usd = (inputs * self.input_per_million + outputs * self.output_per_million) / 1_000_000
        return usd.quantize(Decimal("0.000000001"), rounding=ROUND_CEILING)

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class Grant(Frozen):
    """Trusted configuration only. No implicit fallback provider."""

    project_id: UUID
    repository: Name
    provider: Name
    allowed: frozenset[Content]
    enabled: bool = False


class Capabilities(Frozen):
    chat: bool = True
    structured: bool = True
    stream: bool = False
    tools: bool = False
    embedding_dimension: int | None = None
    rerank: bool = False


class Usage(Frozen):
    input_tokens: int = Field(gt=0)
    output_tokens: int = Field(ge=0)


class Reply(Frozen):
    text: str = Field(min_length=1, repr=False)
    usage: Usage


class Reservation(Frozen):
    request_id: UUID
    project_id: UUID
    task_id: UUID
    logical_id: UUID
    attempt: int
    provider: Name
    model: Name
    price_version: Name
    prompt_version: Name
    config_hash: str
    reserved_input: int
    reserved_output: int
    reserved_cost: Decimal


class Ledger(Protocol):
    async def reserve(self, entry: Reservation) -> None: ...

    async def finish(
        self,
        request_id: UUID,
        usage: Usage | None,
        cost: Decimal | None,
        elapsed_ms: int,
        error: str | None,
    ) -> None: ...


class ChatAdapter(Protocol):
    @property
    def provider(self) -> str: ...
    @property
    def external(self) -> bool: ...
    @property
    def capabilities(self) -> Capabilities: ...
    def check_ready(self) -> None: ...
    async def generate(self, request: ChatRequest, profile: Profile) -> Reply: ...
