"""Project-scoped immutable bundles. Only server-generated UUIDs form paths."""

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from forgeagent.api.common import Problem
from forgeagent.runner.workspace import ROOT, digest


def root() -> Path:
    return Path(os.getenv("FORGEAGENT_VOLUME", str(ROOT / ".forgeagent/artifacts"))).resolve()


def bundle(task: UUID, patch: str, report: dict[str, Any]) -> bytes:
    return json.dumps([str(task), patch, report], sort_keys=True, separators=(",", ":")).encode()


def put(project: UUID, data: bytes) -> str:
    if os.getenv("FORGEAGENT_S3_ENDPOINT"):
        from .objects import transfer

        return transfer(project, data)
    directory = root() / project.hex
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve() != directory:
        raise OSError("invalid volume")
    path = directory / uuid4().hex
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if path.read_bytes() != data:
        raise OSError("short write")
    return path.name


def verify(project: UUID, key: str, data: bytes) -> None:
    if key.startswith("s3:"):
        from .objects import transfer

        transfer(project, data, key[3:])
        return
    path = root() / project.hex / UUID(key).hex
    if (
        path.resolve() != path
        or path.stat().st_size != len(data)
        or digest(path.read_bytes()) != digest(data)
    ):
        raise Problem(409, "DIGEST_MISMATCH", "产物校验失败")


async def check(t: dict[str, Any]) -> None:
    if t["expired"] and t["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"):
        raise Problem(410, "ARTIFACT_EXPIRED", "产物已过期")
    if t["state"] != "SUCCEEDED":
        return
    if key := t["workflow"].get("object"):
        try:
            await asyncio.to_thread(
                verify, t["project_id"], key, bundle(t["id"], t["patch"], t["report"])
            )
        except (ValueError, OSError):
            raise Problem(503, "STORAGE_UNAVAILABLE", "产物暂不可用") from None
