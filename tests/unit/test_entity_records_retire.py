"""Entity records a catalogue's snapshot no longer holds: a write that names the partitions
it holds retires each live record of the origin stored outside them whose key the snapshot
dropped, a partition no row names included, under the kind's lease and after its own rows,
paging through the origin's live records however many a held partition keeps; a record
that moved stays; a removed catalogue retires every record; and the records retired before
the history window go with their aliases first, each key only up to its retired version,
under the lease every write of the kind holds."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import governance_journal
from server.core.errors import OverloadedError
from server.core.governance_journal import GovernanceBypass
from server.knowledge.app import item_links_write
from server.memory.app import entity_records as app
from server.memory.domain import entity_kinds as ek
from server.memory.store import entity_records as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_entity_records_store import ACTOR, ORIGIN, Records, _record

OTHER = "catalog:repos/other"
AT = datetime(2026, 6, 1, 12, 0, 0)
# The store's own delete, before `Retiring` stands in for it.
_DELETE_UP_TO = store.delete_up_to


class Retiring(Records):
    """`Records` with the reads and writes of a retirement: the origin's live keys, the
    retired versions, the keys past the history window and their deletes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.expired_rows: dict[str, int] = {}
        self.retracted: list[tuple[dict[str, int], str]] = []
        # Set once a delete is sent; cleared, `deleting` holds the delete until it is set.
        self.delete_sent = asyncio.Event()
        self.deleting = asyncio.Event()
        self.deleting.set()

        async def live_of_origin(
            org: str, ns: str, kind: str, origin: str, *, after: str = "", limit: int, **_: Any
        ) -> list[store.LiveRow]:
            self.events.append(("live_of_origin", (after, limit)))
            live = [
                store.LiveRow(k, r["partition"])
                for k, r in sorted(self.rows.items())
                if r["origin"] == origin and r["state"] == "live" and k > after
            ]
            return live[:limit]

        async def retire(
            org: str, ns: str, kind: str, origin: str, keys: Sequence[str], at: datetime, **_: Any
        ) -> int:
            self.events.append(("retire", sorted(keys)))
            n = 0
            for k in keys:
                r = self.rows.get(k)
                if r is not None and r["origin"] == origin and r["state"] == "live":
                    self.rows[k] = {**r, "state": "retired", "retired_at": at}
                    n += 1
            return n

        async def expired(
            org: str, ns: str, kind: str, origin: str, *, history_days: int, limit: int, **_: Any
        ) -> dict[str, int]:
            self.events.append(("expired", (history_days, limit)))
            return dict(sorted(self.expired_rows.items())[:limit])

        async def delete_up_to(
            org: str, ns: str, kind: str, cuts: Mapping[str, int], **_: Any
        ) -> None:
            self.events.append(("delete_up_to", dict(cuts)))
            self.delete_sent.set()
            await self.deleting.wait()

        async def retract_aliases(org: str, ns: str, cuts: Mapping[str, int], *, actor: str) -> int:
            self.events.append(("retract_aliases", dict(cuts)))
            self.retracted.append((dict(cuts), actor))
            return len(cuts)

        monkeypatch.setattr(store, "live_of_origin", live_of_origin)
        monkeypatch.setattr(store, "retire", retire)
        monkeypatch.setattr(store, "expired", expired)
        monkeypatch.setattr(store, "delete_up_to", delete_up_to)
        monkeypatch.setattr(item_links_write, "retract_aliases", retract_aliases)

    def snapshot(
        self, rows: Sequence[ek.RecordInput], held: Sequence[str] = (), *, origin: str = ORIGIN
    ) -> Any:
        return app.put_records(
            "acme",
            "eng",
            "service",
            origin,
            rows,
            held=held,
            actor=ACTOR,
            source_class="imported",
        )

    def live(self) -> dict[str, str]:
        """Key -> partition of every live record."""
        return {k: r["partition"] for k, r in self.rows.items() if r["state"] == "live"}


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> Retiring:
    return Retiring(monkeypatch)


def _in(partition: str, *keys: str) -> list[ek.RecordInput]:
    return [_record(k, partition=partition) for k in keys]


async def test_a_snapshot_retires_what_it_no_longer_holds_outside_its_held_partitions(
    records: Retiring,
) -> None:
    """Fails when a dropped key stays live, a held partition's record is retired, or a
    record that moved to another partition is retired with its old one."""
    await records.snapshot([*_in("eu", "api", "web"), *_in("us", "db", "cache")])
    assert records.live() == {"api": "eu", "web": "eu", "db": "us", "cache": "us"}
    # eu loses web; us is held, so its rows are left as they are, whatever they hold.
    result = await records.snapshot([*_in("eu", "api"), *_in("us", "db")], ["us"])
    assert result.retired == 1
    assert records.live() == {"api": "eu", "db": "us", "cache": "us"}
    assert records.rows["web"]["state"] == "retired"
    # A key that moved between two partitions it applies is written again, never retired.
    moved = await records.snapshot([*_in("eu", "db"), *_in("us", "cache")])
    assert moved.retired == 1  # api
    assert records.live() == {"db": "eu", "cache": "us"}


async def test_a_partition_no_row_names_retires_unless_it_is_held(records: Retiring) -> None:
    """Fails when the records of a partition the snapshot does not return stay live while it
    is not held: a write cut part way leaves records of a partition the catalogue's state
    never counted, which the guard cannot hold, and nothing else would ever retire them."""
    await records.snapshot([*_in("eu", "api"), *_in("us", "db"), *_in("ap", "cache", "queue")])
    # ap is gone from the next snapshot but for queue, which moved to eu; us is held.
    result = await records.snapshot(_in("eu", "api", "queue"), ["us"])
    assert result.retired == 1
    assert records.live() == {"api": "eu", "queue": "eu", "db": "us"}
    assert records.rows["cache"]["state"] == "retired"


async def test_a_record_moved_into_a_held_partition_stays_live(records: Retiring) -> None:
    await records.snapshot([*_in("eu", "api"), *_in("us", "db")])
    result = await records.snapshot([*_in("us", "db", "api")], ["us"])
    assert result.retired == 0
    assert records.live() == {"api": "eu", "db": "us"}


async def test_the_live_records_are_read_under_the_kinds_lease_after_the_write(
    records: Retiring,
) -> None:
    await records.snapshot(_in("eu", "api", "web"))
    records.events.clear()
    await records.snapshot(_in("eu", "api", "new"))
    names = [e[0] for e in records.events]
    assert names[0] == "lease" and names[-1] == "released"
    assert names.index("owners") < names.index("insert") < names.index("live_of_origin")
    assert names.index("live_of_origin") < names.index("retire")
    assert ("retire", ["web"]) in records.events
    assert ("live_of_origin", ("", ek.PUT_ROWS_MAX)) in records.events


async def test_a_write_that_is_no_snapshot_retires_nothing(records: Retiring) -> None:
    await records.snapshot(_in("eu", "api", "web"))
    records.events.clear()
    result = await records.put(_in("eu", "api"))
    assert result.retired == 0
    assert not any(e[0] == "live_of_origin" for e in records.events)
    assert records.live() == {"api": "eu", "web": "eu"}


async def test_a_snapshot_that_holds_every_partition_writes_and_retires_nothing(
    records: Retiring,
) -> None:
    """Fails when a snapshot that holds every partition it names skips the read of the
    origin's live records: only that read finds a partition the state never counted."""
    await records.snapshot(_in("eu", "api"))
    records.events.clear()
    result = await records.snapshot(_in("eu", "web"), ["eu"])
    assert (result.written, result.retired) == (0, 0)
    assert records.writes() == [] and records.live() == {"api": "eu"}
    pages = [e[1] for e in records.events if e[0] == "live_of_origin"]
    assert pages == [("", ek.PUT_ROWS_MAX)]


async def test_a_held_partition_and_a_grown_one_past_the_record_bound_still_apply(
    records: Retiring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the origin's live records, past what one write takes because a held
    partition keeps its own while another grew, refuse every later write: the run a
    confirmation asks for could then never apply or retire anything."""
    monkeypatch.setattr(app, "PUT_ROWS_MAX", 4)
    await records.snapshot(_in("eu", "e1", "e2", "e3", "e4"))
    # eu shrinks to one row and is held; us is new with three, and applies.
    snapshot = [*_in("eu", "e1"), *_in("us", "u1", "u2", "u3")]
    await records.snapshot(snapshot, ["eu"])
    assert len(records.live()) == 7
    # The run after a confirmation applies eu at one row.
    records.events.clear()
    result = await records.snapshot(snapshot)
    assert (result.unchanged, result.retired) == (4, 3)
    assert records.live() == {"e1": "eu", "u1": "us", "u2": "us", "u3": "us"}
    pages = [e[1] for e in records.events if e[0] == "live_of_origin"]
    assert pages == [("", 4), ("e4", 4)]
    assert [e[1] for e in records.events if e[0] == "retire"] == [["e2", "e3", "e4"], []]


async def test_another_origins_records_are_never_retired(records: Retiring) -> None:
    await records.snapshot(_in("eu", "api"))
    await records.snapshot(_in("eu", "web"), origin=OTHER)
    await records.snapshot([])
    assert records.live() == {"web": "eu"}


async def test_a_removed_catalogue_retires_every_record_of_its_origin(records: Retiring) -> None:
    """Fails when a record of the origin stays live, or retires at another time than the
    catalogue's removal, which its purge counts the history window from."""
    await records.snapshot([*_in("eu", "api", "web"), *_in("us", "db")])
    await records.snapshot(_in("eu", "cache"), origin=OTHER)
    assert await app.retire_origin("acme", "eng", "service", ORIGIN, AT) == 3
    assert records.live() == {"cache": "eu"}
    assert {records.rows[k]["retired_at"] for k in ("api", "web", "db")} == {AT}
    assert records.leases and records.events[-1][0] == "released"
    # Once every record is retired, another pass retires none.
    assert await app.retire_origin("acme", "eng", "service", ORIGIN, AT) == 0


async def test_retiring_a_removed_catalogue_pages_through_its_records(
    records: Retiring, monkeypatch: pytest.MonkeyPatch
) -> None:
    await records.snapshot(_in("eu", "a1", "a2", "a3", "a4", "a5"))
    monkeypatch.setattr(app, "PUT_ROWS_MAX", 2)
    records.events.clear()
    assert await app.retire_origin("acme", "eng", "service", ORIGIN, AT) == 5
    assert [e[1] for e in records.events if e[0] == "retire"] == [
        ["a1", "a2"],
        ["a3", "a4"],
        ["a5"],
    ]
    pages = [e[1] for e in records.events if e[0] == "live_of_origin"]
    assert pages == [("", 2), ("a2", 2), ("a4", 2)]


async def test_a_busy_kind_lease_answers_a_retry(records: Retiring) -> None:
    records.busy = True
    with pytest.raises(OverloadedError):
        await app.retire_origin("acme", "eng", "service", ORIGIN, AT)
    with pytest.raises(OverloadedError):
        await app.remove_expired("acme", "eng", "service", ORIGIN, 180, actor=ACTOR)


async def test_records_past_the_history_window_go_with_their_aliases_first(
    records: Retiring,
) -> None:
    """Fails when a record is deleted before the aliases it owns, an alias is retracted
    past the record's retired version, or the removal runs outside the kind's lease."""
    records.expired_rows = {"api": 7, "web": 9, "db": 11}
    removed = await app.remove_expired("acme", "eng", "service", ORIGIN, 180, actor=ACTOR, limit=2)
    assert removed == 2
    names = [e[0] for e in records.events]
    assert names == ["lease", "expired", "retract_aliases", "delete_up_to", "released"]
    assert records.retracted == [({"entity:service/api": 7, "entity:service/db": 11}, ACTOR)]
    assert ("delete_up_to", {"api": 7, "db": 11}) in records.events
    assert ("expired", (180, 2)) in records.events


async def test_the_delete_past_the_history_window_runs_on_its_housekeeping_path(
    records: Retiring, census_guard: Callable[[Any], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete runs outside `entity.record_expiry`: the strict guard over the
    census raises on it."""
    records.expired_rows = {"api": 7}
    ch = RecordingCH()
    census_guard(ch)
    monkeypatch.setattr(store, "delete_up_to", functools.partial(_DELETE_UP_TO, ch=ch))
    assert await app.remove_expired("acme", "eng", "service", ORIGIN, 180, actor=ACTOR) == 1
    [delete] = ch.statements("DELETE FROM", kind="execute")
    assert delete.sql == store._DELETE_UP_TO_CUTS
    with pytest.raises(GovernanceBypass):
        governance_journal.observe_statement(delete.sql)


async def test_nothing_past_the_history_window_removes_nothing(records: Retiring) -> None:
    assert await app.remove_expired("acme", "eng", "service", ORIGIN, 180, actor=ACTOR) == 0
    assert [e[0] for e in records.events] == ["lease", "expired", "released"]


async def test_no_write_of_the_kind_lands_between_a_removals_read_and_its_delete(
    records: Retiring,
) -> None:
    """Fails when a write of a key selected for removal can land between the removal's read
    of its cut and its delete: the record it writes would be live while the aliases it
    found unchanged are tombstoned. Every write of the kind holds the lease the removal
    holds."""
    records.expired_rows = {"api": 7}
    records.deleting.clear()
    removal = asyncio.create_task(
        app.remove_expired("acme", "eng", "service", ORIGIN, 180, actor=ACTOR)
    )
    await records.delete_sent.wait()
    write = asyncio.create_task(records.put(_in("eu", "api")))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not any(e[0] == "insert" for e in records.events)
    records.deleting.set()
    assert await removal == 1
    await write
    names = [e[0] for e in records.events]
    assert names.index("delete_up_to") < names.index("released") < names.index("insert")


# ---- statements ----


def _live_row(key: str) -> dict[str, Any]:
    row = store.record_row(
        "acme",
        "eng",
        "service",
        ORIGIN,
        _record(key, partition="eu"),
        actor=ACTOR,
        source_class="imported",
        first_seen=AT,
        now=AT,
        version=3,
        digest="d",
    )
    # As the driver answers them: arrays as tuples, the map as a mapping.
    out = {c: row[c] for c in (*store._RETIRED_COPIES, "version")}
    return {**out, "names": tuple(out["names"]), "aliases": tuple(out["aliases"])}


async def test_the_live_rows_of_an_origin_are_a_page_of_its_range_in_key_order() -> None:
    ch = RecordingCH().on("SELECT key, partition FROM", [{"key": "api", "partition": "eu"}])
    got = await store.live_of_origin(
        "acme",
        "eng",
        "service",
        ORIGIN,
        after="abc",
        limit=5,
        ch=ch,  # type: ignore[arg-type]
    )
    assert got == [store.LiveRow("api", "eu")]
    (stmt,) = ch.statements("SELECT key, partition FROM")
    assert "FROM loom.entity_records FINAL" in stmt.sql and "state = 'live'" in stmt.sql
    assert "AND key > {after:String}" in stmt.sql
    assert stmt.sql.endswith("ORDER BY key LIMIT {limit:UInt32}")
    assert stmt.params == {
        "org": "acme",
        "ns": "eng",
        "kind": "service",
        "origin": ORIGIN,
        "after": "abc",
        "limit": 5,
    }


# The live row's version is 3: a clock behind it still gives a version past it.
@pytest.mark.parametrize(("clock", "version"), [(9, 9), (2, 4)])
async def test_a_retired_version_copies_the_live_row_with_its_state_and_time(
    monkeypatch: pytest.MonkeyPatch, clock: int, version: int
) -> None:
    """Fails when the retired version does not pass the live row's on the clock live
    writes take their versions from: a ClickHouse clock behind it would leave the live row
    the newest under FINAL."""
    monkeypatch.setattr(store.time, "time_ns", lambda: clock)
    ch = RecordingCH().on("AND key IN {keys:Array(String)} AND origin", [_live_row("api")])
    assert await store.retire("acme", "eng", "service", ORIGIN, ["api", "api"], AT, ch=ch) == 1  # type: ignore[arg-type]
    (read,) = ch.statements("AND key IN {keys:Array(String)} AND origin")
    assert read.params["keys"] == ["api"] and read.params["limit"] == 1
    assert "state = 'live'" in read.sql and read.sql.split(" FROM ")[0].endswith(", version")
    (row,) = ch.inserted(store.TABLE)
    assert (row["key"], row["state"], row["retired_at"]) == ("api", "retired", AT)
    assert row["version"] == version
    assert set(row) == set(store.COLUMNS)


async def test_the_expired_read_takes_retired_rows_outside_the_history_window() -> None:
    ch = RecordingCH().on("SELECT key, version", [{"key": "api", "version": 7}])
    got = await store.expired(
        "acme",
        "eng",
        "service",
        ORIGIN,
        history_days=30,
        limit=9,
        ch=ch,  # type: ignore[arg-type]
    )
    assert got == {"api": 7}
    (stmt,) = ch.statements("SELECT key, version")
    assert f"AND NOT {store.LIVE_WINDOW}" in stmt.sql and "state = 'retired'" in stmt.sql
    assert (stmt.params["history_days"], stmt.params["n"]) == (30, 9)


@pytest.mark.parametrize("rows", [[], [{"key": "api"}]])
async def test_a_retired_record_left_is_read_in_or_past_the_history_window(
    rows: list[dict[str, Any]],
) -> None:
    """Fails when the read that decides a removed catalogue is done applies the history
    window, which may still keep a record on the database's clock."""
    ch = RecordingCH().on("SELECT key FROM", rows)
    left = await store.retired_left("acme", "eng", "service", ORIGIN, ch=ch)  # type: ignore[arg-type]
    assert left is bool(rows)
    (stmt,) = ch.statements("SELECT key FROM")
    assert "FROM loom.entity_records FINAL" in stmt.sql and "state = 'retired'" in stmt.sql
    assert "retired_at" not in stmt.sql and stmt.sql.endswith("LIMIT 1")
    assert stmt.params == {"org": "acme", "ns": "eng", "kind": "service", "origin": ORIGIN}


async def test_a_delete_takes_each_key_up_to_its_own_cut() -> None:
    ch = RecordingCH()
    await store.delete_up_to("acme", "eng", "service", {"web": 9, "api": 7}, ch=ch)  # type: ignore[arg-type]
    (stmt,) = [s for s in ch.calls if s.kind == "execute"]
    assert stmt.sql.startswith("DELETE FROM loom.entity_records")
    assert "transform(key, {keys:Array(String)}, {cuts:Array(UInt64)}" in stmt.sql
    assert "lightweight_deletes_sync = 2" in stmt.sql
    # Every version up to the cut, live ones included: an older live version left unmerged
    # would come back under FINAL.
    assert "state" not in stmt.sql
    assert (stmt.params["keys"], stmt.params["cuts"]) == (["api", "web"], [7, 9])
