"""The ClickHouse copy engine of `loom cell move precopy` and `apply`'s change detection
(server/cli/cell_move_copy.py) between two databases of one server, standing for two cells.

Needs LOOM_CH_HOST, whose server runs a Keeper, and LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
import tempfile
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import cell_move, cell_move_copy
from server.cli import cell_move_apply as apply
from server.cli import cell_move_fence as fence
from server.core.ch import ExternalCHClient
from tests.integration._pg_database import own_database
from tests.integration._resources import ch_target

MOVE = cell_move_copy.Move("c" * 32, "d" * 32, "x")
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
    "CREATE TABLE {db}.probe_coded (org String, id UInt64, "
    "v Array(BFloat16) CODEC(Quantized('rabitq', 8, 0))) "
    f"ENGINE = MergeTree ORDER BY (org, id) {_WINDOW}",
)
# A Quantized column is created only with the codec on.
_CODEC = {"enable_quantized_codec": 1}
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
    "INSERT INTO {db}.probe_coded SELECT o, number, "
    "arrayMap(i -> toBFloat16(sin(number + i)), range(8)) FROM numbers(4) "
    "ARRAY JOIN ['x', 'y'] AS o",
)
# The table each probe stands for in a cell's inventory, and whether it is staged.
_STAGED = {"probe_source": True, "probe_counts": True, "probe_coded": True}
_READ = {
    "probe": "SELECT *, loud FROM {db}.probe WHERE org = {org:String} ORDER BY id",
    "probe_latest": "SELECT * FROM {db}.probe_latest FINAL WHERE org = {org:String} ORDER BY id",
    "probe_states": "SELECT org, day, uniqMerge(users) FROM {db}.probe_states "
    "WHERE org = {org:String} GROUP BY org, day ORDER BY day",
    "probe_projected": "SELECT * FROM {db}.probe_projected WHERE org = {org:String} ORDER BY id",
    "probe_source": "SELECT * FROM {db}.probe_source WHERE org = {org:String} ORDER BY id",
    "probe_counts": "SELECT org, sum(n) FROM {db}.probe_counts WHERE org = {org:String} "
    "GROUP BY org",
    "probe_coded": "SELECT * FROM {db}.probe_coded WHERE org = {org:String} ORDER BY id",
}


def _client(database: str, cls: type[ExternalCHClient] = ExternalCHClient) -> ExternalCHClient:
    found = ch_target()
    return cls(
        host=found["host"],
        port=found["port"],
        secure=found["secure"],
        database=database,
        username=found["username"],
        password=found["password"],
    )


@contextlib.asynccontextmanager
async def _cells(
    tables: tuple[str, ...] = _TABLES, rows: tuple[str, ...] = _ROWS, engine: str = ""
) -> AsyncIterator[tuple[Any, Any, dict[str, str], dict[str, str]]]:
    """Two databases of `engine` with `tables`, the source's holding `rows` (of `x` and
    `y`), and a client on each."""
    suffix = uuid.uuid4().hex[:10]
    names = {"source": f"move_src_{suffix}", "target": f"move_dst_{suffix}"}
    admin = _client("default")
    await admin.connect()
    try:
        for db in names.values():
            await admin.execute(f"CREATE DATABASE {db} {engine}".replace("{db}", db))
            for sql in tables:
                await admin.execute(sql.replace("{db}", db), settings=_CODEC)
        for sql in rows:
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
    """The units of `name` a pass copied, each one recorded."""
    table = await cell_move_copy.ch_table(
        source, target, f"loom.{name}", dbs, staged=_STAGED.get(name, False)
    )
    copied, unrecorded = await cell_move_copy.copy_ch_table(
        source, target, pg_conn, MOVE, table, threads=2
    )
    assert unrecorded == 0, name
    return copied


async def _units(pg_conn: Any) -> dict[str, int]:
    recorded = await pg_conn.fetch(
        "SELECT source_table, count(*) AS n FROM loom.cell_move_units "
        "WHERE org = 'x' AND move_id = $1 AND fingerprint LIKE 'f1:%' GROUP BY source_table",
        MOVE.move_id,
    )
    return {r["source_table"]: r["n"] for r in recorded}


@pytest.mark.asyncio
async def test_each_unit_lands_as_the_source_holds_it_and_is_recorded() -> None:
    import asyncpg

    async with own_database() as dsn, _cells() as (source, target, src, dst):
        pg_conn = await asyncpg.connect(dsn)
        try:
            dbs = cell_move_copy.Databases(src, dst)
            # An earlier move's row of x in a partition the source lacks, and y's own.
            await target.execute(
                f"INSERT INTO {dst['loom']}.probe (org, id, at, body, tags, m) VALUES "
                "('x', 99, '2031-06-01', 'stray', [], map()), ('y', 98, '2031-06-01', 'y', [], map())"
            )
            await target.execute(
                f"INSERT INTO {dst['loom']}.probe_projected VALUES ('x', 99, 'stray')"
            )
            for name in _READ:
                table = await cell_move_copy.ch_table(
                    source, target, f"loom.{name}", dbs, staged=_STAGED.get(name, False)
                )
                assert table.projected == (name == "probe_projected")
                merges = name in ("probe_latest", "probe_states", "probe_counts")
                assert (table.source_final, table.target_final) == (merges, merges)
                await cell_move_copy.clear_ch(target, table.at_target, MOVE.org)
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
                assert await _units(pg_conn) == {f"loom.{n}": u for n, u in units.items()}
            # The staged copy fired no view at the target: its counts are the copied ones.
            assert await _rows(target, dst["loom"], "probe_counts", "x") == [("x", 5)]
            leftover = await target.query_one(
                "SELECT count() AS n FROM system.tables "
                "WHERE database = {db:String} AND startsWith(name, '_cell_move_')",
                {"db": dst["loom"]},
            )
            assert leftover["n"] == 0

            # x's rows of one month deleted at the source: the next pass deletes that unit
            # at the target with its record, and leaves y's rows of the month.
            await target.execute(
                f"INSERT INTO {dst['loom']}.probe (org, id, at, body, tags, m) VALUES "
                "('y', 97, '2030-01-15', 'y', [], map())"
            )
            await source.execute(
                f"DELETE FROM {src['loom']}.probe WHERE org = 'x' AND toYYYYMM(at) = 203001",
                settings={"lightweight_deletes_sync": 2},
            )
            assert await _copy(source, target, pg_conn, dbs, "probe") == 5
            assert await _rows(target, dst["loom"], "probe", "x") == await _rows(
                source, src["loom"], "probe", "x"
            )
            assert len(await _rows(target, dst["loom"], "probe", "y")) == 2
            assert (await _units(pg_conn))["loom.probe"] == 5
        finally:
            await pg_conn.close()


@pytest.mark.asyncio
async def test_a_replicated_cells_unit_lands_again_on_the_next_pass() -> None:
    # A replicated cell's databases are Replicated (`preflight.require_replicated_databases`):
    # its staging table is a copy of the table's engine, whose partitions move into the
    # table. The next pass copies the unchanged rows again after their delete, which an
    # attach would drop as a duplicate of the parts it attached before.
    import asyncpg

    tables = (
        "CREATE TABLE {db}.probe_source (org String, id UInt64) ENGINE = ReplicatedMergeTree "
        "PARTITION BY id % 2 ORDER BY (org, id)",
    )
    rows = (
        "INSERT INTO {db}.probe_source SELECT o, number FROM numbers(4) ARRAY JOIN ['x', 'y'] AS o",
    )
    engine = "ENGINE = Replicated('/clickhouse/databases/{db}', 's1', 'r1')"
    async with own_database() as dsn, _cells(tables, rows, engine) as (source, target, src, dst):
        pg_conn = await asyncpg.connect(dsn)
        try:
            dbs = cell_move_copy.Databases(src, dst)
            for _ in range(2):
                assert await _copy(source, target, pg_conn, dbs, "probe_source") == 2
                assert await _rows(target, dst["loom"], "probe_source", "x") == await _rows(
                    source, src["loom"], "probe_source", "x"
                )
            assert await _units(pg_conn) == {"loom.probe_source": 2}
        finally:
            await pg_conn.close()


class _DeduplicationOff(ExternalCHClient):
    """A client whose session turns insert deduplication off, as the deployment's own
    client does (`server.core.ch._make_driver`), on a server where that switch decides:
    `deduplicate_insert` at `backward_compatible_choice`, as a profile or a `compatibility`
    level from before its `enable` default sets it."""

    async def connect(self) -> None:
        await super().connect()
        self._client.set_client_setting("insert_deduplicate", 0)
        listed = await self.query_one(
            "SELECT count() AS n FROM system.settings WHERE name = 'deduplicate_insert'"
        )
        if listed is not None and int(listed["n"]):
            self._client.set_client_setting("deduplicate_insert", "backward_compatible_choice")


@pytest.mark.asyncio
async def test_a_resent_block_lands_once_on_a_client_that_turns_deduplication_off() -> None:
    async with _cells() as (source, _, src, dst):
        target = _client(dst["loom"], _DeduplicationOff)
        await target.connect()
        try:
            # A table no view reads: a view's target rows count in the rows an insert wrote.
            physical = f"{dst['loom']}.probe_projected"
            # The session's own switch is off: the same rows sent twice land twice.
            for _ in range(2):
                await target.execute(f"INSERT INTO {physical} VALUES ('z', 1, 'b')")
            assert len(await _rows(target, dst["loom"], "probe_projected", "z")) == 2

            table = await cell_move_copy.ch_table(
                source,
                target,
                "loom.probe_projected",
                cell_move_copy.Databases(src, dst),
                staged=False,
            )
            with tempfile.SpooledTemporaryFile() as block:
                await cell_move_copy._read(
                    source, table, {"org": "x", "p": "all", "threads": 1}, block
                )
                written = [
                    await target.insert_native(physical, table.columns, block, token="t/1")
                    for _ in range(2)
                ]
            assert written[0] == 4
            assert await _rows(target, dst["loom"], "probe_projected", "x") == await _rows(
                source, src["loom"], "probe_projected", "x"
            )
        finally:
            await target.disconnect()


@pytest.mark.asyncio
async def test_a_takeover_ends_the_statements_of_the_replaced_process() -> None:
    import asyncio

    from server.core import remote_ch

    found = ch_target()
    tag = f"loom-replaced-{uuid.uuid4().hex}"
    replaced = await remote_ch.driver_client(
        host=found["host"],
        port=found["port"],
        secure=found["secure"],
        username=found["username"],
        password=found["password"],
        client_name=tag,
    )
    killer = _client("default")
    await killer.connect()
    try:
        running = asyncio.create_task(
            replaced.query("SELECT sleepEachRow(1) FROM numbers(300) SETTINGS max_block_size = 1")
        )
        for _ in range(100):
            seen = await killer.query_one(
                "SELECT count() AS n FROM system.processes "
                "WHERE position(http_user_agent, {tag:String}) > 0",
                {"tag": tag},
            )
            if seen["n"]:
                break
            await asyncio.sleep(0.1)
        assert seen["n"] == 1
        await cell_move.end_statements(killer, tag, "default")
        with pytest.raises(Exception, match="QUERY_WAS_CANCELLED|cancelled|killed"):
            await running
    finally:
        await killer.disconnect()
        await replaced.close()


@pytest.mark.asyncio
async def test_a_takeover_of_a_process_that_runs_nothing_passes() -> None:
    # A replaced owner has usually exited: from 26.12 a KILL that matches nothing raises
    # NOTHING_TO_KILL unless `kill_throw_if_noop` is off.
    killer = _client("default")
    await killer.connect()
    try:
        await cell_move.end_statements(killer, f"loom-gone-{uuid.uuid4().hex}", "default")
    finally:
        await killer.disconnect()


def _apply_run(source: Any, target: Any, pg_conn: Any, dbs: Any, tables: Any) -> apply.Run:
    """An `apply` run over two databases of one server, for its change detection."""
    limits = apply.Limits(max_window=60.0, drain_timeout=30.0, wait=10.0)
    cells = SimpleNamespace(source_ch=source, target_ch=target, target_pg=pg_conn)
    return apply.Run(
        cells=cells,  # type: ignore[arg-type]
        directory=None,  # type: ignore[arg-type]
        ident=MOVE,
        limits=limits,
        pg_tables=[],
        pg_window=[],
        ch_tables=list(tables),
        ch_window=[],
        fmt="binary",
        c1=fence.Side(source),
        fenced=[],
        sets=cell_move_copy.PartSets(fence.Side(source), fence.Side(target), dbs, 2),
        pause=apply.Pause(limits.max_window),
    )


@pytest.mark.asyncio
async def test_change_detection_reads_a_unit_only_where_the_orgs_parts_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    reads: list[tuple[str, str]] = []
    real = cell_move_copy.unit_fingerprint

    async def _fingerprint(
        client: Any, table: Any, org: str, p: str, *, target: bool, threads: int
    ) -> str:
        reads.append(("c2" if target else "c1", p))
        return await real(client, table, org, p, target=target, threads=threads)

    monkeypatch.setattr(cell_move_copy, "unit_fingerprint", _fingerprint)
    async with own_database() as dsn, _cells() as (source, target, src, dst):
        pg_conn = await asyncpg.connect(dsn)
        try:
            dbs = cell_move_copy.Databases(src, dst)
            table = await cell_move_copy.ch_table(source, target, "loom.probe", dbs, staged=False)
            run = _apply_run(source, target, pg_conn, dbs, [table])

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

            # Another org's write into a partition that holds the org's rows writes a part
            # of its own: the org's parts are as they were, so nothing is read.
            await source.execute(
                f"INSERT INTO {src['loom']}.probe (org, id, at, body, tags, m) "
                "VALUES ('y', 100, '2030-01-15', 'y', [], map())"
            )
            assert await _differs() == [] and reads == []

            # A merge that folds a part holding the org's rows changes the org's set at C1:
            # read once, then not.
            await source.execute(f"SYSTEM START MERGES {src['loom']}.probe")
            await source.execute(f"OPTIMIZE TABLE {src['loom']}.probe PARTITION ID '203001' FINAL")
            assert await _differs() == [] and reads == [("c1", "203001")]
            assert await _differs() == [] and reads == []

            await source.execute(f"SYSTEM START MERGES {dst['loom']}.probe")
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


@pytest.mark.asyncio
async def test_change_detection_sends_no_list_of_the_other_orgs_partitions() -> None:
    # A table partitioned by org holds a partition of every org of the cell: a list of them,
    # sent as a parameter, would pass the server's limit on one form field.
    import asyncpg

    async with own_database() as dsn, _cells() as (source, target, src, dst):
        for db in (src["loom"], dst["loom"]):
            await source.execute(
                f"CREATE TABLE {db}.probe_orgs (org String, id UInt64) ENGINE = MergeTree "
                f"PARTITION BY org ORDER BY (org, id) {_WINDOW}"
            )
            await source.execute(
                f"INSERT INTO {db}.probe_orgs SELECT concat('other-', toString(number)), "
                "number FROM numbers(4000) SETTINGS max_partitions_per_insert_block = 4000"
            )
        await source.execute(f"INSERT INTO {src['loom']}.probe_orgs VALUES ('x', 1), ('x', 2)")
        pg_conn = await asyncpg.connect(dsn)
        try:
            dbs = cell_move_copy.Databases(src, dst)
            table = await cell_move_copy.ch_table(
                source, target, "loom.probe_orgs", dbs, staged=False
            )
            run = _apply_run(source, target, pg_conn, dbs, [table])
            differ = await apply.ch_differs(run, [table], target_too=True)
            assert len(differ) == 1
            await apply.copy_ch(run, differ)
            assert await apply.ch_differs(run, [table], target_too=True) == []
            assert await _rows_of(target, dst["loom"]) == [("x", 1), ("x", 2)]
        finally:
            await pg_conn.close()


async def _rows_of(client: Any, db: str) -> list[tuple[Any, ...]]:
    rows = await client.query_all(
        f"SELECT org, id FROM {db}.probe_orgs WHERE org = 'x' ORDER BY id"
    )
    return [tuple(r.values()) for r in rows]
