import asyncio
import os
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from pydantic import BaseModel, ValidationError

from .contracts import RunRequest
from .protocol import Prepare, Receipt, SessionInfo, Stage
from .workspace import PROFILES, ROOT, RunError, Tree, apply_patch, baseline, digest


class Runner:
    def __init__(self, process: asyncio.subprocess.Process, info: SessionInfo, base: Tree) -> None:
        self.process = process
        self.info = info
        self.base = base
        self.receipts: list[Receipt] = []
        self.lock = asyncio.Lock()
        self.consume: Callable[[RunRequest, str], Awaitable[None]] | None = None

    async def send(self, cmd: BaseModel) -> None:
        assert self.process.stdin
        self.process.stdin.write(cmd.model_dump_json().encode() + b"\n")
        await self.process.stdin.drain()

    async def receive[T: BaseModel](self, kind: type[T]) -> T:
        assert self.process.stdout
        line = (await self.process.stdout.readline()).strip()
        if re.fullmatch(rb"[A-Z_]{3,60}", line):
            raise RunError(line.decode())
        try:
            return kind.model_validate_json(line)
        except ValidationError:
            raise RunError("RUNNER_UNAVAILABLE") from None

    async def run(self, stage: Stage, patch: str = "") -> Receipt:
        tree = self.base if not patch else apply_patch(self.base, patch, self.base.hash)
        cmd = Prepare(stage=stage, patch=patch, base_hash=self.base.hash, workspace_hash=tree.hash)
        async with self.lock:
            try:
                async with asyncio.timeout(85):
                    await self.send(cmd)
                    grant = await self.receive(RunRequest)
                    if (
                        grant.task_id != self.info.task_id
                        or grant.attempt_no != self.info.attempt_no
                        or grant.project_id != self.info.project_id
                        or grant.workspace_hash != tree.hash
                        or grant.test_profile_id != PROFILES[self.info.module]["test_profile_id"]
                        or grant.revision
                        != PROFILES[self.info.module][
                            "normal_revision" if self.info.normal else "revision"
                        ]
                    ):
                        raise RunError("RUNNER_GRANT_INVALID")
                    if self.consume:
                        await self.consume(grant, stage)
                    await self.send(grant)
                    receipt = await self.receive(Receipt)
            except (TimeoutError, OSError):
                raise RunError("RUNNER_UNAVAILABLE") from None
            if (
                receipt.grant != grant
                or receipt.stage != stage
                or receipt.patch_hash != digest(patch.encode())
            ):
                raise RunError("INVALID_TEST_REPORT")
            self.receipts.append(receipt)
            return receipt


@asynccontextmanager
async def runner(info: SessionInfo) -> AsyncIterator[Runner]:
    # Isolated module mode and an explicit environment. No model or DB credentials.
    allowed = {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PATHEXT",
        "SYSTEMDRIVE",
        "LANG",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    base = await asyncio.to_thread(baseline, info.normal, info.module)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "forgeagent.runner.service",
        cwd=ROOT,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    client = Runner(process, info, base)
    try:
        await client.send(info)
        yield client
    finally:
        assert process.stdin
        process.stdin.close()
        try:
            async with asyncio.timeout(22):
                await process.wait()
        except TimeoutError:
            process.kill()
            await process.wait()
            raise RunError("CLEANUP_FAILED") from None
