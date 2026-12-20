"""Harmless read-only mount and resource probe inside the pinned Linux image."""

import json
import os
import platform
import shutil
import sys
from pathlib import Path

if __name__ == "__main__":
    assert sys.version_info[:2] == (3, 12)
    assert sys.platform == "linux" and os.getuid() != 0
    assert not Path("/var/run/docker.sock").exists()
    assert not os.access(__file__, os.W_OK)
    assert os.access("/tmp", os.W_OK)
    assert {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
    limits = {}
    for name in ("cpu.max", "memory.max", "pids.max"):
        file = Path("/sys/fs/cgroup") / name
        limits[name] = file.read_text().strip() if file.exists() else "unavailable"
    print(
        json.dumps(
            dict(
                python=platform.python_version(),
                kernel=platform.release(),
                uid=os.getuid(),
                mount=__file__,
                readonly=True,
                tmp_bytes=shutil.disk_usage("/tmp").total,
                free_bytes=shutil.disk_usage("/").free,
                limits=limits,
            )
        )
    )
