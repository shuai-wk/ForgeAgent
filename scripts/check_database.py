"""Rehearse all migrations only in a fresh local Compose project. Never use an ambient DSN."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    project = "forgeagent-p0-" + secrets.token_hex(6)
    port = str(int(os.getenv("FORGEAGENT_TEST_PORT", "55432")))
    env = {
        **os.environ,
        "FORGEAGENT_TEST_PASSWORD": secrets.token_hex(24),
        "FORGEAGENT_TEST_PORT": port,
    }
    compose = [
        "docker",
        "compose",
        "-f",
        str(ROOT / "compose.yaml"),
        "-p",
        project,
        "--profile",
        "test",
    ]

    def run(*args: str) -> None:
        subprocess.run(args, cwd=ROOT, env=env, check=True)

    python = sys.executable
    try:
        run(*compose, "up", "-d", "--wait", "--wait-timeout", "90", "db", "redis")
        address = subprocess.check_output(
            [*compose, "port", "db", "5432"], cwd=ROOT, env=env, text=True
        ).strip()
        if address != f"127.0.0.1:{port}":
            raise RuntimeError("unexpected database binding")
        run(
            *compose,
            "exec",
            "-T",
            "db",
            "psql",
            "-U",
            "forgeagent",
            "-d",
            "forgeagent_test",
            "-Atc",
            "SELECT version(), (SELECT default_version FROM pg_available_extensions WHERE name='vector'), "
            "(SELECT count(*) FROM pg_tables WHERE schemaname='public')",
        )
        for action in (
            ("upgrade", "0005"),
            ("upgrade", "head"),
            ("current",),
            ("downgrade", "base"),
            ("upgrade", "head"),
            ("check",),
        ):
            print("alembic", *action, flush=True)
            run(python, "-m", "alembic", *action)
        if os.getenv("FORGEAGENT_CHECK_TASKS") == "1":
            run(*compose, "up", "-d", "--wait", "--wait-timeout", "120", "broker")
            run(*compose, "stop", "broker")
            run(python, "scripts/check_tasks.py", "offline")
            run(*compose, "up", "-d", "--wait", "--wait-timeout", "120", "broker")
            run(python, "scripts/check_tasks.py", "recover")
        if os.getenv("FORGEAGENT_CHECK_UI") == "1":
            run(python, "scripts/check_dashboard.py")
        if os.getenv("FORGEAGENT_CHECK_AGENT") == "1":
            run(python, "scripts/check_agent.py")
        run(python, "-m", "pytest", "-q", "--tb=short", "tests/integration")
        if os.getenv("FORGEAGENT_EVAL_INDEX") == "1":
            run(python, "scripts/evaluate_index.py")
    finally:
        run(*compose, "down", "--volumes")


if __name__ == "__main__":
    main()
