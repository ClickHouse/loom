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
from server.cli import cell_move_copy, cell_restore
from server.cli import cell_move_inventory as inventory
from server.cli import cell_move_recover as recover
from server.cli import cell_move_remove as remove
from server.cli import cell_restore_moves as restore_moves
from server.cli.cell_restore_pg import NotRestored
from server.core import org_move, pg_code_repos
from server.erasure.store import census
from server.router import moves
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH

# The content leg, which `test_cell_move_content.py` tests, finds no content.
pytestmark = pytest.mark.usefixtures("no_cell_move_content")

T = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
THE = cell_move_copy.Move("m" * 32, "o" * 32, "acme")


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


async def test_removal_refuses_while_a_live_process_of_either_cell_reads_no_move_states(
    monkeypatch,
):
    from server.settings import settings

    lowest: dict[str, int | None] = {"c1": None, "c2": None}

    async def below(migration, later, *, live_s, conn):
        assert migration == later == org_move.READER_MIGRATION
        return 0, 0, lowest[conn]

    monkeypatch.setattr(move.pg_instances, "below", below)
    monkeypatch.setattr(settings, "cell", "c2")
    cells = SimpleNamespace(source=SimpleNamespace(cell="c1"), source_pg="c1", target_pg="c2")
    await move.check_readers(cells)
    lowest["c1"] = org_move.READER_MIGRATION - 1
    with pytest.raises(move.Refused, match="cell c1 runs a build before migration"):
        await move.check_readers(cells)


async def test_removal_reads_the_target_before_every_batch_and_statement(monkeypatch):
    events: list[str] = []
    pg_tables = inventory.removed(inventory.POSTGRES)
    ch_tables = inventory.removed(inventory.CLICKHOUSE)

    async def guard() -> None:
        events.append("guard")

    marked: dict[str, Any] = {}

    async def clear_pg(conn, the, name, *, batch, before, then):
        assert before is guard
        await before()
        events.append(f"pg {name}")
        marked[name] = then
        return 1

    async def clear_ch(client, table, org, *, before):
        assert before is guard
        await before()
        events.append(f"ch {table.physical}")
        return True

    async def exists(*_args):
        return True

    async def pg_found(store):
        return set(pg_tables)

    async def ch_found(store):
        return {n: SimpleNamespace(physical=n, projected=False) for n in ch_tables}

    async def records(store, the):
        events.append("records")

    async def stamps(store, org, before):
        assert (org, before) == (THE.org, guard)
        await before()
        events.append("stamps")
        return 2, True

    monkeypatch.setattr(cell_move_copy, "clear_pg", clear_pg)
    monkeypatch.setattr(cell_move_copy, "clear_ch", clear_ch)
    monkeypatch.setattr(remove, "_pg_holds", exists)
    monkeypatch.setattr(remove, "_pg_tables", pg_found)
    monkeypatch.setattr(remove, "_ch_tables", ch_found)
    monkeypatch.setattr(remove, "_move_records", records)
    monkeypatch.setattr(remove, "delete_stamps", stamps)
    deleted = await remove.empty(remove.Store(None, None, {}), THE, guard)
    assert deleted["postgres_rows"]["loom.namespaces"] == 1
    assert deleted["postgres_rows"]["loom.control_state"] == 2
    assert deleted["clickhouse_tables"] == [*ch_tables, "loom.control_state"]
    deletes = [e for e in events if e != "guard"]
    # Every delete follows its own read of the target.
    assert all(events[events.index(d) - 1] == "guard" for d in deletes if d != "records")
    # The namespaces go after every ClickHouse statement, and the move's records last.
    last_ch = max(i for i, d in enumerate(deletes) if d.startswith("ch "))
    assert deletes.index("pg namespaces") > last_ch
    assert deletes.index("pg code_repos") > last_ch
    # The stamps hold namespace names: they go before the namespaces.
    assert last_ch < deletes.index("stamps") < deletes.index("pg namespaces")
    assert deletes[-1] == "records"
    assert len(deletes) == len(pg_tables) + len(ch_tables) + 2
    # Each batch of `code_repos` marks the org for every process's next registry read.
    assert marked.pop("code_repos") is pg_code_repos.mark
    assert set(marked.values()) == {None}


class _CountedCH:
    """A cell's ClickHouse whose probe finds the org in `holding` alone, logging each read
    and statement by the table it names."""

    def __init__(self, events: list[str], holding: str) -> None:
        self.events, self.holding = events, holding

    def _probe(self, sql: str) -> dict[str, int]:
        table = sql.split(" FROM ")[2].split()[0]
        self.events.append(f"read {table}")
        return {"n": int(table == self.holding)}

    async def query_one(self, sql: str, params: Any) -> dict[str, int]:
        return self._probe(sql)

    async def query_all(self, sql: str, params: Any, *, settings: Any = None) -> list[Any]:
        return [self._probe(sql)]

    async def execute(self, sql: str, params: Any, *, settings: Any) -> None:
        self.events.append(sql.split(" WHERE ")[0])


async def test_removal_reads_each_clickhouse_table_once(monkeypatch):
    events: list[str] = []
    first, second = inventory.removed(inventory.CLICKHOUSE)[:2]

    async def guard() -> None:
        events.append("guard")

    async def pg_found(store):
        return set()

    async def ch_found(store):
        return {n: cell_move_copy.ChTarget(n, False) for n in (first, second)}

    async def records(store, the):
        events.append("records")

    async def stamps(store, org, before):
        events.append("stamps")
        return 0, False

    monkeypatch.setattr(remove, "_pg_tables", pg_found)
    monkeypatch.setattr(remove, "_ch_tables", ch_found)
    monkeypatch.setattr(remove, "_move_records", records)
    monkeypatch.setattr(remove, "delete_stamps", stamps)
    store = remove.Store(None, _CountedCH(events, first), {})
    deleted = await remove.empty(store, THE, guard)
    # The read that finds the org decides the delete, which follows its own guard.
    assert events == [
        f"read {first}",
        "guard",
        f"DELETE FROM {first}",
        f"read {second}",
        "stamps",
        "records",
    ]
    assert deleted == {"postgres_rows": {}, "clickhouse_tables": [first]}


# The control-state keys of a cell: the org's decision move stamps, another org's whose
# name starts with the org's, one under an org named `acme/team`, and another feature's.
_ACME_STAMPS = [
    "decision_move_stamp:acme/11111111-1111-4111-8111-111111111111",
    "decision_move_stamp:acme/22222222-2222-4222-8222-222222222222",
]
_OTHER_KEYS = [
    "decision_move_stamp:acme-two/33333333-3333-4333-8333-333333333333",
    "decision_move_stamp:acme/team/44444444-4444-4444-8444-444444444444",
    "run_reads:gate",
]


def _stamp_of(prefix: str, key: str) -> bool:
    return key.startswith(prefix) and "/" not in key[len(prefix) :]


class _StampPg:
    """A cell's Postgres control state, its keys, deleting as the removal's statement does."""

    def __init__(self, keys: list[str], events: list[str]) -> None:
        self.keys, self.events = set(keys), events

    async def fetchval(self, sql: str, name: str) -> bool:
        return name == "loom.control_state"

    async def execute(self, sql: str, prefix: str) -> str:
        assert sql == remove._PG_STAMPS
        gone = {k for k in self.keys if _stamp_of(prefix, k)}
        self.keys -= gone
        self.events.append("pg stamps")
        return f"DELETE {len(gone)}"


class _StampCh:
    """A cell's ClickHouse control state (a KeeperMap table), its keys."""

    def __init__(self, keys: list[str], events: list[str]) -> None:
        self.keys, self.events = set(keys), events

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, int]:
        assert sql == f"SELECT count() AS n FROM c1.control_state WHERE {remove._CH_STAMPS}"
        return {"n": sum(_stamp_of(params["prefix"], k) for k in self.keys)}

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        assert sql == f"ALTER TABLE c1.control_state DELETE WHERE {remove._CH_STAMPS}"
        self.keys = {k for k in self.keys if not _stamp_of(params["prefix"], k)}
        self.events.append("ch stamps")


async def test_removal_deletes_the_orgs_decision_move_stamps_from_both_stores() -> None:
    """A decision move stores its stamp in the control state under a key naming the org
    and the memory id, with one of the org's namespace names, until its purge is
    confirmed; the cell keeps those of a move that stopped, in Postgres, and in ClickHouse
    those written before it moved to Postgres. Fails when removal leaves such a key at
    the source, which no move there reads again, deletes one before its read of the
    target, or takes a key of another org, one whose name starts with the org's and a `/`
    included, or of another feature."""
    events: list[str] = []

    async def guard() -> None:
        events.append("guard")

    pg, ch = (
        _StampPg([_ACME_STAMPS[0], *_OTHER_KEYS], events),
        _StampCh([_ACME_STAMPS[1], *_OTHER_KEYS], events),
    )
    store = remove.Store(pg, ch, {"loom": "c1"})
    assert await remove.delete_stamps(store, "acme", guard) == (1, True)
    assert events == ["guard", "pg stamps", "guard", "ch stamps"]
    assert sorted(pg.keys) == sorted(ch.keys) == sorted(_OTHER_KEYS)
    events.clear()
    assert await remove.delete_stamps(store, "acme", guard) == (0, False)
    assert events == ["guard", "pg stamps"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_clickhouse_stamp_filter_names_the_orgs_keys_alone() -> None:
    """Fails when the filter removal deletes the ClickHouse control state's keys by takes a
    key of another org or feature, or leaves one of the org's stamps."""
    rows = await LocalCH().query_all(
        "SELECT key FROM (SELECT arrayJoin({keys:Array(String)}) AS key) "
        f"WHERE {remove._CH_STAMPS} ORDER BY key",
        {"keys": [*_ACME_STAMPS, *_OTHER_KEYS], "prefix": "decision_move_stamp:acme/"},
    )
    assert [r["key"] for r in rows] == _ACME_STAMPS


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


def test_the_anchor_folds_each_days_checkpoint_windows_in_order():
    first, second = T - 26 * HOUR, T - 25 * HOUR
    windows = [(first, 2, "aa"), (second, 3, "bb"), (T - HOUR, 1, "cc")]
    days = remove.fold_days(windows)
    assert [(d["day"], d["rows"]) for d in days] == [("2026-01-04", 5), ("2026-01-05", 1)]
    assert days[0]["digest"] != remove.fold_days([(first, 2, "aa"), (second, 3, "bc")])[0]["digest"]
    assert days[0]["digest"] != remove.fold_days([(first, 3, "aa"), (second, 2, "bb")])[0]["digest"]


async def test_the_anchor_reads_one_checkpoint_window_at_a_time():
    reads: list[dict[str, Any]] = []

    class Ch:
        async def query_all(self, sql, params, settings=None):
            if "GROUP BY start" in sql:
                assert params["w"] == 3600
                start = int((T - 2 * HOUR).timestamp())
                return [{"start": start}, {"start": start + 3600}]
            reads.append(params)
            return [{"n": 1, "digest": "d"}]

    store = remove.Store(None, Ch(), {"loom": "loom"})
    t = T - HOUR / 2
    days = await remove.audit_days(store, "acme", t, 3600)
    assert [(r["s"], r["e"]) for r in reads] == [
        ("2026-01-05 10:00:00.000", "2026-01-05 11:00:00.000"),
        ("2026-01-05 11:00:00.000", "2026-01-05 11:30:00.000"),
    ]
    assert [(d["day"], d["rows"]) for d in days] == [("2026-01-05", 2)]


def test_the_anchor_digest_covers_each_day_in_order():
    days = [
        {"day": "2026-01-03", "rows": 4, "digest": "11"},
        {"day": "2026-01-04", "rows": 2, "digest": "22"},
    ]
    digest = remove.anchor_digest(days)
    assert digest == remove.anchor_digest([dict(d) for d in days])
    assert digest != remove.anchor_digest(list(reversed(days)))
    assert digest != remove.anchor_digest([days[0], {**days[1], "rows": 3}])


def test_removal_deletes_from_every_clickhouse_table_the_residue_census_counts():
    removed = set(inventory.removed(inventory.CLICKHOUSE))
    # Removal's proof reads these for X and deletes nothing there: X's rows in them stop
    # the move at `plan`.
    refused = set(inventory.refused(inventory.CLICKHOUSE))
    counted = {t if "." in t else f"loom.{t}" for t in census.census_tables("org") if ":" not in t}
    # The ClickHouse erasure ledgers stay to their TTL.
    assert counted - removed - refused - inventory.KEPT_AT_SOURCE == set()


def test_removal_deletes_from_every_postgres_table_the_residue_census_counts():
    from server.erasure.store import steps_pg

    # The census keys a table `pg:loom.x`, and a principal's predicate on it `<kind>:pg:...`.
    counted = {key.split("pg:loom.", 1)[1] for key in steps_pg.pg_census("org")}
    assert counted
    removed = set(inventory.removed(inventory.POSTGRES))
    refused = set(inventory.refused(inventory.POSTGRES))
    # A child goes by its parent's cascade, and the ledger last, by its own step.
    children = {n for n in counted if inventory.POSTGRES[n].parent in removed}
    assert counted - removed - refused - children - {inventory.LEDGER} == set()


def test_removal_empties_every_refresh_target():
    # An appending refresh folds only newer source rows, so it never removes X's.
    targets = [n for n, t in inventory.CLICKHOUSE.items() if t.rule == "refresh"]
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
        (set(), False, False),
        ({"clickhouse"}, False, True),
        ({"postgres"}, True, False),
        ({"postgres", "clickhouse"}, True, True),
    ],
)
async def test_before_the_switch_recover_copies_only_the_lacking_stores_then_9a_and_9b(
    monkeypatch, lacks, pg, ch
):
    from server.cli import cell_move_apply as apply

    seen: dict[str, Any] = {}
    steps: list[str] = []

    async def write(conn, sql, *args):
        return "UPDATE 1"

    async def versions(cells):
        return {"pg_format": "binary"}

    async def tables(cells, klasses):
        # The window tables are copied whole too.
        assert "window" in klasses and inventory.PRECOPIED <= klasses
        return ["pg"], ["ch"]

    async def clear(cells, the, *, postgres, clickhouse):
        seen["clear"] = (postgres, clickhouse)

    async def copy_all(cells, the, pg_tables, ch_tables, fmt, threads):
        seen["copy"] = (pg_tables, ch_tables, fmt)
        return 1, 0

    def step(name: str):
        async def done(*_args):
            steps.append(name)

        return done

    monkeypatch.setattr(move, "write_tenancy", write)
    monkeypatch.setattr(move, "check_versions", versions)
    monkeypatch.setattr(move, "tables", tables)
    monkeypatch.setattr(move, "clear", clear)
    monkeypatch.setattr(move, "copy_all", copy_all)
    monkeypatch.setattr(apply, "write_registry", step("9a"))
    monkeypatch.setattr(apply, "raise_task_seq", step("9b"))
    directory = FakeDirectory({f"/{THE.move_id}/org": {"org_row": {}}})
    stores = dict.fromkeys(lacks, "why")
    cells = SimpleNamespace(target_pg=None)
    assert await recover._before_switch(cells, directory, THE, stores) == int(bool(lacks))
    assert steps == ["9a", "9b"]
    if not lacks:
        assert seen == {}
        return
    assert seen["clear"] == (pg, ch)
    assert seen["copy"] == (["pg"] if pg else [], ["ch"] if ch else [], "binary")


async def test_a_copy_again_that_leaves_a_unit_unrecorded_stops_before_9a(monkeypatch):
    from server.cli import cell_move_apply as apply

    def answer(value: Any):
        async def call(*_args, **_kwargs):
            return value

        return call

    monkeypatch.setattr(move, "write_tenancy", answer("UPDATE 1"))
    monkeypatch.setattr(move, "check_versions", answer({"pg_format": "binary"}))
    monkeypatch.setattr(move, "tables", answer((["pg"], ["ch"])))
    monkeypatch.setattr(move, "clear", answer([]))
    monkeypatch.setattr(move, "copy_all", answer((3, 1)))
    monkeypatch.setattr(apply, "write_registry", answer(None))
    directory = FakeDirectory({})
    cells = SimpleNamespace(target_pg=None)
    with pytest.raises(move.Blocked, match="1 units left unrecorded"):
        await recover._before_switch(cells, directory, THE, {"clickhouse": "why"})
    assert directory.calls == []


class _Rows:
    """One cell's Postgres as `recover` reads and writes the org's row."""

    def __init__(self, name: str, row: dict[str, Any]):
        self.name, self.row = name, row

    async def fetchrow(self, *_args):
        return self.row


def _stopped(state: str, restores: list[dict[str, Any]], removing_at: str = "") -> dict[str, Any]:
    return {
        **_found(restores),
        "org": "acme",
        "from_cell": "c1",
        "state": state,
        "owner": B,
        "owners": {B: {"kind": moves.RESTORE}},
        "stopped": True,
        "removing_at": removing_at,
    }


async def _nothing(*_args):
    return None


async def _recover(monkeypatch, found, c1_row, c2_row) -> tuple[list[str], dict[str, Any]]:
    from server.cli import cell_move_apply as apply
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "c2")
    steps: list[str] = []

    async def claim(cells, directory, found, owner):
        return {**found, "owner": owner["owner"]}

    async def write(conn, sql, *args):
        steps.append(f"own {conn.name}" if "SET owner" in sql else f"incoming {conn.name}")
        return "UPDATE 1"

    def step(name: str, answer: Any = None):
        async def done(*_args, **_kwargs):
            steps.append(name)
            return answer

        return done

    monkeypatch.setattr(move, "claim", claim)
    monkeypatch.setattr(move, "check_stores", _nothing)
    monkeypatch.setattr(move, "put_fences", step("fences"))
    monkeypatch.setattr(move, "end_before_flip", step("end_before_flip"))
    monkeypatch.setattr(move, "write_tenancy", write)
    for name in ("write_registry", "raise_task_seq", "move_in", "moved"):
        monkeypatch.setattr(apply, name, step(name))
    monkeypatch.setattr(apply, "switch", step("switch", True))

    class Directory:
        async def check(self, org, from_cell, to_cell):
            assert (from_cell, to_cell) == ("c1", "c2")
            return {"move": found}

        async def call(self, method, path, body=None):
            if method == "POST":
                steps.append(path.rsplit("/", 1)[-1])
            return {"org_row": {}, "peer_host": "acme.example"}

    cells = SimpleNamespace(
        source=SimpleNamespace(cell="c1"),
        source_pg=_Rows("c1", c1_row),
        target_pg=_Rows("c2", c2_row),
    )
    return steps, await recover.recover(cells, Directory(), "acme")


async def test_recover_of_a_flipping_move_writes_9a_and_9b_before_the_switch(monkeypatch):
    # A restore of C1 stopped `apply` after the router's flip began and before 9a: C2's
    # row is still `incoming` under the run, with no registry row.
    restored = _restore("c1", "sealed", None, owner=B)
    found = _stopped("flipping", [restored])
    sealed = {"state": "sealed", "move_id": THE.move_id, "peer_cell": "c2"}
    incoming = {"state": "incoming", "move_id": THE.move_id, "peer_cell": "c1"}
    steps, got = await _recover(monkeypatch, found, sealed, incoming)
    assert got["state"] == "flipped" and got["copied_again"] == []
    assert steps == [
        "fences",
        "own c2",
        "own c1",
        "incoming c2",
        "write_registry",
        "raise_task_seq",
        "switch",
        "move_in",
        "flipped",
        "moved",
        "recovered",
    ]


async def test_recover_leaves_a_source_its_removal_finished_at_alone(monkeypatch):
    # Removal cleared C1's move and the router's `done` failed; then a restore of C2 from
    # the recorded backup stopped the move.
    restored = _restore("c2", "held", T + 2 * HOUR, owner=B)
    found = _stopped("flipped", [restored], removing_at=(T + 3 * HOUR).isoformat())
    removed = {"state": "moved", "move_id": None, "peer_cell": "c2"}
    sealed = {"state": "sealed", "move_id": THE.move_id, "peer_cell": "c1"}
    steps, got = await _recover(monkeypatch, found, removed, sealed)
    assert got["state"] == "flipped"
    assert steps == [
        "fences",
        "own c2",
        "incoming c2",
        "write_registry",
        "raise_task_seq",
        "switch",
        "move_in",
        "recovered",
    ]


async def test_a_recover_rerun_after_its_switch_copies_nothing_again(monkeypatch):
    restored = _restore("c2", "incoming", T + 2 * HOUR, owner=B)
    found = _stopped("flipped", [restored])
    moved = {"state": "moved", "move_id": THE.move_id, "peer_cell": "c2"}
    held = {"state": "held", "move_id": THE.move_id, "peer_cell": "c1"}
    steps, got = await _recover(monkeypatch, found, moved, held)
    assert "copied_again" not in got
    assert steps == ["fences", "own c2", "own c1", "switch", "move_in", "moved", "recovered"]


async def test_recover_of_an_aborted_move_settles_it_before_letting_the_cells_go(monkeypatch):
    found = _stopped("aborted", [_restore("c2", "incoming", None, owner=B)])
    steps, got = await _recover(monkeypatch, found, None, None)
    assert got["state"] == "aborted"
    assert steps == ["end_before_flip", "recovered", "release"]
    # A run that stopped after settling left the move unstopped, holding its cells: the rerun
    # names `abort`, which frees them.
    with pytest.raises(move.Refused, match="run `loom cell move abort` to end it"):
        await _recover(monkeypatch, {**found, "stopped": False}, None, None)


@pytest.mark.parametrize(
    ("state", "steps"),
    [
        ("open", "`loom cell move apply` or `loom cell move abort`"),
        ("flipping", "`loom cell move apply` or `loom cell move abort`"),
        # `abort` refuses a flipped move, and `apply` and `remove` an aborted one.
        ("flipped", "`loom cell move apply` or `loom cell move remove`"),
        ("aborted", "`loom cell move abort` to end it"),
    ],
)
async def test_recover_names_the_steps_of_a_move_no_restore_stopped(monkeypatch, state, steps):
    found = {**_stopped(state, []), "stopped": False}
    with pytest.raises(move.Refused) as refused:
        await _recover(monkeypatch, found, None, None)
    assert str(refused.value) == f"no restore stopped move {found['move_id']}: run {steps}"


async def test_a_removal_rerun_after_the_end_clears_the_target_row(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "c2")
    ended: list[tuple[str, str]] = []

    async def end(cells, the):
        ended.append((the.move_id, the.owner))

    class Done:
        async def check(self, org, from_cell, to_cell):
            return {"move": None}

        async def latest(self, org):
            return {"move_id": THE.move_id, "owner": THE.owner, "state": "done", "to_cell": "c2"}

    monkeypatch.setattr(remove, "_end_at_target", end)
    monkeypatch.setattr(move, "check_stores", _nothing)
    cells = SimpleNamespace(source=SimpleNamespace(cell="c1"))
    got = await remove.remove(cells, Done(), "acme")
    assert got["state"] == "done" and ended == [(THE.move_id, THE.owner)]


@pytest.mark.parametrize(
    ("state", "said"),
    [
        # An aborted move never flips: `abort` alone ends it.
        ("aborted", "is aborted; run `loom cell move abort` to end it"),
        ("open", "is open: `apply` flips it first"),
        ("flipping", "is flipping: `apply` flips it first"),
    ],
)
async def test_remove_names_the_step_an_unflipped_move_needs(monkeypatch, state, said):
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "c2")
    monkeypatch.setattr(move, "check_stores", _nothing)

    class Unflipped:
        async def check(self, org, from_cell, to_cell):
            found = {"move_id": THE.move_id, "from_cell": "c1", "to_cell": "c2", "state": state}
            return {"move": found}

    cells = SimpleNamespace(source=SimpleNamespace(cell="c1"))
    with pytest.raises(move.Refused) as refused:
        await remove.remove(cells, Unflipped(), "acme")
    assert str(refused.value) == f"move {THE.move_id} {said}"


# --- `loom cell restore` ------------------------------------------------------------------


class FakeDirectory:
    def __init__(self, answers: dict[str, Any]):
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, body))
        return self.answers[path]


class FakeConn:
    def __init__(self, row: Any = None, rows: dict[str, dict[str, Any]] | None = None):
        self.row = row
        self.rows = rows or {}

    async def fetchrow(self, *_args):
        return self.row

    async def fetch(self, *_args):
        return [{"org": org, **row} for org, row in self.rows.items()]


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
    assert stopped == {"org": "acme", "move_id": "m" * 32, "state": "flipped", "to_cell": "c2"}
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


async def test_a_restore_that_stops_a_move_prints_the_recover_command(monkeypatch, capsys):
    found = {
        "org": "acme",
        "move_id": "m" * 32,
        "state": "open",
        "from_cell": "c1",
        "to_cell": "c2",
    }
    directory = FakeDirectory({"/recovery": {"move": found}, f"/{'m' * 32}/restored": {}})

    async def write(conn, sql, *args):
        return "INSERT 0 1"

    monkeypatch.setattr(move, "write_tenancy", write)
    points = {"postgres_point": T.isoformat(), "clickhouse_point": None}
    # Restored at the source, the command still names the move's target.
    stopped = await restore_moves.stop(FakeConn(), directory, "c1", points)
    result = {"configuration_recovery_required": False, "org_rows_loaded": True}
    cell_restore._report({**result, "stopped_move": stopped})
    printed = "`loom cell move recover --org acme --to c2 --source-env <file>`"
    assert printed in capsys.readouterr().err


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


def _row(state: str = "moved", move_id: str | None = None, at: datetime = T) -> dict[str, Any]:
    return {
        "state": state,
        "move_id": move_id,
        "peer_cell": "c1",
        "peer_host": "acme.c1.example",
        "source_residue": False,
        "state_at": at,
    }


async def test_rows_follow_their_placement_after_moves_ended(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "cell", "c2")
    rows = {
        "back": _row("held", "m" * 32),
        # A removal ran here before an older ClickHouse backup, which may hold its rows.
        "left": _row(at=T + HOUR),
        "gone": _row("sealed", "m" * 32),
        # A removal ran here an hour or more before the ClickHouse backup started.
        "removed": _row(),
        # The same row, but a later move into this cell opened after it changed.
        "returned": _row(),
        "extra": _row("held"),
        "stopped": _row("sealed", "s" * 32),
    }
    before, later = (T - 2 * HOUR).isoformat(), (T + 3 * HOUR).isoformat()
    placed = {
        "back": {"cell": "c2", "host": "back.c2", "left": False, "last_opened": before},
        "gone": {"cell": "c1", "host": "gone.c1", "left": True, "last_opened": before},
        "left": {"cell": "c1", "host": "left.c1", "left": True, "last_opened": before},
        "removed": {"cell": "c3", "host": "removed.c3", "left": True, "last_opened": before},
        "returned": {"cell": "c3", "host": "returned.c3", "left": True, "last_opened": later},
        "extra": {"cell": "c3", "host": "extra.c3", "left": True, "last_opened": before},
    }
    directory = FakeDirectory({"/placed": {"orgs": placed}})
    points = {"postgres_point": None, "clickhouse_point": (T + HOUR).isoformat()}
    settle = restore_moves.Settle(FakeConn(rows=rows), None, directory, "stopped", points)
    done: list[tuple[str, str]] = []

    async def held(org):
        done.append(("held", org))

    async def moved(org, cell, host):
        done.append(("moved", f"{org}->{cell} {host}"))

    async def peer(row, cell, host):
        done.append(("peer", f"{row['org']}->{cell} {host}"))

    monkeypatch.setattr(settle, "_held", held)
    monkeypatch.setattr(settle, "_moved", moved)
    monkeypatch.setattr(settle, "_peer", peer)
    await settle.rows(["extra"])
    assert done == [
        ("held", "back"),
        ("moved", "extra->c3 extra.c3"),
        ("moved", "gone->c1 gone.c1"),
        ("moved", "left->c1 left.c1"),
        ("peer", "removed->c3 removed.c3"),
        ("moved", "returned->c3 returned.c3"),
    ]
    # An org found emptied is settled moved away too, with no delete run again.
    assert settle.moved == {"extra", "gone", "left", "removed", "returned"}
    assert settle.emptied_again == {"extra", "gone", "left", "returned"}
    assert directory.calls[0][1] == {
        "cell": "c2",
        "orgs": ["back", "extra", "gone", "left", "removed", "returned"],
    }

    no_points = {"postgres_point": None, "clickhouse_point": None}
    directory.answers["/placed"] = {"orgs": {"nowhere": {"cell": None, "left": False}}}
    with pytest.raises(NotRestored, match="permanent placements"):
        await restore_moves.Settle(FakeConn(), None, directory, None, no_points).rows(["nowhere"])
    # A row of an org placed elsewhere that no ended move took from here stays refused.
    directory.answers["/placed"] = {"orgs": {"held": {"cell": "c1", "left": False}}}
    with pytest.raises(NotRestored, match="no ended move"):
        await restore_moves.Settle(FakeConn(), None, directory, None, no_points).rows(["held"])


@pytest.mark.parametrize(
    ("row", "postgres", "clickhouse", "opened", "emptied"),
    [
        (_row(), None, T + HOUR, T - HOUR, True),
        (_row(), None, T + HOUR - timedelta(seconds=1), T - HOUR, False),
        # A later move into this cell opened after the row changed: a Postgres point before
        # it does not show the rows that move copied here, which a later ClickHouse point
        # may hold.
        (_row(), T + 2 * HOUR, T + 5 * HOUR, T + 3 * HOUR, False),
        # The row changed less than an hour past the open: the clocks may differ that much.
        (_row(), None, T + 2 * HOUR, T - timedelta(minutes=30), False),
        # No ended move named this cell.
        (_row(), None, T + 2 * HOUR, None, False),
        # No ClickHouse point: the restore left that store as removal left it.
        (_row(), T, None, T - HOUR, True),
        (_row(), None, None, T - HOUR, True),
        (_row(), T, None, T - timedelta(minutes=30), False),
        (_row(move_id="m" * 32), None, T + 2 * HOUR, T - HOUR, False),
        (_row("held"), None, T + 2 * HOUR, T - HOUR, False),
        ({**_row(), "source_residue": True}, None, T + 2 * HOUR, T - HOUR, False),
    ],
)
def test_a_restore_deletes_again_unless_the_stores_cannot_hold_the_orgs_rows(
    row, postgres, clickhouse, opened, emptied
):
    points = {
        "postgres_point": postgres.isoformat() if postgres else None,
        "clickhouse_point": clickhouse.isoformat() if clickhouse else None,
    }
    settle = restore_moves.Settle(FakeConn(), None, FakeDirectory({}), None, points)
    assert settle.emptied(row, opened.isoformat() if opened else None) is emptied


async def test_an_emptied_rows_peer_follows_the_placement(monkeypatch):
    writes: list[tuple[Any, ...]] = []

    async def write(conn, sql, *args):
        writes.append(args)
        return "UPDATE 1"

    monkeypatch.setattr(move, "write_tenancy", write)
    settle = restore_moves.Settle(FakeConn(), None, FakeDirectory({}), None, {})
    row = {"org": "acme", **_row()}
    await settle._peer(row, "c1", "acme.c1.example")
    assert writes == []
    await settle._peer(row, "c3", "acme.c3.example")
    assert writes == [("acme", "c3", "acme.c3.example")]


class _Records(FakeConn):
    def __init__(self):
        super().__init__()
        self.deleted: list[Any] = []

    async def execute(self, sql, *args):
        self.deleted.append(args)


@pytest.mark.parametrize(
    ("keep", "dropped", "fence_dropped"),
    [
        # No move stopped: every move's constraints and records go, and the move's fence.
        (None, ["m" * 8, "s" * 8], True),
        # A stopped move keeps its constraints, its records and the fence it needs.
        ("s" * 32, ["m" * 8], False),
    ],
)
async def test_leftovers_drop_the_fence_only_with_no_move_stopped(
    monkeypatch, keep, dropped, fence_dropped
):
    from server.cli import cell_move_fence as fence
    from server.core import cell_triggers

    calls: list[str] = []

    async def side(client, cluster):
        return "side"

    async def shown(side, databases):
        return {"m" * 8, "s" * 8}

    async def drop(side, databases, prefix, seconds):
        calls.append(prefix)

    async def drop_fence(conn):
        calls.append("fence")
        return []

    monkeypatch.setattr(fence, "side", side)
    monkeypatch.setattr(fence, "moves_shown", shown)
    monkeypatch.setattr(fence, "drop", drop)
    monkeypatch.setattr(cell_triggers, "drop_fence", drop_fence)
    conn = _Records()
    settle = restore_moves.Settle(conn, None, FakeDirectory({}), None, {})
    assert await settle.leftovers(keep) == dropped
    assert calls == dropped + (["fence"] if fence_dropped else [])
    assert conn.deleted == [(keep,)] * len(remove.MOVE_TABLES)
