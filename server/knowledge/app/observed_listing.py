"""The listing pass of an observed source (docs/architecture/document-sources.md, Observed
access): each presenter's own account lists the items it opens on the source's cadence,
and each item is stored once, in the namespace's mirror, read by the presenters whose
current listing holds it.

A pass runs as the source's sync turn, with no request auth, and only once every live
process runs `observed.LISTING_MIGRATION`, so no listing or set row names a person while
a process whose erasure knows neither table could run one. It first admits the waiting
presenters the source's rate can list at its cadence, in the order they presented
(`observed.admitted`), the rate checked against the requests each presenter's last
complete listing sent. Then it lists each presenter that is due: at once until their
first listing completes or fails, then a cadence after their last listing. The listings
and the standings reads after them start only in the turn's listing part, the first
`observed.LISTING_PHASE_SHARE` of what is left of the pass's phase, the share the rate
check counts on (`observed_cadence.listing_share`), so storing what they listed has the
rest in every pass, one with more listings due than the rate counts on included. Before a
presenter's listing it reads the person's own standing (`presenters.still_presents`): one
who is deactivated or no longer reads the collection is set `stopped` and their account
makes no request; a failed read skips them for the pass and leaves their row, so their
last listing ages past the bound. A listing runs through the presenter's own connected
account (`connected_accounts.presenter_access`) in an upstream draw scope keyed by their
connection, so every request counts against their own credential, and the requests it
drew are the ones counted. It writes its rows a page at a time under a new pass id and
moves the presenter's `complete_pass` to it only once it completes; a listing that fails,
or one that lists nothing where the last one listed items, sets `listing_failed_at` and
leaves the last complete one standing. For a kind whose listing is not a complete
enumeration, an item the last listing held and this one lacks stays in the presenter's
listing while a lookup through their account still opens it; a lookup that fails fails
the listing. The listings' pointers are written as soon as the listings end. Every other
presenter whose current listing counts toward an item's set is then checked the same
way while the listing part has time, from where the last pass's checks stopped, so a
person who left while their listing was not due counts toward no set from the first pass
that reaches them. Every listing no presenter row names that began before the pass is
deleted (`store.delete_superseded`).

Then the source's current listings are read back whole, grouped by address, in one
streamed statement (`store.current_addresses`), and the wait of each item they do not
hold is dropped. An item a collection-wide source of the same upstream holds in the
source's own collection is covered (`source_covering.cover_for`): it is not stored, a
copy stored before is retired, and the pass counts it. An item only one presenter lists,
or one the kind reports private to one person, is held back unstored unless the source
offers the single-presenter opt-in and that presenter took it. Every other item's
presenter set is interned (`store.write_sets`) before any copy names it. Every stored
copy's list is then brought, with no embedding and only where it changed, to its item's
set, or to unread, which admits nobody, while no current listing holds the item or holds
it only held back or covered; a copy whose revision changed takes only what its stored
list and its set both admit until its fetch writes the set. Only then is each listed item
synced as the kind's sync syncs it (`sync.sync_item`): a copy at the listed revision is
skipped unless it is not searchable, marked to be fetched again or read too soon after
its revision for the kind (`ListingAdapter.refetch`), and every other item is fetched
once, through the first presenter that listed it, and written as the kind's sync writes
it, with what its composition left out, so the pass's bound stops fetches and never a
list. A pass whose fetches all ran retires every copy no current listing holds, or holds
only held back or covered: every copy once nobody presents. A listing of nothing where
the last one listed items fails and stays out of the current listings, so it retires
nothing. The presenter rows are written under the namespace's sources lease, each only
when no present or stop wrote it since the pass read it, so a person's own act always
wins.
"""

from __future__ import annotations

import dataclasses
import itertools
import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from server.clients import upstream_draw
from server.clients._checked_access import CheckedAccess
from server.code.app.index.pass_budget import PassBudget
from server.core import instances
from server.core.ch import sequential_reads
from server.core.datetimes import parse_iso_aware, utc_now
from server.core.error_summary import error_summary
from server.core.errors import ChecksRequiredError, EmbeddingRouteHeld, ValidationError
from server.knowledge.app import (
    connected_accounts,
    native_write,
    observed_cadence,
    presenters,
    source_covering,
    source_draw,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_mirror as mirror_turn
from server.knowledge.app.in_flight import InFlight
from server.knowledge.app.source_sync_notion import SKIPPED_BLOCKS, count_skipped
from server.knowledge.app.sources import sources_lease
from server.knowledge.domain import access_list, failures, observed
from server.knowledge.domain.kinds import ListedItem, NativeDocument
from server.knowledge.domain.sources import KnowledgeSource, is_observed, stored_uri
from server.knowledge.store import presenters as store
from server.observability import metrics, metrics_gauges
from server.settings import settings

log = logging.getLogger(__name__)

# Listing rows written in one insert.
LISTING_ROWS_PER_WRITE: Final = 1_000  # not a setting: a bound on one insert's size
# Addresses one read of a listing's dropped items answers.
ADDRESSES_PER_READ: Final = 1_000  # not a setting: a bound on one read's size
# Presenter sets one interning step takes: one read of those the mirror holds and one
# insert of the new ones.
SETS_PER_STEP: Final = 1_000  # not a setting: a bound on one step's statements
# Standings one pass reads at once for the presenters whose listing is not due.
STANDINGS_AT_ONCE: Final = 8  # not a setting: bounds the directory reads one pass has in flight
# The key of a turn's counts in the source's sync state: how its presenters' turns ended,
# the listing requests they took, and where the next pass's standings reads start.
KIND_STATE: Final = "observed_listing"
# The key, in a turn's counts, of the place among the presenters whose listing was not
# due, in person order, where the next pass reads standings from: a count, never a
# person.
STANDINGS_FROM: Final = "standings_from"


# While this process runs a source's turns, the source's listing record stays published
# through passes that hold the source's turns or skip it, for this many sync gaps (a pass
# and the interval after it, `_record_window_s`); a source the process no longer turns
# (removed, paused, or mirrored on a process without the deployment lease) drops out at the
# next publication.
_RECORD_PASSES: Final = 3  # not a setting: counted in sync passes, whose length an operator sets


def _record_window_s() -> int:
    """Seconds a source's listing record stays published while this process runs its
    turns: `_RECORD_PASSES` times the sum of knowledge_source_sync_interval_seconds and
    knowledge_source_sync_max_pass_seconds."""
    gap = (
        settings.knowledge_source_sync_interval_seconds
        + settings.knowledge_source_sync_max_pass_seconds
    )
    return _RECORD_PASSES * gap


def _due(row: store.PresenterRow, cadence_s: int, now: datetime) -> bool:
    """Whether a presenting row's listing is due: at once until their first listing
    completes or fails, then a cadence after their last listing, complete or failed."""
    tried = [row.listing_failed_at] if row.listing_failed_at is not None else []
    if row.complete_pass:
        tried.append(row.last_complete_listing_at)
    if not tried:
        return True  # never listed: the first listing runs at once
    return (now - max(tried)).total_seconds() >= cadence_s


class _Ended(StrEnum):
    """How a pass ended one presenter's turn."""

    LISTED = "listed"
    FAILED = "failed"
    SKIPPED = "skipped"  # their standing did not read: their row stays
    STOPPED = "stopped"  # deactivated, or no longer reads the collection


@dataclass(frozen=True, slots=True)
class _Turn:
    """One presenter's turn in a pass: how it ended, the upstream requests it drew, and
    for a complete listing its pass id and start."""

    ended: _Ended
    requests: int = 0
    pass_id: str = ""
    started: datetime = store.NEVER


@dataclass
class _Pass:
    """One pass of one observed source: its presenter rows by person as last read or
    written, the part of it its listings and standings reads start in (`_listing_part`),
    each standing it read (`presenters.still_presents`), the accounts its listings opened
    (None: one that did not open), what it counted, and where its standings reads start
    among the presenters whose listing was not due, which it moves to where they stopped
    (`STANDINGS_FROM`)."""

    src: KnowledgeSource
    adapter: observed_cadence.Adapter
    run: sync.Pass
    result: sync.TurnResult
    rows: dict[str, store.PresenterRow]
    listing: PassBudget
    standings_from: int = 0
    # What decides the items a collection-wide copy covers; None covers none.
    cover: source_covering.Cover | None = None
    standing: dict[str, bool | None] = field(default_factory=dict)
    accesses: dict[str, CheckedAccess | None] = field(default_factory=dict)
    ended: Counter[str] = field(default_factory=Counter)
    requests: int = 0


def _listing_part(run: sync.Pass) -> PassBudget:
    """The part of a turn its listings and standings reads start in: from now, the first
    observed.LISTING_PHASE_SHARE of what is left of the pass's phase, whose rest is
    storing what they listed."""
    return PassBudget(time.monotonic(), run.budget.stop_after).phase(
        1 - observed.LISTING_PHASE_SHARE
    )


def _presenter_scope(
    p: _Pass, row: store.PresenterRow
) -> AbstractContextManager[upstream_draw.DrawScope]:
    """The upstream draw scope of a presenter's requests: their own connection's budget,
    at the source's declared rate, waiting until the pass's end. It counts the requests
    drawn in it (`DrawScope.drawn`)."""
    return source_draw.sync_scope(
        p.src,
        deadline=sync.pass_end(p.run),
        credential_id=upstream_draw.credential_ref(
            connection_id=row.connection_id, source_id=p.src.source_id
        ),
    )


async def _access(p: _Pass, row: store.PresenterRow) -> CheckedAccess | None:
    """The presenter's own account, opened once a pass; None when it does not open, which
    fails their listing and fetches nothing through them."""
    if row.person in p.accesses:
        return p.accesses[row.person]
    access: CheckedAccess | None = None
    try:
        access = await connected_accounts.presenter_access(
            p.src, row.person, row.connection_id, deadline=sync.pass_end(p.run)
        )
    except Exception as e:  # noqa: BLE001 — one presenter's account must not stop the others
        log.info("observed listing: a presenter's account did not open: %s", error_summary(e))
    p.accesses[row.person] = access
    return access


# A turn's note while not every live process runs `observed.LISTING_MIGRATION`.
ROLLOUT_NOTE: Final = "listing waits until every Loom process runs this version"


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """An observed source's sync turn: its listing pass, run in its namespace's mirror
    (`run_pass`), from where the last pass's standings reads stopped, with the items it
    left to a collection-wide copy counted (`source_covering.COVERED_KEY`). `state` is the
    namespace row, which holds only its sync request; the turn's own state is under the
    mirror. While not every live process runs `observed.LISTING_MIGRATION`, the turn
    lists nothing and ends incomplete with ROLLOUT_NOTE: a process whose erasure knows
    neither listing table could erase a person, so no row of them is written."""
    result = sync.TurnResult()
    async with mirror_turn.in_mirror(src, state) as (src, detail, _stamp):
        result.mirror = src.mirror
        # Every pass reads the current listings and every copy whole; `full` is the
        # periodic full interval, which gives each given-up item its one more try.
        result.full = bool(detail.get("full")) or sync.full_due(detail)
        sync.start_waits(result, detail)
        if not await instances.fleet_at_cached(observed.LISTING_MIGRATION):
            result.complete = False
            mirror_turn.note(result, ROLLOUT_NOTE)
            return result
        cover = await source_covering.cover_for(src, detail)
        await run_pass(src, run, result, standings_from=_standings_from(detail), cover=cover)
        if cover is not None:
            result.kind_state[source_covering.COVERED_KEY] = cover.covered
    return result


def _standings_from(detail: Mapping[str, Any]) -> int:
    """Where the last pass's standings reads stopped (`STANDINGS_FROM`), 0 when it
    recorded none."""
    counts = detail.get(KIND_STATE)
    at = counts.get(STANDINGS_FROM) if isinstance(counts, dict) else None
    return at if isinstance(at, int) and at > 0 else 0


async def run_pass(
    src: KnowledgeSource,
    run: sync.Pass,
    result: sync.TurnResult,
    *,
    standings_from: int = 0,
    cover: source_covering.Cover | None = None,
) -> None:
    """One listing pass of the observed `src`, which names its mirror: admit, list, store
    and retire (the module's docstring), recording what it did in `result`; the standings
    of the presenters whose listing is not due are read from `standings_from` on, and
    `cover` decides the items a collection-wide copy covers (None covers none)."""
    adapter = observed_cadence.adapter_for(src)
    # What the copies this pass writes left out, by type: replaced each pass.
    result.kind_state[SKIPPED_BLOCKS] = {}
    rows = {r.person: r for r in await store.source_rows(src.org, src.source_id)}
    p = _Pass(src, adapter, run, result, rows, _listing_part(run), standings_from, cover)
    copies = await sync.stored_copies_with_room(src, result)
    recorded = max(
        (r.listing_requests for r in rows.values() if observed.joined(r.state)), default=0
    )
    requests = observed_cadence.requests_each(recorded, len(result.copies or ()), adapter.page_size)
    cadence = observed_cadence.cadence_of(src)
    started = utc_now()
    changed = _admitted(p, requests, cadence)
    due = [
        r
        for r in sorted(p.rows.values(), key=lambda r: (bool(r.complete_pass), r.person))
        if r.state == observed.PresenterState.PRESENTING and _due(r, cadence, started)
    ]
    turns = await _listed(p, due)
    for person, t in turns.items():
        p.ended[t.ended] += 1
        p.requests += t.requests
        if (row := _after(p.rows[person], t)) is not None:
            changed[person] = row
    # The pointers first: the listings the upstream answered are kept whatever follows.
    await _write_presenters(p, changed)
    await _write_presenters(p, await _stopped_while_listed(p, turns))
    await _delete_superseded(p, started)
    await _write_presenters(p, _counted(p, await _store_current(p, copies)))
    result.kind_state[KIND_STATE] = {
        **{str(k): n for k, n in sorted(p.ended.items())},
        "requests": p.requests,
        STANDINGS_FROM: p.standings_from,
    }
    _record(p)


def _admitted(p: _Pass, requests: int, cadence: int) -> dict[str, store.PresenterRow]:
    """The waiting rows the source's rate can now list beside the presenting ones, each
    listing taking `requests` requests, in the order they presented, each as it is
    written `presenting`."""
    presenting = sum(r.state == observed.PresenterState.PRESENTING for r in p.rows.values())
    waiting = sorted(
        (r for r in p.rows.values() if r.state == observed.PresenterState.WAITING),
        key=lambda r: (r.consented_at, r.person),
    )
    n = observed.admitted(
        presenting=presenting,
        waiting=len(waiting),
        cadence_s=cadence,
        requests=requests,
        rate_rps=observed_cadence.presenter_rps(p.src, p.adapter),
        floor_s=observed_cadence.cadence_floor_s(),
        share=observed_cadence.listing_share(),
    )
    admitted = {
        r.person: dataclasses.replace(r, state=observed.PresenterState.PRESENTING.value)
        for r in waiting[:n]
    }
    p.rows |= admitted
    return admitted


async def _bounded(
    p: _Pass,
    rows: Sequence[store.PresenterRow],
    one: Callable[[store.PresenterRow], Coroutine[Any, Any, None]],
    at_once: int,
) -> int:
    """Run `one` for each of `rows`, in order, `at_once` at a time; how many started.
    Only this coroutine checks the budget: none starts once the pass's listing part is
    out of time (`_Pass.listing`); a stop starts none and is raised as it is, once those
    in flight end (`InFlight`)."""
    started = 0

    async def starts(flight: InFlight) -> None:
        nonlocal started
        for row in rows:
            await flight.room()
            if flight.error is not None or p.listing.exhausted():  # which checks for a stop
                return
            flight.start(one(row))
            started += 1

    await InFlight(at_once).run(starts)
    return started


async def _listed(p: _Pass, due: Sequence[store.PresenterRow]) -> dict[str, _Turn]:
    """Each due presenter's turn, in order, observed.LISTINGS_AT_ONCE at a time
    (`_bounded`); those the listing part has no time for are listed in a later pass."""
    turns: dict[str, _Turn] = {}

    async def one(row: store.PresenterRow) -> None:
        turns[row.person] = await _presenter_turn(p, row)

    await _bounded(p, due, one, observed.LISTINGS_AT_ONCE)
    return turns


async def _presenter_turn(p: _Pass, row: store.PresenterRow) -> _Turn:
    """One presenter's turn: their standing, then their listing."""
    standing = p.standing[row.person] = await presenters.still_presents(p.src, row)
    if standing is None:
        return _Turn(_Ended.SKIPPED)
    if not standing:
        return _Turn(_Ended.STOPPED)
    access = await _access(p, row)
    if access is None:
        return _Turn(_Ended.FAILED)
    pass_id = uuid.uuid4().hex
    started = utc_now()
    with _presenter_scope(p, row) as drawing:
        try:
            items = await _list(p, row, access, pass_id, started)
            if not p.adapter.complete_enumeration and row.complete_pass:
                items += await _still_open(p, row, access, pass_id, started)
            emptied = items == 0 and await _emptied(p, row, pass_id)
        except Exception as e:  # noqa: BLE001 — one presenter's listing must not stop the others
            log.info("observed listing: a presenter's listing failed: %s", error_summary(e))
            return _Turn(_Ended.FAILED, requests=drawing.drawn)
    if emptied:
        # A listing of nothing where the last one listed items is taken for a failure:
        # it retires nothing, and the last complete listing ages past the bound.
        return _Turn(_Ended.FAILED, requests=drawing.drawn)
    return _Turn(_Ended.LISTED, drawing.drawn, pass_id, started)


async def _emptied(p: _Pass, row: store.PresenterRow, pass_id: str) -> bool:
    """Whether the listing `pass_id`, which holds nothing, would replace one that held
    items: the presenter's last complete listing still holds a row. Read from that
    listing, never from the counts a pass wrote, which a present on an older build
    resets."""
    if not row.complete_pass:
        return False
    held = await store.dropped_addresses(
        p.src.org,
        p.src.source_id,
        row.person,
        before=row.complete_pass,
        now=pass_id,
        limit=1,
    )
    return bool(held)


async def _stopped_while_listed(
    p: _Pass, turns: Mapping[str, _Turn]
) -> dict[str, store.PresenterRow]:
    """Every presenting person whose current listing counts toward an item's set and who
    took no turn this pass, their standing read as a due presenter's is
    (`presenters.still_presents`), STANDINGS_AT_ONCE at a time while the listing part
    has time (`_bounded`). The reads go round the people in person order from where the
    last pass's stopped (`_Pass.standings_from`), which moves to where these stop, so a
    pass short of time reads the next people and every one is reached in turn. The rows of
    those who no longer present, as they are written `stopped`. A read that fails leaves
    the row, as it does for a due presenter."""
    rest = [
        r
        for r in p.rows.values()
        if r.state == observed.PresenterState.PRESENTING
        and r.complete_pass
        and r.person not in turns
    ]
    stopped: dict[str, store.PresenterRow] = {}

    async def one(row: store.PresenterRow) -> None:
        standing = p.standing[row.person] = await presenters.still_presents(p.src, row)
        if standing is False:
            p.ended[_Ended.STOPPED] += 1
            stopped[row.person] = dataclasses.replace(
                row, state=observed.PresenterState.STOPPED.value
            )

    rest.sort(key=lambda r: r.person)
    start = p.standings_from % len(rest) if rest else 0
    read = await _bounded(p, rest[start:] + rest[:start], one, STANDINGS_AT_ONCE)
    p.standings_from = (start + read) % len(rest) if rest else 0
    return stopped


def _listing_row(
    p: _Pass, row: store.PresenterRow, pass_id: str, item: ListedItem, at: datetime
) -> store.ListingRow:
    return store.ListingRow(
        org=p.src.org,
        namespace=p.src.namespace,
        source_id=p.src.source_id,
        presenter=row.person,
        pass_id=pass_id,
        address=item.address,
        edited_at=item.edited_at,
        listed_at=at,
    )


async def _list(
    p: _Pass, row: store.PresenterRow, access: CheckedAccess, pass_id: str, started: datetime
) -> int:
    """List everything the presenter's account opens under `pass_id`, written a page at a
    time; the items listed. A failed request raises."""
    page: list[store.ListingRow] = []
    items = 0
    async for item in p.adapter.list_for(access):
        page.append(_listing_row(p, row, pass_id, item, started))
        items += 1
        if len(page) >= LISTING_ROWS_PER_WRITE:
            await store.write_listing(page)
            page = []
    await store.write_listing(page)
    return items


async def _still_open(
    p: _Pass, row: store.PresenterRow, access: CheckedAccess, pass_id: str, started: datetime
) -> int:
    """For a kind whose listing is not a complete enumeration: each item the presenter's
    last complete listing held and this one lacks, written into this one while a lookup
    through their account still opens it; the items kept. A lookup that fails raises,
    which fails the listing."""
    kept = 0
    after = ""
    while True:
        dropped = await store.dropped_addresses(
            p.src.org,
            p.src.source_id,
            row.person,
            before=row.complete_pass,
            now=pass_id,
            after=after,
            limit=ADDRESSES_PER_READ,
        )
        page = [
            _listing_row(p, row, pass_id, ListedItem(address, None), started)
            for address in dropped
            if await p.adapter.lookup(access, address)
        ]
        await store.write_listing(page)
        kept += len(page)
        if len(dropped) < ADDRESSES_PER_READ:
            return kept
        after = dropped[-1]


def _after(row: store.PresenterRow, t: _Turn) -> store.PresenterRow | None:
    """The row a presenter's turn leaves: stopped; its pointer moved to a complete
    listing; or the listing's failure recorded. None when it changes nothing."""
    if t.ended == _Ended.STOPPED:
        return dataclasses.replace(row, state=observed.PresenterState.STOPPED.value)
    if t.ended == _Ended.LISTED:
        return dataclasses.replace(
            row,
            first_listing_state=observed.FirstListingState.COMPLETE.value,
            complete_pass=t.pass_id,
            last_complete_listing_at=t.started,
            listing_requests=t.requests,
        )
    if t.ended == _Ended.FAILED:
        first = row.first_listing_state
        if first == observed.FirstListingState.IN_PROGRESS:
            first = observed.FirstListingState.FAILED.value
        return dataclasses.replace(row, first_listing_state=first, listing_failed_at=utc_now())
    return None


async def _write_presenters(p: _Pass, changed: Mapping[str, store.PresenterRow]) -> None:
    """Write `changed` under the namespace's sources lease, each at a version above the
    stored one and only where the stored row is still the one the pass read: a present or
    a stop since keeps its own row. SourceGone once the source was removed."""
    if not changed:
        return
    async with sources_lease(p.src.org, p.src.namespace):
        await sync.require_current(p.src)
        with sequential_reads():
            stored = {r.person: r for r in await store.source_rows(p.src.org, p.src.source_id)}
        rows: list[store.PresenterRow] = []
        for person, row in sorted(changed.items()):
            now = stored.get(person)
            if now is None or now.version != p.rows[person].version:
                continue  # the person's own act wrote it since
            rows.append(dataclasses.replace(row, version=store.next_version(now)))
        await store.write(rows)
    # The rows as they stand now: the pass goes on from what a present or a stop wrote.
    p.rows = stored | {r.person: r for r in rows}


async def _delete_superseded(p: _Pass, started: datetime) -> None:
    """Delete the source's listings no presenter row names that began before the pass
    `started` (`store.delete_superseded`), once its pointers moved: the listing rows hold
    each presenter's current listing, and this pass's own until the next one."""
    try:
        await store.delete_superseded(p.src.org, p.src.source_id, before=started)
    except Exception as e:  # noqa: BLE001 — the next pass, else the TTL, deletes what this one left
        log.info("observed listing: superseded listings were not deleted: %s", error_summary(e))


@dataclass
class _Counts:
    """What the current listings hold for each presenter: the items stored for them, and
    those held back."""

    readable: Counter[str] = field(default_factory=Counter)
    held_back: Counter[str] = field(default_factory=Counter)


async def _store_current(p: _Pass, copies: Mapping[str, dict[str, str]]) -> _Counts:
    """Store what the source's current listings hold, read once
    (`store.current_addresses`): drop the wait of every item none holds, leave the items
    a collection-wide copy covers (`_uncovered`), intern the sets of the others not held
    back, bring every stored copy's list to its item's set (`_Plan`), sync each listed
    item (`_sync_listed`), then retire every stored copy the listings do not hold. Every
    list is written before any fetch, whatever the fetches meet: a fetch the pass's bound
    or a hold refuses stops the syncing alone, and leaves the retirements to a later pass.
    `copies`: the searchable stored copies by item id. The counts of what each
    presenter's listing holds."""
    counts = _Counts()
    current = await store.current_addresses(p.src.org, p.src.source_id)
    p.result.documents_seen = len(current)
    # The read is whole every pass, so an item it lacks is gone and its wait says nothing.
    listed_ids = {p.adapter.item_id(a.address) for a in current}
    p.result.waits = {k: v for k, v in p.result.waits.items() if k in listed_ids}
    offered = observed.single_presenter_offered(p.src)
    uncovered = await _uncovered(p, current)
    kept = [a for a in uncovered if not _held_back(p, a, counts, offered=offered)]
    sets = {a.set_id: a.presenters for a in kept}
    for step in itertools.batched(sets.items(), SETS_PER_STEP):
        await _interned(p, dict(step))
    plan = _Plan.of(p, kept)
    unwritten = await mirror_turn.refresh_lists(
        p.src, p.result.copies or (), plan.list_of, plan.is_behind
    )
    if unwritten:
        mirror_turn.note(p.result, mirror_turn.unwritten_note(unwritten))
    if await _synced(p, plan, copies) and p.result.complete:
        await sync.retire_absent(p.src, plan.listed, _gone, p.run, p.result)
    _count_stored(p, kept, copies, counts)
    return counts


async def _interned(p: _Pass, sets: Mapping[str, Sequence[str]]) -> None:
    """Intern each of `sets` (set id -> its presenters) the mirror does not hold yet,
    before any copy names it."""
    known = await store.known_sets(p.src.org, p.src.mirror, sets.keys())
    await store.write_sets(
        p.src.org, p.src.mirror, {k: v for k, v in sets.items() if k not in known}, at=utc_now()
    )


@dataclass
class _Plan:
    """What the current listings' items that are not held back ask of the stored copies,
    each copy keyed by its stored address: the list of each copy of a listed item, its
    presenter set (`targets`); the copies whose revision changed (`behind`); each stored
    item's address by item id (`listed`, what retirement keeps); and every listed item,
    in order, with its address and its set (`items`)."""

    targets: dict[str, access_list.AccessList] = field(default_factory=dict)
    behind: set[str] = field(default_factory=set)
    listed: dict[str, str] = field(default_factory=dict)
    items: list[tuple[observed.ListedAddress, str, access_list.AccessList]] = field(
        default_factory=list
    )

    @classmethod
    def of(cls, p: _Pass, kept: Sequence[observed.ListedAddress]) -> _Plan:
        by_uri = {c["source_uri"]: c for c in p.result.copies or ()}
        plan = cls()
        for a in kept:
            uri = stored_uri(p.src, a.address)
            target = access_list.AccessList(presenters=a.set_id)
            plan.items.append((a, uri, target))
            if (copy := by_uri.get(uri)) is None:
                continue
            plan.listed[copy["file_id"]] = uri
            plan.targets[uri] = target
            if _revision_changed(copy, a):
                plan.behind.add(uri)
        return plan

    def list_of(self, copy: Mapping[str, str]) -> access_list.AccessList:
        """A stored copy's list: its item's set, or unread, which admits nobody, while no
        current listing holds it, or holds it only held back."""
        return self.targets.get(copy["source_uri"], access_list.UNREAD)

    def is_behind(self, copy: Mapping[str, str]) -> bool:
        """Whether a copy's revision changed: it takes only what its stored list and its
        set both admit (`access_list.common`: its set while that did not change, nobody
        while it did) until its fetch writes the set, so a fetch that waits or is given up
        leaves no presenter who lost the item reading it. A copy at its listed revision
        takes its set at once, whether or not it is fetched again: every member listed
        that revision."""
        return copy["source_uri"] in self.behind


async def _synced(p: _Pass, plan: _Plan, copies: Mapping[str, dict[str, str]]) -> bool:
    """Sync each listed item of `plan`, in order (`_sync_listed`); False once the turn
    must stop, which leaves the rest to a later pass."""
    for a, uri, target in plan.items:
        if not await _sync_listed(p, a, uri, target, copies):
            return False
    return True


async def _uncovered(
    p: _Pass, current: Sequence[observed.ListedAddress]
) -> list[observed.ListedAddress]:
    """The addresses of `current` no collection-wide copy covers, decided a page at a time
    before any is held back (`Cover.prefetch`): a covered item is counted and not stored,
    and, since it joins no stored item, a copy stored before is retired with the absent
    ones."""
    if p.cover is None or not current:
        return list(current)
    uris = {a.address: stored_uri(p.src, a.address) for a in current}
    await p.cover.prefetch(uris.values())
    kept: list[observed.ListedAddress] = []
    for a in current:
        if await p.cover.covers(uris[a.address]):
            p.cover.leave("")  # its stored copy is retired with the absent ones
        else:
            kept.append(a)
    return kept


async def _gone(_item_id: str) -> bool:
    """An item no presenter's current listing holds is gone from the source: the
    listings, and each lookup an incomplete one took, are the evidence."""
    return True


def _held_back(p: _Pass, a: observed.ListedAddress, counts: _Counts, *, offered: bool) -> bool:
    """Whether the item `a` is held back unstored (`observed.held_back`), counted as such
    for each presenter that lists it. A presenter's opt-in counts only while the source
    offers it (`offered`); one whose row the pass does not hold took none."""
    private = p.adapter.private_to_one(ListedItem(a.address, a.edited_at))

    def opted_in(person: str) -> bool:
        row = p.rows.get(person)
        return offered and row is not None and row.single_presenter_opt_in

    held = observed.held_back(a.presenters, private, opted_in)
    if held:
        counts.held_back.update(a.presenters)
    return held


def _count_stored(
    p: _Pass,
    kept: Sequence[observed.ListedAddress],
    copies: Mapping[str, dict[str, str]],
    counts: _Counts,
) -> None:
    """Count each of `kept` stored for each presenter that lists it: its copy was
    searchable when the pass read the copies (`copies`, by item id), or the pass wrote it.
    An item still to be fetched, waiting or given up counts as neither stored nor held
    back."""
    written = p.result.addresses_touched
    for a in kept:
        item_id = p.adapter.item_id(a.address)
        if item_id in copies or stored_uri(p.src, a.address) in written:
            counts.readable.update(a.presenters)


def _revision_changed(copy: Mapping[str, str], a: observed.ListedAddress) -> bool:
    """Whether the listing gives `a` a revision other than its stored copy's; an item
    listed with no edit time keeps its copy."""
    if a.edited_at is None:
        return False
    return parse_iso_aware(copy.get("source_revision")) != a.edited_at


def _revision_of(a: observed.ListedAddress, prior: Mapping[str, str] | None) -> str:
    """The revision `a` is synced at: its stored copy's own stamp while the listing gives
    it no other (`_revision_changed`), so `sync.unchanged_copy` finds the copy current
    however the store wrote the stamp; else the listed edit as the stores write it, ''
    when none was listed."""
    if prior is not None and not _revision_changed(prior, a):
        return prior["source_revision"]
    return sync.stamp_of(a.edited_at) if a.edited_at is not None else ""


async def _sync_listed(
    p: _Pass,
    a: observed.ListedAddress,
    uri: str,
    target: access_list.AccessList,
    copies: Mapping[str, dict[str, str]],
) -> bool:
    """Sync the listed item `a` as the kind's sync syncs each item it lists
    (`sync.sync_item`), its searchable stored copy (`copies`) the prior: a copy at the
    listed revision is skipped, unless it is not searchable, is marked to be fetched
    again (`sync.unchanged_copy`) or the kind reads it again (`ListingAdapter.refetch`),
    its links queued when they are behind its text; any other item is fetched once,
    through the first of its presenters whose account opens, opened only then and only
    while the pass's bound has room, and written with its presenter set (`target`).
    False when the turn must stop listing."""
    item_id = p.adapter.item_id(a.address)
    if item_id is None:
        p.result.unconverted_for("no_address")
        return True
    prior = copies.get(item_id)
    f = {"id": item_id, "modifiedTime": _revision_of(a, prior)}
    refetch = prior is not None and p.adapter.refetch(prior, f["modifiedTime"])
    via: list[tuple[store.PresenterRow, CheckedAccess]] = []

    async def opened() -> str:
        if p.run.spent():
            return ""  # the item step stops on the bound before any account opens
        if (found := await _fetcher(p, a)) is None:
            return "settled"  # no presenter's account opens: the next pass tries again
        via.append(found)
        return ""

    async def fetch_and_write() -> str:
        row, access = via[0]
        return await _fetched(p, f, a.address, uri, target, row, access)

    return await sync.sync_item(
        p.src,
        f,
        uri,
        prior,
        p.run,
        p.result,
        fetch_and_write,
        before_fetch=opened,
        refetch=refetch,
    )


async def _fetched(
    p: _Pass,
    f: dict[str, Any],
    address: str,
    uri: str,
    target: access_list.AccessList,
    row: store.PresenterRow,
    access: CheckedAccess,
) -> str:
    """Fetch the item at `address` through `row`'s open `access` and write it at `uri`
    with its presenter set (`target`); the outcome `sync.sync_item` takes."""
    read_at = utc_now()
    try:
        with _presenter_scope(p, row):
            fetched = await p.adapter.fetch(access, address)
    except Exception as e:  # noqa: BLE001 — one item's fetch must not stop the others
        return _fetch_failed(p, f, row.person, e)
    doc = dataclasses.replace(fetched.doc, source_uri=uri, access=target)
    return await _write(p, f, doc, fetched.left_out, read_at)


def _fetch_failed(p: _Pass, f: dict[str, Any], person: str, error: Exception) -> str:
    """The outcome of a fetch through `person`'s account that raised `error`, as the kind
    reads it (`failure_of`): given up on the item's revision, or waiting, and no later
    request through that account in the pass where the kind says so. An error the kind
    does not know waits as a failed fetch."""
    failed = p.adapter.failure_of(error)
    if failed is None:
        reason = failures.failed_reason("fetch_failed", error)
        return sync.wait(f, p.result, reason, type(error).__name__)
    if failed.account_done:
        p.accesses[person] = None  # nothing more through this account
    if failed.final:
        return sync.give_up(f, p.result, failed.reason)
    return sync.wait(f, p.result, failed.reason, failed.error)


async def _fetcher(
    p: _Pass, a: observed.ListedAddress
) -> tuple[store.PresenterRow, CheckedAccess] | None:
    """The presenter a new revision of `a` is fetched through, with their open account:
    the first that listed it, else the next whose account this pass opened; the first is
    opened when none was, once this pass read their standing as presenting. None when
    none opens."""
    order = [a.first, *(person for person in a.presenters if person != a.first)]
    for person in order:
        access, row = p.accesses.get(person), p.rows.get(person)
        if access is not None and row is not None:
            return row, access
    row = p.rows.get(a.first)
    if row is None or a.first in p.accesses or not p.standing.get(a.first):
        return None
    access = await _access(p, row)
    return (row, access) if access is not None else None


async def _write(
    p: _Pass,
    f: dict[str, Any],
    doc: NativeDocument,
    left_out: Mapping[str, int],
    read_at: datetime,
) -> str:
    """Write a fetched item as the kind's sync writes it (`native_write.write_native`),
    with its read time and what its composition left out (`left_out`), which a written
    copy adds to the turn's (`source_sync_notion.count_skipped`)."""
    await sync.require_current(p.src)
    metadata: dict[str, Any] = {"read_at": sync.stamp_of(read_at)}
    if left_out:
        metadata[SKIPPED_BLOCKS] = dict(left_out)
    try:
        written = await native_write.write_native(p.src, doc, extra_metadata=metadata)
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, p.result, e)
    except EmbeddingRouteHeld as e:
        return sync.route_held(p.result, e)
    except ValidationError as e:
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, p.result, f"write_refused:{code}")
    except Exception as e:  # noqa: BLE001 — one item's write must not stop the others
        reason = failures.failed_reason("write_failed", e)
        return sync.wait(f, p.result, reason, type(e).__name__)
    if written == "written":
        count_skipped(p.result, left_out)
    return sync.counted(p.result, written == "written")


def _counted(p: _Pass, counts: _Counts) -> dict[str, store.PresenterRow]:
    """The presenting rows whose counts the pass changed, as they are written."""
    changed: dict[str, store.PresenterRow] = {}
    for person, row in p.rows.items():
        if row.state != observed.PresenterState.PRESENTING or not row.complete_pass:
            continue
        readable, held = counts.readable[person], counts.held_back[person]
        if (readable, held) != (row.readable_count, row.held_back_count):
            changed[person] = dataclasses.replace(
                row, readable_count=readable, held_back_count=held
            )
    return changed


# The gauges, published by the sync pass from what each turn recorded in this process.


@dataclass(frozen=True, slots=True)
class _Recorded:
    kind: str
    states: Mapping[str, int]
    stale_ratio: float
    requests: int
    at: float


_recorded: dict[str, _Recorded] = {}


def _record(p: _Pass) -> None:
    """Keep what this pass found of its source for the next publication: its presenters
    by state, its share of stale presenters and the listing requests it took. In memory,
    never a metric of the private turn itself."""
    now = utc_now()
    rows = list(p.rows.values())
    states = Counter(r.state for r in rows if r.state in observed.PresenterState)
    presenting = [r for r in rows if r.state == observed.PresenterState.PRESENTING]
    stale = sum(not observed.fresh(r, observed_cadence.listing_bound_s(), now) for r in presenting)
    prior = _recorded.get(p.src.source_id)
    _recorded[p.src.source_id] = _Recorded(
        kind=p.src.kind,
        states=dict(states),
        stale_ratio=stale / len(presenting) if presenting else 0.0,
        requests=p.requests + (prior.requests if prior else 0),
        at=time.time(),
    )


def publish(running: Sequence[KnowledgeSource]) -> None:
    """Publish the observed sources' gauges from what their turns in this process
    recorded, for those among `running`, the sources whose turns this process runs:
    presenters by state and the largest share of stale presenters, by kind; and add the
    listing requests recorded since the last publication, those of a source that drops
    out included. A source outside `running`, or whose record is older than
    `_record_window_s`, drops out."""
    live = {s.source_id for s in running if is_observed(s)}
    oldest = time.time() - _record_window_s()
    states: dict[tuple[str, str], int] = Counter()
    stale: dict[str, float] = {}
    for source_id, r in list(_recorded.items()):
        if r.requests:
            metrics.record_observed_listing_requests(r.kind, r.requests)
        if source_id not in live or r.at < oldest:
            del _recorded[source_id]
            continue
        _recorded[source_id] = dataclasses.replace(r, requests=0)
        for state, n in r.states.items():
            states[(r.kind, state)] += n
        stale[r.kind] = max(stale.get(r.kind, 0.0), r.stale_ratio)
    metrics_gauges.set_observed_presenters(dict(states), stale)


__all__ = [
    "ADDRESSES_PER_READ",
    "KIND_STATE",
    "LISTING_ROWS_PER_WRITE",
    "ROLLOUT_NOTE",
    "SETS_PER_STEP",
    "STANDINGS_AT_ONCE",
    "STANDINGS_FROM",
    "publish",
    "run_pass",
    "turn",
]
