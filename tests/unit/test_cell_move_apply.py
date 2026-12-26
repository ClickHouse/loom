"""`loom cell move apply` without stores (server/cli/cell_move_apply.py): which units the
marked keys name; a ClickHouse unit C1 no longer holds the org in, emptied and recorded with
no insert; a security mirror's copy written inside `publishing()`; change detection that
reads a unit only where its part set changed; the final check copying each unit once; the
seal's wait on C1's readers and the lifts it ends in; C2's readers of an earlier build
refused before the drain; the fence's last try lifting without another drain; a window
prediction and a blocker after the drain lifting; a lift's order; a flip the router refuses
after the last pass, which lifts the run before C2's registry is written; a failed flip
call lifting only while the router holds the move open; a flip that writes nothing at C2
unless C1 is sealed; C1's row `moved` checked after the flip; the seq lock before C2's row
lock; the write pause, stopped at C2's switch; and the command's limits and exit codes."""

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
        ident=MOVE,
        limits=limits,
        pg_tables=list(tables.values()),
        pg_window=[],
        ch_tables=[],
        ch_window=[],
        fmt="binary",
        c1=None,  # type: ignore[arg-type]
        fenced=[],
        parts=None,  # type: ignore[arg-type]
        pause=apply.Pause(limits.max_window),
    )


def _step(done: list[str], name: str, answer: Any = None) -> Any:
    """A step that logs its name in `done` and answers `answer`."""

    async def _done(*args: Any, **kwargs: Any) -> Any:
        done.append(name)
        return answer

    return _done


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
            self.log.append(f"record {args[5]}")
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


class _Fingerprints:
    """A cell's ClickHouse: each partition's fingerprint from `fps`, logging each one read,
    and the partitions holding the org from `holding`."""

    def __init__(self, fps: dict[str, str], holding: set[str]) -> None:
        self.fps, self.holding = fps, holding
        self.read: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.read.append(params["p"])
        n, h = self.fps.get(params["p"], "0:0").split(":")
        return {"_cell_move_rows": n, "_cell_move_hash": h}

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"p": p} for p in sorted(self.holding & set(params["ps"]))]


class _Units:
    """C2's Postgres: the recorded units from `units`, logging each part sets recorded."""

    def __init__(self, units: dict[str, tuple[str, str]]) -> None:
        self.units = units
        self.parts: list[tuple[str, str]] = []

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [
            {"partition_id": p, "fingerprint": fp, "parts": parts}
            for p, (fp, parts) in self.units.items()
        ]

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("UPDATE loom.cell_move_units"):
            self.parts.append((args[3], args[5]))
        return "UPDATE 1"


class _PartSets:
    def __init__(self, c1: dict[str, str], c2: dict[str, str]) -> None:
        self.c1, self.c2 = c1, c2

    async def at_source(self, table: Any) -> dict[str, str]:
        return self.c1

    async def at_target(self, table: Any) -> dict[str, str]:
        return self.c2


@pytest.mark.asyncio
async def test_a_unit_is_read_again_only_where_its_part_set_changed() -> None:
    table = copy.ChTable("loom.t", "src.t", "dst.t", ("org", "id"), False, False, False)
    units = {
        "a": ("f1:2:10", "a1/a2"),
        "b": ("f1:3:20", "b1/b2"),
        "c": ("forgotten", ""),
    }
    c1 = _Fingerprints({"b": "3:20", "d": "1:5"}, holding={"d"})
    c2 = _Fingerprints({"a": "1:9"}, holding=set())
    run = _run()
    run.cells = _cells_of(source_ch=c1, target_ch=c2, target_pg=_Units(units))
    # b's parts merged at C1, d is a partition the org has written since.
    run.parts = _PartSets(  # type: ignore[assignment]
        {"a": "a1", "b": "b1-merged", "c": "c1", "d": "d1", "e": "e1"},
        {"a": "a2", "b": "b2", "c": "c2"},
    )
    differ = await apply.ch_differs(run, [table], target_too=True)
    assert differ == [(table, "c"), (table, "d")]
    assert c1.read == ["b", "c", "d"] and c2.read == []
    assert run.cells.target_pg.parts == [("b", "b1-merged/b2")]

    # A write at C2 changes a's set there, and its fingerprint there no longer matches.
    run.parts.c2 = {**run.parts.c2, "a": "a2-written"}  # type: ignore[attr-defined]
    assert (table, "a") in await apply.ch_differs(run, [table], target_too=True)
    assert c2.read == ["a"]
    # Without the target, C2's sets are not read.
    c1.read.clear()
    assert await apply.ch_differs(run, [table], target_too=False) == [(table, "c"), (table, "d")]


@pytest.mark.asyncio
async def test_the_final_check_copies_each_unit_once(monkeypatch: pytest.MonkeyPatch) -> None:
    table = copy.ChTable("loom.t", "src.t", "dst.t", ("org", "id"), False, False, False)
    run = _run()
    copied: list[list[Any]] = []
    answers = iter([[(table, "p")], []])

    async def _differs(*args: Any, **kwargs: Any) -> list[Any]:
        return next(answers)

    async def _unrecorded(*args: Any) -> list[Any]:
        return [(table, "p")] if not copied else []

    async def _copy(run: Any, units: list[Any]) -> int:
        copied.append(units)
        return len(units)

    async def _nothing(*args: Any) -> tuple[list[str], list[str]]:
        return [], []

    monkeypatch.setattr(apply, "open_work", _nothing)
    monkeypatch.setattr(apply, "owed", _nothing)
    monkeypatch.setattr(apply, "ch_differs", _differs)
    monkeypatch.setattr(apply, "unrecorded", _unrecorded)
    monkeypatch.setattr(apply, "marks_left", _step([], "marks_left", 0))
    monkeypatch.setattr(apply, "dirty_pass", _step([], "dirty_pass", 0))
    monkeypatch.setattr(apply, "copy_ch", _copy)
    await apply.final_check(run)
    assert copied == [[(table, "p")]]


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
    flip refused after the last pass."""

    async def unfinished(self, org: str) -> dict[str, Any]:
        return {"move_id": MOVE.move_id, "from_cell": "eu-1", "to_cell": "eu-2"}

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        if path.endswith("/flipping"):
            raise cell_move.Refused("org 'x' is suspended: only an active org flips")
        return {"org_row": {"state": "active"}}


def _steps_to_the_flip(
    monkeypatch: pytest.MonkeyPatch, run: apply.Run, done: list[str], **answers: Any
) -> None:
    """Replace every step of `apply` before the router's flip by one that logs its name;
    `answers` gives a step's answer (the drain's seconds, the blockers, ...)."""
    taken = {"move_id": MOVE.move_id, "state": "open"}
    monkeypatch.setattr(apply.settings, "cell", "eu-2")
    monkeypatch.setattr(cell_move, "claim", _step(done, "claim", taken))
    monkeypatch.setattr(cell_move, "own_rows", _step(done, "own_rows"))
    monkeypatch.setattr(cell_move, "blockers", _step(done, "blockers", answers.get("blockers", [])))
    monkeypatch.setattr(cell_move, "check_versions", _step(done, "check_versions", {}))
    monkeypatch.setattr(apply, "prepare", _step(done, "prepare", run))
    monkeypatch.setattr(apply, "_row", _step(done, "row", {"state": "held"}))
    monkeypatch.setattr(apply, "_readers_refusal", _step(done, "readers", ""))
    earlier = answers.get("earlier_builds", "")
    monkeypatch.setattr(apply, "_earlier_builds", _step(done, "earlier_builds", earlier))
    monkeypatch.setattr(apply, "drain", _step(done, "drain", answers.get("drain", 1.0)))
    monkeypatch.setattr(apply, "fence_clickhouse", _step(done, "fence_clickhouse", True))
    for name in ("fence_postgres", "drain_deliveries", "delta", "final_check", "seal"):
        monkeypatch.setattr(apply, name, _step(done, name))
    for name in ("last_pass", "lift", "write_registry", "drain_loop"):
        monkeypatch.setattr(apply, name, _step(done, name))


def _cells_of(**stores: Any) -> Any:
    return type("Cells", (), {"source": type("Source", (), {"cell": "eu-1"})(), **stores})()


@pytest.mark.asyncio
async def test_a_suspension_before_the_flip_lifts_the_run_and_writes_no_registry_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []
    run = _run()
    run.directory = router = _Router()  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done)

    with pytest.raises(cell_move.Lifted, match="suspended"):
        await apply.apply(run.cells, router, "x", run.limits)  # type: ignore[arg-type]
    assert done[-2:] == ["last_pass", "lift"] and "write_registry" not in done


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "error", "said", "drained"),
    [
        ({"earlier_builds": "an earlier build"}, cell_move.Refused, "earlier build", False),
        ({"drain": 900.0}, cell_move.Lifted, "prediction", True),
        ({"blockers": ["postgres x: holds rows"]}, cell_move.Blocked, "holds rows", True),
    ],
)
async def test_what_stops_a_run_before_the_flip_and_whether_it_changed_c1(
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[str, Any],
    error: type[Exception],
    said: str,
    drained: bool,
) -> None:
    # A refusal comes before the drain, the first step that changes C1's row.
    done: list[str] = []
    run = _run()
    run.directory = router = _Router()  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done, **answers)

    with pytest.raises(error, match=said):
        await apply.apply(run.cells, router, "x", run.limits)  # type: ignore[arg-type]
    assert ("drain" in done) is drained and done[-1] == "lift"


@pytest.mark.asyncio
async def test_the_fences_last_try_lifts_without_another_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []
    run = _run()
    run.directory = router = _Router()  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done)
    monkeypatch.setattr(apply, "fence_clickhouse", _step(done, "fence_clickhouse", False))

    with pytest.raises(cell_move.Lifted, match="fences"):
        await apply.apply(run.cells, router, "x", run.limits)  # type: ignore[arg-type]
    assert done.count("fence_clickhouse") == apply.FENCE_TRIES
    assert done.count("drain_loop") == apply.FENCE_TRIES - 1
    assert done[-2:] == ["fence_clickhouse", "lift"]


class _Flipping:
    """The router for the flip's call: the POST fails with `error`, and a read of the
    move answers `state` (raises when it is None)."""

    def __init__(self, error: Exception, state: str | None) -> None:
        self.error, self.state = error, state

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        if path.endswith("/flipping"):
            raise self.error
        if self.state is None:
            raise httpx.ConnectError("the router is unreachable")
        return {"state": self.state}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "state", "lifted"),
    [
        (cell_move.Refused("org 'x' is suspended"), "open", True),
        (httpx.ReadTimeout("timed out"), "open", True),
        (httpx.ReadTimeout("timed out"), "flipping", False),
        (RuntimeError("the router answered 502"), "flipping", False),
        (httpx.ReadTimeout("timed out"), None, False),
    ],
)
async def test_a_failed_flip_call_lifts_only_while_the_router_holds_the_move_open(
    monkeypatch: pytest.MonkeyPatch, error: Exception, state: str | None, lifted: bool
) -> None:
    done: list[str] = []
    monkeypatch.setattr(apply, "lift", _step(done, "lift"))
    run = _run()
    run.directory = _Flipping(error, state)  # type: ignore[assignment]
    with pytest.raises(cell_move.Lifted if lifted else type(error)):
        await apply.start_flip(run)
    assert done == (["lift"] if lifted else [])


class _Rows:
    """A Postgres whose org row reads `row`, logging each statement's first words, with
    every compare-and-set of a tenancy row matching none."""

    def __init__(self, row: dict[str, Any] | None, log: list[str]) -> None:
        self.row, self.log = row, log

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.log.append(sql.split(" FROM ")[0])
        return self.row

    async def fetchval(self, sql: str, *args: Any) -> int:
        return 7

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(sql.split(" WHERE ")[0].split(" SET ")[0])
        return "UPDATE 0"


@pytest.mark.asyncio
async def test_a_flip_writes_nothing_at_c2_unless_c1_is_sealed_by_the_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []
    monkeypatch.setattr(apply, "write_registry", _step(done, "write_registry"))
    other = {"state": "sealed", "move_id": "n" * 32, "owner": MOVE.owner, "peer_cell": None}
    for row in ({**other, "move_id": MOVE.move_id, "state": "held"}, other, None):
        run = _run()
        run.cells = _cells_of(source_pg=_Rows(row, []))
        with pytest.raises(cell_move.Blocked, match="abort"):
            await apply.flip(run, {"org_row": {}, "peer_host": "x.eu-2.test"})
    assert done == []


@pytest.mark.asyncio
async def test_c1s_row_after_the_flip_is_moved_or_the_run_stops() -> None:
    for state, stops in (("moved", False), ("sealed", True), ("held", True)):
        run = _run()
        row = {"state": state, "move_id": MOVE.move_id, "owner": MOVE.owner, "peer_cell": None}
        run.cells = _cells_of(source_pg=_Rows(row, []))
        if stops:
            with pytest.raises(cell_move.Blocked, match="C1 may serve"):
                await apply.moved(run.cells, run.ident, "x.eu-2.test")
        else:
            await apply.moved(run.cells, run.ident, "x.eu-2.test")


@pytest.mark.asyncio
async def test_the_registry_write_takes_the_seq_lock_before_c2s_row_lock() -> None:
    log: list[str] = []
    run = _run()
    row = {"state": "held", "move_id": MOVE.move_id, "owner": MOVE.owner}
    run.cells = _cells_of(target_pg=_Rows(row, log))
    await apply.write_registry(run, {})
    assert log == ["SELECT pg_advisory_xact_lock($1)", "SELECT state, move_id, owner"]


@pytest.mark.asyncio
async def test_the_write_pause_stops_at_c2s_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _run()
    run.pause.start()
    seen: list[tuple[str, bool]] = []

    def _at(name: str, answer: Any = None) -> Any:
        async def _done(*args: Any, **kwargs: Any) -> Any:
            seen.append((name, run.pause.stopped is not None))
            return answer

        return _done

    class _Directory:
        async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
            seen.append((path.rsplit("/", 1)[-1], run.pause.stopped is not None))
            return {"state": "flipped"}

    run.directory = _Directory()  # type: ignore[assignment]
    for name in ("require_sealed", "write_registry", "raise_task_seq", "move_in", "moved"):
        monkeypatch.setattr(apply, name, _at(name))
    monkeypatch.setattr(apply, "switch", _at("switch", True))
    assert await apply.flip(run, {"org_row": {}, "peer_host": "h"}) == {
        "switched": True,
        "state": "flipped",
    }
    assert seen == [
        ("require_sealed", False),
        ("write_registry", False),
        ("raise_task_seq", False),
        ("switch", False),
        ("move_in", True),
        ("flipped", True),
        ("moved", True),
    ]


def test_the_write_pause_lifts_past_max_window_and_keeps_its_length_once_stopped() -> None:
    pause = apply.Pause(1.0)
    assert pause.elapsed() == 0.0 and pause.left() == float("inf")
    pause.start()
    pause.started = (pause.started or 0.0) - 5.0
    with pytest.raises(cell_move.Lifted, match="--max-window"):
        pause.require("the flip")
    pause.stop()
    stopped = pause.elapsed()
    assert stopped >= 5.0 and pause.elapsed() == stopped


class _Readers:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == org_registry._UNACKNOWLEDGED and args == (apply._EVERY_SEQ,)
        return self.rows


@pytest.mark.asyncio
async def test_c2s_readers_of_an_earlier_build_refuse_the_run() -> None:
    windowed = {**_reader(30.0), "participant": "keeps-a-window"}
    assert await apply._earlier_builds(_Readers([windowed])) == ""
    said = await apply._earlier_builds(_Readers([windowed, _reader(None, age_s=3 * 3600.0)]))
    assert "p1" in said and "keeps-a-window" not in said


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
    for bad in ("soon", "0", "-5m", "nan", "inf", "-inf"):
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
