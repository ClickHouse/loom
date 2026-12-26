"""Closure comes from links: no statement reads the ledger's `linked_issues` column, and no
row builder takes its numbers, so a row `pr_history_row` builds holds the column's default
`[]`. A copied row (`_mirror_row`, the assignees backfill) keeps its stored value."""

from __future__ import annotations

import ast
import functools
import inspect
from pathlib import Path
from typing import NamedTuple

from server.code.store.index.rows import pr_history_row

ROOT = Path(__file__).resolve().parents[2]
# The calls that build a ledger row; one that passes the column writes it.
_BUILDERS = frozenset({"build_row", "pr_history_row"})


def _statements(tree: ast.Module) -> list[str]:
    """Every string literal of `tree` that reads as a SELECT, an f-string's parts joined."""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                v.value
                for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        if "SELECT" in text.upper():
            out.append(text)
    return out


def _writes_column(node: ast.AST) -> bool:
    """Whether `node` calls a row builder with `linked_issues=`."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    return name in _BUILDERS and any(k.arg == "linked_issues" for k in node.keywords)


class _Uses(NamedTuple):
    readers: tuple[str, ...]  # the files under `server/` with a statement that reads the column
    writers: tuple[str, ...]  # the calls there that write it, as `file:line`


@functools.cache
def _uses() -> _Uses:
    """The column's readers and writers under `server/`, from one parse of each file."""
    readers: list[str] = []
    writers: list[str] = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        name = str(path.relative_to(ROOT))
        tree = ast.parse(path.read_text(), name)
        if any("linked_issues" in s for s in _statements(tree)):
            readers.append(name)
        writers += [f"{name}:{n.lineno}" for n in ast.walk(tree) if _writes_column(n)]
    return _Uses(tuple(readers), tuple(writers))


def test_no_statement_reads_the_linked_issues_column() -> None:
    assert _uses().readers == ()


def test_no_row_builder_writes_the_linked_issues_column() -> None:
    assert {"linked", "linked_issues"}.isdisjoint(inspect.signature(pr_history_row).parameters)
    assert _uses().writers == ()
