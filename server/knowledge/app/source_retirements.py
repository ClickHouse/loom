"""Bounded deletion of owned copies, independent of content sync: those of stopped
sources, from the retirement queue, and those of an assigned source nobody has verified
within the copy age bound, which the pass finds and queues itself.

The entry a switch of an assigned source to per-item reads queued for the copies it left
in the namespace first runs the split of the namespace's kept decisions again
(`source_narrowing`), and retires the copies only once the split leaves no decision a
rerun may split: one left keeps the source's edges, so the next pass finds it again. Past
SPLIT_WAIT_SECONDS the copies retire with such a decision left. The switch marks the split
owed in the source's sync state (`source_narrowing.SPLIT_OWED`), and so does a pass whose
run leaves any decision for an entry with no mark, so whichever build retires the copies,
the copy age scan runs the split again once the entry is gone, until it leaves none, one
left for a person included: each pass, or once a SPLIT_HELD_SECONDS while its last run
left only decisions held for a person, which each pass counts from that run's note
meanwhile (`SPLIT_HELD`). What the runs leave is counted on the pass
(`narrowed_for_a_person`, `narrowed_unasked`, `narrowed_unrecorded`), and the keys of the
decisions they leave `unrecorded` are noted in the source's sync state while the split is
owed (`SPLIT_UNRECORDED`), for the namespace's admins.

An imported copy is a cache of an upstream the namespace reads through one connection.
`knowledge_source_worker_copy_max_age_seconds` after that connection was last verified
(`unverified_seconds`) the pass queues the source's copies for retirement with the
reason `expired` and clears the state's last full listing, so the worker's next turn
imports them again. The row stays active. This is the one place Loom retires documents
no writer asked it to: the entry retires what a removal's would, the live rows of the
source's own key range that the sync wrote (`store.assigned_copies`), so a document a
person or an agent wrote is never one of them. Under the Postgres authority the range
also holds the copies whose newest commit has not reached ClickHouse yet, read from
Postgres (`documents.copies_owed`).

Each pass first retires the evidence of an org identity source that was removed
(`org_identity.retire_orphaned`): a removal only writes the inactive row, and the org's
memberships, people and directory aliases serve until a pass retires them, within
`ORPHAN_SECONDS` of each pass.

Then, once every live process keeps acknowledgements, it stamps the grace deadline on
each source read collection-wide that is due an acknowledgement or a declaration with
none yet (`collection_wide_ack.stamp_due`), within `STAMP_SECONDS`, from where the last
pass's stamps stopped, and counts the sources due soon and those withheld, within a share
of its own, on every pass.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.auth import machines
from server.code.app.index.pass_budget import PassBudget
from server.core import ch_params, governance_journal, leases, pg
from server.core.ch import get_client, query_tag, sequential_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput
from server.knowledge.app import (
    collection_wide_ack,
    document_removals,
    document_state,
    legal_holds,
    mirrors,
    org_identity,
    private_sync,
    source_narrowing,
    source_sync,
    writes,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_hmac
from server.knowledge.app.restore import RESTORE_WINDOW
from server.knowledge.domain import email_thread
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_prefix,
    copy_uri,
    decode_assigned_source,
    stated_bound_s,
)
from server.knowledge.domain.exposure import COLLECTION_WIDE_ACK_MIGRATION
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import (
    RETIREMENT_QUEUE,
    SOURCE_REMOVED,
    Decided,
    Mechanism,
    privacy_removal,
    record_doc_id,
)
from server.knowledge.domain.source_controls import Change, decode_change, new_pass_id
from server.knowledge.domain.source_fields import DOCUMENT_ID_KEY
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    SPLIT_UNRECORDED,
    SYNC_WORKER_ACTOR,
    TURN_LEASE_TTL_S,
    UNRECORDED_KEYS_MAX,
    KnowledgeSource,
    home,
    is_assigned,
    json_object,
    mirror_uri_suffix,
    turn_lease_name,
    unrecorded_keys,
)
from server.knowledge.store import documents
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as store
from server.knowledge.store.document_removals import WHERE_MAX
from server.knowledge.store.sources import PAGE_START as _STAMP_START
from server.llm import customer
from server.memory.app.decision_narrowing import BEHIND, FINAL_REASONS, UNRECORDED, Narrowed
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit, metrics
from server.settings import settings
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_source_retire"
MAX_PASS_SECONDS = 60.0  # not a setting: cleanup has its own bounded turn
ASSIGNED_PAGE = 500  # not a setting: knowledge.bulk_delete's own bound, one commit a page
REQUEST_SECONDS = 20.0  # not a setting: what a remove spends retiring before it answers
CLEAR_MARGIN_SECONDS = 60.0  # not a setting: one statement's bound past a sync turn's
SCAN_SECONDS = 15.0  # not a setting: the copy age scan's share of the pass, a quarter
# not a setting: how long the entry of a narrowing waits for its source's kept decisions
# to be split before it retires the copies with some left that a rerun may split; past
# it, the split stays owed (`source_narrowing.SPLIT_OWED`) rather than holding every
# document of the source
SPLIT_WAIT_SECONDS = 86_400.0
# not a setting: how long the copy age scan counts the decisions an owed split held for a
# person from its note (`SPLIT_HELD`) before it runs that split again, which bounds how
# long one a person freed stays readable to the whole namespace
SPLIT_HELD_SECONDS = 3_600.0
# The key of a narrowed source's sync state under which the copy age scan notes the run of
# its owed split that left only decisions held for a person (`Narrowed.final`): the switch
# it ran under, when it ran and how many it left (`_split_owed`).
SPLIT_HELD = "decisions_split_held"
# The reasons a run leaves a decision before it reads any key its parts go to: one it had
# no time to start, one whose split raised, and one left while the namespace's mutations
# are behind (`decision_narrowing.BEHIND`). A decision such a run leaves keeps its place
# among the keys the note of an earlier run of the same switch names (`SPLIT_UNRECORDED`).
_UNJUDGED = frozenset({"later", "failed", BEHIND})
# not a setting: the share of the pass that retires a removed org identity source's evidence
ORPHAN_SECONDS = 10.0
# not a setting: the share of the pass that stamps grace deadlines; one stamp is one write
STAMP_SECONDS = 5.0
_SCAN_START = ("", "", "")


@dataclasses.dataclass
class Expired:
    """What one pass of the copy age scan counted: sources whose copies it queued for
    retirement, `silent` when their last turn ended ok, importing or failed (the worker
    stopped asking) and `waiting` when they wait for a person (`schedule.NEEDS_PERSON`:
    needs_reconnect, blocked, revoked, upstream_disabled) or are paused; and
    `silent_over_day`, the sources `schedule.silent` holds for: inside the bound and not
    paused, their last turn ended ok or importing, and nobody has verified them for more
    than a day; and `stale_lists`, the mirrored sources, not paused, holding a copy
    whose access list is past the source's bound, which no reader is shown. Each is one
    page of the scan, so on a deployment with more assigned sources than a page it is
    not a total."""

    silent: int = 0
    waiting: int = 0
    silent_over_day: int = 0
    stale_lists: int = 0
    # Org identity sources with no complete identity turn within their bound.
    org_identity_stale: int = 0
    # Sources read collection-wide due an acknowledgement or a declaration within the
    # alert window of their deadline, and those past it, which serve nothing.
    ack_due_soon: int = 0
    ack_withheld: int = 0
    # What the pass's runs of a narrowed source's split left (`decision_narrowing.Narrowed`),
    # or the last run's note says it left (`SPLIT_HELD`): decisions left for a person, which
    # stay readable to every reader of the collection, and other sources' documents left
    # unasked to be mined again; and the decisions the runs left waiting on a row of the
    # mirror no record states (`decision_narrowing.UNRECORDED`), which a later run splits
    # once that record lands, and which wait at every run while it never does.
    narrowed_for_a_person: int = 0
    narrowed_unasked: int = 0
    narrowed_unrecorded: int = 0

    def add_split(self, out: Narrowed) -> None:
        """Count what one run of a narrowed source's split left."""
        self.narrowed_for_a_person += sum(why in FINAL_REASONS for why in out.left.values())
        self.narrowed_unasked += out.unasked
        self.narrowed_unrecorded += sum(why == UNRECORDED for why in out.left.values())


_Place = tuple[str, str, str]


def _after() -> tuple[tuple[str, str], _Place, _Place]:
    """The queue's position, the copy age scan's and the grace deadline stamps', as
    `_cursor` wrote them. A cursor that names the scan's position alone, as a build that
    keeps no stamp position writes it, starts the stamps over; one that names neither, or
    does not parse, starts both over."""
    raw = pass_context.resume_cursor()
    if not raw:
        return ("", ""), _SCAN_START, _STAMP_START
    value = json.loads(raw)
    if not isinstance(value, list) or len(value) != 2 or not all(isinstance(v, str) for v in value):
        raise ValueError("SYNC_FAILED")
    org_cursor, mark, rest = value[1].partition("[")
    scan_at, stamp_at = _SCAN_START, _STAMP_START
    try:
        named = json.loads(mark + rest) if mark else None
    except ValueError:
        named = None
    if isinstance(named, list) and len(named) in (3, 6) and all(isinstance(v, str) for v in named):
        scan_at = (named[0], named[1], named[2])
        if len(named) == 6:
            stamp_at = (named[3], named[4], named[5])
    return (value[0], org_cursor), scan_at, stamp_at


def _cursor(queue_at: tuple[str, str], scan_at: _Place, stamp_at: _Place) -> str:
    """The resume cursor: [state key, org hash], the queue's position, with the scan's and
    the stamps' positions appended to the hash as one JSON list of six strings. A build
    that keeps fewer positions reads the two strings as the queue's position: it compares
    the second with org hashes, among which a longer string sorts where its hash does,
    so its page is the same; it starts over each position it cannot read there and writes
    the cursor back without the ones it does not keep."""
    places = [*scan_at, *stamp_at]
    tail = json.dumps(places, separators=(",", ":")) if any(places) else ""
    whole = json.dumps([queue_at[0], queue_at[1] + tail])
    if len(whole) > pass_context.MAX_CURSOR:
        # Names are bounded where they are created. A cursor cut at the store's bound
        # would not parse, so the scan and the stamps start over and the queue keeps its
        # place.
        return json.dumps(list(queue_at))
    return whole


def _failure() -> None:
    pass_context.note_failure(RuntimeError("SYNC_FAILED"), "source retirement")


async def run_once() -> None:
    found = Expired()
    try:
        with private_sync.scope():
            await _run_once(found)
    finally:
        # Outside the private scope, whose pass row holds a code and these counts only:
        # they count assigned sources, whose registrations every reader of their namespace
        # lists, never their copies, and the decisions and documents a narrowing's split
        # left, never naming one. Declared on every pass, a failed one's and zeros
        # included, so a count of 0 says a pass ran and saw none.
        counts = {
            "expired_silent": found.silent,
            "expired_waiting": found.waiting,
            "silent_over_day": found.silent_over_day,
            "narrowed_for_a_person": found.narrowed_for_a_person,
            "narrowed_unasked": found.narrowed_unasked,
            "narrowed_unrecorded": found.narrowed_unrecorded,
        }
        pass_context.public_counts(**counts)
        metrics.record_access_stale_sources(found.stale_lists)
        metrics.record_org_identity_stale(found.org_identity_stale)
        metrics.record_collection_wide_ack_due(
            due_soon=found.ack_due_soon, withheld=found.ack_withheld
        )
        if any(counts.values()):
            log.info("%s: %s", WORKER, " ".join(f"{k}={n}" for k, n in counts.items()))


async def _retire_orphaned(started: float, found: Expired) -> bool:
    """Retire the evidence of each removed org identity source within the pass's first
    `ORPHAN_SECONDS`, and count the designated sources gone stale into `found`; False when
    the budget cut the retirement, so the pass is not idle. A failed read is noted and the
    rest of the pass runs; the stale count is read whatever the retirement did, so a
    retirement that fails every pass does not silence it."""
    finished = True
    try:
        with query_tag("knowledge.identity.retire"):
            done = await org_identity.retire_orphaned(
                PassBudget(started, started + ORPHAN_SECONDS),
                worker=WORKER,
                actor=SYNC_WORKER_ACTOR,
            )
    except Exception:  # noqa: BLE001 — a failed read retires nothing; the scan and queue run
        _failure()
    else:
        for _ in range(done.failed):
            _failure()
        finished = not done.cut
    try:
        found.org_identity_stale = await org_identity.stale_sources()
    except Exception:  # noqa: BLE001 — an unread count keeps the retirement's outcome
        _failure()
    return finished


async def _stamp_due(found: Expired, after: _Place) -> tuple[bool, _Place]:
    """Stamp the grace deadline on the sources due with none, within `STAMP_SECONDS`, from
    `after`, once every live process keeps acknowledgements, and count the sources due
    soon and those withheld into `found` within the count's own share
    (`collection_wide_ack.COUNT_SECONDS`), however far the stamps went. Answers whether
    the stamps ran to the end, False when the budget cut them, so the pass is not idle,
    and where the next pass's stamps read on. Before the mark, and while the fleet cannot
    be read, it stamps and counts nothing: every due source then serves. A failed read is
    noted and the rest of the pass runs."""
    try:
        with query_tag(collection_wide_ack.STAMP_TAG):
            if not await machines.fleet_at(get_client(), COLLECTION_WIDE_ACK_MIGRATION):
                return True, after
            start = time.monotonic()
            done = await collection_wide_ack.stamp_due(
                PassBudget(start, start + STAMP_SECONDS),
                after=after,
                worker=WORKER,
                actor=SYNC_WORKER_ACTOR,
            )
    except Exception:  # noqa: BLE001 — a failed read stamps nothing; the scan and queue run
        _failure()
        return True, after
    for _ in range(done.failed):
        _failure()
    found.ack_due_soon, found.ack_withheld = done.due_soon, done.withheld
    return not done.cut, done.after


async def _run_once(found: Expired) -> None:
    started = time.monotonic()
    run = source_sync.Pass(
        PassBudget(started, started + MAX_PASS_SECONDS * 0.75),
        int(settings.knowledge_source_retire_documents_per_pass),
    )
    finished = await _retire_orphaned(started, found)
    queue_at, scan_at, stamp_at = _after()
    stamped, stamp_at = await _stamp_due(found, stamp_at)
    finished = stamped and finished
    scan_at = await _expire_unverified(scan_at, PassBudget(started, started + SCAN_SECONDS), found)
    # Left before the queue is read, so a queue that cannot be read keeps the scan's and the
    # stamps' places.
    pass_context.set_cursor(_cursor(queue_at, scan_at, stamp_at))
    page = await queue.page(queue_at)
    if not page:
        pass_context.set_cursor(_cursor(("", ""), scan_at, stamp_at))
        # A scan with sources left, or one that queued an entry, is not put off.
        if finished and scan_at == _SCAN_START and not (found.silent or found.waiting):
            pass_context.mark_idle()
        return
    for row in page:
        if run.spent():
            break
        # Registration metadata only: no mirror name goes into worker status.
        pass_context.set_cursor(_cursor((row["state_key"], row["org_cursor"]), scan_at, stamp_at))
        try:
            item = queue.from_row(row)
            async with leases.cluster_lease(
                turn_lease_name(item.org, item.namespace, item.name), ttl_s=TURN_LEASE_TTL_S
            ):
                with (
                    customer.for_org(item.org, namespace=item.home),
                    pipeline_actor(SYNC_WORKER_ACTOR),
                ):
                    set_worker_identity(WORKER, org=item.org, namespace=item.home)
                    await _retire(item, run, found)
        except leases.LeaseBusy:
            continue
        except Exception:  # noqa: BLE001 — one queued source must not stop the others
            _failure()
    else:
        if len(page) < queue.PAGE_SIZE:
            pass_context.set_cursor(_cursor(("", ""), scan_at, stamp_at))


async def _expire_unverified(
    after: tuple[str, str, str], budget: PassBudget, found: Expired
) -> tuple[str, str, str]:
    """One page of the copy age scan: the active assigned sources of every org past
    `after`, a namespace at a time, until `budget` is spent. Counts into `found`.
    Answers where the next pass goes on: the start once a page ends the registry.

    One statement lists the page; each namespace in it costs one read of its sources'
    states, and each source past the bound one read of its copies and one of its turn
    lease before its namespace's sources lease is taken. Each source whose narrowing still
    owes its split costs one read of its registration and of its retirement entries, and,
    once those are gone, a run of that split, which starts no decision past the scan's
    time, unless a run of it in the last SPLIT_HELD_SECONDS left only decisions held for a
    person, which costs nothing (`_split_owed`). A namespace with a mirrored source costs
    one read of its mirror and one count of the stale lists there (`_stale_lists`). A
    page, state, copy or lease read that fails ends the scan where it stands and queues
    nothing more: a state that cannot be read is never taken for one that is missing."""
    at = after
    try:
        page = await store.assigned_sources_page(after)
        for (org, namespace), group in itertools.groupby(page, key=lambda r: (r.org, r.namespace)):
            pass_context.check_stop()
            rows = list(group)
            states = await store.read_states(
                org, namespace, {row.name: row.source_id for row in rows}
            )
            for row in rows:
                detail = json_object((states.get(row.name) or {}).get("detail", ""))
                await _judge(row, detail, found)
                await _split_owed(row, detail, budget, found)
            found.stale_lists += await _stale_lists(org, namespace, rows)
            at = (rows[-1].org_cursor, namespace, rows[-1].name)
            if budget.exhausted():
                return at
    except Exception:  # noqa: BLE001 — a failed read expires nothing; the queue still runs
        _failure()
        return at
    return at if len(page) >= store.ASSIGNED_PAGE_SIZE else _SCAN_START


async def _stale_lists(org: str, namespace: str, rows: list[store.AssignedRow]) -> int:
    """How many of the mirrored sources of `rows`, the namespace's in the scan's page, hold
    a copy whose access list is past the source's bound now, so no reader is shown it. A
    paused source is left out: its worker stopped on purpose. A count that fails counts
    none and stops nothing."""
    now = utc_now()
    cutoffs = {
        row.source_id: now - timedelta(seconds=stated_bound_s(row.stated_bound_s))
        for row in rows
        if row.access == MIRRORED_ACCESS and not row.paused
    }
    if not cutoffs:
        return 0
    try:
        mirror = await mirrors.live_mirror(org, namespace)
        stale = await store.count_stale_lists(org, mirror, cutoffs) if mirror else {}
    except Exception:  # noqa: BLE001 — the count must not stop the copy age scan
        _failure()
        return 0
    return sum(1 for n in stale.values() if n)


async def _judge(row: store.AssignedRow, detail: dict[str, Any], found: Expired) -> None:
    """Count one source of the scan's page, whose sync state detail is `detail`, and queue
    the retirement of its copies when nobody verified it within the bound, it holds a copy
    and no turn of it is running. A source inside the bound, one with no copy and one
    whose turn runs are left."""
    state = schedule.turn_state(detail)
    now, bound = utc_now(), _max_age()
    if schedule.unverified_seconds(state, created_at=row.created_at, now=now) <= bound:
        if schedule.silent(
            state, created_at=row.created_at, paused=row.paused, now=now, max_age=bound
        ):
            found.silent_over_day += 1
        return
    with sequential_reads():  # a replica behind the retirement would say a copy is held
        home = row.namespace
        if row.access == MIRRORED_ACCESS:
            home = await mirrors.live_mirror(row.org, row.namespace)
        if not home or not await store.assigned_copies(row.org, home, row.source_id, "", 1):
            return
    if await leases.has_live_holder(turn_lease_name(row.org, row.namespace, row.name)):
        return  # its turn may end verified: the next pass reads the state it leaves
    try:
        waiting = await _expire(row)
    except Exception:  # noqa: BLE001 — one source must not stop the others
        _failure()
        return
    if waiting:
        found.waiting += 1
    elif waiting is not None:
        found.silent += 1


def _max_age() -> int:
    return int(settings.knowledge_source_worker_copy_max_age_seconds)


async def _expire(row: store.AssignedRow) -> bool | None:
    """Queue the retirement of the copies of the source `row` names and record it in the
    source's sync state, under its namespace's sources lease, when the registration and
    the state read there still say nobody verified it within the bound. Whether the
    source waits for a person or is paused; None when nothing was queued: the source
    was removed, replaced or verified since the scan read it, or an entry is pending."""
    async with source_ops.sources_lease(row.org, row.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(row.org, row.namespace)
            src = await store.get_source(row.org, row.namespace, row.name)
            if src is None or src.source_id != row.source_id or not is_assigned(src):
                return None
            if await source_ops._retirement_pending(src):
                return None  # queued again, an entry would never reach the age that clears it
            stored = await source_ops._read_state(src)
        state = schedule.turn_state(json_object(stored.get("detail", "")))
        now = utc_now()
        created = as_aware_utc(src.created_at) or row.created_at
        if schedule.unverified_seconds(state, created_at=created, now=now) <= _max_age():
            return None
        # The state first: an entry that then fails to queue is queued by the next pass,
        # where a queued entry with no state would leave the next turn a partial one.
        await source_ops._update_state(
            src,
            stored,
            {"copies_expired_at": now.replace(microsecond=0).isoformat(), "last_full_at": ""},
        )
        await source_ops._queue_retirement(src, reason=queue.EXPIRED)
    try:
        paused = decode_assigned_source(src)[0].paused
    except AssignedSourceRefused:
        paused = False
    return paused or state.status in schedule.NEEDS_PERSON


def _blocks_retirement(item: queue.Retirement, current: KnowledgeSource | None) -> bool:
    # A queue entry can precede inactivation or outlive its registration. One queued for
    # revoked access, or because the copies' age passed its bound, retires the copies of
    # a row that stays active.
    return (
        item.reason == queue.REMOVED
        and current is not None
        and current.source_id == item.source_id
        and current.active
    )


async def _retire(item: queue.Retirement, run: source_sync.Pass, found: Expired) -> None:
    async with source_ops.sources_lease(item.org, item.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(item.org, item.namespace)
            if not await queue.pending(item):
                return
            current = await store.latest_source(item.org, item.namespace, item.name)
        if _blocks_retirement(item, current):
            return
    src = item.source()
    change = await _queued_change(item, current)
    # The registration the entry names, for its profile digest: the stored row of the
    # source's id, a removed one included.
    registered = current if current is not None and current.source_id == item.source_id else None
    narrowed = _narrowed_by(item, current) if change is None else None
    if narrowed is not None and not await _decisions_split(narrowed, item, run, found):
        return
    async with _retirement(item):
        if change is not None:
            # Decided by the removal, whichever entry takes its change.
            decided = document_removals.decided_for(registered, RECORDED[queue.REMOVED][1])
            removed = await remove_for_good(
                src,
                change,
                decided=decided,
                assigned=item.assigned,
                uploaded=_uploaded(item, current),
                run=run,
            )
            if not removed.done:
                return
        elif item.assigned:
            # Pages of the bulk delete's size inside the pass's time, not the per-pass
            # document count: the copies stay readable until they are tombstoned.
            if not await retire_copies(item, run.budget.exhausted, decided_of(item, registered)):
                return
        else:
            docs = await store.source_documents(item.org, *home(src))
            _, bound = await source_sync.retire_within(
                src,
                [str(doc["source_uri"]) for doc in docs],
                cause=RECORDED[item.reason][0],
                decided=decided_of(item, registered),
                run=run,
            )
            if bound:
                return
        await _finish(item)


def _narrowed_by(item: queue.Retirement, current: KnowledgeSource | None) -> KnowledgeSource | None:
    """The source whose narrowing queued `item`: the entry of a switch to per-item reads
    that left the copies in the namespace, while `current`, the latest registration of the
    name, is that source, active and read per item. None for any other entry."""
    if item.reason != queue.ACCESS_CHANGED or not item.assigned or current is None:
        return None
    if current.source_id != item.source_id or not current.active:
        return None
    return current if current.access == MIRRORED_ACCESS else None


async def _decisions_split(
    src: KnowledgeSource, item: queue.Retirement, run: source_sync.Pass, found: Expired
) -> bool:
    """Whether the copies the narrowing of `src` left may retire: the kept decisions it
    splits are all split, the split run again (`source_narrowing.split_decisions`) within
    the pass's time, which finds only what an earlier run left and leaves the decisions it
    had no time to start for the next pass; or each decision it left was left for a reason
    no rerun changes (`Narrowed.final`: a writer's own edit the split would lose, a copy's
    key the mirror holds otherwise, versions no active record holds), which stays in the
    namespace with its versions; or the entry waited SPLIT_WAIT_SECONDS. Short of those,
    the entry waits, so a decision left while the namespace's mutations were behind, or
    every one while not every live server reads a scoped decision key (`waiting`), is
    split before the copies go; it waits for a split another run holds whatever its age.
    What the run leaves is counted into `found` (`Expired.add_split`), and a run that
    raises is noted on the pass. A run that leaves any decision, or raises, marks the
    split owed when the switch did not (`source_narrowing.owe_split`), before the copies
    may retire, so the copy age scan runs it again however the copies retire: by this
    entry, or at once by a build whose retirement runs no split. Then the decisions it
    leaves `unrecorded` are noted beside that mark (`_note_unrecorded`), at the cost of one
    read of the sync state; a settled run drops the note before the copies may retire."""
    rerun = True  # a run that raised waits as one that left a decision a rerun may split
    out: Narrowed | None = None
    try:
        out = await source_narrowing.split_decisions(src, item.queued_at, run.budget.exhausted)
    except Exception:  # noqa: BLE001 — the entry waits for the next pass's split
        _failure()
    else:
        found.add_split(out)
        if out.running:
            return False
        if out.settled:
            await _note_unrecorded(src, item.queued_at, out)
            return True
        rerun = out.rerun_may_split
    await source_narrowing.owe_split(src, item.queued_at)
    if out is not None:
        # After the mark, which an entry an earlier build's switch queued holds only now.
        await _note_unrecorded(src, item.queued_at, out)
    return not rerun or _split_waited(item)


async def _split_owed(
    row: store.AssignedRow, detail: dict[str, Any], budget: PassBudget, found: Expired
) -> None:
    """Run again, within the scan's time, the split of the kept decisions a narrowing of
    `row`'s source still owes (`source_narrowing.SPLIT_OWED` in its sync state detail
    `detail`) once no retirement entry of the source waits, since a waiting entry runs the
    split itself (`_decisions_split`); count what it leaves into `found`, and note the
    decisions it leaves `unrecorded` (`_note_unrecorded`); and clear the mark, with its
    notes, once the split leaves no decision, or once the source is read by the whole
    namespace again, whose widening moves the mirror's decisions back. A decision left for
    a person keeps the mark, so each scan counts it while it stays readable to the whole
    namespace. A run that leaves only such decisions is noted beside the mark
    (`SPLIT_HELD`), and until SPLIT_HELD_SECONDS after it each scan counts them from the
    note instead of running the split again, which would read each one's review state,
    gate and history again for nothing until a person acts: one a person frees is split
    by the first run after that. One source's failure is noted and the scan goes on."""
    queued_at = str(detail.get(source_narrowing.SPLIT_OWED) or "")
    if not queued_at:
        return
    try:
        if row.access == MIRRORED_ACCESS and (held := _held(detail, queued_at)) is not None:
            found.narrowed_for_a_person += held
            return
        if budget.exhausted():
            return
        with sequential_reads():
            src = await store.get_source(row.org, row.namespace, row.name)
            if src is None or src.source_id != row.source_id:
                return
            mirrored = src.access == MIRRORED_ACCESS
            if mirrored and await source_ops._retirement_pending(src):
                return
        if mirrored:
            with (
                customer.for_org(row.org, namespace=row.namespace),
                pipeline_actor(SYNC_WORKER_ACTOR),
            ):
                set_worker_identity(WORKER, org=row.org, namespace=row.namespace)
                out = await source_narrowing.split_decisions(src, queued_at, budget.exhausted)
            found.add_split(out)
            if not out.settled:
                await _note_unrecorded(src, queued_at, out, detail)
            if out.final:
                note = {"switch": queued_at, "ran_at": utc_now().isoformat(), "held": len(out.left)}
                await _while_owed(src, queued_at, {SPLIT_HELD: note})
            if not out.settled:
                return
        dropped = (source_narrowing.SPLIT_OWED, SPLIT_HELD, SPLIT_UNRECORDED)
        await _while_owed(src, queued_at, {}, dropped=dropped)
    except Exception:  # noqa: BLE001 — one source's owed split must not stop the scan
        _failure()


def _held(detail: Mapping[str, Any], queued_at: str) -> int | None:
    """How many decisions held for a person the split owed since `queued_at` left, by the
    note of its last run in the sync state detail `detail` (`SPLIT_HELD`), while that run
    is younger than SPLIT_HELD_SECONDS; None when the split is due again."""
    note = detail.get(SPLIT_HELD)
    if not isinstance(note, dict) or note.get("switch") != queued_at:
        return None
    return int(note["held"]) if _age_s(note["ran_at"]) < SPLIT_HELD_SECONDS else None


async def _note_unrecorded(
    src: KnowledgeSource, queued_at: str, out: Narrowed, detail: Mapping[str, Any] | None = None
) -> None:
    """Note in `src`'s sync state the decisions the run `out` of the split owed since
    `queued_at` left `unrecorded` (`SPLIT_UNRECORDED`), while that split is owed
    (`_while_owed`), with those the note an earlier run of that switch wrote names which
    `out` left before judging their copy's key (`_UNJUDGED`), and drop the note once there
    are none. Written only when it changes from the one in `detail`, the sync state detail
    read before, or read here (without the lease) when None; for a run that judged nothing
    (`waiting`, `running`) nothing is read or written."""
    if out.waiting or out.running:
        return
    if detail is None:
        detail = json_object((await source_ops._read_state(src)).get("detail", ""))
    noted = detail.get(SPLIT_UNRECORDED)
    earlier = unrecorded_keys(detail, queued_at)
    keys = {k for k, why in out.left.items() if why == UNRECORDED}
    keys.update(k for k in earlier if out.left.get(k) in _UNJUDGED)
    if not keys:
        if noted is not None:
            await _while_owed(src, queued_at, {}, dropped=(SPLIT_UNRECORDED,))
        return
    note = {"switch": queued_at, "keys": sorted(keys)[:UNRECORDED_KEYS_MAX]}
    if note != noted:
        await _while_owed(src, queued_at, {SPLIT_UNRECORDED: note})


async def _while_owed(
    src: KnowledgeSource, queued_at: str, changes: dict[str, Any], *, dropped: Sequence[str] = ()
) -> None:
    """Merge `changes` into `src`'s sync state, without the keys `dropped`, under its
    namespace's sources lease, while that state still marks owed the split of the switch
    queued at `queued_at` (`source_narrowing.SPLIT_OWED`)."""
    async with source_ops.sources_lease(src.org, src.namespace):
        state = await source_ops._read_state(src)
        if json_object(state.get("detail", "")).get(source_narrowing.SPLIT_OWED) == queued_at:
            await source_ops._update_state(src, state, changes, dropped=dropped)


def _split_waited(item: queue.Retirement) -> bool:
    """Whether the narrowing's entry is older than SPLIT_WAIT_SECONDS."""
    return _age_s(item.queued_at) > SPLIT_WAIT_SECONDS


def _age_s(stamp: str) -> float:
    """The seconds since `stamp`, an ISO time."""
    return (utc_now() - as_aware_utc(datetime.fromisoformat(stamp))).total_seconds()


def _retirement(item: queue.Retirement) -> AbstractAsyncContextManager[list[str]]:
    """The governance removal of a queued source's copies: one record each time a pass or
    a request starts retiring them, naming the source and why it goes."""
    return governance_journal.removal(
        "knowledge.source_retire",
        org=item.org,
        namespace=item.namespace,
        body={"source_id": item.source_id, "reason": item.reason},
        actor=writer_actor(SYNC_WORKER_ACTOR),
    )


async def _queued_change(item: queue.Retirement, current: KnowledgeSource | None) -> Change | None:
    """The change of the removal for good whose copies `item` retires; None for an entry
    that keeps its copies restorable. A removal stamps its entry and its change with one
    time, so a change at any other time is another request's, an earlier one that failed
    before it retired the source, and an entry with no time was queued by a build before
    the change. The entry a switch of the source's access queued at its previous home
    takes the change of a removal for good written since, once `current`, the latest
    registration of the name, no longer holds the source active: the copies the switch
    left there go for good with the rest. Unread, it raises: the entry waits, never
    retired restorably in place of a removal for good."""
    if not item.queued_at or item.reason not in (queue.REMOVED, queue.ACCESS_CHANGED):
        return None
    switched = item.reason == queue.ACCESS_CHANGED
    if switched and current is not None and current.source_id == item.source_id and current.active:
        return None
    change = await removal_change_of(item.source())
    if change is None:
        return None
    queued = as_aware_utc(datetime.fromisoformat(item.queued_at))
    if change.changed_at == queued or (switched and change.changed_at > queued):
        return change
    return None


async def removal_change_of(src: KnowledgeSource) -> Change | None:
    """The change a removal of `src` with its documents wrote (`source_removed`), None for
    a removal that keeps them restorable (one a build before the cause recorded, and a
    namespace's retirement, included). ControlsUnreadable for a row that does not decode."""
    row = await controls_store.removal_change_of(src.org, src.namespace, src.name, src.source_id)
    return None if row is None else decode_change(row)


@dataclass(slots=True)
class ForGood:
    """What `remove_for_good` did: whether it read the copies to their end, how many it
    removed, and how many live ones a legal hold keeps, each with its deferred record."""

    done: bool = False
    removed: int = 0
    held: int = 0


async def remove_for_good(
    src: KnowledgeSource,
    change: Change,
    *,
    decided: Decided,
    assigned: bool = False,
    uploaded: bool = False,
    run: source_sync.Pass | None = None,
) -> ForGood:
    """Remove for privacy the copies of the removed source `src` under the change its
    removal wrote, document_removals.MAX_ADDRESSES a call to `privacy_remove`: those at
    `home(src)`, or for a source assigned to a worker subject (`uploaded`; `assigned` for
    one whose copies live in the namespace) those of its key range at each of its homes
    (`mirrors.assigned_homes`), so the copies a switch of its access left at the previous
    one go too. At each home, first the live copies; then those deleted restorably inside
    the restore window since the source was registered (by a removal that kept them
    restorable, an exclusion, the sync, a switch; `_restorable_since`), each recorded so a
    restore answers `purged` and the purge deletes every version, one a privacy record
    already covers left alone. A held copy gets its deferred record, which the release leg
    runs once nothing holds it, and a copy deferred under the change already is left to
    that leg. Each record names `decided`. The caller holds the source's turn lease.
    Inside a worker pass (`run`) it stops at the pass's time budget, and at its document
    bound too, which each copy removed lowers, but for a source whose copies live in the
    namespace (`assigned`), readable until they go, as its restorable retirement does; in
    a request, REQUEST_SECONDS from now. HoldsUnreadable when the holds cannot be read:
    nothing more is removed."""
    deadline = time.monotonic() + REQUEST_SECONDS
    counted = run if run is not None and not assigned else None  # the pass whose bound counts

    def spent() -> bool:
        if counted is not None:
            return counted.spent()
        return run.budget.exhausted() if run is not None else time.monotonic() >= deadline

    def size() -> int:
        # A page within what the pass may still remove, so it never passes its bound.
        n = document_removals.MAX_ADDRESSES
        return min(n, counted.left) if counted is not None else n

    if assigned or uploaded:
        homes = [(namespace, "") for namespace in await mirrors.assigned_homes(src)]
    else:
        homes = [home(src)]
    pass_id = new_pass_id()
    out = ForGood()

    async def remove_at(namespace: str, tag: str) -> bool:
        """The copies at `namespace` that `tag` marks (the source's key range for '')
        removed; whether both pages read them to their end."""
        held = await legal_holds.held_set(src.org, namespace)
        waiting = await _deferred_under(src.org, namespace, change.change_id)

        async def remove(uris: list[str]) -> list[str]:
            """The copies at `uris` removed, counted; answers those a legal hold defers."""
            result = await _removed_for_good(
                src, change, namespace, uris, held=held, pass_id=pass_id, decided=decided
            )
            out.removed += len(result.removed)
            if counted is not None:
                counted.left -= len(result.removed)
            return result.deferred

        after = ""
        while True:
            if spent():
                return False
            n = size()
            live = await _live_page(src, namespace, tag, after=after, n=n)
            pass_context.check_stop()
            todo = [uri for uri in live if uri not in waiting]
            out.held += len(live) - len(todo)  # live copies only: what the removal waits on
            if todo:
                out.held += len(await remove(todo))
            if len(live) < n:
                break
            after = live[-1]
        since, after = _restorable_since(src), ""
        while True:
            if spent():
                return False
            n = size()
            page, uncovered = await _deleted_page(
                src, namespace, tag, since=since, after=after, n=n
            )
            pass_context.check_stop()
            if todo := [uri for uri in uncovered if uri not in waiting]:
                await remove(todo)
            if len(page) < n:
                return True
            after = page[-1]

    for namespace, tag in homes:
        if not await remove_at(namespace, tag):
            return out
    out.done = True
    return out


def _restorable_since(src: KnowledgeSource) -> datetime:
    """The earliest deletion `remove_for_good` records: inside the restore window, and not
    before `src` was registered. A namespace source's copies carry its name, which an
    earlier source of that name removed inside the window wrote too; a new source is
    registered only once none of those is live, so that one's deletions all come first."""
    since = utc_now() - RESTORE_WINDOW
    return since if src.created_at is None else max(since, as_aware_utc(src.created_at))


async def _live_page(
    src: KnowledgeSource, namespace: str, tag: str, *, after: str, n: int
) -> list[str]:
    """One keyset page of the live copies `remove_for_good` removes: those `tag` marks,
    or for '' those of the source's key range."""
    with sequential_reads():  # a replica behind the last page would end the copies early
        if not tag:
            return await store.assigned_copies(src.org, namespace, src.source_id, after, n)
        return await gov_store.stored_addresses(src.org, namespace, tag, after=after, page=n)


async def _deleted_page(
    src: KnowledgeSource,
    namespace: str,
    tag: str,
    *,
    since: datetime,
    after: str,
    n: int,
) -> tuple[list[str], list[str]]:
    """One keyset page of the copies deleted since `since`, a restore can still bring back,
    and those of them no privacy record covers yet: what `remove_for_good` records next.
    Those `tag` marks, or for '' those of the source's key range."""
    prefix = "" if tag else assigned_prefix(src.source_id)
    with sequential_reads():  # and the records just written of the live copies
        page = await store.sync_copies(
            src.org, namespace, tag=tag, prefix=prefix, since=since, after=after, limit=n
        )
        records = await document_removals.removed_records_of(
            src.org, namespace, [uri for uri, _ in page]
        )
    uncovered = [
        uri
        for uri, doc_id in page
        if privacy_removal(records.get(uri, []), record_doc_id(doc_id)) is None
    ]
    return [uri for uri, _ in page], uncovered


async def _removed_for_good(
    src: KnowledgeSource,
    change: Change,
    namespace: str,
    uris: list[str],
    *,
    held: HeldSet,
    pass_id: str,
    decided: Decided,
) -> document_removals.RemoveResult:
    """The copies at `uris` removed for privacy under the change, counted in the
    governance metrics with its reason."""
    result = await document_removals.privacy_remove(
        src.org,
        namespace,
        uris,
        cause=SOURCE_REMOVED,
        source=src,
        pass_id=pass_id,
        actor=SYNC_WORKER_ACTOR,
        held=held,
        change_id=change.change_id,
        decided=decided,
    )
    metrics.record_governance_removals(
        kind=src.kind,
        cause=SOURCE_REMOVED,
        removed=len(result.removed),
        deferred=len(result.deferred),
        reason=change.reason,
    )
    return result


async def _deferred_under(org: str, namespace: str, change_id: str) -> set[str]:
    """The addresses a legal hold deferred under the removal's change."""
    found: set[str] = set()
    after = ("", "")
    while page := await document_removals.removals_where(
        org,
        namespace,
        state="deferred",
        cause=SOURCE_REMOVED,
        change_id=change_id,
        after=after,
        limit=WHERE_MAX,
    ):
        found |= {r.source_uri for r in page}
        if len(page) < WHERE_MAX:
            break
        after = (page[-1].address_sha256, page[-1].removal_id)
    return found


# The restorable cause of the records a retirement for the reason writes, and how it was
# decided: the source's removal, its connection's revoked or expired access, a switch of
# who reads its copies (they leave their home), the worker's report, the source's
# exclusion list, or a person erasure's keep-out. An excluded or kept-out copy reads
# `store_retired`, as one the store reported gone does: only the exclusion list as read
# now says `excluded`.
RECORDED: Mapping[str, tuple[str, Mechanism]] = {
    queue.REMOVED: ("source_retired", "source_removed"),
    queue.ACCESS_CHANGED: ("source_retired", "scope_change"),
    queue.EXPIRED: ("copy_expired", "revocation"),
    queue.REVOKED: ("copy_expired", "revocation"),
    queue.REPORTED: ("store_retired", "feed"),
    queue.EXCLUDED: ("store_retired", "privacy_exclusion"),
    queue.KEPT_OUT: ("store_retired", "erasure"),
}


def decided_of(item: queue.Retirement, src: KnowledgeSource | None) -> Decided:
    """How a retirement for `item`'s reason was decided, with the profile digest of the
    registration `src` (None when none is at hand)."""
    return document_removals.decided_for(src, RECORDED[item.reason][1])


# The change id of the deferral a legal hold makes of a copy the reason retires. The
# queue's own (RETIREMENT_QUEUE) are cancelled by the release leg, since the queue deletes
# the copy once nothing holds it; a reported or kept-out copy has no queue entry, so the
# leg retires it. EXCLUDED writes none: every claim retires an excluded copy again.
_DEFERRAL: Mapping[str, str] = {
    queue.REMOVED: RETIREMENT_QUEUE,
    queue.ACCESS_CHANGED: RETIREMENT_QUEUE,
    queue.EXPIRED: RETIREMENT_QUEUE,
    queue.REVOKED: RETIREMENT_QUEUE,
    queue.REPORTED: "",
    queue.KEPT_OUT: "",
}


@dataclass(slots=True)
class Deferrals:
    """The deferrals of one item's held copies across the pages of one pass or commit:
    one record an address, never one a pass. The item's deferred records are read on
    its first held copy, every page, once."""

    item: queue.Retirement
    change_id: str
    decided: Decided
    pass_id: str = field(default_factory=new_pass_id)
    known: set[str] | None = None

    @property
    def cause(self) -> str:
        return RECORDED[self.item.reason][0]

    @classmethod
    def of(cls, item: queue.Retirement, decided: Decided) -> Deferrals | None:
        """The memo of an item whose reason defers, its records naming `decided`; None
        for one that writes none."""
        change_id = _DEFERRAL.get(item.reason)
        return None if change_id is None else cls(item, change_id, decided)

    async def defer(self, held: Mapping[str, tuple[int, ...]]) -> int:
        """A deferral for each held copy (address -> its holds) without one yet."""
        item = self.item
        if self.known is None:
            self.known = set()
            after = ("", "")
            while page := await document_removals.removals_where(
                item.org,
                item.home,
                state="deferred",
                cause=self.cause,
                change_id=self.change_id,
                source_name=item.name,
                after=after,
                limit=WHERE_MAX,
            ):
                self.known |= {r.source_uri for r in page}
                if len(page) < WHERE_MAX:
                    break
                after = (page[-1].address_sha256, page[-1].removal_id)
        todo = {u: nos for u, nos in held.items() if u not in self.known}
        if not todo:
            return 0
        written = await document_removals.defer_restorable(
            item.org,
            item.home,
            todo,
            cause=self.cause,
            source_name=item.name,
            pass_id=self.pass_id,
            actor=SYNC_WORKER_ACTOR,
            decided=self.decided,
            change_id=self.change_id,
        )
        self.known |= set(todo)
        return written


async def retire_copies(
    item: queue.Retirement, spent: Callable[[], bool], decided: Decided
) -> bool:
    """Retire the live copies of an assigned source where they live (`item.home`), a page
    of its key range at a time: one commit, one record insert before and one after, and
    one audit row a page, never a row a document, each record naming `decided`
    (`decided_of`). True once a page ends
    the range, False when `spent()` stopped it first. Under the Postgres authority the
    range also covers the copies whose newest commit has not reached ClickHouse yet. The
    caller holds the source's turn lease."""

    async def published(after: str) -> list[str]:
        with sequential_reads():  # a replica behind an upload would end the range early
            return await store.assigned_copies(
                item.org, item.home, item.source_id, after, ASSIGNED_PAGE
            )

    async def owed(after: str) -> list[str]:
        return await _owed(item, after, ASSIGNED_PAGE)

    # ClickHouse first: a copy it lists whose newest commit is also owed is tombstoned
    # over that commit, so the read of what is owed no longer names it.
    records = Deferrals.of(item, decided)
    if not await _retire_pages(item, published, spent, decided, records):
        return False
    if not pg.enabled():
        return True  # ClickHouse holds every copy
    if spent():  # the ClickHouse pass can end on a short page past the bound
        return False
    return await _retire_pages(item, owed, spent, decided, records)


async def _retire_pages(
    item: queue.Retirement,
    read: Callable[[str], Awaitable[list[str]]],
    spent: Callable[[], bool],
    decided: Decided,
    records: Deferrals | None,
) -> bool:
    after = ""
    while True:
        uris = await read(after)
        if not uris:
            return True
        pass_context.check_stop()
        await retire_listed(item, uris, decided=decided, records=records)
        if len(uris) < ASSIGNED_PAGE:
            return True
        if spent():
            return False
        after = uris[-1]


async def _owed(
    item: queue.Retirement, after: str, limit: int, *, tombstones: bool = False
) -> list[str]:
    return await documents.copies_owed(
        item.org,
        item.home,
        assigned_prefix(item.source_id),
        SYNC_WORKER_ACTOR,
        after,
        limit,
        tombstones=tombstones,
    )


async def retire_listed(
    item: queue.Retirement,
    uris: list[str],
    *,
    decided: Decided,
    records: Deferrals | None = None,
) -> bool:
    """Retire the copies at `uris`, each a live copy of the source `item` names where its
    copies live (`item.home`), ASSIGNED_PAGE at most: one commit and one audit row, which
    names the source, the count, `item.reason`, how it was decided, the pass and the
    keyed hash (`address_hmac`) of each address retired, never an address or an unkeyed
    hash of one, none for a mirror, whose counts are withheld; and a restorable record
    each, of the reason's cause (`RECORDED`) and naming `decided`, in one insert before
    the delete and one after it, `removed`, or `cancelled` for the page when the delete
    does not commit (a hold placed since refuses it, or it fails). The caller holds the
    source's turn lease, or retires what the source's exclusion list names, where the
    next claim, or a turn's check before it writes, refuses a copy an upload in flight
    writes back. A copy under legal hold is kept, with a deferral through `records` when
    given, and unread holds keep every copy: the queue retries until nothing holds a
    copy, and the release leg runs a reported copy's deferral. True once every copy is
    settled, retired or kept under a hold this call read; False when the holds cannot be
    read or a hold refuses the delete, which keeps copies with no deferral: a caller
    whose copies have no queue entry refuses its own call then, so that it is sent again
    (`source_worker_turns.retire_uris`)."""
    try:
        held = await legal_holds.held_documents(item.org, item.home, uris)
    except HoldsUnreadable as e:
        log.warning("source %s: legal holds unread, no copy retired: %s", item.source_id, e)
        return False
    if records is not None and held:
        await records.defer(held)
    uris = [uri for uri in uris if uri not in held]
    if not uris:
        return True
    pass_id = records.pass_id if records is not None else new_pass_id()
    rows = await document_removals.record_retiring(
        item.org,
        item.home,
        uris,
        cause=RECORDED[item.reason][0],
        source_name=item.name,
        pass_id=pass_id,
        actor=writer_actor(SYNC_WORKER_ACTOR),
        decided=decided,
    )
    retired: list[str] = []  # until the delete commits: every record settles `cancelled`
    try:
        try:
            await writes.handle_knowledge_bulk_delete(
                KnowledgeBulkDeleteInput(org=item.org, namespace=item.home, source_uris=uris),
                review_route="internal:source-retire",
            )
        except PublicationPending:  # the tombstones are committed; the worker publishes them
            pass
        retired = uris
        # A mirrored copy writes no audit row, as `source_sync.retire`'s does not: the log
        # outlives an erasure, and the copy is only for the readers its access admits.
        if item.home == item.namespace:
            await audit.emit(
                "knowledge.delete",
                org=item.org,
                namespace=item.namespace,
                # The caller in a request of its own (a removal, a worker's commit), the
                # sync worker in a pass.
                actor=writer_actor(SYNC_WORKER_ACTOR),
                subject={
                    "source_id": item.source_id,
                    "source_name": item.name,
                    "documents": len(uris),
                    "reason": item.reason,
                    "pass_id": pass_id,
                    **decided.subject(),
                    "address_hmacs": [address_hmac(item.org, item.namespace, uri) for uri in uris],
                },
            )
    except (LegalHoldError, HoldsUnreadableError) as e:  # a hold placed since the read
        log.info("source %s: copies kept: %s", item.source_id, e.code)
    finally:
        # After the audit row, which a deleted document's reason matches to its
        # tombstone, and on any failure too: no candidate of the page stays open.
        await document_removals.settle_retiring(rows, retired)
    return bool(retired)  # the delete committed


def _assigned_entry(src: KnowledgeSource) -> queue.Retirement:
    """A queue entry naming the assigned source `src`, with its namespace as home;
    `copies_left_at` sets another home."""
    return queue.Retirement(
        src.org, src.namespace, src.name, src.source_id, src.kind, src.namespace
    )


async def _in_request[T](
    item: queue.Retirement, doing: str, work: Callable[[], Awaitable[T]]
) -> T | None:
    """What `work` answers, run by a removal's own request under the removed source's turn
    lease and its governance removal (`_retirement`), as the worker runs it; None when it
    did not finish. A held lease (a sync turn, or the worker already at it) is no error,
    and neither is a lease or a step that fails: the worker finishes from what the removal
    recorded."""
    try:
        async with leases.cluster_lease(
            turn_lease_name(item.org, item.namespace, item.name), ttl_s=TURN_LEASE_TTL_S
        ):
            async with _retirement(item):
                return await work()
    except leases.LeaseBusy:
        return None
    except Exception as e:  # noqa: BLE001 — the removal is committed; the worker finishes it
        log.warning("knowledge.source.remove: %s %s stopped: %s", doing, item.source_id, e)
        return None


async def retire_removed(src: KnowledgeSource) -> int:
    """What a removal does for an assigned source once its row is inactive and its entry
    queued: retire its copies for at most REQUEST_SECONDS (`_in_request`), and answer how
    many are still live (`copies_left`)."""
    item = _assigned_entry(src)
    deadline = time.monotonic() + REQUEST_SECONDS
    await _in_request(
        item,
        "retiring",
        lambda: retire_copies(item, lambda: time.monotonic() >= deadline, decided_of(item, src)),
    )
    return await copies_left(item)


async def remove_removed(src: KnowledgeSource, change: Change, *, assigned: bool) -> int:
    """What a removal with its documents does once its change is written and its row
    inactive: remove its copies for good (`remove_for_good`) for at most REQUEST_SECONDS
    (`_in_request`), and answer how many live ones are left that no legal hold keeps.
    `src` is the source whose `home` holds the copies, or one assigned to a worker
    subject, whose copies are in its key range at each of its homes."""
    uploaded = is_assigned(src)
    # The entry names the source for the turn lease and the governance journal alone: a
    # namespace source queues none, and `remove_for_good` reads where the copies live
    # from `src`, never from the entry.
    item = (
        _assigned_entry(src)
        if uploaded
        else queue.Retirement(
            src.org, src.namespace, src.name, src.source_id, src.kind, home(src)[0]
        )
    )
    decided = document_removals.decided_for(src, RECORDED[queue.REMOVED][1])
    out = await _in_request(
        item,
        "removing",
        lambda: remove_for_good(src, change, decided=decided, assigned=assigned, uploaded=uploaded),
    )
    if uploaded:
        homes = await mirrors.assigned_homes(src)
        left = sum([await copies_left_at(src, at) for at in homes])
    else:
        with sequential_reads():
            left = await store.count_documents(src.org, *home(src))
    return max(0, left - (out.held if out is not None else 0))


async def copies_left(item: queue.Retirement) -> int:
    """How many live copies the assigned source `item` names holds. Under the Postgres
    authority the count adds the copies whose newest commit has not reached ClickHouse
    yet. It can count a copy twice (one published between the two ClickHouse reads) or
    count one whose tombstone is not yet published; past ASSIGNED_PAGE owed copies it is
    a lower bound."""
    with sequential_reads():
        # Postgres first: once it names nothing owed, every copy that was owed is in
        # ClickHouse, so the count sees it.
        owed = set(await _owed(item, "", ASSIGNED_PAGE))
        if owed:
            owed -= set(
                await store.assigned_held(item.org, item.home, item.source_id, sorted(owed))
            )
        live = await store.count_assigned_copies(item.org, item.home, item.source_id)
    return live + len(owed)


async def copies_left_at(src: KnowledgeSource, home: str) -> int:
    """How many live copies the assigned source `src` holds at `home`, one of the places
    they can live (`mirrors.assigned_homes`), as `copies_left` counts them."""
    return await copies_left(dataclasses.replace(_assigned_entry(src), home=home))


async def holding_at(org: str, home: str, source_ids: Sequence[str]) -> set[str]:
    """Which of the assigned sources `source_ids` hold a live copy at `home`, as
    `copies_left` counts them, for all of them at once: one Postgres read of those with a
    copy owed, then one ClickHouse count of the others' copies
    (`store.count_copies_by_source`). A copy owed is held whether ClickHouse holds it yet
    or not, so a source with one needs no count."""
    ranges = {assigned_prefix(source_id): source_id for source_id in source_ids}
    with sequential_reads():
        # Postgres first, as `copies_left` reads it.
        owed = await documents.prefixes_owed(org, home, sorted(ranges), SYNC_WORKER_ACTOR)
        held = {ranges[prefix] for prefix in owed}
        counted = await store.count_copies_by_source(
            org, home, [source_id for source_id in ranges.values() if source_id not in held]
        )
    return held | counted.keys()


async def copies_at(item: queue.Retirement, uris: list[str]) -> list[str]:
    """Which of `uris`, each an address of the assigned source `item` names, are its live
    copies, in address order: those ClickHouse holds and, under the Postgres authority,
    those whose newest commit has not reached ClickHouse yet."""
    # Postgres first: a copy it no longer names as owed is in ClickHouse by then.
    owed = await documents.copies_owed_at(item.org, item.home, uris, SYNC_WORKER_ACTOR)
    with sequential_reads():  # a replica behind an upload would say not held
        held = await store.assigned_held(item.org, item.home, item.source_id, uris)
    return sorted({*owed, *held})


async def copies_whole(
    src: KnowledgeSource, item: queue.Retirement, uris: Sequence[str]
) -> list[str]:
    """`copies_at` of `uris`, addresses of the assigned source `src` where `item` retires
    its copies, with the live copies of the later parts of each email thread whose first
    part's copy, live or deleted, is at one of them, in address order: a thread is retired
    whole, also once its first part is gone, as a build that writes no thread retires a
    first part alone. The parts are those its first part's head counts
    (`email_thread.parts_of`), read in as few statements as one form field's bound allows
    (`ch_params.chunks`): a page of long threads names more addresses than one field
    holds."""
    held = set(await copies_at(item, list(uris)))
    parts: list[str] = []
    for head in (await document_state.head_facts(src.org, item.home, uris)).values():
        document_id = head.metadata.get(DOCUMENT_ID_KEY)
        if isinstance(document_id, str):
            parts.extend(
                copy_uri(src, email_thread.part_id(document_id, n))
                for n in range(1, email_thread.parts_of(head.metadata))
            )
    for chunk in ch_params.chunks(parts):
        held.update(await copies_at(item, chunk))
    return sorted(held)


def _aged(item: queue.Retirement) -> bool:
    """Whether a write sent before the entry was queued has landed by now: the entry is
    older than a sync turn's bound plus one statement's."""
    age = utc_now() - datetime.fromisoformat(item.queued_at)
    bound = settings.knowledge_source_sync_max_pass_seconds + CLEAR_MARGIN_SECONDS
    return age.total_seconds() > bound


def _uploaded(item: queue.Retirement, current: KnowledgeSource | None) -> bool:
    """Whether the copies `item` retires are a worker's uploads: the registration of its
    source id, `current`, is an assignment, mirrored or not."""
    return current is not None and current.source_id == item.source_id and is_assigned(current)


async def _settled(item: queue.Retirement, current: KnowledgeSource | None) -> bool:
    """Whether nothing of the source is left to retire; `current` is the latest
    registration of its name. The caller holds the sources lease and reads
    sequentially."""
    if item.assigned:
        # An empty range alone does not clear the entry: an upload in flight at the
        # removal lands after it, so the entry also outlives a sync turn. Under the
        # Postgres authority nothing of the range may still wait on its publication,
        # a tombstone included: the live commit under it would land with nothing over
        # it. Postgres first, as a publication lands in ClickHouse before it settles.
        if not _aged(item) or await _owed(item, "", 1, tombstones=True):
            return False
        return not await store.assigned_copies(item.org, item.namespace, item.source_id, "", 1)
    # A mirrored assignment's copies are uploads too, each a request of its own, which
    # the turn's lease does not hold: the entry outlives a sync turn as above.
    if _uploaded(item, current) and item.queued_at and not _aged(item):
        return False
    if await store.count_documents(item.org, *home(item.source())):
        return False
    if await documents.publications_owed(item.org, item.home, mirror_uri_suffix(item.source_id)):
        _failure()
        return False
    return True


async def _finish(item: queue.Retirement) -> None:
    async with source_ops.sources_lease(item.org, item.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(item.org, item.namespace)
            if not await queue.pending(item):
                return
            current = await store.latest_source(item.org, item.namespace, item.name)
            if _blocks_retirement(item, current):
                return
            if not await _settled(item, current):
                return
        if current is not None and current.source_id == item.source_id and current.pending_delete:
            await store.insert_source(dataclasses.replace(current, pending_delete=False))
        await queue.write(item, pending=False)
