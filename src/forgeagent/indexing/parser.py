"""Source spans are one-based, inclusive and never contain fabricated lines."""

import ast
import re
from typing import Any

from forgeagent.runner.workspace import digest

PARSER = "ast-md-v2"
CHUNK_LIMIT = 2400


def split_text(text: str) -> list[tuple[int, str]]:
    """Split a single oversized line without breaking UTF-8 code points."""
    spans = []
    first = used = 0
    for offset, char in enumerate(text):
        size = len(char.encode())
        if used + size > CHUNK_LIMIT:
            spans.append((first, text[first:offset]))
            first, used = offset, 0
        used += size
    spans.append((first, text[first:]))
    return spans


def parse(path: str, source: str) -> list[dict[str, Any]]:
    lines = source.splitlines(keepends=True)
    chunks: list[dict[str, Any]] = []
    imports: list[str] = []
    syntax: dict[str, dict[str, Any]] = {}

    def emit(
        start: int,
        end: int,
        kind: str,
        symbol: str = "",
        signature: str = "",
        cuts: set[int] | None = None,
    ) -> None:
        while start <= end:
            stop = start
            size = len(lines[start - 1].encode())
            while stop < end and size + len(lines[stop].encode()) <= CHUNK_LIMIT:
                size += len(lines[stop].encode())
                stop += 1
            if cuts and stop < end:
                stop = max((x for x in cuts if start <= x <= stop), default=stop)
            text = "".join(lines[start - 1 : stop])
            for column, part in split_text(text) if text.strip() else []:
                chunks.append(
                    dict(
                        first_line=start,
                        first_column=column,
                        last_line=stop,
                        kind=kind,
                        symbol=symbol,
                        signature=signature,
                        imports=imports,
                        syntax=syntax.get(symbol, {}),
                        text=part,
                        checksum=digest(part.encode()),
                    )
                )
            start = stop + 1

    if path.endswith(".md"):
        first, title = 1, ""
        for i, line in enumerate(lines, 1):
            if re.match(r"^#{1,6} ", line):
                emit(first, i - 1, "markdown", title)
                first, title = i, line.strip("# \r\n")
        emit(first, len(lines), "markdown", title)
        return chunks
    try:
        root = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        emit(1, len(lines), "fallback")
        return chunks
    imports.extend(ast.unparse(n) for n in root.body if isinstance(n, (ast.Import, ast.ImportFrom)))
    syntax[""] = {"docstring": (ast.get_docstring(root) or "")[:512]}

    def visit(
        body: list[ast.stmt], first: int, end: int, parent: str, kind: str, signature: str
    ) -> None:
        cuts = {n.end_lineno for n in body if n.end_lineno is not None}
        for node in body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            start = min([node.lineno] + [n.lineno for n in node.decorator_list])
            emit(first, start - 1, kind, parent, signature, cuts)
            name = f"{parent}.{node.name}" if parent else node.name
            syntax[name] = {
                "docstring": (ast.get_docstring(node) or "")[:512],
                "decorators": [ast.unparse(n)[:256] for n in node.decorator_list],
            }
            last = node.end_lineno or node.lineno
            sig = "".join(
                lines[node.lineno - 1 : max(node.lineno, node.body[0].lineno - 1)]
            ).strip()[:512]
            visit(
                node.body,
                start,
                last,
                name,
                "class" if isinstance(node, ast.ClassDef) else "function",
                sig,
            )
            first = last + 1
        emit(first, end, kind, parent, signature, cuts)

    visit(root.body, 1, len(lines), "", "module", "")
    return chunks
