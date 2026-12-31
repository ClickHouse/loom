"""Every call of `embed_many` under server/, outside server/embedding/, names the namespaces
of the text it carries where it is made, or is listed with where they are named.

An org's embedding route judges a call by the namespaces of its text
(docs/architecture/embedding-routes.md#which-calls-a-route-carries), and holds a document
call that names none for an org whose route has its fallback off, even while the route
serves. A call names them inside a `with` of `embedding_route.storing`,
`endpoint_posture.carrying` or `customer.for_org` with a `namespace` (a job's), or is a
verification's (`embedding_route.verifying`, `deployment_own`). `embedding_route.reading`
names none for `embed_many`, which embeds no query, and `customer.attributed` names one only
when its attribution does, which the source does not show. A function listed here makes its
call where its caller, or an attribution it builds, names them. The list holds (file,
function) pairs; one that no longer needs its entry fails too, so the list stays exact.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The context managers that name the namespaces of a call made inside them; `for_org` only
# with a `namespace` (`_declares`).
DECLARES = frozenset({"storing", "carrying", "verifying", "deployment_own"})

# (file, the function the call is in) -> where the namespaces of its text are named
NAMED_BY_THE_CALLER: dict[tuple[str, str], str] = {
    ("server/code/workers/summary.py", "_card_row"): (
        "a file's card, inside the pass's `customer.for_org` of the repository"
    ),
    ("server/identity/app/embedding_route_verify.py", "_vectors"): (
        "a verification's canaries, inside `verifying` or `deployment_own`"
    ),
    ("server/insights/app/provider_rebuild_batch.py", "_embedded"): (
        "a rebuild's part, inside `customer.attributed` of its rows' group"
    ),
    ("server/knowledge/app/catalog_section.py", "_embed"): (
        "a catalog refresh, inside `refresh_index`'s `customer.for_org` of the namespace"
    ),
    ("server/knowledge/app/embed_drain.py", "_vectors"): (
        "the drain's group, inside `customer.attributed` of the group"
    ),
    ("server/knowledge/app/knowledge_search.py", "_embed_many"): (
        "the span leg, called inside `_narrow_spans`'s `endpoint_posture.carrying` of the "
        "hits' namespaces"
    ),
    ("server/memory/app/link_suggestions.py", "candidates"): (
        "a suggestion job's rows, inside `run_job`'s `customer.for_org` of the job's namespace"
    ),
    ("server/memory/app/reembed.py", "_rewrite_page"): (
        "a page's group, inside `customer.attributed` of a group that `customer.groups` "
        "keeps to one namespace for a routed org"
    ),
    ("server/memory/app/reused_vectors.py", "embed_many"): (
        "forwards a write's call, which memory.set and memory.bulk_set make inside "
        "`embedding_route.storing`"
    ),
    ("server/memory/workers/embedding.py", "_embed_batch"): (
        "the embedding worker's group, inside `customer.attributed` of the group"
    ),
    ("server/memory/workers/embedding.py", "_embed_alone"): (
        "the embedding worker's group, inside `customer.attributed` of the group"
    ),
    ("server/tracker/app/embed_index.py", "embed_many"): (
        "forwards: the tracker pass calls it inside `customer.for_org`, the catch-up inside "
        "`endpoint_posture.carrying`"
    ),
}


def _declares(node: ast.With | ast.AsyncWith) -> bool:
    for item in node.items:
        call = item.context_expr
        if isinstance(call, ast.Call):
            func = call.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in DECLARES:
                return True
            if name == "for_org" and any(k.arg == "namespace" for k in call.keywords):
                return True
    return False


@cache
def _unnamed_calls() -> frozenset[tuple[str, str]]:
    """Each (file, function) under server/, outside server/embedding/, that calls embed_many
    outside a `with` that names its namespaces. A function defined inside such a `with`
    runs later, outside it."""
    found: set[tuple[str, str]] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT)
        source = path.read_text()
        if rel.parts[1] == "embedding" or "embed_many(" not in source:
            continue

        def visit(node: ast.AST, function: str, named: bool, rel: Path = rel) -> None:
            for child in ast.iter_child_nodes(node):
                inner, inside = function, named
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                    inner = getattr(child, "name", function)
                    inside = False
                elif isinstance(child, ast.With | ast.AsyncWith) and _declares(child):
                    inside = True
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "embed_many"
                    and not inside
                ):
                    found.add((rel.as_posix(), inner))
                visit(child, inner, inside)

        visit(ast.parse(source, filename=str(path)), "<module>", False)
    return frozenset(found)


def test_every_embed_many_call_names_its_namespaces_or_is_listed() -> None:
    unlisted = sorted(_unnamed_calls() - set(NAMED_BY_THE_CALLER))
    assert not unlisted, (
        "an org's embedding route holds a document call that names no namespace while its "
        "fallback is off: make the call inside `embedding_route.storing` (or another "
        "context manager of DECLARES), or list it here with where its caller names them:\n"
        + "\n".join(f"{file}: {function}" for file, function in unlisted)
    )


def test_every_listed_function_still_makes_an_unnamed_call() -> None:
    stale = sorted(set(NAMED_BY_THE_CALLER) - _unnamed_calls())
    assert not stale, "remove these entries:\n" + "\n".join(f"{f}: {fn}" for f, fn in stale)


def test_a_with_that_names_no_namespace_for_embed_many_does_not_count() -> None:
    """Fails when a `with` counts as naming the namespaces of an `embed_many` call it names
    none for: a search's reads (the call embeds no query), an org with no namespace, or an
    attribution the source does not show."""

    def declares(source: str) -> bool:
        (node,) = ast.parse(source).body
        assert isinstance(node, ast.With)
        return _declares(node)

    assert not declares("with embedding_route.reading(reads): pass")
    assert not declares("with customer.for_org(org): pass")
    assert not declares("with customer.attributed(who): pass")
    assert declares("with customer.for_org(org, namespace=ns): pass")
    assert declares("with query_tag(ROUTE), embedding_route.storing(org, ns): pass")
