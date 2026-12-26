"""The ClickHouse copy engine of `loom cell move precopy` (server/cli/cell_move_copy.py)
between two databases of one server, standing for two cells: the first pass's clear
empties the org at the target and leaves other orgs; each partition's unit lands as the
source holds it, read with FINAL on an engine that merges rows, with aggregate states and
computed columns; a table with a projection is deleted by mutation; a view's source and
target are staged, so the target's view does not fire on the copy; every unit is recorded
with its fingerprint; and a second pass under the same owner, whose first attempt's token
the target already holds, still lands each unit once. `apply`'s change detection reads a
unit again only where its partition's part set changed, and finds each of the org's writes
at either cell.

Needs LOOM_CH_HOST and LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import cell_move_apply as apply
from server.cli import cell_move_copy as copy
from server.cli import cell_move_fence as fence
from server.core.ch import ExternalCHClient
from tests.integration._pg_database import own_database
from tests.integration._resources import ch_target

MOVE = copy.Move("c" * 32, "d" * 32, "x")
_WINDOW = "SETTINGS non_replicated_deduplication_window = 1000"
_TABLES = (
    "CREATE TABLE {db}.probe (org String, id UInt64, at DateTime64(3, 'UTC'), body String, "
    "tags Array(String), m Map(String, UInt8), loud String MATERIALIZED upper(body)) "
    f"ENGINE = MergeTree PARTITION BY toYYYYMM(at) ORDER BY (org, id) {_WINDOW}",
    "CREATE TABLE {db}.probe_latest (org String, id UInt64, version UInt64, body String) "
    f"ENGINE = ReplacingMergeTree(version) ORDER BY (org, id) {_WINDOW}",
    "CREATE TABLE {db}.probe_states (org String, day Date, users AggregateFunction(uniq, "
    "String)) ENGINE = AggregatingMergeTree PARTITION BY toYear(day) ORDER BY (org, day) "
    f"{_WINDOW}",
    "CREATE TABLE {db}.probe_projected (org String, id UInt64, body String, "
    "PROJECTION by_body (SELECT * ORDER BY body)) "
    f"ENGINE = MergeTree ORDER BY (org, id) {_WINDOW}",
    "CREATE TABLE {db}.probe_source (org String, id UInt64) "
    f"ENGINE = MergeTree ORDER BY (org, id) {_WINDOW}",
    "CREATE TABLE {db}.probe_counts (org String, n UInt64) "
    f"ENGINE = SummingMergeTree ORDER BY org {_WINDOW}",
    "CREATE MATERIALIZED VIEW {db}.probe_counts_mv TO {db}.probe_counts AS "
    "SELECT org, count() AS n FROM {db}.probe_source GROUP BY org",
)
_ROWS = (
    "INSERT INTO {db}.probe (org, id, at, body, tags, m) SELECT o, number, "
    "toDateTime64('2030-01-01', 3, 'UTC') + toIntervalDay(number * 31), concat('b', "
    "toString(number)), ['t', o], map('k', toUInt8(number)) FROM numbers(6) "
    "ARRAY JOIN ['x', 'y'] AS o",
    "INSERT INTO {db}.probe_latest SELECT o, number, 1, 'old' FROM numbers(3) "
    "ARRAY JOIN ['x', 'y'] AS o",
    "INSERT INTO {db}.probe_latest SELECT o, number, 2, 'new' FROM numbers(2) "
    "ARRAY JOIN ['x', 'y'] AS o",
    "INSERT INTO {db}.probe_states SELECT o, toDate('2030-01-01') + number * 200, "
    "uniqState(toString(number)) FROM numbers(3) ARRAY JOIN ['x', 'y'] AS o "
    "GROUP BY o, number",
    "INSERT INTO {db}.probe_projected SELECT o, number, toString(number) FROM numbers(4) "
    "ARRAY JOIN ['x', 'y'] AS o",
    "INSERT INTO {db}.probe_source SELECT o, number FROM numbers(5) ARRAY JOIN ['x', 'y'] AS o",
)
# The table each probe stands for in a cell's inventory, and whether it is staged.
_STAGED = {"probe_source": True, "probe_counts": True}
_READ = {
    "probe": "SELECT *, loud FROM {db}.probe WHERE org = {org:String} ORDER BY id",
    "probe_latest": "SELECT * FROM {db}.probe_latest FINAL WHERE org = {org:String} ORDER BY id",
    "probe_states": "SELECT org, day, uniqMerge(users) FROM {db}.probe_states "
    "WHERE org = {org:String} GROUP BY org, day ORDER BY day",
    "probe_projected": "SELECT * FROM {db}.probe_projected WHERE org = {org:String} ORDER BY id",
    "probe_source": "SELECT * FROM {db}.probe_source WHERE org = {org:String} ORDER BY id",
    "probe_counts": "SELECT org, sum(n) FROM {db}.probe_counts WHERE org = {org:String} "
    "GROUP BY org",
}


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
async def _cells() -> AsyncIterator[tuple[Any, Any, dict[str, str], dict[str, str]]]:
    """Two databases with the probe tables, the source's holding rows of `x` and `y`,
    and a client on each."""
    suffix = uuid.uuid4().hex[:10]
    names = {"source": f"move_src_{suffix}", "target": f"move_dst_{suffix}"}
    admin = _client("default")
    await admin.connect()
    try:
        for db in names.values():
            await admin.execute(f"CREATE DATABASE {db}")
            for sql in _TABLES:
                await admin.execute(sql.replace("{db}", db))
        for sql in _ROWS:
            await admin.execute(sql.replace("{db}", names["source"]))
        source, target = _client(names["source"]), _client(names["target"])
        await source.connect()
        await target.connect()
        try:
            yield source, target, {"loom": names["source"]}, {"loom": names["target"]}
        finally:
            await source.disconnect()
            await target.disconnect()
    finally:
        for db in names.values():
            await admin.execute(f"DROP DATABASE IF EXISTS {db} SYNC")
        await admin.disconnect()


async def _rows(client: Any, db: str, table: str, org: str) -> list[tuple[Any, ...]]:
    rows = await client.query_all(_READ[table].replace("{db}", db), {"org": org})
    return [tuple(r.values()) for r in rows]


async def _copy(source: Any, target: Any, pg_conn: Any, dbs: Any, name: str) -> int:
    table = await copy.ch_table(
        source, target, f"loom.{name}", dbs, staged=_STAGED.get(name, False)
    )
    units = await copy.ch_units(source, table, MOVE.org)
    for p in units:
        fingerprint = await copy.copy_ch_unit(source, target, pg_conn, MOVE, table, p)
        assert fingerprint.startswith("f1:")
    await copy.drop_staging(target, table)
    return len(units)


@pytest.mark.asyncio
async def test_each_unit_lands_as_the_source_holds_it_and_is_recorded() -> None:
    import asyncpg

    async with own_database() as dsn, _cells() as (source, target, src, dst):
        pg_conn = await asyncpg.connect(dsn)
        try:
            dbs = (src, dst)
            # An earlier move's row of x in a partition the source lacks, and y's own.
            await target.execute(
                f"INSERT INTO {dst['loom']}.probe (org, id, at, body, tags, m) VALUES "
                "('x', 99, '2031-06-01', 'stray', [], map()), ('y', 98, '2031-06-01', 'y', [], map())"
            )
            await target.execute(
                f"INSERT INTO {dst['loom']}.probe_projected VALUES ('x', 99, 'stray')"
            )
            for name in _READ:
                table = await copy.ch_table(
                    source, target, f"loom.{name}", dbs, staged=_STAGED.get(name, False)
                )
                assert table.projected == (name == "probe_projected")
                assert table.final == (name in ("probe_latest", "probe_states", "probe_counts"))
                await copy.clear_ch(target, table, MOVE.org)
            assert await _rows(target, dst["loom"], "probe", "x") == []
            assert len(await _rows(target, dst["loom"], "probe", "y")) == 1

            for second_pass in (False, True):
                units = {}
                for name in _READ:
                    units[name] = await _copy(source, target, pg_conn, dbs, name)
                for name in _READ:
                    assert await _rows(target, dst["loom"], name, "x") == await _rows(
                        source, src["loom"], name, "x"
                    ), (name, second_pass)
                assert units["probe"] == 6  # six months
                recorded = await pg_conn.fetch(
                    "SELECT source_table, count(*) AS n FROM loom.cell_move_units "
                    "WHERE org = 'x' AND move_id = $1 AND fingerprint LIKE 'f1:%' "
                    "GROUP BY source_table",
                    MOVE.move_id,
                )
                assert {r["source_table"]: r["n"] for r in recorded} == {
                    f"loom.{name}": n for name, n in units.items()
                }
            # The staged copy fired no view at the target: its counts are the copied ones.
            assert await _rows(target, dst["loom"], "probe_counts", "x") == [("x", 5)]
            leftover = await target.query_one(
                "SELECT count() AS n FROM system.tables "
                "WHERE database = {db:String} AND startsWith(name, '_cell_move_')",
                {"db": dst["loom"]},
            )
            assert leftover["n"] == 0
        finally:
            await pg_conn.close()


@pytest.mark.asyncio
async def test_change_detection_reads_a_unit_only_where_its_part_set_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    reads: list[tuple[str, str]] = []
    real = copy.fingerprint

    async def _fingerprint(client: Any, table: Any, physical: str, org: str, p: str) -> str:
        reads.append((physical, p))
        return await real(client, table, physical, org, p)

    monkeypatch.setattr(copy, "fingerprint", _fingerprint)
    async with own_database() as dsn, _cells() as (source, target, src, dst):
        pg_conn = await asyncpg.connect(dsn)
        try:
            dbs = (src, dst)
            table = await copy.ch_table(source, target, "loom.probe", dbs, staged=False)
            limits = apply.Limits(max_window=60.0, drain_timeout=30.0, wait=10.0)
            cells = SimpleNamespace(source_ch=source, target_ch=target, target_pg=pg_conn)
            run = apply.Run(
                cells=cells,  # type: ignore[arg-type]
                directory=None,  # type: ignore[arg-type]
                ident=MOVE,
                limits=limits,
                pg_tables=[],
                pg_window=[],
                ch_tables=[table],
                ch_window=[],
                fmt="binary",
                c1=fence.Side(source),
                fenced=[],
                parts=copy.Parts(fence.Side(source), fence.Side(target), dbs),
                pause=apply.Pause(limits.max_window),
            )

            async def _differs(target_too: bool = True) -> list[str]:
                reads.clear()
                return [p for _, p in await apply.ch_differs(run, [table], target_too=target_too)]

            first = await _differs()
            assert len(first) == 6  # six months, none recorded yet
            await apply.copy_ch(run, [(table, p) for p in first])
            for db in (src["loom"], dst["loom"]):
                await source.execute(f"SYSTEM STOP MERGES {db}.probe")
            await _differs()  # takes any part set a merge changed before the stop
            assert await _differs() == [] and reads == []

            # Another org's write changes the partition's set at C1: read once, then not.
            await source.execute(
                f"INSERT INTO {src['loom']}.probe (org, id, at, body, tags, m) "
                "VALUES ('y', 100, '2030-01-15', 'y', [], map())"
            )
            assert await _differs() == [] and reads == [(table.source, "203001")]
            assert await _differs() == [] and reads == []

            for db in (src["loom"], dst["loom"]):
                await source.execute(f"SYSTEM START MERGES {db}.probe")
            # The org's own write at C1, and a stray row of it at C2, each differ.
            await source.execute(
                f"INSERT INTO {src['loom']}.probe (org, id, at, body, tags, m) "
                "VALUES ('x', 101, '2030-01-20', 'x', [], map())"
            )
            await target.execute(
                f"INSERT INTO {dst['loom']}.probe (org, id, at, body, tags, m) "
                "VALUES ('x', 102, '2030-02-20', 'stray', [], map())"
            )
            assert await _differs(target_too=False) == ["203001"]
            assert await _differs() == ["203001", "203002"]
        finally:
            await pg_conn.close()
