"""Worker-owned private pipe. Scope never comes from the model."""

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic
from typing import Literal, cast

from forgeagent.runner.workspace import RunError, Tree
from forgeagent.tasks.service import Lease, TaskService, guard
from forgeagent.telemetry import span

from .tools import VERSION, Row, Scope


class Client:
    def __init__(self, process: asyncio.subprocess.Process, service: TaskService, lease: Lease):
        self.process = process
        self.service = service
        self.lease = lease
        self.seq = 0

    async def rpc(self, method: str, params: Row) -> Row:
        p = self.process
        assert p.stdin and p.stdout
        self.seq += 1
        msg: Row = dict(jsonrpc="2.0", method=method, params=params)
        notice = method.startswith("notifications/")
        if not notice:
            msg["id"] = self.seq
        try:
            async with asyncio.timeout(5):
                p.stdin.write(json.dumps(msg).encode() + b"\n")
                await p.stdin.drain()
                if notice:
                    return {}
                raw = await p.stdout.readline()
                if not raw:
                    raise RunError("MCP_EXIT")
                data = json.loads(raw)
                if data["id"] != self.seq or data["jsonrpc"] != "2.0":
                    raise RunError("MCP_PROTOCOL")
                if "error" in data:
                    raise RunError(data["error"]["message"])
                result: Row = data["result"]
                return result
        except TimeoutError:
            raise RunError("MCP_TIMEOUT") from None
        except OSError:
            raise RunError("MCP_EXIT") from None
        except (KeyError, ValueError):
            raise RunError("MCP_PROTOCOL") from None

    async def call(self, name: str, **args: object) -> Row:
        flow = await self.service.workflow(self.lease)
        if len(flow["tools"]) >= 48:
            raise RunError("BUDGET_EXHAUSTED")
        start = monotonic()
        record: Row = dict(tool=name, version=1, attempt=self.lease.attempt)
        try:
            with span("repair.tool", tool=name):
                result = await self.rpc("tools/call", dict(name=name, arguments=args))
            text = result["content"][0]["text"]
            record["bytes"] = len(text.encode())
            output: Row = json.loads(text)
            return output
        except RunError as e:
            record["error"] = str(e)
            raise
        finally:
            record["ms"] = int((monotonic() - start) * 1000)
            await self.service.workflow(self.lease, record)


@asynccontextmanager
async def tools(service: TaskService, lease: Lease, base: Tree) -> AsyncIterator[Client]:
    async with service.db.begin() as c:
        t = await guard(c, lease)
        scope = Scope(
            task=lease.task,
            project=lease.project,
            user=t["creator"],
            generation=t["generation"],
            attempt=lease.attempt,
            revision=lease.revision,
            profile=t["profile"],
            module=cast(Literal["inventory", "dates", "pagination"], base.module),
            source=base.source.decode(),
            tests=base.tests.decode(),
        )
    p = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-X",
        "utf8",
        "-m",
        "forgeagent.agent.tools",
        env={
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert p.stdin
    try:
        p.stdin.write(scope.model_dump_json().encode() + b"\n")
        client = Client(p, service, lease)
        hello = await client.rpc(
            "initialize",
            dict(
                protocolVersion=VERSION,
                capabilities={},
                clientInfo=dict(name="worker", version="1"),
            ),
        )
        if hello["protocolVersion"] != VERSION:
            raise RunError("MCP_PROTOCOL")
        await client.rpc("notifications/initialized", {})
        yield client
    finally:
        p.stdin.close()
        try:
            await asyncio.wait_for(p.wait(), 3)
        except TimeoutError:
            p.kill()
            await p.wait()
