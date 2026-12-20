"""Run only on a trusted Docker host. Fixed probes, no generated code."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest

from forgeagent.runner.container import _docker, execute, image_id
from forgeagent.runner.contracts import RunRequest
from forgeagent.runner.workspace import ROOT, SPEC, RunError, baseline


def grant():
    return RunRequest(
        project_id=uuid4(),
        task_id=uuid4(),
        attempt_no=1,
        operation_id=uuid4(),
        revision=SPEC["revision"],
        workspace_hash=baseline().hash,
        test_profile_id=SPEC["test_profile_id"],
        image=image_id(),
        suite="baseline",
        expires_at=datetime.now(UTC) + timedelta(seconds=60),
    )


async def probe(program, limit_s=30):
    ctx = grant()
    with TemporaryDirectory(dir=ROOT) as name:
        folder = Path(name) / "work"
        folder.mkdir(mode=0o755)
        (folder / "harness.py").write_text(program, encoding="utf-8")
        try:
            return await execute(ctx, folder, limit_s=limit_s)
        finally:
            assert await _docker(
                "ps", "-aq", "--filter", f"label=forgeagent.task={ctx.task_id}"
            ) == (0, b"")


async def test_isolation(monkeypatch):
    monkeypatch.setenv("FORGEAGENT_MODEL_KEY", "test-secret")
    program = (ROOT / "scripts/probe.py").read_text(encoding="utf-8")
    code, data = await probe(
        program
        + """
assert not any(k.startswith("FORGEAGENT") for k in os.environ)
assert not Path("/run/docker.sock").exists()
assert not os.access("/work",os.W_OK)
assert not os.access("/",os.W_OK)
assert limits["pids.max"]=="128" and limits["memory.max"]=="536870912"
assert limits["cpu.max"].split()[0]==limits["cpu.max"].split()[1]
assert shutil.disk_usage("/tmp").total==134217728
assert "CapEff:\\t0000000000000000" in Path("/proc/self/status").read_text()
assert "NoNewPrivs:\\t1" in Path("/proc/self/status").read_text()
"""
    )
    assert code == 0 and b'"readonly": true' in data


async def test_deadline_and_cleanup():
    with pytest.raises(RunError, match="TEST_TIMEOUT"):
        await probe("import time\ntime.sleep(120)", limit_s=4)


async def test_output_limit():
    with pytest.raises(RunError, match="OUTPUT_LIMIT"):
        await probe("print('x'*100000)")


async def test_same_filename():
    a, b = await asyncio.gather(probe("print('left')"), probe("print('right')"))
    assert a == (0, b"left\n") and b == (0, b"right\n")


async def test_cancel_removes_running_container():
    running = asyncio.create_task(probe("import time\ntime.sleep(90)"))
    await asyncio.sleep(3)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
