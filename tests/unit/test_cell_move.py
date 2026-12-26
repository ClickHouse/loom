"""`loom cell move` without stores (server/cli/cell_move.py, server/cli/cell_move_copy.py,
server/auth/tenancy.py): a ClickHouse unit's steps in order, with a fresh token per attempt
and the rows written judged before C2's fingerprint; a unit whose source keeps changing
fails with nothing deleted; the statements a copy builds; the source settings a move
refuses; the command tree; and a cell's answer to the router's refusals of a moving org."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
from pathlib import Path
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
    final=True,
    projected=False,
    staged=False,
)


class _CH:
    """A client that answers fingerprints and insert counts from lists, logging each call."""

    def __init__(self, log: list[tuple[str, str]], fps: list[str], written: list[int]) -> None:
        self.log, self.fps, self.written = log, iter(fps), iter(written)

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.log.append(("fingerprint", sql.split(" FROM ")[1].split()[0]))
        n, h = next(self.fps).split(":")
        return {"_cell_move_rows": n, "_cell_move_hash": h}

    async def raw_bytes(self, sql: str, params: dict[str, Any]) -> bytes:
        self.log.append(("read", sql.split(" FROM ")[1].split()[0]))
        return b"rows"

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
        self.log.append(("execute", sql.split(" WHERE ")[0]))
        return 0

    async def insert_native(self, table: str, columns: Any, block: bytes, *, settings: Any) -> int:
        self.log.append(("insert", settings["insert_deduplication_token"]))
        return next(self.written)


class _PG:
    def __init__(self, log: list[tuple[str, str]]) -> None:
        self.log = log

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def execute(self, sql: str, *args: Any) -> str:
        if "cell_move_units" in sql:
            self.log.append(("record", args[-1]))
        return "INSERT 0 1"


@pytest.mark.asyncio
async def test_a_clickhouse_unit_judges_the_rows_written_first_and_retries_under_a_new_token() -> (
    None
):
    log: list[tuple[str, str]] = []
    # Attempt 1: F1 and F3 agree, but the insert writes nothing (its token was already
    # spent). Attempt 2: F1, F3, then F2 at the target.
    source = _CH(log, ["2:7", "2:7", "2:7", "2:7"], [])
    target = _CH(log, ["2:7"], [0, 2])
    got = await copy.copy_ch_unit(source, target, _PG(log), MOVE, TABLE, "all")
    assert got == "f1:2:7"
    attempt = [
        ("fingerprint", "src.t"),
        ("read", "src.t"),
        ("fingerprint", "src.t"),
        ("record", "forgotten"),
        ("execute", "DELETE FROM dst.t"),
    ]
    token = f"{MOVE.move_id}/{MOVE.owner}/loom.t/all"
    assert log == [
        *attempt,
        ("insert", f"{token}/1"),
        *attempt,
        ("insert", f"{token}/2"),
        ("fingerprint", "dst.t"),
        ("record", "f1:2:7"),
    ]


@pytest.mark.asyncio
async def test_a_unit_whose_source_changes_during_each_read_fails_with_nothing_deleted() -> None:
    log: list[tuple[str, str]] = []
    source = _CH(log, ["1:1", "2:2"] * copy.ATTEMPTS, [])
    with pytest.raises(copy.CopyFailed, match="loom.t"):
        await copy.copy_ch_unit(source, _CH(log, [], []), _PG(log), MOVE, TABLE, "all")
    assert {kind for kind, _ in log} == {"fingerprint", "read"}


@pytest.mark.asyncio
async def test_a_staged_unit_is_checked_in_staging_and_moved_into_place() -> None:
    log: list[tuple[str, str]] = []
    staged = dataclasses.replace(TABLE, staged=True, projected=True)
    source = _CH(log, ["3:9", "3:9"], [])
    target = _CH(log, ["3:9", "3:9"], [3])
    await copy.copy_ch_unit(source, target, _PG(log), MOVE, staged, "202601")
    executed = [sql for kind, sql in log if kind == "execute"]
    assert executed == [
        "ALTER TABLE dst.t DELETE",
        "CREATE TABLE IF NOT EXISTS dst._cell_move_t AS dst.t",
        "ALTER TABLE dst._cell_move_t DROP PARTITION ID '202601'",
        "ALTER TABLE dst._cell_move_t MOVE PARTITION ID '202601' TO TABLE dst.t",
    ]
    assert ("fingerprint", "dst._cell_move_t") in log


@pytest.mark.asyncio
async def test_a_partition_id_that_is_not_clickhouses_is_refused() -> None:
    with pytest.raises(copy.NotCopyable):
        await copy.copy_ch_unit(None, None, None, MOVE, TABLE, "x' OR 1")


def test_the_statements_a_copy_builds() -> None:
    assert TABLE.fingerprint_sql("src.t") == (
        "SELECT count() AS _cell_move_rows, toString(sum(cityHash64(tuple(org, id)))) "
        "AS _cell_move_hash FROM src.t FINAL WHERE org = {org:String} "
        "AND _partition_id = {p:String}"
    )
    assert TABLE.read_sql().endswith("FORMAT Native")
    keyed = copy.PgTable("t", ("org", "namespace", "v"), ("org", "namespace"), True)
    assert keyed.select() == (
        'SELECT "org", "namespace", "v" FROM loom."t" r WHERE org = $1 AND namespace = $2 '
        'ORDER BY "org", "namespace"'
    )
    whole = copy.PgTable("t", ("org", "v"), (), False)
    assert whole.select().endswith('WHERE org = $1 ORDER BY r::text COLLATE "C"')
    assert MOVE.token("loom.t/all", 3) == f"{'m' * 32}/{'o' * 32}/loom.t/all/3"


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
