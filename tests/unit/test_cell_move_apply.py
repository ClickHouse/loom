"""`loom cell move apply` without stores (server/cli/cell_move_apply.py): which units the
marked keys name; a ClickHouse unit C1 no longer holds the org in, emptied and recorded with
no insert; a security mirror's copy written inside `publishing()`; the seal's wait on C1's
readers and the lifts it ends in; a lift's order; a flip the router refuses after the last
pass, which lifts the run before C2's registry is written; the write pause, stopped at C2's
commit; and the command's limits and exit codes."""

from __future__ import annotations

import argparse
import contextlib
from typing import Any

import httpx
import pytest

from server.cli import cell_move
from server.cli import cell_move_apply as apply
from server.cli import cell_move_copy as copy
from server.core import org_registry

MOVE = copy.Move("m" * 32, "o" * 32, "x")


def _run(**tables: copy.PgTable) -> apply.Run:
    limits = apply.Limits(max_window=600.0, drain_timeout=60.0, wait=5.0)
    return apply.Run(
        cells=None,  # type: ignore[arg-type]
        directory=None,  # type: ignore[arg-type]
        move=MOVE,
        limits=limits,
        pg_tables=list(tables.values()),
        pg_window=[],
        ch_tables=[],
        ch_window=[],
        fmt="binary",
        c1=None,  # type: ignore[arg-type]
        fenced=[],
        pause=apply.Pause(limits.max_window),
    )


def test_a_marked_key_names_its_tables_unit_and_a_child_its_parents() -> None:
    records = copy.PgTable("records", ("org", "namespace", "id"), ("org", "namespace", "id"), True)
    grants = copy.PgTable("namespace_grants", ("org", "id"), ("org", "id"), False)
    run = _run(records=records, namespace_grants=grants)
    marks = [
        ("records", {"org": "x", "namespace": "a", "id": 1}),
        ("records", {"org": "x", "namespace": "b", "id": 2}),
        ("record_fields", {"org": "x", "namespace": "c", "record": 3}),
        ("namespace_grants", {"org": "x", "id": 4}),
        ("cell_readers", {"participant": "p"}),
        ("not_a_table", {"org": "x"}),
    ]
    assert apply.units_of(run, marks, frozenset({"fenced", "revocation"})) == {
        "records": {"a", "b", "c"},
        "namespace_grants": None,
    }
    assert apply.units_of(run, marks, frozenset({"fenced"})) == {"records": {"a", "b", "c"}}
    # A key that names no namespace of a namespaced table is its whole table's unit.
    assert apply.units_of(run, [*marks, ("records", {"org": "x"})], frozenset({"fenced"})) == {
        "records": None
    }


class _CH:
    def __init__(self, log: list[str], fps: list[str]) -> None:
        self.log, self.fps = log, iter(fps)

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        n, h = next(self.fps).split(":")
        return {"_cell_move_rows": n, "_cell_move_hash": h}

    async def raw_bytes(self, sql: str, params: dict[str, Any]) -> bytes:
        return b""

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
        self.log.append(sql.split(" WHERE ")[0])
        return 0

    async def insert_native(self, *args: Any, **kwargs: Any) -> int:
        raise AssertionError("an empty unit inserts nothing")


class _Records:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def execute(self, sql: str, *args: Any) -> str:
        if "cell_move_units" in sql:
            self.log.append(f"record {args[-1]}")
        return "INSERT 0 1"


@pytest.mark.asyncio
async def test_a_partition_c1_no_longer_holds_is_emptied_and_recorded_with_no_insert() -> None:
    log: list[str] = []
    table = copy.ChTable("loom.t", "src.t", "dst.t", ("org", "id"), True, False, True)
    source, target = _CH(log, ["0:0", "0:0"]), _CH(log, ["0:0"])
    assert await copy.copy_ch_unit(source, target, _Records(log), MOVE, table, "all") == "f1:0:0"
    assert log == ["record forgotten", "DELETE FROM dst.t", "record f1:0:0"]


@pytest.mark.asyncio
async def test_a_security_mirrors_copy_is_written_as_its_sender_writes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[str] = []

    class _Target(_CH):
        async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
            self.log.append(f"publishing={copy.pg_mirrors._publishing.get()}")
            return 0

    monkeypatch.setattr(copy.pg_mirrors, "mirrored", lambda name: name == "loom.mirror")
    for name, said in (("loom.mirror", "publishing=True"), ("loom.t", "publishing=False")):
        log.clear()
        table = copy.ChTable(name, "src.t", "dst.t", ("org", "id"), True, False, True)
        source, target = _CH(log, ["0:0", "0:0"]), _Target(log, ["0:0"])
        await copy.copy_ch_unit(source, target, _Records(log), MOVE, table, "all")
        assert said in log and copy.pg_mirrors._publishing.get() is False


class _Source:
    """C1's Postgres for the seal: the tenancy write answers `UPDATE 1`, and each read of
    the readers answers the next list."""

    def __init__(self, readers: list[list[dict[str, Any]]]) -> None:
        self.readers = iter(readers)
        self.states: list[str] = []

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def fetchval(self, sql: str, *args: Any) -> int:
        return 7

    async def execute(self, sql: str, *args: Any) -> str:
        if "UPDATE loom.tenancy" in sql:
            self.states.append(args[2])
        return "UPDATE 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == org_registry._UNACKNOWLEDGED and args == (7,)
        return next(self.readers)


def _reader(window_s: float | None, age_s: float = 1.0) -> dict[str, Any]:
    return {"participant": "p1", "orgs_seq": 6, "age_s": age_s, "window_s": window_s}


@pytest.fixture
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*args: Any) -> None:
        return None

    monkeypatch.setattr(apply, "wait_out", _none)
    monkeypatch.setattr(apply.asyncio, "sleep", _none)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_the_seal_waits_for_each_reader_below_it_until_it_acknowledges() -> None:
    run = _run()
    source = _Source([[_reader(30.0)], [_reader(30.0, age_s=2.0)], []])
    run.cells = type("Cells", (), {"source_pg": source})()  # type: ignore[assignment]
    assert await apply.seal(run) == 7
    assert source.states == ["sealed"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_the_seal_lifts_on_a_reader_of_an_earlier_build_or_one_past_the_window() -> None:
    for readers, said in (
        ([_reader(None)], "a build before migration"),
        ([_reader(900.0)], "past --max-window"),
    ):
        run = _run()
        run.cells = type("Cells", (), {"source_pg": _Source([readers])})()  # type: ignore[assignment]
        run.pause.start()
        with pytest.raises(cell_move.Lifted, match=said):
            await apply.seal(run)


@pytest.mark.asyncio
async def test_a_lift_drops_the_constraints_before_c1_serves_the_org_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[str] = []

    async def _drop(side: Any, databases: Any, move_id: str, seconds: float) -> None:
        log.append(f"drop {move_id}")

    class _C1(_Source):
        async def execute(self, sql: str, *args: Any) -> str:
            log.append(sql.split(" WHERE ")[0].split(" SET ")[0])
            return "UPDATE 1"

    monkeypatch.setattr(apply.fence, "drop", _drop)
    run = _run()
    run.cells = type(  # type: ignore[assignment]
        "Cells", (), {"source_pg": _C1([]), "databases": lambda self: ({"loom": "c1"}, {})}
    )()
    await apply.lift(run)
    assert log == [
        f"drop {MOVE.move_id}",
        "SELECT pg_advisory_xact_lock($1)",
        "UPDATE loom.tenancy",
        "DELETE FROM loom.cell_move_dirty",
        "DELETE FROM loom.cell_move_claimed",
    ]


class _Router:
    """The router for a run whose org a suspension stops: active before the drain, the
    flip refused after the last pass. `configured` lists the org in C1's configuration from
    that read of C1's row on (0 for never)."""

    def __init__(self, configured: int = 0) -> None:
        self.configured, self.reads = configured, 0

    async def unfinished(self, org: str) -> dict[str, Any]:
        return {"move_id": MOVE.move_id, "from_cell": "eu-1", "to_cell": "eu-2"}

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        if path.endswith("/flipping"):
            raise cell_move.Refused("org 'x' is suspended: only an active org flips")
        return {"org_row": {"state": "active"}}

    async def cell(self, name: str) -> dict[str, Any]:
        self.reads += 1
        listed = 0 < self.configured <= self.reads
        fp = {"v": 1, "fields": {"configured_orgs": ["x"] if listed else []}}
        return {"is_first": False, "current_fp": fp, "next_fp": None}


def _stepped(monkeypatch: pytest.MonkeyPatch, done: list[str], router: _Router) -> Any:
    """A run whose every step but the router's records its name in `done`."""

    def _step(name: str, answer: Any = None) -> Any:
        async def _done(*args: Any, **kwargs: Any) -> Any:
            done.append(name)
            return answer

        return _done

    run = _run()
    run.directory = router  # type: ignore[assignment]
    run.cells = type(  # type: ignore[assignment]
        "Cells",
        (),
        {"source": type("Source", (), {"cell": "eu-1"})(), "source_pg": _Source([])},
    )()
    taken = {"move_id": MOVE.move_id, "state": "open"}
    monkeypatch.setattr(apply.settings, "cell", "eu-2")
    monkeypatch.setattr(cell_move, "claim", _step("claim", taken))
    monkeypatch.setattr(cell_move, "own_rows", _step("own_rows"))
    monkeypatch.setattr(cell_move, "blockers", _step("blockers", []))
    monkeypatch.setattr(cell_move, "check_versions", _step("check_versions", {}))
    monkeypatch.setattr(apply, "_prepare", _step("prepare", run))
    monkeypatch.setattr(apply, "_row", _step("row", {"state": "held"}))
    monkeypatch.setattr(apply, "_readers_refusal", _step("readers", ""))
    monkeypatch.setattr(apply, "drain", _step("drain", 1.0))
    monkeypatch.setattr(apply, "fence_clickhouse", _step("fence_clickhouse", True))
    for name in ("fence_postgres", "drain_deliveries", "delta", "final_check", "seal"):
        monkeypatch.setattr(apply, name, _step(name))
    for name in ("last_pass", "lift", "write_registry"):
        monkeypatch.setattr(apply, name, _step(name))
    return run


@pytest.mark.asyncio
async def test_a_suspension_before_the_flip_lifts_the_run_and_writes_no_registry_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []
    router = _Router()
    run = _stepped(monkeypatch, done, router)
    with pytest.raises(cell_move.Lifted, match="suspended"):
        await apply.apply(run.cells, router, "x", run.limits)  # type: ignore[arg-type]
    assert done[-2:] == ["last_pass", "lift"] and "write_registry" not in done


@pytest.mark.asyncio
async def test_a_configured_org_of_the_source_stops_the_drain_and_lifts_at_the_seal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While C1's configuration names the org, the drain does not start; named again after
    the drain (a pending update), the run lifts before the seal."""
    done: list[str] = []
    router = _Router(configured=1)
    run = _stepped(monkeypatch, done, router)
    with pytest.raises(cell_move.Refused, match="`loom cell update --cell eu-1 --config`"):
        await apply.apply(run.cells, router, "x", run.limits)  # type: ignore[arg-type]
    assert "drain" not in done
    done.clear()
    router = _Router(configured=2)
    run = _stepped(monkeypatch, done, router)
    with pytest.raises(cell_move.Lifted, match="`loom cell update --cell eu-1 --config`"):
        await apply.apply(run.cells, router, "x", run.limits)  # type: ignore[arg-type]
    assert "drain" in done and "seal" not in done and done[-1] == "lift"


def test_the_write_pause_stops_at_the_switch() -> None:
    pause = apply.Pause(1.0)
    assert pause.elapsed() == 0.0 and pause.left() == float("inf")
    pause.start()
    pause.started = (pause.started or 0.0) - 5.0
    with pytest.raises(cell_move.Lifted, match="--max-window"):
        pause.require("the flip")
    pause.stop()
    stopped = pause.elapsed()
    assert stopped >= 5.0 and pause.elapsed() == stopped


def test_apply_parses_its_limits() -> None:
    parser = argparse.ArgumentParser()
    cell_move.add_move_parser(parser.add_subparsers(dest="cmd"))
    base = ["move", "apply", "--org", "x", "--to", "eu-2", "--source-env", "s.env"]
    args = parser.parse_args(base)
    assert (args.func, args.max_window, args.drain_timeout, args.wait) == (
        cell_move.cmd_apply,
        600.0,
        1800.0,
        60.0,
    )
    args = parser.parse_args(
        [*base, "--max-window", "5m", "--wait", "90s", "--drain-timeout", "1h"]
    )
    assert (args.max_window, args.wait, args.drain_timeout) == (300.0, 90.0, 3600.0)
    for bad in ("soon", "0", "-5m"):
        with pytest.raises(SystemExit):
            parser.parse_args([*base, "--max-window", bad])


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (cell_move.Refused("no"), 2),
        (cell_move.Lifted("lifted"), 3),
        (cell_move.Blocked("parked"), 5),
        (copy.CopyFailed("unit"), 5),
        (RuntimeError("lost"), 4),
    ],
)
def test_a_move_command_exits_by_what_stopped_it(
    error: Exception, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _cells(source: Any, ch: Any) -> Any:
        return None

    async def _close(cells: Any) -> None:
        return None

    def _connected(run: Any, **kwargs: Any) -> int:
        import asyncio

        return asyncio.run(run(None))

    monkeypatch.setattr(cell_move, "_args_problem", lambda args: "")
    router = httpx.URL("https://router.test")
    monkeypatch.setattr(cell_move.cell_cli, "operator_router", lambda args: router)
    monkeypatch.setattr(cell_move, "read_source", lambda path: None)
    monkeypatch.setattr(cell_move, "_open_cells", _cells)
    monkeypatch.setattr(cell_move, "_close_cells", _close)
    monkeypatch.setattr(cell_move, "run_connected", _connected)

    async def _step(cells: Any, directory: Any) -> dict[str, Any]:
        raise error

    args = argparse.Namespace(move_cmd="apply", source_env="s.env", org="x")
    assert cell_move._run(args, _step) == code
