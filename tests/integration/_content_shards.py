"""Content shards of a test's own: databases of the test ClickHouse (LOOM_CH_*) registered as
shards in the content directory, with the content migrations applied, then marked replaced
and dropped afterwards. The pooled shards' warehouse has a writer and a search service, the
test ClickHouse under its two loopback names (`127.0.0.1` and `localhost`), as a warehouse's
services share its storage; on any other host, which has no second name, and for the
dedicated shard, the warehouse has one service in both roles. The pooled warehouse's search
service has 2 to 4 replicas, the dedicated one's 1. `shards` registers them in the Postgres
the process is configured with; `own_shards` first gives the test a Postgres database of its
own (LOOM_PG_DSN) as the cell's, and takes the chance out of placement's draw
(`_Likeliest`). `full_backup` takes a full backup of a shard on the test ClickHouse's backup
disk (dev/clickhouse-ci/backups.xml), and `backup_for_restore` has the shard's restore read
it."""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg
import pytest

from server.core import (
    ch,
    content_directory,
    content_load,
    grant_cache,
    namespace_creation,
    pg,
    pg_mirrors,
    pg_registry,
)
from server.core import content_backups as backups
from server.core.content_directory import Shard
from server.core.schema import content_migrate
from server.knowledge.app import content_restore, vector_leg
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.vector_lists import Candidate, Rescored
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_search as search_store
from server.knowledge.store import vector_codes
from server.knowledge.store.vector_codes import LegQuery
from server.settings import settings
from tests.integration._pg_database import own_database


@dataclass(frozen=True)
class Shards:
    """The cell's Postgres, two pooled shards (one warehouse: writer service at `writer`,
    search service at `search`, the same endpoint where the test ClickHouse has no second
    name) and a dedicated shard of `dedicated_org` (a warehouse of its own, one service at
    `writer`)."""

    dsn: str
    writer: str
    search: str
    pooled: tuple[int, int]
    dedicated: int
    dedicated_org: str
    databases: tuple[str, ...]

    async def fetch(self, sql: str, *args: object) -> list[asyncpg.Record]:
        conn = await asyncpg.connect(self.dsn)
        try:
            return list(await conn.fetch(sql, *args))
        finally:
            await conn.close()


# The pooled warehouse's search service's least and most replicas.
SEARCH_REPLICAS = (2, 4)

# The test ClickHouse's other name, the pooled warehouse's search service.
_LOOPBACK = {"127.0.0.1": "localhost", "localhost": "127.0.0.1"}
# A namespace's term counts, by term: its chunks, postings and crossings.
TermCounts = dict[int, tuple[int, int, list[Any]]]


@contextlib.asynccontextmanager
async def shards(dsn: str) -> AsyncIterator[Shards]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    content_directory.clear()
    writer = f"{settings.ch_host}:{settings.ch_port}"
    search = f"{_LOOPBACK.get(settings.ch_host, settings.ch_host)}:{settings.ch_port}"
    prefix = f"cd_{uuid.uuid4().hex[:8]}"
    databases = (f"{prefix}_a", f"{prefix}_b", f"{prefix}_c")
    dedicated_org = f"it-cd-dedicated-{uuid.uuid4().hex[:8]}"
    registered: list[int] = []
    try:
        async with content_directory.writing() as w:
            await content_directory.register_warehouse(
                w, f"{prefix}-pooled", writer, search, search_replicas=SEARCH_REPLICAS
            )
            await content_directory.register_warehouse(w, f"{prefix}-dedicated", writer, writer)
            for kind, org, warehouse, database in (
                ("pooled", "", "pooled", databases[0]),
                ("pooled", "", "pooled", databases[1]),
                ("dedicated", dedicated_org, "dedicated", databases[2]),
            ):
                registered.append(
                    await content_directory.register_shard(
                        w, kind, org, f"{prefix}-{warehouse}", database, 1 << 40
                    )
                )
        for shard in registered:
            await content_migrate.apply_shard(shard)
        a, b, c = registered
        yield Shards(dsn, writer, search, (a, b), c, dedicated_org, databases)
    finally:
        # A shared database keeps the rows, also of a setup that failed: replaced, no later
        # placement picks them, and no pass, backup or boot looks for their dropped databases.
        try:
            async with content_directory.writing() as w:
                for shard in registered:
                    await content_directory.set_shard_state(w, shard, content_directory.REPLACED)
        finally:
            host, _, port = writer.rpartition(":")
            admin = ch.ContentShardClient(host, int(port), "default")
            await admin.connect_once()
            try:
                for database in databases:
                    await admin.execute(f"DROP DATABASE IF EXISTS {database} SYNC")
            finally:
                await admin.disconnect()
            await ch.disconnect_content_shard_clients()
            content_directory.clear()


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


class _Likeliest(random.Random):
    """Placement's draw without chance: the candidate it weighs heaviest, the first
    registered of equals. A test's namespace placed with no shard named starts on the first
    pooled shard, or on the less used of shards whose recorded totals tell them apart."""

    def choices(self, population: Any, weights: Any = None, **_: Any) -> list[Any]:
        return [population[max(range(len(population)), key=lambda i: weights[i])]]


async def _org_ids_apart(dsn: str) -> None:
    """Start the database's org ids at a random value: every test's Postgres starts its
    sequences again, and the cell's ClickHouse, which every test shares, keys the batch
    logs and the term statistics by org id."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            f"ALTER SEQUENCE loom.content_org_ids RESTART WITH {random.randrange(1, 1 << 40)}"
        )
    finally:
        await conn.close()


async def settle_term_changes(shard_ids: Sequence[int]) -> None:
    """Move what the shards' `term_changes` holds to an hour long settled, where the refresh
    would find it an hour on."""
    from server.knowledge.store import content_term_stats as term_stats_store

    settled = "toDateTime('2000-01-01 00:00:00', 'UTC')"
    for shard in shard_ids:
        c = await content_directory.writer_client(shard)
        await c.execute(
            "INSERT INTO term_changes (org_id, ns_id, term, hour) "
            f"SELECT org_id, ns_id, term, {settled} FROM term_changes WHERE hour > {settled}"
        )
        recent = await c.query_all(
            "SELECT _partition_id AS p, min(hour) AS start FROM term_changes "
            f"WHERE hour > {settled} GROUP BY p"
        )
        for row in recent:
            await term_stats_store.drop_hour(c, term_stats_store.Hour(str(row["p"]), row["start"]))


@contextlib.asynccontextmanager
async def term_changes_unmerged(c: ch.ContentShardClient) -> AsyncIterator[None]:
    """No merge of the shard's `term_changes` runs inside, so a second row of a key stays."""
    await c.execute("SYSTEM STOP MERGES term_changes")
    try:
        yield
    finally:
        await c.execute("SYSTEM START MERGES term_changes")


async def term_changes(c: ch.ContentShardClient, org_id: int, ns_id: int) -> set[tuple[int, int]]:
    """The namespace's `term_changes` rows, as each term with its rows in one hour: a set,
    so a term changed in two hours, once in each, still reads (term, 1)."""
    rows = await c.query_all(
        "SELECT term, count() AS n FROM term_changes "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY hour, term",
        {"org_id": org_id, "ns_id": ns_id},
    )
    return {(int(r["term"]), int(r["n"])) for r in rows}


def _by_term(rows: list[dict[str, Any]]) -> TermCounts:
    return {
        int(r["term"]): (int(r["chunks"]), int(r["postings"]), [tuple(x) for x in r["crossings"]])
        for r in rows
    }


async def shard_term_counts(c: ch.ContentShardClient, org_id: int, ns_id: int) -> TermCounts:
    """The shard's `term_df` counts of the namespace (`stats_sql`), less the terms it no
    longer counts, which the cell's term statistics hold as deleted."""
    from server.knowledge.store.content_postings import stats_sql

    rows = await c.query_all(
        stats_sql("org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"),
        {"org_id": org_id, "ns_id": ns_id},
    )
    return _by_term([r for r in rows if (int(r["chunks"]), int(r["postings"])) != (0, 0)])


async def term_stats(org_id: int, ns_id: int, shard: int) -> TermCounts:
    """The cell's term statistics of the namespace's slice on `shard`."""
    from server.knowledge.store.content_term_stats import TABLE

    rows = await ch.get_client().query_all(
        f"SELECT term, chunks, postings, crossings FROM {TABLE} FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND shard = {shard:UInt64}",
        {"org_id": org_id, "ns_id": ns_id, "shard": shard},
    )
    return _by_term(rows)


async def refresh_term_stats(shard_ids: Sequence[int]) -> None:
    """Copy what the shards' `term_df` changed to the cell's term statistics now: the
    changes settle (`settle_term_changes`) and the refresh runs over the shards."""
    from server.knowledge.app import content_term_stats

    await settle_term_changes(shard_ids)
    await content_term_stats.refresh(shard_ids)


@contextlib.asynccontextmanager
async def own_shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    async with own_database() as dsn:
        await _org_ids_apart(dsn)
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: a registry write owes its delivery, unsent.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        monkeypatch.setattr(content_load, "_RANDOM", _Likeliest())
        grant_cache.clear()
        namespace_creation.clear()
        try:
            async with shards(dsn) as found:
                yield found
        finally:
            namespace_creation.clear()
            grant_cache.clear()
            await pg.close_pool()


@contextlib.asynccontextmanager
async def writer_shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    """`own_shards` with content writers in this process: synchronous durability, no
    renewal tick during a test, a listener address and the cell's ClickHouse connected;
    every writer is shut down afterwards."""
    from server.knowledge.app import content_writer as cw

    async with own_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "pg_durability", "synchronous")
        # Renewal ticks a sixth of the TTL apart, none of them during a test.
        monkeypatch.setattr(settings, "content_writer_lease_ttl_seconds", 600)
        monkeypatch.setattr(settings, "content_writer_secret", "it-writer-secret")
        # A process takes writer leases only with a listener address; a test that forwards
        # starts a listener of its own.
        monkeypatch.setattr(cw, "_writers", cw._Writers(pod_address="127.0.0.1:1"))
        cell = ch.get_client()
        await cell.connect()
        try:
            yield found
        finally:
            await cw.shut_down()
            await end_org_checks()
            await cell.disconnect()


async def end_org_checks() -> None:
    """End the org list checks the test's batches started (`org_lists.start_check`): one left
    running opens this process's Postgres pool again, on the shared database, while the next
    test makes its own."""
    checks = [t for t in asyncio.all_tasks() if t.get_name().startswith("content-org-lists:")]
    for task in checks:
        task.cancel()
    await asyncio.gather(*checks, return_exceptions=True)


async def _ended(c: ch.ContentShardClient, backup_id: str) -> dict[str, Any]:
    """The `system.backups` row of `backup_id` once it is no longer being taken."""
    for _ in range(1200):
        row = await c.query_one(
            "SELECT status, error FROM system.backups WHERE id = {id:String}", {"id": backup_id}
        )
        if row is not None and row["status"] != "CREATING_BACKUP":
            return row
        await asyncio.sleep(0.1)
    raise AssertionError(f"backup {backup_id} still running after 120 s")


async def full_backup(shard_id: int) -> tuple[str, datetime, str]:
    """A full backup of shard `shard_id` on the backup disk: its name, when it started, and
    the source a restore reads it from."""
    c = await content_directory.writer_client(shard_id)
    database = (await content_directory.get_shard(shard_id)).database
    run = uuid.uuid4().hex[:8]
    started = await backup_store.now(c)
    name = backups.backup_name(started, full=True)
    source = f"Disk('backups', 'content-{run}/{backups.shard_path(0, shard_id)}/{name}/')"
    await backup_store.start(c, database, source, None, f"it-{run}")
    taken = await _ended(c, f"it-{run}")
    assert taken["status"] == "BACKUP_CREATED", taken["error"]
    return name, started, source


async def backup_for_restore(monkeypatch: pytest.MonkeyPatch, shard_id: int) -> None:
    """A full backup of shard `shard_id` on the backup disk, the one its restore reads."""
    name, started, source = await full_backup(shard_id)

    async def backup_of(_shard: Shard, _backup: str) -> tuple[str, datetime]:
        return name, started

    monkeypatch.setattr(content_restore, "_backup_of", backup_of)
    monkeypatch.setattr(content_restore, "_source", lambda _shard, _name: source)


async def vector_leg_search(
    shard: int,
    org_id: int,
    planned: vector_leg.Plan,
    queries: Mapping[str, LegQuery],
    scope: AccessScope,
    *,
    org_lists: Sequence[int] | None = None,
) -> tuple[vector_leg.ShardCandidates, list[Rescored]]:
    """The vector leg of one shard's candidate statement over `planned`'s slices, with no
    lexical reads, run with the candidate settings, and its rescoring rounds, as a search
    of one shard sends them on the shard's search service; with `org_lists`, over those
    lists of the org's set."""
    client = await content_directory.search_client(shard)
    keep = vector_leg.keep(1)
    ns_ids = [s.ns_id for s in planned.slices]
    sql, params, run_with = search_store.candidate_sql(
        org_id,
        ns_ids,
        planned.slices,
        queries,
        scope,
        [],
        {},
        0.0,
        keep=keep,
        lexical=0,
        coarse=planned.coarse,
        org_lists=org_lists,
    )
    found = search_store.candidate_settings(
        threads=settings.content_candidate_threads, min_rows=0, query_id=""
    )
    answer = await search_store.candidates(
        client, shard, org_id, sql, params, {**found, **run_with}
    )
    candidates = vector_leg.shard_candidates(shard, answer.vector, keep, set(ns_ids))

    async def send(_: int, part: Sequence[Candidate]) -> list[Rescored]:
        return await vector_codes.rescore(client, org_id, part, queries)

    rescoring = await vector_leg.rescore_rounds([candidates], send=send)
    return candidates, rescoring.rescored
