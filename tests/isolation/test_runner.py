from uuid import uuid4

import pytest

from forgeagent.runner.client import runner
from forgeagent.runner.protocol import SessionInfo
from forgeagent.runner.workspace import CASE, SPEC, RunError

PATCH = (CASE / SPEC["reference"]).read_text(encoding="utf-8")


def task(normal=False):
    return SessionInfo(project_id=uuid4(), task_id=uuid4(), normal=normal)


async def test_reference_and_clean_verification():
    async with runner(task()) as client:
        assert (await client.run("baseline")).verdict.result == "REPRODUCED"
        for stage in ("candidate", "verify", "acceptance"):
            receipt = await client.run(stage, PATCH)
            assert receipt.verdict.result == "PASSED"
        assert len({r.grant.operation_id for r in client.receipts}) == 4
        assert len({r.grant.workspace_hash for r in client.receipts[1:]}) == 1
        assert receipt.verdict.passed == 2


async def test_normal_never_admits_a_candidate():
    async with runner(task(True)) as client:
        result = await client.run("baseline")
        assert result.verdict.result == "NOT_REPRODUCED" and result.verdict.passed == 3
        with pytest.raises(RunError, match="INVALID_STAGE"):
            await client.run(
                "candidate",
                "--- a/inventory.py\n+++ b/inventory.py\n@@ -0,0 +1 @@\n+# valid edit\n",
            )


async def test_visible_only_fix_rejected():
    partial = PATCH.replace("if order.cancelled:", "if order.cancelled and order.quantity == 3:")
    async with runner(task()) as client:
        await client.run("baseline")
        for stage in ("candidate", "verify"):
            assert (await client.run(stage, partial)).verdict.result == "PASSED"
        with pytest.raises(RunError, match="^ACCEPTANCE_FAILED$"):
            await client.run("acceptance", partial)


async def test_no_unapproved_hidden_suite():
    async with runner(task()) as client:
        with pytest.raises(RunError, match="INVALID_STAGE"):
            await client.run("acceptance", PATCH)


@pytest.mark.parametrize(
    ("patch", "error"),
    [
        (
            PATCH.replace(
                "+        return available",
                "+        import unittest\n+        raise unittest.SkipTest()",
            ).replace("+11,7", "+11,8"),
            "SKIPPED_TEST",
        ),
        (
            "--- a/inventory.py\n+++ b/inventory.py\n@@ -0,0 +1 @@\n+def invalid(\n",
            "COLLECTION_FAILED",
        ),
    ],
)
async def test_invalid_suite_cannot_reach_acceptance(patch, error):
    async with runner(task()) as client:
        await client.run("baseline")
        with pytest.raises(RunError, match=error):
            await client.run("candidate", patch)
        assert [r.stage for r in client.receipts] == ["baseline"]
