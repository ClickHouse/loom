"""Who may judge an address against `copy_freshness.Withheld`, and who may read its fields.

A defect these fail on: a caller of `hides_address` without its document's tags, which
serves a withheld native source's document; a caller that holds addresses alone and
judges them itself rather than through `copy_freshness.kept`; and a module that builds its
own answer from the fields, which misses a native withhold (`namespaces`, `sql`, `kept`
and `past_bound_only` are the questions a caller asks).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from server.knowledge.app.copy_freshness import Withheld

SERVER = Path(__file__).resolve().parents[2] / "server"
HOME = "server/knowledge/app/copy_freshness.py"
# The fields of a withhold; `unread` is a common word, so only on a name that holds one.
FIELDS = {"pairs", "tagged", "unread_native", "unread_clocks"}
HOLDERS = {"held", "withheld"}


def _modules(*words: str) -> Iterator[tuple[str, ast.Module]]:
    """The modules under `server/` whose text names any of `words`, parsed."""
    for path in sorted(SERVER.rglob("*.py")):
        text = path.read_text()
        if any(word in text for word in words):
            yield str(path.relative_to(SERVER.parent)), ast.parse(text)


def _functions_of(tree: ast.Module) -> dict[int, str]:
    """{id of a node: the name of the innermost function that holds it}."""
    found: dict[int, str] = {}
    # ast.walk is breadth first: an inner function, visited after its outer one, names its
    # own nodes.
    for scope in ast.walk(tree):
        if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
            found.update((id(n), scope.name) for n in ast.walk(scope))
    return found


def test_hides_address_is_called_with_tags_by_kept_and_the_hit_page_alone() -> None:
    callers: set[tuple[str, str]] = set()
    for path, tree in _modules("hides_address"):
        functions = _functions_of(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "hides_address"
            ):
                assert any(k.arg == "tags" for k in node.keywords), f"{path}:{node.lineno}"
                callers.add((path, functions.get(id(node), "")))
    assert callers == {(HOME, "kept"), ("server/knowledge/app/hit_documents.py", "fill")}


def test_withheld_answers_no_question_without_the_tags() -> None:
    assert not hasattr(Withheld, "hides")


def test_only_copy_freshness_reads_the_fields() -> None:
    readers: list[str] = []
    for path, tree in _modules("copy_freshness", "Withheld"):
        if path == HOME or not any(
            isinstance(n, ast.ImportFrom)
            and any(a.name in {"copy_freshness", "Withheld"} for a in n.names)
            for n in ast.walk(tree)
        ):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
                continue
            holder = isinstance(node.value, ast.Name) and node.value.id in HOLDERS
            if node.attr in FIELDS or (node.attr == "unread" and holder):
                readers.append(f"{path}:{node.lineno} .{node.attr}")
    assert readers == []
