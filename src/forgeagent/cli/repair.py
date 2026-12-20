"""Local inventory trial. No arbitrary repository, credentials, path or model URL arguments."""

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

from forgeagent.agent.repair import PROMPT, TEMPLATE_ID, RepairGraph
from forgeagent.db.trial import trial
from forgeagent.llm.adapters import OpenAICompatible, Replay
from forgeagent.llm.contracts import (
    ChatAdapter,
    GatewayError,
    Grant,
    Ledger,
    Profile,
    Reservation,
    Usage,
)
from forgeagent.llm.gateway import Gateway
from forgeagent.runner.client import Runner, runner
from forgeagent.runner.protocol import SessionInfo
from forgeagent.runner.workspace import CASE, ROOT, SOURCE, SPEC, RunError, baseline, digest

ORIGIN = "https://api.deepseek.com"


def verify_inputs() -> str:
    fixture = (ROOT / "eval/inventory-v1.json").read_bytes()
    actual = {
        "id": SPEC["id"],
        "split": SPEC["split"],
        "revision": SPEC["revision"],
        "base_hash": baseline().hash,
        "manifest_sha256": digest((CASE / "manifest.json").read_bytes()),
        "template": TEMPLATE_ID,
        "template_sha256": digest(PROMPT.encode()),
        "visible_sha256": digest((ROOT / "deploy/runner/visible.py").read_bytes()),
        "behavior_sha256": digest((ROOT / "deploy/runner/behavior.py").read_bytes()),
    }
    if actual != json.loads(fixture):
        raise RunError("INPUT_DRIFT")
    return digest(fixture)


class CallLog:
    """Replay has no billable provider. Real reservations always go through PostgreSQL."""

    def __init__(self, delegate: Ledger | None = None) -> None:
        self.delegate = delegate
        self.records: dict[UUID, dict[str, Any]] = {}

    async def reserve(self, entry: Reservation) -> None:
        if len(self.records) >= 12:
            raise GatewayError("BUDGET_EXHAUSTED")
        if self.delegate:
            await self.delegate.reserve(entry)
        elif entry.provider != "replay" or entry.reserved_cost:
            raise GatewayError("MISSING_BUDGET")
        self.records[entry.request_id] = entry.model_dump(mode="json") | {"status": "UNKNOWN"}

    async def finish(
        self,
        request_id: UUID,
        usage: Usage | None,
        cost: Decimal | None,
        elapsed_ms: int,
        error: str | None,
    ) -> None:
        if self.delegate:
            await self.delegate.finish(request_id, usage, cost, elapsed_ms, error)
        item = self.records[request_id]
        item.update(error=error, elapsed_ms=elapsed_ms)
        if usage:
            item.update(usage.model_dump(), status="SETTLED", estimated_usd=str(cost))


def publish(root: Path, report: dict[str, Any], patch: str | None) -> Path:
    output = root / str(UUID(report["task_id"]))
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "artifacts"
        stage.mkdir()
        if report["status"] == "SUCCEEDED":
            if not patch or digest(patch.encode()) != report["patch_sha256"]:
                raise RunError("ARTIFACT_MISMATCH")
            (stage / "repair.patch").write_bytes(patch.encode())
        (stage / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        stage.rename(output)
    return output


def profile(live: bool) -> Profile:
    return Profile(
        provider=ORIGIN if live else "replay",
        model="deepseek-flash" if live else "script-v1",
        window=8192,
        max_output=1024,
        price_version="deepseek-2026-12-20-peak" if live else "offline",
        input_per_million=Decimal("0.30" if live else "0"),
        output_per_million=Decimal("1.20" if live else "0"),
    )


async def repair(args: argparse.Namespace) -> int:
    live = args.mode == "live"
    started = monotonic()
    info = SessionInfo(
        project_id=args.authorization or uuid4(), task_id=uuid4(), normal=args.normal
    )
    model = profile(live)
    report: dict[str, Any] = {
        "task_id": str(info.task_id),
        "started_at": datetime.now(UTC).isoformat(),
        "mode": args.mode,
        "case": SPEC["id"],
        "normal": info.normal,
        "instruction": SPEC["instruction"],
        "revision": SPEC["normal_revision" if info.normal else "revision"],
        "test_profile": SPEC["test_profile_id"],
        "model": model.model_dump(mode="json"),
        "limits": {
            "calls": args.max_calls if live else 12,
            "usd": str(args.max_usd or 0),
            "reads": 3,
            "patches": 3,
            "tests": 8,
            "seconds": 600,
        },
        "template": TEMPLATE_ID,
        "template_sha256": digest(PROMPT.encode()),
        "manifest_sha256": digest((CASE / "manifest.json").read_bytes()),
        "langgraph": version("langgraph"),
        "uv_lock_sha256": digest((ROOT / "uv.lock").read_bytes()),
        "scope": "controlled inventory only; provider charges are conservative estimates",
    }
    log = CallLog()
    graph: RepairGraph | None = None
    client: Runner | None = None
    patch = None
    error = None
    try:
        report["fixture_sha256"] = await asyncio.to_thread(verify_inputs)
        async with AsyncExitStack() as stack:
            grant = None
            adapter: ChatAdapter
            if live:
                adapter = OpenAICompatible(ORIGIN)
                adapter.check_ready()
                if not os.getenv("FORGEAGENT_TEST_PASSWORD"):
                    raise GatewayError("MISSING_BUDGET_DATABASE")
                log = CallLog(
                    await stack.enter_async_context(
                        trial(info.project_id, info.task_id, args.max_calls, args.max_usd)
                    )
                )
                grant = Grant(
                    project_id=info.project_id,
                    repository="inventory",
                    provider=ORIGIN,
                    allowed=frozenset({"synthetic"}),
                    enabled=True,
                )
            else:
                adapter = Replay((CASE / "replay.json").read_text(encoding="utf-8"))
            gateway = Gateway(adapter, model, log, grant=grant)
            client = await stack.enter_async_context(runner(info))
            graph = RepairGraph(client, gateway)
            patch = await graph.run()
    except (RunError, GatewayError) as exc:
        error = str(exc)
    except TimeoutError:
        error = "TASK_TIMEOUT"
    except Exception as exc:
        # Never put provider responses, DSNs or validation inputs into an artifact.
        error = "INTERNAL_" + type(exc).__name__
    if graph:
        if error:
            report["failed_stage"] = graph.stage
            graph.mark("failed")
        report["trace"] = graph.trace
    receipts = client.receipts if client else []
    report["tests"] = [r.model_dump(mode="json") for r in receipts]
    report["calls"] = list(log.records.values())
    report["unknown_charges"] = sum(c["status"] == "UNKNOWN" for c in log.records.values())
    report["elapsed_ms"] = int((monotonic() - started) * 1000)
    if not error and patch and len(receipts) >= 4:
        last = receipts[-3:]
        if (
            [r.stage for r in last] == ["candidate", "verify", "acceptance"]
            and receipts[0].verdict.result == "REPRODUCED"
            and all(
                r.verdict.result == "PASSED" and r.patch_hash == digest(patch.encode())
                for r in last
            )
            and len({r.grant.workspace_hash for r in last}) == 1
            and len({r.grant.image for r in receipts}) == 1
        ):
            report.update(status="SUCCEEDED", patch_sha256=digest(patch.encode()), files=[SOURCE])
    if "status" not in report:
        error = error or "INCOMPLETE_VERIFICATION"
        report.update(status="FAILED", error=error)
    output = await asyncio.to_thread(publish, ROOT / ".forgeagent/runs", report, patch)
    print(report["status"], error or "", output.relative_to(ROOT) / "report.json")
    return int(error is not None)


def main() -> None:
    parser = argparse.ArgumentParser(prog="forgeagent")
    parser.add_argument("command", choices=["repair", "projects"])
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    parser.add_argument("--normal", action="store_true")
    parser.add_argument("--authorization", type=UUID)
    parser.add_argument("--max-calls", type=int)
    parser.add_argument("--max-usd", type=Decimal)
    args = parser.parse_args()
    if args.command == "projects":
        from .projects import list_projects

        raise SystemExit(list_projects())
    if args.mode == "live":
        if (
            args.normal
            or not args.authorization
            or not args.max_calls
            or not 1 <= args.max_calls <= 6
            or not args.max_usd
            or not args.max_usd.is_finite()
            or not 0 < args.max_usd <= Decimal("0.02")
        ):
            parser.error(
                "live requires an authorization UUID, 1..6 calls and a positive USD cap <= 0.02"
            )
    raise SystemExit(asyncio.run(repair(args)))


if __name__ == "__main__":
    main()
