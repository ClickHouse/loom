"""The string literals of a Python module, read as the SQL they would send.

Every string constant and f-string of the module's code, docstrings left out, each with
the innermost function that holds it. An f-string reads as one text with each
replacement field written `{expression}`, so `f"UPDATE {table} SET"` keeps its shape.
A comment is not a string node, so it is never read.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

_SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class Literal:
    function: str  # the innermost enclosing function; "" outside any
    line: int
    text: str
    # Where each replacement field of an f-string starts in `text`; any other `{` is text.
    field_starts: frozenset[int] = frozenset()
    # The innermost enclosing function's node; None outside any. Equality leaves it out.
    scope: ast.FunctionDef | ast.AsyncFunctionDef | None = field(default=None, compare=False)


def _docstrings(tree: ast.Module) -> set[int]:
    """The ids of the docstring nodes of the module, its classes and its functions."""
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, _SCOPES)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }


def joined(node: ast.JoinedStr) -> tuple[str, frozenset[int]]:
    """An f-string as its SQL reads, each replacement field as `{expression}`, and where
    each of those fields starts in that text."""
    text, starts = "", set()
    for part in node.values:
        if isinstance(part, ast.FormattedValue):
            starts.add(len(text))
            text += "{" + ast.unparse(part.value) + "}"
        else:
            text += str(getattr(part, "value", ""))
    return text, frozenset(starts)


def literals(tree: ast.Module) -> list[Literal]:
    """Every string of the module's code in source order, docstrings left out."""
    skipped = _docstrings(tree)
    found: list[Literal] = []

    def visit(node: ast.AST, scope: ast.FunctionDef | ast.AsyncFunctionDef | None) -> None:
        if id(node) in skipped:
            return
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            scope = node
        function = scope.name if scope else ""
        if isinstance(node, ast.JoinedStr):
            found.append(Literal(function, node.lineno, *joined(node), scope=scope))
            return  # its parts are read joined, never again on their own
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append(Literal(function, node.lineno, node.value, scope=scope))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, None)
    return found
