"""The content leg of `loom cell move` (docs/architecture/cells.md#content-shards).

An org's documents live in content shards, databases of warehouses that are neither cell's
ClickHouse, so a move copies none of them. Before a move, each namespace of the org sits on
a pooled shard both cells register under one id (`loom content move`, `loom content shard
add --shard`) or on one of the org's dedicated shards, and each cell reaches every row by
the same ids. The move carries the org's directory rows as fenced tables, and:

- `blockers`: a namespace that is not `active`, a namespace move or a restore of the org's
  that has not ended, or a shard C2 does not hold under the same id, stops the run;
- `writers`: the org's content writer leases C1 still holds, which `apply` waits out after
  the Postgres fence: each C1 writer releases the buckets of a fenced org once its queue is
  empty, and a row whose holder stopped unheard expires;
- `attached`, then `content_directory.attach` in C2's switch: the org's dedicated shards
  and their warehouses registered at C2, each namespace one generation on, and a released
  lease row for each writer bucket;
- `take_over`: once the switch committed, each namespace's `placement` row on each of its
  shards at that generation, naming C2, so a C1 holder's head insert fails the guard;
- `leave`: at removal, an id-only `dropped` row on each of C1's pooled shards for each
  namespace on the org's dedicated shards, so a rewound C1 never issues those ids again,
  then C1's rows of those shards and its writer lease rows of the org.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from server.core import content_directory, content_placement, leases, pg_generations, rmt_carry
from server.core.content_directory import Entry, Shard
from server.settings import settings

if TYPE_CHECKING:
    from server.cli.cell_move import Cells


_WRITERS = (
    "SELECT name, holder, "
    "extract(epoch FROM now() - renewed_at - make_interval(secs => ttl_s))::float8 AS expired_s "
    "FROM loom.leases WHERE starts_with(name, $1)"
)
_OPEN_MOVES = (
    "SELECT namespace FROM loom.content_moves WHERE org = $1 AND ended_at IS NULL "
    "ORDER BY namespace"
)
_OPEN_RESTORES = (
    "SELECT org, shard FROM loom.content_restores WHERE step <> 'done' "
    "AND (org = $1 OR shard = ANY($2::bigint[])) ORDER BY shard"
)
# A whole shard's restore of one of the org's dedicated shards: org '' with its run's end,
# before which no backup of the shard is restored again (content-shards.md#restore).
_RESTORE_COLUMNS = (
    "org, run_id, shard, step, started_at, backup, backup_started_at, target, ended_at"
)
_SHARD_RESTORES = (
    f"SELECT {_RESTORE_COLUMNS} FROM loom.content_restores "
    "WHERE org = '' AND shard = ANY($1::bigint[])"
)


async def _org_id(conn: Any, org: str) -> int | None:
    found = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    return None if found is None else int(found)


def _same(c1: Shard, c2: Shard | None) -> bool:
    """Whether C2 holds shard `c1` as C1 does: the same database of the same warehouse."""
    key = (c1.kind, c1.org, c1.warehouse, c1.database)
    return c2 is not None and (c2.kind, c2.org, c2.warehouse, c2.database) == key


async def blockers(cells: Cells, org: str) -> list[str]:
    """What stops a move of `org`'s content: a namespace a move, a restore or a drop runs
    on; a namespace move or a restore of the org's that has not ended; a namespace on a
    pooled shard C2 does not hold under its id; a dedicated shard whose id or warehouse C2
    holds for another shard."""
    c1, c2 = cells.source_pg, cells.target_pg
    entries = await content_directory.org_rows(c1, org)
    found = [
        f"content namespace {org}/{e.namespace} is {e.state}: it moves once that ends"
        for e in entries
        if e.state != "active"
    ]
    found += [
        f"content namespace {org}/{r['namespace']} has a namespace move that has not ended"
        for r in await c1.fetch(_OPEN_MOVES, org)
    ]
    here = await content_directory.shards_on(c1)
    there = await content_directory.shards_on(c2)
    dedicated = sorted(s.shard for s in here.values() if s.org == org)
    found += [
        f"content shard {r['shard']} has a restore of {r['org'] or 'the shard'} that has not ended"
        for r in await c1.fetch(_OPEN_RESTORES, org, dedicated)
    ]
    for e in entries:
        for shard_id in e.shard_ids():
            shard = here.get(shard_id)
            if shard is None or shard.kind != "pooled" or _same(shard, there.get(shard_id)):
                continue
            found.append(
                f"content namespace {org}/{e.namespace} is on pooled shard {shard_id}, which "
                f"this cell does not hold under that id: `loom content move` it to a pooled "
                f"shard both cells hold, or register this one here with `loom content shard "
                f"add --shard {shard_id}`"
            )
    for shard_id in dedicated:
        other = there.get(shard_id)
        if other is not None and not _same(here[shard_id], other):
            found.append(f"content shard {shard_id} of {org!r} is another shard here")
        name = here[shard_id].warehouse
        if any(s.warehouse == name and s.org != org for s in there.values()):
            found.append(f"content warehouse {name!r} of {org!r} holds other shards here")
    return found


async def writers(conn: Any, org: str) -> list[str]:
    """The writer leases of `org`'s namespaces a process of the cell behind `conn` may still
    insert under: each row neither released nor expired past the send bound."""
    org_id = await _org_id(conn, org)
    if org_id is None:
        return []
    rows = await conn.fetch(_WRITERS, f"{content_directory.WRITER_LEASE}:{org_id}:")
    bound = rmt_carry.send_bound_s()
    return sorted(str(r["name"]) for r in rows if r["holder"] and r["expired_s"] < bound)


async def attached(cells: Cells, org: str) -> tuple[content_directory.Attached, list[Any]]:
    """What C2's switch registers of `org`'s content: its dedicated shards' and their
    warehouses' rows at C1, and those shards' whole-shard restore rows."""
    found = await content_directory.attached(cells.source_pg, org)
    restores = []
    if found.shards:
        rows = await cells.source_pg.fetch(_SHARD_RESTORES, found.shard_ids())
        restores = [tuple(r.values()) for r in rows]
    return found, restores


async def attach(
    w: content_directory.Writing, org: str, found: content_directory.Attached, restores: list[Any]
) -> None:
    """In C2's switch (9c), `w` its transaction: what `attached` read, registered here."""
    await content_directory.attach(w, org, found)
    for row in restores:
        await w.conn.execute(
            f"INSERT INTO loom.content_restores ({_RESTORE_COLUMNS}) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT (org, run_id) DO NOTHING",
            *row,
        )


def _by_shard(entries: list[Entry]) -> dict[int, list[Entry]]:
    out: dict[int, list[Entry]] = defaultdict(list)
    for e in entries:
        for shard_id in e.shard_ids():
            out[shard_id].append(e)
    return dict(out)


async def take_over(cells: Cells, org: str) -> int:
    """After C2's switch: each namespace of `org`'s `placement` row on each of its shards
    at the generation the switch gave it, naming this cell. A row already there passes, so
    a re-run finds it done; Blocked by a row at that generation or later naming another
    place. The rows written."""
    from server.cli.cell_move import Blocked

    conn = cells.target_pg
    entries = await content_directory.org_rows(conn, org)
    shards = await content_directory.shards_on(conn)
    written = 0
    for shard_id, here in sorted(_by_shard(entries).items()):
        c = await content_directory.writer_on(conn, shards[shard_id])
        found = await content_placement.rows(c, here[0].org_id, [e.ns_id for e in here])
        rows = []
        for e in here:
            mine = content_placement.placed_row(e)
            placed = found.get(e.ns_id)
            if placed == mine:
                continue
            if placed is not None and placed.generation >= e.generation:
                raise Blocked(
                    f"content shard {shard_id} holds {org}/{e.namespace} at generation "
                    f"{placed.generation}, not below generation {e.generation}, which the "
                    "switch gave it"
                )
            rows.append(mine)
        if rows:
            await content_placement.insert(c, rows)
            written += len(rows)
    return written


async def leave(cells: Cells, org: str, guard: Callable[[], Awaitable[None]]) -> int:
    """At removal, at C1: an id-only `dropped` row on each of C1's pooled shards for each
    namespace on `org`'s dedicated shards, names cleared and `cell` naming C2, where none
    holds the id yet; then, after `guard`, C1's rows of those shards, the rows of their
    warehouses no other shard names, their whole-shard restore rows and C1's writer lease
    rows of the org. A re-run finds each done. The `dropped` rows written."""
    c1 = cells.source_pg
    org_id = await _org_id(c1, org)
    if org_id is None:
        return 0
    here = await content_directory.shards_on(c1)
    dedicated = {s.shard for s in here.values() if s.org == org}
    entries = await content_directory.org_rows(cells.target_pg, org)
    leaving = [e for e in entries if dedicated & set(e.shard_ids())]
    pooled = [
        s
        for s in here.values()
        if s.kind == "pooled" and s.state != content_directory.REPLACED and leaving
    ]
    written = 0
    for shard in sorted(pooled, key=lambda s: s.shard):
        c = await content_directory.writer_on(c1, shard)
        found = await content_placement.rows(c, org_id, [e.ns_id for e in leaving])
        rows = [
            content_placement.Placed(
                e.org_id, e.ns_id, e.generation, "dropped", settings.cell_number, "", ""
            )
            for e in leaving
            if e.ns_id not in found
        ]
        if rows:
            await content_placement.insert(c, rows)
            written += len(rows)
    await guard()
    w = content_directory.Writing(c1)
    async with c1.transaction():
        detached = await content_directory.detach(w, org)
        if detached:
            await c1.execute(
                "DELETE FROM loom.content_restores WHERE org = '' AND shard = ANY($1::bigint[])",
                detached,
            )
        await leases.delete_rows(c1, f"{content_directory.WRITER_LEASE}:{org_id}:")
    if w.notices:
        # C1's processes listen on C1's Postgres.
        await pg_generations.send(w.notices, conn=c1)
    return written
