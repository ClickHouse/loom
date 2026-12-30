"""Who may judge an address against `copy_freshness.Withheld`, and who may read its fields.

A defect these fail on: a caller of `hides_address` without its document's tags, which
serves a withheld native source's document; a caller that holds addresses alone and
judges them itself rather than through `copy_freshness.kept`; and a module that builds its
own answer from the fields, which misses a native withhold (`namespaces`, `sql`, `kept`,
`head_terms`, `refuses` and `past_bound_only` are the questions a caller asks).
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
# A field's name read on another type in a module that asks copy_freshness its questions:
# (module, function, the read as written) and what it holds, none of it withheld. Each
# entry admits one read.
OTHER_TYPES = {
    ("server/knowledge/app/speaker_documents.py", "purge_revisions", "plan.pairs"): (
        "document_purge.RevisionPlan.pairs, the addresses and revisions the purge removed"
    ),
    ("server/tracker/app/loom_gate.py", "_strong_extractors", "downgraded.pairs"): (
        "item_links_read.StrongOnly.pairs, the extractor versions whose links serve strong"
    ),
    ("server/knowledge/app/decision_strata.py", "half", "m.pairs"): (
        "decision_strata.Matching.pairs, each mined decision and the gold decision it pairs with"
    ),
}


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


def test_hides_address_is_called_with_tags_by_the_listed_callers_alone() -> None:
    """Each caller but `kept` holds the document's stored row, and passes its tags: the hit
    page's, and the central copy's that `source_covering` judges for a connected source."""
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
    assert callers == {
        (HOME, "kept"),
        ("server/knowledge/app/hit_documents.py", "fill"),
        ("server/knowledge/app/source_covering.py", "_admits"),
    }


def test_withheld_answers_no_question_without_the_tags() -> None:
    assert not hasattr(Withheld, "hides")


def _field_reads(path: str, tree: ast.Module) -> Iterator[tuple[tuple[str, str, str], int]]:
    """Each read of a withhold field's name in `tree`: (path, function, the read as
    written), and its line."""
    functions = _functions_of(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
            continue
        holder = isinstance(node.value, ast.Name) and node.value.id in HOLDERS
        if node.attr in FIELDS or (node.attr == "unread" and holder):
            yield (path, functions.get(id(node), ""), ast.unparse(node)), node.lineno


def test_only_copy_freshness_reads_the_fields() -> None:
    readers: list[str] = []
    admitted: list[tuple[str, str, str]] = []
    for path, tree in _modules("copy_freshness", "Withheld"):
        if path == HOME or not any(
            isinstance(n, ast.ImportFrom)
            and any(a.name in {"copy_freshness", "Withheld"} for a in n.names)
            for n in ast.walk(tree)
        ):
            continue
        for site, line in _field_reads(path, tree):
            if site in OTHER_TYPES:
                admitted.append(site)
            else:
                readers.append(f"{path}:{line} {site[2]}")
    assert readers == []
    # One read per entry: a second read like it, or an entry whose read is gone, fails.
    assert sorted(admitted) == sorted(OTHER_TYPES)


def test_a_withhold_read_beside_an_admitted_one_is_a_finding() -> None:
    gate = "server/tracker/app/loom_gate.py"
    source = (
        "async def _strong_extractors(org, namespaces):\n"
        "    held = await copy_freshness.withheld(org, namespaces)\n"
        "    return sorted(downgraded.pairs) + sorted(held.pairs)\n"
    )
    sites = [site for site, _line in _field_reads(gate, ast.parse(source))]
    assert sorted(sites) == [
        (gate, "_strong_extractors", "downgraded.pairs"),
        (gate, "_strong_extractors", "held.pairs"),
    ]
    assert [site for site in sites if site not in OTHER_TYPES] == [
        (gate, "_strong_extractors", "held.pairs")
    ]
