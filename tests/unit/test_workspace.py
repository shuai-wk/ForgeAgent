import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from forgeagent.runner.workspace import CASE, LIMIT, SPEC, RunError, Tree, apply_patch, baseline

PATCH = (CASE / SPEC["reference"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "malicious",
    [
        "",
        PATCH * 2,
        PATCH + "unexpected\n",
        PATCH + "x" * LIMIT,
        PATCH.replace("order", "wrong", 1),
        PATCH.replace("inventory.py", "../inventory.py"),
        PATCH.replace("b/inventory.py", "b/test_inventory.py"),
        PATCH.replace("a/inventory.py", "a/pytest.ini"),
        PATCH.replace("inventory.py", "/tmp/inventory.py"),
        PATCH.replace("inventory.py", "C:\\outside.py"),
        PATCH.replace("inventory.py", "other/inventory.py"),
        PATCH.replace("inventory.py", "inventory.py:extra"),
        PATCH.replace("+11,7", "+11,6"),
        PATCH.replace("+11,7", "+10,7"),
        PATCH.replace("-11,5", "-11,0"),
        PATCH.replace("return available", "return \0"),
        "old mode 100644\nnew mode 100755\n" + PATCH,
        PATCH.replace("--- a/", "GIT binary patch\n--- a/"),
        PATCH.replace("+++ b/inventory.py", "+++ /dev/null"),
        "--- a/inventory.py\n+++ b/inventory.py\n@@ -1 +1 @@\n unchanged\n",
    ],
)
def test_strict_diff(malicious):
    tree = baseline()
    with pytest.raises(RunError, match="PATCH_POLICY_DENIED"):
        apply_patch(tree, malicious, tree.hash)


def test_tree_and_reconstruction(tmp_path):
    base = baseline()
    fixed = apply_patch(base, PATCH, base.hash)
    assert fixed == baseline(normal=True) and fixed.hash != base.hash
    with pytest.raises(RunError, match="TREE_CONFLICT"):
        apply_patch(base, PATCH, fixed.hash)
    fixed.materialize(tmp_path)
    (tmp_path / "untracked").touch()
    with pytest.raises(RunError, match="UNSAFE_TREE"):
        Tree.load(tmp_path)


def test_reject_hardlink(tmp_path):
    baseline().materialize(tmp_path)
    os.link(tmp_path / "inventory.py", tmp_path.parent / (tmp_path.name + ".link"))
    with pytest.raises(RunError, match="UNSAFE_TREE"):
        Tree.load(tmp_path)


def test_symlink_rejected(monkeypatch, tmp_path):
    # Exercise lstat-based rejection even on Windows without CreateSymbolicLink rights.
    import stat
    from pathlib import Path
    from types import SimpleNamespace

    from forgeagent.runner.workspace import regular

    monkeypatch.setattr(Path, "lstat", lambda _: SimpleNamespace(st_mode=stat.S_IFLNK))
    with pytest.raises(RunError, match="UNSAFE_TREE"):
        regular(tmp_path / "inventory.py")


def test_parallel_same_filename(tmp_path):
    base = baseline()

    def build(index):
        folder = tmp_path / str(index)
        folder.mkdir()
        tree = apply_patch(
            base, PATCH.replace("if order.cancelled:", f"if order.cancelled:  # {index}"), base.hash
        )
        tree.materialize(folder)
        return Tree.load(folder)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = pool.map(build, [1, 2])
    assert one.hash != two.hash and one.tests == two.tests == base.tests
    assert baseline() == base
