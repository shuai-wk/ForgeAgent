"""Runner wire contract. A validated message alone never grants execution."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    project_id: UUID
    task_id: UUID
    attempt_no: int = Field(ge=1)
    operation_id: UUID
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    workspace_hash: Digest
    test_profile_id: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    image: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    suite: Literal["baseline", "visible", "acceptance"]
    expires_at: AwareDatetime


def check_grant(
    request: RunRequest,
    *,
    issued: RunRequest | None,
    now: datetime,
    current_attempt: int,
    lease_until: datetime,
    running: bool,
    consumed: bool,
) -> None:
    """Pure eligibility check inside the future server-side consume transaction."""
    if (
        issued != request
        or not running
        or consumed
        or current_attempt != request.attempt_no
        or not now < request.expires_at <= lease_until
    ):
        raise PermissionError("RUNNER_GRANT_INVALID")
