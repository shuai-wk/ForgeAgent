"""Local foreground supervisor. Start after migration, stop with Ctrl+C."""

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def services(*, api: bool) -> Iterator[list[subprocess.Popen[bytes]]]:
    commands = [
        ["forgeagent.tasks.relay", "relay"],
        ["forgeagent.tasks.relay", "scan"],
        *[
            [
                "celery",
                "-A",
                "forgeagent.tasks.broker:app",
                "worker",
                "-P",
                "solo",
                "-c",
                "1",
                "-Q",
                "fa." + queue,
                "-n",
                f"{queue}{n}@%h",
                "--without-mingle",
                "--without-gossip",
                "-l",
                "WARNING",
            ]
            for queue, n in (
                ("repair", 1),
                ("repair", 2),
                ("index", 1),
                ("embed", 1),
                ("embed", 2),
                ("chat", 1),
                ("chat", 2),
            )
        ],
        [
            "uvicorn",
            "forgeagent.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "--no-access-log",
        ],
    ]
    children: list[subprocess.Popen[bytes]] = []
    try:
        for command in commands:
            if not api and command[0] == "uvicorn":
                continue
            env = os.environ.copy()
            env.pop("FORGEAGENT_MODEL_KEY", None)
            if command[0] != "uvicorn":
                env.pop("FORGEAGENT_JWT_SECRET", None)
            children.append(subprocess.Popen([sys.executable, "-m", *command], env=env))
        yield children
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    try:
        with services(api=True) as processes:
            while all(process.poll() is None for process in processes):
                time.sleep(0.5)
            raise SystemExit("A local service stopped")
    except KeyboardInterrupt:
        pass
