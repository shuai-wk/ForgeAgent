"""Durable repair graph for registered synthetic snapshots."""

import asyncio
from typing import Literal, cast
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from forgeagent.agent.mcp import Client, tools
from forgeagent.agent.repair import Action, RepairGraph, State, make_diff
from forgeagent.cli.repair import profile, verify_inputs
from forgeagent.db.ledger import PostgresLedger
from forgeagent.llm.adapters import Replay
from forgeagent.llm.contracts import GatewayError
from forgeagent.llm.gateway import Gateway
from forgeagent.runner.client import Runner, runner
from forgeagent.runner.protocol import SessionInfo
from forgeagent.runner.workspace import (
    CASE,
    PROFILES,
    SPEC,
    RunError,
    apply_patch,
    digest,
    module_for,
)
from forgeagent.telemetry import span

from .service import Lease, Lost, Paused, Row, TaskService, fingerprint


def select_best(versions: list[Row], targets: set[str]) -> int:
    def rank(v: Row) -> tuple[int, int, int]:
        return len(v["failed"]), v["files"], v["lines"]

    best: Row = dict(number=0, failed=targets, files=0, lines=0)
    for v in versions:
        if set(v["failed"]) <= targets and rank(v) < rank(best):
            best = v
    return int(best["number"])


class DurableGraph(RepairGraph):
    def __init__(
        self,
        client: Runner,
        gateway: Gateway,
        service: TaskService,
        lease: Lease,
        parent: Row | None,
        mcp: Client,
        flow: Row,
    ) -> None:
        super().__init__(client, gateway)
        self.service = service
        self.lease = lease
        self.parent = parent
        self.mcp = mcp
        self.spec = PROFILES[client.base.module]
        self.action: Action | None = None
        self.plan: Row = {}
        self.flow = flow
        self.versions: list[Row] = flow.get("versions", [])
        self.best = flow.get("best", 0)
        self.edit = ""
        self.location: Row = {}

    def tests(self) -> list[Row]:
        tests = [
            dict(
                stage=x.stage,
                result=x.verdict.result,
                collected=x.verdict.collected,
                workspace=x.grant.workspace_hash,
                patch_hash=x.patch_hash,
            )
            for x in self.runner.receipts
        ]
        return tests

    async def snapshot(self, phase: str, next_node: str, patch: str = "") -> None:
        r = self.runner.receipts[-1]
        await self.service.save(
            self.lease,
            phase,
            dict(
                graph="repair-v2",
                thread_id=str(self.lease.task),
                revision=self.lease.revision,
                image=r.grant.image,
                base=self.runner.base.hash,
                workspace=r.grant.workspace_hash,
                result=r.verdict.result,
                next_node=next_node,
                tests=self.tests() if phase == "verified" else [],
                verified_attempt=self.lease.attempt,
                verified_patch=patch if phase == "verified" else "",
                patch_hash=digest(patch.encode()),
                action=self.action.model_dump() if self.action else None,
                plan=self.plan,
                versions=self.versions,
                best=self.best,
            ),
        )

    async def reproduce(self, state: State) -> State:
        result = await super().reproduce(state)
        if self.parent:
            if (
                self.parent["image"] != self.runner.receipts[0].grant.image
                or self.parent["base"] != self.runner.base.hash
            ):
                raise RunError("CHECKPOINT_MISMATCH")
            if self.parent["action"]:
                self.action = Action.model_validate(self.parent["action"])
            self.plan = self.parent.get("plan", {})
        else:
            await self.snapshot("reproduced", "locate")
        return result

    async def locate(self, state: State) -> State:
        base = self.runner.base
        symbol = {"inventory": "cancel", "dates": "tomorrow", "pagination": "page"}[base.module]
        hits = await self.mcp.call("find_symbol", query=symbol)
        refs = await self.mcp.call("find_references", query=symbol)
        source = [x for x in hits["items"] if x["file"] == base.filename]
        if not source or not refs["items"]:
            raise RunError("INSUFFICIENT_CONTEXT")
        self.location = dict(
            symbol=symbol,
            definition=source[0],
            references=refs["items"][:4],
            target=self.spec["target"],
        )
        return {}

    async def fetch(self, state: State) -> State:
        base = self.runner.base
        action = state.get("action")
        if state["reads"] >= 3:
            raise RunError("BUDGET_EXHAUSTED")
        data = await self.mcp.call(
            "read_file",
            file=action.file if action else base.filename,
            start=action.start if action else 1,
            end=action.end if action else len(base.source.splitlines()),
        )
        return dict(source=data["text"], reads=state["reads"] + 1)

    async def decide(self, state: State) -> State:
        if self.flow.get("frozen"):
            return {}
        if self.parent and self.action:
            self.parent = None
            return {"action": self.action}
        self.action = (await super().decide(state))["action"]
        return {"action": self.action}

    async def planning(self, state: State) -> State:
        base = self.runner.base
        if len(self.versions) >= 3 and not self.best:
            raise RunError("BUDGET_EXHAUSTED")
        if self.action:
            self.edit = make_diff(base, self.action)
        else:
            self.edit = self.flow["frozen"]
            if digest(self.edit.encode()) != self.flow["frozen_hash"]:
                raise RunError("TREE_CONFLICT")
        version = len(self.versions) + 1
        if self.plan.get("patch_hash") == digest(self.edit.encode()):
            version = self.plan["version"]
        self.plan = dict(
            version=version,
            revision=self.lease.revision,
            base=base.hash,
            location=self.location,
            files=[base.filename],
            intent=self.action.intent if self.action else "独立复测",
            profile=self.spec["test_profile_id"],
            risk="source-only",
            patch_hash=digest(self.edit.encode()),
        )
        if self.flow.get("approved") == fingerprint(self.plan):
            self.mark("approved_resume")
        else:
            await self.snapshot("planned", "candidate")
        return {}

    async def candidate(self, state: State) -> State:
        base = self.runner.base
        patch = self.edit
        existing = next((v for v in self.versions if v["sha256"] == self.plan["patch_hash"]), None)
        if existing and existing["failed"]:
            raise RunError("NO_PROGRESS")
        created = await self.mcp.call(
            "apply_patch",
            operation=self.plan["patch_hash"],
            parent=0,
            expected=base.hash,
            patch=patch,
        )
        patch = created["patch"]
        workspace = apply_patch(base, patch, base.hash).hash
        if workspace != created["workspace"]:
            raise RunError("TREE_CONFLICT")
        await self.mcp.call("run_tests", expected=workspace, profile=self.spec["test_profile_id"])
        receipt = await self.runner.run("candidate", patch)
        failed = receipt.verdict.failed
        if not existing:
            self.versions.append(
                dict(
                    number=len(self.versions) + 1,
                    parent=self.best,
                    workspace=workspace,
                    patch=patch,
                    sha256=digest(patch.encode()),
                    failed=failed,
                    files=1,
                    lines=sum(line.startswith(("+", "-")) for line in patch.splitlines()[2:]),
                    fingerprint=fingerprint(dict(tree=workspace, failed=failed)),
                    plan=self.plan,
                )
            )
        self.best = select_best(self.versions, {self.spec["target"]})
        await self.mcp.rpc(
            "notifications/forgeagent/result",
            dict(
                result=dict(workspace=workspace, failed=failed),
                best=created["number"] if not failed else 0,
            ),
        )
        await self.snapshot(
            "candidate" if not failed else "rollback", "verify" if not failed else "decide", patch
        )
        return dict(
            patch=patch,
            passed=not failed,
            feedback=failed[:4] + ["Previous edit failed: " + digest(patch.encode())],
            rounds=len(self.versions),
        )

    async def verify(self, state: State) -> State:
        result = await super().verify(state)
        await self.snapshot("verified", "publish", state["patch"])
        return result

    async def run(self) -> str:
        graph = StateGraph(State)
        for name, node in [
            ("reproduce", self.reproduce),
            ("locate", self.locate),
            ("fetch", self.fetch),
            ("decide", self.decide),
            ("plan", self.planning),
            ("candidate", self.candidate),
            ("verify", self.verify),
        ]:
            graph.add_node(name, node)
        graph.add_edge(START, "reproduce")
        graph.add_edge("reproduce", "locate")
        graph.add_edge("locate", "fetch")
        graph.add_edge("fetch", "decide")
        graph.add_conditional_edges(
            "decide",
            lambda s: "fetch" if s.get("action") and s["action"].action == "read" else "plan",
        )
        graph.add_edge("plan", "candidate")
        graph.add_conditional_edges("candidate", lambda s: "verify" if s["passed"] else "decide")
        graph.add_edge("verify", END)
        with tracing_context(enabled=False):
            async with asyncio.timeout_at(self.deadline):
                result = await graph.compile().ainvoke(
                    {"rounds": 0}, config={"recursion_limit": 30}
                )
        return str(result["patch"])


async def execute(service: TaskService, lease: Lease, *, review: Gateway | None = None) -> None:
    try:
        await asyncio.to_thread(verify_inputs)
        module = module_for(lease.revision)
        flow = await service.workflow(lease)
        parent = await service.restore(lease)
        if parent and parent.get("next_node") == "publish" and parent.get("verified_patch"):
            await service.finish(
                lease,
                dict(
                    attempt=lease.attempt,
                    verified_attempt=parent["verified_attempt"],
                    revision=lease.revision,
                    tests=parent["tests"],
                    patch_sha256=parent["patch_hash"],
                    restored=True,
                    parent_task_id=flow.get("parent_task_id"),
                    mode=flow.get("mode", "repair"),
                    image=parent["image"],
                ),
                parent["verified_patch"],
            )
            return
        info = SessionInfo(
            project_id=lease.project,
            module=cast(Literal["inventory", "dates", "pagination"], module),
            task_id=lease.task,
            attempt_no=lease.attempt,
            normal=lease.revision == SPEC["normal_revision"],
        )
        if review:
            if lease.revision != SPEC["revision"] or flow.get("frozen"):
                raise RunError("NOT_AUTHORIZED")
            gateway = Gateway(
                review.adapter,
                review.profile,
                PostgresLedger(service.db, lease, review=True),
                grant=review.grant,
                retries=0,
            )
        else:
            script = (
                "{}"
                if flow.get("frozen")
                else await asyncio.to_thread(
                    (CASE.parent / module / "replay.json").read_text, encoding="utf-8"
                )
            )
            gateway = Gateway(Replay(script), profile(False), PostgresLedger(service.db, lease))
        async with runner(info) as client, tools(service, lease, client.base) as mcp:
            client.consume = lambda grant, stage: service.start(lease, grant, stage)
            graph = DurableGraph(client, gateway, service, lease, parent, mcp, flow)
            patch = await graph.run()
        tests = graph.tests()
        report = dict(
            attempt=lease.attempt,
            revision=lease.revision,
            tests=tests,
            patch_sha256=digest(patch.encode()),
            restored=bool(parent),
            parent_task_id=flow.get("parent_task_id"),
            mode=flow.get("mode", "repair"),
            image=client.receipts[0].grant.image,
        )
        await service.finish(lease, report, patch)
    except TimeoutError:
        await service.finish(lease, {"error": "TASK_TIMEOUT"})
    except Paused:
        return
    except (RunError, GatewayError) as exc:
        if str(exc) in ("RUNNER_UNAVAILABLE", "CLEANUP_FAILED"):
            raise
        await service.finish(lease, {"error": str(exc)})
    except ValueError:
        await service.finish(lease, {"error": "CHECKPOINT_INVALID"})


async def consume(
    service: TaskService, tid: UUID, generation: int, worker: str, *, review: Gateway | None = None
) -> None:
    lease = await service.claim(tid, generation, worker)
    if not lease:
        return

    async def run_attempt(active: Lease) -> None:
        with span("repair.attempt", active.parent_trace):
            if review is None:
                await execute(service, active)
            else:
                await execute(service, active, review=review)

    work = asyncio.create_task(run_attempt(lease))
    try:
        while not work.done():
            if not (await asyncio.wait([work], timeout=5))[0]:
                await service.heartbeat(lease)
        await work
    except Lost:
        if not work.done():
            work.cancel()
        outcome = (await asyncio.gather(work, return_exceptions=True))[0]
        if isinstance(outcome, (Lost, asyncio.CancelledError)):
            await service.cleaned(lease)
    finally:
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
