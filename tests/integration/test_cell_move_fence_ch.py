"""The ClickHouse fence of `loom cell move apply` (server/cli/cell_move_fence.py) on a
database standing for the source cell: the constraint refuses each insert of the org's
rows, with the error `server/core/ch.py` reads as a move's refusal, and passes every other
org's; every server shows it before the fence counts as up; an unfinished mutation naming
the org is found; a drop removes every run's constraint of the move, after which the org's
inserts pass again; and a sync with a replica of the cluster down fails once within its
bound.

Needs LOOM_CH_HOST."""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.cli import cell_move_fence as fence
from server.core import ch
from server.core.ch import ExternalCHClient
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code
from tests.integration._resources import ch_target

MOVE_ID, OWNER, LATER = "c" * 32, "d" * 32, "e" * 32
# A cluster of this server and a replica that never answers, which CI's ClickHouse lists.
_REPLICA_DOWN = "loom_replica_down"
_REPLICA_DOWN_XML = "dev/clickhouse-ci/replica_down_cluster.xml"


def _client(database: str) -> ExternalCHClient:
    found = ch_target()
    return ExternalCHClient(
        host=found["host"],
        port=found["port"],
        secure=found["secure"],
        database=database,
        username=found["username"],
        password=found["password"],
    )


@contextlib.asynccontextmanager
async def _source() -> AsyncIterator[tuple[Any, str]]:
    db = f"move_fence_{uuid.uuid4().hex[:10]}"
    client = _client("default")
    await client.connect()
    try:
        await client.execute(f"CREATE DATABASE {db}")
        await client.execute(
            f"CREATE TABLE {db}.probe (org String, id UInt64) ENGINE = MergeTree ORDER BY (org, id)"
        )
        await client.execute(f"CREATE VIEW {db}.probe_view AS SELECT * FROM {db}.probe")
        yield client, db
    finally:
        await client.execute(f"DROP DATABASE IF EXISTS {db} SYNC")
        await client.disconnect()


async def _insert(client: Any, db: str, org: str, id_: int) -> None:
    await client.execute(f"INSERT INTO {db}.probe VALUES ('{org}', {id_})")


@pytest.mark.asyncio
async def test_the_constraint_refuses_the_orgs_inserts_until_its_drop() -> None:
    async with _source() as (client, db):
        c1 = fence.Side(client)
        fenced = await fence.tables(
            c1, ["loom.probe", "loom.probe_view", "loom.gone"], {"loom": db}
        )
        assert [(t.table, t.engine) for t in fenced] == [("probe", "MergeTree")]
        constraint = fence.name(MOVE_ID, OWNER)
        assert await fence.unproved(c1, fenced, constraint) == [fenced[0].physical]

        await fence.add(c1, fenced, constraint, "x")
        await fence.prove(c1, fenced, constraint, 5.0)
        await fence.settle(c1, 5.0)
        with pytest.raises(Exception) as refused:
            await _insert(client, db, "x", 1)
        assert ch._move_refusal(refused.value)
        await _insert(client, db, "y", 1)

        # A later run of the move adds its own constraint; the drop takes every run's.
        await fence.add(c1, fenced, fence.name(MOVE_ID, LATER), "x")
        shown = await fence.shown(c1, [db], MOVE_ID)
        assert shown == {fenced[0].physical: {constraint, fence.name(MOVE_ID, LATER)}}
        await fence.drop(c1, [db], MOVE_ID, 10.0)
        assert await fence.shown(c1, [db], MOVE_ID) == {}
        await _insert(client, db, "x", 2)
        rows = await client.query_all(f"SELECT org, id FROM {db}.probe ORDER BY org, id")
        assert [(r["org"], r["id"]) for r in rows] == [("x", 2), ("y", 1)]


@pytest.mark.asyncio
async def test_an_unfinished_mutation_naming_the_org_is_found() -> None:
    async with _source() as (client, db):
        c1 = fence.Side(client)
        await _insert(client, db, "x", 1)
        await client.execute(f"SYSTEM STOP MERGES {db}.probe")
        try:
            await client.execute(
                f"ALTER TABLE {db}.probe DELETE WHERE org = 'x'", settings={"mutations_sync": 0}
            )
            found = await fence.mutations(c1, [db], "x")
            assert len(found) == 1 and found[0].startswith(f"{db}.probe mutation_")
            assert await fence.mutations(c1, [db], "y") == []
        finally:
            await client.execute(f"SYSTEM START MERGES {db}.probe")


@pytest.mark.asyncio
async def test_a_sync_with_a_replica_down_fails_once_within_its_bound() -> None:
    """Fails when the sync sends 'throw': the server sends the row of the replica that
    finished, then the timeout mid-body, which the client takes for a dropped connection, so
    it sends the sync again and fails as unavailable after twice its bound."""
    async with _source() as (client, db):
        [found] = await client.query_all(
            "SELECT count() AS n, now64(3) AS at FROM system.clusters WHERE cluster = {c:String}",
            {"c": _REPLICA_DOWN},
        )
        if not found["n"]:
            pytest.skip(f"this ClickHouse has no {_REPLICA_DOWN} cluster ({_REPLICA_DOWN_XML})")
        await client.execute(
            f"CREATE TABLE {db}.synced (org String, id UInt64) ENGINE = "
            f"ReplicatedMergeTree('/loom_it/{db}/synced', 'r1') ORDER BY (org, id)"
        )
        synced = fence.Fenced(db, "synced", "ReplicatedMergeTree")
        started = time.monotonic()
        with pytest.raises(Exception) as failed:
            await fence.sync(fence.Side(client, _REPLICA_DOWN, 2), [synced], 3)
        took = time.monotonic() - started
        await client.execute("SYSTEM FLUSH LOGS query_log")
        [sent] = await client.query_all(
            "SELECT count() AS n FROM system.query_log"
            " WHERE event_time_microseconds >= {at:DateTime64(3)}"
            " AND type != 'QueryStart' AND is_initial_query"
            " AND position(query, 'SYSTEM SYNC REPLICA') > 0"
            " AND position(query, {t:String}) > 0",
            {"at": found["at"], "t": synced.physical},
        )
    assert error_code(failed.value) == TIMEOUT_EXCEEDED_CODE, failed.value
    assert sent["n"] == 1
    assert took < 6  # one wait of its 3 s bound
