"""Backwards-compatible smoke command. Share the actual Runner and its assertions."""

import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-v",
            "tests/isolation/test_boundary.py::test_isolation",
            "tests/isolation/test_runner.py::test_reference_and_clean_verification",
            "tests/isolation/test_runner.py::test_normal_never_admits_a_candidate",
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )
