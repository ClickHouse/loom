"""The content leg of an org's move between cells (docs/architecture/cells.md#content-shards)
on a Postgres database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*), the
one database standing for both cells, each cell by its number: the switch moves each
namespace one generation on and its `placement` rows to the new cell, so a writer of the old
cell fails the head-insert guard and one of the new cell passes it; the writer leases a run
waits for; the backup a namespace move onto a shard asks of the new cell; the old cell's
batch log rows of the org that name no org, which stop the move; removal's id-only `dropped`
rows, which a rewound old cell's next placement on any pooled shard refuses; and removal
under the move's fence. The take-over's copy of the old cell's whole shard restores runs on
a second database, standing for the new cell."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from server.cli import cell_move_content, cell_move_copy
from server.core import (
    cell_triggers,
    ch,
    content_directory,
    content_placement,
    pg,
    pg_generations,
    rmt_carry,
)
from server.core.content_directory import ShardRefused
from server.core.datetimes import iso_utc_ms
from server.knowledge.app import content_backups
from server.knowledge.store import batch_logs, content_restores
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        yield found


@pytest.fixture
async def cells() -> AsyncIterator[Any]:
    """Both cells' Postgres as a move's commands open them, the test's one database, the old
    cell's ClickHouse, the test's, and its settings, with no backup destination: no backup
    of a shard is taken."""
    conn = await pg.connect_dedicated()
    source = SimpleNamespace(
        content_backup_destination="",
        cell_number=1,
        acl_watermark_max_stale_seconds=0.0,
        ch_database=settings.ch_database,
    )
    cell = ch.get_client()
    await cell.connect()
    try:
        yield SimpleNamespace(source_pg=conn, target_pg=conn, source=source, source_ch=cell)
    finally:
        await cell.disconnect()
        await conn.close()


async def _place(org: str, namespace: str, shard: int) -> content_directory.Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


async def _switch(cells: Any, org: str) -> int:
    """C2's switch (9c) and the take-over after it, under C2's number."""
    conn = cells.target_pg
    async with conn.transaction():
        w = content_directory.Writing(conn)
        await content_directory.next_generation(w, org)
    await pg_generations.notify(w.notices)
    content_directory.clear()
    return await cell_move_content.take_over(cells, org)


async def _no_guard() -> None:
    return None


async def test_the_switch_moves_the_head_insert_guard_to_the_new_cell(
    shards: Shards, cells: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("move-content")
    monkeypatch.setattr(settings, "cell_number", 1)
    old = await _place(org, "team", shards.pooled[0])
    c = await content_directory.writer_client(shards.pooled[0])
    assert await content_placement.admits(c, old)

    monkeypatch.setattr(settings, "cell_number", 2)
    assert await _switch(cells, org) == 1
    [new] = await content_directory.org_rows(cells.target_pg, org)
    assert (new.ns_id, new.generation) == (old.ns_id, old.generation + 1)
    found = await content_placement.rows(c, old.org_id, [old.ns_id])
    assert found[old.ns_id] == content_placement.Placed(
        old.org_id, old.ns_id, new.generation, "active", 2, org, "team"
    )
    # A writer of the old cell, at the old generation, fails the guard; the new cell's passes.
    assert not await content_placement.admits(c, old)
    assert await content_placement.admits(c, new)
    # A re-run finds it done.
    assert await cell_move_content.take_over(cells, org) == 0


async def test_a_run_waits_for_a_held_writer_lease_until_released_or_long_expired(
    shards: Shards, cells: Any
) -> None:
    org = unique_org("move-writers")
    entry = await _place(org, "team", shards.pooled[0])
    [name] = entry.lease_names()
    conn = cells.source_pg
    assert await cell_move_content.writers(conn, org) == []
    await conn.execute(
        "UPDATE loom.leases SET holder = 'pod-1', renewed_at = now(), ttl_s = 30 WHERE name = $1",
        name,
    )
    assert await cell_move_content.writers(conn, org) == [name]
    # Expired, but a send of its holder may still land within the send bound.
    await conn.execute(
        "UPDATE loom.leases SET renewed_at = now() - make_interval(secs => 31) WHERE name = $1",
        name,
    )
    assert await cell_move_content.writers(conn, org) == [name]
    past = 30 + rmt_carry.send_bound_s() + 5
    await conn.execute(
        "UPDATE loom.leases SET renewed_at = now() - make_interval(secs => $2) WHERE name = $1",
        name,
        past,
    )
    assert await cell_move_content.writers(conn, org) == []


async def test_a_namespace_move_onto_a_shard_bounds_the_backup_the_new_cell_needs(
    shards: Shards, cells: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old cell moved the org's namespace onto a shard both cells hold: the new cell's
    backup of it must have started after that move flipped."""
    org = unique_org("move-backed")
    entry = await _place(org, "team", shards.pooled[0])
    flipped = datetime(2026, 1, 3, tzinfo=UTC)
    for at in (flipped - timedelta(hours=2), flipped):
        await cells.source_pg.execute(
            "INSERT INTO loom.content_moves (org, move_id, namespace, ns_id, source, target, "
            "step, flipped_at, ended_at) "
            "VALUES ($1, $2, 'team', $3, '[]'::jsonb, $4, 'dropped', $5, now())",
            org,
            uuid.uuid4(),
            entry.ns_id,
            shards.pooled[0],
            at,
        )
    since: dict[int, datetime | None] = {}

    async def backed_up_since(shard: int, at: datetime | None) -> bool:
        since[shard] = at
        return False

    monkeypatch.setattr(content_backups, "backed_up_since", backed_up_since)
    [found] = await cell_move_content.blockers(cells, org)
    assert found.startswith(f"content shard {shards.pooled[0]} has no complete backup here since")
    assert since == {shards.pooled[0]: flipped}


async def test_batch_logs_the_old_cell_wrote_with_no_org_stop_the_move(
    shards: Shards, cells: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch log row of the org's content id that names no org, as the old cell wrote it
    before its upgrade to this build, stops the move: the move finds the table's rows by
    `org`. A row naming the org does not."""
    org = unique_org("move-unnamed")
    entry = await _place(org, "team", shards.pooled[0])

    async def backed_up_since(shard: int, at: datetime | None) -> bool:
        return True

    monkeypatch.setattr(content_backups, "backed_up_since", backed_up_since)
    at = datetime.now(UTC).replace(microsecond=0)
    named = batch_logs.Log(entry.org_id, entry.ns_id, org, 0, 1, batch_logs.BATCH, True, "", at)
    await batch_logs.write(ch.get_client(), named)
    assert await cell_move_content.blockers(cells, org) == []
    await batch_logs.write(ch.get_client(), replace(named, org="", head_version=2))
    [found] = await cell_move_content.blockers(cells, org)
    assert found.startswith(f"content batch logs of {org!r} from before the source cell's")
    assert found.endswith(f"(the newest was written at {iso_utc_ms(at)})")


async def _copy_rows(source: Any, target: Any, table: str, where: str, *args: Any) -> None:
    for r in await source.fetch(f"SELECT * FROM loom.{table} WHERE {where}", *args):
        names = list(r.keys())
        marks = ", ".join(f"${i}" for i in range(1, len(names) + 1))
        await target.execute(
            f"INSERT INTO loom.{table} ({', '.join(names)}) VALUES ({marks})", *r.values()
        )


async def test_the_take_over_holds_the_old_cells_whole_shard_restores_at_the_new_cell(
    shards: Shards, cells: Any
) -> None:
    """The new cell registered the org's dedicated shard before a whole shard restore at
    the old cell replaced it: the take-over gives the new cell the old cell's record of that
    restore, by which it refuses a backup of the shard restored into that started before the
    run ended, and holds the lost shard `replaced`, as the old cell does."""
    org, lost = shards.dedicated_org, shards.dedicated
    into = lost + 1000
    c1 = cells.source_pg
    ended = datetime(2026, 1, 3, tzinfo=UTC)
    run_id = uuid.uuid4()
    await c1.execute(
        "INSERT INTO loom.content_restores (org, run_id, shard, step, backup, "
        "backup_started_at, target, ended_at) VALUES ('', $1, $2, 'done', 'b', $3, $4, $5)",
        run_id,
        lost,
        ended - timedelta(days=1),
        into,
        ended,
    )
    async with own_database() as dsn:
        c2 = await pg.connect_dedicated(dsn=dsn)
        try:
            await _copy_rows(
                c1,
                c2,
                "content_warehouses",
                "warehouse = (SELECT warehouse FROM loom.content_shards WHERE shard = $1)",
                lost,
            )
            await _copy_rows(c1, c2, "content_shards", "shard = $1", lost)
            await c1.execute(
                "UPDATE loom.content_shards SET state = 'replaced' WHERE shard = $1", lost
            )
            moving = SimpleNamespace(source_pg=c1, target_pg=c2, source=cells.source)
            assert await cell_move_content.take_over(moving, org) == 0
            # A re-run finds it done.
            assert await cell_move_content.take_over(moving, org) == 0
            held = await c2.fetch("SELECT run_id, shard, target FROM loom.content_restores")
            assert [tuple(r.values()) for r in held] == [(run_id, lost, into)]
            assert (await content_restores.restores(c2)).ended == {into: ended}
            states = await c2.fetch("SELECT state FROM loom.content_shards WHERE shard = $1", lost)
            assert [r["state"] for r in states] == ["replaced"]
        finally:
            await c2.close()


async def test_removal_leaves_ids_a_rewound_cell_never_places_again(
    shards: Shards, cells: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every namespace of the org, on its dedicated shard or a pooled one, leaves its id on
    each pooled shard that holds no row of it."""
    org = shards.dedicated_org
    monkeypatch.setattr(settings, "cell_number", 1)
    start = await shards.fetch("SELECT last_value, is_called FROM loom.content_ns_ids")
    team = await _place(org, "team", shards.pooled[0])
    big = await _place(org, "big", shards.dedicated)

    monkeypatch.setattr(settings, "cell_number", 2)
    assert await _switch(cells, org) == 2
    the = cell_move_copy.Move("m" * 32, "o" * 32, org)
    assert await cell_move_content.leave(cells, the, _no_guard) == 3
    content_directory.clear()
    for shard in shards.pooled:
        c = await content_directory.writer_client(shard)
        found = await content_placement.rows(c, big.org_id, [team.ns_id, big.ns_id])
        assert found[big.ns_id] == content_placement.Placed(
            big.org_id, big.ns_id, big.generation + 1, "dropped", 2, "", ""
        )
        # The namespace on the pooled shard keeps its row there, naming the new cell.
        state = "active" if shard == shards.pooled[0] else "dropped"
        names = (org, "team") if state == "active" else ("", "")
        assert found[team.ns_id] == content_placement.Placed(
            team.org_id, team.ns_id, team.generation + 1, state, 2, *names
        )
    assert not await shards.fetch("SELECT 1 FROM loom.content_shards WHERE org = $1", org)
    assert not await shards.fetch(
        "SELECT 1 FROM loom.content_warehouses WHERE warehouse LIKE '%-dedicated'"
    )
    assert not await shards.fetch(
        "SELECT 1 FROM loom.leases WHERE starts_with(name, $1)", f"content-writer:{big.org_id}:"
    )
    # A re-run finds it done.
    assert await cell_move_content.leave(cells, the, _no_guard) == 0

    # The old cell's Postgres rewound to before the namespaces: its next placement on the
    # pooled shard the org never used draws an id again, and the shard refuses it.
    monkeypatch.setattr(settings, "cell_number", 1)
    await shards.fetch("SELECT setval('loom.content_ns_ids', $1, $2)", start[0][0], start[0][1])
    with pytest.raises(ShardRefused, match="issued again"):
        await _place(unique_org("move-rewound"), "team", shards.pooled[1])


async def test_removal_detaches_the_dedicated_shards_under_the_moves_fence(
    shards: Shards, cells: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At removal the old cell's row of the org is `moved` under the move and its fence is
    on, so only the move's own session deletes the org's rows."""
    org = shards.dedicated_org
    monkeypatch.setattr(settings, "cell_number", 1)
    await _place(org, "big", shards.dedicated)
    monkeypatch.setattr(settings, "cell_number", 2)
    assert await _switch(cells, org) == 1
    the = cell_move_copy.Move("m" * 32, "o" * 32, org)
    conn = cells.source_pg
    await conn.execute(
        "INSERT INTO loom.tenancy (org, state, move_id, owner, peer_cell, change_seq) "
        "VALUES ($1, 'moved', $2, $3, 'eu-2', nextval('loom.orgs_change_seq'))",
        org,
        the.move_id,
        the.owner,
    )
    assert await cell_triggers.put_fence(conn) == []
    try:
        # Any other session is refused the org's rows.
        with pytest.raises(asyncpg.PostgresError, match="is moving between cells"):
            await conn.execute("DELETE FROM loom.content_shards WHERE org = $1", org)
        await cell_move_content.leave(cells, the, _no_guard)
    finally:
        assert await cell_triggers.drop_fence(conn) == []
    assert not await shards.fetch("SELECT 1 FROM loom.content_shards WHERE org = $1", org)
