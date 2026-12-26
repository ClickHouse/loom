"""Closure comes from links: no statement reads the ledger's `linked_issues` column, which
the sync still writes for a build that reads it during a rolling upgrade."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _statements(path: Path) -> list[str]:
    """Every string literal of `path` that reads as a SELECT, an f-string's parts joined."""
    out = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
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


def test_no_statement_reads_the_linked_issues_column() -> None:
    readers = [
        str(path.relative_to(ROOT))
        for path in sorted((ROOT / "server").rglob("*.py"))
        if any("linked_issues" in s for s in _statements(path))
    ]
    assert readers == []
