"""Static guard for ClickHouse mutation callsites in server code."""

from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from pathlib import Path
from typing import NamedTuple

import pytest

from server.erasure.store.mutations import LIGHTWEIGHT_PURGE_TABLES
from tests.unit._table_mentions import module_strings
from tests.unit.schema_ddl import ddl, tables
from tests.unit.sql_strings import Literal, literals

_MUTATION_RE = re.compile(
    r"ALTER\s+TABLE\s+loom\.(?P<table>[A-Za-z_]+)\s+"
    r"(?P<operation>UPDATE|DELETE|DROP\s+PARTITION)\b",
    re.MULTILINE,
)

# Every statically visible ALTER UPDATE/DELETE/DROP PARTITION in server/*.py must be
# listed here and explained in docs/architecture/clickhouse.md ("Deletes and
# mutations"). This count-based guard keeps
# the inventory honest without trying to parse Python string concatenation.
_EXPECTED_MUTATIONS = Counter(
    {
        # An offline restore clears every raw crawl version's approval, so no restored
        # history reactivates delegated source authority; a root-secret reseal rewrites
        # every raw version's sealed approval, so no old part keeps the retired seal.
        ("server/knowledge/store/sources.py", "knowledge_sources", "UPDATE"): 2,
        # The contradiction repair's edge close, end_edges, which ends a dropped fact's
        # edge with its triples (only when no live row keeps the pair), and the undo of
        # a close's own ends (reopen_closed_by).
        ("server/memory/app/projections.py", "entity_edges", "UPDATE"): 3,
        # One folded UPDATE per table per write (close_triples serves
        # both the deterministic repair and the LLM judgement), and
        # reopen_triples, which undoes a follow's close for a triple a row
        # written meanwhile holds (rare: only in that race), and end_triples_now,
        # which ends now a dropped fact that ends later (only when one does).
        ("server/memory/app/projections.py", "entity_triples", "UPDATE"): 3,
        # In-place retries and refusal termination never copy an erased transcript.
        ("server/memory/app/extraction_queue.py", "memory_extraction_queue", "UPDATE"): 2,
        # The first boot under the Postgres authority empties the queue once its open
        # requests are jobs, not waited for: no path of that authority reads it.
        ("server/memory/app/extraction_queue.py", "memory_extraction_queue", "DELETE"): 1,
        ("server/memory/store/blacklist.py", "blacklist", "UPDATE"): 1,
        # conflicts.allowlist_remove's tombstone, under the ClickHouse authority alone: under
        # the Postgres authority the remove deletes the Postgres row and sends no mutation.
        ("server/memory/store/conflicts.py", "conflict_allowlist", "UPDATE"): 1,
        # ClickHouse-only: conversation.compact's tombstone_messages. Under the Postgres
        # authority a tombstone is a head, and a save or an unsave of an embedding row a
        # version row (mark_message_saved and unsave_message name their table through a
        # variable, which this inventory does not match).
        ("server/knowledge/store/conversations.py", "conversations", "UPDATE"): 1,
        # ClickHouse-only: conversation.undo_import tombstones one page of an import batch per
        # call (<=10 threads, keys in one bound parameter) and waits, so the next page's read
        # does not return it again.
        ("server/knowledge/store/conversation_batches.py", "conversations", "UPDATE"): 1,
        # The first boot under the Postgres authority empties the uploads table once
        # its unexpired rows are in Postgres, not waited for: no path of that authority
        # reads it.
        ("server/knowledge/store/ingestions.py", "knowledge_uploads", "DELETE"): 1,
        # tombstone_by_id writes a versioned row + embeddings cascade, not an
        # ALTER UPDATE.
        # Task inbox plane: the lease table is KeeperMap, so
        # these address a Keeper znode (a compare-and-swap under strict mode
        # and the terminal-state key drop), not a MergeTree part; the third UPDATE moves
        # an idle row at an older fence to a reopen's fence, and the fourth gives a
        # row back idle (a claim that backs out, the lease reconcile); the second DELETE
        # is the reconcile's, guarded on the holder and fence it read.
        ("server/tasks/store/repo.py", "task_leases", "UPDATE"): 4,
        ("server/tasks/store/repo.py", "task_leases", "DELETE"): 2,
        # run.complete drops a run id claim, also a KeeperMap key (the erasure saga's
        # drop goes through erasure.store.mutations.run_keeper_delete).
        ("server/tasks/store/runs.py", "agent_run_claims", "DELETE"): 1,
        # KeeperMap keys only (elsewhere an end is a row): a projection's end drops its
        # slot key, a begin clears a slot a dead process left, and a graph write raises
        # its namespace's write key (a version-checked UPDATE).
        ("server/memory/store/graph_projections.py", "graph_projections", "DELETE"): 2,
        ("server/memory/store/graph_projections.py", "graph_projections", "UPDATE"): 1,
        # The leader's hourly sweep of the slot keys of projections that died.
        ("server/core/leases.py", "graph_projections", "DELETE"): 1,
        # Control state's KeeperMap compare-and-set (`UPDATE`) and delete (`DELETE`): KeeperMap
        # keys, never a MergeTree part.
        ("server/core/control_state.py", "control_state", "UPDATE"): 1,
        ("server/core/control_state.py", "control_state", "DELETE"): 1,
        # The leader's sweep, every ten minutes, of the heartbeat keys of processes gone an hour:
        # KeeperMap keys, not a MergeTree part.
        ("server/core/instances.py", "instances", "DELETE"): 1,
        # Sign-in state, a KeeperMap key per pending login: a compare-and-swap on the key's
        # value under strict mode, its drop when the login ends, the sweep of expired keys,
        # and the drop of the keys the copy into Postgres moved.
        ("server/auth/claims.py", "oauth_signin_state", "UPDATE"): 1,
        ("server/auth/claims.py", "oauth_signin_state", "DELETE"): 3,
        # An upstream budget, a KeeperMap key under the ClickHouse authority: a strict-mode
        # compare-and-set on the fencing token the writer read, a Keeper write and no part.
        ("server/core/upstream_budget.py", "upstream_budgets_km", "UPDATE"): 1,
        # Conditional Keeper key recovery, only after a kernel death proof and
        # a server-side quiescence check; not a MergeTree data mutation.
        # memory.redact scrubs the named historical version and the profile
        # versions built from it in one statement per table, on loom.memory and
        # on the append-only mirror (ALTER UPDATE does not flow through
        # memory_versions_mv); `loom restore-carry apply` clears what it clears
        # beside the value on a restored head whose value the store's head serves.
        ("server/memory/store/redaction.py", "memory", "UPDATE"): 2,
        ("server/memory/store/redaction.py", "memory_versions", "UPDATE"): 2,
        # a deleted code link's suggestion, a rewrite of the redacted text
        ("server/memory/store/redaction.py", "memory_code_links", "UPDATE"): 1,
        # a shared copy promoted from the key that holds the redacted text
        ("server/memory/store/redaction.py", "shared", "UPDATE"): 1,
        # ... and the same version in the history of shared copies, which the view
        # fills from inserts alone
        ("server/memory/store/redaction.py", "shared_versions", "UPDATE"): 1,
        # memory.redact deletes the older suggestion versions that hold a redacted row's
        # text, waited for: a decided suggestion's earlier pending versions keep it.
        ("server/memory/store/link_suggestions.py", "memory_suggestions", "DELETE"): 1,
        # Historical definition redaction scrubs every private candidate version,
        # including status copies; a replacement row leaves the copied text in history.
        ("server/memory/store/learnings.py", "learnings_queue", "UPDATE"): 1,
        # Under the Postgres authority a speaker erasure's finish replaces the note of a
        # removal request the first boot copied in its frozen versions too, before its head:
        # no later version is written there to take their place. Rare, waited for.
        ("server/knowledge/store/reports.py", "knowledge_reports", "UPDATE"): 1,
        # Under the Postgres authority a redaction of a correction the first boot copied
        # rewrites its frozen versions too, before its head, for the same reason. Rare,
        # waited for.
        ("server/knowledge/store/corrections.py", "corrections", "UPDATE"): 1,
        # Expiry sweep `demote`: clears expires_at and lowers
        # confidence on the key's embedding rows in place — the same mirror
        # memory.touch performs; the memory-table side is a version row.
        # memory.apply label / demote: tags or confidence
        # mirrored onto the key's embedding rows; the memory-table side is a
        # version row. One helper, one UPDATE statement, ALTER fallback inline.
        # The repair's operator queue, narrow by failure id: one UPDATE resolves, one
        # abandons a failure no retry can repair, one carries a failed replay's closes.
        ("server/memory/app/projection_failures.py", "memory_projection_failures", "UPDATE"): 3,
        # The first boot under the Postgres authority deletes the table's rows once its
        # active and abandoned failures are jobs, but for those of an unfinished erasure,
        # which its step deletes; not waited for: no path of that authority reads them.
        ("server/memory/app/projection_failures.py", "memory_projection_failures", "DELETE"): 1,
        # The first boot under the Postgres authority empties the outbox and its attempts
        # once the events not delivered are jobs, not waited for: no path of that
        # authority reads either.
        ("server/memory/store/webhooks.py", "memory_webhook_outbox", "DELETE"): 1,
        ("server/memory/store/webhooks.py", "memory_webhook_attempts", "DELETE"): 1,
        # The first boot under the Postgres authority empties the watch table once its
        # undelivered watches are in Postgres, not waited for: no path of that authority
        # reads it.
        ("server/code/store/coverage_watches.py", "code_coverage_watches", "DELETE"): 1,
        # A row's edge links, by link and by the values of rows with the entities each
        # keeps: after the write's response, in the sensitivity sweep and in the replay
        # of an owed drop, where `ops.projection_failures.retry` waits for it in its
        # request. The table carries the `by_fact` projection, so the delete is a
        # mutation and not a lightweight delete
        # (test_no_lightweight_delete_names_a_table_that_carries_a_projection).
        ("server/memory/store/edge_row_links.py", "entity_edge_rows", "DELETE"): 2,
        # The one-time identity pass deletes the link rows it re-derived under another
        # name, once their replacements are inserted: a full mutation, waited for on every
        # replica, at most one per table per pass and none while one is unfinished.
        ("server/memory/store/entity_repair.py", "entity_edge_rows", "DELETE"): 1,
        ("server/memory/store/entity_repair.py", "entity_triple_rows", "DELETE"): 1,
        # The decision purge (server/memory/app/decision_purge.py) deletes its rows of the
        # tables that carry a projection: each sent once per group of 500 keys, or once per
        # call for the rows a derived purge's groups of every writer left, only for what the
        # table holds of them and while it runs no mutation, never waited on; the history's
        # only for rows none of whose ids an entity table holds.
        ("server/memory/store/decision_purge.py", "memory_versions", "DELETE"): 1,
        ("server/memory/store/decision_purge.py", "entity_edge_rows", "DELETE"): 1,
        ("server/memory/store/decision_purge.py", "entity_triple_rows", "DELETE"): 1,
        # skill.delete removes text an administrator asked to remove; not waited on.
        ("server/identity/store/skills.py", "skills", "DELETE"): 1,
        # Not a mutation: an erasure drops whole partitions of the index table, because
        # ClickHouse stops searching the graph of a part that holds a deleted row. The
        # drop is done when the statement returns; nothing waits on system.mutations.
        ("server/erasure/store/steps_index_vectors.py", "chunk_vectors", "DROP PARTITION"): 1,
        # The same for the memory index table.
        ("server/erasure/store/steps_index_vectors.py", "memory_vectors", "DROP PARTITION"): 1,
        # Not a mutation: under the Postgres authority the upgrade's copy drops the refresh
        # grants' partition once Postgres holds them, metadata only.
        ("server/auth/oauth_store.py", "oauth_state", "DROP PARTITION"): 1,
        # Not a mutation: the governance journal drainer drops a day of the outbox once the
        # journal holds each of its rows, metadata only.
        ("server/core/store/governance_outbox.py", "governance_outbox", "DROP PARTITION"): 1,
    }
)


# A ClickHouse lightweight update: `UPDATE <table> SET` with no ALTER. A statement is
# Postgres's when it carries a Postgres placeholder, or when its module is a Postgres
# store (a pg_ or _pg file, or one that imports the Postgres client `server.core.pg`)
# and it carries no ClickHouse placeholder; every other match is ClickHouse's.
_LIGHTWEIGHT_UPDATE_RE = re.compile(r"(?<![\w.])UPDATE\s+(?:loom\.\w+|\{[^{}]*\})\s+SET\b")
_PG_PLACEHOLDER = re.compile(r"\$\d|\$\{")
_CH_PLACEHOLDER = re.compile(r"\{\w+:[A-Z][\w()]*\}")
_PG_MODULE = re.compile(
    r"^\s*(?:from server\.core(?:\.pg\b| import [^\n]*\bpg\b)|import asyncpg)", re.M
)

# Every ClickHouse lightweight UPDATE in server/*.py, with its reason. None goes on a
# governance or sync path: a change there writes a new version row or a tombstone.
_EXPECTED_LIGHTWEIGHT_UPDATES = Counter(
    {
        # The retention restamp rewrites the retention stamp columns of rows already
        # stored, partition by partition; no request waits on it, and it touches no
        # content or vector.
        ("server/erasure/store/retention_restamp.py", "lightweight_update"): 1,
    }
)
_LIGHTWEIGHT_UPDATE_HELPER = "server/erasure/store/retention_restamp.py"
_LIGHTWEIGHT_UPDATE_CALLERS = {"server/erasure/workers/retention_restamp.py"}


def lightweight_updates(path: Path, text: str) -> Counter[tuple[str, str]]:
    """(path, enclosing function) of each ClickHouse lightweight UPDATE string in the
    module, docstrings left out."""
    if "UPDATE" not in text:
        return Counter()  # every match spells the word out
    pg_module = (
        path.name.startswith("pg_") or path.stem.endswith("_pg") or bool(_PG_MODULE.search(text))
    )
    out: Counter[tuple[str, str]] = Counter()
    for literal in literals(ast.parse(text)):
        sql = literal.text
        if not _LIGHTWEIGHT_UPDATE_RE.search(sql) or _PG_PLACEHOLDER.search(sql):
            continue
        if pg_module and not _CH_PLACEHOLDER.search(sql):
            continue
        out[(path.as_posix(), literal.function)] += 1
    return out


def test_clickhouse_lightweight_updates_are_classified() -> None:
    """Fails on a ClickHouse lightweight UPDATE under server/ that is not listed in
    `_EXPECTED_LIGHTWEIGHT_UPDATES`, or on a listed one that is gone."""
    observed: Counter[tuple[str, str]] = Counter()
    for path in sorted(Path("server").rglob("*.py")):
        observed += lightweight_updates(path, path.read_text())
    assert observed == _EXPECTED_LIGHTWEIGHT_UPDATES


def test_only_the_retention_restamp_calls_the_lightweight_update_helper() -> None:
    callers = {
        path.as_posix()
        for path in Path("server").rglob("*.py")
        if re.search(r"\blightweight_update\(", path.read_text())
        and path.as_posix() != _LIGHTWEIGHT_UPDATE_HELPER
    }
    assert callers == _LIGHTWEIGHT_UPDATE_CALLERS


def test_the_update_scan_tells_the_two_stores_apart() -> None:
    """Fails when a ClickHouse UPDATE goes unseen or a Postgres one is counted. A
    ClickHouse UPDATE with no placeholder in a Postgres module is read as Postgres's; a
    module that imports another `pg_` helper than the client is no Postgres store."""
    ch = 'await ch.execute(f"UPDATE {table} SET x = 1 WHERE org = {{org:String}}")'
    pg_param = 'await conn.execute("UPDATE loom.t SET x = $1 WHERE org = $2", a, b)'
    pg_module = 'from server.core import pg\nawait conn.execute("UPDATE loom.t SET x = now()")'
    helper = 'from server.core import pg_registry\nawait ch.execute(f"UPDATE {t} SET {s} WHERE 1")'
    mixed = (
        "from server.core import pg\n"
        'await ch.execute("UPDATE loom.t SET x = 1 WHERE org = {org:String}")'
    )
    alter = 'await ch.execute("ALTER TABLE loom.t UPDATE x = 1 WHERE 1")'
    documented = 'def f():\n    """Sends UPDATE loom.t SET x = 1."""\n'
    assert lightweight_updates(Path("a.py"), f"async def f():\n    {ch}\n") == Counter(
        {("a.py", "f"): 1}
    )
    assert not lightweight_updates(Path("b.py"), f"async def f():\n    {pg_param}\n")
    assert not lightweight_updates(Path("c.py"), pg_module)
    assert len(lightweight_updates(Path("g.py"), helper)) == 1
    assert not lightweight_updates(Path("pg_c.py"), 'q = "UPDATE loom.t SET x = now()"')
    assert len(lightweight_updates(Path("d.py"), mixed)) == 1
    assert not lightweight_updates(Path("e.py"), alter)
    assert not lightweight_updates(Path("f.py"), documented)


def test_clickhouse_mutation_inventory_is_classified() -> None:
    """New server-side CH mutations must be consciously classified."""

    root = Path("server")
    observed: Counter[tuple[str, str, str]] = Counter()
    for path in root.rglob("*.py"):
        rel = path.as_posix()
        text = path.read_text()
        for match in _MUTATION_RE.finditer(text):
            observed[(rel, match.group("table"), match.group("operation"))] += 1

    assert observed == _EXPECTED_MUTATIONS


_LIGHTWEIGHT_DELETE_RE = re.compile(r"\bDELETE\s+FROM\b\s*")
# A target that names its table: `loom.<table>` written out, or a replacement field
# holding a constant that is `loom.<table>` (`{TABLE}`, `{module.TABLE}`) or, after a
# written `loom.`, the table alone (`loom.{NAME}`). A target that goes on into another
# field (`{BASE}{suffix}`) names none.
_DELETE_TARGET_RE = re.compile(
    r"loom\.(?P<table>\w+)(?![\w{])|(?P<prefix>loom\.)?\{(?P<field>\w+(?:\.\w+)?)\}(?![\w{])"
)
_PROJECTION_RE = re.compile(r"^\s+PROJECTION \w+$", re.MULTILINE)


# The nodes that bind the name they carry in `name`.
_NAMED_BINDINGS = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.ExceptHandler,
    ast.MatchAs,
    ast.MatchStar,
)


class _Bindings(NamedTuple):
    """What a module binds its names to, read once per module: `strings`, its module-level
    string constants; `imports`, each name an import binds, with every (module, the name
    imported from it, or "" for the module itself) it is bound to; `others`, how many times
    anything else binds each name (an assignment, a parameter, a loop variable, a `def`,
    a `class`, an `except … as`, a `match` capture)."""

    strings: dict[str, str]
    imports: dict[str, set[tuple[str, str]]]
    others: Counter[str]


def _bindings(tree: ast.Module) -> _Bindings:
    imports: dict[str, set[tuple[str, str]]] = {}
    others: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports.setdefault(alias.asname or alias.name, set()).add(
                    (node.module or "", alias.name)
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # `import a.b as c` binds `c` to `a.b`; `import a.b` binds `a` to `a`.
                bound = alias.asname or alias.name.partition(".")[0]
                source = alias.name if alias.asname else bound
                imports.setdefault(bound, set()).add((source, ""))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            others[node.id] += 1
        elif isinstance(node, ast.arg):
            others[node.arg] += 1
        elif isinstance(node, _NAMED_BINDINGS) and node.name:
            others[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:  # `case {**NAME}`
            others[node.rest] += 1
    return _Bindings(module_strings(tree), imports, others)


@functools.cache
def _server_bindings(module: str) -> _Bindings | None:
    """The bindings of a server module or package; None for no such file."""
    path = Path(*module.split("."))
    for file in (path.with_suffix(".py"), path / "__init__.py"):
        if file.is_file():
            return _bindings(ast.parse(file.read_text()))
    return None


def _bound_constant(bindings: _Bindings, name: str) -> str | None:
    """The string a module's `bindings` bind `name` (`NAME` or `module.NAME`) to: a
    module-level constant it assigns, annotated or not, or one it imports from a server
    module, followed to the module that assigns it. None for any other name, and for one
    the module also binds another way (`_Bindings.others`, a second import, a star import),
    which may name another table where the statement reads it."""
    head, _, attr = name.partition(".")
    if "*" in bindings.imports:  # `from x import *` may bind any name
        return None
    sources = bindings.imports.get(head, set())
    others = bindings.others[head]
    if not attr and head in bindings.strings and others == 1 and not sources:
        return bindings.strings[head]
    if len(sources) != 1 or others:
        return None
    [(source, imported)] = sources
    if imported and attr:  # `from server.x import y`, then `y.NAME`
        source = f"{source}.{imported}"
    elif imported:  # `from server.x import NAME`
        attr = imported
    # else `import server.x as y`, then `y.NAME`
    if not source.startswith("server.") or not attr:
        return None
    found = _server_bindings(source)
    return _bound_constant(found, attr) if found else None


def _delete_table(bindings: _Bindings, literal: Literal, start: int) -> str | None:
    """The `loom` table the `DELETE FROM` target at `start` of `literal` names; None when
    the scan cannot tell (a parameter, a loop variable, a statement put together at run
    time, a `{name}` that is no replacement field of its f-string, which a later `.format`
    may fill)."""
    match = _DELETE_TARGET_RE.match(literal.text, start)
    if match is None:
        return None
    if match["table"]:
        return match["table"]
    if match.start("field") - 1 not in literal.field_starts:
        return None
    value = _bound_constant(bindings, match["field"])
    named = re.fullmatch(r"loom\.(\w+)", (match["prefix"] or "") + value) if value else None
    return named[1] if named else None


def lightweight_deletes(text: str) -> list[tuple[str, str | None]]:
    """(enclosing function, table) of each `DELETE FROM` string in a module's code,
    docstrings and comments left out, with its table as `_delete_table` names it. A
    statement with a Postgres placeholder is Postgres's and left out."""
    tree = ast.parse(text)
    bindings = _bindings(tree)
    return [
        (literal.function, _delete_table(bindings, literal, match.end()))
        for literal in literals(tree)
        if not _PG_PLACEHOLDER.search(literal.text)
        for match in _LIGHTWEIGHT_DELETE_RE.finditer(literal.text)
    ]


@functools.cache
def _server_deletes() -> tuple[tuple[str, str, str | None], ...]:
    """(path, enclosing function, table) of each `DELETE FROM` under server/."""
    found: list[tuple[str, str, str | None]] = []
    for path in sorted(Path("server").rglob("*.py")):
        text = path.read_text()
        if "DELETE" in text:  # a match spells DELETE whole, even in a statement over literals
            found += [(path.as_posix(), *site) for site in lightweight_deletes(text)]
    return tuple(found)


# Every table whose dump declares a projection; `_UNRESOLVED_LIGHTWEIGHT_DELETES` says when
# one joins.
_PROJECTED = frozenset(
    {
        "code_call_sites_unresolved",
        "code_edges",
        "entity_canonical_map",
        "entity_edge_rows",
        "entity_triple_rows",
        "erasure_requests",
        "memory_usage_totals",
        "memory_versions",
        "sql_access",
        "sso_links",
    }
)


# Every `DELETE FROM` under server/ whose table the scan cannot name, by module and
# function, with why. The scan does not see the tables these reach: what a caller passes
# to a helper among them or to a function that passes it on to one (`delete_counted`),
# and what a loop among them walks (`decision_purge._AFTER_GRAPH`). None of those tables
# may be `_PROJECTED`: check that before listing a site, adding a call or a list entry,
# or adding a table to `_PROJECTED`.
_UNRESOLVED_LIGHTWEIGHT_DELETES = Counter(
    {
        # Postgres statements with no placeholder of their own: a cell's own state tables,
        # the authority copy's batch delete, and the follower tables of a memory delete.
        ("server/cli/cell_control.py", "clear_state"): 1,
        ("server/core/authority_copy.py", "_batch_sql"): 1,
        ("server/memory/domain/pg_followers.py", "delete_followers_sql"): 1,
        # A migration statement's prefix tests: they send nothing.
        ("server/core/schema/migrate.py", "_mutates"): 1,
        ("server/core/schema/migrate.py", "_sync_settings"): 1,
        ("server/core/schema/migrate_mutations.py", "matches"): 1,
        ("server/core/schema/migrate_mutations.py", "is_whole"): 1,
        # Helpers that delete from the table their caller passes: the erasure's lightweight
        # delete (its steps pass their own tables; the mutation runner picks it only for
        # `LIGHTWEIGHT_PURGE_TABLES`, checked below), the tombstone purge of the code
        # links and the document tables, the code link sweep, the counted delete of the
        # shared copies and their vectors, the re-embed's old-model rows, and an unsave,
        # which deletes only from `loom.conversations`.
        ("server/erasure/store/mutations.py", "run_lightweight_delete"): 1,
        ("server/core/tombstone_purge.py", "purge_tombstones"): 1,
        ("server/memory/store/code_links.py", "_drop_unlinkable"): 1,
        ("server/memory/store/code_links.py", "_drop_unlinkable_pg"): 1,
        ("server/memory/store/pg_shared.py", "_delete_counted"): 1,
        ("server/memory/app/reembed.py", "delete_off_model"): 1,
        ("server/knowledge/store/conversations.py", "unsave_message"): 1,
        # Loops over tables their module lists: a document purge's revision tables (in a
        # slice and in a revision purge) and whole-address tables, and the tables of its
        # retracted links and their partners; both receipt stores; a source's controls,
        # changes and kept items.
        ("server/knowledge/store/document_purge.py", "_purge_slice"): 2,
        ("server/knowledge/store/document_purge.py", "purge_revisions"): 1,
        ("server/knowledge/store/document_purge.py", "_purge_retracted"): 1,
        ("server/memory/store/read_receipts.py", "delete_for_source"): 1,
        ("server/memory/store/read_receipts.py", "delete_for_addresses"): 1,
        ("server/knowledge/store/source_controls.py", "delete_namespaces"): 1,
        # The decision purge's lightweight deletes, by its table lists; the tables that
        # carry a projection take its mutations (`decision_purge.MUTATION_TABLES`).
        ("server/memory/store/decision_purge.py", "delete_rows"): 1,
        ("server/memory/store/decision_purge.py", "delete_graph"): 1,
        ("server/memory/store/decision_purge.py", "delete_links"): 1,
        ("server/memory/store/decision_purge.py", "delete_after_graph"): 1,
        ("server/memory/store/decision_purge.py", "delete_derived"): 1,
        ("server/memory/store/decision_purge.py", "delete_key_derived"): 2,
    }
)


def test_no_lightweight_delete_names_a_table_that_carries_a_projection() -> None:
    # A lightweight delete keeps the rows in their part behind a mask, and ClickHouse
    # 26.4 builds the projection of a masked part with the masked rows in it: a read
    # ClickHouse answers from the projection then returns deleted rows. Fails when a
    # statement under server/ sends `DELETE FROM` to a table whose dump declares a
    # projection, named in the statement or through a constant (`_bound_constant`), when
    # `LIGHTWEIGHT_PURGE_TABLES` names one, or when the tables that carry one differ from
    # `_PROJECTED`. Such a table is deleted from with `ALTER TABLE … DELETE`, which
    # rewrites the part and its projection without the rows.
    projected = {table for table in tables() if _PROJECTION_RE.search(ddl(table))}
    deletes = _server_deletes()
    assert any(table for _, _, table in deletes), "the scan named no table"
    assert sorted(site for site in deletes if site[2] in projected) == []
    assert sorted(projected & {t.removeprefix("loom.") for t in LIGHTWEIGHT_PURGE_TABLES}) == []
    assert projected == _PROJECTED, (
        "a projection changed: recheck the tables the sites of "
        "_UNRESOLVED_LIGHTWEIGHT_DELETES reach, then update _PROJECTED"
    )


def test_every_lightweight_delete_names_its_table_or_is_listed() -> None:
    """Fails on a `DELETE FROM` under server/ whose table the scan cannot name and that
    `_UNRESOLVED_LIGHTWEIGHT_DELETES` does not list, or on a listed one that is gone:
    the projection check above passes such a statement unseen."""
    unresolved = Counter(
        (path, function) for path, function, table in _server_deletes() if not table
    )
    assert unresolved == _UNRESOLVED_LIGHTWEIGHT_DELETES


def test_the_scan_names_the_table_of_a_module_constant() -> None:
    # Most store modules name their table in a constant, often an annotated one or one
    # they import (the next test). Fails when the scan reads such a name as no table,
    # which would take each such delete out of the projection check and onto the listing
    # test. The scan reads neither the docstring nor the comment of `drop`.
    header = (
        "from typing import Final\n\n"
        'TABLE = "loom.entity_edge_rows"\n'
        'TRIPLES: Final = "loom.entity_triple_rows"\n'
        'BARE: Final = "skills"\n\n\n'
        "async def drop(ch, conn, table):\n"
        '    """Sends DELETE FROM loom.memory_versions, as a docstring says."""\n'
        "    # DELETE FROM loom.memory_versions in a comment\n"
    )
    cases: list[tuple[str, str | None]] = [
        ('f"DELETE FROM {TABLE} WHERE org = {{org:String}}"', "entity_edge_rows"),
        ('f"DELETE FROM {TRIPLES} WHERE 1"', "entity_triple_rows"),
        ('f"DELETE FROM loom.{BARE} WHERE 1"', "skills"),
        ('"DELETE FROM loom.skills WHERE org = {org:String}"', "skills"),
        ('"DELETE FROM {TABLE} WHERE 1"', None),  # not an f-string: a `.format` fills it
        # an escaped brace is no field, even beside a field of the same name
        ('f"DELETE FROM {{TABLE}} WHERE id IN (SELECT id FROM {TABLE})"', None),
        ('f"DELETE FROM {BARE} WHERE 1"', None),  # no `loom.` before it or in it
        ('f"DELETE FROM loom.skills_{table} WHERE 1"', None),  # a table that goes on
        ('f"DELETE FROM loom.{BARE}{table} WHERE 1"', None),  # runs into another field
        ('f"DELETE FROM {table} WHERE 1"', None),  # a parameter
        ('"DELETE FROM " + table', None),  # put together at run time
    ]
    for statement, table in cases:
        module = header + f"    await ch.execute({statement})\n"
        assert lightweight_deletes(module) == [("drop", table)], statement
    postgres = header + '    await conn.execute(f"DELETE FROM {table} WHERE org = $1")\n'
    assert lightweight_deletes(postgres) == []


def test_the_scan_follows_a_constant_another_module_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The scan follows an import to the server module that assigns the constant, read
    # from these files: a package that re-exports it from its `__init__.py`, a name
    # imported under another name, a module imported from its package or by its path. A
    # module that assigns the name twice gives no table to the module importing it.
    (tmp_path / "server" / "reexported").mkdir(parents=True)
    (tmp_path / "server" / "reexported" / "__init__.py").write_text(
        "from server.reexported_from import TABLE\n"
    )
    (tmp_path / "server" / "reexported" / "marks.py").write_text('TABLE = "loom.skills"\n')
    (tmp_path / "server" / "reexported_from.py").write_text(
        'TABLE: Final = "loom.entity_edge_rows"\n'
    )
    (tmp_path / "server" / "twice.py").write_text('TABLE = "loom.skills"\nTABLE = "loom.memory"\n')
    cases: list[tuple[str, str, str | None]] = [
        ("from server.reexported import TABLE", "{TABLE}", "entity_edge_rows"),
        ("from server.reexported_from import TABLE as ENDS", "{ENDS}", "entity_edge_rows"),
        ("from server.reexported import marks", "{marks.TABLE}", "skills"),
        ("import server.reexported.marks as m", "{m.TABLE}", "skills"),
        ("from server.twice import TABLE", "{TABLE}", None),
    ]
    monkeypatch.chdir(tmp_path)
    _server_bindings.cache_clear()
    try:
        for imports, target, table in cases:
            module = f'{imports}\nQUERY = f"DELETE FROM {target} WHERE 1"\n'
            assert lightweight_deletes(module) == [("", table)], imports
    finally:
        _server_bindings.cache_clear()  # its entries are the files under tmp_path


def test_the_scan_reads_a_shadowed_or_unfollowed_name_as_no_table() -> None:
    # A second binding may name another table where the statement reads it: a second
    # assignment of the module's constant, one in a function that shadows it (an import,
    # a parameter, a loop variable, an `except … as`, a `match` capture, a `def`, a
    # `class`), a second import of the name or a star import. A relative import is not
    # followed.
    shadowed = 'TABLE = "loom.skills"\n'
    for module in (
        shadowed + 'TABLE = "loom.entity_edge_rows"\ndef f():\n',
        shadowed + "def f():\n    from server.core.unconfirmed import TABLE\n",
        shadowed + "def f():\n    import TABLE.sub\n",  # binds `TABLE`
        shadowed + "def f(TABLE):\n",
        shadowed + "def f(names):\n    for TABLE in names:\n        pass\n",
        shadowed + "def f():\n    try:\n        pass\n    except OSError as TABLE:\n        pass\n",
        shadowed + "def f(row):\n    match row:\n        case {**TABLE}:\n            pass\n",
        shadowed + "def f(row):\n    match row:\n        case [*TABLE]:\n            pass\n",
        shadowed + "def f(row):\n    match row:\n        case (TABLE, _):\n            pass\n",
        shadowed + "def f():\n    def TABLE():\n        pass\n",
        shadowed + "def f():\n    class TABLE:\n        pass\n",
        "from server.core.unconfirmed import TABLE\n"
        "def f():\n    from server.knowledge.domain.link_checks import TABLE\n",
        shadowed + "from server.core.unconfirmed import *\ndef f():\n",
        "from .unconfirmed import TABLE\ndef f():\n",
    ):
        statement = module + '    return f"DELETE FROM {TABLE}"\n'
        assert lightweight_deletes(statement) == [("f", None)], module


# The modules that erase, remove, retain or redact what a writer stored: a change there
# deletes a row or writes a new version, never rewrites a row in place.
GOVERNANCE_PATHS = (
    "server/erasure/",
    "server/knowledge/app/source_governance.py",
    "server/knowledge/app/document_removals.py",
    "server/knowledge/store/document_removals.py",
    "server/storage/retention_overrides.py",
    "server/memory/store/redaction.py",
)


def test_governance_adds_no_in_place_path() -> None:
    """Fails on a lightweight UPDATE or an ALTER mutation added on a governance path: the
    retention restamp's stamp rewrite, the redaction's scrubs and the index partitions an
    erasure drops are the only ones."""
    paths = sorted(
        path
        for path in Path("server").rglob("*.py")
        if path.as_posix().startswith(GOVERNANCE_PATHS)
    )
    assert {p.as_posix() for p in paths} >= set(GOVERNANCE_PATHS[1:])
    updates: Counter[tuple[str, str]] = Counter()
    mutations: Counter[tuple[str, str, str]] = Counter()
    for path in paths:
        text = path.read_text()
        updates += lightweight_updates(path, text)
        for match in _MUTATION_RE.finditer(text):
            mutations[(path.as_posix(), match["table"], match["operation"])] += 1
    assert updates == Counter(
        {("server/erasure/store/retention_restamp.py", "lightweight_update"): 1}
    )
    assert mutations == Counter(
        {
            **dict.fromkeys(
                (
                    ("server/memory/store/redaction.py", table, "UPDATE")
                    for table in ("memory_code_links", "shared", "shared_versions")
                ),
                1,
            ),
            # and what `loom restore-carry apply` clears beside a value the store serves
            ("server/memory/store/redaction.py", "memory", "UPDATE"): 2,
            ("server/memory/store/redaction.py", "memory_versions", "UPDATE"): 2,
            ("server/erasure/store/steps_index_vectors.py", "chunk_vectors", "DROP PARTITION"): 1,
            ("server/erasure/store/steps_index_vectors.py", "memory_vectors", "DROP PARTITION"): 1,
        }
    )


_FOLD_RE = re.compile(r"ALTER\s+TABLE\s+\S+\s+APPLY\s+PATCHES\b")


def test_only_the_patch_parts_module_folds_patches() -> None:
    """A fold of patch parts is a mutation of every part a patch changes: one statement,
    `patch_parts.fold`, which the fold worker and `loom backup` share."""
    folds = Counter(
        path.as_posix()
        for path in Path("server").rglob("*.py")
        for literal in literals(ast.parse(path.read_text()))
        if _FOLD_RE.search(literal.text)
    )
    assert folds == Counter({"server/core/patch_parts.py": 1})
