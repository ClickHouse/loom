"""The grants' Postgres head (`server.core.pg_grants`), on a database of the test's own
(LOOM_PG_DSN): a write stores the whole row, versioned by Postgres above the row it
replaces, and moves the org's grants generation; a user erasure deletes the user's rows and
blanks the rows the user issued; the in-use reads see a live grant, and an org whose only
rows are grants; SCIM's search of every org reads the indexes the migration made; and, with
the test ClickHouse (LOOM_CH_*), a revoke another process writes is refused here within a
second with no ClickHouse statement on the grants, and the boot copy takes every ClickHouse
row, revoked and pending ones too, skips a subject Postgres cannot store and empties the
ClickHouse table, which a second boot leaves as it is."""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing as mp
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from server.core import ch, grant_cache, mode_steps, pg, pg_grants, pg_listen
from server.core.ch import CHClient
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = "grants-head"
AT = datetime(2030, 5, 6, 7, 8, 9)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        grant_cache.clear()
        try:
            yield target
        finally:
            grant_cache.clear()
            await pg.close_pool()


async def _fetch(dsn: str, sql: str, *args: object) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(dsn)
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await conn.close()


async def _generation(dsn: str, org: str = ORG) -> int:
    rows = await _fetch(
        dsn,
        "SELECT generation FROM loom.cache_generations WHERE org = $1 AND kind = $2",
        org,
        grant_cache.GRANTS,
    )
    return int(rows[0]["generation"]) if rows else 0


async def _heads(org: str = ORG) -> dict[tuple[str, str], dict[str, Any]]:
    rows = await pg_grants.rows("SELECT * FROM loom.namespace_grants WHERE org = $1", org)
    return {(r["namespace"], r["subject"]): r for r in rows}


def _grant(**over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": "team",
        "subject": "Ann@Example.com",
        "role": "writer",
        "granted_at": AT,
        "granted_by": "admin@example.com",
        "revoked_at": None,
        "status": "active",
        "pending_role": "admin",
        "pending_since": AT,
        "version": 1,
        **over,
    }


async def test_a_write_stores_the_row_whole_and_moves_the_grants_generation(dsn: str) -> None:
    before = time.time_ns()
    await pg_grants.write([_grant()])
    stored = (await _heads())[("team", "Ann@Example.com")]
    for column, value in _grant().items():
        if column != "version":
            assert stored[column] == value, column
    # Postgres sets the version, on its clock, whatever the writer sent.
    assert stored["version"] >= before - 10**9
    assert await _generation(dsn) == 1


async def test_a_later_write_replaces_the_row_whole_above_its_version(dsn: str) -> None:
    await pg_grants.write([_grant()])
    first = (await _heads())[("team", "Ann@Example.com")]
    revoke = {k: v for k, v in _grant(revoked_at=AT).items() if k not in ("pending_role",)}
    await pg_grants.write([{**revoke, "version": 0}])
    second = (await _heads())[("team", "Ann@Example.com")]
    assert second["revoked_at"] == AT
    assert second["pending_role"] is None  # left out: the column's default
    assert second["version"] > first["version"]
    assert await _generation(dsn) == 2


async def test_a_user_erasure_deletes_the_users_rows_and_blanks_the_rows_it_issued(
    dsn: str,
) -> None:
    from server.erasure.store import steps_principals
    from server.identity.app import grants
    from server.identity.store import grants as grants_repo

    await pg_grants.write(
        [
            _grant(subject="user:u1", revoked_at=AT, pending_role=None),
            _grant(namespace="other", subject="user:u1", revoked_at=AT, pending_role=None),
            _grant(subject="bob@example.com", granted_by="user:u1"),
            _grant(subject="carol@example.com"),
        ]
    )
    before = await _generation(dsn)
    issued = await grants_repo.rows_granted_by(ORG, "user:u1")
    assert [r["subject"] for r in issued] == ["bob@example.com"]
    assert await grants.forget_granter(ORG, "user:u1") == 1
    assert await steps_principals.delete_grant_rows_of_user(ORG, "u1") == 2
    heads = await _heads()
    assert sorted(heads) == [("team", "bob@example.com"), ("team", "carol@example.com")]
    assert heads[("team", "bob@example.com")]["granted_by"] == ""
    assert heads[("team", "carol@example.com")]["granted_by"] == "admin@example.com"
    assert await _generation(dsn) == before + 2


async def test_the_in_use_reads_see_a_live_grant_and_an_org_of_grants_alone(dsn: str) -> None:
    from server.erasure.store import steps_pg

    await pg_grants.write([_grant(namespace="live"), _grant(namespace="gone", revoked_at=AT)])
    assert await steps_pg.pg_holds_namespace(ORG, "live")
    assert not await steps_pg.pg_holds_namespace(ORG, "gone")
    revoked_only = unique_org("grants-org")
    await pg_grants.write([_grant(org=revoked_only, revoked_at=AT)])
    assert await steps_pg.pg_holds_org(revoked_only)
    assert not await steps_pg.pg_holds_org(unique_org("grants-none"))


async def test_scims_search_of_every_org_reads_the_subject_and_owner_indexes(dsn: str) -> None:
    from server.auth import scim

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("SET enable_seqscan = off")
        plan = "\n".join(
            r[0] for r in await conn.fetch("EXPLAIN " + scim._PG_ORGS_BEYOND, "a@x.io", ["o"])
        )
    finally:
        await conn.close()
    assert "namespace_grants_by_subject" in plan
    assert "namespaces_owner_active" in plan


# -- with the test ClickHouse -------------------------------------------------------------


@pytest.fixture
async def client(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    monkeypatch.setattr(ch, "get_client", lambda: conn)
    try:
        yield conn
    finally:
        await conn.disconnect()


def _revoke_elsewhere(dsn: str, row: dict[str, Any], out: Any) -> None:
    """Another process's revoke, on its own pool; the wall time its write returned."""
    settings.pg_dsn = dsn
    settings.storage_authority = "postgres"

    async def main() -> None:
        try:
            await pg_grants.write([row])
            out.put(time.time())
        finally:
            await pg.close_pool()

    asyncio.run(main())


async def _grants_statements(client: CHClient, since: datetime) -> list[str]:
    await client.execute("SYSTEM FLUSH LOGS")
    rows = await client.query_all(
        "SELECT query FROM system.query_log WHERE event_time >= {since:DateTime} "
        "AND type = 'QueryStart' AND positionCaseInsensitive(query, 'namespace_grants') > 0 "
        "AND positionCaseInsensitive(query, 'system.query_log') = 0",
        params={"since": since},
    )
    return [str(r["query"]) for r in rows]


@pytest.mark.usefixtures("ch_target_required")
async def test_a_revoke_in_another_process_is_refused_here_within_a_second(
    dsn: str, client: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("grants-revoke")
    # Only a notice can move the mark within the window: the poll and the maps wait longer.
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 30.0)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 600.0)
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 600.0)
    since = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = _grant(org=org, subject="alice@example.com", pending_role=None, pending_since=None)
    await pg_grants.write([row])
    await pg_listen.poll()
    task = pg_listen.start()
    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    writer = ctx.Process(target=_revoke_elsewhere, args=(dsn, {**row, "revoked_at": AT}, out))
    try:
        assert (await grant_cache.grant_map(org, "alice@example.com")).rank("team")
        writer.start()  # a spawned interpreter imports the server first: seconds
        deadline = time.monotonic() + 60
        while (await grant_cache.grant_map(org, "alice@example.com")).rank("team"):
            assert time.monotonic() < deadline, "the revoke was never heard"
            await asyncio.sleep(0.02)
        refused_at = time.time()
        written_at = await asyncio.to_thread(out.get, True, 30)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.to_thread(writer.join, 30)
    assert refused_at - written_at < 1.0
    assert await _grants_statements(client, since) == []


@pytest.mark.usefixtures("ch_target_required")
async def test_the_copy_takes_every_row_skips_what_it_cannot_store_and_empties_clickhouse(
    dsn: str, client: CHClient
) -> None:
    org = unique_org("grants-copy")
    live = _grant(org=org, subject="ann@example.com", version=11)
    revoked = _grant(org=org, subject="bob@example.com", revoked_at=AT, version=12)
    pending = _grant(org=org, subject="cat@example.com", status="pending", version=13)
    unstorable = _grant(org=org, subject="dan\x00@example.com", version=14)
    await client.insert(
        "loom.namespace_grants", [live, revoked, pending, unstorable], settings={"async_insert": 0}
    )
    name = f"test_copy:{org}"
    await mode_steps.run_once(name, pg_grants.copy_step(client))

    heads = await _heads(org)
    assert sorted(heads) == [
        ("team", "ann@example.com"),
        ("team", "bob@example.com"),
        ("team", "cat@example.com"),
    ]
    for source in (live, revoked, pending):
        head = heads[("team", source["subject"])]
        for column in pg_grants.NAMES:
            assert head[column] == source[column], column
    counted = (
        "SELECT count() AS n FROM loom.namespace_grants SETTINGS select_sequential_consistency = 1"
    )
    assert (await client.query_one(counted, {}) or {})["n"] == 0

    # A second boot finds the step passed: its clear does not run again.
    await client.insert("loom.namespace_grants", [live], settings={"async_insert": 0})
    try:
        await mode_steps.run_once(name, pg_grants.copy_step(client))
        assert (await client.query_one(counted, {}) or {})["n"] == 1
    finally:
        await pg_grants.empty_clickhouse(client)
