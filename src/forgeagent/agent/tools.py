"""Private MCP stdio server for one fixed attempt. No host path or command tool."""

import ast
import difflib
import json
import sys
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, ValidationError

from forgeagent.runner.verify import Strict
from forgeagent.runner.workspace import PROFILES, RunError, Tree, apply_patch, digest

Row = dict[str, Any]
VERSION = "2025-06-18"


class Scope(Strict):
    project: UUID
    task: UUID
    user: UUID
    attempt: int = Field(ge=1)
    generation: int = Field(ge=1)
    revision: str
    profile: str
    module: Literal["inventory", "dates", "pagination"]
    source: str
    tests: str


class Empty(Strict):
    pass


class Read(Strict):
    file: str
    start: int = Field(ge=1)
    end: int = Field(ge=1)


class Search(Strict):
    query: str = Field(min_length=1, max_length=128)


class Write(Strict):
    operation: str = Field(pattern="^[a-zA-Z0-9_-]{1,80}$")
    parent: int = Field(ge=0)
    expected: str
    patch: str = Field(max_length=16384)


class Test(Strict):
    expected: str
    profile: str


TOOLS: dict[str, type[Strict]] = {
    "list_files": Empty,
    "read_file": Read,
    "search_code": Search,
    "find_symbol": Search,
    "find_references": Search,
    "apply_patch": Write,
    "get_git_diff": Empty,
    "run_tests": Test,
    "get_test_result": Empty,
}


class Server:
    def __init__(self, scope: Scope):
        self.scope = scope
        self.base = self.current = Tree(scope.source.encode(), scope.tests.encode(), scope.module)
        spec = PROFILES[scope.module]
        if (
            scope.profile != spec["test_profile_id"]
            or scope.revision != spec["revision"]
            or self.base.commit() != scope.revision
        ):
            # A normal control may reproduce only. It has no mutable workspace.
            if (
                scope.module != "inventory"
                or scope.revision != spec.get("normal_revision")
                or scope.profile != spec["test_profile_id"]
                or self.base.commit(spec["revision"]) != scope.revision
            ):
                raise RunError("SCOPE_MISMATCH")
        self.versions = [self.base]
        self.diffs = [""]
        self.parent = 0
        self.seen: dict[str, tuple[str, Row]] = {}
        self.last: Row = {}

    def result(self, observation: Row, best: int) -> None:
        if observation["workspace"] != self.current.hash or not 0 <= best < len(self.versions):
            raise RunError("TREE_CONFLICT")
        self.parent = best
        self.current = self.versions[best]
        self.last = observation if observation["workspace"] == self.current.hash else {}

    def call(self, name: str, args: Row) -> Row:
        if name not in TOOLS:
            raise RunError("UNKNOWN_TOOL")
        obj = TOOLS[name].model_validate(args)
        tree = self.current
        if isinstance(obj, Read):
            if obj.file not in tree.files:
                raise RunError("FILE_DENIED")
            lines = tree.files[obj.file].decode().splitlines(keepends=True)
            if not obj.start <= obj.end <= len(lines) or obj.end - obj.start >= 100:
                raise RunError("READ_RANGE")
            return dict(text="".join(lines[obj.start - 1 : obj.end]))
        if isinstance(obj, Search):
            hits: list[Row] = []
            for file, raw in tree.files.items():
                code = raw.decode()
                if name == "search_code":
                    matches = [
                        n for n, line in enumerate(code.splitlines(), 1) if obj.query in line
                    ]
                else:
                    try:
                        parsed = ast.parse(code)
                    except SyntaxError:
                        continue
                    matches = [
                        node.lineno
                        for node in ast.walk(parsed)
                        if (
                            name == "find_symbol"
                            and isinstance(
                                node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)
                            )
                            and node.name == obj.query
                        )
                        or (
                            name == "find_references"
                            and isinstance(node, ast.Name)
                            and node.id == obj.query
                        )
                    ]
                hits.extend(dict(file=file, line=n) for n in matches)
            return dict(items=hits[:20], static=True, workspace=tree.hash)
        if isinstance(obj, Write):
            if self.scope.revision != PROFILES[self.scope.module]["revision"]:
                raise RunError("FILE_DENIED")
            sig = digest(json.dumps(args, sort_keys=True).encode())
            prior = self.seen.get(obj.operation)
            if prior:
                if prior[0] != sig:
                    raise RunError("OPERATION_CONFLICT")
                return prior[1]
            if obj.parent != self.parent or tree.hash != obj.expected:
                raise RunError("TREE_CONFLICT")
            if len(self.versions) > 3:
                raise RunError("BUDGET_EXHAUSTED")
            updated = apply_patch(tree, obj.patch, obj.expected)
            if updated.hash in [v.hash for v in self.versions]:
                raise RunError("NO_PROGRESS")

            diff = "".join(
                difflib.unified_diff(
                    self.base.source.decode().splitlines(True),
                    updated.source.decode().splitlines(True),
                    fromfile="a/" + tree.filename,
                    tofile="b/" + tree.filename,
                )
            )
            if len(diff.encode()) > 15000:
                raise RunError("OUTPUT_LIMIT")
            self.parent = len(self.versions)
            self.current = updated
            self.versions.append(updated)
            self.diffs.append(diff)
            self.last = {}
            result = dict(number=self.parent, workspace=updated.hash, patch=diff)
            self.seen[obj.operation] = (sig, result)
            return result
        if isinstance(obj, Test):
            if obj.profile != self.scope.profile or obj.expected != tree.hash or not self.parent:
                raise RunError("TEST_DENIED")
            return dict(workspace=tree.hash, profile=obj.profile)
        if name == "get_test_result":
            return self.last
        if name == "get_git_diff":
            return dict(patch=self.diffs[self.parent])
        return dict(files=list(tree.files), workspace=tree.hash)


def serve() -> None:
    server = Server(Scope.model_validate_json(sys.stdin.buffer.readline()))
    ready = False
    for raw in sys.stdin.buffer:
        req = json.loads(raw)
        method = req["method"]
        params = req.get("params", {})
        if method == "notifications/initialized":
            ready = True
            continue
        if method == "notifications/forgeagent/result":
            server.result(params["result"], params["best"])
            continue
        reply: Row = dict(jsonrpc="2.0", id=req["id"])
        try:
            if method == "initialize":
                reply["result"] = dict(
                    protocolVersion=VERSION,
                    capabilities={"tools": {}},
                    serverInfo=dict(name="forgeagent", version="1"),
                )
            elif ready and method == "tools/list":
                reply["result"] = dict(
                    tools=[
                        dict(name=n, inputSchema=t.model_json_schema()) for n, t in TOOLS.items()
                    ]
                )
            elif ready and method == "tools/call":
                result = server.call(params["name"], params["arguments"])
                text = json.dumps(result, ensure_ascii=False)
                if len(text.encode()) > 16384:
                    raise RunError("OUTPUT_LIMIT")
                reply["result"] = dict(content=[dict(type="text", text=text)], isError=False)
            else:
                reply["error"] = dict(code=-32601, message="UNKNOWN_METHOD")
        except (ValidationError, KeyError, TypeError, RunError) as e:
            reply["error"] = dict(
                code=-32602, message=str(e) if isinstance(e, RunError) else "INVALID_ARGUMENTS"
            )
        print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    serve()
