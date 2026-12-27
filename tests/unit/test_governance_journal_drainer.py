"""The governance journal drainer (server/workers/governance_journal_drainer.py) over a
fake outbox and the bucket store's in-memory stand-in: it waits for the fleet before the
genesis, appends each row once in commit order across passes that read the hold window
again, finds a straggler by the window count, survives an outage without dropping a row,
drops an outbox day only once the journal holds it, rotates and covers, and two drainers
on one bucket keep one gap-free chain; a bucket whose first object is delete-marked, or
that holds an object claiming another's records, fails each pass."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.core import audit_keys, leases, org_registry, pg, replica_shape
from server.core import governance_journal as journal
from server.core import governance_journal_store as journal_store
from server.core.governance_fields import OUTBOX_MIGRATION
from server.core.governance_journal_store import Pending
from server.core.store import governance_outbox as outbox
from server.settings import settings
from server.workers import governance_journal_drainer as drainer
from server.workers import pass_context
from tests.fixtures.governance import (
    AuditKeyRing,
    JournalPg,
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    outbox_row,
)

HOLD = timedelta(seconds=30)


class FakeOutbox:
    """The outbox rows the drainer's statements read, with the store's clock."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.now = datetime.now(UTC)
        self.dropped: list[date] = []
        self.calls: list[str] = []
        self.fenced: set[str] = set()  # the orgs a move fences now

    def add(self, committed_at: datetime, **kw: Any) -> dict[str, Any]:
        row = outbox_row(committed_at, **kw)
        self.rows.append(row)
        return row

    def _sorted(self) -> list[dict[str, Any]]:
        return sorted(self.rows, key=lambda r: (r["committed_at"], r["record_id"]))

    async def read_since(self, from_t: datetime, after: Any, limit: int, **_: Any) -> list[Any]:
        self.calls.append("read_since")
        return [
            dict(r)
            for r in self._sorted()
            if r["committed_at"] >= from_t and (r["committed_at"], r["record_id"]) > after
        ][:limit]

    def _window(self, a: datetime, b: datetime) -> list[dict[str, Any]]:
        return [r for r in self._sorted() if a <= r["committed_at"] < b]

    async def window_count(self, a: datetime, b: datetime, **_: Any) -> int:
        self.calls.append("window_count")
        return len(self._window(a, b))

    async def window_ids(
        self, a: datetime, b: datetime, after: Any, limit: int, **_: Any
    ) -> list[Any]:
        self.calls.append("window_ids")
        found = [
            (r["record_id"], r["committed_at"])
            for r in self._window(a, b)
            if (r["committed_at"], r["record_id"]) > after
        ]
        return found[:limit]

    async def rows_by_id(self, a: datetime, b: datetime, ids: list[str], **_: Any) -> list[Any]:
        return [dict(r) for r in self._window(a, b) if r["record_id"] in ids]

    async def oldest_day(self, **_: Any) -> date | None:
        days = (r["committed_at"].date() for r in self.rows if r["org"] not in self.fenced)
        return min(days, default=None)

    async def day_ids(
        self, day: date, after: str, limit: int, *, fenced: Any = (), **_: Any
    ) -> list[Any]:
        found = sorted(
            (r["record_id"], r["committed_at"])
            for r in self.rows
            if r["committed_at"].date() == day and r["record_id"] > after and r["org"] not in fenced
        )
        return found[:limit]

    async def delete_journalled(self, day: date, fenced: list[str]) -> None:
        self.dropped.append(day)
        left_out = self.fenced | set(fenced)
        self.rows = [
            r for r in self.rows if r["committed_at"].date() != day or r["org"] in left_out
        ]

    async def drop_day(self, day: date, **_: Any) -> None:
        self.dropped.append(day)
        self.rows = [r for r in self.rows if r["committed_at"].date() != day]

    async def undrained(self, watermark: datetime, **_: Any) -> tuple[int, datetime | None]:
        after = [r["committed_at"] for r in self.rows if r["committed_at"] > watermark]
        return len(after), min(after, default=None)

    async def store_now(self, **_: Any) -> datetime:
        return self.now

    async def replica_delay(self, **_: Any) -> float:
        return 0.0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in (
            "read_since",
            "window_count",
            "window_ids",
            "rows_by_id",
            "oldest_day",
            "day_ids",
            "drop_day",
            "delete_journalled",
            "undrained",
            "store_now",
            "replica_delay",
        ):
            monkeypatch.setattr(outbox, name, getattr(self, name))


class Env:
    def __init__(self, ring: AuditKeyRing, st: MemoryJournalStore, box: FakeOutbox) -> None:
        self.ring, self.st, self.box = ring, st, box
        self.counts: dict[str, int] = {}
        self.failures: list[str] = []  # the legs a pass noted as failed
        self.held: set[str] = set()

    def run(self) -> dict[str, int]:
        self.counts, self.failures = {}, []
        asyncio.run(drainer.run_pass())
        return self.counts

    def records(
        self, st: journal_store.JournalStore | None = None
    ) -> list[journal_store.StoredRecord]:
        async def go() -> list[journal_store.StoredRecord]:
            return [r async for r in (st or self.st).read()]

        return asyncio.run(go())

    def journalled(self) -> list[str]:
        return [r.record_id for r in self.records() if r.kind not in journal_store.CONTROL_KINDS]


@pytest.fixture
def patched_fleet_at(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[int, bool]], None]:
    """`machines.fleet_at` answering per migration, with no heartbeat read: call it with
    `{MIGRATION: True}` to have every live replica run it. A migration not named answers
    False, as an older fleet does."""
    from server.auth import machines

    answers: dict[int, bool] = {}

    async def fleet_at(_ch: object, migration: int) -> bool:
        return answers.get(migration, False)

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return answers.update


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, patched_fleet_at: Callable[..., Any]) -> Iterator[Env]:
    ring = journal_env(monkeypatch)
    st, box = MemoryJournalStore(), FakeOutbox()
    box.install(monkeypatch)
    e = Env(ring, st, box)
    patched_fleet_at({OUTBOX_MIGRATION: True})

    @contextlib.asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[None]:
        if name in e.held:
            raise leases.LeaseBusy(name)
        e.held.add(name)
        try:
            yield
        finally:
            e.held.discard(name)

    async def shape(_ch: Any) -> replica_shape.ReplicaShape:
        return replica_shape.ReplicaShape("single_server", 1, 1)

    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(replica_shape, "read_shape", shape)
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **k: e.st)
    monkeypatch.setattr(journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(drainer, "get_client", lambda: object())
    monkeypatch.setattr(pg, "write_margin", lambda: HOLD)
    monkeypatch.setattr(pass_context, "public_counts", lambda **c: e.counts.update(c))
    monkeypatch.setattr(pass_context, "note_failure", lambda _e, what="": e.failures.append(what))
    drainer._reset_for_tests()
    yield e
    drainer._reset_for_tests()


def test_no_store_reads_nothing(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **k: None)
    assert env.run() == {"configured": 0}
    assert env.box.calls == []


def test_the_genesis_waits_for_the_fleet_and_takes_the_outbox_clock(
    env: Env, patched_fleet_at: Callable[..., Any]
) -> None:
    patched_fleet_at({OUTBOX_MIGRATION: False})
    assert env.run()["genesis_waiting"] == 1
    assert env.st.objects == {}

    patched_fleet_at({OUTBOX_MIGRATION: True})
    env.box.now = datetime(2026, 3, 1, 9, 58, tzinfo=UTC)
    env.run()
    genesis = env.records()[0]
    body = journal_store.control_body(genesis)
    assert genesis.kind == "genesis"
    assert body["coverage_start"] == "2026-03-01T09:58:00.000000Z"
    assert body["outbox_migration"] == OUTBOX_MIGRATION
    assert body["current_kid"] == "ak-1"
    assert body["previous_store"] is None  # no other store this deployment can open


def test_rows_land_once_in_commit_order_across_passes(env: Env) -> None:
    now = datetime.now(UTC)
    first = [env.box.add(now - timedelta(seconds=s)) for s in (50, 40, 20)]
    env.run()
    late = env.box.add(now - timedelta(seconds=25))  # inside the hold window
    newer = env.box.add(now - timedelta(seconds=5))
    env.run()
    env.run()
    ordered = sorted(first, key=lambda r: r["committed_at"])
    assert env.journalled() == [r["record_id"] for r in ordered] + [
        late["record_id"],
        newer["record_id"],
    ]
    assert asyncio.run(journal_store.verify_range(env.st)).ok


def test_a_straggler_past_the_hold_is_found_by_the_window_count(env: Env) -> None:
    now = datetime.now(UTC)
    env.box.add(now - timedelta(seconds=1))
    env.run()
    env.box.calls.clear()
    env.run()
    assert "window_ids" not in env.box.calls  # the counts agree: no id is read

    straggler = env.box.add(drainer.state().watermark - 3 * HOLD)
    env.st.requests.clear()
    counts = env.run()
    assert straggler["record_id"] in env.journalled()
    assert counts["stragglers"] == 1
    assert drainer.state().stragglers_total == 1
    assert counts["oldest_undrained_seconds"] >= int(3 * HOLD.total_seconds())
    # One existence check of its marker, before it was appended: the id found absent is
    # not asked about again.
    marker = f"id/{straggler['record_id']}"
    assert env.st.requests.count(("head", marker)) == 1


def test_an_outage_keeps_every_row_and_each_lands_once_on_return(env: Env) -> None:
    now = datetime.now(UTC)
    env.box.add(now - timedelta(minutes=5))
    env.run()
    env.st.down = True
    rows = [env.box.add(now - timedelta(seconds=90 - i)) for i in range(3)]
    counts = env.run()
    assert (counts["undrained"], counts["store_fault"], counts["store_failed"]) == (3, 0, 1)
    assert counts["oldest_undrained_seconds"] >= 87
    assert drainer.state().store_error.startswith("bucket unreachable")
    env.run()
    assert env.box.dropped == []

    env.st.down = False
    env.run()
    env.run()
    ids = env.journalled()
    assert all(ids.count(r["record_id"]) == 1 for r in rows)
    assert len(ids) == len(set(ids)) == 4


def test_a_day_past_the_keep_period_drops_only_once_the_journal_holds_it(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(drainer, "DROP_CHECKS_PER_PASS", 1)
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    held = env.box.add(old, record_id="00000000-0000-4000-8000-000000000001")
    env.box.add(now - timedelta(seconds=2))
    env.run()  # appends both and checks the old day's first id
    assert env.box.dropped == []
    # A row of the old day that shows up only now, far behind the watermark and the
    # straggler window: the day's check finds it and appends it first.
    missed = env.box.add(
        old + timedelta(seconds=1), record_id="00000000-0000-4000-8000-000000000002"
    )
    env.run()
    assert env.box.dropped == []
    assert missed["record_id"] in env.journalled()
    env.run()
    assert env.box.dropped == [old.date()]
    ids = env.journalled()
    assert held["record_id"] in ids and ids.count(missed["record_id"]) == 1


def test_a_postgres_day_delete_leaves_out_every_org_its_check_left_out(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete of a Postgres outbox day leaves out only the orgs a move fences
    at delete time: an org fenced while the check read the day, held again before the
    delete, would lose its rows of the day unchecked, an unjournalled one with them."""

    async def fenced() -> list[str]:
        return sorted(env.box.fenced)

    monkeypatch.setattr(journal, "outbox_store", lambda: "postgres")
    monkeypatch.setattr(org_registry, "pg_fenced", fenced)
    monkeypatch.setattr(drainer, "DROP_CHECKS_PER_PASS", 1)
    now = datetime.now(UTC)
    env.box.add(now - timedelta(seconds=2))
    env.run()
    # Two rows of an old day the watermark passed long ago, so only the day's check reads
    # them; `x` sorts first and is moving when the check begins.
    old = now - timedelta(days=9)
    moving = env.box.add(old, record_id="00000000-0000-4000-8000-000000000001")
    moving["org"] = "x"
    other = env.box.add(old, record_id="00000000-0000-4000-8000-000000000002")
    env.box.fenced = {"x"}
    env.run()  # checks the day's first id it reads, the other org's
    env.box.fenced = set()  # the move ends with `x` held again
    env.run()  # no id past it: the day's delete
    assert env.box.dropped == [old.date()]
    assert moving in env.box.rows and other not in env.box.rows
    assert moving["record_id"] not in env.journalled()
    # The next check reads the row its org's move kept, and journals it before the delete.
    env.run()
    env.run()
    assert env.box.dropped == [old.date(), old.date()] and moving not in env.box.rows
    assert moving["record_id"] in env.journalled()


def test_an_outage_freezes_the_watermark_so_nothing_undrained_is_dropped(env: Env) -> None:
    now = datetime.now(UTC)
    env.st.down = True
    env.box.add(now - timedelta(days=9))
    for _ in range(3):
        env.run()
    assert env.box.dropped == []
    assert drainer.state().watermark == drainer.START


def test_a_new_audit_key_appends_one_rotation_signed_by_both(env: Env) -> None:
    env.run()
    env.ring.add("ak-2")
    env.run()
    env.run()
    rotations = [r for r in env.records() if r.kind == "rotation"]
    assert len(rotations) == 1
    signers = journal_store.parse_note(rotations[0].note.decode()).signers
    assert signers == tuple(
        audit_keys.key_hash(env.ring.keys[k].public_key) for k in ("ak-1", "ak-2")
    )
    assert asyncio.run(env.st.key_history()).current_kid() == "ak-2"


def test_a_migration_the_fleet_reaches_appends_one_coverage_record(
    env: Env, patched_fleet_at: Callable[..., Any]
) -> None:
    steps = drainer.coverage_steps(OUTBOX_MIGRATION)
    assert steps, "a governed field added after the outbox migration"
    since = min(steps)
    env.run()
    assert not [r for r in env.records() if r.kind == "coverage"]
    patched_fleet_at({since: True})
    env.run()
    env.run()
    covered = [r for r in env.records() if r.kind == "coverage"]
    assert len(covered) == 1
    assert journal_store.control_body(covered[0])["since"] == since


def test_two_drainers_on_one_bucket_keep_one_chain(env: Env) -> None:
    now = datetime.now(UTC)
    other = env.st.twin()
    stores = [env.st, other]
    states = [drainer._State(), drainer._State()]
    for i in range(6):
        for _ in range(3):
            env.box.add(now - timedelta(seconds=40 - i))
        which = i % 2
        env.st = stores[which]
        drainer._STATE = states[which]
        env.run()
    ids = env.journalled()
    assert len(ids) == len(set(ids)) == 18
    assert asyncio.run(journal_store.verify_range(env.st.twin(read_only=True))).ok


def test_a_writer_killed_before_its_markers_is_repaired_by_the_next_holder(env: Env) -> None:
    now = datetime.now(UTC)
    env.run()
    row = env.box.add(now - timedelta(seconds=1))
    env.st.crash_after = "seq/"
    with pytest.raises(RuntimeError, match="killed"):
        env.run()
    assert f"id/{row['record_id']}" not in env.st.objects
    env.st = env.st.twin()
    drainer._reset_for_tests()
    env.run()
    assert f"id/{row['record_id']}" in env.st.objects
    assert env.journalled().count(row["record_id"]) == 1


class _RecordingCH:
    """Every ClickHouse statement the outbox reads send, answered empty."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def _record(self, sql: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.sent.append(f"{sql} {args!r} {kwargs!r}")

    async def query_all(self, sql: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self._record(sql, args, kwargs)
        return []

    async def query_one(self, sql: str, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        self._record(sql, args, kwargs)
        return {"now": datetime.now(UTC)} if "now" in sql.lower() else None


def test_no_outbox_read_asks_for_sequential_consistency() -> None:
    # The hold-back, not sequential consistency, covers a row a replica shows late: with
    # parallel quorum inserts that setting promises no visibility.
    ch: Any = _RecordingCH()
    t = datetime(2026, 3, 1, tzinfo=UTC)

    async def go() -> None:
        await outbox.read_since(t, (t, outbox.FIRST_ID), 10, in_pg=False, ch=ch)
        await outbox.window_count(t, t + HOLD, in_pg=False, ch=ch)
        await outbox.window_ids(t, t + HOLD, (t, outbox.FIRST_ID), 10, in_pg=False, ch=ch)
        await outbox.rows_by_id(t, t + HOLD, [outbox.FIRST_ID], in_pg=False, ch=ch)
        await outbox.oldest_day(in_pg=False, ch=ch)
        await outbox.day_ids(t.date(), outbox.FIRST_ID, 10, in_pg=False, ch=ch)
        await outbox.undrained(t, in_pg=False, ch=ch)
        await outbox.store_now(in_pg=False, ch=ch)
        await outbox.replica_delay(ch=ch)

    asyncio.run(go())
    assert len(ch.sent) == 9
    assert not [s for s in ch.sent if "sequential_consistency" in s]


def test_a_key_made_before_the_genesis_that_signs_later_gets_its_rotation(env: Env) -> None:
    """Fails when the genesis names a key a rotation made that does not sign yet: once it
    activates, the drainer finds it named and appends no rotation, and keeps signing under
    the retired key until its private part is blanked."""
    env.ring.add("ak-2", activate=False)
    env.run()
    genesis = journal_store.control_body(env.records()[0])
    assert [k["kid"] for k in genesis["keys"]] == ["ak-1"]
    env.ring.active_kid = "ak-2"
    env.run()
    env.run()
    rotations = [r for r in env.records() if r.kind == "rotation"]
    assert len(rotations) == 1
    assert journal_store.control_body(rotations[0])["kid"] == "ak-2"
    assert asyncio.run(env.st.key_history()).current_kid() == "ak-2"


@pytest.mark.parametrize("previous", ["postgres", "bucket"])
def test_a_genesis_after_a_change_of_store_names_the_previous_store_and_its_head(
    env: Env, monkeypatch: pytest.MonkeyPatch, previous: journal_store.StoreKind
) -> None:
    """Fails when the journal of a store configured in place of another starts with no link
    to that store's chain: a restore to a point before the change could then read none of
    the changes journalled before it. While that store does not answer, no genesis is
    appended, since it is appended once."""
    db = JournalPg()
    db.install(monkeypatch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "document_object_store", "s3")
    # The store written before the change, the one written now, the previous one as the
    # drainer reads it, and what serves that read.
    writer: journal_store.JournalStore
    now: journal_store.JournalStore
    before: journal_store.JournalStore
    source: JournalPg | MemoryJournalStore
    if previous == "postgres":
        writer, now, source = journal_store.PostgresStore(), env.st, db
        before = journal_store.PostgresStore(read_only=True)
    else:
        bucket = MemoryJournalStore()
        writer, now = bucket, journal_store.PostgresStore()
        before = source = bucket.twin(read_only=True)
    monkeypatch.setattr(
        journal_store, "open_store", lambda kind=None, **_: before if kind == previous else now
    )
    asyncio.run(writer.append([genesis_pending(env.ring, store=previous)]))
    asyncio.run(writer.append([Pending.from_row(outbox_row(datetime.now(UTC)))]))
    source.down = True
    assert env.run()["store_failed"] == 1
    assert env.records(now) == []
    assert f"the previous journal store ({before.shown}) was not read" in (
        drainer.state().store_error
    )

    source.down = False
    env.run()
    head = asyncio.run(before.head())
    assert head is not None
    assert journal_store.control_body(env.records(now)[0])["previous_store"] == {
        "store": previous,
        "seq": 2,
        "record_hash": base64.b64encode(head.record_hash).decode(),
    }


def test_an_audit_key_with_no_private_part_is_named_and_stops_no_later_pass(env: Env) -> None:
    env.run()
    env.ring.add("ak-2")
    env.ring.gone.add("ak-1")  # blanked before the journal recorded the rotation
    counts = env.run()
    assert (counts["audit_key_gone"], counts["store_fault"]) == (1, 0)
    assert "ak-1" in drainer.state().store_error
    env.ring.gone.clear()  # restored from a backup
    counts = env.run()
    assert counts.get("audit_key_gone", 0) == 0
    assert [r.kind for r in env.records()].count("rotation") == 1


def test_no_reading_while_the_genesis_waits_or_another_process_holds_the_lease(
    env: Env, patched_fleet_at: Callable[..., Any]
) -> None:
    """Fails when the gauges report the age of the oldest outbox row while nothing may
    drain yet, or keep this process's last readings once another holds the lease."""
    env.box.add(datetime.now(UTC) - timedelta(days=3))
    patched_fleet_at({OUTBOX_MIGRATION: False})
    counts = env.run()
    assert "oldest_undrained_seconds" not in counts and not drainer.state().measured

    patched_fleet_at({OUTBOX_MIGRATION: True})
    env.run()
    assert drainer.state().measured
    env.held.add(drainer.LEASE)
    env.run()
    assert not drainer.state().measured


@pytest.mark.parametrize("failure", ["store-down", "fleet-unread"])
def test_a_pass_that_fails_while_the_genesis_waits_reports_no_reading(
    env: Env,
    patched_fleet_at: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Fails when a pass that fails while the genesis waits for the fleet measures the
    outbox from the empty journal's start: it would declare the age of every row kept
    since the outbox migration, for the age alert and the health check to fire on. A
    genesis the fleet allows and the store refuses still measures, as a failed store."""
    from server.auth import machines

    env.box.add(datetime.now(UTC) - timedelta(days=3))
    patched_fleet_at({OUTBOX_MIGRATION: False})
    assert env.run()["genesis_waiting"] == 1
    fleet_at = machines.fleet_at
    if failure == "store-down":
        env.st.down = True
    else:

        async def unread(_ch: object, _migration: int) -> bool:
            raise ConnectionError("the heartbeats did not read")

        monkeypatch.setattr(machines, "fleet_at", unread)
    with contextlib.suppress(ConnectionError):
        env.run()
    assert env.counts["genesis_waiting"] == 1 and not drainer.state().measured
    assert "oldest_undrained_seconds" not in env.counts

    env.st.down = False
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    patched_fleet_at({OUTBOX_MIGRATION: True})
    put = MemoryJournalStore._put

    async def no_object_lock(
        self: MemoryJournalStore, key: str, data: bytes, *, locked: bool
    ) -> bool:
        if locked:
            raise journal_store.JournalUnavailable("bucket refused the write (InvalidRequest)")
        return await put(self, key, data, locked=locked)

    monkeypatch.setattr(MemoryJournalStore, "_put", no_object_lock)
    counts = env.run()
    assert (counts["store_failed"], counts["store_fault"]) == (1, 0)
    assert "genesis_waiting" not in counts
    assert counts["oldest_undrained_seconds"] >= 3 * 86_400


def _as_another_process(env: Env) -> None:
    """One pass of another process's drainer, on its own state and store over the bucket."""
    mine, st = drainer._STATE, env.st
    drainer._STATE, env.st = drainer._State(), env.st.twin()
    try:
        env.run()
    finally:
        drainer._STATE, env.st = mine, st


def test_a_genesis_another_process_appended_ends_the_wait_a_failed_pass_declares(
    env: Env, patched_fleet_at: Callable[..., Any]
) -> None:
    """Fails when a process keeps the genesis wait it saw before another process held the
    lease: once that one appended the genesis, a pass of this one that the store fails
    would declare the wait and no reading, and the age alert would have no series from it
    for the length of the outage."""
    env.box.add(datetime.now(UTC) - timedelta(days=3))
    patched_fleet_at({OUTBOX_MIGRATION: False})
    assert env.run()["genesis_waiting"] == 1
    env.held.add(drainer.LEASE)
    assert env.run() == {}
    env.held.discard(drainer.LEASE)
    patched_fleet_at({OUTBOX_MIGRATION: True})
    _as_another_process(env)
    assert env.records(env.st.twin(read_only=True))[0].kind == "genesis"

    env.st.down = True
    counts = env.run()
    assert counts["store_failed"] == 1 and "genesis_waiting" not in counts
    # Measured from when this process held the lease again: the other one drained the rest.
    assert drainer.state().measured and counts["undrained"] == 0


class _WorkersLease:
    """`leader.current()` as the drain gauges read it: fresh while the workers run here."""

    def __init__(self) -> None:
        self.running = True

    def fresh(self) -> bool:
        return self.running


def _drain_gauges() -> dict[str, Callable[[Any], list[Any]]]:
    """The governance journal gauges' callbacks, by name."""
    from server.observability import metrics_gauges

    found: dict[str, Callable[[Any], list[Any]]] = {}

    class Meter:
        def create_observable_gauge(self, *, name: str, callbacks: Any, **_: Any) -> None:
            found[name] = callbacks[0]

        create_observable_counter = create_observable_gauge

    metrics_gauges._register_governance_journal_gauges(Meter())
    return found


def test_a_process_whose_workers_stopped_reports_nothing_and_takes_the_lease_over(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a process whose workers lease went stale keeps exporting its last outbox
    reading, which another process's drain never clears, or when its first pass once its
    workers start again keeps the head and the watermark it left: it would check again each
    row the other process journalled meanwhile, and count them as waiting."""
    from unittest.mock import AsyncMock

    from server.workers import leader, status_store, supervisor
    from server.workers.registry import WorkerSpec

    assert supervisor.JOURNAL_DRAINER == drainer.WORKER
    lease = _WorkersLease()
    monkeypatch.setattr(leader, "current", lambda: lease)
    monkeypatch.setattr(status_store, "drain", AsyncMock())
    age = _drain_gauges()["loom.governance.outbox_oldest_undrained_seconds"]
    now = datetime.now(UTC)
    env.box.add(now - timedelta(seconds=2000))
    env.run()
    assert len(age(None)) == 1

    lease.running = False  # the workers lease went stale
    assert age(None) == []

    async def loop() -> None:  # the drainer's supervised loop, between two passes
        await asyncio.Event().wait()

    async def stop() -> None:
        spec = WorkerSpec(drainer.WORKER, 5, AsyncMock())
        sup = supervisor.WorkerSupervisor()
        sup._workers = [spec]
        sup._tasks = [asyncio.create_task(loop(), name=supervisor._task_name(spec))]
        await sup.stop_all(drain_timeout_s=1)

    asyncio.run(stop())
    theirs = [env.box.add(now - timedelta(seconds=s)) for s in (1000, 999, 5)]
    _as_another_process(env)

    lease.running = True  # the workers start here again
    assert age(None) == []  # no reading before this process's first pass
    read: list[str] = []
    read_since = outbox.read_since

    async def reading(*args: Any, **kwargs: Any) -> list[Any]:
        rows = await read_since(*args, **kwargs)
        read.extend(r["record_id"] for r in rows)
        return rows

    monkeypatch.setattr(outbox, "read_since", reading)
    env.run()
    # From the journal's watermark less the hold: the rows journalled before it are not read.
    assert read == [theirs[-1]["record_id"]]
    assert [o.value for o in age(None)] == [0]


def test_a_pass_whose_outbox_read_fails_notes_it_on_its_row(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that drained and could not read the outbox for its gauges records
    no failed leg: its row would show a pass with no error while the health check names
    the drainer's last error as the cause of a missing reading."""
    env.run()  # the genesis
    env.box.add(datetime.now(UTC) - timedelta(seconds=1))

    async def unreachable(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the outbox store is unreachable")

    monkeypatch.setattr(outbox, "undrained", unreachable)
    counts = env.run()
    assert counts["appended"] == 1 and "oldest_undrained_seconds" not in counts
    assert env.failures == ["governance outbox"]


def test_a_first_pass_on_a_store_that_is_down_measures_from_when_it_held_the_lease(
    env: Env,
) -> None:
    """Fails when a process that never read the journal's watermark reports the age of the
    outbox's oldest row, which a previous holder may have drained days ago."""
    now = datetime.now(UTC)
    env.box.add(now - timedelta(days=3))
    env.st.down = True
    counts = env.run()
    assert counts["oldest_undrained_seconds"] == 0
    env.box.add(now + timedelta(seconds=1))
    counts = env.run()
    assert counts["undrained"] == 1 and counts["oldest_undrained_seconds"] < 60


def test_a_take_over_after_a_straggler_keeps_the_latest_watermark(env: Env) -> None:
    """Fails when a take-over reads its watermark from the head record alone: a straggler
    appended last would take it back past rows already journalled."""
    now = datetime.now(UTC)
    env.box.add(now - timedelta(seconds=40))
    newest = env.box.add(now - timedelta(seconds=1))
    env.run()
    straggler = env.box.add(drainer.state().watermark - 3 * HOLD)
    env.run()
    assert env.records()[-1].record_id == straggler["record_id"]
    drainer._reset_for_tests()
    counts = env.run()
    assert drainer.state().watermark == newest["committed_at"]
    assert counts["undrained"] == 0 and counts["oldest_undrained_seconds"] == 0


def test_rows_another_writer_appended_meanwhile_are_not_counted(env: Env) -> None:
    """Fails when an append that found every row appended by another writer since its
    `holds` read counts them, with their lag, as its own."""
    now = datetime.now(UTC)
    env.run()
    rows = [env.box.add(now - timedelta(seconds=s)) for s in (3, 2)]
    pending = [journal_store.Pending.from_row(r) for r in rows]
    other = env.st.twin()

    async def race() -> drainer._Out:
        assert await env.st.holds([p.record_id for p in pending]) == set()
        await other.head()
        await other.append(pending)
        out = drainer._Out()
        assert await drainer._append(env.st, pending, out) == []
        return out

    out = asyncio.run(race())
    assert (out.appended, out.lag_seconds) == (0, 0)
    ids = [r.record_id for r in env.records(env.st.twin(read_only=True))]
    assert ids.count(rows[0]["record_id"]) == 1


def test_rows_another_writer_appended_are_not_appended_by_a_later_call_of_the_same_read(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an append split into several calls over one `holds` read takes the rows
    of its later calls as absent after its first call read them in another writer's
    object: those calls would append them a second time, into the locked journal."""
    monkeypatch.setattr(drainer, "APPEND_BATCH", 1)
    now = datetime.now(UTC)
    env.run()
    rows = [env.box.add(now - timedelta(seconds=s)) for s in (3, 2, 1)]
    pending = [journal_store.Pending.from_row(r) for r in rows]
    other = env.st.twin()

    async def race() -> None:
        assert await env.st.holds([p.record_id for p in pending]) == set()
        await other.head()
        await other.append(pending)
        assert await drainer._append(env.st, pending, drainer._Out()) == []

    asyncio.run(race())
    ids = [r.record_id for r in env.records(env.st.twin(read_only=True))]
    assert all(ids.count(r["record_id"]) == 1 for r in rows), ids


def test_an_object_whose_answer_was_lost_gets_its_markers(env: Env) -> None:
    """Fails when an append whose create-if-absent write landed but answered a failure
    (the client retried, and the retry was refused) leaves its records unmarked: `holds`
    then answers them absent, and the day check appends them a second time."""
    now = datetime.now(UTC)
    env.run()
    old = env.box.add(now - timedelta(days=9))
    put = env.st._put
    lost = {"armed": True}

    async def landed_then_refused(key: str, data: bytes, *, locked: bool) -> bool:
        wrote = await put(key, data, locked=locked)
        if key.startswith("seq/") and lost["armed"]:
            lost["armed"] = False
            return False
        return wrote

    env.st._put = landed_then_refused  # type: ignore[method-assign]
    env.box.add(now - timedelta(seconds=1))
    env.run()
    assert f"id/{old['record_id']}" in env.st.objects
    for _ in range(3):
        env.run()
    assert env.box.dropped == [old["committed_at"].date()]
    assert env.journalled().count(old["record_id"]) == 1


def test_a_pass_past_its_budget_leaves_the_straggler_and_day_checks(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    env.run()
    monkeypatch.setattr(drainer, "BUCKET_PASS_ROWS", 2)
    monkeypatch.setattr(drainer, "PASS_BUDGET_S", -1.0)
    for s in (5, 4, 3, 2, 1):
        env.box.add(now - timedelta(seconds=s))
    env.box.calls.clear()
    env.run()
    assert env.box.calls.count("read_since") == 1
    assert "window_count" not in env.box.calls
    assert len(env.journalled()) == 2


def test_the_straggler_window_is_read_page_by_page(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    env.box.add(now - timedelta(seconds=1))
    env.run()
    monkeypatch.setattr(drainer, "BUCKET_PASS_ROWS", 2)
    late = [
        env.box.add(drainer.state().watermark - 3 * HOLD - timedelta(seconds=s)) for s in range(5)
    ]
    env.box.calls.clear()
    counts = env.run()
    assert counts["stragglers"] == 5
    assert env.box.calls.count("window_ids") == 3
    assert all(env.journalled().count(r["record_id"]) == 1 for r in late)


def test_a_day_whose_rows_read_comes_back_short_stays_until_each_is_journalled(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the day check drops a day once its page of ids is past, though the read
    of the rows the journal lacked missed one: that row would leave the outbox unjournalled."""
    now = datetime.now(UTC)
    env.box.add(now - timedelta(seconds=2))
    env.run()
    old = now - timedelta(days=9)
    rows = [
        env.box.add(old + timedelta(seconds=i), record_id=f"00000000-0000-4000-8000-00000000000{i}")
        for i in (1, 2)
    ]
    read = env.box.rows_by_id

    async def one_short(a: datetime, b: datetime, ids: list[str], **kw: Any) -> list[Any]:
        return (await read(a, b, ids, **kw))[:-1]

    monkeypatch.setattr(outbox, "rows_by_id", one_short)
    env.run()
    assert env.box.dropped == []
    assert [r["record_id"] in env.journalled() for r in rows] == [True, False]

    monkeypatch.setattr(outbox, "rows_by_id", read)
    env.run()
    assert env.box.dropped == [old.date()]
    assert all(env.journalled().count(r["record_id"]) == 1 for r in rows)


def test_a_control_record_leaves_the_straggler_count_alone(env: Env) -> None:
    """Fails when an appended rotation or coverage record counts as a seen outbox row: once
    the watermark passes its time by a hold-back, every pass would read the straggler
    window's ids for a row that is not there."""
    now = datetime.now(UTC)
    env.box.add(now - 10 * HOLD)
    env.run()
    env.ring.add("ak-2")
    env.run()  # a rotation, stamped with the watermark
    env.box.add(now - timedelta(seconds=1))
    env.box.calls.clear()
    env.run()
    assert "window_count" in env.box.calls and "window_ids" not in env.box.calls


def test_a_removal_recorded_again_leaves_the_straggler_count_balanced(env: Env) -> None:
    """Fails when the rows a pass has seen are keyed by record id alone: a removal recorded
    again is a second outbox row with that id and its own time, so the window count would
    stay one above them and every pass read the window's ids for a row already journalled."""
    now = datetime.now(UTC)
    first = env.box.add(now - 5 * HOLD)
    env.box.add(now - 4 * HOLD, record_id=first["record_id"])
    env.run()
    env.box.add(now - timedelta(seconds=1))
    env.box.calls.clear()
    env.run()
    assert "window_count" in env.box.calls and "window_ids" not in env.box.calls
    assert env.journalled().count(first["record_id"]) == 1


def test_a_pass_that_fails_on_an_outbox_read_reports_no_stale_age(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that raised keeps the last good pass's readings: the gauges would
    export a frozen age, and `LoomGovernanceJournalFailing` stay quiet while rows wait."""
    env.box.add(datetime.now(UTC) - timedelta(seconds=1))
    env.run()
    assert drainer.state().measured

    async def unreachable(*_: Any, **__: Any) -> list[Any]:
        raise ConnectionError("the outbox store is unreachable")

    monkeypatch.setattr(outbox, "read_since", unreachable)
    monkeypatch.setattr(outbox, "undrained", unreachable)
    with pytest.raises(ConnectionError):
        env.run()
    assert not drainer.state().measured
    assert env.counts == {"configured": 1}


def test_a_store_outage_with_an_unread_outbox_reports_no_stale_age(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass the store failed keeps the last good pass's readings once its own
    outbox read fails too: the gauges and the health check would read a frozen age, and
    the age alert could not fire from it."""
    env.box.add(datetime.now(UTC) - timedelta(seconds=1))
    env.run()
    assert drainer.state().measured

    async def unreachable(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the outbox store is unreachable")

    env.st.down = True
    monkeypatch.setattr(outbox, "undrained", unreachable)
    counts = env.run()
    assert not drainer.state().measured
    assert counts == {"configured": 1, "audit_key_gone": 0, "store_fault": 0, "store_failed": 1}


def test_a_failure_every_pass_repeats_still_measures_the_outbox(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that raises something other than a store error reports no reading:
    a row that fails every pass would wait with no series for `LoomGovernanceJournalFailing`
    to fire on."""
    env.box.add(datetime.now(UTC) - timedelta(seconds=90))

    def malformed(_row: Any) -> journal_store.Pending:
        raise ValueError("a malformed outbox row")

    monkeypatch.setattr(journal_store.Pending, "from_row", malformed)
    for _ in range(2):
        with pytest.raises(ValueError):
            env.run()
        state = drainer.state()
        assert state.measured and not state.held
        assert state.undrained == 1 and state.oldest_undrained_seconds >= 90
        # Declared, so the health check reads the wait of a drainer that runs.
        assert (env.counts["configured"], env.counts["undrained"]) == (1, 1)
        assert env.counts["oldest_undrained_seconds"] >= 90


@pytest.mark.parametrize(
    "failure",
    [leases.LeaseUnavailable("the lease store did not answer"), leases.LeaseLost("lost")],
    ids=["lease-unread", "lease-lost"],
)
def test_a_pass_that_fails_without_the_lease_reports_no_reading(
    env: Env, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Fails when a pass that could not take the lease, or lost it, measures the outbox
    from its own watermark: another holder may have drained the rows it would count, and
    the age alert would fire on them."""
    env.box.add(datetime.now(UTC) - timedelta(seconds=90))
    taking = failure if isinstance(failure, leases.LeaseUnavailable) else None

    @contextlib.asynccontextmanager
    async def lease(_name: str, **_: Any) -> AsyncIterator[None]:
        if taking is not None:
            raise taking
        yield
        raise failure

    monkeypatch.setattr(leases, "cluster_lease", lease)
    with pytest.raises(type(failure)):
        env.run()
    assert not drainer.state().measured


def test_a_journal_whose_first_object_is_delete_marked_fails_every_pass(env: Env) -> None:
    """Fails when a take-over reads a journal whose first object is under a delete marker
    as empty: its genesis is held, so none is appended, and every pass would report no
    reading while rows wait."""
    now = datetime.now(UTC)
    env.run()
    rows = [env.box.add(now - timedelta(seconds=s)) for s in (90, 80)]
    env.run()
    env.st.delete(f"seq/{1:020d}")
    env.st = env.st.twin()
    drainer._reset_for_tests()
    for _ in range(2):
        counts = env.run()
        assert "no record of it reads" in drainer.state().store_error
        assert (counts["store_fault"], counts["audit_key_gone"]) == (1, 0)
        assert drainer.state().measured
        assert counts["undrained"] == len(rows) and counts["oldest_undrained_seconds"] >= 80
    assert f"seq/{2:020d}" in env.st.objects and f"seq/{3:020d}" not in env.st.objects


def test_an_object_whose_header_claims_records_another_holds_stops_the_drain(env: Env) -> None:
    """Fails when the drainer takes an object written once after its head at its header's
    word: its seq would fork the chain after a copied note, and its committed-max would set
    a watermark past every row still to come."""
    now = datetime.now(UTC)
    env.run()  # object 1: the genesis
    for count, back in ((5, 100), (4, 90)):  # objects 2 and 3: records 2 to 6, 7 to 10
        for i in range(count):
            env.box.add(now - timedelta(seconds=back - i))
        env.run()
    third = env.st.objects[f"seq/{3:020d}"].decode().partition("\n\n")[2]
    copies = journal_store.split_notes(third)[:2]
    later = now + timedelta(days=365)
    env.st.rewrite(f"seq/{4:020d}", journal_store.object_bytes(7, later, copies))
    env.box.add(now - timedelta(seconds=1))
    counts = env.run()  # the lease holder meets object 4 when it takes its number
    assert "journal object 4 does not follow" in drainer.state().store_error
    assert counts["store_fault"] == 1
    drainer.state().store_error = ""
    counts = env.run()  # the next pass takes the lease over
    assert not drainer.state().held
    assert "journal object 4 does not follow" in drainer.state().store_error
    assert counts["store_fault"] == 1
    assert drainer.state().watermark < later
    assert f"seq/{5:020d}" not in env.st.objects
