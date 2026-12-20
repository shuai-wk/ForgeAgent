"""Inventory v1 only. Never interpret diff paths as host paths."""

import json
import re
import stat
from dataclasses import dataclass, replace
from hashlib import sha1, sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CASE = ROOT / "fixtures/inventory"
SPEC = json.loads((CASE / "manifest.json").read_text(encoding="utf-8"))
SOURCE = "inventory.py"
TEST = "test_inventory.py"
LIMIT = 100 * 1024


class RunError(Exception):
    """Stable codes only. Do not include paths, source, or hidden failures."""


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def regular(file: Path) -> bytes:
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 2 * LIMIT:
        raise RunError("UNSAFE_TREE")
    return file.read_bytes()


def check_dir(folder: Path) -> None:
    if not stat.S_ISDIR(folder.lstat().st_mode) or folder.is_junction():
        raise RunError("UNSAFE_TREE")


@dataclass(frozen=True)
class Tree:
    source: bytes
    tests: bytes

    @property
    def files(self) -> dict[str, bytes]:
        return {SOURCE: self.source, TEST: self.tests}

    @property
    def hash(self) -> str:
        return digest(
            json.dumps({k: digest(v) for k, v in self.files.items()}, sort_keys=True).encode()
        )

    def commit(self, parent: str | None = None) -> str:
        """Reproduce the two small Git objects from the fixed D2 fixture recipe."""

        def obj(kind: bytes, body: bytes) -> bytes:
            return sha1(
                kind + b" " + str(len(body)).encode() + b"\0" + body, usedforsecurity=False
            ).digest()

        entries = b"".join(
            b"100644 " + name.encode() + b"\0" + obj(b"blob", data)
            for name, data in sorted(self.files.items())
        )
        header = "tree " + obj(b"tree", entries).hex() + "\n"
        if parent:
            header += f"parent {parent}\n"
        ident = "ForgeAgent <fixtures@example.invalid> 946684800 +0000"
        message = "normal control" if parent else "inventory baseline"
        return obj(
            b"commit", f"{header}author {ident}\ncommitter {ident}\n\n{message}\n".encode()
        ).hex()

    @classmethod
    def load(cls, folder: Path) -> "Tree":
        check_dir(folder)
        if {p.name for p in folder.iterdir()} != {SOURCE, TEST}:
            raise RunError("UNSAFE_TREE")
        return cls(regular(folder / SOURCE), regular(folder / TEST))

    def materialize(self, folder: Path) -> None:
        check_dir(folder)
        for name, content in self.files.items():
            with (folder / name).open("xb") as f:
                f.write(content)
        if Tree.load(folder) != self:
            raise RunError("TREE_MISMATCH")


def baseline(normal: bool = False) -> Tree:
    check_dir(CASE)
    base = Tree.load(CASE / "repo")
    if base.commit() != SPEC["revision"] or SPEC["allowed_files"] != [SOURCE]:
        raise RunError("REVISION_MISMATCH")
    if normal:
        base = apply_patch(base, regular(CASE / SPEC["reference"]).decode(), base.hash)
        if base.commit(SPEC["revision"]) != SPEC["normal_revision"]:
            raise RunError("REVISION_MISMATCH")
    return base


HUNK = re.compile(r"@@ -(\d{1,6})(?:,(\d{1,6}))? \+(\d{1,6})(?:,(\d{1,6}))? @@(?: .*)?\n")


def apply_patch(base: Tree, patch: str, expected: str) -> Tree:
    """Apply exact-context UTF-8 unified hunks, no fuzzy offsets, modes or renames."""
    if expected != base.hash:
        raise RunError("TREE_CONFLICT")
    denied = RunError("PATCH_POLICY_DENIED")
    if not patch or len(patch.encode()) > LIMIT or "\0" in patch or "\r" in patch:
        raise denied
    lines = patch.removesuffix("\n").split("\n")
    if lines[0] == f"diff --git a/{SOURCE} b/{SOURCE}":
        lines.pop(0)
        if lines and re.fullmatch(r"index [a-f0-9]{7,40}\.\.[a-f0-9]{7,40}(?: 100644)?", lines[0]):
            lines.pop(0)
    if lines[:2] != [f"--- a/{SOURCE}", f"+++ b/{SOURCE}"]:
        raise denied
    old = base.source.decode().splitlines(keepends=True)
    new: list[str] = []
    cursor = 0
    i = 2
    while i < len(lines):
        header = HUNK.fullmatch(lines[i] + "\n")
        if not header:
            raise denied
        start, nold, dest, nnew = (int(x) for x in header.groups("1"))
        offset = start - int(nold > 0)
        if not cursor <= offset <= len(old):
            raise denied
        new.extend(old[cursor:offset])
        if dest - int(nnew > 0) != len(new):
            raise denied
        cursor = offset
        i += 1
        before = len(new)
        while i < len(lines) and not lines[i].startswith("@@ "):
            line = lines[i]
            if not line or line[0] not in " +-":
                raise denied
            content = line[1:] + "\n"
            if line[0] != "+":
                if cursor >= len(old) or old[cursor] != content:
                    raise denied
                cursor += 1
            if line[0] != "-":
                new.append(content)
            i += 1
        if cursor - offset != nold or len(new) - before != nnew:
            raise denied
    source = "".join(new + old[cursor:]).encode()
    if not source.strip() or source == base.source or len(source) > 2 * LIMIT:
        raise denied
    return replace(base, source=source)
