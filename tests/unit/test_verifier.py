import json

import pytest

from forgeagent.runner.verify import acceptance, visible
from forgeagent.runner.workspace import SPEC, RunError


def sample():
    ids = [SPEC["target"], *SPEC["known_pass"]]
    events = [
        dict(node=node, when=when, outcome="passed", failure="")
        for node in ids
        for when in ("setup", "call", "teardown")
    ]
    return dict(collected=ids, events=events, errors=False)


def encode(value):
    return json.dumps(value).encode()


def test_baseline_requires_exact_failure():
    data = sample()
    assert visible(0, encode(data), baseline=True).result == "NOT_REPRODUCED"
    data["events"][1].update(outcome="failed", failure="unexpected")
    assert visible(1, encode(data), baseline=True).result == "NOT_REPRODUCED"
    data["events"][1].update(failure=SPEC["expected_failure"])
    assert visible(1, encode(data), baseline=True).result == "REPRODUCED"
    data["events"][4].update(outcome="failed")
    assert visible(1, encode(data), baseline=True).result == "NOT_REPRODUCED"


@pytest.mark.parametrize(
    "case", ["skipped", "missing", "duplicate", "collection", "none", "exit", "teardown"]
)
def test_fail_closed(case):
    data = sample()
    if case == "skipped":
        data["events"][1]["outcome"] = "skipped"
    elif case == "missing":
        data["events"].pop()
    elif case == "duplicate":
        data["events"][3] = data["events"][0]
    elif case == "collection":
        data["errors"] = True
    elif case == "none":
        data["collected"] = []
    elif case == "teardown":
        data["events"][2]["outcome"] = "failed"
    with pytest.raises(RunError):
        visible(int(case == "exit"), encode(data), baseline=False)


def test_hidden_rejects_missing_wrong_and_untyped_answers():
    data = {"values": [23, 5, 9, 9, 9, 9], "cancelled": [True, True]}
    assert acceptance(0, encode(data)).passed == 2
    for bad in [
        data | {"values": [23]},
        data | {"cancelled": [1, 1]},
        data | {"values": [23, 5, 9, 9, 9, 10]},
        {},
    ]:
        with pytest.raises(RunError, match="ACCEPTANCE_FAILED"):
            acceptance(0, encode(bad))
