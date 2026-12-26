"""Persistent local showcase. Never point at a user-supplied DSN or backup path."""

import argparse
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from task_demo import services

from forgeagent.cli.repair import verify_inputs
from forgeagent.runner.workspace import PROFILES, ROOT, baseline, digest

HOME = ROOT / ".forgeagent" / "showcase"
VOLUME = HOME / "artifacts"
BACKUPS = HOME / "backups"
COMPOSE = [
    "docker",
    "compose",
    "-p",
    "forgeagent-showcase",
    "--profile",
    "test",
    "-f",
    "compose.yaml",
    "-f",
    "deploy/recovery.yaml",
    "-f",
    "deploy/demo.yaml",
]


def compose(*args: str) -> None:
    subprocess.run([*COMPOSE, *args], check=True)


def freeze() -> dict[str, object]:
    demo = {}
    for module, spec in PROFILES.items():
        tree = baseline(False, module)
        demo[module] = dict(revision=spec["revision"], base=tree.hash)
    return dict(
        schema="0007",
        fixture=verify_inputs(),
        samples=demo,
        image=(ROOT / ".tools/fixture.id").read_text().strip(),
        lock=digest((ROOT / "uv.lock").read_bytes()),
        python=platform.python_version(),
        platform=platform.system(),
        cpu_count=os.cpu_count(),
        rerank=os.getenv("FORGEAGENT_RERANK", "0"),
        mode="replay",
        external_calls=0,
        usd_limit=0,
        seed=None,
        slots=2,
        storage="local",
        observability=os.getenv("FORGEAGENT_OBSERVE", "0"),
        source=digest(
            b"".join(
                p.relative_to(ROOT).as_posix().encode() + p.read_bytes()
                for p in sorted((ROOT / "src").rglob("*"))
                if p.suffix in {".py", ".html", ".js"}
            )
        ),
    )


def configure() -> None:
    os.chdir(ROOT)
    HOME.mkdir(parents=True, exist_ok=True)
    secret = HOME / "password"
    if not secret.exists():
        with secret.open("x") as f:
            f.write(secrets.token_hex(24))
        secret.chmod(0o600)
    os.environ.pop("FORGEAGENT_MODEL_KEY", None)
    if os.getenv("FORGEAGENT_S3_ENDPOINT"):
        raise RuntimeError("Persistent showcase backups require local storage")
    os.environ.update(
        FORGEAGENT_TEST_PASSWORD=secret.read_text().strip(),
        FORGEAGENT_JWT_SECRET=secrets.token_hex(32),
        FORGEAGENT_METRICS_TOKEN=secrets.token_hex(24),
        FORGEAGENT_DEMO_REGISTER="1",
        FORGEAGENT_VOLUME=str(VOLUME),
        FORGEAGENT_ORIGIN="http://localhost:58194",
        FORGEAGENT_APP_PORT="8000",
    )


def backup() -> Path:
    target = BACKUPS / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target.mkdir(parents=True)
    with (target / "db.dump").open("xb") as f:
        subprocess.run(
            [*COMPOSE, "exec", "-T", "db", "pg_dump", "-U", "forgeagent", "-Fc", "forgeagent_test"],
            stdout=f,
            check=True,
        )
    if VOLUME.exists():
        shutil.copytree(VOLUME, target / "artifacts")
    hashes = {
        p.relative_to(target).as_posix(): digest(p.read_bytes())
        for p in target.rglob("*")
        if p.is_file()
    }
    (target / "checksums.json").write_text(json.dumps(hashes, indent=2))
    print("Backup", target.name, flush=True)
    return target


def restore() -> None:
    snapshot = max(BACKUPS.glob("*/checksums.json")).parent
    checks = json.loads((snapshot / "checksums.json").read_text())
    actual = {
        p.relative_to(snapshot).as_posix(): digest(p.read_bytes())
        for p in snapshot.rglob("*")
        if p.is_file() and p.name != "checksums.json"
    }
    if not checks or checks != actual:
        raise RuntimeError("Backup checksum mismatch")
    compose("exec", "-T", "db", "createdb", "-U", "forgeagent", "showcase_restore")
    with (snapshot / "db.dump").open("rb") as f:
        subprocess.run(
            [
                *COMPOSE,
                "exec",
                "-T",
                "db",
                "pg_restore",
                "-U",
                "forgeagent",
                "--single-transaction",
                "-d",
                "showcase_restore",
            ],
            stdin=f,
            check=True,
        )
    if (snapshot / "artifacts").exists():
        shutil.copytree(snapshot / "artifacts", HOME / "restored-artifacts")
    print("Restored to separate database showcase_restore", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["serve", "backup", "restore-copy", "freeze"])
    args = parser.parse_args()
    if args.action == "freeze":
        print(json.dumps(freeze(), indent=2))
        return
    configure()
    if subprocess.check_output([*COMPOSE, "ps", "-q"]).strip():
        raise RuntimeError("Stop existing showcase before continuing")
    try:
        compose("up", "-d", "--wait", "db")
        if args.action == "restore-copy":
            restore()
            return
        backup()
        if args.action == "backup":
            return
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
        extra = ["observe"] if os.getenv("FORGEAGENT_OBSERVE") == "1" else []
        compose("up", "-d", "--wait", "redis", "broker", "proxy", *extra)
        with services(api=True) as children:
            for _ in range(90):
                try:
                    if (
                        httpx.get(
                            "http://localhost:58194/v1/health/ready", timeout=2, trust_env=False
                        ).status_code
                        == 200
                    ):
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("Readiness timed out")
            print("ForgeAgent http://localhost:58194  Ctrl+C to stop", flush=True)
            while all(p.poll() is None for p in children):
                time.sleep(1)
            raise RuntimeError("Service exited")
    finally:
        compose("stop")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
