from typing import Literal
from uuid import UUID

from pydantic import Field

from .contracts import Digest, RunRequest
from .verify import Strict, Verdict

Stage = Literal["baseline", "candidate", "verify", "acceptance"]


class SessionInfo(Strict):
    project_id: UUID
    task_id: UUID
    module: Literal["inventory", "dates", "pagination"] = "inventory"
    normal: bool = False
    attempt_no: int = Field(default=1, ge=1)


class Prepare(Strict):
    stage: Stage
    patch: str = Field(max_length=102400, repr=False)
    base_hash: Digest
    workspace_hash: Digest


class Receipt(Strict):
    stage: Stage
    grant: RunRequest
    patch_hash: Digest
    verdict: Verdict
    elapsed_ms: int
