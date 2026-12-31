"""Every `label_scope` call of `server/` that renders the label condition of a read of
`loom.memory`, of its history (`loom.memory_versions`), of its Postgres heads
(`memory_current`) or of its search documents (`loom.memory_embeddings`,
`loom.memory_chunks`), or the names that condition reads, names the table it renders for
(`table="loom.memory"`, ...).

The own-row term of a label condition lets in the caller's own rows of a set read on those
rows alone (`LabelScope.own_only`) and, under per-item `own`, of a set that carries items.
It tests the table's writer column (`label_scope.OWN_ACTOR_COLUMNS`), or on a table of
search documents the writer of the memory row each is of (`label_scope.OWN_ACTOR_KEYS`),
so a call renders it only when it names its table: with no table such a read leaves those
rows out, and its names alone (`key_sql`, `read_names`) leave out a shadow read on those
rows alone. The requested versions of open publication requests render on `loom.memory`
alone, under the same rule.

A function reads one of those tables as `label_reads` finds it (the statement strings it
builds, the module strings they name, and the statements of the builders it calls,
`BUILDERS`). Each call of `where`, `where_stored`, `terms`, `fill`, `filled`,
`namespaces_sql`, `key_sql`, `read_names`, `reads_shadows`, `where_pg`, `pg_namespaces`,
`pg_key` or `pg_namespaces_with_key` in its own body, or in the body of a helper it calls
that reads no labelled table itself (a condition helper, followed through helpers it calls
in turn), passes `table` as one of those tables the function reads (`loom.memory` for a
read of its Postgres heads), spelled out or as a module constant. A read that also renders
a condition over a table with no own rows beside them names that table there only when
`BESIDE` lists the read with it: the census sees the table a call names, not the `FROM`
its places sit in, so it could not tell that table from one with own rows named in its
place, and each entry is reviewed; an entry whose read no longer names its table fails. Or
the function is listed in `NO_TABLE`, or the helper in `PASSED` with that function among
its callers when the caller names the table, so a new caller of a listed helper fails. An
entry no longer found naming no table fails the census, so the lists only shrink; an entry
whose statement `label_reads` does not resolve is listed in `UNRESOLVED` too, and checked
by its own calls. A function that renders the condition of a statement another function
runs, or judges rows another read fetched (`admits`), is listed in `HANDED` with the table
it renders for, and each of its calls names that table. The census does not see any other
such function, a helper called as a method (`self._x()`, which `label_reads.callees` never
resolves), nor a render that names another table the function reads than the one its
statement reads.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterable, Mapping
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
        "pg_key",
        "pg_namespaces_with_key",
    }
)

# The tables whose rows the condition tells the caller's own rows of, and the Postgres
# heads of `loom.memory`.
TABLES = frozenset(
    t.removeprefix("loom.") for t in (*label_scope.OWN_ACTOR_COLUMNS, *label_scope.OWN_ACTOR_KEYS)
) | {"memory_current"}

# Statement builders a caller hands the condition it renders (`label_reads.analyse`): the
# conflict check's pinned peers, over the memory rows and their vectors, its nearest
# vectors, and the review queue's keys, over the decision rows and their records, with the
# parts of it that name those tables.
BUILDERS = frozenset(
    {
        "server.memory.store.conflict_candidates:pinned_peers_sql",
        "server.memory.store.conflict_candidates:_peer_candidates_sql",
        "server.memory.store.review_queue:queue_keys_sql",
        "server.memory.store.review_queue:_other_ctes",
        "server.memory.store.review_queue:_unconfirmed_ctes",
    }
)

# The functions whose calls name no table, each with why no own row is read.
NO_TABLE: frozenset[str] = frozenset(
    {
        # The promotion check and a search at another time's legs over the shared copies
        # read the promoted copies (`loom.shared`) and their vectors, which carry no label
        # and no writer: promotion copies no labelled row, so no shadow row is read.
        "server.memory.app.conflicts:check_against_shared",
        "server.memory.store.past_time_search:shared_stored_vectors",
        "server.memory.store.past_time_search:shared_vector_leg",
        # One condition for the decision rows and their records (`loom.memory_records`),
        # which name no writer and would fail on the own-row term's column, so it is
        # rendered for neither. No own row is left out: a set read on the reader's own rows
        # alone carries items, and a decision's row and record carry none. A record is
        # stored in its namespace, with no label set or the label of its writer's row there
        # (`pg_records._WRITER_LABEL`), and a row there carries no items. A kind's or a
        # decision's row stored apart is refused: memory.set's and memory.move's, which
        # marks the row it writes a kind's (`move._renamed`), by `write.KIND_ROW_ITEMS_TEXT`
        # or `KIND_ROW_LABEL_TEXT`; a revision's or a restore's of one in the shadow
        # (`labels.refuse_kind_row_in_shadow`); and a copy's (`labels._copied_kind_row`,
        # `KIND_COPY_APART_TEXT`). So is a decision's or a record's text drawn from items
        # (`labels.refuse_drawn_from_items`).
        "server.memory.store.review_queue:queue_keys",
        # The consolidation candidates are read under per-item `none` (`Rows.NONE`), which
        # reads no row whose label carries items, the reader's own included: a summary's
        # label carries no items (`consolidate._merged_label`), so their text would reach
        # readers an item's list refuses.
        "server.memory.app.consolidate:candidates",
    }
)

# The entries of NO_TABLE whose statement `label_reads` does not resolve (built with a
# call, or of a table picked by kind): each is checked by its own calls alone (`_own_calls`).
UNRESOLVED = frozenset({"server.memory.app.consolidate:candidates"})

# Helpers that render the condition for another table than their caller's read, each with
# the reads that call it: the search legs' condition over the table their caller hands them
# (`table`), their names alone over the embeddings, which a read of the chunks takes too,
# and a decision filter's origin over the names a read of the memory rows reads, the widest
# of their tables', which a read of their vectors takes too.
PASSED: dict[str, tuple[str, ...]] = {
    "server.memory.domain.decision_filters:origin_sql": (
        "server.memory.app.retrieval.pool:_recency_backfill",
        "server.memory.app.retrieval.pool:read_set_rows",
        "server.memory.app.retrieval.search:vector_search_trace",
        "server.memory.app.retrieval.side_legs:_fetch_unmatched_candidates",
        "server.memory.app.search.sql:named_key_sql",
        "server.memory.store.past_time_search:vector_leg",
        "server.memory.store.query_spellings:spelling_rows",
    ),
    "server.memory.domain.search_sql:names_key_sql": (
        "server.memory.app.retrieval.chunks:_chunk_neighbor_sql",
        "server.memory.app.retrieval.chunks:_neighbour_parent_keys",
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
    # The active decision records render the records' condition apart from that of their
    # writers' rows in `loom.memory` (`namespaces_sql` naming that table).
    "server.memory.store.records:active_decision_records": "loom.memory_records",
    # The decision changes read the rows' history and the record versions in two
    # statements, each condition rendered for its own table; a record version names no
    # writer.
    "server.memory.store.upstream_reads:decision_changes_since": "loom.memory_record_versions",
}

# The census's keys of every listed function and of every listed helper by its caller
# (`census`).
LISTED = NO_TABLE | {
    f"{helper} for {caller}" for helper, callers in PASSED.items() for caller in callers
}

# Functions that render the condition of a statement another function runs, or judge rows
# another read fetched, with the table those rows are of: `memory.instructions` reads its
# refs by the names the locate reads and judges each located head and cited memory, a
# finding's evidence keeps the samples whose head the Postgres authority holds, a read of
# the past judges the version that decides a key and today's Postgres heads, the upstream
# ladder judges each version it lists and each Postgres head beside it, and a labelled
# output's cited memories are read by heads a store read runs (`declassify.heads`).
HANDED: dict[str, str] = {
    "server.memory.app.finding_evidence:keys_held": "loom.memory",
    "server.memory.app.instructions_plan:read_refs": "loom.memory",
    "server.memory.app.instructions_plan:forget_unreadable": "loom.memory",
    "server.memory.app.instructions_plan:read_heads": "loom.memory",
    "server.memory.app.instructions_plan:read_moved": "loom.memory",
    "server.memory.app.labelled_list:_memory_heads": "loom.memory",
    "server.memory.app.past_time:judge": "loom.memory_versions",
    "server.memory.store.past_time:rows_today": "loom.memory",
    "server.memory.store.upstream_reads:_ladder": "loom.memory_versions",
    "server.memory.store.upstream_reads:pg_head_versions": "loom.memory",
}

# Reads that name the table, which the census must keep seeing, one or more of each call
# and table: `where` (the ask precedent's evidence, a key's lineage, the ask's vector
# lookups, the ask's identity predicate for its reader, a key's history), `terms` (the
# ask's chunk lookup), `fill` (the conflict peers' ids, the pinned peers' filler, a window's
# changes, the curator's printed lengths), `filled` (the curator's queue, the vectors'
# entity spellings, a key's `high` versions, a key's versions at a time, the heads the
# history lacks, the repository keys `memory.instructions` locates), `namespaces_sql` and
# `key_sql` (memory.inspect, the mentor's indexed writes, the record history start's
# writers, a hit's and a lesson's code link heads), `read_names` (a snapshot under
# Postgres), `where_pg` and `pg_namespaces` (the Postgres heads by key), and
# `pg_namespaces_with_key` (the Postgres heads by exact key and at a kind's keys).
NAMED = (
    "server.memory.store.ask_precedents:evidence_for",
    "server.memory.app.ask.identity:memory_identity_where for server.memory.app.ask.reader:_trusted_in_pool",
    "server.memory.store.code_links:_held_heads_condition"
    " for server.memory.store.code_links:heads_by_identity",
    "server.memory.store.code_links:_held_heads_condition"
    " for server.memory.store.code_links:served_heads",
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
    "server.memory.store.pg_memory:_key_heads",
    "server.memory.store.pg_memory:readable_key_heads",
    "server.memory.store.history:list_history",
    "server.memory.store.reads:high_memory_ids",
    "server.memory.store.conflict_candidates:fill_pinned_peers"
    " for server.memory.app.conflicts:_pinned_past",
    "server.memory.store.past_time:scope_filled for server.memory.store.past_time:versions_at",
    "server.memory.store.past_time:_changes",
    "server.memory.store.past_time:heads_behind",
    "server.memory.store.instructions:locate_repo_keys",
    "server.memory.store.record_query:_hidden_by_writer",
)


def _renders(fn: Function, module: Module, renders: frozenset[str] = RENDERS) -> list[ast.Call]:
    """The `label_scope` calls of `renders` in `fn`'s own body, not in a function nested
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
        if name in renders and target.endswith("label_scope"):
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


def _names_table(
    call: ast.Call, module: Module, index: dict[str, Module], reads: Collection[str]
) -> bool:
    """Whether `call` passes `table` as one of `reads` (`_named_table`)."""
    table = _named_table(call, module, index)
    return bool(table) and table[5:] in reads


def census(
    modules: Iterable[Module],
    builders: Collection[str] = BUILDERS,
    beside: Mapping[str, str] = BESIDE,
) -> dict[str, list[tuple[str, str]]]:
    """Each function that renders a label condition for a read of a table of `TABLES`, by
    key: the read's own function (`module:function`), or a helper of it that reads no
    labelled table itself, by the read that calls it (`helper for function`); each call's
    place and what it names, through `builders` too: `table` for a table of `TABLES` the
    read reads, `beside` for the table `beside` lists the read with, when the read reads
    it, and '' otherwise."""
    index = label_reads.analyse(modules, builders)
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


def handed(modules: Iterable[Module]) -> dict[str, list[tuple[str, bool]]]:
    """Each function of `HANDED` found among `modules`, by key: each `label_scope` call of
    `RENDERS` or `admits` in its own body, its place and whether it names the table the
    function's entry names."""
    index = label_reads.analyse(modules)
    out: dict[str, list[tuple[str, bool]]] = {}
    for m in index.values():
        for fn in m.functions:
            if fn.key not in HANDED:
                continue
            table = HANDED[fn.key].removeprefix("loom.")
            out[fn.key] = sorted(
                (f"{m.path}:{call.lineno}", _names_table(call, m, index, {table}))
                for call in _renders(fn, m, RENDERS | {"admits"})
            )
    return out


def _own_calls(keys: Collection[str]) -> dict[str, list[tuple[str, bool]]]:
    """Each function of `keys` found among the server's modules, by key: each call of
    `RENDERS` in its own body, its place and whether it names a labelled table at all."""
    modules = label_reads.server_modules(ROOT)
    index = label_reads.analyse(modules)
    tables = {t.removeprefix("loom.") for t in label_scope.OWN_ACTOR_COLUMNS} | {
        t.removeprefix("loom.") for t in label_scope.OWN_ACTOR_KEYS
    }
    return {
        fn.key: sorted(
            (f"{m.path}:{call.lineno}", _names_table(call, m, index, tables))
            for call in _renders(fn, m)
        )
        for m in index.values()
        for fn in m.functions
        if fn.key in keys
    }


def _unnamed(
    reads: Mapping[str, list[tuple[str, str]]] | Mapping[str, list[tuple[str, bool]]],
    listed: Iterable[str] = LISTED,
) -> list[str]:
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
    """Fails when a function reads `loom.memory`, its history, its Postgres heads or its
    search documents with a label condition, or the names it reads, that names no table and
    is not listed in NO_TABLE: under that condition the caller's own rows of a set read on
    those rows alone are never read."""
    assert _unnamed(memory_reads) == [], (
        'pass the table the condition is rendered for (table="loom.memory", '
        '"loom.memory_versions", "loom.memory_embeddings", "loom.memory_chunks"), with '
        "requested=False "
        "(label_scope.without_requested for a scope) for a read that reports on the "
        "namespace, searches, or reads beside an answer"
    )


def test_a_read_that_names_no_table_it_reads_fails_the_census() -> None:
    """Each read that names no table it reads is found: a `filled` with no table, an empty
    one, keywords it does not spell out, the chunks' table, a parameter or a computed name;
    the vectors' names alone with no table; a Postgres read of the heads that names their
    own table, which names no writer column; a new caller of a listed helper that renders
    with no table; a read of the memory rows and the records that renders the records'
    condition with no table; a read beside the memory table that names the record table
    there, unlisted or listed with another table; and a caller of a builder that renders
    with no table. The reads that name their table, spelled out, as a module constant of
    their own or an imported one, are not, nor is the listed caller, the read listed with
    the record table it names, nor the caller of a builder that names it."""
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

_RECORDS = (
    "SELECT 1 FROM loom.memory_records WHERE /*label*/ AND (k) IN"
    " (SELECT k FROM loom.memory WHERE /*rows_label*/)"
)

def records_unnamed(scope, params):
    rows = label_scope.namespaces_sql(scope, params, table="loom.memory")
    return label_scope.fill(_RECORDS.replace("/*rows_label*/", rows), scope, params)

def records_named(scope, params):
    rows = label_scope.namespaces_sql(scope, params, table="loom.memory")
    sql = _RECORDS.replace("/*rows_label*/", rows)
    return label_scope.fill(sql, scope, params, table="loom.memory_records")

def peers_sql(condition):
    return "SELECT 1 FROM loom.memory WHERE " + condition

def builder_unnamed(scope, params):
    return peers_sql(label_scope.namespaces_sql(scope, params))

def builder_named(scope, params):
    return peers_sql(label_scope.namespaces_sql(scope, params, table="loom.memory"))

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
        f"{ex}:records_named": "loom.memory_records",
        f"{ex}:beside_listed": "loom.memory_records",
        f"{ex}:beside_listed_otherwise": "loom.memory_record_versions",
    }
    found = _unnamed(
        census([module, tables], builders={f"{ex}:peers_sql"}, beside=beside),
        listed={f"{ex}:_condition for {ex}:listed_caller"},
    )
    assert found == [
        f"example.py:12 {ex}:empty",
        f"example.py:15 {ex}:spread",
        f"example.py:18 {ex}:chunks",
        f"example.py:21 {ex}:passed_on",
        f"example.py:24 {ex}:computed",
        f"example.py:27 {ex}:vectors",
        f"example.py:30 {ex}:heads",
        f"example.py:34 {ex}:_condition for {ex}:new_caller",
        f"example.py:62 {ex}:records_unnamed",
        f"example.py:73 {ex}:builder_unnamed",
        f"example.py:86 {ex}:beside_unlisted",
        f"example.py:9 {ex}:rows",
        f"example.py:96 {ex}:beside_listed_otherwise",
    ]


def test_every_listed_read_still_names_no_table(
    memory_reads: dict[str, list[tuple[str, str]]],
) -> None:
    """Fails on an entry of NO_TABLE, or a helper and caller of PASSED, that no longer
    renders a condition naming no table: a converted, renamed or deleted function, or a
    caller that no longer calls the helper, leaves the list."""
    unnamed = {key for key, calls in memory_reads.items() if not all(n for _, n in calls)}
    unresolved = _own_calls(UNRESOLVED)
    unnamed |= {key for key, calls in unresolved.items() if not all(n for _, n in calls)}
    assert sorted(LISTED - unnamed) == []
    assert not UNRESOLVED & set(memory_reads), "the census resolves it: drop it from UNRESOLVED"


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


def test_every_handed_render_names_its_table() -> None:
    """Fails when a function of `HANDED` is no longer found, or renders a condition or
    judges a row (`admits`) without naming the table its rows are of."""
    found = handed(label_reads.server_modules(ROOT))
    assert sorted(found) == sorted(HANDED)
    assert {
        key: [place for place, named in calls if not named] for key, calls in found.items()
    } == {key: [] for key in HANDED}
    assert all(found.values())


def test_the_history_of_a_table_that_names_its_writer_names_it_too() -> None:
    """A read of the history beside its head (`memory.history`, a read at another time)
    renders the own-row term as a read of the head does. Fails when the history of a table
    of `OWN_ACTOR_COLUMNS` does not name its writer by the same column."""
    for history, head in label_scope.LABELLED_HISTORY.items():
        if head in label_scope.OWN_ACTOR_COLUMNS:
            assert (
                label_scope.OWN_ACTOR_COLUMNS.get(history) == (label_scope.OWN_ACTOR_COLUMNS[head])
            ), history
