"""`loom cell move` without stores (server/cli/cell_move.py, server/cli/cell_move_copy.py,
server/auth/tenancy.py): a ClickHouse unit's steps in order, with a fresh token per attempt,
the rows streamed whole and the rows written judged before C2's fingerprint; a unit whose
source keeps changing fails with nothing deleted; a unit C1 no longer lists deleted at C2
with its record; a delete sent only where a read finds the org; the statements a copy
builds; the directory's and the stores' refusals; a security mirror read in its head; the
router's check route; a replaced run's statements ended, a KILL that finds none passing; an
abort that reads C2 until nothing of X is left; a store that does not open; the source
settings a move refuses; the command tree; and a cell's answer to the router's refusals of
a moving org."""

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
from server.cli import cell_move
from server.cli import cell_move_copy as copy
from server.core.errors import OrgMovingError, PreconditionFailedError

MOVE = copy.Move("m" * 32, "o" * 32, "x")
TABLE = copy.ChTable(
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


class _CH:
    """A client that answers fingerprints, probes, partitions and insert counts from lists,
    logging each call; a probe finds the org unless told otherwise."""

    def __init__(
        self,
        log: list[tuple[str, str]],
        fps: Any = (),
        written: Any = (),
        *,
        found: Any = (),
        partitions: Any = (),
    ) -> None:
        self.log, self.fps, self.written = log, iter(fps), iter(written)
        self.found, self.partitions = iter(found), list(partitions)
        self.blocks: list[bytes] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        if sql.startswith("SELECT count() AS n "):
            self.log.append(("probe", sql.split(" FROM ")[2].split()[0]))
            return {"n": next(self.found, 1)}
        self.log.append(("fingerprint", sql.split(" FROM ")[1].split()[0]))
        n, h = next(self.fps).split(":")
        return {"_cell_move_rows": n, "_cell_move_hash": h}

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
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
        return 0

    async def insert_native(self, table: str, columns: Any, block: Any, *, settings: Any) -> int:
        self.log.append(("insert", settings["insert_deduplication_token"]))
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
            self.log.append(("record", args[-1]))
        elif sql.startswith("DELETE FROM loom.cell_move_units"):
            self.log.append(("unrecord", args[-1]))
        elif sql.startswith("DELETE"):
            self.log.append(("delete", sql.split(" WHERE ")[0]))
        return "INSERT 0 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "DISTINCT namespace" in sql:
            return []
        return [{"namespace": n, "partition_id": p} for n, p in self.units]


@pytest.mark.asyncio
async def test_a_clickhouse_unit_judges_the_rows_written_first_and_retries_under_a_new_token() -> (
    None
):
    log: list[tuple[str, str]] = []
    # Attempt 1: F1 and F3 agree, C2 holds none of the partition, but the insert writes
    # nothing (its token was already spent). Attempt 2: C2 holds the first attempt's rows,
    # deleted; F1, F3, then F2 at the target.
    source = _CH(log, ["2:7", "2:7", "2:7", "2:7"])
    target = _CH(log, ["2:7"], [0, 2], found=[0, 1])
    got = await copy.copy_ch_unit(source, target, _PG(log), MOVE, TABLE, "all", threads=1)
    assert got == "f1:2:7"
    read = [("fingerprint", "src.t"), ("read", "src.t"), ("fingerprint", "src.t")]
    token = f"{MOVE.move_id}/{MOVE.owner}/loom.t/all"
    assert log == [
        *read,
        ("record", "forgotten"),
        ("probe", "dst.t"),
        ("insert", f"{token}/1"),
        *read,
        ("record", "forgotten"),
        ("probe", "dst.t"),
        ("execute", "DELETE FROM dst.t"),
        ("insert", f"{token}/2"),
        ("fingerprint", "dst.t"),
        ("record", "f1:2:7"),
    ]
    # Every attempt sends the whole stream it read.
    assert target.blocks == [b"rows", b"rows"]


@pytest.mark.asyncio
async def test_a_unit_whose_source_changes_during_each_read_fails_with_nothing_deleted() -> None:
    log: list[tuple[str, str]] = []
    source = _CH(log, ["1:1", "2:2"] * copy.ATTEMPTS)
    with pytest.raises(copy.CopyFailed, match="loom.t"):
        await copy.copy_ch_unit(source, _CH(log), _PG(log), MOVE, TABLE, "all", threads=1)
    assert {kind for kind, _ in log} == {"fingerprint", "read"}


@pytest.mark.asyncio
async def test_a_staged_unit_is_checked_in_its_owners_staging_table_and_moved_into_place() -> None:
    log: list[tuple[str, str]] = []
    staged = dataclasses.replace(TABLE, staged=True, projected=True)
    source = _CH(log, ["3:9", "3:9"])
    target = _CH(log, ["3:9", "3:9"], [3])
    await copy.copy_ch_unit(source, target, _PG(log), MOVE, staged, "202601", threads=1)
    executed = [sql for kind, sql in log if kind == "execute"]
    assert executed == [
        "ALTER TABLE dst.t DELETE",
        f"CREATE TABLE IF NOT EXISTS {STAGING} AS dst.t",
        f"ALTER TABLE {STAGING} DROP PARTITION ID '202601'",
        f"ALTER TABLE {STAGING} MOVE PARTITION ID '202601' TO TABLE dst.t",
    ]
    assert ("fingerprint", STAGING) in log
    # Another run of the move stages elsewhere.
    assert staged.staging("p" * 32) != STAGING


@pytest.mark.asyncio
async def test_a_clickhouse_unit_the_source_no_longer_lists_is_deleted_with_its_record() -> None:
    log: list[tuple[str, str]] = []
    staged = dataclasses.replace(TABLE, staged=True)
    target_pg = _PG(log, units=[("", "202512")])
    copied = await copy.copy_ch_table(_CH(log), _CH(log), target_pg, MOVE, staged, threads=1)
    assert copied == 0
    # Unrecorded before the rows go, so a stop between the two leaves no record of them.
    assert log == [
        ("record", "forgotten"),
        ("probe", "dst.t"),
        ("execute", "DELETE FROM dst.t"),
        ("unrecord", "202512"),
        ("execute", f"DROP TABLE IF EXISTS {STAGING} SYNC"),
    ]


@pytest.mark.asyncio
async def test_a_postgres_unit_the_source_no_longer_lists_is_deleted_with_its_record() -> None:
    log: list[tuple[str, str]] = []
    table = copy.PgTable("t", ("org", "namespace", "v"), ('"org"',), True)
    target = _PG(log, units=[("gone", "")])
    copied = await copy.copy_pg_table(_PG(log), target, MOVE, table, fmt="binary")
    assert copied == 0
    assert log == [("delete", 'DELETE FROM loom."t"'), ("unrecord", "")]


@pytest.mark.asyncio
async def test_a_clear_deletes_only_where_a_read_finds_the_org() -> None:
    log: list[tuple[str, str]] = []
    target = _CH(log, found=[0, 1, 1])
    assert not await copy.clear_ch(target, copy.ChTarget("dst.t", False), "x")
    assert await copy.clear_ch(target, copy.ChTarget("dst.t", False), "x", "202601")
    assert await copy.clear_ch(target, copy.ChTarget("dst.t", True), "x")
    assert log == [
        ("probe", "dst.t"),
        ("probe", "dst.t"),
        ("execute", "DELETE FROM dst.t"),
        ("probe", "dst.t"),
        ("execute", "ALTER TABLE dst.t DELETE"),
    ]


@pytest.mark.asyncio
async def test_a_partition_id_that_is_not_clickhouses_is_refused() -> None:
    with pytest.raises(copy.NotCopyable):
        await copy.copy_ch_unit(None, None, None, MOVE, TABLE, "x' OR 1", threads=1)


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
    table = await copy.pg_table(cell, cell, "t")
    assert table.select() == (
        'SELECT "org", "namespace", "n" FROM loom."t" r WHERE org = $1 AND namespace = $2 '
        'ORDER BY "org" COLLATE "C", "namespace" COLLATE "C", "n"'
    )
    with pytest.raises(copy.NotCopyable, match="the target lacks n"):
        await copy.pg_table(cell, _Catalog(["org", "namespace"], []), "t")


def test_the_statements_a_copy_builds() -> None:
    assert TABLE.fingerprint_sql("src.t", True) == (
        "SELECT count() AS _cell_move_rows, toString(sum(cityHash64(tuple(org, id)))) "
        "AS _cell_move_hash FROM src.t FINAL WHERE org = {org:String} "
        f"AND _partition_id = {{p:String}} SETTINGS {copy.READ_SETTINGS}"
    )
    assert " FINAL " not in TABLE.fingerprint_sql("dst.t", False)
    assert TABLE.read_sql().endswith(f"SETTINGS {copy.READ_SETTINGS} FORMAT Native")
    assert "select_sequential_consistency = 1" in copy.READ_SETTINGS
    whole = copy.PgTable("t", ("org", "v"), (), False)
    assert whole.select().endswith('WHERE org = $1 ORDER BY r::text COLLATE "C"')
    assert MOVE.token("loom.t/all", 3) == f"{'m' * 32}/{'o' * 32}/loom.t/all/3"


def _found(**over: Any) -> dict[str, Any]:
    move = {"move_id": "m" * 32, "from_cell": "eu-1", "to_cell": "eu-2", "state": "open"}
    found = {"state": "active", "cell": "eu-1", "move": move, "cells": {}}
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
        (_found(move={**move, "state": "aborted"}), "loom cell move abort"),
        (_found(cell="eu-3"), "placed on 'eu-3'"),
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

    await cell_move._stores(cells(_Store("d1", "d1"), _Store("d2", "d2")), {"cells": recorded})
    for c1, c2, refused in (
        (_Store("d1", "d1"), _Store("d1", "d2"), "cell eu-2's Postgres"),
        (_Store("d1", "d2"), _Store("d2", "d2"), "cell eu-1's ClickHouse"),
        (_Store("d1", None), _Store("d2", "d2"), "cell eu-1's ClickHouse"),
    ):
        with pytest.raises(cell_move.Refused, match=refused):
            await cell_move._stores(cells(c1, c2), {"cells": recorded})
    with pytest.raises(cell_move.Refused, match="no cell 'eu-2'"):
        await cell_move._stores(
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
    monkeypatch.setattr(cell_move, "_drop_staging", no_staging)
    await cell_move._empty_target(None, MOVE)  # type: ignore[arg-type]

    async def still(cells: Any, move: Any) -> list[str]:
        return ["loom.memory"]

    monkeypatch.setattr(cell_move, "clear", still)
    with pytest.raises(copy.CopyFailed, match="still holds rows of 'x' in loom.memory"):
        await cell_move._empty_target(None, MOVE)  # type: ignore[arg-type]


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

    monkeypatch.setattr(cell_move, "_args_problem", lambda _: "")
    monkeypatch.setattr(cell_move.cell_cli, "operator_router", lambda _: object())
    monkeypatch.setattr(cell_move, "read_source", lambda _: object())
    monkeypatch.setattr(cell_move, "_open_cells", opened)
    monkeypatch.setattr(cell_move, "_close_cells", close)
    monkeypatch.setattr(cell_move, "run_connected", lambda run, **_: asyncio.run(run(None)))
    args = argparse.Namespace(move_cmd="abort", source_env="source.env", statement_timeout=1.0)
    assert cell_move._run(args, step) == 4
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


def test_precopy_refuses_until_an_erasure_receipt_waits_for_the_move(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cell_move.cmd_precopy(argparse.Namespace()) == 2
    assert cell_move.RECEIPT_HOLD in capsys.readouterr().err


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
