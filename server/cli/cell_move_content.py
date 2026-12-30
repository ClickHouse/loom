"""The content leg of `loom cell move` (docs/architecture/cells.md#content-shards).

An org's documents live in content shards, databases of warehouses that are neither cell's
ClickHouse, so a move copies none of them. Before `plan`, the operator registers at C2,
under the id C1 holds it by, each pooled shard the org's namespaces sit on and each of the
org's dedicated shards (`loom content shard add --shard`), and C2 backs each up; each cell
then reaches every row by the same ids. The move carries the org's directory rows as fenced
tables, and:

- `blockers`: a namespace that is not `active`, a namespace move or a restore of the org's
  that has not ended, a shard C2 does not hold under the same id or holds `replaced`, one C2
  has no complete backup of since C1's last restore of it, or an org id C2 holds for another
  org, stops the run;
- `writers`: the org's content writer leases C1 still holds, which `apply` waits out after
  the Postgres fence: each C1 writer releases the buckets of a fenced org once its queue is
  empty, and a row whose holder stopped unheard expires;
- `take_over`: once C2's switch moved each namespace one generation on
  (`content_directory.next_generation`), each namespace's `placement` row on each of its
  shards at that generation, naming C2, so a C1 holder's head insert fails the guard;
- `leave`: at removal, an id-only `dropped` row on each of C1's pooled shards for each
  namespace of the org that has no row there, so a rewound C1 never issues those ids again;
  then C1's rows of the org's dedicated shards and its writer lease rows of the org, and
  C1's backups of those shards, which no C1 process reaches again.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from server.cli import cell_move as move
from server.cli import cell_move_copy
from server.core import content_directory, content_placement, leases, pg_generations, rmt_carry
from server.core.content_directory import REPLACED, Entry, Shard
from server.knowledge.app import content_backups
from server.knowledge.store import content_restores
from server.settings import settings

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
_OTHER_ORG = "SELECT org FROM loom.content_orgs WHERE org_id = $1 AND org <> $2"
_CLOUD = "SELECT warehouse FROM loom.content_warehouses WHERE cloud_service <> ''"


async def _org_id(conn: Any, org: str) -> int | None:
    found = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    return None if found is None else int(found)


def _held(mine: Shard, theirs: Shard | None) -> bool:
    """Whether C2's row `theirs` holds C1's shard `mine`: the same database of the same
    warehouse, not replaced by a restore there."""
    key = (mine.kind, mine.org, mine.warehouse, mine.database)
    return (
        theirs is not None
        and theirs.state != REPLACED
        and (theirs.kind, theirs.org, theirs.warehouse, theirs.database) == key
    )


def _not_held(org: str, shard: Shard, theirs: Shard | None, names: list[str]) -> str:
    on = f"content shard {shard.shard} of {org!r}"
    if names:
        on += f" (namespaces {', '.join(names)})"
    if theirs is not None and theirs.state == REPLACED:
        return f"{on} is replaced here by a restore"
    if theirs is not None:
        return f"{on} is another shard here"
    dedicated = f" --dedicated --org {org}" if shard.kind == "dedicated" else ""
    add = (
        f"`loom content shard add --warehouse {shard.warehouse} --database {shard.database}"
        f"{dedicated} --shard {shard.shard}`"
    )
    if dedicated:
        return f"{on} is not registered here: register it with {add}"
    return (
        f"{on} is not registered here: register it with {add}, or `loom content move` its "
        "namespaces to a pooled shard both cells hold"
    )


async def blockers(cells: move.Cells, org: str) -> list[str]:
    """What stops a move of `org`'s content: a namespace a move, a restore or a drop runs
    on; a namespace move or a restore of the org's that has not ended; a shard of the org's
    content that C2 does not hold as C1 does, under its id, or has no complete backup of
    since C1's last restore of it ended; a dedicated warehouse C2 holds other shards in; an
    org id C2 holds for another org."""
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
    names: dict[int, list[str]] = {s: [] for s in dedicated if here[s].state != REPLACED}
    for e in entries:
        for shard_id in e.shard_ids():
            names.setdefault(shard_id, []).append(e.namespace)
    held = []
    for shard_id, on in sorted(names.items()):
        theirs = there.get(shard_id)
        if _held(here[shard_id], theirs):
            held.append(here[shard_id])
        else:
            found.append(_not_held(org, here[shard_id], theirs, on))
    for name in sorted({here[s].warehouse for s in dedicated}):
        if any(s.warehouse == name and s.org != org for s in there.values()):
            found.append(f"content warehouse {name!r} of {org!r} holds other shards here")
    found += await _unbacked(cells, held)
    if (org_id := await _org_id(c1, org)) is not None:
        found += [
            f"content org id {org_id} of {org!r} is {r['org']!r}'s here"
            for r in await c2.fetch(_OTHER_ORG, org_id, org)
        ]
    return found


async def _unbacked(cells: move.Cells, shards: list[Shard]) -> list[str]:
    """Each of `shards` that C2 backs up itself (its warehouse names no ClickHouse Cloud
    service there) with no complete backup started after C1's last restore of it ended: a
    restore of it at C2 has nothing to start from."""
    clouds = {r["warehouse"] for r in await cells.target_pg.fetch(_CLOUD)}
    ours = [s for s in shards if s.warehouse not in clouds]
    if not ours:
        return []
    ended = (await content_restores.restores(cells.source_pg)).ended
    found = []
    for s in ours:
        since = ended.get(s.shard)
        if not await content_backups.backed_up_since(s.shard, since):
            after = " since its last restore at the source ended" if since else ""
            found.append(
                f"content shard {s.shard} has no complete backup here{after}: run this again "
                "once this cell's content backups have taken one"
            )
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


def _by_shard(entries: list[Entry]) -> dict[int, list[Entry]]:
    out: dict[int, list[Entry]] = defaultdict(list)
    for e in entries:
        for shard_id in e.shard_ids():
            out[shard_id].append(e)
    return dict(out)


async def take_over(cells: move.Cells, org: str) -> int:
    """After C2's switch: each namespace of `org`'s `placement` row on each of its shards
    at the generation the switch gave it, naming this cell. A row already there passes, so
    a re-run finds it done; Blocked by a row at that generation or later naming another
    place. The rows written."""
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
                raise move.Blocked(
                    f"content shard {shard_id} holds {org}/{e.namespace} at generation "
                    f"{placed.generation}, not below generation {e.generation}, which the "
                    "switch gave it"
                )
            rows.append(mine)
        if rows:
            await content_placement.insert(c, rows)
            written += len(rows)
    return written


async def leave(
    cells: move.Cells, the: cell_move_copy.Move, guard: Callable[[], Awaitable[None]]
) -> int:
    """At removal, at C1: an id-only `dropped` row on each of C1's pooled shards for each
    namespace of the org with no row there, names cleared and `cell` naming C2; then, after
    `guard`, C1's rows of the org's dedicated shards, the rows of their warehouses no other
    shard names, their whole-shard restore rows and C1's writer lease rows of the org, and
    C1's backups of those shards. A re-run finds each done. The `dropped` rows written."""
    c1, org = cells.source_pg, the.org
    written = await _leave_ids(cells, await content_directory.org_rows(cells.target_pg, org))
    await guard()
    mine = [s for s in (await content_directory.shards_on(c1)).values() if s.org == org]
    # C1 backs up no replaced shard: their backups go at once, while C1 still names them.
    await _forget_backups(cells, [s for s in mine if s.state == REPLACED])
    org_id = await _org_id(c1, org)
    w = content_directory.Writing(c1)
    async with c1.transaction():
        # C1's row of the org is `moved` under this move, whose fence is on until removal
        # ends: the fence lets the move's own session delete the org's rows.
        await cell_move_copy.as_move(c1, the)
        detached = await content_directory.detach(w, org)
        if detached:
            await content_restores.forget_shards(c1, detached)
        if org_id is not None:
            await leases.delete_rows(c1, f"{content_directory.WRITER_LEASE}:{org_id}:")
    if w.notices:
        # C1's processes listen on C1's Postgres.
        await pg_generations.send(w.notices, conn=c1)
    there = await content_directory.shards_on(cells.target_pg)
    await _forget_backups(cells, [s for s in there.values() if s.org == org], detached=True)
    return written


async def _leave_ids(cells: move.Cells, entries: list[Entry]) -> int:
    """An id-only `dropped` row, names cleared and `cell` naming C2, on each of C1's pooled
    shards for each of `entries` that has no row there. The rows written."""
    if not entries:
        return 0
    c1 = cells.source_pg
    shards = await content_directory.shards_on(c1)
    pooled = [s for _, s in sorted(shards.items()) if s.kind == "pooled" and s.state != REPLACED]
    written = 0
    for shard in pooled:
        c = await content_directory.writer_on(c1, shard)
        found = await content_placement.rows(c, entries[0].org_id, [e.ns_id for e in entries])
        rows = [
            content_placement.Placed(
                e.org_id, e.ns_id, e.generation, "dropped", settings.cell_number, "", ""
            )
            for e in entries
            if e.ns_id not in found
        ]
        if rows:
            await content_placement.insert(c, rows)
            written += len(rows)
    return written


async def _forget_backups(
    cells: move.Cells, shards: Iterable[Shard], *, detached: bool = False
) -> None:
    """Delete C1's backups of `shards` at C1's destination, which no C1 process deletes
    since C1 no longer holds them. For shards just `detached` from C1, a C1 process stops
    reaching one within C1's stale bound, and a look that reached it before then holds the
    shard's backup lease while it may start a backup: Blocked while one of C1's looks or
    backups of it runs."""
    url = cells.source.content_backup_destination
    shards = list(shards)
    if not url or not shards:
        return
    cell = cells.source.cell_number
    if detached:
        await asyncio.sleep(cells.source.acl_watermark_max_stale_seconds)
    for shard in shards:
        if detached and await _backing_up(cells, shard):
            raise move.Blocked(
                f"the source cell is backing up content shard {shard.shard}: run this again "
                "once that backup has ended"
            )
        await content_backups.forget_cell(url, cell, shard.shard)


async def _backing_up(cells: move.Cells, shard: Shard) -> bool:
    """Whether a look of C1 holds `shard`'s backup lease, or its service is taking a backup
    of it into C1's directory. The service of a shard a restore at C2 replaced may be lost,
    and one that does not answer takes none."""
    lease = f"{content_backups.LEASE_KINDS[0]}:{shard.shard}"
    if await cells.source_pg.fetchval(leases.ROW_LIVE_NAMED, [lease]):
        return True
    url, cell = cells.source.content_backup_destination, cells.source.cell_number
    try:
        c = await content_directory.writer_on(cells.target_pg, shard)
        return await content_backups.taking(c, url, cell, shard.shard)
    except Exception:
        # A replaced shard's service need not answer; a serving one's failure stops removal.
        if shard.state != REPLACED:
            raise
        return False
