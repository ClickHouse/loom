"""An org deletion's steps on content shards (`server/erasure/app/org_delete_content.py`,
docs/architecture/content-shards.md#deleting-an-org) on real shards: a test ClickHouse's
databases registered as two pooled shards and a dedicated one in a Postgres of the test's
own. The content key step deletes the org's keys after stopping its namespaces; the masking
pass drops its namespace on a pooled shard; the shard step drops its dedicated database,
keeps the ids, and deletes its directory rows; a deletion stopped after that drop resumes
from its key step; a dedicated database drop ClickHouse still runs past the client's cut is
a wait, with no second drop, until its tables are removed, and so is a table it left queued
once killed; a cluster name no service knows fails the step before that drop; a cache drop
with a replica of the cluster down fails once within the time given; a key step cut short
goes on after the namespace its record keeps; the key step takes its leases with no take
wait. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import ch, content_directory, content_placement, pg
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code
from server.core.content_directory import Entry
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.erasure.app import content_masking, org_delete_content
from server.erasure.store import org_content, org_deletions, org_scope
from server.erasure.store.org_deletions import CONTENT_KEYS, CONTENT_SHARDS, PG_BATCHES
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import REPLICA_DOWN, replica_down_since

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


def _ample() -> float:
    """The time left in a pass that never runs out."""
    return 600.0


def _follows() -> bool:
    """A pass's lead that another namespace took: each abort and drop has its bound."""
    return False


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
    await org_delete_content.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert record.step == PG_BATCHES and record.content == {"org_id": team.org_id}
    assert record.unreadable_at is not None
    assert await _state(shards.pooled[0], team) == "dropping"
    assert await _state(shards.dedicated, ops) == "dropping"
    entries = await content_directory.org_entries(org)
    assert {e.namespace: e.state for e in entries} == {"team": "dropping", "ops": "dropping"}
    assert await org_deletions.content_ids([org]) == {team.org_id: org}

    # The shard step waits for the masking pass on the pooled shard, and drops nothing.
    record.step = CONTENT_SHARDS
    assert await org_delete_content.shard_step(record, _ample) is False
    assert set(shards.databases) <= await _databases(shards)
    result = content_masking.Result()
    await content_masking.mask_shard(shards.pooled[0], result)
    assert await _state(shards.pooled[0], team) == "dropped"

    assert await org_delete_content.shard_step(record, _ample) is True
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
    # A run again finds nothing left to do. It comes at a later pass, which reads the
    # directory anew: this process's copy of the registry may still name the dropped shard.
    content_directory.clear()
    assert await org_delete_content.shard_step(record, _ample) is True


async def test_a_deletion_stopped_after_its_dedicated_database_dropped_resumes(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom org erase` starts a stuck deletion again at its content key step. Fails when
    that step writes to the dedicated database the shard step dropped before it failed
    (UNKNOWN_DATABASE on every run, so the org stays stuck for good), or when the shard
    step cannot finish from there."""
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
    await org_delete_content.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    await content_masking.mask_shard(shards.pooled[0], content_masking.Result())

    # The shard step drops the dedicated database, then fails before its directory rows go.
    forget, failing = content_directory.forget_org, [True]

    async def forget_org(*args: Any) -> None:
        if failing:
            raise RuntimeError("Postgres did not answer")
        await forget(*args)

    monkeypatch.setattr(content_directory, "forget_org", forget_org)
    record.step = CONTENT_SHARDS
    with pytest.raises(RuntimeError):
        await org_delete_content.shard_step(record, _ample)
    assert shards.databases[2] not in await _databases(shards)
    assert {e.namespace for e in await content_directory.org_entries(org)} == {"team", "ops"}

    # Run again from the key step, as `loom org erase` does: the dropped shard is left out.
    failing.clear()
    record.step = CONTENT_KEYS
    await org_delete_content.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert record.step == PG_BATCHES
    assert await _state(shards.pooled[0], team) == "dropped"
    assert await _state(shards.pooled[0], ops) == "dropped"
    record.step = CONTENT_SHARDS
    assert await org_delete_content.shard_step(record, _ample) is True
    assert await content_directory.org_places(org) == (None, {})
    steps = (*org_scope.CONTENT_KEY_TABLES, *org_scope.PG_ORG_CONTENT, "loom.leases")
    found = await org_scope.pg_counts(org)
    assert not set(found) & {f"pg:{t}" for t in steps}, found


async def test_a_dedicated_database_drop_clickhouse_still_runs_is_a_wait_until_its_tables_are_removed(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader holding a table makes the drop wait for the table's removal, as a large
    database's removal does. Fails when the client's cut at its DDL deadline counts a round
    while ClickHouse still runs the drop, or when a later pass sends a second drop, which
    returns at once, and records the database dropped while its tables are still being
    removed. The drop is then killed: the table the reader holds stays queued for removal,
    and the step still waits."""
    org = shards.dedicated_org
    await _place(org, "team", shards.pooled[0])
    await _place(org, "ops", shards.dedicated)
    async with pg.transaction() as conn:
        await conn.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)", org
        )
    record = await org_deletions.start(org, 0.0)
    record.step = CONTENT_KEYS
    await org_deletions.save(record)
    await org_delete_content.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    await content_masking.mask_shard(shards.pooled[0], content_masking.Result())
    record.step = CONTENT_SHARDS

    database = shards.databases[2]
    c = await content_directory.writer_client(shards.dedicated)
    await c.execute("CREATE TABLE held (x UInt64) ENGINE = MergeTree ORDER BY x")
    await c.execute("INSERT INTO held SELECT number FROM numbers(12)")
    drops: list[str] = []
    drop = org_content.drop_database

    async def counted(service: ch.ContentShardClient, name: str) -> None:
        drops.append(name)
        await drop(service, name)

    monkeypatch.setattr(org_content, "drop_database", counted)
    reader_id = f"it-held-{uuid.uuid4().hex}"
    reader = asyncio.create_task(
        c.query_all(
            "SELECT sum(sleepEachRow(1)) AS slept FROM held",
            settings={
                "query_id": reader_id,
                "function_sleep_max_microseconds_per_block": 0,
                "max_threads": 1,
            },
        )
    )
    try:
        async with asyncio.timeout(10):
            while not await c.query_all(  # noqa: ASYNC110 — ClickHouse holds the state
                "SELECT 1 FROM system.processes WHERE query_id = {id:String}", {"id": reader_id}
            ):
                await asyncio.sleep(0.1)
        monkeypatch.setattr(settings, "ch_timeout_ddl_s", 4.0)
        registry = await content_directory.registry()
        service = await content_directory.warehouse_client(
            registry.shards[shards.dedicated].warehouse
        )

        # The client stops waiting at its cut, and ClickHouse runs the drop on.
        async with asyncio.timeout(10):
            assert await org_delete_content.shard_step(record, _ample) is False
        assert database not in await _databases(shards)
        assert await org_content.dropping(service, database)
        assert record.dropped_at is None and record.rounds == 0
        assert (await content_directory.org_places(org))[0] is not None
        # The next pass sends no second drop while it still runs.
        assert await org_delete_content.shard_step(record, _ample) is False
        assert drops == [database]
        # A drop that ended while a table is still held leaves that table queued.
        drop_id = org_content.drop_query_id(database)
        async with asyncio.timeout(10):
            await service.execute(f"KILL QUERY WHERE query_id = '{drop_id}' SYNC")
        assert not await service.query_all(
            "SELECT 1 FROM system.processes WHERE query_id = {id:String}", {"id": drop_id}
        )
        assert await org_content.dropping(service, database)
        assert await org_delete_content.shard_step(record, _ample) is False
        assert drops == [database] and record.dropped_at is None

        await reader
        async with asyncio.timeout(30):
            while await org_content.dropping(  # noqa: ASYNC110 — ClickHouse holds the state
                service, database
            ):
                await asyncio.sleep(0.5)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    # The killed drop is sent again, and returns at once: the database is gone.
    assert await org_delete_content.shard_step(record, _ample) is True
    assert drops == [database, database]
    assert await content_directory.org_places(org) == (None, {})
    assert record.dropped_at is not None


async def test_a_cluster_the_service_does_not_know_fails_the_step_before_any_drop(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cluster name is configuration, which every pass meets again: the step fails and
    counts a round. Fails when the shard step drops the dedicated database before it finds
    it cannot read the warehouse's caches: the org would then stay with its shard registered
    and its database gone, failing every pass on that shard."""
    org = shards.dedicated_org
    await _place(org, "ops", shards.dedicated)
    async with pg.transaction() as conn:
        await conn.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)", org
        )
    record = await org_deletions.start(org, 0.0)
    record.step = CONTENT_KEYS
    await org_deletions.save(record)
    await org_delete_content.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    record.step = CONTENT_SHARDS
    known = settings.ch_cluster
    monkeypatch.setattr(settings, "ch_cluster", "loom_no_such_cluster")
    with pytest.raises(Exception) as failed:
        await org_delete_content.shard_step(record, _ample)
    assert error_code(failed.value) == CLUSTER_DOESNT_EXIST, failed.value
    assert set(shards.databases) <= await _databases(shards)
    assert record.dropped_at is None
    assert {e.namespace for e in await content_directory.org_entries(org)} == {"ops"}
    # With the cluster the services know, the same step finishes.
    monkeypatch.setattr(settings, "ch_cluster", known)
    assert await org_delete_content.shard_step(record, _ample) is True
    assert shards.databases[2] not in await _databases(shards)


@pytest.mark.parametrize(("wait_s", "ddl_s"), [(3.0, 300.0), (10.0, 6.0)])
async def test_a_cache_drop_with_a_replica_down_fails_once_within_the_time_given(
    monkeypatch: pytest.MonkeyPatch, wait_s: float, ddl_s: float
) -> None:
    """Fails when a drop `ON CLUSTER` that a replica never finishes is sent again: with a
    result set, the timeout comes in the middle of a body the server already started, the
    client takes it for a dropped connection and sends the drop again, which takes twice
    the time given and queues a second drop for the replica. Fails too when the error is a
    bare execution timeout, or the client's own cut at its DDL deadline (`ch_timeout_ddl_s`)
    when the time given is longer, rather than the DDL timeout that names the replicas
    left."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    c = ch.ContentShardClient(settings.ch_host, settings.ch_port, "default")
    await c.connect_once()
    try:
        since = await replica_down_since(c)
        monkeypatch.setattr(settings, "ch_cluster", REPLICA_DOWN)
        monkeypatch.setattr(settings, "ch_timeout_ddl_s", ddl_s)
        started = time.monotonic()
        with pytest.raises(Exception) as dropped:
            await org_content.drop_cache(c, wait_s)
        took = time.monotonic() - started
        await c.execute("SYSTEM FLUSH LOGS query_log")
        [sent] = await c.query_all(
            "SELECT count() AS n FROM system.query_log"
            " WHERE event_time_microseconds >= {at:DateTime64(3)}"
            " AND type != 'QueryStart' AND is_initial_query"
            " AND startsWith(query, '/* content:org_delete_cache_drop */')"
            " AND position(query, {c:String}) > 0",
            {"at": since, "c": REPLICA_DOWN},
        )
    finally:
        await c.disconnect()
    assert error_code(dropped.value) == TIMEOUT_EXCEEDED_CODE, dropped.value
    assert "not finished on" in str(dropped.value)  # the DDL timeout, naming the replicas
    assert sent["n"] == 1
    assert took < min(2 * wait_s, ddl_s)  # one wait, ended before the client's cut


async def test_a_key_step_cut_short_goes_on_after_the_namespace_its_record_keeps(
    shards: Shards,
) -> None:
    """The cursor through Postgres and back, as the next pass reads the record. Fails when
    that pass stops again a namespace a pass before stopped, which moves its `placement` row
    a generation up again: an org whose namespaces outlast a pass would never reach its
    commit."""
    org = shards.dedicated_org
    docs = await _place(org, "docs", shards.pooled[0])
    ops = await _place(org, "ops", shards.pooled[0])
    async with pg.transaction() as conn:
        await conn.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)", org
        )
    record = await org_deletions.start(org, 0.0)
    record.step = CONTENT_KEYS
    await org_deletions.save(record)
    left = iter([1.0, 0.0])
    assert not await org_delete_content.key_step(
        record, lambda: next(left), abort_left_s=_ample, leads=_follows
    )
    c = await content_directory.writer_client(shards.pooled[0])
    stopped = (await content_placement.rows(c, docs.org_id, [docs.ns_id]))[docs.ns_id]
    assert stopped.state == "dropping"
    assert await _state(shards.pooled[0], ops) == "active"

    _, records, _ = await org_deletions.open_deletions()
    [read] = [r for r in records if r.org == org]
    assert (read.step, read.cursor) == (CONTENT_KEYS, {"stopped": "docs"})
    assert await org_delete_content.key_step(read, _ample, abort_left_s=_ample, leads=_follows)
    assert (read.step, read.cursor) == (PG_BATCHES, None)
    again = (await content_placement.rows(c, docs.org_id, [docs.ns_id]))[docs.ns_id]
    assert again.generation == stopped.generation
    assert await _state(shards.pooled[0], ops) == "dropping"


async def test_the_key_step_takes_its_leases_with_no_take_wait(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under local durability every take of a writer lease, a released one's too, waits the
    TTL plus the send bound, ten minutes here. Fails when the key step waits it for each
    namespace: the org's stop wait has outlasted every writer, and the waits would hold
    the deletion pass past its deadline."""
    monkeypatch.setattr(settings, "pg_durability", "local")
    monkeypatch.setattr(settings, "content_writer_lease_ttl_seconds", 600)
    org = shards.dedicated_org
    for namespace in ("team", "ops", "docs"):
        await _place(org, namespace, shards.pooled[0])
    async with pg.transaction() as conn:
        await conn.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)", org
        )
    record = await org_deletions.start(org, 0.0)
    record.step = CONTENT_KEYS
    await org_deletions.save(record)
    async with asyncio.timeout(60):
        await org_delete_content.key_step(record, _ample, abort_left_s=_ample, leads=_follows)
    assert record.step == PG_BATCHES
    entries = await content_directory.org_entries(org)
    assert {e.namespace: e.state for e in entries} == dict.fromkeys(
        ("team", "ops", "docs"), "dropping"
    )
    # Each lease went back released.
    found = await shards.fetch(
        "SELECT holder FROM loom.leases WHERE name LIKE $1", f"content-writer:{entries[0].org_id}:%"
    )
    assert found and {r["holder"] for r in found} == {""}
