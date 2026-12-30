"""`loom cell move` against fakes of both cells' stores and the router
(server/cli/cell_move.py, server/cli/cell_move_copy.py, server/auth/tenancy.py)."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import tenancy
from server.cli import cell_move, cell_move_copy
from server.core import org_move
from server.core.errors import OrgMovingError, PreconditionFailedError
from server.core.schema.staging_tables import SOURCE_SQL
from server.core.schema.vector_codec_ddl import CODEC_SETTINGS_SQL

MOVE = cell_move_copy.Move("m" * 32, "o" * 32, "x")
TABLE = cell_move_copy.ChTable(
    name="loom.t",
    source="src.t",
    target="dst.t",
    columns=("org", "id"),
    source_final=True,
    target_final=True,
    projected=False,
    staged=False,
)
STAGING = "dst._cell_move_oooooooooooo_t"
DROP = f"DROP TABLE IF EXISTS {STAGING} SYNC SETTINGS max_table_size_to_drop = 0"


class _CH:
    """A client that answers fingerprints, probes, partitions and insert counts from lists,
    logging each call; a probe finds the org unless told otherwise. Its tables are created
    from `ddl` in a database of `database_engine`, under the codec settings `codec`."""

    def __init__(
        self,
        log: list[tuple[str, str]],
        fps: Any = (),
        written: Any = (),
        *,
        found: Any = (),
        partitions: Any = (),
        ddl: str = "CREATE TABLE dst.t (org String) ENGINE = MergeTree ORDER BY org",
        database_engine: str = "Atomic",
        codec: Any = (),
    ) -> None:
        self.log, self.fps, self.written = log, iter(fps), iter(written)
        self.found, self.partitions = iter(found), list(partitions)
        self.ddl, self.database_engine, self.codec = ddl, database_engine, list(codec)
        self.blocks: list[bytes] = []
        self.sent: dict[str, Any] = {}

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        if sql == SOURCE_SQL:
            return {"database_engine": self.database_engine, "create_query": self.ddl}
        if sql.startswith("SELECT count() AS n "):
            self.log.append(("probe", sql.split(" FROM ")[2].split()[0]))
            return {"n": next(self.found, 1)}
        self.log.append(("fingerprint", sql.split(" FROM ")[1].split()[0]))
        n, h = next(self.fps).split(":")
        return {"_cell_move_rows": n, "_cell_move_hash": h}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if sql == CODEC_SETTINGS_SQL:
            return self.codec
        return [{"_cell_move_partition": p} for p in self.partitions]

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: dict[str, Any]) -> AsyncIterator[Any]:
        self.log.append(("read", sql.split(" FROM ")[1].split()[0]))

        async def chunks() -> AsyncIterator[bytes]:
            for chunk in (b"ro", b"ws"):
                yield chunk

        yield chunks()

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
        self.log.append(("execute", sql.split(" WHERE ")[0]))
        if sql.startswith("CREATE TABLE "):
            self.sent[sql] = settings
        return 0

    async def insert_native(self, table: str, columns: Any, block: Any, *, token: str) -> int:
        self.log.append(("insert", token))
        block.seek(0)
        self.blocks.append(block.read())
        return next(self.written)


class _PG:
    """C2's Postgres for a copy: the units it records, and each write to them logged."""

    def __init__(self, log: list[tuple[str, str]], units: Any = ()) -> None:
        self.log, self.units = log, list(units)

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("INSERT INTO loom.cell_move_units"):
            self.log.append(("record", args[5]))
        elif sql.startswith("DELETE FROM loom.cell_move_units"):
            self.log.append(("unrecord", args[-1]))
        elif sql.startswith("DELETE"):
            self.log.append(("delete", sql.split(" WHERE ")[0]))
        return "INSERT 0 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "DISTINCT namespace" in sql:
            return []
        return [{"namespace": n, "partition_id": p} for n, p in self.units]


READ = [("fingerprint", "src.t"), ("read", "src.t"), ("fingerprint", "src.t")]
TOKEN = f"{MOVE.move_id}/{MOVE.owner}/loom.t/all"


@pytest.mark.asyncio
async def test_a_clickhouse_unit_judges_c2s_count_first_and_retries_under_a_new_token() -> None:
    log: list[tuple[str, str]] = []
    # Attempt 1: C1 changes during the read, and C2 counts 4 rows where the insert sent 3: a
    # C2 difference, whatever C1 did. Attempt 2: C2 holds the first attempt's rows, deleted;
    # F1 = F3 = F2 and C2's count is the rows sent.
    source = _CH(log, ["2:7", "3:8", "3:8", "3:8"])
    target = _CH(log, ["4:9", "3:8"], [3, 3], found=[1, 1])
    got = await cell_move_copy.copy_ch_unit(source, target, _PG(log), MOVE, TABLE, "all", threads=1)
    assert got == "f1:3:8"
    assert log == [
        *READ,
        ("record", "forgotten"),
        ("probe", "dst.t"),
        ("execute", "DELETE FROM dst.t"),
        ("insert", f"{TOKEN}/1"),
        ("fingerprint", "dst.t"),
        *READ,
        ("record", "forgotten"),
        ("probe", "dst.t"),
        ("execute", "DELETE FROM dst.t"),
        ("insert", f"{TOKEN}/2"),
        ("fingerprint", "dst.t"),
        ("record", "f1:3:8"),
    ]
    # Every attempt sends the whole stream it read.
    assert target.blocks == [b"rows", b"rows"]


@pytest.mark.asyncio
async def test_a_unit_whose_source_changes_during_the_read_lands_and_stays_unrecorded() -> None:
    # An org in use writes its current partitions on almost every request: such a unit
    # fails nothing, and the next pass or the delta after the hold copies it again.
    log: list[tuple[str, str]] = []
    source = _CH(log, ["1:1", "2:2"])
    target = _CH(log, ["2:2"], [2], found=[0])
    got = await cell_move_copy.copy_ch_unit(source, target, _PG(log), MOVE, TABLE, "all", threads=1)
    assert got is None
    assert log == [
        *READ,
        ("record", "forgotten"),
        ("probe", "dst.t"),
        ("insert", f"{TOKEN}/1"),
        ("fingerprint", "dst.t"),
    ]


@pytest.mark.asyncio
async def test_a_unit_c2_keeps_differing_on_fails_after_its_attempts() -> None:
    log: list[tuple[str, str]] = []
    source = _CH(log, ["1:1"] * 2 * cell_move_copy.ATTEMPTS)
    target = _CH(log, ["1:2"] * cell_move_copy.ATTEMPTS, [1] * cell_move_copy.ATTEMPTS)
    with pytest.raises(cell_move_copy.CopyFailed, match="loom.t"):
        await cell_move_copy.copy_ch_unit(source, target, _PG(log), MOVE, TABLE, "all", threads=1)
    assert ("record", "f1:1:1") not in log
    assert [token for kind, token in log if kind == "insert"] == [
        f"{TOKEN}/{n}" for n in range(1, cell_move_copy.ATTEMPTS + 1)
    ]


@pytest.mark.asyncio
async def test_staged_units_go_through_their_owners_staging_table_created_once() -> None:
    log: list[tuple[str, str]] = []
    staged = dataclasses.replace(TABLE, staged=True, projected=True)
    # A coded table: ClickHouse refuses its copy unless the CREATE turns the codec on.
    coded = (
        "CREATE TABLE dst.t (org String, v Array(BFloat16) CODEC(Quantized('rabitq', 8, 0))) "
        "ENGINE = MergeTree ORDER BY org"
    )
    codec = [
        {
            "name": "enable_quantized_codec",
            "value": "0",
            "readonly": 0,
            "min": None,
            "max": None,
            "disallowed_values": [],
        }
    ]
    source = _CH(log, ["3:9"] * 4, partitions=["202601", "202602"])
    target = _CH(log, ["3:9", "3:9"], [3, 3], ddl=coded, codec=codec)
    await cell_move_copy.copy_ch_table(source, target, _PG(log), MOVE, staged, threads=1)
    executed = [sql for kind, sql in log if kind == "execute"]
    # One CREATE a pass: a Replicated database logs each one for every replica to run.
    create = f"CREATE TABLE IF NOT EXISTS {STAGING} AS dst.t"
    assert executed == [
        create,
        "ALTER TABLE dst.t DELETE",
        f"ALTER TABLE {STAGING} DROP PARTITION ID '202601'",
        f"ALTER TABLE {STAGING} MOVE PARTITION ID '202601' TO TABLE dst.t",
        "ALTER TABLE dst.t DELETE",
        f"ALTER TABLE {STAGING} DROP PARTITION ID '202602'",
        f"ALTER TABLE {STAGING} MOVE PARTITION ID '202602' TO TABLE dst.t",
        DROP,
    ]
    assert target.sent == {create: {"enable_quantized_codec": 1}}
    assert [table for kind, table in log if kind == "fingerprint"].count("dst.t") == 2
    # Another run of the move stages elsewhere.
    assert staged.staging("p" * 32) != STAGING


@pytest.mark.asyncio
async def test_a_replicated_cells_unit_is_staged_in_a_copy_of_its_engine() -> None:
    # A replicated cell's databases are Replicated, which give the copy a Keeper path of its
    # own; a partition moves only between tables of one engine family.
    log: list[tuple[str, str]] = []
    staged = dataclasses.replace(TABLE, staged=True)
    replicated = "CREATE TABLE dst.t (org String) ENGINE = ReplicatedMergeTree ORDER BY org"
    source = _CH(log, ["1:1", "1:1"], partitions=["all"])
    target = _CH(log, ["1:1"], [1], ddl=replicated, database_engine="Replicated")
    await cell_move_copy.copy_ch_table(source, target, _PG(log), MOVE, staged, threads=1)
    assert [sql for kind, sql in log if kind == "execute"] == [
        f"CREATE TABLE IF NOT EXISTS {STAGING} AS dst.t",
        "DELETE FROM dst.t",
        f"ALTER TABLE {STAGING} DROP PARTITION ID 'all'",
        f"ALTER TABLE {STAGING} MOVE PARTITION ID 'all' TO TABLE dst.t",
        DROP,
    ]


class _MoveFails(_CH):
    """A target whose move of a partition into place fails, after the insert."""

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
        await super().execute(sql, params, settings=settings)
        if " MOVE PARTITION " in sql:
            raise ConnectionError("the connection was lost")
        return 0


@pytest.mark.asyncio
async def test_a_failed_unit_drops_the_staging_table_it_may_have_filled() -> None:
    # The insert landed in the staging table and its move into place failed: the org's rows
    # there are in no table an erasure or a removal at C2 reads.
    log: list[tuple[str, str]] = []
    staged = dataclasses.replace(TABLE, staged=True)
    source = _CH(log, ["1:1", "1:1"], partitions=["all"])
    target = _MoveFails(log, written=[1])
    with pytest.raises(ConnectionError):
        await cell_move_copy.copy_ch_table(source, target, _PG(log), MOVE, staged, threads=1)
    assert log[-3:] == [
        ("insert", f"{TOKEN}/1"),
        ("execute", f"ALTER TABLE {STAGING} MOVE PARTITION ID 'all' TO TABLE dst.t"),
        ("execute", DROP),
    ]


@pytest.mark.asyncio
async def test_a_clickhouse_unit_the_source_no_longer_lists_is_deleted_with_its_record() -> None:
    log: list[tuple[str, str]] = []
    staged = dataclasses.replace(TABLE, staged=True)
    target_pg = _PG(log, units=[("", "202512")])
    copied = await cell_move_copy.copy_ch_table(
        _CH(log), _CH(log), target_pg, MOVE, staged, threads=1
    )
    assert copied == (0, 0)
    # Unrecorded before the rows go, so a stop between the two leaves no record of them.
    assert log == [
        ("record", "forgotten"),
        ("probe", "dst.t"),
        ("execute", "DELETE FROM dst.t"),
        ("unrecord", "202512"),
        ("execute", DROP),
    ]


@pytest.mark.asyncio
async def test_a_pass_counts_the_units_it_left_unrecorded() -> None:
    # The second unit's source changes during its read: copied, and left for the delta.
    log: list[tuple[str, str]] = []
    source = _CH(log, ["1:1", "1:1", "1:1", "2:2"], partitions=["202601", "202602"])
    target = _CH(log, ["1:1", "2:2"], [1, 2], found=[0, 0])
    copied = await cell_move_copy.copy_ch_table(source, target, _PG(log), MOVE, TABLE, threads=1)
    assert copied == (2, 1)
    assert [fp for kind, fp in log if kind == "record"] == ["forgotten", "f1:1:1", "forgotten"]


@pytest.mark.asyncio
async def test_a_postgres_unit_the_source_no_longer_lists_is_deleted_with_its_record() -> None:
    log: list[tuple[str, str]] = []
    table = cell_move_copy.PgTable("t", ("org", "namespace", "v"), ('"org"',), True)
    target = _PG(log, units=[("gone", "")])
    copied = await cell_move_copy.copy_pg_table(_PG(log), target, MOVE, table, fmt="binary")
    assert copied == 0
    assert log == [("delete", 'DELETE FROM loom."t"'), ("unrecord", "")]


@pytest.mark.asyncio
async def test_a_clear_deletes_only_where_a_read_finds_the_org() -> None:
    log: list[tuple[str, str]] = []
    target = _CH(log, found=[0, 1, 1])
    assert not await cell_move_copy.clear_ch(target, cell_move_copy.ChTarget("dst.t", False), "x")
    assert await cell_move_copy.clear_ch(
        target, cell_move_copy.ChTarget("dst.t", False), "x", "202601"
    )
    assert await cell_move_copy.clear_ch(target, cell_move_copy.ChTarget("dst.t", True), "x")
    assert log == [
        ("probe", "dst.t"),
        ("probe", "dst.t"),
        ("execute", "DELETE FROM dst.t"),
        ("probe", "dst.t"),
        ("execute", "ALTER TABLE dst.t DELETE"),
    ]


@pytest.mark.asyncio
async def test_a_clear_drops_the_orgs_partition_of_a_table_partitioned_by_org() -> None:
    """Fails when the table is emptied by a delete, after which every sequentially
    consistent read of it answers code 289, or when the first drop waits for the replicas:
    a wait that fails leaves Keeper as the delete does."""
    sent: list[tuple[str, Any, Any]] = []

    class _Sends(_CH):
        async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
            sent.append((sql, params, settings["alter_sync"]))
            return 0

    table = cell_move_copy.ChTarget("dst.t", False, True)
    assert await cell_move_copy.clear_ch(_Sends([], found=[1]), table, "x")
    drop = "ALTER TABLE dst.t DROP PARTITION {org:String}"
    assert sent == [(drop, {"org": "x"}, 0), (drop, {"org": "x"}, 2)]


@pytest.mark.parametrize(
    ("engine", "key", "drops"),
    [
        ("ReplicatedReplacingMergeTree", "org", True),
        ("ReplicatedReplacingMergeTree", "", False),
        ("ReplicatedReplacingMergeTree", "(org, day)", False),
        ("SharedReplacingMergeTree", "org", False),
        ("ReplacingMergeTree", "org", False),
    ],
)
def test_only_a_replicated_table_partitioned_by_org_alone_loses_a_partition(
    engine: str, key: str, drops: bool
) -> None:
    assert cell_move_copy.by_org(engine, key) is drops


@pytest.mark.asyncio
async def test_a_clear_reads_then_runs_its_guard_then_deletes() -> None:
    log: list[tuple[str, str]] = []
    target = _CH(log, found=[0, 1])
    table = cell_move_copy.ChTarget("dst.t", False)

    async def guard() -> None:
        log.append(("guard", ""))

    assert not await cell_move_copy.clear_ch(target, table, "x", before=guard)
    assert log == [("probe", "dst.t")]
    assert await cell_move_copy.clear_ch(target, table, "x", before=guard)
    assert log[1:] == [("probe", "dst.t"), ("guard", ""), ("execute", "DELETE FROM dst.t")]


@pytest.mark.asyncio
async def test_a_partition_id_that_is_not_clickhouses_is_refused() -> None:
    with pytest.raises(cell_move_copy.NotCopyable):
        await cell_move_copy.copy_ch_unit(None, None, None, MOVE, TABLE, "x' OR 1", threads=1)


class _Catalog:
    """A cell's Postgres catalog of one table: its columns and its primary key's."""

    def __init__(self, columns: list[str], key: list[tuple[str, bool]]) -> None:
        self.columns, self.key = columns, key

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "indisprimary" in sql:
            return [{"attname": n, "collated": c} for n, c in self.key]
        return [{"attname": n} for n in self.columns]


@pytest.mark.asyncio
async def test_a_postgres_unit_reads_its_text_key_in_one_order_on_both_cells() -> None:
    cell = _Catalog(["org", "namespace", "n"], [("org", True), ("namespace", True), ("n", False)])
    table = await cell_move_copy.pg_table(cell, cell, "t")
    assert table.select() == (
        'SELECT "org", "namespace", "n" FROM loom."t" r WHERE org = $1 AND namespace = $2 '
        'ORDER BY "org" COLLATE "C", "namespace" COLLATE "C", "n"'
    )
    with pytest.raises(cell_move_copy.NotCopyable, match="the target lacks n"):
        await cell_move_copy.pg_table(cell, _Catalog(["org", "namespace"], []), "t")


def test_the_statements_a_copy_builds() -> None:
    assert TABLE.fingerprint_sql("src.t", True) == (
        "SELECT count() AS _cell_move_rows, toString(sum(cityHash64(tuple(org, id)))) "
        "AS _cell_move_hash FROM src.t FINAL WHERE org = {org:String} "
        f"AND _partition_id = {{p:String}} SETTINGS {cell_move_copy.READ_SETTINGS}"
    )
    assert " FINAL " not in TABLE.fingerprint_sql("dst.t", False)
    assert TABLE.read_sql().endswith(f"SETTINGS {cell_move_copy.READ_SETTINGS} FORMAT Native")
    assert "select_sequential_consistency = 1" in cell_move_copy.READ_SETTINGS
    whole = cell_move_copy.PgTable("t", ("org", "v"), (), False)
    assert whole.select().endswith('WHERE org = $1 ORDER BY r::text COLLATE "C"')
    assert MOVE.token("loom.t/all", 3) == f"{'m' * 32}/{'o' * 32}/loom.t/all/3"


def _found(**over: Any) -> dict[str, Any]:
    move = {"move_id": "m" * 32, "from_cell": "eu-1", "to_cell": "eu-2", "state": "open"}
    found = {"state": "active", "cell": "eu-1", "move": move, "cells": {}, "refusal": ""}
    return {**found, **over}


def test_the_directory_refuses_a_move_of_an_org_that_is_not_active_and_placed_on_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "eu-2")
    cells: Any = SimpleNamespace(source=SimpleNamespace(cell="eu-1"))
    move = _found()["move"]
    assert cell_move._directory_refusal(cells, "x", _found()) == ""
    assert cell_move._directory_refusal(cells, "x", _found(move=None)) == ""
    for found, refused in (
        (_found(state="deleting"), "is deleting: only an active org moves"),
        (_found(state=None), "is not in the directory"),
        (_found(move={**move, "to_cell": "eu-3"}), "goes elsewhere"),
        (_found(move={**move, "state": "aborted"}), "run `loom cell move abort` to end it"),
        (_found(move={**move, "state": "flipping"}), "run `loom cell move abort` to end it"),
        # `abort` refuses a flipped move: removal ends it.
        (_found(move={**move, "state": "flipped"}), "run `loom cell move remove` to end it"),
        (_found(cell="eu-3"), "placed on 'eu-3'"),
        # Before the first precopy, what the router's open would refuse.
        (_found(move=None, refusal="cell 'eu-2' is closed to new orgs"), "closed to new"),
    ):
        assert refused in cell_move._directory_refusal(cells, "x", found)


class _Store:
    """A cell's Postgres and ClickHouse, each recording a deployment id."""

    def __init__(self, pg: str, ch: str | None) -> None:
        self.pg, self.ch = pg, ch

    async def fetchval(self, sql: str) -> str:
        return self.pg

    async def query_one(self, sql: str) -> dict[str, Any] | None:
        return None if self.ch is None else {"deployment_id": self.ch}


@pytest.mark.asyncio
async def test_a_move_refuses_stores_that_are_not_the_cells_the_directory_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "eu-2")
    source: Any = SimpleNamespace(cell="eu-1", ch_database="a", ch_telemetry_database="b")
    recorded = {"eu-1": {"deployment_id": "d1"}, "eu-2": {"deployment_id": "d2"}}

    def cells(c1: _Store, c2: _Store) -> cell_move.Cells:
        return cell_move.Cells(source, c1, c2, c1, c2)

    await cell_move.check_stores(cells(_Store("d1", "d1"), _Store("d2", "d2")), {"cells": recorded})
    for c1, c2, refused in (
        (_Store("d1", "d1"), _Store("d1", "d2"), "cell eu-2's Postgres"),
        (_Store("d1", "d2"), _Store("d2", "d2"), "cell eu-1's ClickHouse"),
        (_Store("d1", None), _Store("d2", "d2"), "cell eu-1's ClickHouse"),
    ):
        with pytest.raises(cell_move.Refused, match=refused):
            await cell_move.check_stores(cells(c1, c2), {"cells": recorded})
    with pytest.raises(cell_move.Refused, match="no cell 'eu-2'"):
        await cell_move.check_stores(
            cells(_Store("d1", "d1"), _Store("d2", "d2")), {"cells": {"eu-1": recorded["eu-1"]}}
        )


class _Killer:
    """A ClickHouse with `servers` in its cluster, whose process list holds `left`
    statements of the tag once KILL QUERY has run, and whose KILL raises `refusal` when
    one is given."""

    def __init__(self, servers: int, left: int = 0, refusal: str = "") -> None:
        self.servers, self.left, self.refusal, self.sent = servers, left, refusal, []

    async def query_all(self, sql: str, params: Any) -> list[dict[str, Any]]:
        return [{"host_name": f"h{i}", "port": 9000, "shard_num": 1} for i in range(self.servers)]

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
        self.sent.append(sql.split(" WHERE ")[0])
        if self.refusal:
            raise RuntimeError(self.refusal)
        return 0

    async def query_one(self, sql: str, params: Any) -> dict[str, Any]:
        self.sent.append(sql.split(" WHERE ")[0])
        return {"n": self.left}


@pytest.mark.asyncio
async def test_no_move_starts_until_every_process_sends_its_mutations_through_mutate_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Version:
        async def query_one(self, sql: str) -> dict[str, Any]:
            return {"v": "26.12.7.8"}

    async def _major(conn: Any) -> int:
        return 18

    marker = org_move.READER_MIGRATION + 1
    # Each cell's (newest age, later age, lowest live version below `marker`).
    behind = {"c1": (0, 0, None), "c2": (0, 0, org_move.READER_MIGRATION)}

    async def _below(migration: int, later: int, *, live_s: float, conn: Any) -> Any:
        assert (migration, later) == (org_move.READER_MIGRATION, marker)
        return behind[conn]

    monkeypatch.setattr(cell_move.cell_move_copy, "pg_major", _major)
    monkeypatch.setattr(cell_move.pg_instances, "below", _below)
    monkeypatch.setattr(cell_move.settings, "cell", "eu-2")
    source: Any = SimpleNamespace(cell="eu-1")
    cells = cell_move.Cells(source, "c1", "c2", _Version(), _Version())
    monkeypatch.setattr(org_move, "MUTATIONS_MIGRATION", None)
    with pytest.raises(cell_move.Refused, match="MUTATIONS_MIGRATION"):
        await cell_move.check_versions(cells)
    monkeypatch.setattr(org_move, "MUTATIONS_MIGRATION", marker)
    with pytest.raises(
        cell_move.Refused, match=f"cell eu-2 runs a build before migration {marker}"
    ):
        await cell_move.check_versions(cells)
    behind["c2"] = (0, 0, org_move.READER_MIGRATION - 1)
    with pytest.raises(cell_move.Refused, match="which reads a move's states"):
        await cell_move.check_versions(cells)
    behind["c2"] = (0, 0, None)
    assert (await cell_move.check_versions(cells))["pg_format"] == "binary"


@pytest.mark.asyncio
async def test_a_takeover_ends_a_replaced_runs_statements_on_every_server_of_the_cell() -> None:
    several = _Killer(servers=3)
    await cell_move.end_statements(several, "tag", "default")
    assert several.sent == [
        "KILL QUERY ON CLUSTER default",
        "SELECT count() AS n FROM clusterAllReplicas('default', system.processes)",
    ]
    one = _Killer(servers=1)
    await cell_move.end_statements(one, "tag", "default")
    assert one.sent == ["KILL QUERY", "SELECT count() AS n FROM system.processes"]
    with pytest.raises(RuntimeError, match="still run"):
        await cell_move.end_statements(_Killer(servers=1, left=1), "tag", "default")


@pytest.mark.asyncio
async def test_a_takeover_of_an_owner_that_runs_nothing_passes_its_kill() -> None:
    # ClickHouse 26.12 refuses a KILL that matches nothing (`kill_throw_if_noop`), the
    # usual case for an owner that has exited.
    idle = _Killer(
        servers=1, refusal="Code: 785. DB::Exception: Nothing to kill. (NOTHING_TO_KILL)"
    )
    await cell_move.end_statements(idle, "tag", "default")
    assert idle.sent == ["KILL QUERY", "SELECT count() AS n FROM system.processes"]
    failing = _Killer(servers=1, refusal="Code: 241. DB::Exception: (MEMORY_LIMIT_EXCEEDED)")
    with pytest.raises(RuntimeError, match="MEMORY_LIMIT_EXCEEDED"):
        await cell_move.end_statements(failing, "tag", "default")


class _Heads:
    """C1's Postgres, logging each read; every table holds rows of the org."""

    def __init__(self) -> None:
        self.read: list[str] = []

    async def fetchval(self, sql: str, *args: Any) -> bool:
        self.read.append(sql)
        return True


@pytest.mark.asyncio
async def test_a_security_mirrors_rows_are_read_in_its_head_at_the_source() -> None:
    # No ClickHouse client: a read of the mirror itself would fail.
    heads = _Heads()
    source: Any = SimpleNamespace()
    cells = cell_move.Cells(source, heads, None, None, None)
    assert await cell_move._has_rows(cells, "x", "clickhouse", "loom.namespaces")
    assert heads.read == ["SELECT EXISTS (SELECT 1 FROM loom.namespaces WHERE org = $1)"]


@pytest.mark.asyncio
async def test_an_abort_reads_the_target_again_until_nothing_of_the_org_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweeps = iter([["loom.memory"], []])

    async def clear(cells: Any, move: Any) -> list[str]:
        return next(sweeps)

    async def no_staging(cells: Any) -> list[str]:
        return []

    monkeypatch.setattr(cell_move, "clear", clear)
    monkeypatch.setattr(cell_move, "drop_staging_tables", no_staging)
    await cell_move._empty_target(None, MOVE)  # type: ignore[arg-type]

    async def still(cells: Any, move: Any) -> list[str]:
        return ["loom.memory"]

    monkeypatch.setattr(cell_move, "clear", still)
    with pytest.raises(cell_move_copy.CopyFailed, match="still holds rows of 'x' in loom.memory"):
        await cell_move._empty_target(None, MOVE)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_table_of_either_cell_left_without_the_fence_stops_the_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fence goes on C1's tables first; a table whose lock was not taken stops (exit 4).
    tried: list[str] = []

    async def put(conn: str) -> list[str]:
        tried.append(conn)
        return ["memory_current"] if conn == "c2" else []

    monkeypatch.setattr(cell_move.cell_triggers, "put_fence", put)
    monkeypatch.setattr(cell_move.cell_triggers, "drop_fence", put)
    cells = cell_move.Cells(None, "c1", "c2", None, None)  # type: ignore[arg-type]
    with pytest.raises(cell_move.FenceLeft, match="not on the target cell's memory_current"):
        await cell_move.put_fences(cells)
    assert tried == ["c1", "c2"]
    with pytest.raises(cell_move.FenceLeft, match="still on the target cell's memory_current"):
        await cell_move.drop_fences(cells)


@pytest.mark.asyncio
async def test_a_store_that_does_not_open_closes_the_opened_ones_and_names_no_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[Any] = []

    class _Conn:
        async def close(self) -> None:
            closed.append(self)

    opened = iter([_Conn(), OSError("could not reach pg.source.example")])

    async def connect_dedicated(**_: Any) -> Any:
        got = next(opened)
        if isinstance(got, Exception):
            raise got
        return got

    monkeypatch.setattr(cell_move.pg, "connect_dedicated", connect_dedicated)
    source: Any = SimpleNamespace(pg_dsn="postgres://pg.source.example/loom")
    with pytest.raises(cell_move.StoreUnopened) as unopened:
        await cell_move._open_cells(source, None)
    assert str(unopened.value) == "this cell's Postgres did not open (OSError)"
    assert unopened.value.__suppress_context__
    assert len(closed) == 1


def test_a_failed_step_prints_no_address_of_the_source(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    from clickhouse_connect.driver.exceptions import DatabaseError

    closed: list[Any] = []

    async def opened(*_: Any) -> Any:
        return "cells"

    async def close(cells: Any) -> None:
        closed.append(cells)

    async def step(*_: Any) -> dict[str, Any]:
        raise DatabaseError(
            "Received ClickHouse exception, code: 60, server response: Code: 60. "
            "DB::Exception: Unknown table (for url https://ch.source.example:8443)"
        )

    monkeypatch.setattr(cell_move, "_args_problem", lambda *_: "")
    monkeypatch.setattr(cell_move.cell_cli, "operator_router", lambda _: object())
    monkeypatch.setattr(cell_move, "read_source", lambda _: object())
    monkeypatch.setattr(cell_move, "_open_cells", opened)
    monkeypatch.setattr(cell_move, "_close_cells", close)
    monkeypatch.setattr(cell_move, "run_connected", lambda run, **_: asyncio.run(run(None)))
    args = argparse.Namespace(move_cmd="abort", org="x", to="eu-2", source_env="source.env")
    assert cell_move._run(args, step, statement_timeout=1.0) == 4
    err = capsys.readouterr().err
    assert "Unknown table" in err and "source.example" not in err
    assert closed == ["cells"]


def test_the_routers_check_answers_the_operator_alone_and_is_no_move_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    from starlette.testclient import TestClient

    from server.router import app as router_app
    from server.router import moves
    from server.settings import settings

    operator = "lco_" + "7" * 128
    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(operator.encode()).hexdigest()
    )
    asked: list[tuple[str, str, str]] = []

    async def check(org: str, from_cell: str, to_cell: str) -> dict[str, Any]:
        asked.append((org, from_cell, to_cell))
        return {"org": org, "state": "active", "cell": from_cell, "cells": {}, "move": None}

    monkeypatch.setattr(moves, "check", check)
    client = TestClient(router_app.build_app(router_app.Router()))
    path = "/cells/v1/operator/moves/check?org=x&from_cell=eu-1&to_cell=eu-2"
    answer = client.get(path, headers={"Authorization": f"Bearer {operator}"})
    assert (answer.status_code, answer.json()["cell"]) == (200, "eu-1")
    assert asked == [("x", "eu-1", "eu-2")]
    half = client.get(path.split("&to_cell")[0], headers={"Authorization": f"Bearer {operator}"})
    assert (half.status_code, half.json()["error"]) == (400, "from_cell and to_cell name cells")
    assert client.get(path).status_code == 401
    assert len(asked) == 1


def test_a_move_owner_names_its_process_by_a_whole_participant_tag() -> None:
    # A takeover kills every statement whose user agent contains the replaced owner's
    # process: a shorter value would end other processes' statements too.
    from server.router import moves

    tag = "loom-participant/" + "b" * 32
    assert moves.Owner("a" * 32, "run", tag).problem() == ""
    for process in ("loom", "loom-participant/", tag[:-1], f"{tag} ", f"x{tag}"):
        assert "participant tag" in moves.Owner("a" * 32, "run", process).problem()


def test_precopy_refuses_until_an_erasure_receipt_waits_for_the_move(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cell_move.cmd_precopy(argparse.Namespace()) == 2
    assert cell_move.RECEIPT_HOLD in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_step_tells_a_refusal_from_a_router_that_serves_no_move_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from server.settings import settings

    monkeypatch.setattr(settings, "router_operator_token", "lco_" + "7" * 128)
    answers = {
        "/cells/v1/operator/moves/m/release": (404, {"error": "no such path"}),
        "/cells/v1/operator/moves/m/abort": (404, {"error": "gone", "code": "NO_SUCH_MOVE"}),
        "/cells/v1/operator/moves/m/owner": (409, {"error": "taken", "code": "MOVE_REFUSED"}),
    }

    def answer(request: httpx.Request) -> httpx.Response:
        status, body = answers[request.url.path]
        return httpx.Response(status, json=body)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        cell_move.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    directory = cell_move.Directory(httpx.URL("https://router.example"))
    # An earlier build's replica: what the step did is unknown, so it is run again.
    with pytest.raises(RuntimeError, match="not upgraded"):
        await directory.call("POST", "/m/release", {"owner": "o"})
    for path in ("/m/abort", "/m/owner"):
        with pytest.raises(cell_move.Refused):
            await directory.call("POST", path, {"owner": "o"})


@pytest.mark.asyncio
async def test_a_copied_block_is_sent_whole_with_deduplication_on_under_its_token() -> None:
    """The deployment's client turns `insert_deduplicate` off for every statement: a block
    sent again after a lost answer would land twice without it. The driver closes a file it
    is handed once its request ends, so a block sent again would find it closed."""
    import io

    from server.core import ch as ch_mod

    sent: list[tuple[dict[str, Any], bytes]] = []

    class _Driver:
        async def raw_insert(self, table: str, **kw: Any) -> Any:
            body = kw["insert_block"]
            if hasattr(body, "read"):
                data = body.read()
                body.close()
            else:
                data = b"".join([chunk async for chunk in body])
            sent.append((kw["settings"], data))
            return SimpleNamespace(summary={"written_rows": "2"})

    client = ch_mod.CHClient()
    client._client = _Driver()  # type: ignore[assignment]
    block = io.BytesIO(b"rows")
    block.read()
    for _ in range(2):
        assert await client.insert_native("dst.t", ["org"], block, token="m/o/t/1") == 2
    assert [data for _, data in sent] == [b"rows", b"rows"]
    settings = sent[0][0]
    assert settings["insert_deduplication_token"] == "m/o/t/1"
    assert (settings["insert_deduplicate"], settings["async_insert"]) == (1, 0)
    with pytest.raises(ValueError, match="insert_deduplication_token"):
        await client.insert_native("dst.t", ["org"], io.BytesIO(b"rows"), token="")


def _env_file(tmp_path: Path, **values: str) -> Path:
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "source.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_a_source_env_file_names_another_cells_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "eu-2")
    monkeypatch.setattr(settings, "pg_dsn", "postgres://a@target/loom")
    monkeypatch.setattr(settings, "ch_host", "target-ch")
    other_pg = "postgres://a@source/loom"
    for values, refused in (
        ({"LOOM_CELL": "eu-1", "LOOM_PG_DSN": other_pg}, "sets no LOOM_CH_HOST"),
        ({"LOOM_CELL": "eu-2", "LOOM_PG_DSN": other_pg, "LOOM_CH_HOST": "c"}, "LOOM_CELL"),
        (
            {"LOOM_CELL": "eu-1", "LOOM_PG_DSN": "postgres://a@target/loom", "LOOM_CH_HOST": "c"},
            "LOOM_PG_DSN",
        ),
        ({"LOOM_CELL": "eu-1", "LOOM_PG_DSN": other_pg, "LOOM_CH_HOST": "target-ch"}, "LOOM_CH_"),
        ({"LOOM_CELL": "eu-1", "LOOM_PG_DSN": other_pg, "LOOM_CH_PORT": "x"}, "LOOM_CH_HOST"),
    ):
        with pytest.raises(cell_move.Refused, match=refused):
            cell_move.read_source(_env_file(tmp_path, **values))
    secret = "postgres://a:s3cret@source/loom"
    path = _env_file(
        tmp_path, LOOM_CELL="eu-1", LOOM_PG_DSN=secret, LOOM_CH_HOST="c", LOOM_CH_PORT="s3cret"
    )
    with pytest.raises(cell_move.Refused, match="LOOM_CH_PORT has an invalid value") as bad:
        cell_move.read_source(path)
    assert "s3cret" not in str(bad.value)
    path = _env_file(tmp_path, LOOM_CELL="eu-1", LOOM_PG_DSN=secret, LOOM_CH_HOST="source-ch")
    source = cell_move.read_source(path)
    assert (source.cell, source.pg_dsn, source.ch_host) == ("eu-1", secret, "source-ch")
    path.chmod(0o644)
    with pytest.raises(cell_move.Refused, match="private"):
        cell_move.read_source(path)


def test_the_move_commands_parse() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    cell_move.add_move_parser(sub)
    args = parser.parse_args(
        ["move", "precopy", "--org", "x", "--to", "eu-2", "--source-env", "s.env"]
    )
    assert (args.move_cmd, args.org, args.to, args.func) == (
        "precopy",
        "x",
        "eu-2",
        cell_move.cmd_precopy,
    )
    # precopy refuses in this build, so it takes no tuning flag yet.
    assert not hasattr(args, "threads") and not hasattr(args, "statement_timeout")
    abort = parser.parse_args(["move", "abort", "--org", "x", "--to", "eu-2", "--source-env", "s"])
    assert abort.statement_timeout == 3600.0
    plan = parser.parse_args(["move", "plan", "--org", "x", "--to", "eu-2", "--source-env", "s"])
    assert not hasattr(plan, "statement_timeout")
    status = parser.parse_args(["move", "status", "--org", "x"])
    assert status.func is cell_move.cmd_status and not hasattr(status, "source_env")


def test_a_cell_answers_the_routers_refusals_of_a_moving_org() -> None:
    answer = {"code": "ORG_MOVING", "error": "flipping", "state": "flipping"}
    with pytest.raises(OrgMovingError) as moving:
        tenancy._raise_router_refusal("x", 503, answer, "5")
    assert moving.value.status_code == 503
    answer = {"code": "PRECONDITION_FAILED", "error": "moving", "reason": "org_moving"}
    with pytest.raises(PreconditionFailedError) as refused:
        tenancy._raise_router_refusal("x", 409, answer, None)
    assert refused.value.extra["reason"] == "org_moving"


@pytest.mark.asyncio
async def test_plan_refuses_an_org_whose_upload_jobs_keep_parts_in_the_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rows(*_args: Any) -> bool:
        return False

    class _Source:
        def __init__(self, bucket: bool) -> None:
            self.bucket = bucket

        async def fetchval(self, sql: str, *args: Any) -> bool:
            assert "parts_in" in sql and args == ("x",)
            return self.bucket

    monkeypatch.setattr(cell_move, "_has_rows", no_rows)
    cells: Any = argparse.Namespace(source_pg=_Source(True))
    (found,) = await cell_move.blockers(cells, "x")
    assert found.startswith("postgres jobs:") and "document bucket" in found
    cells.source_pg = _Source(False)
    assert await cell_move.blockers(cells, "x") == []


def test_a_backup_start_parses_as_an_instant_with_its_offset() -> None:
    assert cell_move.instant("2026-01-05T13:10:00+02:00").isoformat() == (
        "2026-01-05T11:10:00+00:00"
    )
    for value in ("2026-01-05T13:10:00", "yesterday"):
        with pytest.raises(argparse.ArgumentTypeError, match="ISO 8601 time with its offset"):
            cell_move.instant(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("copied", [[{}], ["postgres", "logs"], "postgres"])
async def test_the_recovered_route_refuses_a_malformed_copied_list(copied: Any) -> None:
    import json

    from starlette.requests import Request

    from server.router.move_routes import MoveRoutes

    async def receive() -> dict[str, Any]:
        body = json.dumps({"owner": "o" * 32, "copied": copied}).encode()
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
        "path_params": {"move": "m" * 32},
    }
    router: Any = argparse.Namespace(operator_refusal=lambda _request: None)
    answer = await MoveRoutes(router).recovered(Request(scope, receive))
    assert answer.status_code == 400
