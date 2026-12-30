"""The governance pass's rolling leg: removes what a rolling source holds past its window
(docs/architecture/source-governance.md#rolling-sources).

A rolling source's turns derive each copy again before its window ends
(`source_sync.rolling_turn`). Whatever reached its expire age (`rolling.Clock.due`) without
that, because the file could not be fetched, the turns fell behind, or the source derives
nothing again (strict mode), is removed here through the removal funnel with cause
`rolling_expired`, so the purge worker deletes it before the window ends: a live copy, a
retired one once the copies derived before the source began rolling are past their age
(`Clock.settled`), and a version below a newer head. A strict source's removed revisions
go to its sync state (`rolling.EXPIRED_KEY`), which no turn fetches again.

A source a worker feeds is rolling when its terms in force (its spec's declared contract,
tightened by its card's terms) bound its copies (`source_windows.window`). Loom cannot
derive such a copy again, since the worker holds the content: the leg removes each copy
past its expire age with no fetch, and the worker's next put of it is written anew. The
cards that hold those terms are read an org at a time: an org whose cards cannot be read
leaves only its worker-fed sources unswept, each counted overdue while it rolls.

The leg also sweeps each removed rolling source, which no turn reaches again, until one
complete sweep past the removal's expire age found every copy it left due. It stamps the
extractor's decisions citing the source's copies with the privacy cause where the copies
live: in its namespace, or for a mirrored source in its namespace's mirror, which holds
what a per-item source mined before a window bounded its copies. The decision cascade
then decides each by its own rules. Once no process of a build that keeps a decision under a
provider's terms may still write (`ROLLING_MINING_MIGRATION`), each edge is stamped when
the copy revision it cites comes due (`rolling.stamp_at`), so a decision mined from a
rolling copy, confirmed or not, is purged before the copy's window ends; before that,
every decision citing the source was mined before the window and is stamped once a
window. A process of a build below `MAIL_TERMS_MIGRATION` reads no window of a worker-fed
source, so it mines one under its window and records no range: while one may write, no
read of such a source's edges counts as complete, so a read that reaches the last edge is
followed by another from the first, and each edge no range judges is stamped at once.
While the heartbeats cannot be read, no decision is stamped. The edges are judged under
the source's mining lease, under which the mining worker records each copy's revision
before it mines the copy; a sweep that finds a mining turn holding it asks the turn to
yield it and has the pass come back at its behind interval.

Each source is swept at most every `SWEEP_EVERY`, under its turn lease, so no turn rewrites
a copy the leg removes; with its legal holds unread nothing is removed, and a held document
gets a `deferred` record that the hold's release finishes (`rolling_release`).
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from enum import Enum
from functools import partial
from itertools import batched
from typing import Any, Final

from server.auth import machines
from server.code.app.index.pass_budget import PassBudget
from server.core import instances, leases
from server.core.ch import decision_reads, get_client, query_tag, sequential_reads
from server.core.datetimes import as_aware_utc, parse_iso_aware, utc_now
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.app import (
    decision_mining,
    document_removals,
    document_state,
    legal_holds,
    mirrors,
    source_windows,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.source_governance import PassReads
from server.knowledge.domain import kinds, mining, rolling
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.mail_guard import MAIL_TERMS_MIGRATION
from server.knowledge.domain.source_controls import new_pass_id
from server.knowledge.domain.sources import (
    GDRIVE_ROLLING_MIGRATION,
    MIRROR_ACCESS,
    ROLLING_MINING_MIGRATION,
    SYNC_WORKER_ACTOR,
    TURN_LEASE_TTL_S,
    KnowledgeSource,
    has_home,
    home,
    is_assigned,
    is_worker_source,
    json_object,
    mirror_uri_suffix,
    turn_lease_name,
)
from server.knowledge.store import document_purge, documents
from server.knowledge.store import rolling as rolling_store
from server.knowledge.store import sources as store
from server.llm import customer
from server.memory.app import decision_lineage
from server.memory.app.decision_cascade import FORCED_SWEEP_EVERY
from server.memory.domain.lineage import LineageEdge
from server.memory.domain.provenance import pipeline_actor
from server.observability import metrics, metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_source_governance"
QUERY_TAG: Final = "worker.knowledge_source_governance.rolling"
CAUSE: Final = "rolling_expired"
SWEEP_EVERY: Final = timedelta(hours=1)  # not a setting: well inside the purge lead
EXPIRE_SLICE: Final = 200  # not a setting: the addresses one removal call names
STALE_PAGE: Final = 10_000  # not a setting: the addresses one read of stale chunks answers
# The kinds whose sources are rolling: the removed ones the leg reads.
ROLLING_KINDS: Final = tuple(sorted(k for k in kinds.SPECS if rolling.rolling_kind(k)))


@dataclass(slots=True)
class Tally:
    """What the leg did: the active and removed sources it swept, the live copies it
    removed with none derived again, the retired copies and the versions it removed, the
    documents a hold kept, the decision edges it stamped, the kept ones it turned live and
    the addresses a hold left unstamped, and the active sources counted overdue
    (`Clock.overdue`). `behind`: the leg, or a sweep, stopped at its deadline with sources
    or copies left, or a sweep's decision step found a mining turn holding its lease."""

    sources: int = 0
    removed_sources: int = 0
    purged_unrederived: int = 0
    expired_retired: int = 0
    versions_purged: int = 0
    deferred: int = 0
    decisions_marked: int = 0
    decisions_restated: int = 0
    decisions_held: int = 0
    overdue: int = 0
    behind: bool = False  # not a count

    def add(self, other: Tally) -> None:
        for f in fields(self):
            if f.name != "behind":
                setattr(self, f.name, getattr(self, f.name) + getattr(other, f.name))
        self.behind = self.behind or other.behind

    def counts(self) -> dict[str, int]:
        return {
            f"rolling_{f.name}": getattr(self, f.name) for f in fields(self) if f.name != "behind"
        }

    def any(self) -> bool:
        """Whether the leg did anything; an overdue count alone is no work."""
        return any(v for k, v in self.counts().items() if k != "rolling_overdue")


async def run_once(*, stop_at: float, reads: PassReads) -> Tally:
    """One pass of the leg over the active rolling sources (the pass's shared `reads`) and
    the removed ones: their sync states read once, then each source whose sweep is due,
    least recently swept first, until `stop_at`, the heartbeats of older builds read once
    for them all (`_Heartbeats`). Nothing until every live replica keeps the window
    (`GDRIVE_ROLLING_MIGRATION`). The overdue gauge takes the pass's count once it reached
    every source."""
    tally = Tally()
    with query_tag(QUERY_TAG):
        if not await machines.fleet_at(get_client(), GDRIVE_ROLLING_MIGRATION):
            return tally
        budget = PassBudget(time.monotonic(), stop_at)
        beats = _Heartbeats()
        active = await reads.active_sources()
        found = [s for s in active if rolling.rolling_kind(s.kind) and not is_worker_source(s)]
        found += [s for s in await store.removed_sources(ROLLING_KINDS) if not is_worker_source(s)]
        # A worker-fed source is rolling when its terms in force bound its copies, which
        # only its sync state and card say: each is read, at one keyed state read a
        # namespace and one card read an org, and one with no window and no clock costs
        # nothing more.
        found += [s for s in active if is_assigned(s)]
        keyed = [(s, _state_key(s)) for s in await _homed(found) if has_home(s)]
        with decision_reads():
            states = await store.read_states_across({key: s.source_id for s, key in keyed})
        details = [(s, json_object(states.get(key, {}).get("detail", ""))) for s, key in keyed]
        windows = await _windows(details)
        now = utc_now()
        for src, detail in sorted(details, key=lambda sd: _order(*sd)):
            if src.source_id not in windows:
                # Its terms unread: not swept, and overdue while it rolls.
                tally.overdue += bool(src.active and detail.get(rolling.SINCE_KEY))
                continue
            window = windows[src.source_id]
            if not _due(src, detail, window, now):
                tally.overdue += _overdue(src, detail, window, now)
                continue
            if budget.exhausted():
                tally.behind = True
                break
            # The sweep counts on it as it goes, so a sweep that raised still reports what
            # it removed.
            swept = Tally()
            try:
                await _sweep_leased(src, budget, swept, beats)
            except leases.LeaseBusy:
                pass  # a turn holds it: next pass
            except Exception as e:  # noqa: BLE001 — one source's sweep must not stop the others
                pass_context.note_failure(e, "rolling sweep")
            if not swept.sources + swept.removed_sources:
                # Its copies unread (held by a turn, failed, holds unread): its last sweep's
                # age stands.
                swept.overdue = _overdue(src, detail, window, now)
            tally.add(swept)
        if not tally.behind:
            metrics_gauges.set_rolling_overdue(tally.overdue)
    return tally


async def _homed(sources: Sequence[KnowledgeSource]) -> list[KnowledgeSource]:
    """Each source naming its namespace's live mirror (`mirrors.homed_all`), one decision
    read an org: a mirror it misses leaves a mirrored source with no home, neither swept
    nor counted overdue."""
    by_org: dict[str, list[KnowledgeSource]] = defaultdict(list)
    for s in sources:
        by_org[s.org].append(s)
    with decision_reads():
        return [
            s for org, some in sorted(by_org.items()) for s in await mirrors.homed_all(org, some)
        ]


def _state_key(src: KnowledgeSource) -> tuple[str, str, str]:
    """Where the source's sync state is: its namespace and name, or for a mirrored native
    source its mirror and id (`source_sync.mirror_state`). A worker-fed source keeps its
    state in its namespace, wherever its copies live."""
    if is_assigned(src):
        return (src.org, src.namespace, src.name)
    ns = home(src)[0]
    return (src.org, ns, src.name if ns == src.namespace else src.source_id)


async def _windows(
    details: Sequence[tuple[KnowledgeSource, Mapping[str, Any]]],
) -> dict[str, rolling.Rolling | None]:
    """{source id: its window} of each source and its sync state (`source_windows.split`): a
    native source's from its kind and options, with no read; a worker-fed source's from its
    terms in force, its card read with its org's others. An org whose cards cannot be read
    leaves its worker-fed sources out, so none of them is swept or cleared as if its terms
    bound nothing; the others are swept."""
    out, fed = source_windows.split(details)
    for org, some in sorted(fed.items()):
        try:
            out |= await source_windows.fed_windows(org, some)
        except Exception as e:  # noqa: BLE001 — one org's unread cards must not stop the others' sweeps
            pass_context.note_failure(e, "rolling sweep cards")
    return out


def _order(src: KnowledgeSource, detail: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Least recently swept first, a source never swept before every other."""
    swept = detail.get(rolling.EXPIRY_SWEPT_KEY)
    return (swept if isinstance(swept, str) else "", src.org, src.namespace, src.name)


def _due(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    window: rolling.Rolling | None,
    now: datetime,
) -> bool:
    """Whether the source, under `window` (None for none), is swept now: one no longer
    rolling that still holds a clock (to clear it), and a rolling one last swept
    `SWEEP_EVERY` ago or never, except a removed one that never began rolling or that is
    done (`rolling.REMOVED_DONE_KEY`)."""
    since = bool(detail.get(rolling.SINCE_KEY))
    if window is None:
        return since
    if not src.active and (not since or detail.get(rolling.REMOVED_DONE_KEY) is True):
        return False
    swept = parse_iso_aware(detail.get(rolling.EXPIRY_SWEPT_KEY))
    return not since or swept is None or now - swept >= SWEEP_EVERY


def _clock(
    detail: Mapping[str, Any], window: rolling.Rolling, now: datetime
) -> tuple[rolling.Clock, dict[str, Any]]:
    margin_h = int(settings.knowledge_source_rolling_margin_hours)
    return rolling.clock(detail, window, margin_h=margin_h, now=now)


def _overdue(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    window: rolling.Rolling | None,
    now: datetime,
) -> int:
    """1 when the age its last sweep recorded makes an active source under `window`
    overdue."""
    age = detail.get(rolling.MAX_AGE_KEY)
    if (
        not src.active
        or window is None
        or not detail.get(rolling.SINCE_KEY)
        or type(age) is not int
    ):
        return 0
    return int(_clock(detail, window, now)[0].overdue(timedelta(seconds=age)))


async def _sweep_leased(
    src: KnowledgeSource, budget: PassBudget, out: Tally, beats: _Heartbeats
) -> None:
    """`sweep` under the source's turn lease (LeaseBusy while a turn holds it), as the
    sync worker's identity, counted on `out`."""
    async with leases.cluster_lease(
        turn_lease_name(src.org, src.namespace, src.name), ttl_s=TURN_LEASE_TTL_S
    ):
        with customer.for_org(src.org, namespace=src.namespace), pipeline_actor(SYNC_WORKER_ACTOR):
            set_worker_identity(WORKER, org=src.org, namespace=src.namespace)
            pass_context.set_namespace(src.namespace)
            await _sweep(src, budget, out, beats)


async def sweep(src: KnowledgeSource, *, budget: PassBudget, out: Tally | None = None) -> Tally:
    """One source's sweep, its state read again under the turn lease the caller holds:
    remove the copies, retired copies and versions past their expire age, stamp the
    decisions citing the source, and record what it found. It starts no read, removal or
    purge past `budget` (`out.behind`). Once it has read the copies, it counts, reports
    and records what it removed however it stops, on `out` when given, which a caller
    still holds when the sweep raises."""
    return await _sweep(src, budget, Tally() if out is None else out, _Heartbeats())


async def _sweep(src: KnowledgeSource, budget: PassBudget, out: Tally, beats: _Heartbeats) -> Tally:
    """`sweep`, with the heartbeats of older builds the pass read once (`beats`)."""
    detail = await _read_state(src)
    now = utc_now()
    windows = await _windows([(src, detail)])
    if src.source_id not in windows:
        return out  # its terms unread
    window = windows[src.source_id]
    if not _due(src, detail, window, now):
        return out
    if window is None:
        await _write_state(src, rolling.cleared())
        return out
    clock, keys = _clock(detail, window, now)
    ns, tag = home(src)
    try:
        held = await legal_holds.held_set(src.org, ns)
    except HoldsUnreadable as e:
        log.warning(
            "rolling copies of %s/%s not swept: legal holds unread: %s", src.namespace, src.name, e
        )
        return out
    pass_id = new_pass_id()
    with sequential_reads():  # a replica behind a turn would show a copy derived again as old
        live = await store.source_revisions(src.org, ns, tag, searchable_only=False)
    stored = rolling.expired_map(detail, window)
    expired = dict(stored)
    expire, own, max_age = _scan(live, clock, None if window.rederive else expired)
    if expired != stored:
        # Before any removal, so no turn fetches a removed revision again even when the
        # process stops mid-sweep; a due copy the sweep leaves live goes at the next one.
        await _write_state(src, {rolling.EXPIRED_KEY: expired})
    if src.active:
        out.sources = 1
    else:
        out.removed_sources = 1
    prior = detail.get(rolling.PURGED_KEY)
    changes: dict[str, Any] = {**keys, rolling.MAX_AGE_KEY: max_age, rolling.EXPIRED_KEY: expired}
    try:
        retired, versions = await _stale(src, ns, tag, clock, own, set(expire), budget, out)
        waiting = await _deferred(src, ns) if (expire or retired) and not out.behind else set()
        # A document a hold already keeps has its record: the hold's release finishes it.
        live_due = [u for u in expire if u not in waiting]
        retired_due = [u for u in retired if u not in waiting]
        await _remove(src, ns, live_due, held, pass_id, budget, out)
        await _remove(src, ns, retired_due, held, pass_id, budget, out, retired=True)
        await _purge_versions(src, ns, tag, versions, held, budget, out)
        decisions_done = await _decisions(
            src, ns, detail, clock, beats, held, pass_id, budget, changes, out
        )
        if not out.behind:
            # A cut sweep records no time, so the next pass takes the source again.
            changes[rolling.EXPIRY_SWEPT_KEY] = clock.now.isoformat()
            updated = as_aware_utc(src.updated_at)
            if (
                not src.active
                and updated is not None
                and clock.now >= updated + clock.expire_age
                and len(expire) == len(live)
                and decisions_done
            ):
                # Every copy the removed source left is gone, under purge or held with a
                # record its release finishes: no later sweep has anything to find.
                changes[rolling.REMOVED_DONE_KEY] = True
    finally:
        # Whatever stopped the sweep, what it removed is reported and counted.
        _report(src, clock, max_age, out)
        changes[rolling.PURGED_KEY] = (prior if type(prior) is int else 0) + out.purged_unrederived
        await _write_state(src, changes)
    return out


def _scan(
    live: Sequence[Mapping[str, Any]], clock: rolling.Clock, expired: dict[str, str] | None
) -> tuple[list[str], dict[str, datetime | None], int]:
    """The live copies read against the clock: the addresses due to go, each copy's
    derivation (None for a legacy one), and the age in seconds of the oldest that stays,
    a legacy one not counted. A due copy's revision goes to `expired`, a strict source's
    removed revisions."""
    expire: list[str] = []
    own: dict[str, datetime | None] = {}
    oldest = timedelta(0)
    for d in live:
        uri, derived_at = d["source_uri"], parse_iso_aware(d.get("derived_at"))
        own[uri] = clock.derived(derived_at)
        if clock.due(derived_at, uri) == "purge":
            expire.append(uri)
            if expired is not None:
                expired[d["file_id"]] = d["source_revision"]
        elif (at := own[uri]) is not None:
            oldest = max(oldest, clock.now - at)
    return expire, own, int(oldest.total_seconds())


def _report(src: KnowledgeSource, clock: rolling.Clock, max_age: int, out: Tally) -> None:
    """Count, log and record what one sweep did and found."""
    if src.active and clock.overdue(timedelta(seconds=max_age)):
        out.overdue = 1
        log.warning(
            "rolling copies of %s/%s overdue: oldest derived %d s",
            src.namespace,
            src.name,
            max_age,
        )
    metrics.record_rolling(
        purged_unrederived=out.purged_unrederived,
        expired_retired=out.expired_retired,
        versions_purged=out.versions_purged,
    )
    metrics.record_rolling_decisions_stamped(out.decisions_marked)
    if out.deferred:
        log.warning(
            "rolling copies of %s/%s kept past their window by a legal hold: %d",
            src.namespace,
            src.name,
            out.deferred,
        )
    if out.purged_unrederived or out.expired_retired or out.versions_purged:
        log.info(
            "rolling sweep %s/%s: %d removed unrederived, %d retired copies, %d versions, "
            "%d deferred",
            src.namespace,
            src.name,
            out.purged_unrederived,
            out.expired_retired,
            out.versions_purged,
            out.deferred,
        )


def _cut(budget: PassBudget, out: Tally) -> bool:
    """Whether the sweep stops before its next unit of work: it is past its deadline, now
    or at an earlier unit (`out.behind`)."""
    out.behind = out.behind or budget.exhausted()
    return out.behind


async def _stale(
    src: KnowledgeSource,
    ns: str,
    tag: str,
    clock: rolling.Clock,
    own: Mapping[str, datetime | None],
    expire: set[str],
    budget: PassBudget,
    out: Tally,
) -> tuple[list[str], list[str]]:
    """The addresses holding a chunk past the expire age (`stale_addresses`, keyset pages
    of `STALE_PAGE`, until the deadline): the retired ones to remove, and the live ones
    whose versions below the head are to be purged. An address with no live copy is
    retired once the source is `settled`: before that every stale chunk predates the
    clock, a legacy copy the clock's end removes. Of those, only a deleted head counts,
    never one another writer holds, and none whose newest removal is a privacy one: its
    purge is under way. A live address outside `expire` is a version candidate only when
    its copy is not legacy: its head was derived after the cutoff, so each stale chunk is
    of a version below it."""
    retired: list[str] = []
    versions: list[str] = []
    after = ""
    while not _cut(budget, out):
        page = await rolling_store.stale_addresses(
            src.org,
            ns,
            tag,
            stale_before=clock.now - clock.expire_age,
            after=after,
            limit=STALE_PAGE,
        )
        for uri in page:
            if uri in own:
                if uri not in expire and own[uri] is not None:
                    versions.append(uri)
            elif clock.settled:
                retired.append(uri)
        if len(page) < STALE_PAGE:
            break
        after = page[-1]
    return await _retired_heads(src.org, ns, retired, budget, out), versions


async def _deferred(src: KnowledgeSource, ns: str) -> set[str]:
    """The source's addresses in `ns` a legal hold deferred, whose removal the hold's
    release finishes: a decision read, since it decides which due copies the sweep leaves
    to that release."""
    with decision_reads():
        return await document_removals.deferred_uris(src.org, ns, source_name=src.name)


async def _retired_heads(
    org: str, ns: str, uris: Sequence[str], budget: PassBudget, out: Tally
) -> list[str]:
    """Those of `uris` whose head is deleted and whose newest removal is no privacy one,
    read until the deadline: decision reads, since they pick the retired copies removed."""
    found: list[str] = []
    for part in batched(uris, document_removals.MAX_ADDRESSES):
        if _cut(budget, out):
            break
        with decision_reads():
            heads = await document_state.head_facts(org, ns, part)
        deleted = [u for u in part if (h := heads.get(u)) is not None and h.deleted]
        if not deleted:
            continue
        with decision_reads():
            records = await document_removals.removed_records_of(org, ns, deleted)
        found += [u for u in deleted if not (r := records.get(u)) or r[0].kind != "privacy"]
    return found


async def _remove(
    src: KnowledgeSource,
    ns: str,
    uris: Sequence[str],
    held: HeldSet,
    pass_id: str,
    budget: PassBudget,
    out: Tally,
    *,
    retired: bool = False,
) -> None:
    """Remove `uris` with cause `rolling_expired`, `EXPIRE_SLICE` a call until the
    deadline, counted on `out` as live copies or, `retired`, as retired ones; the held
    ones are deferred."""
    decided = document_removals.decided_for(src, "retention")
    for part in batched(uris, EXPIRE_SLICE):
        if _cut(budget, out):
            return
        res = await document_removals.privacy_remove(
            src.org,
            ns,
            part,
            cause=CAUSE,
            source=src,
            pass_id=pass_id,
            actor=SYNC_WORKER_ACTOR,
            held=held,
            decided=decided,
        )
        if retired:
            out.expired_retired += len(res.removed)
        else:
            out.purged_unrederived += len(res.removed)
        out.deferred += len(res.deferred)


async def _purge_versions(
    src: KnowledgeSource,
    ns: str,
    tag: str,
    uris: Sequence[str],
    held: HeldSet,
    budget: PassBudget,
    out: Tally,
) -> None:
    """Purge the versions below each live head of `uris`, as a turn's `purge_replaced`
    does, `document_purge.MAX_ADDRESSES` addresses a step until the deadline: only below a
    head past its first revision, never at a held address (counted deferred), below a
    head still owed to ClickHouse (`documents.heads_owed_at`), which serves the version
    below until it is published and the next sweep finds it again, or where another
    writer's text lies below (`written_by_others`). The holds are read by address before
    each purge call (`legal_holds.held_documents`), beside the sweep's own set: an
    address one covers then counts deferred too, and holds that cannot be read end the
    sweep."""
    for part in batched(uris, document_purge.MAX_ADDRESSES):
        if _cut(budget, out):
            return
        with decision_reads():  # the heads decide which versions are purged
            heads = await document_state.head_facts(src.org, ns, part)
        below = {u: h.revision for u, h in heads.items() if not h.deleted and h.revision > 1}
        held_here = {u for u in below if held.covers(src.name, u)}
        out.deferred += len(held_here)
        free = below.keys() - held_here
        # Postgres first: a head it no longer names owed is in ClickHouse by then.
        free -= await documents.heads_owed_at(src.org, ns, free)
        free -= await store.written_by_others(src.org, ns, tag, free)
        if not free:
            continue
        # Read here, beside the delete: the sweep's own set was read at its start.
        kept = await legal_holds.held_documents(src.org, ns, sorted(free))
        out.deferred += len(kept)
        free -= kept.keys()
        if not free:
            continue
        floors = {u: below[u] for u in sorted(free)}
        res = await document_purge.purge_documents(
            src.org,
            ns,
            list(floors),
            below_revision=floors,
            vectors="window",
            due_by=utc_now() + PURGE_DUE_BY,
        )
        out.versions_purged += len(res.done)


async def _decisions(
    src: KnowledgeSource,
    ns: str,
    detail: Mapping[str, Any],
    clock: rolling.Clock,
    beats: _Heartbeats,
    held: HeldSet,
    pass_id: str,
    budget: PassBudget,
    changes: dict[str, Any],
    out: Tally,
) -> bool:
    """Stamp the extractor's decisions in `ns`, where the source's copies live (its
    namespace, or its mirror), citing its copies with the privacy cause, from
    `FORCED_SWEEP_EVERY` after the clock's start: by revision (`_stamp_due`) once no
    process of an older build may write, else once a window (`_stamp_once`); a worker-fed
    source's edges are read whole while a build that mines it without recording ranges may
    write (`_Heartbeats.older_until`). The edges are judged under the source's mining
    lease, under which the mining worker records a copy's range before it mines it; a turn
    holding it leaves the step for later and the pass behind (`rolling.STAMP_WANTED_KEY`).
    The holds are read by address beside each page of edges (`_held_beside`); `held`, the
    sweep's own set, defers the step with no read while it names the source.
    Whether the step is done (docs/architecture/source-governance.md#rolling-sources)."""
    if (
        clock.now < clock.since + FORCED_SWEEP_EVERY
        or src.name in held.sources
        or _cut(budget, out)
    ):
        return False
    if (bounds := await beats.older_until(clock.now)) is None:
        return False  # heartbeats that cannot be read are not taken for a fleet at the gate
    older, unranged = bounds
    # A build below `MAIL_TERMS_MIGRATION` reads no window of a worker-fed source, so it
    # mines one under its window and records no range of the copies it mines.
    written_until = unranged if is_assigned(src) else older
    if (plan := _step(src, detail, older, written_until, clock)) is not _Plan.READ:
        return plan is _Plan.DONE
    try:
        async with leases.cluster_lease(
            decision_mining.lease_name(src.org, src.source_id),
            ttl_s=decision_mining.MINING_LEASE_TTL_S,
        ):
            detail = await _read_state(src)
            if detail.get(rolling.STAMP_WANTED_KEY):
                changes[rolling.STAMP_WANTED_KEY] = ""
            if (plan := _step(src, detail, older, written_until, clock)) is not _Plan.READ:
                return plan is _Plan.DONE
            if older > clock.now:
                return await _stamp_once(src, ns, detail, held, pass_id, budget, changes, out)
            return await _stamp_due(
                src, ns, detail, older, written_until, clock, held, pass_id, budget, changes, out
            )
    except leases.LeaseBusy:
        changes[rolling.STAMP_WANTED_KEY] = clock.now.isoformat()
        out.behind = True
        return False


class _Heartbeats:
    """Until when a process of a build below `ROLLING_MINING_MIGRATION`, whose cascade
    keeps a decision a person stood behind under a provider's terms, may have written, or
    one below `MAIL_TERMS_MIGRATION`, which mines a worker-fed source under its window and
    records no range (`older_until`), from the heartbeats read once a pass, when a sweep
    first asks."""

    __slots__ = ("_beat", "_read", "_unranged")

    def __init__(self) -> None:
        self._read: bool | None = None  # None before the read, False when it failed
        self._beat: datetime | None = None  # None while one is live
        self._unranged: datetime | None = None  # None while one is live

    async def older_until(self, now: datetime) -> tuple[datetime, datetime] | None:
        """Until when a process below `ROLLING_MINING_MIGRATION`, and one below
        `MAIL_TERMS_MIGRATION`, may have written: the newest heartbeat of such a process,
        kept after it stopped (`instances.read_below_both`), or `now` while one is live,
        plus the live window and the shutdown drain it may still write in. None while the
        heartbeats cannot be read. A decision read: it decides whether the edges are
        stamped by revision or once a window, and which reads of them count."""
        if self._read is None:
            try:
                with decision_reads():
                    below = await instances.read_below_both(
                        get_client(), ROLLING_MINING_MIGRATION, MAIL_TERMS_MIGRATION
                    )
            except Exception as e:  # noqa: BLE001 — unread heartbeats stamp no decision, and the sweep goes on
                log.warning(
                    "rolling decisions not stamped: heartbeats unread: %s", type(e).__name__
                )
                self._read = False
            else:
                self._read = True
                live, later = below.live(ROLLING_MINING_MIGRATION), below.live(MAIL_TERMS_MIGRATION)
                self._beat = None if live else now - timedelta(milliseconds=below.age_ms)
                self._unranged = None if later else now - timedelta(milliseconds=below.later_age_ms)
        if not self._read:
            return None
        drain = timedelta(seconds=instances.live_window_s() + instances.SHUTDOWN_DRAIN_BUDGET_S)
        older = now if self._beat is None else self._beat
        unranged = now if self._unranged is None else self._unranged
        return older + drain, unranged + drain


class _Plan(Enum):
    """What a sweep's decision step does by the source's state (`_plan`)."""

    DONE = "done"  # reads no edge, and the step is done
    LATER = "later"  # reads no edge now, and the step is not done
    READ = "read"  # reads edges


def _plan(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    older: datetime,
    written_until: datetime,
    clock: rolling.Clock,
) -> _Plan:
    """What the decision step does by the source's state `detail`. While an older process
    may write (`older` past now), a source that mines, holds a mined range or was stamped
    by revision in the window waits for it to stop, one stamped once in the window is
    done, and any other is stamped once; else the step reads every edge (`_whole`, a read
    that began before `written_until` not counted) or the addresses left to read again, and
    with neither it is done once no range is left."""
    ranges = rolling.mined_map(detail)
    if older > clock.now:
        if mining.served_mines(src) or ranges or detail.get(rolling.TERMS_READ_AT_KEY):
            return _Plan.LATER
        return _Plan.DONE if detail.get(rolling.DECISIONS_DONE_KEY) is True else _Plan.READ
    if _held_addresses(detail) or _whole(detail, ranges, _began(detail, written_until), clock):
        return _Plan.READ
    return _Plan.LATER if ranges else _Plan.DONE


def _step(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    older: datetime,
    written_until: datetime,
    clock: rolling.Clock,
) -> _Plan:
    """`_plan`, with a warning for a source it leaves unstamped while an older process may
    write: its decisions may then outlive the window until that process stops."""
    plan = _plan(src, detail, older, written_until, clock)
    if plan is _Plan.LATER and older > clock.now:
        log.warning(
            "decisions of %s/%s not stamped while an older build may write",
            src.namespace,
            src.name,
        )
    return plan


def _copy_suffix(src: KnowledgeSource) -> str:
    """The end of every copy address of `src`: in a mirror `#<id>` (`mirror_uri_suffix`),
    since there a copy is its source's by id, never by name; '' in its namespace."""
    return mirror_uri_suffix(src.source_id) if src.access in MIRROR_ACCESS else ""


async def _held_beside(
    src: KnowledgeSource, ns: str, uris: Sequence[str]
) -> Collection[str] | None:
    """The held ones of a page's addresses, read in `ns` beside the page's stamps: the
    namespace's held set and, with it, the read by address (`legal_holds.held_documents`).
    None once a hold names the source, which leaves the page and defers the step as at its
    start. HoldsUnreadable ends the sweep, as beside a purge of versions."""
    current = await legal_holds.held_set(src.org, ns)
    if src.name in current.sources:
        return None
    return await legal_holds.held_documents(src.org, ns, uris, held=current)


async def _stamp_once(
    src: KnowledgeSource,
    ns: str,
    detail: Mapping[str, Any],
    held: HeldSet,
    pass_id: str,
    budget: PassBudget,
    changes: dict[str, Any],
    out: Tally,
) -> bool:
    """Stamp every edge in `ns`, where the source's copies live, once a window
    (`rolling.DECISIONS_DONE_KEY`): an older build's cascade keeps a decision a person
    stood behind and releases it once its documents are live, so a stamp at every sweep
    would keep it again each time. An address a hold covers at the read beside its page
    (`_held_beside`) is left and kept for the next sweeps (`rolling.DECISIONS_HELD_KEY`),
    which read only those once every page is stamped. A stamp that lost a race to another
    write, or that the deadline cut between two pages, leaves the rest of the step for the
    next sweep, which resumes past the last page stamped whole
    (`rolling.DECISIONS_AFTER_KEY`). Whether the step is done."""
    kept = _held_addresses(detail)
    after = _position(detail.get(rolling.DECISIONS_AFTER_KEY))
    # With no stamping under way, the addresses a hold left are read alone.
    narrow = after is None and bool(kept)
    marked = await decision_lineage.mark_source(
        src.org,
        ns,
        src.name,
        cause=CAUSE,
        pass_id=pass_id,
        held=partial(_held_beside, src, ns),
        uris=kept if narrow else None,
        after=after or ("", ""),
        stop=lambda: _cut(budget, out),
        uri_suffix=_copy_suffix(src),
    )
    out.decisions_marked = marked.marked
    still = marked.held if narrow else sorted({*kept, *marked.held})
    if not marked.complete:
        if not narrow:
            changes[rolling.DECISIONS_AFTER_KEY] = list(marked.after)
            changes[rolling.DECISIONS_HELD_KEY] = still
        return False
    _held_left(src, still, held, marked.held, changes, out)
    changes[rolling.DECISIONS_AFTER_KEY] = []
    changes[rolling.DECISIONS_DONE_KEY] = not still
    return not still


async def _stamp_due(
    src: KnowledgeSource,
    ns: str,
    detail: Mapping[str, Any],
    older: datetime,
    written_until: datetime,
    clock: rolling.Clock,
    held: HeldSet,
    pass_id: str,
    budget: PassBudget,
    changes: dict[str, Any],
    out: Tally,
) -> bool:
    """Stamp each edge in `ns`, where the source's copies live, once the range it is judged
    by is due (`rolling.stamp_at`), and turn live each kept edge the terms reach, judging
    the edges against `detail`, the state read under the source's mining lease the caller
    holds. A read of every edge counts as complete only if it began after `written_until`,
    and a cut one resumes if it began after `older` (`_began`): a process that may have
    written since and keeps no decision under the terms leaves each stamped edge stamped,
    and the next read of every edge finds what it mined behind the cut. Whether the step
    is done: nothing left to read again and no range recorded
    (docs/architecture/source-governance.md#rolling-sources)."""
    ranges, kept = rolling.mined_map(detail), _held_addresses(detail)
    window, now = clock.rolling, clock.now
    since = parse_iso_aware(src.mining_enabled_at)
    whole = _whole(detail, ranges, _began(detail, written_until), clock)
    began = _began(detail, older)
    after = None
    # Only a read by revision resumes: the once-a-window step's pages passed kept edges it
    # never turned live.
    if whole and began is not None and detail.get(rolling.TERMS_SWEPT_KEY) is not True:
        after = _position(detail.get(rolling.DECISIONS_AFTER_KEY))

    def due(e: LineageEdge) -> bool:
        mined = ranges.get(e.source_uri, ())
        at = rolling.stamp_at(
            mined, e.doc_revision, window, now, written_at=e.first_written_at, since=since
        )
        return at <= now

    marked = await decision_lineage.mark_source(
        src.org,
        ns,
        src.name,
        cause=CAUSE,
        pass_id=pass_id,
        held=partial(_held_beside, src, ns),
        uris=None if whole else kept,
        after=after or ("", ""),
        stop=lambda: _cut(budget, out),
        due=due,
        uri_suffix=_copy_suffix(src),
    )
    out.decisions_marked, out.decisions_restated = marked.marked, marked.restated
    found = {*marked.held, *marked.pending}
    if not whole:
        if marked.complete:
            _held_left(src, sorted(found), held, marked.held, changes, out)
        return marked.complete and not found and not ranges
    # A resumed read holds what its earlier pages left, and no older list, and the ranges
    # due when it began; any other read began now, with the ranges due now.
    still = sorted({*(kept if after else ()), *found})
    spent = (
        rolling.mined_map(detail, rolling.TERMS_SPENT_KEY) if after else _due_ranges(ranges, clock)
    )
    changes[rolling.TERMS_READ_AT_KEY] = (began if after and began else now).isoformat()
    changes[rolling.TERMS_SWEPT_KEY] = marked.complete
    # An older build reads only this key, so it stamps no edge of a window stamped by revision.
    changes[rolling.DECISIONS_DONE_KEY] = True
    if not marked.complete:
        changes[rolling.DECISIONS_AFTER_KEY] = list(marked.after)
        changes[rolling.DECISIONS_HELD_KEY] = still
        changes[rolling.TERMS_SPENT_KEY] = {
            uri: rolling.stored_ranges(mined) for uri, mined in spent.items()
        }
        return False
    _held_left(src, still, held, marked.held, changes, out)
    changes[rolling.DECISIONS_AFTER_KEY] = []
    changes[rolling.TERMS_SPENT_KEY] = {}
    # Of those, the ones still recorded as they were: each was due at every page.
    spent = {
        uri: left
        for uri, mined in spent.items()
        if (left := [m for m in mined if m in ranges.get(uri, ())])
    }
    if spent:
        await _write_state(src, {}, spent=spent)
    return not still and spent == ranges  # every range dropped


def _began(detail: Mapping[str, Any], until: datetime) -> datetime | None:
    """When the read of every edge in the window began (`rolling.TERMS_READ_AT_KEY`); None
    for none, or for one an older process may have written after (`until`): its cascade
    may have kept a stamped decision, or it may have mined a copy and recorded no range."""
    began = parse_iso_aware(detail.get(rolling.TERMS_READ_AT_KEY))
    return None if began is None or until > began else began


def _whole(
    detail: Mapping[str, Any],
    ranges: Mapping[str, Sequence[rolling.Mined]],
    began: datetime | None,
    clock: rolling.Clock,
) -> bool:
    """Whether the step reads every edge: no read of them all completed since `began`
    (`rolling.TERMS_SWEPT_KEY`), or a mined range is due."""
    swept = began is not None and detail.get(rolling.TERMS_SWEPT_KEY) is True
    return not swept or any(_come_due(m, clock) for found in ranges.values() for m in found)


def _come_due(m: rolling.Mined, clock: rolling.Clock) -> bool:
    return rolling.decision_due(m.derived_at, clock.rolling) <= clock.now


def _due_ranges(
    ranges: Mapping[str, Sequence[rolling.Mined]], clock: rolling.Clock
) -> dict[str, list[rolling.Mined]]:
    """Of `ranges`, those due now, by address."""
    return {
        uri: past
        for uri, mined in ranges.items()
        if (past := [m for m in mined if _come_due(m, clock)])
    }


def _held_addresses(detail: Mapping[str, Any]) -> list[str]:
    """The addresses a hold left unstamped (`rolling.DECISIONS_HELD_KEY`)."""
    stored = detail.get(rolling.DECISIONS_HELD_KEY)
    return [u for u in stored if isinstance(u, str)] if isinstance(stored, list) else []


def _held_left(
    src: KnowledgeSource,
    still: list[str],
    held: HeldSet,
    beside: Collection[str],
    changes: dict[str, Any],
    out: Tally,
) -> None:
    """Record the addresses left to read again after a complete stamping, and count and
    log those a hold covers: the ones a read beside a page of this sweep left (`beside`),
    and of the rest those the sweep's own set covers."""
    changes[rolling.DECISIONS_HELD_KEY] = still
    covered = set(beside)
    out.decisions_held = sum(1 for uri in still if uri in covered or held.covers(src.name, uri))
    if out.decisions_held:
        log.warning(
            "decisions of %s/%s kept past the window by a legal hold: %d",
            src.namespace,
            src.name,
            out.decisions_held,
        )


def _position(stored: object) -> tuple[str, str] | None:
    """A stored keyset position of a source's edges (`rolling.DECISIONS_AFTER_KEY`), or
    None when no stamping is under way."""
    if isinstance(stored, list) and len(stored) == 2 and all(isinstance(v, str) for v in stored):
        return stored[0], stored[1]
    return None


async def _read_state(src: KnowledgeSource) -> dict[str, Any]:
    """The source's sync state's detail, with its maps (`_state_key`): a sequential
    decision read, since it decides the source's window and what the sweep removes and
    stamps."""
    org, ns, key = _state_key(src)
    with sequential_reads(), decision_reads():
        states = await store.read_states(org, ns, {key: src.source_id}, maps=True)
    return json_object((states.get(key) or {}).get("detail", ""))


async def _write_state(
    src: KnowledgeSource,
    changes: Mapping[str, Any],
    *,
    spent: Mapping[str, Sequence[rolling.Mined]] | None = None,
) -> None:
    """Merge `changes` into the source's sync state, removed or not
    (`sources.update_sync_state`), and drop from its mined ranges those `spent` names,
    keeping each range recorded since."""

    def merge(detail: dict[str, Any]) -> None:
        detail.update(changes)
        if spent:
            detail[rolling.MINED_KEY] = {
                uri: rolling.stored_ranges(left)
                for uri, mined in rolling.mined_map(detail).items()
                if (left := [m for m in mined if m not in spent.get(uri, ())])
            }

    _org, ns, key = _state_key(src)
    await source_ops.update_sync_state(src, merge, at=(ns, key), removed=True)


__all__ = [
    "CAUSE",
    "EXPIRE_SLICE",
    "ROLLING_KINDS",
    "STALE_PAGE",
    "SWEEP_EVERY",
    "Tally",
    "run_once",
    "sweep",
]
