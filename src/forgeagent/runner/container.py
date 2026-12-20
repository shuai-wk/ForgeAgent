"""Only the trusted Runner imports this Docker boundary. No shell or host fallback."""

import asyncio
import re
import shutil
from pathlib import Path
from uuid import uuid4

from .contracts import RunRequest
from .workspace import ROOT, RunError

OUTPUT_LIMIT = 16 * 1024


def image_id() -> str:
    try:
        image = (ROOT / ".tools/fixture.id").read_text().strip()
    except OSError:
        raise RunError("RUNNER_UNAVAILABLE") from None
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise RunError("IMAGE_INVALID")
    return image


async def _docker(*args: str) -> tuple[int, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL,
            limit=OUTPUT_LIMIT,
        )
    except OSError:
        raise RunError("RUNNER_UNAVAILABLE") from None
    assert proc.stdout
    data = bytearray()
    try:
        while chunk := await proc.stdout.read(4096):
            data.extend(chunk)
            if len(data) > OUTPUT_LIMIT:
                raise RunError("OUTPUT_LIMIT")
        return await proc.wait(), bytes(data)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()


async def remove(name: str) -> None:
    # A failed create may have left no container. Require positive evidence of absence.
    try:
        async with asyncio.timeout(15):
            code, _ = await _docker("rm", "-f", name)
            if code:
                status, remaining = await _docker("ps", "-aq", "--filter", f"name=^/{name}$")
                if status or remaining.strip():
                    raise RunError("CLEANUP_FAILED")
    except TimeoutError:
        raise RunError("CLEANUP_FAILED") from None


async def execute(request: RunRequest, folder: Path, *, limit_s: float = 60) -> tuple[int, bytes]:
    """folder is freshly populated by the service, never supplied by a model."""
    if request.image != image_id() or "," in str(folder):
        raise RunError("IMAGE_INVALID")
    disk = shutil.disk_usage(folder)
    if disk.free * 10 < disk.total:
        raise RunError("LOW_DISK")
    deployment = "forgeagent-local"
    name = f"fa-{request.operation_id.hex}-{uuid4().hex[:8]}"
    labels = {
        "deployment": deployment,
        "project": str(request.project_id),
        "task": str(request.task_id),
        "attempt": str(request.attempt_no),
        "step": str(request.operation_id),
    }
    command = [
        "create",
        "--name",
        name,
        "--pull=never",
        "--read-only",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--cpus=1",
        "--memory=512m",
        "--memory-swap=512m",
        "--pids-limit=128",
        "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=128m",
        "--log-driver=none",
        "--workdir=/work",
        "--mount",
        f"type=bind,src={folder},dst=/work,readonly",
    ]
    for key, val in labels.items():
        command.extend(["--label", f"forgeagent.{key}={val}"])
    command.extend([request.image, "python", "-B", "/work/harness.py"])
    try:
        async with asyncio.timeout(min(60, limit_s)):
            code, cid = await _docker(*command)
            if code or not re.fullmatch(rb"[0-9a-f]{64}", cid.strip()):
                raise RunError("RUNNER_UNAVAILABLE")
            container = cid.strip().decode()
            _, output = await _docker("start", "-a", container)
            code, details = await _docker(
                "inspect",
                "--format",
                "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}",
                container,
            )
            match = re.fullmatch(rb"exited (\d+) false", details.strip())
            if code or not match:
                raise RunError("CONTAINER_FAILED")
            return int(match[1]), output
    except TimeoutError:
        raise RunError("TEST_TIMEOUT") from None
    finally:
        await asyncio.shield(remove(name))
