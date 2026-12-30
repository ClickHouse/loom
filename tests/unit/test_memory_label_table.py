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
builds and the module strings they name). Each call of `where`, `where_stored`, `terms`,
`fill`, `filled`, `namespaces_sql`, `key_sql`, `read_names`, `reads_shadows`, `where_pg`
or `pg_namespaces` in its own body, or in the body of a helper it calls that reads no
labelled table itself (a condition helper, followed through helpers it calls in turn),
passes `table` as one of those tables the function reads, spelled out or as a module
constant. Or the function is listed in `NO_TABLE`, or the helper in `HELPERS_NO_TABLE`
with that function among its callers, or in `PASSED` when the caller names the table, so
a new caller of a listed helper fails. An entry no longer found naming no table fails the
census, so the lists only shrink. A read that also renders a condition over a table with
no own rows beside them names that table there only when `BESIDE` lists the read with
it: the census sees the table a call names, not the `FROM` its places sit in, so it
could not tell that table from one with own rows named in its place, and each entry is
reviewed; an entry whose read no longer names its table fails. The census does not see a
statement built in one function and run by a caller that holds no `FROM` of it either (a
condition handed to a store function), a helper called as a method (`self._x()`, which
`label_reads.callees` never resolves), nor a row filter (`admits`) applied to rows
already fetched.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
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
        # `memory.instructions` judges each located head again and reads its refs by the
        # names alone (`instructions_plan`), so the locate takes its table with them.
        "server.memory.store.instructions:locate_repo_keys",
        # Reads still to convert: an argMax read among them also selects the newest
        # version's writer (`/*newest_writer*/`) when it names the table.
        "server.memory.app.evidence_reads:_key_head",
        "server.memory.app.retrieval.derived:_live_operands",
        "server.memory.app.retrieval.derived:_resolve_operand_event_date",
        "server.memory.app.retrieval.derived:fetch_current_state_observation",
        "server.memory.store.decision_owners:count_by_owner",
        "server.memory.store.decision_owners:open_owned_rows",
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

# Condition helpers with no `FROM` of their own whose calls name no table, each with the
# reads that call it, in the groups of `NO_TABLE`.
HELPERS_NO_TABLE: dict[str, tuple[str, ...]] = {
    # The as-of reads.
    "server.memory.store.past_time:_change_range": ("server.memory.store.past_time:_changes",),
    # The history's aggregates the list's heads statement groups its keys by.
    "server.memory.store.past_time:_reduced": ("server.memory.store.past_time:heads_behind",),
    "server.memory.store.past_time:scope_filled": (
        "server.memory.store.past_time:bounds_and_heads",
        "server.memory.store.past_time:rows_today",
        "server.memory.store.past_time:version_rows",
        "server.memory.store.past_time:versions_at",
        "server.memory.store.upstream_reads:holds_state_rows",
        "server.memory.store.upstream_reads:keys_of_ids",
    ),
    # A write's reads of the rows it is judged beside.
    "server.memory.app.conflicts:_foreign_pinned_rows": (
        "server.memory.workers.profile_consolidation:run_pass",
    ),
    "server.memory.app.conflicts:_indexed_keys": ("server.memory.app.conflicts:nearest_peer_rows",),
    "server.memory.app.conflicts:_pinned_past": ("server.memory.app.conflicts:nearest_peer_rows",),
    "server.memory.store.conflict_candidates:peer_candidates": (
        "server.memory.app.conflicts:nearest_peer_rows",
    ),
    # Reads still to convert.
    "server.memory.domain.decision_filters:origin_sql": (
        "server.memory.app.query:_list_by_score",
        "server.memory.app.retrieval.pool:_recency_backfill",
        "server.memory.app.retrieval.pool:read_set_rows",
        "server.memory.app.retrieval.search:vector_search_trace",
        "server.memory.app.retrieval.side_legs:_fetch_unmatched_candidates",
        "server.memory.app.search.sql:named_key_sql",
        "server.memory.store.past_time_search:vector_leg",
        "server.memory.store.query_spellings:spelling_rows",
        "server.memory.store.reads:_content_where",
    ),
    "server.memory.store.reads:_judged": (
        "server.memory.store.reads:hidden_keys",
        "server.memory.store.reads:keys_held_in_scope",
        "server.memory.store.reads:withheld_writer_keys",
    ),
    "server.memory.store.reads:_live_rows_where": (
        "server.memory.store.reads:live_row_count",
        "server.memory.store.reads:live_row_counts_by_writer",
    ),
    "server.memory.store.reads:_newest_by_ids_sql": (
        "server.memory.store.reads:statuses_by_ids",
        "server.memory.store.reads:versions_by_ids",
    ),
    "server.memory.store.records:_in_scope": (
        "server.memory.store.records:decision_rows_in_scope",
        "server.memory.store.records:key_row_facts",
    ),
}

# Helpers that render the condition for the table their caller hands them, each with the
# reads that call it: the search legs' condition over the fact or chunk table (`table`),
# and its names alone over the embeddings, or over none for a search at another time
# (`fact_table`).
PASSED: dict[str, tuple[str, ...]] = {
    "server.memory.domain.search_sql:names_key_sql": (
        "server.memory.app.retrieval.chunks:_chunk_neighbor_sql",
        "server.memory.app.retrieval.chunks:_neighbour_parent_keys",
        "server.memory.app.retrieval.fact_sql:_fact_leg_sql",
        "server.memory.app.retrieval.pool:read_set_rows",
        "server.memory.app.search.sql:named_key_sql",
        "server.memory.store.past_time_search:vector_leg",
    ),
    "server.memory.domain.search_sql:names_sql": (
        "server.memory.app.retrieval.chunks:_chunk_neighbor_sql",
        "server.memory.app.retrieval.chunks:_chunk_overlap_join",
        "server.memory.app.retrieval.chunks:_parent_date_join",
        "server.memory.app.retrieval.pool:_recency_backfill",
        "server.memory.app.retrieval.pool:_row_values",
        "server.memory.app.retrieval.pool:read_set_rows",
        "server.memory.app.retrieval.search:vector_search_trace",
        "server.memory.app.retrieval.side_legs:_fetch_unmatched_candidates",
        "server.memory.app.search.sql:named_key_sql",
        "server.memory.store.past_time_search:vector_leg",
        "server.memory.store.query_spellings:spelling_rows",
    ),
}

# Reads that render a condition over a table with no own rows beside one of `TABLES`, each
# with that table, which a call of the read names for its condition there; its other
# calls name a table of `TABLES` as any read's do.
BESIDE: dict[str, str] = {
    # The record history start renders the record tables' conditions, which hold no writer
    # column (`label_scope.OWN_ACTOR_COLUMNS`), apart from its writers' names in
    # `loom.memory` (`key_sql` naming that table).
    "server.memory.store.record_query:record_history_start": "loom.memory_record_versions",
}

# The census's keys of every listed function and of every listed helper by its caller
# (`census`).
LISTED = NO_TABLE | {
    f"{helper} for {caller}"
    for helpers in (HELPERS_NO_TABLE, PASSED)
    for helper, callers in helpers.items()
    for caller in callers
}

# Reads that name the table, which the census must keep seeing, one or more of each call
# and table: `where` (the ask precedent's evidence, a key's lineage, the ask's vector
# lookups, the ask's identity predicate for its reader), `where_stored` (a hit's code link heads), `terms` (the ask's chunk lookup),
# `fill` (the conflict peers' ids), `filled` (the curator's queue and printed lengths, the
# vectors' entity spellings), `namespaces_sql` and `key_sql` (memory.inspect, the mentor's
# indexed writes, the record history start's writers), `read_names` (a snapshot under
# Postgres) and `where_pg` and `pg_namespaces` (the Postgres heads by key).
NAMED = (
    "server.memory.store.ask_precedents:evidence_for",
    "server.memory.app.ask.identity:memory_identity_where for server.memory.app.ask.reader:_trusted_in_pool",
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
    "server.memory.store.record_query:record_history_start",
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


def _named_table(call: ast.Call, module: Module, index: dict[str, Module]) -> str:
    """The table `call` passes as `table` (`loom.<t>`): a string, or a module constant of
    `module` or one it imports. An empty table, a computed one and keywords it does not
    spell out (`**kw`) name none ('')."""
    for k in call.keywords:
        if k.arg != "table":
            continue
        if isinstance(k.value, ast.Constant) and isinstance(k.value.value, str):
            text: str | None = k.value.value
        elif isinstance(k.value, ast.Name) and k.value.id in module.constants:
            text = module.constants[k.value.id]
        elif isinstance(k.value, ast.Name) and k.value.id in module.imported:
            source, original = module.imported[k.value.id]
            text = index[source].constants.get(original) if source in index else None
        else:
            text = None
        return text if text is not None and text.startswith("loom.") else ""
    return ""


def census(
    modules: Iterable[Module], beside: Mapping[str, str] = BESIDE
) -> dict[str, list[tuple[str, str]]]:
    """Each function that renders a label condition for a read of a table of `TABLES`, by
    key: the read's own function (`module:function`), or a helper of it that reads no
    labelled table itself, by the read that calls it (`helper for function`); each call's
    place and what it names: `table` for a table of `TABLES` the read reads, `beside` for
    the table `beside` lists the read with, when the read reads it, and '' otherwise."""
    index = label_reads.analyse(modules)
    by_key: dict[tuple[str, str], list[Function]] = {}
    held: dict[int, Module] = {}
    for m in index.values():
        for fn in m.functions:
            by_key.setdefault((m.name, fn.name), []).append(fn)
            held[id(fn)] = m
    out: dict[str, set[tuple[str, str]]] = {}
    for m in index.values():
        for fn in m.functions:
            reads = fn.tables & TABLES
            if not reads:
                continue
            if "memory_current" in reads:
                # The Postgres heads render for the table they hold the heads of, which
                # names the writer column (`OWN_ACTOR_COLUMNS`).
                reads = (reads - {"memory_current"}) | {"memory"}
            apart = beside.get(fn.key, "")
            todo, seen = [fn], set[int]()
            while todo:
                g = todo.pop()
                if id(g) in seen:
                    continue
                seen.add(id(g))
                at = held[id(g)]
                key = g.key if g is fn else f"{g.key} for {fn.key}"
                for call in _renders(g, at):
                    table = _named_table(call, at, index)
                    if table[5:] in reads:
                        named = "table"
                    elif table and table == apart and table[5:] in fn.tables:
                        named = "beside"
                    else:
                        named = ""
                    out.setdefault(key, set()).add((f"{at.path}:{call.lineno}", named))
                todo += [h for h in label_reads.callees(g, by_key) if not h.tables]
    return {key: sorted(calls) for key, calls in out.items()}


def _unnamed(reads: dict[str, list[tuple[str, str]]], listed: Iterable[str] = LISTED) -> list[str]:
    """The calls of `reads` that name no table, under keys `listed` does not hold."""
    exempt = set(listed)
    return sorted(
        f"{place} {key}"
        for key, calls in reads.items()
        if key not in exempt
        for place, named in calls
        if not named
    )


@pytest.fixture(scope="module")
def memory_reads() -> dict[str, list[tuple[str, str]]]:
    return census(label_reads.server_modules(ROOT))


def test_every_label_read_of_a_table_with_own_rows_names_the_table(
    memory_reads: dict[str, list[tuple[str, str]]],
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


def test_a_read_that_names_no_table_it_reads_fails_the_census() -> None:
    """Each read that names no table it reads is found: a `filled` with no table, an empty
    one, keywords it does not spell out, the chunks' table, a parameter or a computed name;
    the vectors' names alone with no table; a Postgres read of the heads that names their
    own table, which names no writer column; a new caller of a listed helper that renders
    with no table; and a read beside the memory table that names the record table there,
    unlisted or listed with another table. The reads that name their table, spelled out,
    as a module constant of their own or an imported one, are not, nor is the listed
    caller, nor the read listed with the record table it names."""
    tables = label_reads.parse(
        "server.memory.domain.example_tables", "tables.py", 'MEMORY = "loom.memory"\n'
    )
    source = """
from server.core import label_scope
from server.memory.domain.example_tables import MEMORY

_SQL = "SELECT 1 FROM loom.memory FINAL WHERE org = {org:String} AND /*label*/"
_TABLE = "loom.memory"

async def rows(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns])

async def empty(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table="")

async def spread(org, ns, params, **kw):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], **kw)

async def chunks(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table="loom.memory_chunks")

async def passed_on(org, ns, params, table):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table=table)

async def computed(org, ns, params, name):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table=f"loom.{name}")

def vectors(label, params):
    return "SELECT 1 FROM loom.memory_embeddings WHERE " + label_scope.key_sql(label, params)

async def heads(args, org, ns):
    where = await label_scope.where_pg(args, org=org, targets=[ns], table="loom.memory_current")
    return "SELECT 1 FROM loom.memory_current WHERE " + where

def _condition(label, params):
    return label_scope.namespaces_sql(label, params)

def listed_caller(label, params):
    return "SELECT 1 FROM loom.memory FINAL WHERE " + _condition(label, params)

def new_caller(label, params):
    return "SELECT memory_id FROM loom.memory FINAL WHERE " + _condition(label, params)

async def named(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table="loom.memory")

async def by_constant(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table=_TABLE)

async def by_import(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table=MEMORY)

async def pg_heads(args, org, ns):
    where = await label_scope.where_pg(args, org=org, targets=[ns], table="loom.memory")
    return "SELECT 1 FROM loom.memory_current WHERE " + where

_BESIDE = (
    "SELECT 1 FROM loom.memory_records WHERE /*label*/ AND (namespace, memory_key) IN"
    " (SELECT namespace, memory_key FROM loom.memory FINAL WHERE /*writers*/)"
)

def beside_unlisted(label, params):
    names = label_scope.key_sql(label, params, table="loom.memory")
    sql = _BESIDE.replace("/*writers*/", names)
    return label_scope.fill(sql, label, params, table="loom.memory_records")

def beside_listed(label, params):
    names = label_scope.key_sql(label, params, table="loom.memory")
    sql = _BESIDE.replace("/*writers*/", names)
    return label_scope.fill(sql, label, params, table="loom.memory_records")

def beside_listed_otherwise(label, params):
    names = label_scope.key_sql(label, params, table="loom.memory")
    sql = _BESIDE.replace("/*writers*/", names)
    return label_scope.fill(sql, label, params, table="loom.memory_records")
"""
    module = label_reads.parse("server.memory.store.example", "example.py", source)
    ex = "server.memory.store.example"
    beside = {
        f"{ex}:beside_listed": "loom.memory_records",
        f"{ex}:beside_listed_otherwise": "loom.memory_record_versions",
    }
    listed = {f"{ex}:_condition for {ex}:listed_caller"}
    found = _unnamed(census([module, tables], beside), listed)
    assert found == [
        f"example.py:12 {ex}:empty",
        f"example.py:15 {ex}:spread",
        f"example.py:18 {ex}:chunks",
        f"example.py:21 {ex}:passed_on",
        f"example.py:24 {ex}:computed",
        f"example.py:27 {ex}:vectors",
        f"example.py:30 {ex}:heads",
        f"example.py:34 {ex}:_condition for {ex}:new_caller",
        f"example.py:63 {ex}:beside_unlisted",
        f"example.py:73 {ex}:beside_listed_otherwise",
        f"example.py:9 {ex}:rows",
    ]


def test_every_listed_read_still_names_no_table(
    memory_reads: dict[str, list[tuple[str, str]]],
) -> None:
    """Fails on an entry of NO_TABLE, or a helper and caller of HELPERS_NO_TABLE or
    PASSED, that no longer renders a condition naming no table: a converted, renamed or
    deleted function, or a caller that no longer calls the helper, leaves the list."""
    unnamed = {key for key, calls in memory_reads.items() if not all(n for _, n in calls)}
    assert sorted(LISTED - unnamed) == []


def test_every_read_beside_still_names_its_table(
    memory_reads: dict[str, list[tuple[str, str]]],
) -> None:
    """Fails on an entry of BESIDE whose read no longer names its listed table: a converted,
    renamed or deleted read, or one that dropped its condition there, leaves the list."""
    for key in BESIDE:
        assert any(named == "beside" for _, named in memory_reads.get(key, [])), key


def test_the_census_sees_the_reads_that_name_the_table(
    memory_reads: dict[str, list[tuple[str, str]]],
) -> None:
    """Fails when the census no longer finds one of the converted reads, or finds it
    naming no table: a scan that stopped seeing them would pass in silence."""
    for key in NAMED:
        assert memory_reads.get(key), key
        assert all(named for _, named in memory_reads[key]), key
