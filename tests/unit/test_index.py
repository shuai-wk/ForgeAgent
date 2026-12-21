import asyncio

import pytest

from forgeagent.indexing.catalog import CATALOG, filter_files, load
from forgeagent.indexing.parser import CHUNK_LIMIT, parse
from forgeagent.llm.embedding import embed, encode, tokens


def test_catalog_and_line_fidelity():
    for catalog, registered in CATALOG.items():
        for rev in registered:
            for path, source in load(catalog, rev).files.items():
                lines = source.splitlines(keepends=True)
                covered = set()
                for row in parse(path, source):
                    first, last = row["first_line"] - 1, row["last_line"]
                    assert row["text"] == "".join(lines[first:last])
                    assert covered.isdisjoint(range(first, last))
                    covered.update(range(first, last))
                assert all(i in covered or not line.strip() for i, line in enumerate(lines))
    with pytest.raises(ValueError):
        load("../inventory", "HEAD")
    raw = {
        path: b"no"
        for path in [
            "../x.py",
            "C:/x.py",
            "private/test_acceptance.py",
            ".env",
            "hidden.py",
            "reference.patch",
            "test_acceptance.py",
            "dist/build.py",
            "secret.py",
            "other.md",
            "node_modules/file.py",
        ]
    }
    raw.update({"binary.py": b"a\0", "key.py": b"password = 'secret'", "x.py": b"\xff"})
    assert not filter_files(raw).files


def test_long_function_and_syntax_error():
    source = "class C:\n    @staticmethod\n    def run():\n" + "        x=1\n" * 500
    parts = parse("test.py", source)
    assert len(parts) > 3
    assert all(p["symbol"] == "C.run" and p["signature"] == "def run():" for p in parts[1:])
    assert parts[1]["first_line"] == 2 and parts[-1]["last_line"] == 503
    assert parts[1]["syntax"]["decorators"] == ["staticmethod"]
    long_line = "s = '" + ("界" * 2500) + "'"
    split = parse("long.py", long_line)
    assert "".join(x["text"] for x in split) == long_line
    assert all(len(x["text"].encode()) <= CHUNK_LIMIT for x in split)
    assert split[1]["first_column"] == len(split[0]["text"])
    assert all(len(p["text"].encode()) <= CHUNK_LIMIT for p in parts)
    assert parse("bad.py", "def a(:\n")[0]["kind"] == "fallback"
    assert len(parse("README.md", "# Title\nhi\n## Subheading\ntext")) == 2
    assert set(tokens("getFile snake_case")) == {
        "getfile",
        "get",
        "file",
        "snake_case",
        "snake",
        "case",
    }


async def test_embedding_contract():
    async def malformed(texts):
        return [[1.0]]

    async def slow(texts):
        await asyncio.sleep(0.05)
        return [encode("q")]

    assert await embed([], malformed) == []
    with pytest.raises(ValueError):
        await embed(["q"], malformed)
    with pytest.raises(TimeoutError):
        await embed(["q"], slow, limit=0.001)
    assert await embed(["q"]) == [encode("q")]
