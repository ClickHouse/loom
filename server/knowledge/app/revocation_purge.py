"""The purge of every copy a rolling source derived, once Loom learns that the source's
credential was revoked (docs/architecture/source-governance.md, "Revocation of a rolling
source").

A trigger that learns of a revocation (a connected account stopped, a shared credential's
token refused on two sync turns far enough apart, a worker's report that its access was
withdrawn) or of a rolling source's removal, after which its terms keep no copy, queues
the source under the sources lease it holds (`queue`): only a source that is rolling
(`rolling_ids`: a source under a window, a native one's from its kind and a worker-fed
one's from its terms in force, or one whose card computes the rung `rolling`), or whose
mode cannot be read then, and once. An entry already pending
keeps its earlier time, its walk and the cause of the records it wrote, and takes the
newer registry row a second revocation came from, with the homes that row reaches, and a
removal's cause. The entry is due `rolling_revocation_purge_s` after Loom learned of the
revocation or removal.

The governance worker runs the leg first in each pass (`run_leg`). It reads the queue in key
order, a page at a time, takes each page's entries by `due_by`, and starts no entry past its
share or once a purged table has an unfinished mutation. An entry whose source read its
upstream again since (a worker's turn ended without an error) is `cancelled`: its copies
are its own again. A newer registry row is no such evidence, as a pause writes one too.
So is a removal's entry whose row is still active: the removal failed after queuing it.
Otherwise the leg reads the source's mode again, but for a removed source's entry, whose
mode was read while its row was active: a source no longer rolling ends `not_rolling` and
keeps the restorable retirement it already has, and one whose mode or legal holds cannot be
read keeps its entry and purges nothing. An entry whose registry row is gone or whose name
another registration now holds is decided by the mode read when it was queued and found by
its own fields. Otherwise the leg walks the copies the source's sync wrote at each of its
homes (one a newer row adds meanwhile included), retired ones included but, by a name's
tag, not those deleted before the registration (an earlier registration's of the name),
`PURGE_SLICE` at a time. Each slice is privacy removed with the entry's removal cause
(`Revocation.removal_cause`: `source_removed` for an entry a removal queued, else
`credential_revoked`, set when the entry is written new; a held address gets a `deferred`
record with its hold numbers), then purged with the vector window closing by the entry's
`due_by`. Once the walk is over, the records a purge left `removed` are
purged again. The leg holds the sources lease `queue` runs under only for each decision on
an entry and each write of it, which it makes over the stored entry read again, so a
revocation queued meanwhile is kept.

The records of what the pass purged are written once every entry it reached is walked
(`document_removals.record_org`). Then each entry whose walk ended is finished until the
share is spent. When no record of the source is left `removed`, it deletes the read receipts
of the copies its records name, whatever source a receipt names (a recalled document's names
none), and those that name the source, keeping its position between passes; each delete
first writes the audit chain's `revoked` markers of the receipts it takes
(`receipt_markers.revoked`), so a sealed window's recount reads the removal as lawful. It
pulls each home's vector purge window in to the entry's bound, as the document purge worker
can have purged its records first. Then it files one `knowledge.source.copies_purged` audit
row, the receipt, naming the source, its counts and the holds that keep the rest, and the
entry is `done`, unless a home was added since its walk. A hold's release removes what it
kept (`revoked_verdicts`); each pass then reads the done entries a hold defers copies of,
and for each one some of whose records changed state since it last looked, deletes the read
receipts filed for the copies a release removed while the hold kept them
(`_clean_released`). A finish a later pass resumes deletes those of a copy released
meanwhile, and a new entry over a done one whose copies a hold defers takes over following
their release (`queue`).

Every write is idempotent: `privacy_remove` writes its records before its tombstones, the
next pass reads the records it wrote and purges again those still `removed`, and a receipt
already filed is not filed again, so a pass cut anywhere is run again whole."""

from __future__ import annotations

import dataclasses
import logging
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

from server.core import governance_journal
from server.core.ch import decision_reads, sequential_reads, set_query_tag
from server.core.datetimes import UNIX_EPOCH, as_aware_utc, utc_now
from server.core.logging_config import log_value
from server.erasure.app import receipt_markers
from server.knowledge.app import (
    document_removals,
    document_state,
    hold_release,
    legal_holds,
    source_windows,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import removals
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.removals import MECHANISM_OF_CAUSE, SOURCE_REMOVED, Removal
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import document_purge as purge_store
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store import revocation_queue as queue_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.revocation_queue import Cause, Revocation, removal_cause_of
from server.memory.app import read_receipts as receipts
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

PURGE_SLICE: Final = 200  # not a setting: addresses one removal and purge call names
REVOCATION_ACTOR: Final = "worker:knowledge-revocation-purge"
LEARNED: Final = "knowledge.source.revocation_learned"
_PURGE_PATH: Final = "knowledge.document_purge"


@dataclass
class Tally:
    """One pass of the leg: entries finished, left for a later pass (of those, the ones
    whose mode or legal holds were unread and the ones that raised), found no longer
    rolling, cancelled and unreadable, and the records it removed, purged and saw a hold
    defer; and the done entries some of whose deferred records a release moved, their
    released copies' read receipts deleted. `behind` only for work the next pass can do
    at once: its share spent, records a purge left to purge again (not those whose write
    failed), or a home added after a walk ended. What waits on a read or on another
    writer is left to the overdue gauge."""

    done: int = 0
    pending: int = 0
    mode_unread: int = 0
    holds_unread: int = 0
    failed: int = 0
    not_rolling: int = 0
    cancelled: int = 0
    unreadable: int = 0
    removed: int = 0
    purged: int = 0
    deferred: int = 0
    released: int = 0
    behind: bool = False

    def counts(self) -> dict[str, int]:
        """The leg's public counts."""
        return {"revocations_done": self.done, "revocations_pending": self.pending}

    def outcome(self) -> dict[str, int]:
        return {
            **self.counts(),
            "mode_unread": self.mode_unread,
            "holds_unread": self.holds_unread,
            "failed": self.failed,
            "not_rolling": self.not_rolling,
            "cancelled": self.cancelled,
            "unreadable": self.unreadable,
            "removed": self.removed,
            "purged": self.purged,
            "deferred": self.deferred,
            "released": self.released,
        }

    def any(self) -> bool:
        return bool(
            self.done or self.pending or self.not_rolling or self.cancelled or self.released
        )


async def rolling_ids(srcs: Sequence[KnowledgeSource]) -> frozenset[str]:
    """The ids of `srcs`, sources of one namespace, whose copies are rolling: one under a
    window (`source_windows.windows`: a native source whose sync turn writes its copies
    under one, a worker-fed source whose terms in force bound them), whatever its card
    computes, since a card whose words a release does not prove computes a lower rung
    while its copies are still kept only for the window; and one whose card computes the
    rung `rolling`, active or not (`catalog.computed_rungs`), the others' read together as
    decision statements: a purge is decided by them. Raises when their sync states or
    modes cannot be read."""
    from server.knowledge.app import catalog  # in-body: catalog's imports reach this module

    found = await source_windows.windows(srcs)
    windowed = {i for i, window in found.items() if window is not None}
    carded = [s for s in srcs if s.source_id not in windowed]
    if not carded:
        return frozenset(windowed)
    with sequential_reads(), decision_reads():
        rungs = await catalog.computed_rungs(carded[0].org, carded[0].namespace, carded)
    return frozenset(windowed | {i for i, rung in rungs.items() if rung.name == "rolling"})


async def is_rolling(src: KnowledgeSource) -> bool | None:
    """Whether the source's copies are rolling (`rolling_ids`); None when its sync state
    or mode cannot be read."""
    try:
        return src.source_id in await rolling_ids([src])
    except Exception as e:  # noqa: BLE001 — an unread mode decides nothing; the caller keeps the entry
        log.warning(
            "revocation purge: mode of %s unread: %s", log_value(src.source_id), type(e).__name__
        )
        return None


async def _copies_of(src: KnowledgeSource) -> tuple[tuple[str, ...], str, str] | None:
    """(homes, tag, prefix) of the source's copies: a worker source's by address prefix at
    each home its copies can be in whatever its access now (`mirrors.assigned_homes`), a
    native source's by tag at `domain.home`; None for a native source with no home, which
    holds no copy."""
    from server.knowledge.app import mirrors  # in-body: mirrors imports the sources ops

    if domain.is_assigned(src):
        return tuple(await mirrors.assigned_homes(src)), "", assigned_prefix(src.source_id)
    try:
        home, tag = domain.home(await mirrors.homed(src))
    except ValueError:
        return None
    return (home,), tag, ""


def _merged_homes(entry: Revocation, homes: Sequence[str]) -> tuple[str, ...]:
    """The entry's homes, then those of `homes` it does not name: an added home follows
    the entry's own, so the walk's position stays."""
    return tuple(dict.fromkeys((*entry.homes, *homes)))


async def queue(src: KnowledgeSource, *, cause: Cause, learned_at: datetime) -> bool:
    """Queue the revocation purge of `src` when it is rolling or its mode cannot be read;
    the caller holds the source's sources lease, and its principal is the learned row's
    actor. True when an entry was written, or one already pending carries `cause`: a
    removal retried after one that queued its entry and failed finds that entry standing.
    An entry already pending keeps its earlier time and its walk, and takes `src`'s row
    and the homes it reaches when the row is newer: an access switch since can have
    synced copies to a home the entry does not name. A removal (`source_removed`, queued
    while the row is still active) turns a pending entry's cause to its own, the earlier
    time, bound, walk and removal cause kept, since the leg reads no removed source's
    mode again. A new entry over a done one whose copies a hold still defers takes over
    the following of their release (`_clean_released`): its homes, its removal cause,
    the time its deferred records count from and the time its released copies' receipts
    are owed from. A source that is not rolling is left to the restorable retirement its
    trigger queued."""
    rolling = await is_rolling(src)
    if rolling is False:
        return False
    found = await queue_store.of_sources(src.org, src.namespace, [src.source_id])
    existing = found.get(src.source_id)
    if existing is not None and existing.state == "pending":
        removed = cause == SOURCE_REMOVED and existing.cause != SOURCE_REMOVED
        if existing.row_version >= src.version and not removed:
            return existing.cause == cause
        copies = await _copies_of(src)
        await queue_store.write(
            dataclasses.replace(
                existing,
                cause=SOURCE_REMOVED if removed else existing.cause,
                homes=_merged_homes(existing, copies[0] if copies is not None else ()),
                row_version=max(existing.row_version, src.version),
                mode_read=existing.mode_read or rolling is True,
            )
        )
        return True
    copies = await _copies_of(src)
    if copies is None:
        return False
    homes, tag, prefix = copies
    held = existing if existing and existing.state == "done" and existing.deferred else None
    if held is not None:
        homes = _merged_homes(held, homes)
    # To the second, so every answer and the receipt name the same times.
    learned = (as_aware_utc(learned_at) or utc_now()).replace(microsecond=0)
    entry = Revocation(
        org=src.org,
        namespace=src.namespace,
        name=src.name,
        source_id=src.source_id,
        kind=src.kind,
        homes=homes,
        tag=tag,
        prefix=prefix,
        cause=cause,
        learned_at=learned,
        due_by=learned + timedelta(seconds=int(settings.rolling_revocation_purge_s)),
        # The done entry's deferrals are found by the cause its records name.
        removal_cause=held.removal_cause if held else removal_cause_of(cause),
        mode_read=rolling is True,
        row_version=src.version,
        released_since=(held.released_since or held.learned_at) if held else None,
        deferred_since=(held.deferred_since or held.learned_at) if held else None,
    )
    await queue_store.write(entry)
    await audit.emit(
        LEARNED,
        org=src.org,
        namespace=src.namespace,
        actor=writer_actor(REVOCATION_ACTOR),
        subject={
            "source": src.name,
            "source_id": src.source_id,
            "cause": cause,
            "due_by": entry.due_by.isoformat(),
        },
    )
    return True


@dataclass
class _PassPurges:
    """The purges of one pass: the batches it purged whose records are not yet written,
    and their addresses, written once the pass has walked every entry it reached
    (`record`). `sent`: the pass sent a purge, whose postings delete it does not wait for;
    `stalled`: a purged table's unfinished mutation stopped the leg."""

    pass_id: str
    batches: list[document_removals.Purged] = field(default_factory=list)
    uris: set[tuple[str, str, str]] = field(default_factory=set)  # (org, home, address)
    sent: bool = False
    stalled: bool = False

    async def purge(
        self, entry: Revocation, home: str, records: Sequence[Removal], tally: Tally
    ) -> bool:
        """Purge the records of `home` this pass has not purged yet, the vector window
        closing by the entry's `due_by`. False, purging nothing, when a purged table has
        an unfinished mutation, another writer's or one a replica has yet to apply, which
        the purge's synchronous deletes would wait behind past the pass's share: read
        before each batch, as the purge worker reads it, the pass's own postings delete
        left out once it sent one."""
        group = [r for r in records if (entry.org, home, r.source_uri) not in self.uris]
        if not group:
            return True
        if await purge_store.unfinished_mutations(postings=not self.sent):
            self.stalled = True
            return False
        self.sent = True
        with governance_journal.not_journalled(_PURGE_PATH):
            batch = await document_removals.purge_batch(
                entry.org, home, group, self.pass_id, due_by=entry.due_by
            )
        self.uris.update((entry.org, home, r.source_uri) for r in group)
        self.batches.append(batch)
        # Holds that could not be read deferred nothing: the records stay `removed`.
        tally.deferred += 0 if batch.holds_unread else batch.deferred
        return True

    async def record(self, tally: Tally) -> set[str]:
        """Write the records of every purged batch, an org's together
        (`document_removals.record_org`). Answers the orgs some of whose records were not
        written: they stay `removed` for the next pass."""
        by_org: dict[str, list[document_removals.Purged]] = {}
        for b in self.batches:
            by_org.setdefault(b.org, []).append(b)
        unwritten: set[str] = set()
        for org, run in by_org.items():
            with governance_journal.not_journalled(_PURGE_PATH):
                answers = await document_removals.record_org(run, self.pass_id)
            if failed := next((a for a in answers if isinstance(a, Exception)), None):
                _noted(failed, org=org)
                unwritten.add(org)
            tally.purged += sum(a[0] for a in answers if not isinstance(a, Exception))
        return unwritten


async def run_leg(*, stop_at: float) -> Tally:
    """Each pending entry walked, a page at a time, none started past `stop_at`
    (monotonic) or once a purged table's unfinished mutation stalled the leg; then the
    records of what the pass purged written (`_PassPurges.record`), and each entry whose
    walk ended finished, none past `stop_at`: those left are walked and recorded, so the
    next pass finishes them with nothing to purge. Then, within `stop_at`, the done
    entries a hold defers copies of (`_clean_released`). A failed entry is noted on the
    pass and stays as it was; only an unread queue of pending entries raises."""
    set_query_tag("knowledge.revocation_purge")
    tally = Tally()
    purges = _PassPurges(uuid.uuid4().hex)
    walked = await _walk_queue(stop_at, purges, tally)
    unwritten = await purges.record(tally)
    for n, entry in enumerate(walked):
        if time.monotonic() >= stop_at:
            tally.pending += len(walked) - n
            tally.behind = True
            log.info("revocation purge: %d walked entries left to finish", len(walked) - n)
            break
        try:
            await _finish(entry, tally, stop_at=stop_at, written=entry.org not in unwritten)
        except Exception as e:  # noqa: BLE001 — one entry must not hold back every later one
            _failed(e, entry, tally)
    await _clean_released(stop_at, tally)
    if tally.unreadable:
        log.warning("revocation purge: %d entries this build cannot read", tally.unreadable)
    return tally


async def _walk_queue(stop_at: float, purges: _PassPurges, tally: Tally) -> list[Revocation]:
    """The pending entries in key-ordered pages, each page's by `due_by`, walked until
    `stop_at` or until a purged table's unfinished mutation stalls the leg; what is left
    then counted in one statement. The entries whose walk ended, to finish once the
    pass's records are written."""
    walked: list[Revocation] = []
    after = ("", "", "")
    while True:
        page = await queue_store.pending_page(after)
        tally.unreadable += page.rows - len(page.entries)
        entries = sorted(page.entries, key=lambda e: e.due_by)
        for n, entry in enumerate(entries):
            if purges.stalled or time.monotonic() >= stop_at:
                await _cut(page, len(entries) - n, purges, tally)
                return walked
            try:
                if (ended := await _walk(entry, stop_at, purges, tally)) is not None:
                    walked.append(ended)
            # PassStopped is a BaseException and passes through.
            except Exception as e:  # noqa: BLE001 — one entry must not hold back every later one
                _failed(e, entry, tally)
        if not page.full:
            return walked
        if purges.stalled:
            await _cut(page, 0, purges, tally)
            return walked
        after = page.last


async def _cut(page: queue_store.PendingPage, left: int, purges: _PassPurges, tally: Tally) -> None:
    """Count the entries a cut leg leaves pending: `left` of the page, and every pending
    row after it in one statement. Behind when the share is spent, not when an unfinished
    mutation of another writer stalled the leg, which the next pass waits out."""
    if page.full:
        left += await queue_store.pending_count(page.last)
    tally.pending += left
    tally.behind |= not purges.stalled


async def _source_row(entry: Revocation) -> KnowledgeSource | None:
    """The newest registry row of the entry's source, active or not; None once it is gone
    or its name belongs to another source."""
    with sequential_reads():
        row = await sources_store.latest_source(entry.org, entry.namespace, entry.name)
    return row if row is not None and row.source_id == entry.source_id else None


def _lease(entry: Revocation) -> AbstractAsyncContextManager[None]:
    """The sources lease of the entry's namespace, which `queue`'s callers hold: the leg
    takes it for each decision and each write of the entry, which it makes over the
    stored entry read again (`_with_newer_row`), so a revocation queued meanwhile is not
    lost."""
    return source_ops.sources_lease(entry.org, entry.namespace)


async def _with_newer_row(entry: Revocation) -> Revocation:
    """The entry with the newer registry row, and the mode read and the homes added with
    it, that a revocation moved its stored copy to since the leg read it, and the cause a
    removal turned it to, which keeps the row's version (`queue`); read under the sources
    lease (`_lease`), so the leg's older copy neither undoes the move nor ends before the
    added homes are walked."""
    found = await queue_store.of_sources(entry.org, entry.namespace, [entry.source_id])
    stored = found.get(entry.source_id)
    if stored is None:
        return entry
    removed = stored.cause == SOURCE_REMOVED and entry.cause != SOURCE_REMOVED
    if stored.row_version <= entry.row_version and not removed:
        return entry
    return dataclasses.replace(
        entry,
        cause=SOURCE_REMOVED if removed else entry.cause,
        homes=_merged_homes(entry, stored.homes),
        row_version=max(entry.row_version, stored.row_version),
        mode_read=entry.mode_read or stored.mode_read,
    )


async def _write_entry(entry: Revocation) -> Revocation:
    """`entry` written over any move made to its stored copy since the leg read it,
    under the sources lease; the entry written."""
    async with _lease(entry):
        entry = await _with_newer_row(entry)
        await queue_store.write(entry)
    return entry


async def _read_again_at(src: KnowledgeSource | None) -> datetime | None:
    """When the source last read its upstream with its access standing: when a worker
    source's turn last ended without an error (its sync state's `verified_at`). None while
    the last turn that ended reported its access revoked, and for any other source, which
    no revocation leaves reading (a connected source is never active again). A newer
    registry row is no such evidence: a pause or a discovery switch writes one too.
    A decision read: it cancels a purge, or keeps a released copy. Raises when the sync
    state cannot be read."""
    if src is None or not domain.is_assigned(src):
        return None
    with sequential_reads(), decision_reads():
        states = await sources_store.read_states(src.org, src.namespace, {src.name: src.source_id})
    detail = domain.json_object((states.get(src.name) or {}).get("detail", ""))
    state = schedule.turn_state(detail)
    return None if state.status == schedule.REVOKED else schedule.parsed_time(state.verified_at)


def _keyed_by_id(entry: Revocation) -> bool:
    """Whether the entry's copies are found by the source's own id (a worker source's
    address prefix, a mirrored source's id tag), not by the name's tag, which every
    registration of the name gives its copies."""
    return bool(entry.prefix) or entry.tag == domain.source_id_tag(entry.source_id)


async def _rolling(entry: Revocation, src: KnowledgeSource | None) -> bool | None:
    """Whether the entry's copies are to be purged: the source's mode read again, or for
    one whose row is gone or reused, which cannot be, the mode read when the entry was
    queued. Without its row, only copies found by the source's own id are walked: a
    name's tag also marks a later registration's copies. A removed source's entry was
    queued only for a rolling source, under its removal's lease while its row was
    active: the retired row's mode is not read again (`_cancelled_by` ends one whose row
    is still active)."""
    if src is not None:
        return True if entry.cause == SOURCE_REMOVED else await is_rolling(src)
    return entry.mode_read and _keyed_by_id(entry)


def _registered(entry: Revocation, src: KnowledgeSource | None) -> datetime:
    """When the registration whose copies a name's tag finds was registered: a copy the
    tag marks that was deleted before it is an earlier registration's of the name, as
    `add` refuses the name while such a copy is live. The epoch for copies found by the
    source's id."""
    if _keyed_by_id(entry) or src is None:
        return UNIX_EPOCH
    return as_aware_utc(src.created_at) or UNIX_EPOCH


async def _cancelled_by(entry: Revocation, src: KnowledgeSource | None) -> str:
    """What cancels the entry, whose copies are then the source's own again; '' when it
    stands. A removal's entry whose row is still active: the removal failed after it
    queued the entry, as under the sources lease, which the removal holds until it retires
    the row, none is still running. Any other once the source read its upstream again
    after Loom learned of the revocation (`_read_again_at`)."""
    if entry.cause == SOURCE_REMOVED:
        return "not removed" if src is not None and src.active else ""
    again = await _read_again_at(src)
    return "read again" if again is not None and again > entry.learned_at else ""


async def _judged(
    entry: Revocation, tally: Tally
) -> tuple[Revocation, KnowledgeSource | None] | None:
    """The entry, read again (`_with_newer_row`), and its source's row when its copies are
    to be walked; None for an entry cancelled (`_cancelled_by`), no longer rolling or whose
    mode is unread. Under the sources lease, so a revocation queued meanwhile is not
    overwritten by the decision."""
    async with _lease(entry):
        entry = await _with_newer_row(entry)
        src = await _source_row(entry)
        if why := await _cancelled_by(entry, src):
            await queue_store.write(dataclasses.replace(entry, state="cancelled"))
            tally.cancelled += 1
            _logged(f"cancelled, {why}", entry)
            return None
        rolling = await _rolling(entry, src)
        if rolling is False:
            await queue_store.write(dataclasses.replace(entry, state="not_rolling"))
            tally.not_rolling += 1
            _logged("not rolling", entry)
            return None
    if rolling is None:
        tally.mode_unread += 1
        _left(tally, entry, "mode unread")
        return None
    return entry, src


async def _walk(
    entry: Revocation, stop_at: float, purges: _PassPurges, tally: Tally
) -> Revocation | None:
    """Remove and purge the entry's copies at each of its homes from where an earlier
    pass stopped, then the records a purge left `removed`. The entry once its walk is
    over, to finish; None for one cancelled, no longer rolling or left pending."""
    set_query_tag("knowledge.revocation_purge")
    if (judged := await _judged(entry, tally)) is None:
        return None
    entry, src = judged
    cause = entry.removal_cause
    decided = document_removals.decided_for(src, MECHANISM_OF_CAUSE[cause])
    registered = _registered(entry, src)
    # A home a revocation from a newer row adds while the walk runs is walked too
    # (`_with_newer_row`).
    while entry.walked < len(entry.homes):
        home = entry.homes[entry.walked]
        try:
            held = await legal_holds.held_set(entry.org, home)
        except HoldsUnreadable:
            tally.holds_unread += 1
            _left(tally, entry, "holds unread")
            return None
        while uris := await _copies_page(entry, home, registered):
            done = await document_removals.privacy_remove(
                entry.org,
                home,
                uris,
                cause=cause,
                source=src,
                pass_id=purges.pass_id,
                actor=REVOCATION_ACTOR,
                held=held,
                decided=decided,
            )
            tally.removed += len(done.removed)
            tally.deferred += len(done.deferred)
            if not await purges.purge(
                entry, home, await _removed_records(entry, home, uris), tally
            ):
                # The slice's records stay `removed`: the next pass walks it again.
                _left(tally, entry, "a purged table's mutation unfinished")
                return None
            entry = await _write_entry(dataclasses.replace(entry, after_uri=uris[-1]))
            if time.monotonic() >= stop_at:
                _left(tally, entry, "pass share spent", behind=True)
                return None
        entry = dataclasses.replace(entry, walked=entry.walked + 1, after_uri="")
    for home in entry.homes:
        if not await _purge_left(entry, home, purges, tally):
            _left(tally, entry, "a purged table's mutation unfinished")
            return None
    return entry


async def _copies_page(entry: Revocation, home: str, registered: datetime) -> list[str]:
    """The next `PURGE_SLICE` addresses past the walk's position of the copies the
    source's sync wrote at `home`, live or deleted since `registered`: a retired copy holds
    chunks and vectors until it is purged."""
    with sequential_reads():
        page = await sources_store.sync_copies(
            entry.org,
            home,
            prefix=entry.prefix,
            tag=entry.tag,
            since=registered,
            live=True,
            after=entry.after_uri,
            limit=PURGE_SLICE,
        )
    return [uri for uri, _ in page]


async def _removed_records(entry: Revocation, home: str, uris: Sequence[str]) -> list[Removal]:
    """The newest record of the entry's cause of each of `uris` in state `removed`: what
    the slice's removal wrote, or a run before it that stopped short of its purge."""
    hashes = [address_sha256(u) for u in uris]
    found = await removals_store.records_of_cause(entry.org, home, hashes, entry.removal_cause)
    return [r for r in found.values() if r.state == "removed"]


async def _purge_left(entry: Revocation, home: str, purges: _PassPurges, tally: Tally) -> bool:
    """The source's records at `home` still `removed` once the walk is over (a residue
    that did not read clean, a pass cut before its records were written), purged again a
    page at a time, but for those this pass purged. False once a purged table's
    unfinished mutation stalls the leg."""
    after = ("", "")
    while page := await removals_store.removals_where(
        entry.org,
        home,
        state="removed",
        cause=entry.removal_cause,
        source_name=entry.name,
        after=after,
        limit=PURGE_SLICE,
    ):
        if not await purges.purge(entry, home, page, tally):
            return False
        if len(page) < PURGE_SLICE:
            return True
        after = (page[-1].address_sha256, page[-1].removal_id)
    return True


async def _finish(entry: Revocation, tally: Tally, *, stop_at: float, written: bool) -> None:
    """Once no record of the source is left `removed` at any home: the read receipts of
    its copies deleted (`_delete_receipts`), and when an earlier pass began the finish
    (or a done entry it replaced left copies a hold defers), those of each copy a release
    removed since (`_delete_released`); each home's vector purge window pulled in to the
    entry's `due_by` (`_close_windows`), then under the sources lease the receipt filed
    unless an earlier pass filed it and the entry written `done`, unless a revocation from
    a newer row added a home since the walk ended (`_with_newer_row`), which leaves the
    entry pending and the pass behind, as a receipts delete cut by `stop_at` does. Else
    the entry stays pending, behind when the pass wrote every record of its org
    (`written`): one whose write failed waits the failure's retry, not the shorter
    interval, for as long as the write keeps failing."""
    set_query_tag("knowledge.revocation_purge")
    began = utc_now()
    by_home = {home: await _state_counts(entry, home) for home in entry.homes}
    counts = sum(by_home.values(), Counter[str]())
    # The receipt counts a copy in the namespace's mirror only where a home other than the
    # namespace counted one: an assigned source walks the live mirror whether or not it
    # holds a copy there (`mirrors.assigned_homes`).
    mirrored = any(
        home != entry.namespace and (n["purged"] or n["deferred"]) for home, n in by_home.items()
    )
    if counts["removed"]:
        _left(tally, entry, "residue left", behind=written)
        return
    # The receipts of a copy a hold's release removes after `began` are the done entry's
    # later passes' to delete (`_clean_released`). Those of one released since an earlier
    # pass began the finish (or since the replaced done entry last looked) go here: the
    # counts above no longer count it deferred.
    resumed = entry.released_since
    entry = dataclasses.replace(entry, released_since=resumed or began)
    if (deleted := await _delete_receipts(entry, stop_at)) is None:
        _left(tally, entry, "pass share spent deleting read receipts", behind=True)
        return
    entry = deleted
    if resumed is not None:
        await _delete_released(entry, resumed)
        entry = dataclasses.replace(entry, released_since=began)
    holds = await _deferring_holds(entry) if counts["deferred"] else ()
    await _close_windows(entry, by_home)
    async with _lease(entry):
        entry = await _with_newer_row(entry)
        if entry.walked < len(entry.homes):
            _left(tally, entry, "a home added after its walk", behind=True)
            return
        done = dataclasses.replace(
            entry,
            state="done",
            removed=counts["purged"] + counts["deferred"],
            purged=counts["purged"],
            deferred=counts["deferred"],
            hold_ids=holds,
            done_at=utc_now().replace(microsecond=0),
        )
        if not await queue_store.receipt_filed(done):
            await _receipt(done, mirrored=mirrored)
        await queue_store.write(done)
    tally.done += 1
    _logged("done", done)


async def _state_counts(entry: Revocation, home: str) -> Counter[str]:
    """How many of the source's records at `home` changed since Loom learned of the
    revocation are in each state; the deferred ones since `deferred_since` for an entry
    that took over an earlier revocation's deferrals (`queue`)."""
    counts = Counter(
        await removals_store.state_counts(
            entry.org,
            home,
            cause=entry.removal_cause,
            source_name=entry.name,
            since=entry.learned_at,
        )
    )
    if entry.deferred_since is not None:
        earlier = await removals_store.state_counts(
            entry.org,
            home,
            cause=entry.removal_cause,
            source_name=entry.name,
            since=entry.deferred_since,
        )
        counts["deferred"] = earlier.get("deferred", 0)
    return counts


async def _counts(entry: Revocation) -> Counter[str]:
    """The entry's records in each state at all its homes (`_state_counts`)."""
    return sum([await _state_counts(entry, home) for home in entry.homes], Counter[str]())


async def _deferring_holds(entry: Revocation) -> tuple[int, ...]:
    """The holds, lowest first, that keep the source's records deferred at any home."""
    holds: set[int] = set()
    for home in entry.homes:
        holds.update(
            await removals_store.deferring_holds(
                entry.org,
                home,
                cause=entry.removal_cause,
                source_name=entry.name,
                since=entry.deferred_since or entry.learned_at,
            )
        )
    return tuple(sorted(holds))


async def _close_windows(entry: Revocation, by_home: Mapping[str, Counter[str]]) -> None:
    """Each home's vector purge window pulled in to close by the entry's `due_by`, where a
    record was purged: the document purge worker takes `removed` records of every cause,
    and while an unfinished mutation held the leg back it can have purged some of the
    source's with its own, later window. A window that closes by then already is kept."""
    for home, counts in by_home.items():
        if counts["purged"]:
            await purge_store.close_vector_window_by(
                entry.org, home, entry.due_by, actor=REVOCATION_ACTOR
            )


async def _clean_released(stop_at: float, tally: Tally) -> None:
    """The done entries a hold defers copies of, in key-ordered pages, each one's
    released copies' read receipts deleted (`_released_receipts`), none started past
    `stop_at`, which leaves the rest for the next pass and the pass behind. A failed page
    or entry is noted on the pass: the entry stays as it was, so the next pass deletes
    what this one did not. While no hold lets a copy go, a pass reads one page of the
    queue and one probe of each entry's records."""
    after = ("", "", "")
    while True:
        try:
            page = await queue_store.held_page(after)
        except Exception as e:  # noqa: BLE001 — the pass's own tally must still be answered
            pass_context.note_failure(e, "revocation purge")
            return
        for entry in page.entries:
            if time.monotonic() >= stop_at:
                tally.behind = True
                return
            try:
                await _released_receipts(entry, tally)
            except Exception as e:  # noqa: BLE001 — one entry must not hold back every later one
                pass_context.note_failure(e, "revocation purge")
                log.warning(
                    "revocation purge: released copies' receipts kept: source_id=%s %s",
                    log_value(entry.source_id),
                    type(e).__name__,
                )
        if not page.full:
            return
        after = page.last


async def _released_receipts(entry: Revocation, tally: Tally) -> None:
    """For a done entry one of whose records changed state since `released_since`, a
    hold's release having removed, purged or kept a copy it deferred: the read receipts of
    each copy `removed` or `purged` since then deleted (`_delete_released`); then, under
    the sources lease, the entry's counts and holds written again with `released_since`
    moved to when this began, unless a revocation queued since wrote a new entry. Nothing,
    and no count read, while no record moved (`changed_since`: one probe of its homes)."""
    set_query_tag("knowledge.revocation_purge")
    began = utc_now()
    since = entry.released_since or entry.learned_at
    if not await removals_store.changed_since(
        entry.org, entry.homes, cause=entry.removal_cause, source_name=entry.name, since=since
    ):
        return
    # Counted before the delete: an entry counting none deferred leaves the held page with
    # no copy left for a release to remove, and a release after the count is past `began`,
    # where the next pass's probe finds it.
    counts = await _counts(entry)
    await _delete_released(entry, since)
    holds = await _deferring_holds(entry) if counts["deferred"] else ()
    async with _lease(entry):
        found = await queue_store.of_sources(entry.org, entry.namespace, [entry.source_id])
        stored = found.get(entry.source_id)
        if stored is None or (stored.state, stored.learned_at) != ("done", entry.learned_at):
            return
        released = dataclasses.replace(
            stored,
            removed=counts["purged"] + counts["removed"] + counts["deferred"],
            purged=counts["purged"],
            deferred=counts["deferred"],
            hold_ids=holds,
            released_since=began,
        )
        await queue_store.write(released)
    tally.released += 1
    _logged("released copies' read receipts deleted", released)


async def _delete_released(entry: Revocation, since: datetime) -> None:
    """The read receipts of each copy whose record is `removed` or `purged` since `since`
    deleted by address at each home (`_delete_at`), as the finish deleted those of the
    copies it reached: a copy a hold kept stayed live and was read until its release."""
    limit = document_removals.MAX_ADDRESSES
    source = {"source_id": entry.source_id}
    for home in entry.homes:
        after = ""
        while page := await removals_store.source_addresses(
            entry.org,
            home,
            cause=entry.removal_cause,
            source_name=entry.name,
            since=since,
            after=after,
            limit=limit,
            states=("removed", "purged"),
        ):
            await _delete_at(entry, home, page, source)
            if len(page) < limit:
                break
            after = page[-1][0]


async def _delete_receipts(entry: Revocation, stop_at: float) -> Revocation | None:
    """The read receipts of the source's copies at each home, in both receipt stores, from
    where an earlier pass stopped. First those of each copy the walk reached, found by its
    removal record, which a pass cut anywhere keeps, `MAX_ADDRESSES` a statement
    (`_delete_at`); then those that name the source: a fetched or listed copy's, of a copy
    the walk did not reach too. The entry, saved with its position past its homes so that
    a retry of the finish deletes nothing again; None once `stop_at` passed after a page,
    its position saved for the next pass."""
    limit = document_removals.MAX_ADDRESSES
    source = {"source_id": entry.source_id}
    start = (entry.receipts_walked, entry.receipts_after)
    while entry.receipts_walked < len(entry.homes):
        home = entry.homes[entry.receipts_walked]
        while page := await removals_store.source_addresses(
            entry.org,
            home,
            cause=entry.removal_cause,
            source_name=entry.name,
            since=entry.learned_at,
            after=entry.receipts_after,
            limit=limit,
        ):
            await _delete_at(entry, home, page, source)
            entry = dataclasses.replace(entry, receipts_after=page[-1][0])
            if time.monotonic() >= stop_at:
                await _write_entry(entry)
                return None
            if len(page) < limit:
                break
        async with _receipts_path(entry.org, home, source):
            await receipts.delete_for_source(
                entry.org,
                home,
                entry.source_id,
                mark=receipt_markers.revoked(entry.source_id, entry.learned_at),
            )
        entry = dataclasses.replace(
            entry, receipts_walked=entry.receipts_walked + 1, receipts_after=""
        )
    if (entry.receipts_walked, entry.receipts_after) == start:
        return entry
    return await _write_entry(entry)


async def _delete_at(
    entry: Revocation,
    home: str,
    page: Sequence[tuple[str, str]],
    source: Mapping[str, str],
) -> None:
    """The read receipts of the copies at `page` (address hash, address) of `home`, in both
    receipt stores, whatever source they name: a recalled document's receipt (a search hit,
    a passage an ask gave the model) names its address and no source. A mirror's copy is
    also answered under the registry, the source's namespace, at its address without the
    mirror's `#<source id>`, so the recalled documents' receipts there go too, but at an
    address where the registry holds a document of its own (`_answered_alone`): such a
    receipt cannot say which of the two it read. `source` names the source on each
    governance record; each delete first writes the audit chain's `revoked` markers, under
    the source's id and the time the revocation was learned, which its audit row names."""
    org, registry = entry.org, entry.namespace
    mark = receipt_markers.revoked(entry.source_id, entry.learned_at)
    async with _receipts_path(org, home, source, [h for h, _ in page]):
        await receipts.delete_for_addresses(org, home, [u for _, u in page], mark=mark)
    if home == registry:
        return
    if answered := await _answered_alone(org, registry, [u for _, u in page]):
        hashes = [address_sha256(u) for u in answered]
        async with _receipts_path(org, registry, source, hashes, recalled_only=True):
            await receipts.delete_for_addresses(
                org, registry, answered, mark=mark, recalled_only=True
            )


async def _answered_alone(org: str, registry: str, uris: Sequence[str]) -> list[str]:
    """The addresses the mirror's copies at `uris` are answered under in `registry`, each
    without the mirror's `#<source id>` (the text before its last `#`), but those where
    `registry` holds a document of its own, deleted or not. A decision read: a document it
    misses loses its recalled receipts."""
    answered = sorted({a for u in uris if (a := u.rpartition("#")[0])})
    with decision_reads():
        own = await document_state.head_facts(org, registry, answered)
    return [a for a in answered if a not in own]


def _receipts_path(
    org: str,
    namespace: str,
    source: Mapping[str, str],
    addresses: Sequence[str] = (),
    *,
    recalled_only: bool = False,
) -> AbstractAsyncContextManager[list[str]]:
    """The journal path of a delete of the source's read receipts in `namespace`. Its
    record names the source (`source`) and, for a delete by address, the addresses'
    SHA-256 (a record per page of them) and whether it took recalled documents' receipts
    alone, so a restore to a point after it can take the rows out again."""
    body = (
        governance_journal.paged("addresses", addresses, **source, recalled_only=recalled_only)
        if addresses
        else dict(source)
    )
    return governance_journal.removal(
        "knowledge.revocation_receipts",
        org=org,
        namespace=namespace,
        body=body,
        actor=REVOCATION_ACTOR,
    )


async def _receipt(entry: Revocation, *, mirrored: bool) -> None:
    """One `removals.COPIES_PURGED` audit row in the source's namespace, where its admins
    read the audit log, naming the entry's removal cause and its mechanism, and whether
    its counts count a copy in the namespace's mirror (`mirrored`). Raises when the row is
    not written: the entry stays pending."""
    assert entry.done_at is not None
    cause = entry.removal_cause
    subject = removals.receipt_subject(
        source=entry.name,
        source_id=entry.source_id,
        kind=entry.kind,
        cause=cause,
        mechanism=MECHANISM_OF_CAUSE[cause],
        removed=entry.removed,
        deferred=entry.deferred,
        done_at=entry.done_at.isoformat(),
        mirrored=mirrored,
        learned_at=entry.learned_at.isoformat(),
        due_by=entry.due_by.isoformat(),
        late=entry.done_at > entry.due_by,
        purged=entry.purged,
        hold_ids=entry.hold_ids,
    )
    await audit.emit_strict(
        removals.COPIES_PURGED,
        org=entry.org,
        namespace=entry.namespace,
        actor=REVOCATION_ACTOR,
        subject=subject,
    )


def _left(tally: Tally, entry: Revocation, why: str, *, behind: bool = False) -> None:
    """Count an entry left pending; `behind` when the next pass can go on with it at once."""
    tally.pending += 1
    tally.behind |= behind
    _logged(f"left pending, {why}", entry)


def _failed(e: Exception, entry: Revocation, tally: Tally) -> None:
    """Note an entry that raised on the pass; it stays pending."""
    pass_context.note_failure(e, "revocation purge")
    log.warning(
        "revocation purge: failed: source_id=%s %s", log_value(entry.source_id), type(e).__name__
    )
    tally.pending += 1
    tally.failed += 1


def _noted(e: Exception, *, org: str) -> None:
    """Note a write of purged records that raised on the pass; they stay `removed`, which
    the entry's finish reads as residue."""
    pass_context.note_failure(e, "revocation purge")
    log.warning("revocation purge: records unwritten: org=%s %s", log_value(org), type(e).__name__)


def _logged(outcome: str, entry: Revocation) -> None:
    log.info(
        "revocation purge: %s: source_id=%s purged=%d deferred=%d",
        outcome,
        log_value(entry.source_id),
        entry.purged,
        entry.deferred,
    )


async def revoked_verdicts(
    src: KnowledgeSource | None, records: Sequence[Removal]
) -> Mapping[str, hold_release.Verdict]:
    """A released deferral of cause `credential_revoked`: cancel once the registration
    that wrote it read its upstream again after the record (`_read_again_at`), whose
    copies are then its own; else remove: the source is gone, stopped, still revoked
    (paused or switched since included), or a later registration of the same name. An
    unread sync state raises, and the release leg keeps the records for its next pass."""
    again = await _read_again_at(src)
    created = as_aware_utc(src.created_at) if src is not None else None
    out: dict[str, hold_release.Verdict] = {}
    for r in records:
        written = as_aware_utc(r.changed_at)
        back = (
            again is not None
            and created is not None
            and written is not None
            and created <= written < again
        )
        out[r.removal_id] = "cancel" if back else "remove"
    return out


hold_release.register("*", "credential_revoked", revoked_verdicts)
