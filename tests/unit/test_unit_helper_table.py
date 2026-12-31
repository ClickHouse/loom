"""The helper table of `tests/README.md` lists every underscore module of `tests/unit`,
and every function of a module it lists is annotated.

A helper with no row is named nowhere a reader looks before writing another one, and
neither ruff nor the type gate reads an annotation under `tests/`. The table is the index
this checks.
"""

from __future__ import annotations

import ast

from tests.unit._docs_tables import ROOT, code_spans, table

README = ROOT / "tests" / "README.md"
UNIT = ROOT / "tests" / "unit"
_WHERE = "in the helper table of tests/README.md"


def _listed() -> list[str]:
    """The module each row of the helper table names, in the table's order."""
    rows = table(README, "## Shared unit helpers", ["Module", "What it gives a test"])
    return [span for row in rows for span in code_spans(row["Module"])]


def test_every_underscore_module_has_one_row_and_every_row_names_a_file() -> None:
    listed = _listed()
    modules = {
        path.relative_to(ROOT).as_posix()
        for path in UNIT.glob("_*.py")
        if path.name != "__init__.py"
    }
    assert modules, "no underscore module found"
    assert sorted(modules - set(listed)) == [], f"an underscore module with no row {_WHERE}"
    absent = sorted(m for m in set(listed) if not (ROOT / m).is_file())
    assert absent == [], f"a row for no file {_WHERE}"
    twice = sorted(m for m in set(listed) if listed.count(m) > 1)
    assert twice == [], f"a module with two rows {_WHERE}"


def _unannotated(name: str, source: str) -> list[str]:
    """The functions of the module `source`, methods and nested ones included, with a
    parameter other than `self` or `cls`, or a return, that has no annotation, each as
    `<name>:<line> <function>`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            bare = [p for p in params if p and p.annotation is None]
            if node.returns is None or any(p.arg not in ("self", "cls") for p in bare):
                found.append(f"{name}:{node.lineno} {node.name}")
    return found


def test_every_function_of_a_listed_module_is_annotated() -> None:
    """The page says each helper is typed. ruff selects no annotation rule and the type
    gate reads no file under `tests/`, so this walk is what holds it."""
    listed = [m for m in _listed() if m.endswith(".py") and (ROOT / m).is_file()]
    gaps = [
        gap
        for module in listed
        for gap in _unannotated(module, (ROOT / module).read_text(encoding="utf-8"))
    ]
    assert gaps == [], f"a function with no annotation in a module listed {_WHERE}"
