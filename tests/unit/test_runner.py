from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from forgeagent.runner.contracts import RunRequest, check_grant


def test_binding_and_revocation():
    now = datetime.now(UTC)
    request = RunRequest(
        project_id=uuid4(),
        task_id=uuid4(),
        attempt_no=2,
        operation_id=uuid4(),
        revision="a" * 40,
        workspace_hash="b" * 64,
        test_profile_id="inventory-pytest-v1",
        image="sha256:" + "c" * 64,
        suite="visible",
        expires_at=now + timedelta(seconds=10),
    )
    state = dict(
        issued=request,
        now=now,
        current_attempt=2,
        lease_until=now + timedelta(seconds=20),
        running=True,
        consumed=False,
    )
    check_grant(request, **state)
    for change in [
        dict(issued=None),
        dict(consumed=True),
        dict(current_attempt=3),
        dict(running=False),
        dict(lease_until=now),
        dict(now=request.expires_at),
        dict(issued=request.model_copy(update={"suite": "acceptance"})),
    ]:
        with pytest.raises(PermissionError):
            check_grant(request, **(state | change))
    for extra in [
        {"command": "pytest"},
        {"workspace_hash": "bad"},
        {"revision": "main"},
        {"test_profile_id": "../repo"},
        {"attempt_no": 0},
    ]:
        with pytest.raises(ValidationError):
            RunRequest.model_validate(request.model_dump() | extra)
