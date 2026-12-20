"""D1/D2 trusted fixture verification only. Never runs repository code on the host."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
CASE = ROOT / "fixtures/inventory"
SPEC = json.loads((CASE / "manifest.json").read_text(encoding="utf-8"))


IMAGE = (ROOT / ".tools/fixture.id").read_text().strip()
if not re.fullmatch(r"sha256:[0-9a-f]{64}", IMAGE):
    raise ValueError("Invalid fixture image ID")


def git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "ForgeAgent"
        env[f"GIT_{role}_EMAIL"] = "fixtures@example.invalid"
        env[f"GIT_{role}_DATE"] = "2000-01-01T00:00:00Z"
    return subprocess.check_output(
        ["git", "-c", "core.autocrlf=false", "-c", "core.filemode=false", *args],
        cwd=repo,
        text=True,
        env=env,
    ).strip()


def commits(repo: Path) -> tuple[str, str]:
    git(repo, "init", "-q", "--object-format=sha1")
    git(repo, "add", "--chmod=-x", "inventory.py", "test_inventory.py")
    base = git(repo, "commit-tree", git(repo, "write-tree"), "-m", "inventory baseline")
    git(repo, "apply", "--cached", str(CASE / SPEC["reference"]))
    normal = git(repo, "commit-tree", git(repo, "write-tree"), "-p", base, "-m", "normal control")
    return base, normal


def isolated(mounts: dict[str, Path], *args: str) -> subprocess.CompletedProcess[str]:
    command = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--user=65534:65534",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--cpus=1",
        "--memory=512m",
        "--memory-swap=512m",
        "--pids-limit=128",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=128m",
        "--workdir=/work",
        "--label=forgeagent.check=phase0",
    ]
    for dest, source in mounts.items():
        command.extend(["--mount", f"type=bind,src={source},dst=/work/{dest},readonly"])
    return subprocess.run(
        [*command, IMAGE, "python", "-B", *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def check(repo: Path, label: str, hidden: bool = False) -> None:
    mounts = {"inventory.py": repo / "inventory.py"}
    if hidden:
        mounts["test_acceptance.py"] = CASE / SPEC["acceptance"]
    else:
        mounts["test_inventory.py"] = repo / "test_inventory.py"
    module = "test_acceptance" if hidden else "test_inventory"
    run = isolated(
        mounts, "-m", "pytest", "-vv", "-p", "no:cacheprovider", "--color=no", f"{module}.py"
    )
    baseline = label == "baseline"
    count = SPEC["acceptance_count"] if hidden else len(SPEC["known_pass"]) + 1
    log = run.stdout + run.stderr
    results = dict(
        re.findall(r"^(test_\S+)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", log, re.M)
    )
    ok = run.returncode == int(baseline) and len(results) == count
    if hidden:
        ok &= all(status == "PASSED" for status in results.values())
    else:
        expected = dict.fromkeys(SPEC["known_pass"], "PASSED")
        expected[SPEC["target"]] = "FAILED" if baseline else "PASSED"
        ok &= results == expected
        if baseline:
            ok &= SPEC["expected_failure"] in log
    if not ok:
        raise RuntimeError(f"{label} mismatch: " + ("hidden suite failed" if hidden else log))
    print(f"{label}: {count} tests, exit={run.returncode}, expected failures={int(baseline)}")


def main() -> None:
    print(f"image={IMAGE}")
    probe = isolated({"probe.py": ROOT / "scripts/probe.py"}, "probe.py")
    if probe.returncode:
        raise RuntimeError(probe.stderr)
    print(probe.stdout.strip())
    with TemporaryDirectory(dir=ROOT) as temp:
        repo = Path(temp) / "repo"
        shutil.copytree(CASE / "repo", repo)
        base, normal = commits(repo)
        if (base, normal) != (SPEC["revision"], SPEC["normal_revision"]):
            raise RuntimeError(f"fixture version mismatch: {base} {normal}")
        print(f"baseline={base} normal={normal}")
        check(repo, "baseline")
        git(repo, "apply", str(CASE / SPEC["reference"]))
        git(repo, "diff", "--exit-code", normal, "--", "inventory.py", "test_inventory.py")
        check(repo, "reference")
        check(repo, "acceptance", hidden=True)
        git(repo, "checkout", "-q", "--detach", normal)
        check(repo, "normal")


if __name__ == "__main__":
    main()
