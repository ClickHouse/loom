"""The helper table of `tests/README.md` lists every underscore module of `tests/unit`,
and every function of a module it lists is annotated.

A helper with no row is named nowhere a reader looks before writing another one, and
neither ruff nor the type gate asks for an annotation under `tests/`. The table is the
index this checks.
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
    named = [code_spans(row["Module"]) for row in rows]
    assert all(len(spans) == 1 for spans in named), f"a row that names not one module {_WHERE}"
    return [spans[0] for spans in named]


def _is_module(row: str) -> bool:
    return row.endswith(".py") and (ROOT / row).is_file()


def test_every_underscore_module_has_one_row_and_every_row_names_a_file() -> None:
    listed = _listed()
    modules = {
        path.relative_to(ROOT).as_posix()
        for path in UNIT.glob("_*.py")
        if path.name != "__init__.py"
    }
    assert modules, "no underscore module found"
    assert sorted(modules - set(listed)) == [], f"an underscore module with no row {_WHERE}"
    absent = sorted(m for m in set(listed) if not _is_module(m))
    assert absent == [], f"a row for no Python file {_WHERE}"
    twice = sorted(m for m in set(listed) if listed.count(m) > 1)
    assert twice == [], f"a module with two rows {_WHERE}"


def _unannotated(name: str, source: str) -> list[str]:
    """The functions of the module `source`, methods and nested ones included, with a
    return or a parameter that has no annotation, each as `<name>:<line> <function>`. A
    first positional parameter named `self` or `cls` needs none."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            if positional and positional[0].arg in ("self", "cls"):
                positional = positional[1:]
            params = [*positional, *args.kwonlyargs, args.vararg, args.kwarg]
            if node.returns is None or any(p and p.annotation is None for p in params):
                found.append(f"{name}:{node.lineno} {node.name}")
    return found


def test_every_function_of_a_listed_module_is_annotated() -> None:
    """The page says each helper is typed. ruff selects no annotation rule and the type
    gate reads no file under `tests/`, so this walk is what holds it. A row the case
    above fails is not read here."""
    gaps = [
        gap
        for module in _listed()
        if _is_module(module)
        for gap in _unannotated(module, (ROOT / module).read_text(encoding="utf-8"))
    ]
    assert gaps == [], (
        f"a function with an unannotated parameter or return in a module listed {_WHERE}"
    )


_SAMPLE = """
def typed(a: int, /, b: str, *rest: int, c: bool = False, **more: str) -> None: ...
def no_return(a: int): ...
def positional_only(a, /) -> None: ...
def keyword_only(*, a) -> None: ...
def star(*rest) -> None: ...
def keywords(**more) -> None: ...
async def waits(a) -> None: ...
class Holder:
    def method(self, a: int) -> None: ...
    @classmethod
    def made(cls) -> None: ...
    def second_self(a: int, self) -> None: ...
    def outer(self, a) -> None:
        def nested(b) -> None: ...
"""


def test_the_walk_names_each_kind_of_unannotated_function_of_a_sample() -> None:
    """Fails when the walk misses a kind of parameter, a return, an `async def`, a method
    or a nested function, or names a function for a first parameter `self` or `cls`."""
    gaps = _unannotated("sample.py", _SAMPLE)
    assert "sample.py:3 no_return" in gaps
    assert sorted(gap.split()[1] for gap in gaps) == [
        "keyword_only",
        "keywords",
        "nested",
        "no_return",
        "outer",
        "positional_only",
        "second_self",
        "star",
        "waits",
    ]
