"""Drain the governance outbox into the journal store, every 5 s, under the journal lease.

A pass appends the outbox rows the journal lacks in (committed_at, record_id) order, each
once, as signed notes (`server/core/governance_journal_store.py`):

1. With no record yet, it waits until every live replica runs the outbox migration, then
   appends the genesis, whose coverage start is the outbox store's clock and which names
   the store the deployment journalled to before, with its head.
2. A new audit key gets a rotation record signed by the old key and the new one; a
   governed field whose migration every replica now runs gets a coverage record.
3. It reads the outbox from its watermark (the latest committed_at the journal holds) less
   a hold back: the longest a write may draw its time before it commits, or the outbox's
   most delayed replica. A row that shows up older than that (a straggler) is found by a
   count of the window behind the hold.
4. An outbox day leaves once it ended the longest backup interval plus 7 days ago, so a
   restore of a recent backup still finds every row it may have to journal again, behind
   the watermark, and the journal holds each of its rows: a whole ClickHouse partition, or
   one Postgres delete under the workers term. In Postgres the read of the oldest day, the
   check and the delete leave out the orgs a move fences at the cell, whose rows stay until
   the move has ended there. A store outage freezes the watermark, so no undrained row ever
   leaves.

A pass stops reading new pages once PASS_BUDGET_S has gone, and then leaves the straggler
and day checks to a later pass. Changes are served while the store is down: their rows wait
in the outbox and the pass reports their number and the oldest one's age, which
`LoomGovernanceJournalFailing` reads. The watermark comes from the journal, never a local
file, so any process can take over.
"""

from __future__ import annotations

import base64
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from typing import Any, Final

from server.auth import machines
from server.core import audit_keys, backup_groups, leases, pg, replica_shape
from server.core import governance_journal as journal
from server.core import governance_journal_store as journal_store
from server.core.ch import get_client
from server.core.governance_fields import GOVERNED_FIELDS, OUTBOX_MIGRATION
from server.core.governance_journal_store import JournalFault, JournalUnavailable, Pending
from server.core.object_store import ObjectStoreError
from server.core.store import governance_outbox as outbox
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "governance_journal_drainer"
LEASE: Final = "governance_journal_drain"
# not a setting: how long a drainer that stopped renewing the drain lease keeps another
# process out
LEASE_TTL_S: Final = 30.0
# not a setting: rows per page on Postgres; a full page reads the next one
PASS_ROWS: Final = 5_000
# Rows per page on a bucket: as many objects as one marker batch of requests writes, so a
# page's checks, objects and markers take seconds, not the pass's whole budget.
BUCKET_PASS_ROWS: Final = journal_store.NOTES_PER_OBJECT * journal_store.MARKER_BATCH
# not a setting: records per append call (one Postgres transaction)
APPEND_BATCH: Final = 500
# not a setting: record ids of the oldest droppable day checked a pass; a day with more
# is checked over several passes
DROP_CHECKS_PER_PASS: Final = 2_000
# not a setting: past it a pass reads no new page
PASS_BUDGET_S: Final = 20.0  # a pass with work left past this is marked behind
# The watermark before any record: before every outbox row.
START: Final = datetime(1970, 1, 1, tzinfo=UTC)
# How many hold-backs of committed rows the straggler check and `seen` cover.
STRAGGLER_HOLDS: Final = 10


@dataclass
class _State:
    """What this process keeps between the passes it holds the lease for."""

    # Held the lease on its previous pass, and the workers ran on since (`forget`).
    held: bool = False
    head: journal_store.Head | None = None
    watermark: datetime = START
    watermark_read: bool = False  # a take-over read the watermark from the journal
    # While the watermark is unread: when this process first held the lease without it.
    floor: datetime | None = None
    # (record id, committed_at) of each outbox row the journal holds: a removal recorded
    # again is a second ClickHouse row with the same record id and its own time.
    seen: set[tuple[str, datetime]] = field(default_factory=set)
    current_kid: str | None = None
    known_kids: set[str] = field(default_factory=set)
    genesis_migration: int | None = None
    # The genesis's last check found a replica behind the outbox migration: while the
    # journal has no head, nothing drains and no pass, a failed one included, measures.
    genesis_waiting: bool = False
    covered: set[int] = field(default_factory=set)
    replicated: bool = True  # whether the outbox may have a replica behind
    drop_after: str = outbox.FIRST_ID  # the oldest droppable day's id cursor
    drop_day: date | None = None
    # The orgs a move fenced when the Postgres check of `drop_day` began, which its reads
    # and its delete leave out: the delete removes only rows the check read.
    drop_fenced: list[str] | None = None
    # For the gauges and the pass's counts, which hold a reading only once `measured`.
    configured: bool = False
    measured: bool = False
    store_error: str = ""
    undrained: int = 0
    oldest_undrained_seconds: int = 0
    lag_seconds: int = 0
    stragglers_total: int = 0


_STATE = _State()


@dataclass
class _Out:
    appended: int = 0
    stragglers: int = 0
    dropped_days: int = 0
    genesis_waiting: int = 0
    lag_seconds: int = 0
    oldest_straggler_s: int = 0
    behind: bool = False

    def counts(self) -> dict[str, int]:
        head = _STATE.head
        return {
            "configured": 1,
            "appended": self.appended,
            "stragglers": self.stragglers,
            "dropped_days": self.dropped_days,
            "genesis_waiting": self.genesis_waiting,
            "lag_seconds": self.lag_seconds,
            "head_seq": head.seq if head else 0,
            **_reading(),
        }


def _reset_for_tests() -> None:
    global _STATE
    _STATE = _State()


def state() -> _State:
    """This process's drain state, for the gauges and the health check."""
    return _STATE


def forget() -> None:
    """Drop what this process read under the journal lease, and its readings: another
    process may drain from now on, so this one's next pass under the lease takes it over
    and no reading of this one stands for the deployment's. Called when a pass cannot take
    the lease, loses it or is stopped, and when the supervisor stops the workers (a lost
    workers lease among the reasons)."""
    _STATE.held = _STATE.watermark_read = _STATE.measured = _STATE.genesis_waiting = False
    _STATE.head = _STATE.floor = None


async def run_pass() -> None:
    with record_pass(WORKER) as rec:
        st = journal_store.open_store()
        _STATE.configured = st is not None
        if st is None:
            pass_context.public_counts(configured=0)
            return
        ch = get_client()
        leased = False
        try:
            async with leases.cluster_lease(LEASE, ttl_s=LEASE_TTL_S):
                leased = True
                out = await _drain(st, ch)
        except leases.LeaseBusy:
            # Another process drains: its readings are the deployment's, never this one's.
            forget()
            rec.outcome = {"lease_held_elsewhere": 1}
            return
        except audit_keys.AuditKeyGone as e:
            await _failed(e, ch, f"the audit key {e} has no private part to sign with")
            return
        except (JournalUnavailable, ObjectStoreError, audit_keys.AuditKeyUnavailable) as e:
            await _failed(e, ch, journal_store.reason(e))
            return
        except Exception as e:
            # Neither the drain state nor the readings of a pass that failed stand. One that
            # failed under the lease measures the outbox again and declares its counts, so a
            # failure that repeats every pass still fires the age alert and the health check
            # reads the wait; without the lease, or with it lost, another process may have
            # drained the rows it would count, and may drain next.
            if leased and not isinstance(e, leases.LeaseLost):
                _STATE.held = _STATE.measured = False
                await _declare_failed(ch)
            else:
                forget()
            raise
        except BaseException:
            # Stopped: the workers may be stopping, and another process may drain next.
            forget()
            raise
        _STATE.store_error = ""
        pass_context.public_counts(**out.counts())
        if out.appended:
            log.info(
                "governance journal: appended %d records, head %d, lag %d s",
                out.appended,
                _STATE.head.seq if _STATE.head else 0,
                out.lag_seconds,
            )
        if out.behind:
            pass_context.mark_behind()


async def _failed(e: BaseException, ch: Any, why: str) -> None:
    """A pass the store or the audit key failed: named, and the outbox still measured. A
    missing private part, a fault the store shows and any other failure (an outage, a
    refused write, an audit key that does not open) are counted apart, so the health check
    names each one's repair."""
    _STATE.held = False
    _STATE.store_error = why
    log.warning("governance journal store failed: %s", why)
    pass_context.note_failure(e, "governance journal store")
    key_gone, fault = isinstance(e, audit_keys.AuditKeyGone), isinstance(e, JournalFault)
    await _declare_failed(
        ch,
        audit_key_gone=int(key_gone),
        store_fault=int(fault),
        store_failed=int(not (key_gone or fault)),
    )


async def _declare_failed(ch: Any, **flags: int) -> None:
    """The counts of a pass that failed under the lease: `flags` and the outbox measured
    again, so the health check reads the wait of a drainer that runs and cannot drain.
    While the genesis waits for the fleet, the wait and no reading, as a pass that waits
    declares."""
    if _STATE.genesis_waiting and _STATE.head is None:
        _STATE.measured = False
        flags["genesis_waiting"] = 1
    else:
        await _gauges_from_outbox(ch)
    pass_context.public_counts(configured=1, **flags, **_reading())


def _reading() -> dict[str, int]:
    """The undrained rows and the oldest one's age a pass declares: none when its outbox
    read failed or the genesis waits, so an earlier pass's reading never stands for it."""
    if not _STATE.measured:
        return {}
    return {
        "undrained": _STATE.undrained,
        "oldest_undrained_seconds": _STATE.oldest_undrained_seconds,
    }


def _in_pg() -> bool:
    return journal.outbox_store() == "postgres"


def _page(st: journal_store.JournalStore) -> int:
    return BUCKET_PASS_ROWS if st.kind == "bucket" else PASS_ROWS


def _spent(started: float) -> bool:
    return time.monotonic() - started > PASS_BUDGET_S


async def hold_back(ch: Any) -> timedelta:
    """How far behind the watermark a pass reads again: the longest a write may draw its
    time before it commits, or the outbox's most delayed replica, which a process that has
    not held the lease reads whatever the replica shape."""
    delay = 0.0
    if not _in_pg() and _STATE.replicated:
        delay = await outbox.replica_delay(ch=ch)
    return max(pg.write_margin(), timedelta(seconds=delay))


def reread_floor(watermark: datetime, hold: timedelta) -> datetime:
    """The oldest outbox commit a pass at `watermark` reads again, its straggler check
    and `seen` included: `STRAGGLER_HOLDS` of `hold` behind it. An older row is appended
    only once its day leaves the outbox (`_drop`)."""
    return watermark - STRAGGLER_HOLDS * hold


async def _take_over(st: journal_store.JournalStore, ch: Any) -> None:
    """A pass that did not hold the lease on the previous one: the tail's markers
    repaired, then the head, the watermark and the shape read again."""
    await st.repair()
    head = await st.head()
    _STATE.head = head
    _STATE.watermark = head.committed_at if head and head.committed_at else START
    _STATE.watermark_read, _STATE.floor = True, None
    _STATE.seen.clear()
    _STATE.current_kid = None
    _STATE.known_kids = set()
    _STATE.genesis_migration = None
    _STATE.covered.clear()
    if not _in_pg():
        try:
            shape = await replica_shape.read_shape(ch)
            _STATE.replicated = shape.kind not in ("single_server", "shared_storage")
        except Exception as e:  # noqa: BLE001 — an unread shape reads the replica delay
            log.debug("replica shape not read: %s", type(e).__name__)
            _STATE.replicated = True


async def _drain(st: journal_store.JournalStore, ch: Any) -> _Out:
    started = time.monotonic()
    out = _Out()
    await st.ping()
    if not _STATE.held:
        await _take_over(st, ch)
    _STATE.held = True
    if _STATE.head is None and not await _genesis(st, ch, out):
        # Nothing drains before the genesis, which waits for the fleet: no reading.
        _STATE.measured = False
        return out
    await _rotation(st, out)
    await _coverage(st, ch, out)
    hold = await hold_back(ch)
    await _new_rows(st, ch, out, hold, started)
    if not out.behind:
        await _stragglers(st, ch, out, hold, started)
    if not out.behind:
        await _drop(st, ch, out, hold)
    await _gauges_from_outbox(ch, straggler_s=out.oldest_straggler_s)
    return out


async def _append(
    st: journal_store.JournalStore,
    items: Sequence[Pending],
    out: _Out,
    *,
    kids: Sequence[str] | None = None,
) -> list[Pending]:
    """Append `items`, APPEND_BATCH a call; those this process appended, the ones the
    journal held already left out."""
    appended: list[Pending] = []
    for i in range(0, len(items), APPEND_BATCH):
        batch = items[i : i + APPEND_BATCH]
        done = await st.append(batch, kids=kids)
        if done.head is not None:
            _STATE.head = done.head
        if done.head is None or not done.items:
            continue
        appended += done.items
        oldest = min(p.committed_at for p in done.items)
        lag = int((done.head.appended_at - oldest).total_seconds())
        out.lag_seconds = max(out.lag_seconds, lag)
        _STATE.lag_seconds = out.lag_seconds
    out.appended += len(appended)
    return appended


async def _genesis(st: journal_store.JournalStore, ch: Any, out: _Out) -> bool:
    """Append the genesis once every live replica runs the outbox migration; whether
    the journal has one now, JournalFault when it holds one that does not read. It
    names the active key and every key before it, never one a rotation made that signs only
    later: that key's rotation record introduces it; and the store the deployment journalled
    to before, with its head (`_previous_store`)."""
    _STATE.genesis_waiting = not await machines.fleet_at(ch, OUTBOX_MIGRATION)
    if _STATE.genesis_waiting:
        out.genesis_waiting = 1
        return False
    coverage_start = await outbox.store_now(in_pg=_in_pg(), ch=ch)
    active = await audit_keys.active()
    body = {
        "coverage_start": journal_store.format_time(coverage_start),
        "outbox_migration": OUTBOX_MIGRATION,
        "store": st.kind,
        "failure_domain": settings.governance_journal_failure_domain,
        "current_kid": active.kid,
        "keys": [
            {
                "kid": k.kid,
                "public_key": base64.b64encode(k.public_key).decode(),
                "retired_at": None
                if k.retired_at is None
                else journal_store.format_time(k.retired_at),
            }
            for k in await audit_keys.keys()
            if k.activate_at <= active.activate_at
        ],
        "previous_store": await _previous_store(st),
    }
    genesis = journal_store.control("genesis", journal_store.genesis_id(), _STATE.watermark, body)
    await _append(st, [genesis], out)
    _STATE.head = await st.head()
    if _STATE.head is None:
        # The store holds the genesis and no record reads: a delete marker over the
        # bucket's first object hides the journal, and nothing may chain after it.
        raise JournalFault("the journal holds its genesis, and no record of it reads")
    return True


async def _previous_store(st: journal_store.JournalStore) -> dict[str, Any] | None:
    """The store this deployment journalled to before `st`, named with its head: the other
    store it can open (the document bucket while originals go to S3, Postgres under the
    Postgres authority) when that one holds a journal, so a restore to a point before the
    change reads that chain up to the head. None when there is none. The genesis is appended
    once, so a pass whose read of that store fails appends none, and the next pass reads it
    again."""
    kind: journal_store.StoreKind = "postgres" if st.kind == "bucket" else "bucket"
    opens = settings.document_object_store == "s3" if kind == "bucket" else pg.enabled()
    if not opens:
        return None
    former = journal_store.open_store(kind, read_only=True)
    assert former is not None  # a named kind opens
    try:
        head = await former.head()
    except (JournalUnavailable, ObjectStoreError) as e:
        raise JournalUnavailable(
            f"the previous journal store ({former.shown}) was not read: {journal_store.reason(e)}"
        ) from e
    if head is None:
        return None
    return {
        "store": kind,
        "seq": head.seq,
        "record_hash": base64.b64encode(head.record_hash).decode(),
    }


async def _rotation(st: journal_store.JournalStore, out: _Out) -> None:
    """A rotation record when the active audit key is one the history does not name yet,
    signed by the history's current key and the new one. A key the history names already
    is never rotated to again: a process whose view of the keys is behind changes
    nothing."""
    if _STATE.current_kid is None:
        history = await st.key_history()
        _STATE.current_kid = history.current_kid()
        _STATE.known_kids = {e.kid for e in history.entries}
    active = await audit_keys.active()
    if active.kid in _STATE.known_kids:
        return
    previous = _STATE.current_kid
    body = {
        "kid": active.kid,
        "public_key": base64.b64encode(active.public_key).decode(),
        "previous_kid": previous,
        "from_seq": None,
        "compromised_after": None,
    }
    record = journal_store.control(
        "rotation", journal_store.rotation_id(active.kid), _STATE.watermark, body
    )
    await _append(st, [record], out, kids=[previous, active.kid])
    _STATE.current_kid = active.kid
    _STATE.known_kids.add(active.kid)


def coverage_steps(after: int) -> dict[int, list[list[str]]]:
    """The governed fields each migration past `after` brought, by migration."""
    steps: dict[int, list[list[str]]] = {}
    for (table, name), rule in sorted(GOVERNED_FIELDS.items()):
        if rule.since > after:
            steps.setdefault(rule.since, []).append([table, name])
    return steps


async def _coverage(st: journal_store.JournalStore, ch: Any, out: _Out) -> None:
    """A coverage record for each migration past the genesis' once every live replica
    runs it."""
    if _STATE.genesis_migration is None:
        genesis = await st.genesis()
        body = journal_store.control_body(genesis) if genesis else {}
        _STATE.genesis_migration = int(body.get("outbox_migration") or OUTBOX_MIGRATION)
    for since, fields in coverage_steps(_STATE.genesis_migration).items():
        if since in _STATE.covered or not await machines.fleet_at(ch, since):
            continue
        record_id = journal_store.coverage_id(since)
        if not await st.holds([record_id]):
            body = {
                "since": since,
                "fleet_at": journal_store.format_time(
                    await outbox.store_now(in_pg=_in_pg(), ch=ch)
                ),
                "fields": fields,
                "paths": [],
            }
            record = journal_store.control("coverage", record_id, _STATE.watermark, body)
            await _append(st, [record], out)
        _STATE.covered.add(since)


async def _journal_rows(
    st: journal_store.JournalStore, rows: Sequence[Mapping[str, Any]], out: _Out
) -> None:
    """Append the rows the journal does not hold yet, in order."""
    fresh = [r for r in rows if (r["record_id"], r["committed_at"]) not in _STATE.seen]
    held = await st.holds([r["record_id"] for r in fresh]) if fresh else set()
    await _append_absent(st, [r for r in fresh if r["record_id"] not in held], out)
    _STATE.seen.update((r["record_id"], r["committed_at"]) for r in rows)


async def _append_absent(
    st: journal_store.JournalStore, rows: Sequence[Mapping[str, Any]], out: _Out
) -> list[Mapping[str, Any]]:
    """Append `rows`, which the journal was just found not to hold, in order; the rows this
    process appended. Each is seen once the journal holds it: only outbox rows are, as only
    they are in the straggler window's count."""
    appended = {p.record_id for p in await _append(st, [Pending.from_row(r) for r in rows], out)}
    _STATE.seen.update((r["record_id"], r["committed_at"]) for r in rows)
    return [r for r in rows if r["record_id"] in appended]


async def _new_rows(
    st: journal_store.JournalStore, ch: Any, out: _Out, hold: timedelta, started: float
) -> None:
    """The rows committed since the watermark less `hold`, page by page."""
    from_t = _STATE.watermark - hold
    cursor = (from_t, outbox.FIRST_ID)
    page = _page(st)
    while True:
        rows = await outbox.read_since(from_t, cursor, page, in_pg=_in_pg(), ch=ch)
        await _journal_rows(st, rows, out)
        if rows:
            _STATE.watermark = max(_STATE.watermark, max(r["committed_at"] for r in rows))
        if len(rows) < page:
            break
        cursor = (rows[-1]["committed_at"], rows[-1]["record_id"])
        if _spent(started):
            out.behind = True
            break
    floor = reread_floor(_STATE.watermark, hold)
    _STATE.seen = {k for k in _STATE.seen if k[1] >= floor}


async def _stragglers(
    st: journal_store.JournalStore, ch: Any, out: _Out, hold: timedelta, started: float
) -> None:
    """Rows that became visible after the watermark passed them by more than `hold`: a
    count of the window behind the hold, and its ids, page by page, only when the count
    differs."""
    a = reread_floor(_STATE.watermark, hold)
    b = _STATE.watermark - hold
    if b <= a or b <= START:
        return
    count = await outbox.window_count(a, b, in_pg=_in_pg(), ch=ch)
    if count == sum(1 for _, t in _STATE.seen if a <= t < b):
        return
    cursor, page = (a, outbox.FIRST_ID), _page(st)
    while True:
        ids = await outbox.window_ids(a, b, cursor, page, in_pg=_in_pg(), ch=ch)
        await _window_page(st, ch, out, a, b, ids)
        if len(ids) < page:
            return
        cursor = (ids[-1][1], ids[-1][0])
        if _spent(started):
            out.behind = True
            return


async def _window_page(
    st: journal_store.JournalStore,
    ch: Any,
    out: _Out,
    a: datetime,
    b: datetime,
    ids: Sequence[tuple[str, datetime]],
) -> None:
    """One page of the straggler window's ids: those not seen asked of the journal, and
    the absent ones appended as stragglers."""
    unseen = [row for row in ids if row not in _STATE.seen]
    if not unseen:
        return
    held = await st.holds([record_id for record_id, _ in unseen])
    _STATE.seen.update(row for row in unseen if row[0] in held)
    absent = [record_id for record_id, _ in unseen if record_id not in held]
    if not absent:
        return
    rows = await outbox.rows_by_id(a, b, absent, in_pg=_in_pg(), ch=ch)
    appended = await _append_absent(st, rows, out)
    now = datetime.now(UTC)
    out.stragglers += len(appended)
    _STATE.stragglers_total += len(appended)
    for r in appended:
        out.oldest_straggler_s = max(
            out.oldest_straggler_s, int((now - r["committed_at"]).total_seconds())
        )


async def _drop(st: journal_store.JournalStore, ch: Any, out: _Out, hold: timedelta) -> None:
    """Check the oldest droppable outbox day against the journal, DROP_CHECKS_PER_PASS ids
    a pass, appending any it lacks; once every id is held, drop the day."""
    if _STATE.drop_day is None:
        _STATE.drop_day = await outbox.oldest_day(in_pg=_in_pg(), ch=ch)
        _STATE.drop_after, _STATE.drop_fenced = outbox.FIRST_ID, None
    day = _STATE.drop_day
    if day is None:
        return
    day_end = datetime.combine(day + timedelta(days=1), clock.min, UTC)
    keep = backup_groups.LONGEST_INTERVAL + timedelta(days=7)
    if not (day_end < datetime.now(UTC) - keep and day_end < _STATE.watermark - hold):
        _STATE.drop_day = None  # read again next pass: a new oldest day may be older
        return
    if _STATE.drop_fenced is None:
        _STATE.drop_fenced = await outbox.fenced_orgs() if _in_pg() else []
    ids = await outbox.day_ids(
        day,
        _STATE.drop_after,
        DROP_CHECKS_PER_PASS,
        in_pg=_in_pg(),
        ch=ch,
        fenced=_STATE.drop_fenced,
    )
    if ids:
        held = await st.holds([i for i, _ in ids])
        absent = [i for i, _ in ids if i not in held]
        if absent:
            start = datetime.combine(day, clock.min, UTC)
            rows = await outbox.rows_by_id(start, day_end, absent, in_pg=_in_pg(), ch=ch)
            await _append_absent(st, rows, out)
            if missing := set(absent).difference(r["record_id"] for r in rows):
                # An id the ids read found whose row the rows read missed is not journalled:
                # the page is checked again next pass, and the day stays.
                log.info("governance journal: %d rows of %s not read yet", len(missing), day)
                return
        # The page's last id, in the store's own order: ClickHouse orders a UUID by its
        # 128-bit value, not its text.
        _STATE.drop_after = ids[-1][0]
        if len(ids) == DROP_CHECKS_PER_PASS:
            return  # more of the day to check on the next pass
    if _in_pg():
        await outbox.delete_journalled(day, _STATE.drop_fenced)
    else:
        await outbox.drop_day(day, ch=ch)
    log.info("governance journal: dropped the outbox day %s", day.isoformat())
    out.dropped_days += 1
    _STATE.drop_day, _STATE.drop_after, _STATE.drop_fenced = None, outbox.FIRST_ID, None


async def _gauges_from_outbox(ch: Any, *, straggler_s: int = 0) -> None:
    """The undrained rows and the oldest one's age, also while the store is down: those
    past the watermark once a take-over read it from the journal, else those committed
    since this process first held the lease without it, so a reading never counts a row
    another holder may have drained."""
    since = _STATE.watermark if _STATE.watermark_read else _STATE.floor
    if since is None:
        since = _STATE.floor = datetime.now(UTC)
    try:
        n, oldest = await outbox.undrained(since, in_pg=_in_pg(), ch=ch)
    except Exception as e:  # noqa: BLE001 — a gauge read never fails the pass
        # Noted on the pass, so its row names why the health check reads no wait.
        pass_context.note_failure(e, "governance outbox")
        _STATE.measured = False
        return
    age = int((datetime.now(UTC) - oldest).total_seconds()) if oldest else 0
    _STATE.undrained = n
    _STATE.oldest_undrained_seconds = max(age, straggler_s, 0)
    _STATE.measured = True
