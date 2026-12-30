"""The content leg of an org's move between cells (docs/architecture/cells.md#content-shards)
on a Postgres database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*), the
one database standing for both cells, each cell by its number: the switch moves each
namespace one generation on and its `placement` rows to the new cell, so a writer of the
old cell fails the head-insert guard and one of the new cell passes it; the writer leases a
run waits for; and removal's id-only `dropped` rows, which a rewound old cell's next
placement refuses."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import cell_move_content
from server.core import content_directory, content_placement, pg, pg_generations, rmt_carry
from server.core.content_directory import ShardRefused
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        yield found


@pytest.fixture
async def cells() -> AsyncIterator[Any]:
    """Both cells' Postgres as a move's commands open them: the test's one database."""
    conn = await pg.connect_dedicated()
    try:
        yield SimpleNamespace(source_pg=conn, target_pg=conn)
    finally:
        await conn.close()


async def _place(org: str, namespace: str, shard: int) -> content_directory.Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


async def _switch(cells: Any, org: str) -> int:
    """C2's switch (9c) and the take-over after it, under C2's number."""
    found, restores = await cell_move_content.attached(cells, org)
    conn = cells.target_pg
    async with conn.transaction():
        w = content_directory.Writing(conn)
        await cell_move_content.attach(w, org, found, restores)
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


async def test_removal_leaves_ids_a_rewound_cell_never_places_again(
    shards: Shards, cells: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = shards.dedicated_org
    monkeypatch.setattr(settings, "cell_number", 1)
    start = await shards.fetch("SELECT last_value, is_called FROM loom.content_ns_ids")
    big = await _place(org, "big", shards.dedicated)

    monkeypatch.setattr(settings, "cell_number", 2)
    assert await _switch(cells, org) == 1
    assert await cell_move_content.leave(cells, org, _no_guard) == 2
    content_directory.clear()
    for shard in shards.pooled:
        c = await content_directory.writer_client(shard)
        found = await content_placement.rows(c, big.org_id, [big.ns_id])
        assert found[big.ns_id] == content_placement.Placed(
            big.org_id, big.ns_id, big.generation + 1, "dropped", 2, "", ""
        )
    assert not await shards.fetch("SELECT 1 FROM loom.content_shards WHERE org = $1", org)
    assert not await shards.fetch(
        "SELECT 1 FROM loom.content_warehouses WHERE warehouse LIKE '%-dedicated'"
    )
    assert not await shards.fetch(
        "SELECT 1 FROM loom.leases WHERE starts_with(name, $1)", f"content-writer:{big.org_id}:"
    )
    # A re-run finds it done.
    assert await cell_move_content.leave(cells, org, _no_guard) == 0

    # The old cell's Postgres rewound to before the namespace: its next placement on either
    # pooled shard draws the id again, and the shard refuses it.
    monkeypatch.setattr(settings, "cell_number", 1)
    await shards.fetch("SELECT setval('loom.content_ns_ids', $1, $2)", start[0][0], start[0][1])
    with pytest.raises(ShardRefused, match="issued again"):
        await _place(unique_org("move-rewound"), "team", shards.pooled[1])
