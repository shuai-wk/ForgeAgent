"""Rehearse all migrations only in a fresh local Compose project. Never use an ambient DSN."""

import os
import secrets
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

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

    recovery = os.getenv("FORGEAGENT_CHECK_RECOVERY") == "1"
    if recovery and os.getenv("FORGEAGENT_CHECK_TASKS") == "1":
        raise ValueError("run recovery and broker drills in separate disposable stacks")
    if recovery:
        compose[4:4] = ["-f", str(ROOT / "deploy/recovery.yaml")]

    def run(*args: str) -> None:
        subprocess.run(args, cwd=ROOT, env=env, check=True)

    python = sys.executable
    with TemporaryDirectory(prefix=project) as volume:
        env["FORGEAGENT_VOLUME"] = volume
        if recovery:
            (ROOT / ".forgeagent").mkdir(exist_ok=True)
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
            if recovery:
                run(*compose, "up", "-d", "--wait", "broker")
                run(python, "scripts/check_recovery.py")
                run(*compose, "stop")
                run(*compose, "up", "-d", "--wait", "db", "redis", "broker")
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
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    "SELECT 1 / ((count(*) = 15)::int) FROM tasks WHERE state='SUCCEEDED'",
                )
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
                dbcmd = (*compose, "exec", "-T", "db")
                run(
                    *dbcmd,
                    "pg_dump",
                    "-U",
                    "forgeagent",
                    "-Fc",
                    "-f",
                    "/tmp/backup.dump",
                    "forgeagent_test",
                )
                run(*dbcmd, "createdb", "-U", "forgeagent", "restore_test")
                run(
                    *dbcmd,
                    "pg_restore",
                    "-U",
                    "forgeagent",
                    "-e",
                    "-d",
                    "restore_test",
                    "/tmp/backup.dump",
                )

                def manifest(database: str) -> bytes:
                    return subprocess.check_output(
                        [
                            *dbcmd,
                            "psql",
                            "-U",
                            "forgeagent",
                            "-d",
                            database,
                            "-Atc",
                            "SELECT id, state, seq, patch_hash, md5(patch), md5(report::text), workflow->>'object' FROM tasks ORDER BY id",
                        ],
                        cwd=ROOT,
                        env=env,
                    )

                original = manifest("forgeagent_test")
                assert original and original == manifest("restore_test")
                print("Backup restored: task manifests match", flush=True)
            run(python, "-m", "pytest", "-q", "--tb=short", "tests/integration")
            if os.getenv("FORGEAGENT_EVAL_INDEX") == "1":
                run(python, "scripts/evaluate_index.py")
        finally:
            run(*compose, "down", "--volumes")


if __name__ == "__main__":
    main()
