"""The ledger's `linked_issues` column is written for a build that reads it and never read
by this one: the issues a change closes are its `fixes` links (`server.code.app.closing`).

A defect this fails on: a ledger statement that selects or filters on the column, whose
answer would be the regex an older build parsed rather than the links, or a closing
keyword regex left in the code plane beside the shipped rule."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / "server/code/store/index/pr_history.py"


def _statements(path: Path) -> list[str]:
    """Every string constant of `path` that reads as SQL, f-strings' literal parts
    joined."""
    out: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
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
        if "SELECT" in text.upper() and "FROM" in text.upper():
            out.append(text)
    return out


def test_no_ledger_statement_reads_the_column() -> None:
    statements = _statements(LEDGER)
    assert len(statements) > 10  # the scan sees the module's statements
    assert [s for s in statements if "linked_issues" in s] == []


def test_the_code_plane_holds_no_closing_keyword_regex() -> None:
    hits = [
        str(p.relative_to(ROOT))
        for p in (ROOT / "server/code").rglob("*.py")
        if "LINKED_ISSUE_RE" in p.read_text()
    ]
    assert hits == []
