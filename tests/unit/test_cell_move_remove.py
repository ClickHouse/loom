"""The end of an org's move: the router's removal and restore records, `remove`'s order and
guard, the audit anchor, `recover`'s judgement of a restored target, and what `loom cell
restore` settles of moves. The two-cell runs are in
tests/integration/test_cell_move_remove_cells.py."""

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
    ("pg_start", "ch_start", "said"),
    [
        (T + HOUR, T + HOUR, ""),
        (T + HOUR - timedelta(seconds=1), T + 2 * HOUR, "the Postgres backup started"),
        (T + 2 * HOUR, T + 30 * timedelta(minutes=1), "the ClickHouse backup started"),
        (T + 4 * HOUR, T + 2 * HOUR, "after now"),
    ],
)
def test_removal_rests_only_on_backups_started_an_hour_after_the_flip(pg_start, ch_start, said):
    backups = moves.Backups(pg_start, "base-1", ch_start)
    reason = moves.backups_refusal(backups, T, T + 3 * HOUR)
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


def test_a_restore_owner_stops_the_move_until_recover_takes_it():
    restore = {"r" * 32: {"kind": moves.RESTORE}}
    assert not _move().stopped()
    assert _move(owner="r" * 32, owners=restore).stopped()
    # The restore's owner stays listed until recover's takeover is waited for.
    listed = _move(owner="c" * 32, owners={**restore, "c" * 32: {"kind": moves.RECOVER}})
    assert listed.stopped() is False
    assert _move(owner="c" * 32, owners=restore, unwaited=("r" * 32,)).stopped()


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
    await remove.empty(remove.Store(None, None, {}), THE, guard)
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


def test_removal_covers_every_table_the_residue_census_counts():
    covered = {
        *(f"loom.{n}" for n in inventory.removed(inventory.POSTGRES)),
        *(f"loom.{n}" for n in inventory.proved(inventory.POSTGRES)),
        *inventory.removed(inventory.CLICKHOUSE),
        *inventory.proved(inventory.CLICKHOUSE),
    }
    counted = {t.removeprefix("pg:") for t in census.census_tables("org")}
    counted = {t if "." in t else f"loom.{t}" for t in counted if ":" not in t}
    kept = {f"loom.{t}" for t in ("erasure_ledger",)} | set(inventory.KEPT_AT_SOURCE)
    assert counted - covered - kept == set()


# --- `recover` ----------------------------------------------------------------------------


def _found(restores: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "move_id": "m" * 32,
        "to_cell": "c2",
        "flipped_at": T.isoformat(),
        "state_at": T.isoformat(),
        "restores": restores,
        "backups": None,
    }


def _restore(cell: str, state: str | None, point: datetime | None) -> dict[str, Any]:
    row = None if state is None else {"state": state, "move_id": "m" * 32}
    return {
        "cell": cell,
        "row": row,
        "postgres_point": None,
        "clickhouse_point": point.isoformat() if point else None,
    }


@pytest.mark.parametrize(
    ("restores", "lacks"),
    [
        ([], False),
        ([_restore("c1", "draining", None)], False),
        ([_restore("c2", "held", T + 2 * HOUR)], False),
        ([_restore("c2", "incoming", T + 2 * HOUR)], True),
        ([_restore("c2", None, T + 2 * HOUR)], True),
        ([_restore("c2", "held", T + HOUR / 2)], True),
        ([_restore("c2", "held", None)], True),
        ([_restore("c2", "incoming", T), _restore("c2", "held", T + 2 * HOUR)], False),
    ],
)
def test_recover_judges_the_target_by_its_latest_restore(restores, lacks):
    assert bool(recover.target_lacks(_found(restores))) is lacks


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


async def test_a_restore_of_a_cell_a_move_names_seals_the_row_and_records_it(monkeypatch):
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

    monkeypatch.setattr(move, "_write_tenancy", write)
    conn = FakeConn({"state": "incoming", "move_id": "m" * 32, "owner": "a" * 32})
    points = {"postgres_point": None, "clickhouse_point": T.isoformat()}
    stopped = await restore_moves.stop(conn, directory, "c2", points)
    assert stopped == {"org": "acme", "move_id": "m" * 32, "state": "flipped"}
    org, move_id, owner, peer = writes[0]
    assert (org, move_id, peer) == ("acme", "m" * 32, "c1")
    path, body = directory.calls[-1]
    assert path.endswith("/restored")
    assert body["row"] == {"state": "incoming", "move_id": "m" * 32}
    assert body["owner"] == owner and body["clickhouse_point"] == T.isoformat()

    # A rerun finds the row sealed under the first restore's owner: no second record.
    found["owners"][owner] = {"kind": moves.RESTORE}
    conn.row = {"state": "sealed", "move_id": "m" * 32, "owner": owner}
    directory.calls.clear()
    await restore_moves.stop(conn, directory, "c2", points)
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
    moving = [
        {"org": "back", "state": "moved", "move_id": None, "source_residue": False},
        {"org": "gone", "state": "sealed", "move_id": "m" * 32, "source_residue": False},
        {"org": "left", "state": "moved", "move_id": None, "source_residue": False},
        {"org": "stopped", "state": "sealed", "move_id": "s" * 32, "source_residue": False},
    ]
    placed = {"back": "c2", "gone": "c1", "left": "c1", "extra": "c3"}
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
    assert done == [("held", "back"), ("moved", "extra->c3"), ("moved", "gone->c1")]
    assert "stopped" not in directory.calls[0][1]["orgs"]

    directory.answers["/placed"] = {"orgs": {"nowhere": None}}
    with pytest.raises(NotRestored, match="permanent placements"):
        await restore_moves.Settle(FakeConn(), None, directory, None).rows(["nowhere"])
