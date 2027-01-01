"""The ClickHouse fence of `loom cell move apply` (server/cli/cell_move_fence.py) on a
database standing for the source cell: the constraint refuses each insert of the org's
rows, with the error `server/core/ch.py` reads as a move's refusal, and passes every other
org's; every server shows it before the fence counts as up; an unfinished mutation naming
the org is found; a drop removes every run's constraint of the move, after which the org's
inserts pass again; and a sync with a replica of the cluster down fails once within its
bound, as does an ON CLUSTER statement `execute` sends that names no output mode or names
one that fails, such as 'throw'.

Needs LOOM_CH_HOST."""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from server.cli import cell_move_fence as fence
from server.core import ch, patch_parts
from server.core.ch import ExternalCHClient
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code
from tests.integration._resources import REPLICA_DOWN, ch_target, replica_down_since

MOVE_ID, OWNER, LATER = "c" * 32, "d" * 32, "e" * 32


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


async def _sent(client: Any, since: datetime, statement: str, mark: str) -> int:
    """How many times a statement holding `statement` and `mark` was sent from `since`."""
    await client.execute("SYSTEM FLUSH LOGS query_log")
    [row] = await client.query_all(
        "SELECT count() AS n FROM system.query_log"
        " WHERE event_time_microseconds >= {at:DateTime64(3)}"
        " AND type != 'QueryStart' AND is_initial_query"
        " AND position(query, {s:String}) > 0 AND position(query, {m:String}) > 0",
        {"at": since, "s": statement, "m": mark},
    )
    return int(row["n"])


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
        since = await replica_down_since(client)
        await client.execute(
            f"CREATE TABLE {db}.synced (org String, id UInt64) ENGINE = "
            f"ReplicatedMergeTree('/loom_it/{db}/synced', 'r1') ORDER BY (org, id)"
        )
        synced = fence.Fenced(db, "synced", "ReplicatedMergeTree")
        started = time.monotonic()
        with pytest.raises(Exception) as failed:
            await fence.sync(fence.Side(client, REPLICA_DOWN, 2), [synced], 3)
        took = time.monotonic() - started
        sent = await _sent(client, since, "SYSTEM SYNC REPLICA", synced.physical)
    assert error_code(failed.value) == TIMEOUT_EXCEEDED_CODE, failed.value
    assert sent == 1
    assert took < 6  # one wait of its 3 s bound


@pytest.mark.asyncio
async def test_an_on_cluster_statement_that_names_no_mode_fails_once() -> None:
    """Fails when `execute` leaves an ON CLUSTER statement on the server's 'throw': the row
    of the replica that finished goes out first and the timeout of the one that is down
    comes mid-body, so the client sends the statement again and fails as unavailable, with
    no code, after twice its bound."""
    async with _source() as (client, _db):
        since = await replica_down_since(client)
        qid = uuid.uuid4().hex
        started = time.monotonic()
        with pytest.raises(Exception) as failed:
            await client.execute(
                f"KILL QUERY ON CLUSTER {REPLICA_DOWN} WHERE query_id = '{qid}' SYNC",
                settings={"distributed_ddl_task_timeout": 3},
            )
        took = time.monotonic() - started
        sent = await _sent(client, since, "KILL QUERY", qid)
    assert error_code(failed.value) == TIMEOUT_EXCEEDED_CODE, failed.value
    assert sent == 1
    assert took < 6  # one wait of its 3 s bound


@pytest.mark.asyncio
async def test_a_named_mode_that_sends_rows_fails_once() -> None:
    """Fails when a caller's mode that sends status rows is not read whole: the timeout of
    the replica that is down comes mid-body after the other's row, and the client sends the
    statement again. A flush of the part log, whose mode reads a replica that is down as
    NULL at once, still passes."""
    async with _source() as (client, db):
        since = await replica_down_since(client)
        await client.execute(
            f"CREATE TABLE {db}.synced (org String, id UInt64) ENGINE = "
            f"ReplicatedMergeTree('/loom_it/{db}/synced', 'r1') ORDER BY (org, id)"
        )
        started = time.monotonic()
        with pytest.raises(Exception) as failed:
            await client.execute(
                f"SYSTEM SYNC REPLICA ON CLUSTER {REPLICA_DOWN} {db}.synced LIGHTWEIGHT",
                settings={
                    "distributed_ddl_output_mode": "throw",
                    "distributed_ddl_task_timeout": 3,
                },
            )
        took = time.monotonic() - started
        sent = await _sent(client, since, "SYSTEM SYNC REPLICA", f"{db}.synced")
        await patch_parts.flush_part_log(cluster=REPLICA_DOWN, ch=client)
    assert error_code(failed.value) == TIMEOUT_EXCEEDED_CODE, failed.value
    assert sent == 1
    assert took < 6  # one wait of its 3 s bound
