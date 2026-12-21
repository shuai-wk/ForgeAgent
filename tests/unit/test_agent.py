import asyncio
from uuid import uuid4

import pytest
from pydantic import ValidationError

from forgeagent.agent.mcp import Client
from forgeagent.agent.repair import Action, make_diff
from forgeagent.agent.tools import Scope, Server
from forgeagent.runner.workspace import CASE, PROFILES, SPEC, RunError, apply_patch, baseline
from forgeagent.tasks.execution import select_best


def scope():
    tree = baseline()
    return Scope(
        project=uuid4(),
        task=uuid4(),
        user=uuid4(),
        attempt=1,
        generation=1,
        revision=SPEC["revision"],
        module="inventory",
        profile=SPEC["test_profile_id"],
        source=tree.source.decode(),
        tests=tree.tests.decode(),
    )


def test_tools():
    s = Server(scope())
    for name in ("exec", "shell", "delete"):
        with pytest.raises(RunError, match="UNKNOWN_TOOL"):
            s.call(name, {})
    with pytest.raises(ValidationError):
        s.call("list_files", dict(user="x"))
    with pytest.raises(RunError, match="FILE_DENIED"):
        s.call("read_file", dict(file="../secrets", start=1, end=1))
    with pytest.raises(RunError, match="READ_RANGE"):
        s.call("read_file", dict(file="inventory.py", start=1, end=500))
    action = Action.model_validate_json((CASE / "replay.json").read_text("utf8"))
    patch = make_diff(s.base, action)
    args = dict(operation="edit", expected=s.base.hash, parent=0, patch=patch)
    first = s.call("apply_patch", args)
    assert first == s.call("apply_patch", args) and len(s.versions) == 2
    with pytest.raises(RunError, match="OPERATION_CONFLICT"):
        s.call("apply_patch", dict(args, patch="other"))
    with pytest.raises(RunError, match="TREE_CONFLICT"):
        s.call("apply_patch", dict(args, operation="stale"))
    with pytest.raises(RunError, match="TEST_DENIED"):
        s.call("run_tests", dict(expected=s.current.hash, profile="arbitrary"))
    assert s.call("get_git_diff", {})["patch"] == patch


def test_three_versions():
    s = Server(scope())
    versions = []
    parents = []
    for n, failed in enumerate([["a", "b"], ["regression"], []], 1):
        parent = s.parent
        parents.append(parent)
        action = Action(
            action="replace",
            file="inventory.py",
            intent="rename",
            before="def cancel(order: Order, available: int) -> int:"
            if not parent
            else "def change1(order: Order, available: int) -> int:",
            after=f"def change{n}(order: Order, available: int) -> int:",
        )
        applied = s.call(
            "apply_patch",
            dict(
                operation=str(n),
                expected=s.current.hash,
                parent=parent,
                patch=make_diff(s.current, action),
            ),
        )
        versions.append(dict(number=n, failed=failed, lines=2, files=1))
        assert apply_patch(s.base, applied["patch"], s.base.hash) == s.current
        assert not s.call("find_symbol", dict(query="cancel"))["items"]
        s.result(
            dict(workspace=s.current.hash, failed=failed),
            select_best(versions, {"a", "b", "c", "d", "e"}),
        )
    assert parents == [0, 1, 1] and s.parent == 3
    assert "change2" not in s.current.source.decode()


@pytest.mark.parametrize("module", ["dates", "pagination"])
def test_fixtures(module):
    base = baseline(False, module)
    spec = PROFILES[module]
    assert base.commit() == spec["revision"]
    ref = (CASE.parent / module / spec["reference"]).read_text("utf8")
    assert apply_patch(base, ref, base.hash).tests == base.tests


async def test_transport_failures(monkeypatch):
    from types import SimpleNamespace

    class Sink:
        def write(self, data):
            pass

        async def drain(self):
            pass

    stream = asyncio.StreamReader()
    c = Client(SimpleNamespace(stdin=Sink(), stdout=stream), None, None)
    original = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda _: original(0.01))
    with pytest.raises(RunError, match="MCP_TIMEOUT"):
        await c.rpc("tools/list", {})
    stream.feed_eof()
    with pytest.raises(RunError, match="MCP_EXIT"):
        await c.rpc("tools/list", {})


def test_heldout_frozen_without_running_cases():
    import ast
    import json

    from forgeagent.runner.workspace import ROOT, digest

    cases = json.loads((ROOT / "eval/repair-heldout.json").read_text("utf8"))
    assert (
        len({c["repository"] for c in cases})
        == len({c["defect_family"] for c in cases})
        == len(cases)
        == 10
    )
    for case in cases:
        expected = case.pop("sha256")
        assert case["status"] == "frozen" and case["split"] == "heldout"
        assert digest(json.dumps(case, sort_keys=True).encode()) == expected
        file, name = case["target"].split("::")
        assert "def " + name + "(" in case["files"][file]
        for source in [*case["files"].values(), case["private_assertion"]]:
            ast.parse(source)
