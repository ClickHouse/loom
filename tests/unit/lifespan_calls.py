"""The calls `server.main.lifespan` makes, read from its syntax tree, so a comment or a
renamed variable changes nothing for a test that pins their order."""

from __future__ import annotations

import ast
from pathlib import Path

_MAIN = Path(__file__).resolve().parents[2] / "server" / "main.py"


def lifespan() -> ast.AsyncFunctionDef:
    """The lifespan's syntax tree."""
    tree = ast.parse(_MAIN.read_text())
    return next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"
    )


def lifespan_calls() -> list[str]:
    """The callee of each call in the lifespan, in source order."""
    nodes = sorted(
        ast.walk(lifespan()), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0))
    )
    return [ast.unparse(n.func) for n in nodes if isinstance(n, ast.Call)]
