"""The end of an org's move: the router's removal and restore records, `remove`'s order and
guard, the audit anchor, `recover`'s judgement of a restored target, and what `loom cell
restore` settles of moves. The two-cell removal run is in
tests/integration/test_cell_move_apply_cells.py."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import cell_move as move
from server.cli import cell_move_copy as copy
from server.cli import cell_move_inventory as inventory
from server.cli import cell_move_recover as recover
from server.cli import cell_move_remove as remove
from server.cli import cell_restore_moves as restore_moves
from server.cli.cell_restore_pg import NotRestored
from server.erasure.store import census
from server.router import moves

T = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
THE = copy.Move("m" * 32, "o" * 32, "acme")


# --- The router ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pg_start", "ch_start", "ch_copied", "said"),
    [
        (T + HOUR, T + HOUR, None, ""),
        (T + HOUR - timedelta(seconds=1), T + 2 * HOUR, None, "the Postgres backup started"),
        (T + 2 * HOUR, T + 30 * timedelta(minutes=1), None, "the ClickHouse backup started"),
        (T + 4 * HOUR, T + 2 * HOUR, None, "after now"),
        # A copy again of ClickHouse moves its W: a backup must start an hour past it.
        (T + HOUR, T + 2 * HOUR, T + 90 * timedelta(minutes=1), "the ClickHouse backup started"),
        (T + HOUR, T + 2 * HOUR, T + HOUR, ""),
    ],
)
def test_removal_rests_only_on_backups_started_an_hour_after_each_stores_w(
    pg_start, ch_start, ch_copied, said
):
    backups = moves.Backups(pg_start, "base-1", ch_start)
    watermarks = {"Postgres": T, "ClickHouse": moves.watermark(T, ch_copied)}
    reason = moves.backups_refusal(backups, watermarks, T + 3 * HOUR)
    assert (said in reason) if said else reason == ""


def _move(**fields: Any) -> moves.Move:
    base = dict(
        move_id="m" * 32,
        org="acme",
        from_cell="c1",
        to_cell="c2",
        state="flipped",
        owner="a" * 32,
        owners={"a" * 32: {"kind": "run"}},
    )
    return moves.Move(**{**base, **fields})


def test_a_restore_stops_the_move_until_a_recover_settles_its_record():
    restore = {"r" * 32: {"kind": moves.RESTORE}}
    recover_owner = {**restore, "c" * 32: {"kind": moves.RECOVER}}
    record = ({"cell": "c2", "owner": "r" * 32},)
    assert not _move().stopped()
    assert _move(owner="r" * 32, owners=restore).stopped()
    assert _move(owner="c" * 32, owners=restore, unwaited=("r" * 32,)).stopped()
    # A recover that took the move over and was waited for still holds it stopped, so a
    # rerun of a recover that stopped partway takes it again; its end settles the record.
    assert _move(owner="c" * 32, owners=recover_owner, restores=record).stopped()
    assert not _move(owner="c" * 32, owners=recover_owner, restores=record, settled=1).stopped()


# --- `remove` -----------------------------------------------------------------------------


async def test_removal_reads_the_target_before_every_batch_and_statement(monkeypatch):
    events: list[str] = []
    pg_tables = inventory.removed(inventory.POSTGRES)
    ch_tables = inventory.removed(inventory.CLICKHOUSE)

    async def guard() -> None:
        events.append("guard")

    async def clear_pg(conn, the, name, *, batch, before):
        assert before is guard
        await before()
        events.append(f"pg {name}")
        return 1

    async def clear_ch(client, table, org):
        events.append(f"ch {table.name}")

    async def exists(*_args):
        return True

    async def ch_table(store, name):
        return SimpleNamespace(name=name, target=name)

    async def count(*_args, every):
        return 1

    async def records(store, the):
        events.append("records")

    monkeypatch.setattr(copy, "clear_pg", clear_pg)
    monkeypatch.setattr(copy, "clear_ch", clear_ch)
    monkeypatch.setattr(remove, "_pg_exists", exists)
    monkeypatch.setattr(remove, "_pg_holds", exists)
    monkeypatch.setattr(remove, "_ch_table", ch_table)
    monkeypatch.setattr(remove, "_ch_count", count)
    monkeypatch.setattr(remove, "_move_records", records)
    deleted = await remove.empty(remove.Store(None, None, {}), THE, guard)
    assert deleted["postgres_rows"]["loom.namespaces"] == 1
    assert deleted["clickhouse_tables"] == ch_tables
    deletes = [e for e in events if e != "guard"]
    # Every delete follows its own read of the target.
    assert all(events[events.index(d) - 1] == "guard" for d in deletes if d != "records")
    # The namespaces go after every ClickHouse statement, and the move's records last.
    last_ch = max(i for i, d in enumerate(deletes) if d.startswith("ch "))
    assert deletes.index("pg namespaces") > last_ch
    assert deletes.index("pg code_repos") > last_ch
    assert deletes[-1] == "records"
    assert len(deletes) == len(pg_tables) + len(ch_tables) + 1


@pytest.mark.parametrize(
    "row",
    [
        None,
        {"state": "sealed", "move_id": "m" * 32, "owner": "r" * 32},
        {"state": "held", "move_id": "m" * 32, "owner": "x" * 32},
        {"state": "held", "move_id": None, "owner": None},
    ],
)
async def test_a_target_row_not_held_under_the_removal_stops_it(row):
    class Target:
        async def fetchrow(self, *_args):
            return row

    cells = SimpleNamespace(target_pg=Target())
    with pytest.raises(move.Blocked, match="recover --org acme"):
        await remove.target_guard(cells, THE)()


async def test_the_guard_passes_the_held_row_of_the_removal():
    class Target:
        async def fetchrow(self, *_args):
            return {"state": "held", "move_id": THE.move_id, "owner": THE.owner}

    await remove.target_guard(SimpleNamespace(target_pg=Target()), THE)()


def test_the_anchor_digest_covers_each_day_in_order():
    days = [
        {"day": "2026-01-03", "rows": 4, "digest": "11"},
        {"day": "2026-01-04", "rows": 2, "digest": "22"},
    ]
    digest = remove.anchor_digest(days)
    assert digest == remove.anchor_digest([dict(d) for d in days])
    assert digest != remove.anchor_digest(list(reversed(days)))
    assert digest != remove.anchor_digest([days[0], {**days[1], "rows": 3}])


def test_removal_deletes_from_every_table_the_residue_census_counts():
    removed = {
        *(f"loom.{n}" for n in inventory.removed(inventory.POSTGRES)),
        *inventory.removed(inventory.CLICKHOUSE),
    }
    # Removal's proof reads these for X and deletes nothing there: X's rows in them stop
    # the move at `plan`.
    refused = {
        *(f"loom.{n}" for n in inventory.refused(inventory.POSTGRES)),
        *inventory.refused(inventory.CLICKHOUSE),
    }
    counted = {t.removeprefix("pg:") for t in census.census_tables("org")}
    counted = {t if "." in t else f"loom.{t}" for t in counted if ":" not in t}
    # The ledger goes last, by its own step; the ClickHouse erasure ledgers stay to their
    # TTL.
    kept = {"loom.erasure_ledger"} | set(inventory.KEPT_AT_SOURCE)
    assert counted - removed - refused - kept == set()


def test_removal_empties_every_refresh_target():
    # An appending refresh folds only newer source rows, so it never removes X's.
    targets = [n for n, t in inventory.CLICKHOUSE.items() if t.rule == inventory.REFRESH]
    assert targets
    assert set(targets) <= set(inventory.removed(inventory.CLICKHOUSE))


# --- `recover` ----------------------------------------------------------------------------


def _found(
    restores: list[dict[str, Any]], *, settled: int = 0, ch_copied: datetime | None = None
) -> dict[str, Any]:
    return {
        "move_id": "m" * 32,
        "to_cell": "c2",
        "flipped_at": T.isoformat(),
        "state_at": T.isoformat(),
        "restores": restores,
        "settled": settled,
        "postgres_copied_at": "",
        "clickhouse_copied_at": ch_copied.isoformat() if ch_copied else "",
        "backups": None,
    }


def _restore(
    cell: str,
    state: str | None,
    point: datetime | None,
    *,
    owner: str = "r" * 32,
    sealed_by: str | None = None,
) -> dict[str, Any]:
    row = None if state is None else {"state": state, "move_id": "m" * 32, "owner": sealed_by}
    return {
        "cell": cell,
        "owner": owner,
        "row": row,
        "postgres_point": None,
        "clickhouse_point": point.isoformat() if point else None,
    }


A, B = "a" * 32, "b" * 32


@pytest.mark.parametrize(
    ("restores", "settled", "lacks"),
    [
        ([], 0, set()),
        ([_restore("c1", "draining", None)], 0, set()),
        ([_restore("c2", "held", T + 2 * HOUR)], 0, set()),
        ([_restore("c2", "incoming", T + 2 * HOUR)], 0, {"postgres"}),
        ([_restore("c2", None, T + 2 * HOUR)], 0, {"postgres"}),
        ([_restore("c2", "held", T + HOUR / 2)], 0, {"clickhouse"}),
        # No ClickHouse point: the restore left ClickHouse as it was, with the writes the
        # target took since the flip.
        ([_restore("c2", "held", None)], 0, set()),
        ([_restore("c2", "incoming", None)], 0, {"postgres"}),
        ([_restore("c2", "incoming", T), _restore("c2", "held", T + 2 * HOUR)], 0, set()),
        # A recover settled the first restore; the second restored C1 alone.
        ([_restore("c2", "incoming", T - HOUR), _restore("c1", "sealed", None)], 1, set()),
        # A rerun finds the row the first run sealed, and reads through to what it found.
        (
            [
                _restore("c2", "incoming", None, owner=A),
                _restore("c2", "sealed", None, owner=B, sealed_by=A),
            ],
            0,
            {"postgres"},
        ),
        (
            [
                _restore("c2", "held", None, owner=A),
                _restore("c2", "sealed", None, owner=B, sealed_by=A),
            ],
            0,
            set(),
        ),
        # A ClickHouse restore no recover settled still counts when a later restore of
        # Postgres alone names no ClickHouse point.
        (
            [
                _restore("c2", "held", T - HOUR, owner=A),
                _restore("c2", "sealed", None, owner=B, sealed_by=A),
            ],
            0,
            {"clickhouse"},
        ),
    ],
)
def test_recover_judges_each_target_store_by_the_restores_not_settled(restores, settled, lacks):
    assert set(recover.lacking(_found(restores, settled=settled))) == lacks


def test_a_clickhouse_point_after_a_copy_again_is_judged_against_its_w():
    copied = T + 3 * HOUR
    settled = [_restore("c2", "held", T - HOUR, owner=A)]

    def judged(point: datetime) -> set[str]:
        restores = [*settled, _restore("c2", "held", point, owner=B)]
        return set(recover.lacking(_found(restores, settled=1, ch_copied=copied)))

    assert judged(T + 5 * HOUR) == set()
    assert judged(T + HOUR / 2) == {"clickhouse"}
    # Between an hour past the flip and an hour past the copy again the store may have
    # lacked the copy and taken writes: neither verdict is safe.
    with pytest.raises(move.Blocked, match="lies between an hour past the flip"):
        judged(T + 2 * HOUR)


def test_recover_refuses_a_restore_that_recorded_nothing():
    found = {
        **_found([]),
        "owner": B,
        "owners": {B: {"kind": moves.RESTORE}},
    }
    with pytest.raises(move.Refused, match="run `loom cell restore` again"):
        recover.check_recorded(found)
    recover.check_recorded({**found, "restores": [_restore("c2", "held", None, owner=B)]})


def test_once_removal_started_recover_names_the_backup_each_lacking_store_needs():
    found = {**_found([]), "backups": {"postgres_backup": "base-1", "clickhouse_start": "x"}}
    said = recover.restore_again(found, {"clickhouse": "its ClickHouse point is early"})
    assert f"ClickHouse from a backup that started at or after {(T + HOUR).isoformat()}" in said
    assert "Postgres base-1" in said and "Postgres from" not in said


@pytest.mark.parametrize(
    ("lacks", "pg", "ch"),
    [
        ({"clickhouse"}, False, True),
        ({"postgres"}, True, False),
        ({"postgres", "clickhouse"}, True, True),
    ],
)
async def test_a_copy_again_clears_and_copies_only_the_stores_judged_lacking(
    monkeypatch, lacks, pg, ch
):
    from server.cli import cell_move_apply as apply

    seen: dict[str, Any] = {}
    run = SimpleNamespace(
        pg_tables=["pg"], pg_window=["pgw"], ch_tables=["ch"], ch_window=["chw"], fmt="binary"
    )

    async def write(conn, sql, *args):
        return "UPDATE 1"

    async def prepare(*_args):
        return run

    async def clear(cells, the, ch_tables, *, postgres, clickhouse):
        seen["clear"] = (postgres, clickhouse, ch_tables)

    async def copy_all(cells, the, pg_tables, ch_tables, fmt):
        seen["copy"] = (pg_tables, ch_tables)
        return 1

    async def nothing(*_args):
        return None

    monkeypatch.setattr(move, "write_tenancy", write)
    monkeypatch.setattr(apply, "prepare", prepare)
    monkeypatch.setattr(move, "clear", clear)
    monkeypatch.setattr(move, "copy_all", copy_all)
    monkeypatch.setattr(apply, "write_registry", nothing)
    monkeypatch.setattr(apply, "raise_task_seq", nothing)
    directory = FakeDirectory({f"/{THE.move_id}/org": {"org_row": {}}})
    stores = dict.fromkeys(lacks, "why")
    assert await recover._copy_again(SimpleNamespace(target_pg=None), directory, THE, stores) == 1
    pg_tables, ch_tables = seen["copy"]
    assert seen["clear"] == (pg, ch, ch_tables)
    assert pg_tables == (["pg", "pgw"] if pg else [])
    assert ch_tables == (["ch", "chw"] if ch else [])


async def test_a_removal_rerun_after_the_end_clears_the_target_row(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "c2")
    ended: list[tuple[str, str]] = []

    async def end(cells, the):
        ended.append((the.move_id, the.owner))

    class Done:
        async def unfinished(self, org):
            return None

        async def latest(self, org):
            return {"move_id": THE.move_id, "owner": THE.owner, "state": "done", "to_cell": "c2"}

    monkeypatch.setattr(remove, "_end_at_target", end)
    got = await remove.remove(SimpleNamespace(), Done(), "acme")
    assert got["state"] == "done" and ended == [(THE.move_id, THE.owner)]


# --- `loom cell restore` ------------------------------------------------------------------


class FakeDirectory:
    def __init__(self, answers: dict[str, Any]):
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, body))
        return self.answers[path]


class FakeConn:
    def __init__(self, row: Any = None, moving: list[dict[str, Any]] | None = None):
        self.row = row
        self.moving = moving or []

    async def fetchrow(self, *_args):
        return self.row

    async def fetch(self, *_args):
        return self.moving


async def test_a_restore_no_move_names_seals_nothing(monkeypatch):
    directory = FakeDirectory({"/recovery": {"move": None}})
    assert await restore_moves.stop(FakeConn(), directory, "c2", {}) is None


async def test_a_restore_of_a_cell_a_move_names_records_then_seals_the_row(monkeypatch):
    found = {
        "org": "acme",
        "move_id": "m" * 32,
        "state": "flipped",
        "from_cell": "c1",
        "to_cell": "c2",
        "owners": {"a" * 32: {"kind": "run"}},
    }
    directory = FakeDirectory({"/recovery": {"move": found}, f"/{'m' * 32}/restored": {}})
    writes: list[tuple[Any, ...]] = []

    async def write(conn, sql, *args):
        writes.append(args)
        return "INSERT 0 1"

    monkeypatch.setattr(move, "write_tenancy", write)
    conn = FakeConn({"state": "incoming", "move_id": "m" * 32, "owner": "a" * 32})
    points = {"postgres_point": None, "clickhouse_point": T.isoformat()}
    stopped = await restore_moves.stop(conn, directory, "c2", points)
    assert stopped == {"org": "acme", "move_id": "m" * 32, "state": "flipped"}
    org, move_id, owner, peer = writes[0]
    assert (org, move_id, peer) == ("acme", "m" * 32, "c1")
    path, body = directory.calls[-1]
    assert path.endswith("/restored")
    assert body["row"] == {"state": "incoming", "move_id": "m" * 32, "owner": "a" * 32}
    assert body["owner"] == owner and body["clickhouse_point"] == T.isoformat()

    # A record that fails leaves the row unsealed, so the move waits for a rerun.
    async def failing(method, path, body=None):
        if path.endswith("/restored"):
            raise RuntimeError("router unavailable")
        return {"move": found}

    writes.clear()
    with pytest.raises(RuntimeError):
        await restore_moves.stop(conn, SimpleNamespace(call=failing), "c2", points)
    assert writes == []

    # A rerun after the seal records the sealed row, which recover reads through.
    conn.row = {"state": "sealed", "move_id": "m" * 32, "owner": owner}
    directory.calls.clear()
    await restore_moves.stop(conn, directory, "c2", points)
    path, body = directory.calls[-1]
    assert path.endswith("/restored") and body["row"]["owner"] == owner


async def test_a_restore_of_a_cell_a_move_names_needs_a_point():
    found = {"org": "acme", "move_id": "m" * 32, "from_cell": "c1", "to_cell": "c2"}
    directory = FakeDirectory({"/recovery": {"move": found}})
    points = {"postgres_point": None, "clickhouse_point": None}
    with pytest.raises(NotRestored, match="give the point of each store"):
        await restore_moves.stop(FakeConn(), directory, "c2", points)
    assert [p for p, _ in directory.calls] == ["/recovery"]


async def test_a_restore_refuses_a_point_before_an_hour_past_a_recent_arrival():
    late = {"org": "acme", "move_id": "m" * 32, "flipped_at": "", "safe_from": "later"}
    directory = FakeDirectory({"/arrivals": {"arrivals": [late]}})
    points = {"postgres_point": T.isoformat(), "clickhouse_point": (T + HOUR).isoformat()}
    with pytest.raises(NotRestored, match="--accept-loss"):
        await restore_moves.check_arrivals(directory, "c2", points, set())
    assert directory.calls[-1][1] == {"cell": "c2", "before": T.isoformat()}
    assert await restore_moves.check_arrivals(directory, "c2", points, {"acme"}) == ["acme"]
    directory.answers["/arrivals"] = {"arrivals": []}
    no_points = {"postgres_point": None, "clickhouse_point": None}
    assert await restore_moves.check_arrivals(directory, "c2", no_points, set()) == []
    assert directory.calls[-1][1] == {"cell": "c2", "before": None}


async def test_rows_follow_their_placement_after_moves_ended(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "c2")
    moving = [{"org": o} for o in ("back", "gone", "left", "stopped")]
    placed = {
        "back": {"cell": "c2", "left": False},
        "gone": {"cell": "c1", "left": True},
        # Removal ran here before the backup; a ClickHouse backup older than the Postgres
        # one may still have brought its rows back.
        "left": {"cell": "c1", "left": True},
        "extra": {"cell": "c3", "left": True},
    }
    directory = FakeDirectory({"/placed": {"orgs": placed}})
    settle = restore_moves.Settle(FakeConn(moving=moving), None, directory, "stopped")
    done: list[tuple[str, str]] = []

    async def held(org):
        done.append(("held", org))

    async def moved(org, cell):
        done.append(("moved", f"{org}->{cell}"))

    monkeypatch.setattr(settle, "_held", held)
    monkeypatch.setattr(settle, "_moved", moved)
    await settle.rows(["extra"])
    assert done == [
        ("held", "back"),
        ("moved", "extra->c3"),
        ("moved", "gone->c1"),
        ("moved", "left->c1"),
    ]
    assert directory.calls[0][1] == {"cell": "c2", "orgs": ["back", "extra", "gone", "left"]}

    directory.answers["/placed"] = {"orgs": {"nowhere": {"cell": None, "left": False}}}
    with pytest.raises(NotRestored, match="permanent placements"):
        await restore_moves.Settle(FakeConn(), None, directory, None).rows(["nowhere"])
    # A row of an org placed elsewhere that no ended move took from here stays refused.
    directory.answers["/placed"] = {"orgs": {"held": {"cell": "c1", "left": False}}}
    with pytest.raises(NotRestored, match="no ended move"):
        await restore_moves.Settle(FakeConn(), None, directory, None).rows(["held"])
