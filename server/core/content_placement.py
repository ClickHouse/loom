"""The `placement` rows of the content shards (docs/architecture/content-directory.md).

Each content shard holds one `placement` row per namespace it serves or served, by
(org_id, ns_id): the generation and state the shard holds it at, the cell whose Postgres
holds its directory row, and its names. A reader checks its directory entry against the
row: a namespace that moved (`draining`, `dropped`, or a newer generation) answers
`moved`, and the reader drops its org's cached entries, reads the directory again and
retries once; a second `moved` refuses the read (503), never answering empty.

Every statement here reads or writes the shard's database on its warehouse's inserting
member, with the condition cache off and under sequential consistency: what it reads
decides what a read may serve.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.core import ch, content_directory
from server.core.content_directory import Entry, NamespaceNotPlaced, Resolution, ShardRefused
from server.core.errors import BackendUnavailableError
from server.settings import settings

PLACEMENT_STATES = ("active", "draining", "restoring", "dropping", "dropped")
# Answers `moved`: the reader's entry no longer names where the namespace is.
MOVED = frozenset({"draining", "dropped"})

_COLUMNS = "org_id, ns_id, generation, state, cell, org, namespace"
_ROWS = (
    f"SELECT {_COLUMNS} FROM placement FINAL "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns_ids:Array(UInt64)}"
)
# Any row, whatever its state or org, of ids a placement would issue: a rewound sequence
# draws ids a shard already holds, `dropped` ones included.
_HELD = (
    "SELECT count() AS n FROM placement "
    "WHERE ns_id IN {ns_ids:Array(UInt64)} OR org_id = {org_id:UInt64}"
)
# A head insert's condition: the namespace's row is `active` at the writer's generation.
ADMITS = (
    "(SELECT count() FROM placement FINAL WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND state = 'active' AND generation = {generation:UInt64}) = 1"
)


def statement_settings() -> dict[str, Any]:
    return {**ch.decision_settings(), "select_sequential_consistency": 1}


@dataclass(frozen=True)
class Placed:
    """A `placement` row. Org deletion and a move's drop clear `org` and `namespace`."""

    org_id: int
    ns_id: int
    generation: int
    state: str
    cell: int
    org: str
    namespace: str

    def as_row(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "ns_id": self.ns_id,
            "generation": self.generation,
            "state": self.state,
            "cell": self.cell,
            "org": self.org,
            "namespace": self.namespace,
        }


def _placed(row: Mapping[str, Any]) -> Placed:
    return Placed(
        int(row["org_id"]),
        int(row["ns_id"]),
        int(row["generation"]),
        str(row["state"]),
        int(row["cell"]),
        str(row["org"]),
        str(row["namespace"]),
    )


def placed_row(entry: Entry, state: str = "active", generation: int | None = None) -> Placed:
    """The row `entry` is placed by: this cell's, at the entry's generation by default."""
    return Placed(
        entry.org_id,
        entry.ns_id,
        entry.generation if generation is None else generation,
        state,
        settings.cell_number,
        entry.org,
        entry.namespace,
    )


# -- routing ------------------------------------------------------------------------------


def route(
    shard: content_directory.Shard, warehouse: content_directory.Warehouse
) -> tuple[str, int, str]:
    """Where a shard's statements and inserts go: its database on its warehouse's
    inserting member, as (host, port, database)."""
    host, port = content_directory.endpoint(warehouse.inserting())
    return host, port, shard.database


async def client(shard_id: int) -> ch.ContentShardClient:
    """The connected client of shard `shard_id`."""
    shard = await content_directory.shard(shard_id)
    warehouse = await content_directory.warehouse(shard.warehouse)
    return await ch.content_shard_client(*route(shard, warehouse))


# -- statements ---------------------------------------------------------------------------


async def rows(c: Any, org_id: int, ns_ids: Sequence[int]) -> dict[int, Placed]:
    """The latest `placement` row of each of `ns_ids` of `org_id` the shard holds."""
    found = await c.query_all(
        _ROWS, {"org_id": org_id, "ns_ids": list(ns_ids)}, settings=statement_settings()
    )
    return {p.ns_id: p for p in map(_placed, found)}


async def held(c: Any, org_id: int, ns_ids: Sequence[int]) -> bool:
    """Whether the shard holds a row of any of `ns_ids`, or of `org_id` (0 for none)."""
    found = await c.query_all(
        _HELD, {"org_id": org_id, "ns_ids": list(ns_ids)}, settings=statement_settings()
    )
    return bool(found and int(found[0]["n"]))


async def insert(c: Any, placed: Iterable[Placed]) -> None:
    await c.insert("placement", [p.as_row() for p in placed], settings=statement_settings())


async def admits(c: Any, entry: Entry) -> bool:
    """Whether a writer holding `entry` may insert a head row: the namespace's row is
    `active` at the entry's generation. A head insert carries `ADMITS` in its own
    statement; this is the same condition, read alone."""
    found = await c.query_all(
        f"SELECT {ADMITS} AS ok",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "generation": entry.generation},
        settings=statement_settings(),
    )
    return bool(found and int(found[0]["ok"]))


async def holds(shard: content_directory.Shard, org_id: int, ns_ids: Sequence[int]) -> bool:
    """`place`'s check, on the shard it chose."""
    warehouse = await content_directory.warehouse(shard.warehouse)
    return await held(await ch.content_shard_client(*route(shard, warehouse)), org_id, ns_ids)


async def insert_placement(entries: Iterable[Entry]) -> None:
    """Insert the `active` row of each new entry on the shards it names."""
    by_shard: dict[int, list[Placed]] = {}
    for entry in entries:
        for shard_id in entry.shard_ids():
            by_shard.setdefault(shard_id, []).append(placed_row(entry))
    for shard_id, placed in by_shard.items():
        await insert(await client(shard_id), placed)


# -- the reader's rule --------------------------------------------------------------------

READ = "read"
EMPTY = "empty"
LEFT_OUT = "left_out"
DROPPING = "dropping"
MOVED_ANSWER = "moved"


def verdict(entry: Entry, found: Placed | None) -> str:
    """What a read of `entry` does with the shard's row `found`: `read` it, answer it
    `empty` (never written), leave it out and name it (`left_out`, a shard being restored),
    leave its id out (`dropping`, an erasure under way: the directory may hold a fresh id),
    or `moved`. A missing row past the first generation raises NamespaceNotPlaced."""
    if found is None:
        if entry.generation == 1:
            return EMPTY
        raise NamespaceNotPlaced("a content shard has no placement row for its namespace")
    if found.state == "dropping":
        return DROPPING
    if found.state == "restoring":
        return LEFT_OUT
    if found.state in MOVED or found.generation > entry.generation:
        return MOVED_ANSWER
    return READ


@dataclass(frozen=True)
class Served:
    """A checked read: the entries to read from their shards, the namespaces left out and
    named in `coverage`, and the names that answer empty."""

    placed: Mapping[str, Entry]
    left_out: tuple[str, ...] = ()
    empty: tuple[str, ...] = ()

    def coverage(self, leg: str = "knowledge") -> Any:
        return Resolution(self.placed, self.left_out).coverage(leg)


async def _found(placed: Mapping[str, Entry]) -> dict[str, Placed | None]:
    by_shard: dict[tuple[int, int], list[Entry]] = {}
    for entry in placed.values():
        for shard_id in entry.shard_ids():
            by_shard.setdefault((shard_id, entry.org_id), []).append(entry)
    found: dict[str, Placed | None] = {name: None for name in placed}
    for (shard_id, org_id), entries in by_shard.items():
        read = await rows(await client(shard_id), org_id, [e.ns_id for e in entries])
        for e in entries:
            # A namespace spread over shards: its newest row decides.
            row = read.get(e.ns_id)
            seen = found[e.namespace]
            if seen is None or (row is not None and row.generation > seen.generation):
                found[e.namespace] = row
    return found


async def served(org: str, namespaces: Sequence[str]) -> Served:
    """Resolve `namespaces` of `org` and check each against its shards' `placement` rows,
    re-reading the directory once on `moved` or on a dropping id."""
    last = False
    while True:
        resolution = await content_directory.resolve(org, namespaces)
        found = await _found(resolution.placed)
        placed: dict[str, Entry] = {}
        left_out = list(resolution.left_out)
        empty: list[str] = []
        again = False
        for name, entry in resolution.placed.items():
            answer = verdict(entry, found[name])
            if answer == READ:
                placed[name] = entry
            elif answer == LEFT_OUT:
                left_out.append(name)
            elif answer == EMPTY or (answer == DROPPING and last):
                # A dropping id read twice: its erasure has not given the name a fresh id
                # yet, and nothing of the old one is served.
                empty.append(name)
            elif not last:
                again = True
            else:
                raise BackendUnavailableError(
                    "a namespace moved during the read; retry",
                    reason="namespace_moved",
                    retry_after_s=1,
                )
        if not again:
            return Served(placed, tuple(sorted(left_out)), tuple(sorted(empty)))
        content_directory.forget(org)
        last = True


# -- a move's or a restore's target -------------------------------------------------------


def check_target(entry: Entry, found: Placed | None, cell: int | None = None) -> None:
    """Refuse a move's or a restore's target shard whose row `found` holds `entry`'s ids
    under another org or cell, or as an id-only `dropped` row other than the one this
    namespace left there on moving away (its `cell` names the namespace's cell)."""
    if found is None:
        return
    cell = settings.cell_number if cell is None else cell
    if found.cell != cell:
        raise ShardRefused("the target shard holds this namespace's ids for another cell")
    if found.state == "dropped" and not found.org and not found.namespace:
        return
    if (found.org, found.namespace) != (entry.org, entry.namespace):
        raise ShardRefused("the target shard holds this namespace's ids under another name")


async def check_target_shard(shard_id: int, entry: Entry) -> None:
    """`check_target` against shard `shard_id`'s row: a move and both restores call it."""
    shard = await content_directory.shard(shard_id)
    content_directory.check_shard_for(shard, entry.org)
    found = await rows(await client(shard_id), entry.org_id, [entry.ns_id])
    check_target(entry, found.get(entry.ns_id))
