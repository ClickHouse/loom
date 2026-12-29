"""An org deletion's steps on content shards (`server/erasure/app/org_delete_content.py`,
docs/architecture/content-shards.md#deleting-an-org) on real shards: a test ClickHouse's
databases registered as two pooled shards and a dedicated one in a Postgres of the test's
own. The content key step deletes the org's keys after stopping its namespaces; the masking
pass drops its namespace on a pooled shard; the shard step drops its dedicated database,
keeps the ids, and deletes its directory rows. Skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from server.core import ch, content_directory, content_placement, pg
from server.core.content_directory import Entry
from server.erasure.app import content_masking, org_delete_content
from server.erasure.store import org_deletions, org_scope
from server.erasure.store.org_deletions import CONTENT_KEYS, CONTENT_SHARDS, PG_BATCHES
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        # A run masks the heads inserted up to now, not a recount's settle time ago.
        monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
        # The masking pass's drop deletes the batch logs on the cell's service.
        cell = ch.get_client()
        await cell.connect()
        try:
            yield found
        finally:
            await cell.disconnect()


async def _place(org: str, namespace: str, shard: int) -> Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


async def _state(shard: int, entry: Entry) -> str | None:
    c = await content_directory.writer_client(shard)
    found = (await content_placement.rows(c, entry.org_id, [entry.ns_id])).get(entry.ns_id)
    return None if found is None else found.state


async def _databases(shards: Shards) -> set[str]:
    c = await content_directory.writer_client(shards.pooled[0])
    rows = await c.query_all(
        "SELECT name FROM system.databases WHERE name IN {names:Array(String)}",
        {"names": list(shards.databases)},
    )
    return {str(r["name"]) for r in rows}


async def test_an_org_deletion_drops_its_pooled_namespaces_and_dedicated_database(
    shards: Shards,
) -> None:
    org = shards.dedicated_org
    team = await _place(org, "team", shards.pooled[0])
    ops = await _place(org, "ops", shards.dedicated)
    async with pg.transaction() as conn:
        await conn.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)", org
        )
    record = await org_deletions.start(org, 0.0)
    record.step = CONTENT_KEYS
    await org_deletions.save(record)

    # The content key step: every namespace stopped and left out of reads, then its keys.
    await org_delete_content.key_step(record)
    assert record.step == PG_BATCHES and record.content == {"org_id": team.org_id}
    assert record.unreadable_at is not None
    assert await _state(shards.pooled[0], team) == "dropping"
    assert await _state(shards.dedicated, ops) == "dropping"
    entries = await content_directory.org_entries(org)
    assert {e.namespace: e.state for e in entries} == {"team": "dropping", "ops": "dropping"}
    assert await org_deletions.content_ids([org]) == {team.org_id: org}

    # The shard step waits for the masking pass on the pooled shard, and drops nothing.
    record.step = CONTENT_SHARDS
    assert await org_delete_content.shard_step(record) is False
    assert set(shards.databases) <= await _databases(shards)
    result = content_masking.Result()
    await content_masking.mask_shard(shards.pooled[0], result)
    assert await _state(shards.pooled[0], team) == "dropped"

    assert await org_delete_content.shard_step(record) is True
    # The dedicated database is gone, and its namespace's id is kept on the pooled shard.
    assert shards.databases[2] not in await _databases(shards)
    assert await _state(shards.pooled[0], ops) == "dropped"
    assert record.dropped_at is not None and record.backups_expire_at is not None
    window = record.backups_expire_at - record.dropped_at
    assert window.days == 2 * settings.content_backup_window_days
    [warehouse] = record.content["warehouses"]
    assert warehouse["services"] == [shards.writer]
    # The directory rows went: the org's namespaces, its dedicated shard and warehouse, and
    # its id last; the pooled shards stay.
    assert await content_directory.org_places(org) == (None, {})
    left = await shards.fetch(
        "SELECT shard FROM loom.content_shards WHERE shard = ANY($1::bigint[])",
        [*shards.pooled, shards.dedicated],
    )
    assert sorted(r["shard"] for r in left) == sorted(shards.pooled)
    named = await shards.fetch(
        "SELECT warehouse FROM loom.content_warehouses WHERE warehouse = $1", warehouse["name"]
    )
    assert named == []
    # Of the content tables, nothing is left (the wraps go with the Postgres batches).
    steps = (*org_scope.CONTENT_KEY_TABLES, *org_scope.PG_ORG_CONTENT, "loom.leases")
    found = await org_scope.pg_counts(org)
    assert not set(found) & {f"pg:{t}" for t in steps}, found
    # Its backups have not expired: `loom doctor` names nothing yet.
    assert await org_delete_content.findings() == []
    # A run again finds nothing left to do.
    assert await org_delete_content.shard_step(record) is True
