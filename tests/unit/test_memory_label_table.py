"""Every `label_scope` call of `server/` that renders the label condition of a read of
`loom.memory`, of its Postgres heads (`memory_current`) or of its search documents
(`loom.memory_embeddings`, `loom.memory_chunks`), or the names that condition reads, names
the table it renders for (`table="loom.memory"`, ...).

The own-row term of a label condition lets in the caller's own rows of a set read on those
rows alone (`LabelScope.own_only`) and, under per-item `own`, of a set that carries items.
It tests the table's writer column (`label_scope.OWN_ACTOR_COLUMNS`), or on a table of
search documents the writer of the memory row each is of (`label_scope.OWN_ACTOR_KEYS`),
so a call renders it only when it names its table: with no table such a read leaves those
rows out, and its names alone (`key_sql`, `read_names`) leave out a shadow read on those
rows alone. The requested versions of open publication requests render on `loom.memory`
alone, under the same rule.

A function reads one of those tables as `label_reads` finds it (the statement strings it
builds and the module strings they name); each call in its own body of `where`,
`where_stored`, `terms`, `fill`, `filled`, `namespaces_sql`, `key_sql`, `read_names`,
`reads_shadows`, `where_pg` or `pg_namespaces` passes `table`, or the function is listed
in `NO_TABLE`. An entry whose function no longer makes such a call fails the census, so
the list only shrinks. The census does not see a statement built in one function and
rendered in another (a condition helper whose caller holds the statement), nor a row
filter (`admits`) applied to rows already fetched.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

import pytest

from server.core import label_scope
from tests.unit import label_reads
from tests.unit.label_reads import Function, Module

ROOT = Path(__file__).resolve().parents[2]

# The calls that render a read's condition, or the names it reads, from the table named.
RENDERS = frozenset(
    {
        "where",
        "where_stored",
        "terms",
        "fill",
        "filled",
        "namespaces_sql",
        "key_sql",
        "read_names",
        "reads_shadows",
        "where_pg",
        "pg_namespaces",
    }
)

# The tables whose rows the condition tells the caller's own rows of, and the Postgres
# heads of `loom.memory`.
TABLES = frozenset(
    t.removeprefix("loom.") for t in (*label_scope.OWN_ACTOR_COLUMNS, *label_scope.OWN_ACTOR_KEYS)
) | {"memory_current"}

# The functions whose calls still name no table, so each leaves out the caller's own rows
# of a set read on those rows alone. Each names the table in a change of its own.
NO_TABLE: frozenset[str] = frozenset(
    {
        # The as-of reads judge the heads beside the history, `loom.memory_versions`, whose
        # reads render no own-row term (`OWN_ACTOR_COLUMNS` names `loom.memory` alone): they
        # take their table with those reads.
        # `memory.history` judges a key's history by its head and its `high` versions through
        # those reads (`past_time.scope_filled`, `reads.high_memory_ids`), so the listing
        # takes its table with them.
        "server.memory.store.history:list_history",
        "server.memory.store.past_time:_changes",
        "server.memory.store.past_time:heads_behind",
        "server.memory.store.past_time_search:shared_stored_vectors",
        "server.memory.store.past_time_search:shared_vector_leg",
        "server.memory.store.past_time_search:stored_vectors",
        # The Postgres authority's reads of the heads, and the ClickHouse reads that pair
        # with one of them (a write's guard, a decision record's head), take their table
        # together so both authorities read the same rows.
        "server.memory.store.pg_memory:holds_readable_fact",
        "server.memory.store.pg_memory:live_keys",
        "server.memory.store.pg_memory:live_versions_by_ids",
        "server.memory.store.pg_memory:update_key_candidates",
        "server.memory.store.pg_records:_hidden",
        "server.memory.store.reads:key_holds_established_fact",
        "server.memory.store.records:active_decision_records",
        # A write's reads of the rows it is judged beside, which take the label set of the
        # write (`label_scope.beside_write`) and its own-writer clause.
        "server.memory.app.bulk_set:_bulk_identity_dupes",
        "server.memory.app.conflicts:check_against_shared",
        "server.memory.app.conflicts:nearest_peer_rows",
        "server.memory.app.update:live_rows_for_key",
        "server.memory.store.conflict_candidates:pinned_key_holders",
        # One condition over both `loom.memory` and its vectors, which needs a render of
        # each table.
        "server.identity.app.namespace_audit:__init__",
        # Reads still to convert: an argMax read among them also selects the newest
        # version's writer (`/*newest_writer*/`) when it names the table.
        "server.memory.app.evidence_reads:_key_head",
        "server.memory.app.retrieval.derived:_live_operands",
        "server.memory.app.retrieval.derived:_resolve_operand_event_date",
        "server.memory.app.retrieval.derived:fetch_current_state_observation",
        "server.memory.store.decision_owners:count_by_owner",
        "server.memory.store.decision_owners:open_owned_rows",
        # `memory.instructions` judges each located head again and reads its refs by the
        # names alone (`instructions_plan`), so the locate takes its table with them.
        "server.memory.store.instructions:locate_repo_keys",
        "server.memory.store.reads:_kind_heads",
        "server.memory.store.reads:_one_version_per_key",
        "server.memory.store.reads:actors_by_key",
        "server.memory.store.reads:find_related_by_entities",
        "server.memory.store.reads:heads_at_keys",
        "server.memory.store.reads:identity_tally",
        "server.memory.store.reads:live_tally",
        "server.memory.store.reads:rows_at_keys",
        "server.memory.store.reads:served_heads_holding",
        "server.memory.store.reads:whole_rows",
        "server.memory.store.upstream_reads:decision_lapses_since",
    }
)

# Reads that name the table, which the census must keep seeing, one or more of each call
# and table: `where` (the ask precedent's evidence, a key's lineage, the ask's vector
# lookups), `where_stored` (a hit's code link heads), `terms` (the ask's chunk lookup),
# `fill` (the conflict peers' ids), `filled` (the curator's queue and printed lengths, the
# vectors' entity spellings), `namespaces_sql` and `key_sql` (memory.inspect, the mentor's
# indexed writes), `read_names` (a snapshot under Postgres) and `where_pg` and
# `pg_namespaces` (the Postgres heads by key).
NAMED = (
    "server.memory.store.ask_precedents:evidence_for",
    "server.memory.store.code_links:heads_by_identity",
    "server.memory.store.code_links:served_heads",
    "server.memory.store.conflicts:conflicted_keys",
    "server.memory.store.conflicts:count_review",
    "server.memory.store.conflicts:ids_in_scope",
    "server.memory.store.conflicts:list_conflicted",
    "server.memory.store.dedup:find_duplicate_clusters",
    "server.memory.store.definition_claims:definition_claims",
    "server.memory.store.definition_claims:definition_heads",
    "server.memory.store.entity_type_rows:entity_types",
    "server.memory.app.dedup:_lineage_from_memory_tags",
    "server.memory.store.lookups:find_by_identifier",
    "server.memory.store.lookups:find_chunks_by_identifier",
    "server.memory.store.lookups:find_chunks_by_session_date",
    "server.memory.store.curator:proposal_queue",
    "server.memory.store.curator:shown_chars",
    "server.memory.store.entities:held_entity_spellings",
    "server.memory.store.inspect:view_newest",
    "server.insights.store.mentor:indexed_writes",
    "server.memory.app.snapshot_rows:_namespace_rows",
    "server.memory.store.pg_memory:head_by_key",
    "server.memory.store.pg_memory:live_heads_of_key",
)


def _renders(fn: Function, module: Module) -> list[ast.Call]:
    """The `label_scope` calls of `RENDERS` in `fn`'s own body, not in a function nested
    in it."""
    calls: list[ast.Call] = []
    todo = list(ast.iter_child_nodes(fn.node))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        todo.extend(ast.iter_child_nodes(node))
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            owner, name = node.func.value.id, node.func.attr
            target = module.modules.get(owner) or ".".join(module.imported.get(owner, ("", "")))
        elif isinstance(node.func, ast.Name):
            target, name = module.imported.get(node.func.id, ("", node.func.id))
        else:
            continue
        if name in RENDERS and target.endswith("label_scope"):
            calls.append(node)
    return calls


def _names_table(call: ast.Call) -> bool:
    """Whether `call` passes `table`, or keywords it does not spell out (`**kw`)."""
    return any(k.arg in ("table", None) for k in call.keywords)


def census(modules: Iterable[Module]) -> dict[str, list[tuple[str, bool]]]:
    """Each function that reads a table of `TABLES` and renders a label condition in its
    own body, by key: each call's place and whether it names the table."""
    index = label_reads.analyse(modules)
    out: dict[str, list[tuple[str, bool]]] = {}
    for m in index.values():
        for fn in m.functions:
            if not fn.tables & TABLES:
                continue
            for call in _renders(fn, m):
                out.setdefault(fn.key, []).append((f"{m.path}:{call.lineno}", _names_table(call)))
    return out


def _unnamed(reads: dict[str, list[tuple[str, bool]]]) -> list[str]:
    """The calls of `reads` that name no table, of functions `NO_TABLE` does not list."""
    return sorted(
        f"{place} {key}"
        for key, calls in reads.items()
        if key not in NO_TABLE
        for place, named in calls
        if not named
    )


@pytest.fixture(scope="module")
def memory_reads() -> dict[str, list[tuple[str, bool]]]:
    return census(label_reads.server_modules(ROOT))


def test_every_label_read_of_a_table_with_own_rows_names_the_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails when a function reads `loom.memory`, its Postgres heads or its search
    documents with a label condition, or the names it reads, that names no table and is
    not listed in NO_TABLE: under that condition the caller's own rows of a set read on
    those rows alone are never read."""
    assert _unnamed(memory_reads) == [], (
        'pass the table the condition is rendered for (table="loom.memory", '
        '"loom.memory_embeddings", "loom.memory_chunks"), with requested=False '
        "(label_scope.without_requested for a scope) for a read that reports on the "
        "namespace, searches, or reads beside an answer"
    )


def test_a_fill_on_loom_memory_that_names_no_table_fails_the_census() -> None:
    """A module whose read of `loom.memory` fills its condition with no table, and one
    that reads the names alone of the vectors' condition with no table, are both found;
    the same reads that name their table are not."""
    source = """
from server.core import label_scope

_SQL = "SELECT 1 FROM loom.memory FINAL WHERE org = {org:String} AND /*label*/"

async def rows(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns])

def vectors(label, params):
    return "SELECT 1 FROM loom.memory_embeddings WHERE " + label_scope.key_sql(label, params)

async def named(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table="loom.memory")
"""
    module = label_reads.parse("server.memory.store.example", "example.py", source)
    found = _unnamed(census([module]))
    assert found == [
        "example.py:10 server.memory.store.example:vectors",
        "example.py:7 server.memory.store.example:rows",
    ]


def test_every_listed_read_still_names_no_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails on an entry of NO_TABLE whose function no longer renders a condition that
    names no table: a converted, renamed or deleted function leaves the list."""
    unnamed = {key for key, calls in memory_reads.items() if not all(n for _, n in calls)}
    assert sorted(NO_TABLE - unnamed) == []


def test_the_census_sees_the_reads_that_name_the_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails when the census no longer finds one of the converted reads, or finds it
    naming no table: a scan that stopped seeing them would pass in silence."""
    for key in NAMED:
        assert memory_reads.get(key), key
        assert all(named for _, named in memory_reads[key]), key
