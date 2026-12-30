"""Every `label_scope.where` call of `server/` whose statement reads `loom.memory` names
that table (`table="loom.memory"`).

The own-row term of a label condition lets in the caller's own rows of a set read on those
rows alone (`LabelScope.own_only`) and, under per-item `own`, of a set that carries items.
It tests the table's writer column (`label_scope.OWN_ACTOR_COLUMNS`), so `where` renders
it only for a read that names its table: with no table such a read leaves those rows out.
A function reads `loom.memory` as `label_reads` finds it (the statement strings it builds
and the module strings they name); each `where` call in its own body passes `table`, or
the function is listed in `NO_TABLE` or `NEEDS_NO_TABLE`. An entry whose function no
longer makes such a call fails the census, so the lists only shrink. The census sees
`where` alone: a read that renders the condition through `namespaces_sql`, `fill`,
`filled` or `terms` with no table leaves the same rows out unseen.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.unit import label_reads
from tests.unit.label_reads import Function, Module

ROOT = Path(__file__).resolve().parents[2]

# The functions whose `label_scope.where` calls on `loom.memory` still name no table, so
# each leaves out the caller's own rows of a set read on those rows alone. Each names the
# table, or moves to NEEDS_NO_TABLE with its reason, in a change of its own.
NO_TABLE: frozenset[str] = frozenset(
    {
        "server.identity.app.namespace_catalog:_scans",
        "server.identity.app.namespace_summary:_types",
        "server.identity.store.namespace_tune:row_identities",
        "server.memory.app.curation:_outline_profile_chars",
        "server.memory.app.curation:_outline_rows_by_type",
        "server.memory.app.dedup:_lineage_from_memory_tags",
        "server.memory.app.evidence_reads:_key_head",
        "server.memory.app.evidence_reads:_source_memories",
        "server.memory.app.query:handle_memory_aggregate",
        "server.memory.app.retrieval.derived:_live_operands",
        "server.memory.app.trajectory_notes:supersede_session_procedures",
        "server.memory.app.update:live_rows_for_key",
        "server.memory.store.code_links:heads_by_identity",
        "server.memory.store.code_links:served_heads",
        "server.memory.store.dedup:canonical_refs",
        "server.memory.store.dedup:find_duplicate_clusters",
        "server.memory.store.dedup:find_duplicate_pairs",
        "server.memory.store.document_decisions:decisions_by_document",
        "server.memory.store.history:list_history",
        "server.memory.store.profile_sources:profile_row",
        "server.memory.store.reads:actors_by_key",
        "server.memory.store.reads:identity_tally",
        "server.memory.store.reads:key_holds_established_fact",
        "server.memory.store.reads:served_heads_holding",
        "server.memory.store.usage:live_memories_by_key",
        "server.tasks.store.runs:observation_count",
        "server.tasks.store.runs:written_keys",
    }
)

# The functions whose `label_scope.where` calls on `loom.memory` name no table and need
# none, each with its reason.
NEEDS_NO_TABLE: dict[str, str] = {
    "server.memory.store.entity_type_rows:entity_types": (
        "its `loom.memory` subquery reads only the rows the voting set names, which "
        "`loom.entity_type_rows` holds under the target alone (`namespace = {ns}`): it "
        "reads no shadow row, so no own-row term or requested version can apply"
    ),
}

# Reads that name the table, which the census must keep seeing: the ask precedent's
# evidence, the Review queue's counts and conflict chips, and the definitions' locate.
NAMED = (
    "server.memory.store.ask_precedents:evidence_for",
    "server.memory.store.conflicts:conflicted_keys",
    "server.memory.store.conflicts:count_review",
    "server.memory.store.definition_claims:definition_claims",
    "server.memory.store.definition_claims:definition_heads",
)


def _where_calls(fn: Function, module: Module) -> list[ast.Call]:
    """The `label_scope.where` calls in `fn`'s own body, not in a function nested in it."""
    calls: list[ast.Call] = []
    todo = list(ast.iter_child_nodes(fn.node))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        todo.extend(ast.iter_child_nodes(node))
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "where"
            and isinstance(node.func.value, ast.Name)
        ):
            continue
        owner = node.func.value.id
        target = module.modules.get(owner) or ".".join(module.imported.get(owner, ("", "")))
        if target.endswith("label_scope"):
            calls.append(node)
    return calls


def _names_table(call: ast.Call) -> bool:
    """Whether `call` passes `table`, or keywords it does not spell out (`**kw`)."""
    return any(k.arg in ("table", None) for k in call.keywords)


@pytest.fixture(scope="module")
def memory_reads() -> dict[str, list[tuple[str, bool]]]:
    """Each function that reads `loom.memory` and calls `label_scope.where` in its own
    body, by key: each call's place and whether it names the table."""
    index = label_reads.analyse(label_reads.server_modules(ROOT))
    out: dict[str, list[tuple[str, bool]]] = {}
    for m in index.values():
        for fn in m.functions:
            if "memory" not in fn.tables:
                continue
            for call in _where_calls(fn, m):
                out.setdefault(fn.key, []).append((f"{m.path}:{call.lineno}", _names_table(call)))
    return out


def test_every_where_on_loom_memory_names_the_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails when a function reads `loom.memory` with a `label_scope.where` condition that
    names no table and is listed in neither NO_TABLE nor NEEDS_NO_TABLE: under that
    condition the caller's own rows of a set read on those rows alone are never read."""
    listed = NO_TABLE | NEEDS_NO_TABLE.keys()
    missing = sorted(
        f"{place} {key}"
        for key, calls in memory_reads.items()
        if key not in listed
        for place, named in calls
        if not named
    )
    assert missing == [], (
        'pass table="loom.memory" to label_scope.where, with requested=False for a read '
        "that reports on the namespace or reads beside an answer"
    )


def test_every_listed_read_still_names_no_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails on an entry of NO_TABLE or NEEDS_NO_TABLE whose function no longer reads
    `loom.memory` with a condition that names no table, or on one listed twice or with no
    reason: a converted, renamed or deleted function leaves its list."""
    unnamed = {key for key, calls in memory_reads.items() if not all(n for _, n in calls)}
    assert sorted((NO_TABLE | NEEDS_NO_TABLE.keys()) - unnamed) == []
    assert not NO_TABLE & NEEDS_NO_TABLE.keys()
    assert all(NEEDS_NO_TABLE.values())


def test_the_census_sees_the_reads_that_name_the_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails when the census no longer finds one of the converted reads, or finds it
    naming no table: a scan that stopped seeing them would pass in silence."""
    for key in NAMED:
        assert memory_reads.get(key), key
        assert all(named for _, named in memory_reads[key]), key
