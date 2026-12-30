"""The migration runner's step that keeps the last part of a quorum insert on a replicated
table readable after a delete empties it.

ClickHouse's Keeper names the last part that an insert with `insert_quorum_parallel = 0`
wrote to each partition, and a read with `select_sequential_consistency = 1` needs that
part, or one that covers it, on its replica. A delete that takes every row of the part
leaves an empty part, which ClickHouse removes at once by default (`remove_empty_parts`)
while Keeper still names it. Every such read of the table then fails on every replica with
code 289 (`REPLICA_IS_NOT_IN_QUORUM`), until another quorum insert into the partition. With
the setting off the empty part stays until a merge takes it in, and the reads go on.

A table partitioned by org keeps ClickHouse's default: its empty part would hold a deleted
org's name in the partition's value, with no other part to merge with. `loom.namespaces` is
one where the ClickHouse authority's migrations made it, and no such insert reaches it under
that authority. Under the Postgres authority over such a table one does. The deletion of an
org drops the org's partition of such a table when it is replicated (`BY_ORG_SQL`,
`server.erasure.store.org_scope.delete_orgs`), and a dropped partition takes the part's name
out of Keeper.

`apply` runs after the files on every run of `loom migrate`, over `TABLES`. It asks nothing
of a table that is not ReplicatedMergeTree: SharedMergeTree and a single server keep no such
name. A run that is not dry sends one `ALTER` for each table that lacks the setting or has
another setting after it, and nothing on a rerun; a dry run prints the statements. A native
backup's restore gives each table what it had in the backup first (`take_from`), and the
`loom migrate` it ends with turns the setting off again. `RESTORE` compares the settings of
a table in their order too, so the setting is kept the last one: a file that sets another on
one of these tables would otherwise leave an upgraded source and a new restore target with
the two in different orders.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from server.core.ch_names import database
from server.core.errors import caller_text

# Every table that takes an insert with `insert_quorum_parallel = 0`.
TABLES = (
    "audit_keys",
    "authority_copy",
    "code_repos",
    "label_item_sets",
    "label_removals",
    "label_sets",
    "namespaces",
    "publication_requests",
    "run_reads",
    "security_canaries",
    "storage_authority",
)
_SETTING = "remove_empty_parts"
# The setting as a table that keeps its empty parts has it.
_KEEPING = [(_SETTING, "0")]
_NAMED = re.compile(r"(\w+) = ('(?:[^'\\]|\\.)*'|[^\s,]+)")

_REPLICATED = (
    "WHERE database = {db:String} AND name IN {tables:Array(String)} "
    "AND startsWith(engine, 'Replicated')"
)
_BY_ORG = "match(partition_key, '\\\\borg\\\\b')"
# The replicated tables among the named ones that are to keep their empty parts.
KEEPING_SQL = (
    f"SELECT name, engine_full FROM system.tables {_REPLICATED} AND NOT {_BY_ORG} ORDER BY name"
)
# Those partitioned by org, which do not.
BY_ORG_SQL = f"SELECT name FROM system.tables {_REPLICATED} AND {_BY_ORG} ORDER BY name"

# The named tables, whatever their engine: a restore's, and the copies of their definitions.
DEFINITIONS_SQL = (
    "SELECT name, engine_full FROM system.tables WHERE database = {db:String} "
    "AND name IN {tables:Array(String)}"
)


async def take_from(ch: Any, copies: Mapping[str, str]) -> None:
    """Give each table of `copies` (`loom.<name>` -> the copy of its definition in a backup)
    the setting its copy has, or none: a backup taken before `apply` ran holds these tables
    without it, one taken after with it, and `RESTORE` refuses a table that differs. The
    settings the copy has after this one go after it on the table too."""
    names = {t: t.removeprefix("loom.") for t in (*copies, *copies.values())}
    rows = await ch.query_all(
        DEFINITIONS_SQL, params={"db": database(), "tables": sorted(names.values())}
    )
    held = {f"loom.{r['name']}": _settings(str(r["engine_full"])) for r in rows}
    for table, copy in copies.items():
        if changes := _changes(held.get(table, []), held.get(copy, [])):
            await ch.execute(statement(table, changes), settings={"alter_sync": 2})


def _settings(engine_full: str) -> list[tuple[str, str]]:
    """The settings an `engine_full` names, in its order, each value as written."""
    return _NAMED.findall(engine_full.partition(" SETTINGS ")[2])


def _changes(own: list[tuple[str, str]], kept: list[tuple[str, str]]) -> list[str]:
    """What an `ALTER` of a table with the settings `own` sends for this setting to stand as
    in `kept`: its value, and after it each setting of `own` that `kept` has there. An `ALTER`
    changes a setting in its place and adds a new one last, so one already there is reset
    first to move."""
    names = [name for name, _ in kept]
    if _SETTING not in names:
        return [f"RESET SETTING {_SETTING}"] if _SETTING in dict(own) else []
    tail = [s for s in kept[names.index(_SETTING) :] if s[0] == _SETTING or s in own]
    if own[-len(tail) :] == tail:
        return []
    reset = [f"RESET SETTING {name}" for name, _ in tail if name in dict(own)]
    return [*reset, *(f"MODIFY SETTING {name} = {value}" for name, value in tail)]


def statement(table: str, changes: list[str]) -> str:
    """The one `ALTER` that makes `changes` to the settings of `table` (`loom.<name>`)."""
    return f"ALTER TABLE {table} {', '.join(f'({c})' for c in changes)}"


def lacking(rows: Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    """What each table (`loom.<name>`) of `KEEPING_SQL`'s `rows` that still removes empty
    parts, or has another setting after this one, is to change."""
    changes = {f"loom.{name}": _changes(_settings(full), _KEEPING) for name, full in rows}
    return {table: c for table, c in changes.items() if c}


def pending(ch: Any) -> list[str]:
    """The `ALTER` of each table that is `lacking`."""
    rows = ch.query(KEEPING_SQL, parameters={"db": database(), "tables": list(TABLES)}).result_rows
    return [statement(table, c) for table, c in lacking(rows).items()]


def apply(ch: Any, alter_settings: Callable[[str], dict[str, int]], *, dry: bool = False) -> int:
    """0 when every replicated table of `TABLES` keeps its empty parts, after setting the
    ones that did not; 1, with a line that names the setting, when the read or an `ALTER`
    fails. `alter_settings` gives the wait settings of an `ALTER`. A `dry` run prints what
    it would send and sends nothing."""
    try:
        for stmt in pending(ch):
            if dry:
                print(f"  → would send: {stmt}")
                continue
            ch.command(stmt, settings=alter_settings(stmt))
            print(f"  ✓ {stmt}")
    except Exception as e:  # noqa: BLE001 — a failed step ends the run with a message
        logging.getLogger(__name__).error("%s not applied: %s", _SETTING, e)
        print(f"  ✗ {_SETTING} not applied: {caller_text(e)}", file=sys.stderr)
        return 1
    return 0
