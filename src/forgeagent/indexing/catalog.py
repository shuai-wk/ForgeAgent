"""Closed catalog. Values supplied by clients never become filesystem paths."""

import json
import re
from dataclasses import dataclass
from hashlib import sha1

from forgeagent.runner.workspace import ROOT, SPEC, baseline, check_dir, digest, regular

V1 = "e47d4625dbc327610769b1d8a8677894d1efe1aa"
V2 = "be08552ad396f8d404adfaea121fa4ddbcb4d7e2"
CATALOG = {
    "inventory": {
        SPEC["revision"]: "25a0dd80dff532c3f005aeb188744323fade8d37ae2bfd878522f473c17dd285"
    },
    "shipping": {
        V1: "1476e65bec7bcba1feae7458b9517bb49fe07f69142f972717274e117ca0ace6",
        V2: "ca150f75c2f596d6647944820df0481426330bd038f86dcbcd1c25e6a6e10c56",
    },
}


@dataclass(frozen=True)
class Snapshot:
    files: dict[str, str]
    excluded: dict[str, str]
    checksum: str


def shipping(version: str) -> dict[str, bytes]:
    root = ROOT / "fixtures" / "shipping"
    folder = root / version
    check_dir(root)
    check_dir(folder)
    # Read only the registered flat manifest. No recursive walking or execution.
    names = (
        ("rules.py", "rates.py", "legacy.py", "README.md")
        if version == "v1"
        else ("parcels.py", "rates.py", "labels.py", "README.md")
    )
    return {name: regular(folder / name).replace(b"\r\n", b"\n") for name in names}


def commit(files: dict[str, bytes], version: str) -> str:
    def obj(kind: bytes, data: bytes) -> bytes:
        return sha1(
            kind + b" " + str(len(data)).encode() + b"\0" + data, usedforsecurity=False
        ).digest()

    tree = obj(
        b"tree",
        b"".join(
            b"100644 " + k.encode() + b"\0" + obj(b"blob", b) for k, b in sorted(files.items())
        ),
    ).hex()
    ident = "ForgeAgent <fixtures@example.invalid> 946684800 +0000"
    parent = f"parent {V1}\n" if version == "v2" else ""
    return obj(
        b"commit",
        f"tree {tree}\n{parent}author {ident}\ncommitter {ident}\n\nshipping {version}\n".encode(),
    ).hex()


def filter_files(raw: dict[str, bytes]) -> Snapshot:
    files = {}
    excluded = {}
    for name, data in sorted(raw.items()):
        if not (re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*\.py", name) or name == "README.md"):
            excluded[name] = "path_or_type"
        elif re.search(
            "private|secret|credential|reference|hidden|acceptance|conftest|password", name, re.I
        ):
            excluded[name] = "restricted"
        elif b"\0" in data or len(data) > 204800:
            excluded[name] = "binary_or_large"
        else:
            try:
                source = data.decode("utf8")
            except UnicodeError:
                excluded[name] = "encoding"
                continue
            if re.search(
                r"(?i)BEGIN .*PRIVATE KEY|(?:api[_-]?key|password|access_token)\s*=", source
            ):
                excluded[name] = "credential"
                continue
            files[name] = source
    hashes = {k: digest(v.encode()) for k, v in files.items()}
    return Snapshot(files, excluded, digest(json.dumps(hashes, sort_keys=True).encode()))


def load(catalog: str, revision: str) -> Snapshot:
    expected = CATALOG.get(catalog, {}).get(revision)
    if not expected:
        raise ValueError("UNREGISTERED")
    check_dir(ROOT / "fixtures")
    if catalog == "inventory":
        raw = baseline().files
    else:
        version = "v1" if revision == V1 else "v2"
        raw = shipping(version)
        if commit(raw, version) != revision:
            raise ValueError("REVISION_MISMATCH")
    snapshot = filter_files(raw)
    if snapshot.checksum != expected:
        raise ValueError("SNAPSHOT_MISMATCH")
    return snapshot
