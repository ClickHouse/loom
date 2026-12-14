"""Every read that matches entity names reaches the alias map through one helper.

`server.memory.app.identity` resolves names into clusters with the decisions people
made. A module that names `entity_canonical_map` in a statement, or a name-matching
read that does not go through the helper, would answer with joins people separated or
names people hid. The lists below of modules and functions not converted yet only
shrink: the test fails when one of them no longer applies, so the change that converts
it removes its line.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
HELPER = "server.memory.app.identity"

# The modules whose statements name the map: its store, the erasure steps and census,
# the insights table list and the partition layout.
MAP_STATEMENTS = frozenset(
    {
        "server/memory/store/entity_identity.py",
        "server/erasure/app/saga_steps.py",
        "server/erasure/store/census.py",
        "server/erasure/store/stamped.py",
        "server/erasure/store/steps_memory.py",
        "server/insights/app/ops.py",
        "server/core/schema/partition_layout.py",
    }
)
# Not converted yet: the write path's resolution reads the map itself.
MAP_STATEMENTS_PENDING = frozenset({"server/memory/app/entity_resolution.py"})

# The name-matching reads: each resolves its names through the helper.
IMPORTERS = frozenset(
    {
        "server/memory/app/facts.py",
        "server/memory/app/curation.py",
        "server/memory/app/dedup.py",
        "server/memory/app/search/scope.py",
        "server/memory/app/search/computed.py",
        "server/memory/app/search/graph.py",
    }
)
# Not converted yet: the aggregate readers, which sum per cluster.
IMPORTERS_PENDING = frozenset(
    {
        "server/memory/app/graph_entities.py",
        "server/identity/app/namespace_summary.py",
        "server/identity/app/namespace_catalog.py",
        "server/memory/app/entity_communities.py",
        "server/memory/app/entity_export.py",
        "server/memory/app/consolidate.py",
    }
)

# Replaced by the helper.
GONE = frozenset({"lookup_canonical_entities"})
# Not removed yet: the write path's resolution helpers.
GONE_PENDING = frozenset(
    {"apply_entity_resolution", "resolved_entity_list", "resolve_projection_entity_map"}
)


@cache
def _modules() -> dict[str, ast.Module]:
    return {
        str(path.relative_to(ROOT)): ast.parse(path.read_text(), str(path))
        for path in sorted(SERVER.rglob("*.py"))
    }


def _strings(tree: ast.Module) -> list[str]:
    """The string constants of `tree` that are no docstring."""
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def _imports_helper(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name == HELPER for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (
            node.module == HELPER
            or (
                node.module == "server.memory.app" and any(a.name == "identity" for a in node.names)
            )
        ):
            return True
    return False


def _defined(tree: ast.Module) -> set[str]:
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }


def test_only_the_identity_store_names_the_map_in_a_statement() -> None:
    naming = {
        path
        for path, tree in _modules().items()
        if any("entity_canonical_map" in s for s in _strings(tree))
    }
    assert naming - MAP_STATEMENTS - MAP_STATEMENTS_PENDING == set()
    assert MAP_STATEMENTS_PENDING - naming == set(), "converted: remove it from the list"


def test_every_name_matching_read_resolves_through_the_helper() -> None:
    modules = _modules()
    missing = {path for path in IMPORTERS if not _imports_helper(modules[path])}
    assert missing == set()
    converted = {path for path in IMPORTERS_PENDING if _imports_helper(modules[path])}
    assert converted == set(), "converted: move it to IMPORTERS"


def test_the_replaced_resolution_helpers_are_gone() -> None:
    defined = set().union(*(_defined(tree) for tree in _modules().values()))
    assert GONE & defined == set()
    assert GONE_PENDING - defined == set(), "removed: drop it from GONE_PENDING"
