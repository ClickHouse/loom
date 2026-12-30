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
passes `table` as a table the function reads, spelled out or as a module constant; or the
function holding the call is listed in `NO_TABLE`, or in `PASSED` when its caller names
the table. An entry whose function no longer makes such a call fails the census, so the
lists only shrink. The census does not see a statement built in one function and run by
a caller that holds no `FROM` of it either (a condition handed to a store function), nor
a row filter (`admits`) applied to rows already fetched.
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
        "server.memory.store.past_time:_change_range",
        "server.memory.store.past_time:_changes",
        "server.memory.store.past_time:heads_behind",
        "server.memory.store.past_time:scope_filled",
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
        "server.memory.app.conflicts:_foreign_pinned_rows",
        "server.memory.app.conflicts:_indexed_keys",
        "server.memory.app.conflicts:_pinned_past",
        "server.memory.app.conflicts:check_against_shared",
        "server.memory.app.conflicts:nearest_peer_rows",
        "server.memory.app.update:live_rows_for_key",
        "server.memory.store.conflict_candidates:peer_candidates",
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
        "server.memory.domain.decision_filters:origin_sql",
        "server.memory.store.decision_owners:count_by_owner",
        "server.memory.store.decision_owners:open_owned_rows",
        "server.memory.store.reads:_judged",
        "server.memory.store.reads:_kind_heads",
        "server.memory.store.reads:_live_rows_where",
        "server.memory.store.reads:_newest_by_ids_sql",
        "server.memory.store.reads:_one_version_per_key",
        "server.memory.store.reads:actors_by_key",
        "server.memory.store.reads:find_related_by_entities",
        "server.memory.store.reads:heads_at_keys",
        "server.memory.store.reads:identity_tally",
        "server.memory.store.reads:live_tally",
        "server.memory.store.reads:rows_at_keys",
        "server.memory.store.reads:served_heads_holding",
        "server.memory.store.reads:whole_rows",
        "server.memory.store.records:_in_scope",
        "server.memory.store.upstream_reads:decision_lapses_since",
    }
)

# Helpers that render the condition for the table their caller hands them: the search
# legs' condition over the fact or chunk table (`table`), and its names alone over the
# embeddings, or over none for a search at another time (`fact_table`).
PASSED: frozenset[str] = frozenset(
    {
        "server.memory.domain.search_sql:names_key_sql",
        "server.memory.domain.search_sql:names_sql",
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


def _names_table(call: ast.Call, module: Module, index: dict[str, Module], reads: set[str]) -> bool:
    """Whether `call` passes `table` as one of `reads`, the tables its read reads: a string,
    or a module constant of `module` or one it imports. An empty table, a computed one and
    keywords it does not spell out (`**kw`) name none."""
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
        return text is not None and text.startswith("loom.") and text[5:] in reads
    return False


def census(modules: Iterable[Module]) -> dict[str, list[tuple[str, bool]]]:
    """Each function that renders a label condition for a read of a table of `TABLES`, by
    key: the read's own function, or a helper of it that reads no labelled table itself;
    each call's place and whether it names a table the read reads."""
    index = label_reads.analyse(modules)
    by_key: dict[tuple[str, str], list[Function]] = {}
    held: dict[int, Module] = {}
    for m in index.values():
        for fn in m.functions:
            by_key.setdefault((m.name, fn.name), []).append(fn)
            held[id(fn)] = m
    out: dict[str, set[tuple[str, bool]]] = {}
    for m in index.values():
        for fn in m.functions:
            reads = fn.tables & TABLES
            if not reads:
                continue
            # The Postgres heads render for the table they hold the heads of.
            reads |= {"memory"} if "memory_current" in reads else set()
            todo, seen = [fn], set[int]()
            while todo:
                g = todo.pop()
                if id(g) in seen:
                    continue
                seen.add(id(g))
                at = held[id(g)]
                for call in _renders(g, at):
                    named = _names_table(call, at, index, reads)
                    out.setdefault(g.key, set()).add((f"{at.path}:{call.lineno}", named))
                todo += [h for h in label_reads.callees(g, by_key) if not h.tables]
    return {key: sorted(calls) for key, calls in out.items()}


def _unnamed(reads: dict[str, list[tuple[str, bool]]]) -> list[str]:
    """The calls of `reads` that name no table, of functions `NO_TABLE` and `PASSED` do not
    list."""
    return sorted(
        f"{place} {key}"
        for key, calls in reads.items()
        if key not in NO_TABLE | PASSED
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


def test_a_read_that_names_no_table_it_reads_fails_the_census() -> None:
    """A read of `loom.memory` that fills its condition with no table, with an empty one,
    with keywords it does not spell out or with the chunks' table, a read of the vectors'
    names alone with no table, and a helper with no `FROM` that renders a read's condition
    with no table are all found; the same reads that name their table, spelled out or as a
    module constant, are not."""
    source = """
from server.core import label_scope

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

def vectors(label, params):
    return "SELECT 1 FROM loom.memory_embeddings WHERE " + label_scope.key_sql(label, params)

def _condition(label, params):
    return label_scope.namespaces_sql(label, params)

def through_helper(label, params):
    return "SELECT 1 FROM loom.memory FINAL WHERE " + _condition(label, params)

async def named(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table="loom.memory")

async def by_constant(org, ns, params):
    return await label_scope.filled(_SQL, params, org=org, targets=[ns], table=_TABLE)
"""
    module = label_reads.parse("server.memory.store.example", "example.py", source)
    found = _unnamed(census([module]))
    assert found == [
        "example.py:11 server.memory.store.example:empty",
        "example.py:14 server.memory.store.example:spread",
        "example.py:17 server.memory.store.example:chunks",
        "example.py:20 server.memory.store.example:vectors",
        "example.py:23 server.memory.store.example:_condition",
        "example.py:8 server.memory.store.example:rows",
    ]


def test_every_listed_read_still_names_no_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails on an entry of NO_TABLE or PASSED whose function no longer renders a condition
    that names no table: a converted, renamed or deleted function leaves the list."""
    unnamed = {key for key, calls in memory_reads.items() if not all(n for _, n in calls)}
    assert sorted((NO_TABLE | PASSED) - unnamed) == []


def test_the_census_sees_the_reads_that_name_the_table(
    memory_reads: dict[str, list[tuple[str, bool]]],
) -> None:
    """Fails when the census no longer finds one of the converted reads, or finds it
    naming no table: a scan that stopped seeing them would pass in silence."""
    for key in NAMED:
        assert memory_reads.get(key), key
        assert all(named for _, named in memory_reads[key]), key
