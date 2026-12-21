"""Per-task single-consumer Runner. Only a private pipe connects to the trusted parent."""

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from .container import execute, image_id
from .contracts import RunRequest, check_grant
from .protocol import Prepare, Receipt, SessionInfo, Stage
from .verify import acceptance, visible
from .workspace import (
    PROFILES,
    ROOT,
    RunError,
    Tree,
    apply_patch,
    baseline,
    digest,
    regular,
)


def populate(folder: Path, tree: Tree, hidden: bool) -> None:
    # The private parent stays 0700. UID 65534 needs to traverse the bind mount on Linux.
    folder.mkdir()
    folder.chmod(0o755)
    if hidden:
        (folder / tree.filename).write_bytes(tree.source)
    else:
        tree.materialize(folder)
    harness = ROOT / "deploy/runner" / ("behavior.py" if hidden else "visible.py")
    if hidden and tree.module != "inventory":
        data = regular(harness.parent / (tree.module + ".py.txt"))
        if digest(data) != PROFILES[tree.module]["behavior_sha256"]:
            raise RunError("INPUT_DRIFT")
    else:
        data = regular(harness).replace(b"test_inventory.py", ("test_" + tree.filename).encode())
    (folder / "harness.py").write_bytes(data)
    expected = {tree.filename, "harness.py"} if hidden else {*tree.files, "harness.py"}
    if {f.name for f in folder.iterdir()} != expected or regular(
        folder / tree.filename
    ) != tree.source:
        raise RunError("TREE_MISMATCH")
    if sys.platform == "linux":
        for name in expected:
            (folder / name).chmod(0o444)


class Session:
    def __init__(self, info: SessionInfo) -> None:
        self.info = info
        self.base = baseline(info.normal, info.module)
        self.image = image_id()
        self.until = datetime.now(UTC) + timedelta(minutes=10)
        self.pending: tuple[RunRequest, Prepare] | None = None
        self.consumed: set[object] = set()
        self.next_stage: Stage | None = "baseline"
        self.frozen: str | None = None
        self.tried: set[str] = set()

    def reconstruct(self, cmd: Prepare) -> Tree:
        base = baseline(self.info.normal, self.info.module)
        if base != self.base or cmd.base_hash != base.hash:
            raise RunError("TREE_CONFLICT")
        if cmd.stage == "baseline":
            if cmd.patch:
                raise RunError("PATCH_POLICY_DENIED")
            tree = base
        else:
            tree = apply_patch(base, cmd.patch, cmd.base_hash)
        if tree.hash != cmd.workspace_hash:
            raise RunError("TREE_CONFLICT")
        return tree

    def issue(self, cmd: Prepare) -> RunRequest:
        if self.pending or cmd.stage != self.next_stage:
            raise RunError("INVALID_STAGE")
        if len(self.consumed) >= 8 or (cmd.stage == "candidate" and len(self.tried) >= 3):
            raise RunError("BUDGET_EXHAUSTED")
        if cmd.stage in ("verify", "acceptance") and digest(cmd.patch.encode()) != self.frozen:
            raise RunError("TREE_CONFLICT")
        tree = self.reconstruct(cmd)
        if cmd.stage == "candidate" and tree.hash in self.tried:
            raise RunError("NO_PROGRESS")
        now = datetime.now(UTC)
        if now >= self.until:
            raise RunError("TASK_TIMEOUT")
        grant = RunRequest(
            project_id=self.info.project_id,
            task_id=self.info.task_id,
            attempt_no=self.info.attempt_no,
            operation_id=uuid4(),
            revision=PROFILES[self.info.module][
                "normal_revision" if self.info.normal else "revision"
            ],
            workspace_hash=tree.hash,
            test_profile_id=PROFILES[self.info.module]["test_profile_id"],
            image=self.image,
            suite="baseline"
            if cmd.stage == "baseline"
            else "acceptance"
            if cmd.stage == "acceptance"
            else "visible",
            expires_at=min(self.until, now + timedelta(seconds=60)),
        )
        self.pending = (grant, cmd)
        return grant

    async def consume(self, grant: RunRequest) -> Receipt:
        if not self.pending:
            raise RunError("RUNNER_GRANT_INVALID")
        issued, cmd = self.pending
        try:
            check_grant(
                grant,
                issued=issued,
                now=datetime.now(UTC),
                current_attempt=self.info.attempt_no,
                running=self.next_stage == cmd.stage,
                lease_until=self.until,
                consumed=grant.operation_id in self.consumed,
            )
        except PermissionError:
            raise RunError("RUNNER_GRANT_INVALID") from None
        # No await between eligibility, claiming this operation and closing the gate.
        self.consumed.add(grant.operation_id)
        self.pending = None
        self.next_stage = None
        start = monotonic()
        tree = self.reconstruct(cmd)
        hidden = cmd.stage == "acceptance"
        prefix = f"fa-{grant.task_id.hex}-{grant.attempt_no}-{grant.operation_id.hex[:8]}-"
        with TemporaryDirectory(dir=ROOT, prefix=prefix) as tmp:
            folder = Path(tmp) / "work"
            await asyncio.to_thread(populate, folder, tree, hidden)
            remaining = (grant.expires_at - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                raise RunError("TEST_TIMEOUT")
            code, data = await execute(grant, folder, limit_s=remaining)
        if datetime.now(UTC) >= self.until:
            raise RunError("TASK_TIMEOUT")
        verdict = (
            acceptance(code, data, tree.module)
            if hidden
            else visible(code, data, module=tree.module, baseline=cmd.stage == "baseline")
        )
        patch_hash = digest(cmd.patch.encode())
        if cmd.stage == "baseline" and verdict.result == "REPRODUCED":
            self.next_stage = "candidate"
        elif cmd.stage == "candidate":
            self.tried.add(tree.hash)
            if verdict.result == "PASSED":
                self.frozen = patch_hash
                self.next_stage = "verify"
            else:
                self.next_stage = "candidate"
        elif cmd.stage == "verify" and verdict.result == "PASSED":
            self.next_stage = "acceptance"
        return Receipt(
            stage=cmd.stage,
            grant=grant,
            patch_hash=patch_hash,
            verdict=verdict,
            elapsed_ms=int((monotonic() - start) * 1000),
        )


def send(value: BaseModel) -> None:
    sys.stdout.buffer.write(value.model_dump_json().encode() + b"\n")
    sys.stdout.buffer.flush()


async def read() -> bytes:
    data: bytes = await asyncio.to_thread(sys.stdin.buffer.readline, 700000)
    if data and not data.endswith(b"\n"):
        raise RunError("INVALID_REQUEST")
    return data


async def serve() -> None:
    info = SessionInfo.model_validate_json(await read())
    session = Session(info)
    line = await read()
    while line:
        grant = session.issue(Prepare.model_validate_json(line))
        send(grant)
        reply = await read()
        if not reply:
            return
        operation = asyncio.create_task(session.consume(RunRequest.model_validate_json(reply)))
        listener = asyncio.create_task(read())
        done, _ = await asyncio.wait([operation, listener], return_when=asyncio.FIRST_COMPLETED)
        if listener in done:
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
            return
        try:
            send(await operation)
        except RunError as exc:
            print(str(exc), flush=True)
            await listener
            return
        line = await listener


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except RunError as exc:
        print(str(exc), flush=True)
    except (ValidationError, ValueError):
        print("INVALID_REQUEST", flush=True)
    except OSError:
        print("RUNNER_UNAVAILABLE", flush=True)
