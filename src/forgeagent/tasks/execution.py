"""Offline inventory worker. Every new attempt revalidates in a clean Runner."""

import asyncio
from uuid import UUID

from forgeagent.agent.repair import Action, RepairGraph, State
from forgeagent.cli.repair import profile, verify_inputs
from forgeagent.db.ledger import PostgresLedger
from forgeagent.llm.adapters import Replay
from forgeagent.llm.contracts import GatewayError
from forgeagent.llm.gateway import Gateway
from forgeagent.runner.client import Runner, runner
from forgeagent.runner.protocol import SessionInfo
from forgeagent.runner.workspace import CASE, SPEC, RunError, digest

from .service import Lease, Lost, Row, TaskService


class DurableGraph(RepairGraph):
    def __init__(
        self,
        client: Runner,
        gateway: Gateway,
        service: TaskService,
        lease: Lease,
        parent: Row | None,
    ) -> None:
        super().__init__(client, gateway)
        self.service = service
        self.lease = lease
        self.parent = parent
        self.action: Action | None = None

    async def snapshot(self, phase: str, next_node: str, patch: str = "") -> None:
        receipt = self.runner.receipts[-1]
        await self.service.save(
            self.lease,
            phase,
            dict(
                graph="inventory-v1",
                thread_id=str(self.lease.task),
                revision=self.lease.revision,
                image=receipt.grant.image,
                base=self.runner.base.hash,
                workspace=receipt.grant.workspace_hash,
                result=receipt.verdict.result,
                next_node=next_node,
                patch_hash=digest(patch.encode()),
                action=self.action.model_dump() if self.action else None,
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
        await self.snapshot("reproduced", "read")
        return result

    async def decide(self, state: State) -> State:
        if self.parent and self.action:
            self.parent = None
            self.mark("restore_decision")
            return {"action": self.action}
        result = await super().decide(state)
        self.action = result["action"]
        await self.snapshot("planned", "candidate")
        return result

    async def candidate(self, state: State) -> State:
        result = await super().candidate(state)
        await self.snapshot(
            "candidate", "verify" if result["passed"] else "decide", result["patch"]
        )
        return result

    async def verify(self, state: State) -> State:
        result = await super().verify(state)
        await self.snapshot("verified", "publish", state["patch"])
        return result


async def execute(service: TaskService, lease: Lease) -> None:
    try:
        await asyncio.to_thread(verify_inputs)
        parent = await service.restore(lease)
        info = SessionInfo(
            project_id=lease.project,
            task_id=lease.task,
            attempt_no=lease.attempt,
            normal=lease.revision == SPEC["normal_revision"],
        )
        script = await asyncio.to_thread((CASE / "replay.json").read_text, encoding="utf-8")
        gateway = Gateway(Replay(script), profile(False), PostgresLedger(service.db, lease))
        async with runner(info) as client:
            client.consume = lambda grant, stage: service.start(lease, grant, stage)
            graph = DurableGraph(client, gateway, service, lease, parent)
            patch = await graph.run()
        tests = [
            dict(
                stage=x.stage,
                result=x.verdict.result,
                collected=x.verdict.collected,
                workspace=x.grant.workspace_hash,
                patch_hash=x.patch_hash,
            )
            for x in client.receipts
        ]
        report = dict(
            attempt=lease.attempt,
            revision=lease.revision,
            tests=tests,
            patch_sha256=digest(patch.encode()),
            restored=bool(parent),
        )
        await service.finish(lease, report, patch)
    except (RunError, GatewayError) as exc:
        if str(exc) in ("RUNNER_UNAVAILABLE", "CLEANUP_FAILED"):
            raise
        await service.finish(lease, {"error": str(exc)})
    except ValueError:
        await service.finish(lease, {"error": "CHECKPOINT_INVALID"})


async def consume(service: TaskService, tid: UUID, generation: int, worker: str) -> None:
    lease = await service.claim(tid, generation, worker)
    if not lease:
        return
    work = asyncio.create_task(execute(service, lease))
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
