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

    showcase = os.getenv("FORGEAGENT_CHECK_SHOWCASE") == "1"
    for name in list(env):
        if name.startswith("FORGEAGENT_S3_"):
            env.pop(name)
    if showcase:
        compose[4:4] = ["-f", str(ROOT / "deploy/demo.yaml")]
        env.update(
            FORGEAGENT_S3_ENDPOINT="http://127.0.0.1:15800",
            FORGEAGENT_S3_BUCKET=project,
            FORGEAGENT_S3_KEY="offline",
            FORGEAGENT_S3_SECRET=secrets.token_hex(16),
            FORGEAGENT_APP_PORT="58193",
            FORGEAGENT_RERANK="1",
        )
    recovery = os.getenv("FORGEAGENT_CHECK_RECOVERY") == "1"
    restart = os.getenv("FORGEAGENT_CHECK_RESTART") == "1"
    if restart and (recovery or os.getenv("FORGEAGENT_CHECK_TASKS") == "1"):
        raise ValueError("restart requires a dedicated test stack")
    if recovery and os.getenv("FORGEAGENT_CHECK_TASKS") == "1":
        raise ValueError("run recovery and broker drills in separate disposable stacks")
    if recovery or restart:
        compose[4:4] = ["-f", str(ROOT / "deploy/recovery.yaml")]

    def run(*args: str) -> None:
        subprocess.run(args, cwd=ROOT, env=env, check=True)

    python = sys.executable
    with TemporaryDirectory(prefix=project) as volume:
        env["FORGEAGENT_VOLUME"] = str(Path(volume) / "published")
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
                ("upgrade", "0006"),
                ("upgrade", "head"),
                ("current",),
                ("downgrade", "base"),
                ("upgrade", "head"),
                ("check",),
            ):
                print("alembic", *action, flush=True)
                run(python, "-m", "alembic", *action)
            if restart:
                run(*compose, "up", "-d", "--wait", "broker")
                run(python, "scripts/check_tasks.py", "interrupt")
                run(*compose, "stop")
                run(*compose, "up", "-d", "--wait", "db", "redis", "broker")
                run(python, "scripts/check_tasks.py", "resume")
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
            if showcase:
                run(*compose, "up", "-d", "--wait", "broker", "proxy", "s3test")
                run(python, "scripts/check_objects.py")
                if os.getenv("FORGEAGENT_CHECK_OTLP") == "1":
                    from check_otlp import receiver

                    env["FORGEAGENT_OBSERVE"] = "1"
                    with receiver() as port:
                        env["FORGEAGENT_OTLP_PORT"] = str(port)
                        run(python, "scripts/check_dashboard.py")
                    env.pop("FORGEAGENT_OBSERVE")
                else:
                    run(python, "scripts/check_dashboard.py")
                env.pop("FORGEAGENT_S3_ENDPOINT")
                env.pop("FORGEAGENT_RERANK")
            if os.getenv("FORGEAGENT_CHECK_UI") == "1":
                run(python, "scripts/check_dashboard.py")
            if os.getenv("FORGEAGENT_CHECK_AGENT") == "1":
                run(python, "scripts/check_agent.py")
                dbcmd = (*compose, "exec", "-T", "db")
                import showcase as deployment

                deployment.HOME = Path(volume) / "ops"
                deployment.VOLUME = Path(volume) / "published"
                deployment.BACKUPS = deployment.HOME / "backups"
                deployment.COMPOSE = compose
                os.environ.update(
                    {k: env[k] for k in ("FORGEAGENT_TEST_PASSWORD", "FORGEAGENT_TEST_PORT")}
                )
                deployment.backup()
                deployment.restore()
                stored = deployment.VOLUME
                restored = deployment.HOME / "restored-artifacts"
                bundles = [p for p in stored.rglob("*") if p.is_file()]
                assert bundles and all(
                    p.read_bytes() == (restored / p.relative_to(stored)).read_bytes()
                    for p in bundles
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
                assert original and original == manifest("showcase_restore")
                print("Backup restored: task manifests match", flush=True)
            run(python, "-m", "pytest", "-q", "--tb=short", "tests/integration")
            if os.getenv("FORGEAGENT_EVAL_INDEX") == "1":
                run(python, "scripts/evaluate_index.py")
        finally:
            run(*compose, "down", "--volumes")


if __name__ == "__main__":
    main()
