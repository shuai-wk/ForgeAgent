"""Fail closed on missing, repeated, skipped or incomplete pytest events."""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .workspace import PROFILES, RunError


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Event(Strict):
    node: str
    when: Literal["setup", "call", "teardown"]
    outcome: Literal["passed", "failed", "skipped"]
    failure: str


class Collection(Strict):
    collected: list[str]
    events: list[Event]
    errors: bool


class Observations(Strict):
    values: list[int]
    cancelled: list[bool]


class Verdict(Strict):
    result: Literal["REPRODUCED", "NOT_REPRODUCED", "PASSED", "FAILED"]
    collected: int
    passed: int
    failed: list[str]
    exit_code: int


def visible(code: int, data: bytes, *, module: str = "inventory", baseline: bool) -> Verdict:
    try:
        report = Collection.model_validate_json(data)
    except ValidationError:
        raise RunError("INVALID_TEST_REPORT") from None
    target = PROFILES[module]["target"]
    expected = [target, *PROFILES[module]["known_pass"]]
    if report.errors or sorted(report.collected) != sorted(expected):
        raise RunError("COLLECTION_FAILED")
    failures: dict[str, str] = {}
    if len(report.events) != len(expected) * 3:
        raise RunError("INCOMPLETE_TESTS")
    for node in expected:
        events = [x for x in report.events if x.node == node]
        if [e.when for e in events] != ["setup", "call", "teardown"]:
            raise RunError("INCOMPLETE_TESTS")
        if any(e.outcome == "skipped" for e in events):
            raise RunError("SKIPPED_TEST")
        if events[0].outcome != "passed" or events[2].outcome != "passed":
            raise RunError("TEST_ENVIRONMENT_ERROR")
        if events[1].outcome == "failed":
            failures[node] = events[1].failure
    if code != int(bool(failures)):
        raise RunError("EXIT_MISMATCH")
    result: Literal["REPRODUCED", "NOT_REPRODUCED", "PASSED", "FAILED"]
    if baseline:
        match = (
            list(failures) == [target] and PROFILES[module]["expected_failure"] in failures[target]
        )
        result = "REPRODUCED" if match else "NOT_REPRODUCED"
    else:
        result = "FAILED" if failures else "PASSED"
    return Verdict(
        result=result,
        collected=len(expected),
        passed=len(expected) - len(failures),
        failed=list(failures),
        exit_code=code,
    )


def acceptance(code: int, data: bytes, module: str = "inventory") -> Verdict:
    if module != "inventory":
        expected = {
            "dates": ["1900-03-01", "2000-02-29", "2024-03-01", "2024-05-01"],
            "pagination": [list(range(13))] * 4,
        }[module]
        try:
            if code or json.dumps(json.loads(data)) != json.dumps(expected):
                raise RunError("ACCEPTANCE_FAILED")
        except ValueError:
            raise RunError("ACCEPTANCE_FAILED") from None
        return Verdict(result="PASSED", collected=4, passed=4, failed=[], exit_code=0)
    try:
        actual = Observations.model_validate_json(data)
    except ValidationError:
        raise RunError("ACCEPTANCE_FAILED") from None
    if code != 0 or actual.values != [23, 5, 9, 9, 9, 9] or actual.cancelled != [True, True]:
        raise RunError("ACCEPTANCE_FAILED")
    return Verdict(result="PASSED", collected=2, passed=2, failed=[], exit_code=code)
