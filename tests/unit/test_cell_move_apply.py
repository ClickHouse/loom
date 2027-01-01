"""`loom cell move apply` without stores (server/cli/cell_move_apply.py): which units the
marked keys name; a ClickHouse unit C1 no longer holds the org in, emptied and recorded with
no insert; change detection that reads a unit only where its part set changed; a staged
table's units copied through one staging table created before them; the final check copying
each unit once and checking again after its last copy; the seal's wait on C1's readers and
the lifts it ends in; C2's readers of an earlier build refused before the drain, and one
that stopped reading lifting when the switch would pass the window; the fence's last try
lifting without another drain; a window prediction and a blocker after the drain lifting; an
interrupted run lifting; a lift's order; a constraint drop that reads again past its
deadline; a unit C1 changes during the last pass's read copied again, lifting only when it
keeps changing; a flip the router refuses after the last pass, which lifts the run before
C2's registry is written; a failed flip call lifting only when the router refused it; a
refusal after the router's flip exiting as unfinished; a re-run past the router's flip
skipping the copy's checks; a flip that writes nothing at C2 unless C1 is sealed; C1's row
`moved` checked after the flip; the seq lock before C2's row lock; database names quoted;
the write pause, stopped at C2's switch; a read of C1's row whose reply is lost exiting as a
lift, before the drain as before the seal; a stop before the drain lifting nothing, and one
after it whose lift fails exiting 4; and the command's limits, exit codes and lift
advice."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import math
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.cli import cell_control, cell_move, cell_move_copy
from server.cli import cell_move_apply as apply
from server.cli._proc import Terminated
from server.core import org_registry

# The content leg, which `test_cell_move_content.py` tests, finds no content.
pytestmark = pytest.mark.usefixtures("no_cell_move_content")

MOVE = cell_move_copy.Move("m" * 32, "o" * 32, "x")


def _run(**tables: cell_move_copy.PgTable) -> apply.Run:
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
        sets=None,  # type: ignore[arg-type]
        pause=apply.Pause(limits.max_window),
    )


def _step(done: list[str], name: str, answer: Any = None) -> Any:
    """A step that logs its name in `done` and answers `answer`."""

    async def _done(*args: Any, **kwargs: Any) -> Any:
        done.append(name)
        return answer

    return _done


def test_a_marked_key_names_its_tables_unit_and_a_child_its_parents() -> None:
    records = cell_move_copy.PgTable(
        "records", ("org", "namespace", "id"), ("org", "namespace", "id"), True
    )
    grants = cell_move_copy.PgTable("namespace_grants", ("org", "id"), ("org", "id"), False)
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
    """A cell's ClickHouse for one unit: each fingerprint read from `fps`, a read of the
    org's rows that streams none, and the clear's probe finding a row."""

    def __init__(self, log: list[str], fps: list[str]) -> None:
        self.log, self.fps = log, iter(fps)

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        if sql.startswith("SELECT count() AS n"):
            return {"n": 1}
        n, h = next(self.fps).split(":")
        return {"_cell_move_rows": n, "_cell_move_hash": h}

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: dict[str, Any]) -> AsyncIterator[Any]:
        async def _none() -> AsyncIterator[bytes]:
            return
            yield b""

        yield _none()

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


def _table(name: str = "loom.t") -> cell_move_copy.ChTable:
    return cell_move_copy.ChTable(name, "src.t", "dst.t", ("org", "id"), False, False, False, False)


@pytest.mark.asyncio
async def test_a_partition_c1_no_longer_holds_is_emptied_and_recorded_with_no_insert() -> None:
    log: list[str] = []
    source, target = _CH(log, ["0:0", "0:0"]), _CH(log, ["0:0"])
    unit = await cell_move_copy.copy_ch_unit(
        source, target, _Records(log), MOVE, _table(), "all", threads=1
    )
    assert unit == "f1:0:0"
    assert log == ["record forgotten", "DELETE FROM dst.t", "record f1:0:0"]


class _Fingerprints:
    """A cell's ClickHouse: each partition's fingerprint from `fps`, logging each one
    read."""

    def __init__(self, fps: dict[str, str]) -> None:
        self.fps = fps
        self.read: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.read.append(params["p"])
        n, h = self.fps.get(params["p"], "0:0").split(":")
        return {"_cell_move_rows": n, "_cell_move_hash": h}


class _Units:
    """C2's Postgres: the recorded units from `units`, logging each part sets recorded."""

    def __init__(self, units: dict[str, tuple[str, str]]) -> None:
        self.units = units
        self.sets: list[tuple[str, str]] = []

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [
            {"partition_id": p, "fingerprint": fp, "parts": parts}
            for p, (fp, parts) in self.units.items()
        ]

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("UPDATE loom.cell_move_units"):
            self.sets.append((args[3], args[5]))
        return "UPDATE 1"


class _PartSets:
    """Each cell's part sets of the partitions holding the org's rows."""

    threads = 1

    def __init__(self, c1: dict[str, str], c2: dict[str, str]) -> None:
        self.c1, self.c2 = c1, c2

    async def at_source(self, table: Any, org: str) -> dict[str, str]:
        return self.c1

    async def at_target(self, table: Any, org: str) -> dict[str, str]:
        return self.c2


@pytest.mark.asyncio
async def test_a_unit_is_read_again_only_where_its_part_set_changed() -> None:
    table = _table()
    units = {
        "a": ("f1:2:10", "a1/a2"),
        "b": ("f1:3:20", "b1/b2"),
        "c": ("forgotten", ""),
        # Recorded by precopy, which reads no part set; C1 no longer holds the org there.
        "e": ("f1:1:7", ""),
    }
    c1 = _Fingerprints({"b": "3:20", "d": "1:5"})
    c2 = _Fingerprints({"a": "1:9"})
    run = _run()
    run.cells = _cells_of(source_ch=c1, target_ch=c2, target_pg=_Units(units))
    # b's part merged at C1, d is a partition the org has written since.
    run.sets = _PartSets(  # type: ignore[assignment]
        {"a": "a1", "b": "b1-merged", "c": "c1", "d": "d1"},
        {"a": "a2", "b": "b2", "c": "c2"},
    )
    differ = await apply.ch_differs(run, [table], target_too=True)
    assert differ == [(table, "c"), (table, "d"), (table, "e")]
    assert c1.read == ["b", "e"] and c2.read == []
    assert run.cells.target_pg.sets == [("b", "b1-merged/b2")]

    # A write at C2 changes a's set there, and its fingerprint there no longer matches.
    run.sets.c2 = {**run.sets.c2, "a": "a2-written"}  # type: ignore[attr-defined]
    assert (table, "a") in await apply.ch_differs(run, [table], target_too=True)
    assert c2.read == ["a"]
    # Without the target, C2's sets are not read.
    c1.read.clear()
    differ = await apply.ch_differs(run, [table], target_too=False)
    assert differ == [(table, "c"), (table, "d"), (table, "e")]


def _staging_steps(monkeypatch: pytest.MonkeyPatch, done: list[str], fails: str = "") -> None:
    """`copy_ch`'s staging and unit steps logged in `done`: a unit of partition "b" changes
    at C1 during its read, and one of partition `fails` raises."""

    async def _create(target: Any, table: cell_move_copy.ChTable, staging: str) -> None:
        done.append(f"create {staging}")

    async def _drop(target: Any, physical: str) -> None:
        done.append(f"drop {physical}")

    async def _unit(
        source: Any,
        target: Any,
        target_pg: Any,
        move: cell_move_copy.Move,
        table: cell_move_copy.ChTable,
        p: str,
        *,
        threads: int,
        sets: Any,
    ) -> str | None:
        done.append(f"copy {table.name}/{p}")
        if p == fails:
            raise cell_move_copy.CopyFailed(f"{table.name}/{p}")
        return None if p == "b" else "f1:1:1"

    monkeypatch.setattr(apply.cell_move_copy, "create_staging", _create)
    monkeypatch.setattr(apply.cell_move_copy, "drop_staging", _drop)
    monkeypatch.setattr(apply.cell_move_copy, "copy_ch_unit", _unit)


def _staging_run() -> apply.Run:
    run = _run()
    run.cells = _cells_of(target_ch=None, target_pg=None)
    run.sets = _PartSets({}, {})  # type: ignore[assignment]
    return run


@pytest.mark.asyncio
async def test_a_staged_tables_units_share_one_staging_table_created_before_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []
    staged, plain = dataclasses.replace(_table("loom.v"), staged=True), _table()
    _staging_steps(monkeypatch, done)
    units = [(staged, "a"), (plain, "a"), (staged, "b")]
    assert await apply.copy_ch(_staging_run(), units) == [(staged, "b")]
    staging = staged.staging(MOVE.owner)
    assert done == [
        f"create {staging}",
        "copy loom.v/a",
        "copy loom.t/a",
        "copy loom.v/b",
        f"drop {staging}",
    ]


@pytest.mark.asyncio
async def test_a_failed_unit_drops_the_staging_table_it_may_have_filled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A unit that stops between its insert and its move into place leaves the org's rows in
    # the staging table, which no erasure or removal at C2 reads.
    done: list[str] = []
    staged = dataclasses.replace(_table("loom.v"), staged=True)
    _staging_steps(monkeypatch, done, fails="a")
    with pytest.raises(cell_move_copy.CopyFailed, match="loom.v/a"):
        await apply.copy_ch(_staging_run(), [(staged, "a"), (staged, "c")])
    staging = staged.staging(MOVE.owner)
    assert done == [f"create {staging}", "copy loom.v/a", f"drop {staging}"]


@pytest.mark.asyncio
async def test_the_final_check_copies_each_unit_once(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _table()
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


@pytest.mark.asyncio
@pytest.mark.parametrize("differing", [apply.CHECK_TRIES, apply.CHECK_TRIES + 1])
async def test_the_final_check_checks_again_after_its_last_copy(
    monkeypatch: pytest.MonkeyPatch, differing: int
) -> None:
    # The first `differing` checks find the unit differs; the last copy is checked too.
    table = _table()
    checks: list[str] = []
    copies: list[str] = []

    async def _differs(*args: Any, **kwargs: Any) -> list[Any]:
        checks.append("check")
        return [(table, "p")] if len(checks) <= differing else []

    async def _copy(run: Any, units: list[Any]) -> int:
        copies.append("copy")
        return len(units)

    async def _nothing(*args: Any) -> tuple[list[str], list[str]]:
        return [], []

    monkeypatch.setattr(apply, "open_work", _nothing)
    monkeypatch.setattr(apply, "owed", _nothing)
    monkeypatch.setattr(apply, "ch_differs", _differs)
    monkeypatch.setattr(apply, "unrecorded", _step([], "unrecorded", []))
    monkeypatch.setattr(apply, "marks_left", _step([], "marks_left", 0))
    monkeypatch.setattr(apply, "dirty_pass", _step([], "dirty_pass", 0))
    monkeypatch.setattr(apply, "copy_ch", _copy)
    if differing == apply.CHECK_TRIES:
        await apply.final_check(_run())
    else:
        with pytest.raises(cell_move.Lifted, match="still differed"):
            await apply.final_check(_run())
    assert len(copies) == apply.CHECK_TRIES and len(checks) == apply.CHECK_TRIES + 1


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


def _reader(window_s: float | None, age_s: float = 1.0, quiet_s: float = 10.0) -> dict[str, Any]:
    return {
        "participant": "p1",
        "orgs_seq": 6,
        "age_s": age_s,
        "window_s": window_s,
        "quiet_s": quiet_s,
    }


@pytest.fixture
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*args: Any) -> None:
        return None

    monkeypatch.setattr(apply, "wait_out", _none)
    monkeypatch.setattr(apply.asyncio, "sleep", _none)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_the_seal_waits_for_each_reader_below_it_until_it_acknowledges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A reader that keeps reading is waited for, even with a window past --max-window, and
    # judged by the quiet bound it records: 12 s is within its 15 s, whatever the mover's.
    monkeypatch.setattr(apply.org_registry, "quiet_s", lambda: 10.0)
    run = _run()
    run.pause.start()
    reader = _reader(900.0, age_s=12.0, quiet_s=15.0)
    source = _Source([[_reader(900.0)], [reader], []])
    run.cells = type("Cells", (), {"source_pg": source})()  # type: ignore[assignment]
    assert await apply.seal(run) == 7
    assert source.states == ["sealed"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_the_seal_lifts_on_a_reader_of_an_earlier_build_or_one_past_the_window() -> None:
    for readers, said in (
        ([_reader(None)], "a build before migration"),
        ([_reader(900.0, age_s=60.0)], "past --max-window"),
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
        "Cells",
        (),
        {
            "source_pg": _C1([]),
            "databases": lambda self: cell_move_copy.Databases({"loom": "c1"}, {}),
        },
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
    that read of C1's row on, the router refuses the reads from `refused` on, and their
    replies are lost from `lost` on (0 for never)."""

    def __init__(self, configured: int = 0, refused: int = 0, lost: int = 0) -> None:
        self.configured, self.refused, self.lost, self.reads = configured, refused, lost, 0

    async def check(self, org: str, from_cell: str, to_cell: str) -> dict[str, Any]:
        move = {"move_id": MOVE.move_id, "from_cell": "eu-1", "to_cell": "eu-2", "state": "open"}
        return {"move": move}

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        if path.endswith("/flipping"):
            raise cell_move.Refused("org 'x' is suspended: only an active org flips")
        return {"org_row": {"state": "active"}}

    async def cell(self, name: str) -> dict[str, Any]:
        self.reads += 1
        if 0 < self.lost <= self.reads:
            # `Directory.cell` passes a timeout or a 503 on as the plain `cell_ch.Refused`.
            raise cell_control.refused("router reply unknown (ReadTimeout): stop and rerun")
        if 0 < self.refused <= self.reads:
            # As `Directory.cell` passes on a router refusal.
            raise cell_move.Refused(
                f"cell control: router refused the read (404 NO_SUCH_CELL): cell {name!r} is not "
                "in the directory"
            )
        listed = 0 < self.configured <= self.reads
        fp = {"v": 1, "fields": {"configured_orgs": ["x"] if listed else []}}
        return {"is_first": False, "current_fp": fp, "next_fp": None}


def _steps_to_the_flip(
    monkeypatch: pytest.MonkeyPatch, run: apply.Run, done: list[str], **answers: Any
) -> None:
    """Replace every step of `apply` before the router's flip by one that logs its name;
    `answers` gives a step's answer (the drain's seconds, the blockers, ...)."""
    taken = {"move_id": MOVE.move_id, "state": "open"}
    monkeypatch.setattr(apply.settings, "cell", "eu-2")
    monkeypatch.setattr(cell_move, "check_stores", _step(done, "check_stores"))
    monkeypatch.setattr(cell_move, "claim", _step(done, "claim", taken))
    monkeypatch.setattr(cell_move, "put_fences", _step(done, "put_fences"))
    monkeypatch.setattr(cell_move, "own_rows", _step(done, "own_rows"))
    monkeypatch.setattr(cell_move, "drop_staging_tables", _step(done, "drop_staging", []))
    monkeypatch.setattr(cell_move, "blockers", _step(done, "blockers", answers.get("blockers", [])))
    monkeypatch.setattr(cell_move, "check_versions", _step(done, "check_versions", {}))
    monkeypatch.setattr(apply.fence, "side", _step(done, "side"))
    monkeypatch.setattr(cell_move, "issuer_refusal", lambda _source, _org: "")
    monkeypatch.setattr(apply, "_prepare", _step(done, "prepare", run))
    monkeypatch.setattr(apply, "_row", _step(done, "row", {"state": "held"}))
    monkeypatch.setattr(apply, "_readers_refusal", _step(done, "readers", ""))
    waits = answers.get("switch_waits", "")
    monkeypatch.setattr(apply, "_switch_waits", _step(done, "switch_waits", waits))
    monkeypatch.setattr(apply, "drain", _step(done, "drain", answers.get("drain", 1.0)))
    monkeypatch.setattr(apply, "fence_clickhouse", _step(done, "fence_clickhouse", True))
    for name in ("fence_postgres", "drain_deliveries", "delta", "final_check", "seal"):
        monkeypatch.setattr(apply, name, _step(done, name))
    for name in ("last_pass", "lift", "write_registry", "drain_loop"):
        monkeypatch.setattr(apply, name, _step(done, name))


def _cells_of(**stores: Any) -> Any:
    source = type("Source", (), {"cell": "eu-1", "ch_cluster": None})()
    return type("Cells", (), {"source": source, "source_ch": None, **stores})()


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
        await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]
    # Both cells' versions and C2's readers are checked again before the flip.
    assert done[-4:] == ["last_pass", "check_versions", "switch_waits", "lift"]
    assert "write_registry" not in done


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "error", "said", "drained"),
    [
        ({"switch_waits": "an earlier build"}, cell_move.Refused, "earlier build", False),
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
    # A refusal comes before the drain, the first step that changes C1's row, so it lifts
    # nothing.
    done: list[str] = []
    run = _run()
    run.directory = router = _Router()  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done, **answers)

    with pytest.raises(error, match=said):
        await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]
    assert ("drain" in done) is drained and ("lift" in done) is drained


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
        await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]
    assert done.count("fence_clickhouse") == apply.FENCE_TRIES
    assert done.count("drain_loop") == apply.FENCE_TRIES - 1
    assert done[-2:] == ["fence_clickhouse", "lift"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cause", "from_check", "error"),
    [
        ("configured", 1, cell_move.Refused),
        ("configured", 2, cell_move.Lifted),
        ("unread", 2, cell_move.Lifted),
        ("lost", 1, cell_move.Lifted),
        ("lost", 2, cell_move.Lifted),
        ("issuer", 1, cell_move.Refused),
    ],
)
async def test_what_keeps_the_org_at_c1_refuses_the_drain_or_lifts_at_the_seal(
    monkeypatch: pytest.MonkeyPatch, cause: str, from_check: int, error: type[Exception]
) -> None:
    """C1's configuration naming the org, or an end-user issuer C1 trusts for it that this
    cell does not, refuses before the drain. An update pending at C1 found only after the
    drain, or the router refusing that read of C1's row, lifts the run before the seal. A
    read of C1's row whose reply is lost exits as a lift, before the drain (with nothing to
    lift) as before the seal. The issuers, read from this command's `--source-env` and
    settings, are checked once."""
    done: list[str] = []
    run = _run()
    configured = from_check if cause == "configured" else 0
    refused = from_check if cause == "unread" else 0
    lost = from_check if cause == "lost" else 0
    router = _Router(configured=configured, refused=refused, lost=lost)
    run.directory = router  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done)
    checks: list[str] = []

    def issuer_refusal(_source: Any, org: str) -> str:
        checks.append(org)
        if cause == "issuer":
            return f"end-user issuer 'https://idp.example.test' signs for org {org!r}"
        return ""

    monkeypatch.setattr(cell_move, "issuer_refusal", issuer_refusal)
    said = {
        "configured": "run `loom cell update --cell eu-1 --config`",
        "unread": "cell control: router refused the read",
        "lost": r"the router did not answer the read of C1's row \(router reply unknown \(",
        "issuer": "end-user issuer",
    }[cause]
    if from_check == 2:
        said = f"before the seal: {said}"
    elif cause == "lost":
        said = f"before the drain: {said}"
    with pytest.raises(error, match=said) as raised:
        await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]
    # Cell control's "stop and rerun" is not the move's next step.
    assert "stop and rerun" not in str(raised.value)
    assert ("drain" in done) is ("lift" in done) is (from_check == 2)
    assert "seal" not in done
    assert checks == ["x"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lifts", [True, False])
async def test_an_interrupted_run_before_the_flip_lifts(
    monkeypatch: pytest.MonkeyPatch, lifts: bool
) -> None:
    # Ctrl-C, and SIGTERM through the command's handler, reach `apply` as a cancellation,
    # which stays one when its lift fails.
    done: list[str] = []
    run = _run()
    run.directory = router = _Router()  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done)

    async def _interrupted(*args: Any) -> float:
        done.append("drain")
        raise asyncio.CancelledError

    async def _unlifted(*args: Any) -> None:
        done.append("lift")
        raise OSError("C1's Postgres is unreachable")

    monkeypatch.setattr(apply, "drain", _interrupted)
    if not lifts:
        monkeypatch.setattr(apply, "lift", _unlifted)
    with pytest.raises(asyncio.CancelledError):
        await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]
    assert done[-2:] == ["drain", "lift"]


@pytest.mark.asyncio
async def test_a_rerun_lifts_what_an_earlier_run_left_before_any_check_that_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A run stopped before 9a left C1 sealed, and maybe a staging table at C2; the re-run's
    # version check refuses, as during a ClickHouse upgrade of one cell, and C1 serves the
    # org again all the same. The staging tables go after the lift, so a failed drop at C2
    # leaves C1 serving the org too.
    done: list[str] = []
    run = _run()
    run.directory = router = _Router()  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done)
    monkeypatch.setattr(apply, "_row", _step(done, "row", {"state": "sealed"}))

    async def _refused(*args: Any) -> apply.Run:
        done.append("prepare")
        raise cell_move.Refused("the cells run ClickHouse 26.8 and 26.12")

    monkeypatch.setattr(apply, "_prepare", _refused)
    with pytest.raises(cell_move.Refused, match="26.12"):
        await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]
    assert done[-5:] == ["side", "row", "lift", "drop_staging", "prepare"]


UNIT = (_table("loom.agent_events"), "202612")


def _last_pass(monkeypatch: pytest.MonkeyPatch, changes: int, copies: list[str]) -> apply.Run:
    """A last pass whose one unit C1 changes during its first `changes` reads, as a search
    that passed C1's gate before the seal writes its trace row; each copy logged in
    `copies`."""
    answers = iter([[UNIT]] * changes + [[]])

    async def _copy(run: apply.Run, units: list[Any]) -> list[Any]:
        assert units == [UNIT]
        copies.append("copy_ch")
        return next(answers)

    for name in ("dirty_pass", "ch_differs"):
        monkeypatch.setattr(apply, name, _step([], name, [UNIT]))
    monkeypatch.setattr(apply, "copy_ch", _copy)
    monkeypatch.setattr(apply.fence, "mutations", _step([], "mutations", []))
    monkeypatch.setattr(apply.fence, "sync", _step([], "sync"))
    run = _run()
    run.pause.start()
    run.c1 = apply.fence.Side(None)
    run.cells = _cells_of(source_ch=type("CH", (), {"execute": _step([], "flush")})())
    monkeypatch.setattr(run, "c1_databases", lambda: ["loom"])
    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [1, apply.CHECK_TRIES])
async def test_a_unit_c1_changes_in_the_last_pass_is_copied_again(
    monkeypatch: pytest.MonkeyPatch, changes: int
) -> None:
    copies: list[str] = []
    await apply.last_pass(_last_pass(monkeypatch, changes, copies))
    assert len(copies) == changes + 1


@pytest.mark.asyncio
async def test_a_unit_c1_keeps_changing_in_the_last_pass_lifts_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copies: list[str] = []
    run = _last_pass(monkeypatch, apply.CHECK_TRIES + 1, copies)
    with pytest.raises(cell_move.Lifted, match="loom.agent_events/202612"):
        await apply.last_pass(run)
    assert len(copies) == apply.CHECK_TRIES + 1


@pytest.mark.asyncio
async def test_the_last_pass_flushes_c1_with_no_status_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the flush takes the server's default 'throw': the error of a replica that
    does not finish comes after the others' rows, mid-body, and the client sends the flush
    again, waiting twice the server's DDL bound."""
    sent: list[tuple[str, Any]] = []

    class _C1:
        async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
            sent.append((sql, settings))

    run = _last_pass(monkeypatch, 0, [])
    run.c1 = apply.fence.Side(None, "c", 2)
    run.cells = _cells_of(source_ch=_C1())
    await apply.last_pass(run)
    flush = "SYSTEM FLUSH ASYNC INSERT QUEUE ON CLUSTER c"
    assert sent == [(flush, {"distributed_ddl_output_mode": "none"})]


class _Flipped(_Router):
    """The router of a move a run has flipped: each call logged and answered."""

    def __init__(self, done: list[str]) -> None:
        self.done = done

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.done.append(path.rsplit("/", 1)[-1])
        return {"org_row": {"state": "active"}, "peer_host": "x.eu-2.test", "state": "flipped"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "steps"), [("flipping", ["flipping", "flip"]), ("flipped", ["org", "moved"])]
)
async def test_a_rerun_past_the_routers_flip_runs_none_of_the_copys_checks(
    monkeypatch: pytest.MonkeyPatch, state: str, steps: list[str]
) -> None:
    # A cell's ClickHouse upgraded after 9a, or a process of an earlier build, holds no flip.
    done: list[str] = []
    run = _run()
    router = _Flipped(done)
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done)
    taken = {"move_id": MOVE.move_id, "state": state}
    monkeypatch.setattr(cell_move, "claim", _step(done, "claim", taken))
    monkeypatch.setattr(apply, "flip", _step(done, "flip", {"state": "flipped"}))
    monkeypatch.setattr(apply, "moved", _step(done, "moved"))

    answer = await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]
    assert answer["state"] == "flipped"
    # No run past 9a leaves a staging table, so none is dropped.
    assert done == ["check_stores", "claim", "put_fences", "own_rows", *steps]


@pytest.mark.asyncio
async def test_a_refusal_after_the_routers_flip_exits_as_unfinished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A router replica of an earlier build answers the flip's last call 404.
    class _Earlier:
        async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
            raise cell_move.Refused("the router refused (404): the router answers no such path")

    run = _run()
    run.directory = _Earlier()  # type: ignore[assignment]
    for name in ("require_sealed", "write_registry", "raise_task_seq", "move_in", "moved"):
        monkeypatch.setattr(apply, name, _step([], name))
    monkeypatch.setattr(apply, "switch", _step([], "switch", True))
    with pytest.raises(cell_move.Unfinished, match="no such path"):
        await apply.past_the_flip(apply.flip(run, {"org_row": {}, "peer_host": "h"}))


class _Named:
    """Every store of both cells: each ClickHouse statement logged, nothing open or owed."""

    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def fetchval(self, sql: str, *args: Any) -> int:
        return 0

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        return {"open": 0, "abandoned": 0}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.log.append(sql)
        return [] if "erasure_requests" in sql else [{"n": 1, "s": None}]


@pytest.mark.asyncio
async def test_a_database_name_that_is_no_plain_identifier_is_quoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[str] = []
    store = _Named(log)
    monkeypatch.setattr(apply.fence, "mutations", _step([], "mutations", []))
    run = _run()
    run.cells = _cells_of(
        source_pg=store,
        target_pg=store,
        source_ch=store,
        target_ch=store,
        databases=lambda self: cell_move_copy.Databases(
            {"loom": "loom-eu-1"}, {"loom": "loom-eu-2"}
        ),
    )
    await apply.open_work(run)
    await apply.raise_task_seq(run.cells, run.org)
    await apply.move_in(run.cells, run.ident)
    named = ["`loom-eu-1`.erasure_requests", "`loom-eu-2`.task_events", "`loom-eu-2`.audit_log"]
    assert [n in sql for n, sql in zip(named, log, strict=True)] == [True, True, True]


class _Constraints:
    """A source's ClickHouse showing one constraint of the move until a drop, or after it
    too when it `stays`."""

    def __init__(self, stays: bool) -> None:
        self.shown, self.stays = True, stays
        self.log: list[str] = []

    async def query_all(self, sql: str, params: Any, settings: Any = None) -> list[Any]:
        self.log.append("read")
        constraint = apply.fence.name("a" * 32, "b" * 32)
        query = f"CREATE TABLE loom.t (...) CONSTRAINT {constraint} CHECK org != 'x'"
        return [{"database": "loom", "name": "t", "create_table_query": query}] * self.shown

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self.log.append("drop")
        self.shown = self.stays


@pytest.mark.asyncio
async def test_a_drop_past_its_deadline_reads_again_before_it_fails() -> None:
    # A drop sent once the time it was given has passed still counts when it worked.
    worked = _Constraints(stays=False)
    await apply.fence.drop(apply.fence.Side(worked), ["loom"], "a" * 32, 0.0)
    assert worked.log == ["read", "drop", "read"]
    stays = _Constraints(stays=True)
    with pytest.raises(apply.fence.FenceFailed, match="still on loom.t"):
        await apply.fence.drop(apply.fence.Side(stays), ["loom"], "a" * 32, 0.0)
    assert stays.log == ["read", "drop", "read"]


class _Flipping:
    """The router for the flip's call: the POST fails with `error`, and nothing else is
    called."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        assert (method, path) == ("POST", f"/{MOVE.move_id}/flipping")
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "lifted"),
    [
        (cell_move.Refused("org 'x' is suspended"), True),
        (httpx.ReadTimeout("timed out"), False),
        (RuntimeError("the router answered 502"), False),
    ],
)
async def test_a_failed_flip_call_lifts_only_when_the_router_refused_it(
    monkeypatch: pytest.MonkeyPatch, error: Exception, lifted: bool
) -> None:
    # A call that failed otherwise may still commit: a re-run's takeover, which changes the
    # move's owner under its row lock, is the first step ordered after it.
    done: list[str] = []
    monkeypatch.setattr(apply, "lift", _step(done, "lift"))
    run = _run()
    run.directory = _Flipping(error)  # type: ignore[assignment]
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
    await apply.write_registry(run.cells, run.ident, {})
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
    assert await apply._switch_waits(_Readers([windowed]), math.inf) == ""
    said = await apply._switch_waits(
        _Readers([windowed, _reader(None, age_s=3 * 3600.0)]), math.inf
    )
    assert "p1" in said and "keeps-a-window" not in said


@pytest.mark.asyncio
async def test_a_c2_reader_that_stopped_reading_lifts_when_the_switch_would_pass_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each row is judged by the quiet bound its writer recorded, not the mover's settings.
    monkeypatch.setattr(apply.org_registry, "quiet_s", lambda: 30.0)
    keeps_up = {**_reader(670.0, age_s=12.0, quiet_s=15.0), "participant": "keeps-up"}
    stopped = {**_reader(670.0, age_s=20.0, quiet_s=10.0), "participant": "stopped"}
    # Before the drain nothing bounds the wait; within the window a stopped reader whose
    # window outlasts what the pause has left would hold 9c past it.
    assert await apply._switch_waits(_Readers([keeps_up, stopped]), math.inf) == ""
    assert await apply._switch_waits(_Readers([keeps_up, stopped]), 700.0) == ""
    said = await apply._switch_waits(_Readers([keeps_up, stopped]), 500.0)
    assert "stopped" in said and "keeps-up" not in said


def test_apply_parses_its_limits() -> None:
    parser = argparse.ArgumentParser()
    cell_move.add_move_parser(parser.add_subparsers(dest="cmd"))
    base = ["move", "apply", "--org", "x", "--to", "eu-2", "--source-env", "s.env"]
    args = parser.parse_args(base)
    assert (args.func, args.max_window, args.drain_timeout, args.wait, args.threads) == (
        cell_move.cmd_apply,
        600.0,
        1800.0,
        60.0,
        4,
    )
    args = parser.parse_args(
        [*base, "--max-window", "5m", "--wait", "90s", "--drain-timeout", "1h"]
    )
    assert (args.max_window, args.wait, args.drain_timeout) == (300.0, 90.0, 3600.0)
    for bad in ("soon", "0", "-5m", "nan", "inf", "-inf"):
        with pytest.raises(SystemExit):
            parser.parse_args([*base, "--max-window", bad])
    assert cell_move.cmd_apply(parser.parse_args([*base, "--threads", "0"])) == 2


def _wire(monkeypatch: pytest.MonkeyPatch) -> None:
    """`cell_move._run` with no stores and no router: a step's failure is what exits."""

    async def _cells(source: Any, ch: Any) -> Any:
        return None

    async def _close(cells: Any) -> None:
        return None

    def _connected(run: Any, **kwargs: Any) -> int:
        return asyncio.run(run(None))

    monkeypatch.setattr(cell_move, "_args_problem", lambda *_: "")
    router = httpx.URL("https://router.test")
    monkeypatch.setattr(cell_move.cell_cli, "operator_router", lambda args: router)
    monkeypatch.setattr(cell_move, "read_source", lambda path: None)
    monkeypatch.setattr(cell_move, "_open_cells", _cells)
    monkeypatch.setattr(cell_move, "_close_cells", _close)
    monkeypatch.setattr(cell_move, "run_connected", _connected)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (cell_move.Refused("no"), 2),
        (cell_move.Lifted("lifted"), 3),
        (cell_move.Blocked("parked"), 5),
        (cell_move_copy.CopyFailed("unit"), 5),
        (cell_move.Unfinished("after the router's flip: refused"), 4),
        (cell_move.LiftFailed("lifting failed after the run stopped: parked"), 4),
        (RuntimeError("lost"), 4),
        # SIGTERM, which `apply` lifts on before it stops.
        (Terminated("terminated by SIGTERM"), 4),
    ],
)
def test_a_move_command_exits_by_what_stopped_it(
    error: Exception, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch)

    async def _step(cells: Any, directory: Any) -> dict[str, Any]:
        raise error

    args = argparse.Namespace(move_cmd="apply", source_env="s.env", org="x", to="eu-2")
    assert cell_move._run(args, _step) == code


def test_a_lift_prints_the_next_step_its_cause_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _wire(monkeypatch)

    async def _step(cells: Any, directory: Any) -> dict[str, Any]:
        raise cell_move.Lifted("the prediction is past --max-window", "run `precopy` again")

    args = argparse.Namespace(move_cmd="apply", source_env="s.env", org="x", to="eu-2")
    assert cell_move._run(args, _step) == 3
    said = "lifted: the prediction is past --max-window; run `precopy` again\n"
    assert capsys.readouterr().err == f"loom cell move apply: {said}"


# Long enough that a line cut at 200 characters would lose its end.
_PARKED = "C1 holds parked deliveries of the org: " + "; ".join(f"hook {n}" for n in range(40))


@pytest.mark.parametrize("lifts", [True, False])
@pytest.mark.parametrize(
    ("lost", "answers", "code", "word", "cause", "drained"),
    [
        (2, {}, 3, "lifted", "before the seal: the router did not answer the read", True),
        (0, {}, 3, "lifted", "the flip was refused: org 'x' is suspended", True),
        (0, {"blockers": [_PARKED]}, 5, "stopped", _PARKED, True),
        (0, {"switch_waits": "an earlier build"}, 2, "refused", "an earlier build", False),
        (1, {}, 3, "lifted", "before the drain: the router did not answer the read", False),
    ],
)
def test_a_run_exits_by_its_stop_only_when_its_lift_held(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lost: int,
    answers: dict[str, Any],
    code: int,
    word: str,
    cause: str,
    drained: bool,
    lifts: bool,
) -> None:
    """A stop from the drain to the flip lifts and exits by its cause: C1 serves the org
    again. A lift that fails leaves C1's row under the move, so the same stop exits 4, its
    cause named in full, and the re-run lifts first. A stop before the drain lifts nothing,
    so it exits by its cause either way."""
    _wire(monkeypatch)
    done: list[str] = []
    run = _run()
    run.directory = router = _Router(lost=lost)  # type: ignore[assignment]
    run.cells = _cells_of(source_pg=_Source([]), target_pg=None)
    _steps_to_the_flip(monkeypatch, run, done, **answers)

    async def _unlifted(*args: Any) -> None:
        done.append("lift")
        raise OSError("C1's Postgres is unreachable")

    if not lifts:
        monkeypatch.setattr(apply, "lift", _unlifted)

    async def _apply(cells: Any, directory: Any) -> dict[str, Any]:
        return await apply.apply(run.cells, router, "x", run.limits, threads=1)  # type: ignore[arg-type]

    args = argparse.Namespace(move_cmd="apply", source_env="s.env", org="x", to="eu-2")
    assert cell_move._run(args, _apply) == (code if lifts or not drained else 4)
    assert ("drain" in done) is ("lift" in done) is drained
    err = capsys.readouterr().err
    assert "stop and rerun" not in err
    if lifts or not drained:
        assert err.startswith(f"loom cell move apply: {word}: {cause}")
        assert "lifting failed" not in err
    else:
        assert "lifting failed too (C1's Postgres is unreachable)" in err
        assert f"stopped: lifting failed after the run stopped: {cause}" in err
        # A lift's own next step, "run it again", comes after the re-run's lift.
        assert "run it again" not in err
        assert err.endswith("; run the same command again\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (cell_move.Lifted("before the seal: X", "run `precopy` again"), "before the seal: X"),
        (cell_move.Refused("C1's row changed under the run"), "C1's row changed under the run"),
        (cell_move_copy.CopyFailed("unit loom.memories"), "unit loom.memories"),
        (RuntimeError("the router answered 502"), "RuntimeError: the router answered 502"),
    ],
)
async def test_a_failed_lift_names_a_stops_type_only_when_the_move_does_not_own_it(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, said: str
) -> None:
    async def _unlifted(*args: Any) -> None:
        raise OSError("C1's Postgres is unreachable")

    monkeypatch.setattr(apply, "lift", _unlifted)
    with pytest.raises(cell_move.LiftFailed) as raised:
        await apply._lift_after_failure(_run(), failure)
    assert str(raised.value) == f"lifting failed after the run stopped: {said}"
