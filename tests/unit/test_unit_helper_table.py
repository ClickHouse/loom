"""The helper table of `tests/README.md` lists every underscore module of `tests/unit`.

No test collects an underscore module, so a helper with no row is named nowhere a
reader looks before writing another one. The table is the index this checks.
"""

from __future__ import annotations

from pathlib import Path

from tests.unit._docs_tables import ROOT, code_spans, table

README = ROOT / "tests" / "README.md"
UNIT = ROOT / "tests" / "unit"


def _listed(page: Path) -> list[str]:
    """The module each row of the helper table names, in the table's order."""
    rows = table(page, "## Shared unit helpers", ["Module", "What it gives a test"])
    return [span for row in rows for span in code_spans(row["Module"])]


def test_every_underscore_module_has_one_row_and_every_row_names_a_file() -> None:
    listed = _listed(README)
    modules = {
        path.relative_to(ROOT).as_posix()
        for path in UNIT.glob("_*.py")
        if path.name != "__init__.py"
    }
    assert modules, "no underscore module found"
    assert sorted(modules - set(listed)) == [], "an underscore module with no row"
    assert sorted(m for m in set(listed) if not (ROOT / m).is_file()) == [], "a row for no file"
    assert sorted(m for m in set(listed) if listed.count(m) > 1) == [], "a module with two rows"
