import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from forgeagent.agent.repair import Action, RepairGraph, make_diff, read_source
from forgeagent.cli.repair import ORIGIN, CallLog, profile, publish, verify_inputs
from forgeagent.llm.adapters import OpenAICompatible, Replay
from forgeagent.llm.contracts import ChatRequest, GatewayError
from forgeagent.llm.gateway import Gateway
from forgeagent.runner.protocol import SessionInfo
from forgeagent.runner.workspace import CASE, SPEC, RunError, apply_patch, baseline

REPLAY = (CASE / "replay.json").read_text(encoding="utf-8")


def test_frozen_inputs_and_edit():
    assert len(verify_inputs()) == 64
    base = baseline()
    diff = make_diff(base, Action.model_validate_json(REPLAY))
    assert apply_patch(base, diff, base.hash) == baseline(True)
    assert "class Order" in read_source(base, 1, 10)
    for start, end in [(0, 1), (2, 1), (1, 200)]:
        with pytest.raises(RunError, match="READ_RANGE"):
            read_source(base, start, end)
    for change in [
        dict(file="test_inventory.py"),
        dict(action="done"),
        dict(command="echo"),
        dict(end=1),
    ]:
        with pytest.raises(ValidationError):
            Action.model_validate(json.loads(REPLAY) | change)


class StubRunner:
    def __init__(self, normal=False):
        self.info = SessionInfo(project_id=uuid4(), task_id=uuid4(), normal=normal)
        self.base = baseline()
        self.receipts = []

    async def run(self, stage, patch=""):
        self.receipts.append(stage)
        result = "PASSED"
        if stage == "baseline":
            result = "NOT_REPRODUCED" if self.info.normal else "REPRODUCED"
        return SimpleNamespace(verdict=SimpleNamespace(result=result, failed=[SPEC["target"]]))


async def test_graph_uses_gateway_and_no_private_material():
    requests = []

    class Capture(Replay):
        async def generate(self, request, profile):
            requests.append(request.prompt)
            return await super().generate(request, profile)

    client = StubRunner()
    log = CallLog()
    graph = RepairGraph(client, Gateway(Capture(REPLAY), profile(False), log))
    patch = await graph.run()
    assert "inventory.py" in patch and len(log.records) == 1
    assert client.receipts == ["baseline", "candidate", "verify", "acceptance"]
    assert len(requests) == 1
    for private in [
        "test_acceptance",
        "reference.patch",
        "if order.cancelled:",
        "interleaved_deliveries",
    ]:
        assert private not in requests[0]


@pytest.mark.parametrize(
    "normal,response,expected,count",
    [
        (True, REPLAY, "BASELINE_NOT_REPRODUCED", 0),
        (False, '{"action":"read","file":"inventory.py","start":1,"end":4}', "BUDGET_EXHAUSTED", 3),
        (False, '{"action":"done"}', "INVALID_OUTPUT", 1),
    ],
)
async def test_graph_failures(normal, response, expected, count):
    client = StubRunner(normal)
    log = CallLog()
    with pytest.raises((RunError, GatewayError), match=expected):
        await RepairGraph(client, Gateway(Replay(response), profile(False), log)).run()
    assert len(log.records) == count and client.receipts == ["baseline"]


def test_failure_never_publishes_patch(tmp_path):
    data = dict(task_id=str(uuid4()), status="FAILED")
    folder = publish(tmp_path, data, "not valid")
    assert [p.name for p in folder.iterdir()] == ["report.json"]
    with pytest.raises(RunError):
        publish(
            tmp_path, dict(task_id=str(uuid4()), status="SUCCEEDED", patch_sha256="other"), "bad"
        )


async def test_deepseek_parameters(monkeypatch):
    monkeypatch.setenv("FORGEAGENT_MODEL_KEY", "unit-test")

    def check(request):
        assert request.url == ORIGIN + "/chat/completions"
        data = json.loads(request.content)
        assert data["model"] == "deepseek-flash" and data["thinking"]["type"] == "disabled"
        assert data["max_tokens"] == 1024 and "max_completion_tokens" not in data
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": REPLAY}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 400, "completion_tokens": 125},
            },
        )

    adapter = OpenAICompatible(ORIGIN, httpx.MockTransport(check))
    request = ChatRequest(
        project_id=uuid4(),
        task_id=uuid4(),
        logical_id=uuid4(),
        repository="inventory",
        content_kind="synthetic",
        prompt="unit",
        prompt_version="mock",
    )
    assert (await adapter.generate(request, profile(True))).text == REPLAY
