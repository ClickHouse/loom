"""The `decision_mining` worker's pass (docs/features/knowledge.md#mining-decisions): it
finds the documents of every source that mines (`mining.mines`), records each one's mining
state in `loom.decision_mining`, and mines the ripe ones into decision rows in the
source's namespace (`decision_extract.extract_document`, as `loom decisions extract`
does), each source's newest said first.

Discovery. One scan of an org's mining homes a pass (`documents.written_since` bound to
their namespaces, behind one org cursor) finds the documents written since the last one; a
document of a mining source whose revision is not the one last mined becomes `pending`,
ripe at once or, for a thread, the quiet period after its last message. A
source that starts mining, or mines again after a pass found it stopped, is first
backfilled: its stored documents are paged into `pending` rows over as many passes as
they take, and it is mined only once its whole backlog is known, so its newest documents
go first. A native source's first backfill takes the revisions its sync state records as
mined, so nothing is mined again. A removed document's row is deleted when the scan reads
its tombstone. Orgs are scanned in turn while the pass's first half lasts, and a backfill
pages only then, resuming at the next pass where it stands; an org not scanned in it
mines the sources its last scan left ready.

Mining. Each source's ripe rows are mined one at a time under the source's own lease,
up to `MINING_CONCURRENCY` sources of an org at once and `PASS_CONCURRENCY` in all, every
org's at the same time, while the pass has read time left.
A document whose chunks are not searchable yet waits and is chosen again later; a
machine-authored one is skipped; a chat document whose channel's members were not told
that a model reads it waits for the notice. One whose decisions' label can be neither
stored nor read yet waits with no try counted, and holds the source's later rows when the
label is the one its namespace gives every document. One that waits for every live build
to keep the label is mined again only once each does, and a candidate's wait, which comes
after the model calls, counts a try past `failures.GIVE_UP_PASSES` waits in a row for
that label. Each decision is labelled from its document and the decisions its placement
read (`decision_lineage_write.CandidateReads`), a derivation leg
(`derivation_census.DERIVATION_LEGS`). The org's switch, a hold on the namespace's model
calls and the namespace's share of its daily cost cap (`knowledge_source_sync_cap_share`)
leave the rows waiting. A failed try is counted on the revision and given up after
`failures.GIVE_UP_PASSES`; a document that ran out of a whole pass's read time is given
up at once. A document with a failed try comes first at the next pass, waiting since or
not, and its source first among its org's, so one that ran out of read time after a late
start gets the most of that pass. Nothing runs before every live process runs
`DECISION_MINING_MIGRATION`.

Counts. Once it has mined, the process that scanned an org counts each of its mining
sources' rows by state and keeps them in a state row of the source's namespace
(`keep_counts`), which `knowledge.source.list` and `inspect` read (`kept_counts`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import logging
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.code.app.anchor_reads import Cursor
from server.code.app.reads import code_index
from server.core import instances, leases, org_registry, source_context
from server.core.background import TaskSet, gather_or_cancel
from server.core.ch import sequential_reads
from server.core.ch_params import chunks
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import LLMDisabledError
from server.knowledge.app.anchor_pass import DIRTY_GRACE_S
from server.knowledge.app.source_sync import SourceTally, as_source
from server.knowledge.domain import failures, mining
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain.sources import (
    CHAT_KIND,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    copy_tag,
    is_assigned,
    json_object,
    served,
)
from server.knowledge.store import decision_mining as store
from server.knowledge.store import discussion_turns, documents
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.decision_mining import MiningRow
from server.llm import customer
from server.memory.app import decision_gates
from server.observability import cost_accumulator, metrics
from server.settings import settings
from server.workers import leader, pass_context
from server.workers.holds import Held, hold_seconds

if TYPE_CHECKING:
    from server.knowledge.store.documents import MiningHead
    from server.memory.app.decision_extract import ExtractReport

log = logging.getLogger(__name__)

WORKER = "decision_mining"
# The state namespace of the worker's cursors (`Cursor`).
CURSOR_NS = "decision_mining"
DISCOVERY_PAGE = 2_000  # not a setting: candidate keys one page of the scan reads
DISCOVERY_PAGES = 5  # not a setting: pages one org's scan reads a pass
BACKFILL_PAGE = 5_000  # not a setting: addresses one page of a backfill reads
BACKFILL_PAGES = 4  # not a setting: pages one source's backfill reads a pass
BATCH = 20  # not a setting: the ripe rows of one source a pass chooses
MINING_CONCURRENCY = 4  # not a setting: an org's sources mined at once
# not a setting: sources one pass mines at once, every org's together, so the orgs waiting
# share the pass and one org's backlog takes no other's turn
PASS_CONCURRENCY = 16
# A source's mining lease, renewed while held: the takeover wait once a holder dies.
MINING_LEASE_TTL_S = 120.0  # not a setting: a holder renews every sixth of it
# How long before the pass's deadline a document's model reads stop, so its writes and
# their audit rows finish inside the pass.
_MINE_MARGIN_S = 30.0  # not a setting: time for the writes after the last read
# A document is not started with less read time than this left: the try would be spent
# on a run cut short.
_MIN_MINE_S = 60.0  # not a setting: a small document's read and support check
# A document whose reads run out with at least this share of a pass's read time will not
# finish in any pass.
_FULL_READ_SHARE = 0.75  # not a setting: a bound on how much of a pass one document may need
# The share of a pass in which an org's scan may start: the rest is left for mining.
_DISCOVERY_SHARE = 0.5  # not a setting: a first pass's backfills must not take all of it
# not a setting: one document tried tells nothing of the model, so a pass is judged from
# two (or from a source that failed whole)
_LEAST_TRIES = 2
# Namespaces whose model calls are held, each until its hold ends: their rows wait.
_HELD: Held[tuple[str, str]] = Held()
_turns = itertools.count()  # each pass starts one org further on


@dataclass(frozen=True)
class Mining:
    """A source that mines, with the quiet period its threads wait."""

    src: KnowledgeSource
    quiet_s: int

    @property
    def sid(self) -> str:
        return self.src.source_id


@dataclass
class MiningPassResult:
    """What one pass did, as `loom.worker_status` reads it (`workers.decision_mining`)."""

    orgs: int = 0
    # Rows the scans and backfills made pending, and rows of removed documents deleted.
    discovered: int = 0
    forgotten: int = 0
    mined: int = 0
    # Decision rows the mined documents tagged source-changed rather than rewriting them.
    flagged: int = 0
    given_up: int = 0
    failed: int = 0  # failed tries, each counted once
    skipped: int = 0  # machine-authored documents
    waiting: int = 0  # rows left to wait: not searchable, a hold, the cap
    # The mined orgs' chat documents held back because their channel's members were not
    # told that a model reads it (`notice`), or the source records no entry for it
    # (`no_entry`), as the table holds them after the pass.
    held_notice: int = 0
    held_no_entry: int = 0
    errors: list[str] = field(default_factory=list)
    # What stops every org's mining: a hold on every org's calls, no model, or a stop.
    stop: str = ""
    tally: SourceTally = field(default_factory=SourceTally)
    # The orgs this process scanned (`discover`), whose counts it keeps once it has mined.
    scanned: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PassClock:
    """A pass's time: its deadline on `time.monotonic()` and its length."""

    end: float
    deadline_s: float

    @classmethod
    def starting(cls, deadline_s: float) -> PassClock:
        return cls(time.monotonic() + deadline_s, deadline_s)

    @property
    def read_deadline(self) -> float:
        """When a document's model reads stop: shortly before the pass's deadline."""
        return self.end - _MINE_MARGIN_S

    @property
    def full_read_s(self) -> float:
        """The read time a document started early in a pass has: one that runs out of it
        will not fit in any pass."""
        return (self.deadline_s - _MINE_MARGIN_S) * _FULL_READ_SHARE

    def time_for_one(self) -> bool:
        return (
            not pass_context.stop_requested()
            and self.read_deadline - time.monotonic() >= _MIN_MINE_S
        )

    def time_to_scan(self) -> bool:
        """Whether an org's scan may start: within the pass's discovery share."""
        return time.monotonic() < self.end - self.deadline_s * (1 - _DISCOVERY_SHARE)


def lease_name(org: str, source_id: str) -> str:
    return f"decision_mining:{org}:{source_id}"


def _discovery_lease(org: str) -> str:
    return f"decision_mining:discovery:{org}"


_DISCOVERY = "discovery/"


def _cursor(org: str) -> Cursor[dict[str, Any]]:
    """An org's discovery state: `version` (the scan's resume point), `mining` (the
    sources that mined at the last pass) and `backfill` (the sources whose backfill has
    not ended). Source ids alone: where a backfill stands is kept apart (`_position_key`)."""
    return Cursor(f"{_DISCOVERY}{org}", {}, namespace=CURSOR_NS)


async def _cursors() -> dict[str, str]:
    """org -> its discovery state as stored, for each org that has one."""
    found = await code_index().all_state("", CURSOR_NS)
    return {
        key.removeprefix(_DISCOVERY): str(entry.get("value") or "")
        for key, entry in found.items()
        if key.startswith(_DISCOVERY)
    }


def _position_key(source_id: str) -> str:
    """The `loom.code_index_state` key of where a source's backfill stands (the last
    address of its last full page, '' before its first), under the source's own org and
    namespace: the namespace's erasure deletes it with the namespace's state rows
    (`code_index.purge`), where an address in the org's cursor would outlive it. The code
    index's `state_generation` leaves the prefix out, so a backfill's writes do not move
    what code readers of the namespace cache on."""
    return f"{CURSOR_NS}/backfill/{source_id}"


def _counts_key(source_id: str) -> str:
    """The `loom.code_index_state` key of a source's counts (`keep_counts`), beside where
    its backfill stands."""
    return f"{CURSOR_NS}/counts/{source_id}"


def _version(row: MiningRow | None) -> int:
    return max(row.version + 1 if row is not None else 0, time.time_ns())


async def run_pass(*, deadline_s: float) -> MiningPassResult:
    """Discover the orgs' documents while the pass's discovery share lasts, then mine every
    org's ripe rows until `deadline_s` is near. Nothing runs before every live process runs
    DECISION_MINING_MIGRATION."""
    result = MiningPassResult()
    if not await instances.fleet_at_cached(mining.DECISION_MINING_MIGRATION):
        pass_context.mark_idle()
        return result
    clock = PassClock.starting(deadline_s)
    refused = await org_registry.work_refused()
    by_org: dict[str, list[KnowledgeSource]] = defaultdict(list)
    # The orgs whose discovery state stays: those with a source that mines, and those
    # whose sources this pass does not read.
    kept: set[str] = set()
    mining_of: dict[str, list[Mining]] = {}
    for s in await source_store.all_active_sources():
        if not org_registry.takes_work(s.org, refused):
            kept.add(s.org)
        elif mining.eligible(s):
            by_org[s.org].append(s)
    orgs = sorted(by_org)
    start = next(_turns) % len(orgs) if orgs else 0
    work: list[tuple[str, list[Mining]]] = []
    for org in orgs[start:] + orgs[:start]:
        if pass_context.stop_requested():
            return result
        try:
            if not (sources := await mining_sources(org, by_org[org])):
                continue
            kept.add(org)
            mining_of[org] = sources
            if clock.time_to_scan():
                ready = await discover(org, sources, clock, result)
            else:
                ready = await last_ready(org, sources)
        except Exception as e:  # noqa: BLE001 — one org's discovery must not stop the others
            kept.add(org)
            log.warning("%s: discovery in %s failed: %s", WORKER, org, e)
            result.errors.append(f"{org}: discovery {type(e).__name__}")
            continue
        if ready:
            work.append((org, ready))
    await _forget_stopped(kept, result)
    result.orgs = len(work)
    await _mine_orgs(work, clock, result)
    for org in result.scanned:
        await keep_counts(org, mining_of[org], result)
    result.tally.note("mining", {org for org, _ in work}, unit="documents", least=_LEAST_TRIES)
    if not leader.runs_deployment_part():
        # The counts are every pod's: one process exports them, and they stand for none here.
        metrics.clear_mining_held()
    elif await _count_held(work, result):
        metrics.set_mining_held(notice=result.held_notice, no_entry=result.held_no_entry)
    if not (result.discovered or result.mined or result.failed or result.errors):
        pass_context.mark_idle()
    return result


async def _count_held(work: list[tuple[str, list[Mining]]], result: MiningPassResult) -> bool:
    """Count the chat documents of `work` that wait for their channel's notice, as the
    table holds them (a held row backs off between checks, so one pass sees only some):
    one read for every org (`store.held_counts`), since the pass's mining may have taken
    its time; whether it was read."""
    chats = [(org, m.sid) for org, ready in work for m in ready if m.src.kind == CHAT_KIND]
    try:
        result.held_notice, result.held_no_entry = await store.held_counts(chats)
    except Exception as e:  # noqa: BLE001 — a count read must not fail the mined pass
        log.warning("%s: held counts unread: %s", WORKER, e)
        return False
    return True


async def mining_sources(org: str, eligible: Sequence[KnowledgeSource]) -> list[Mining]:
    """The sources of `eligible` that mine, with the deployment's quiet period: one controls
    read for the assigned ones, whose switch is their controls' (a row that does not
    decode reads off)."""
    assigned = [(s.namespace, s.name) for s in eligible if is_assigned(s)]
    rows = await controls_store.read_controls_across(org, assigned)
    quiet = settings.knowledge_mining_quiet_period_seconds
    return [
        Mining(s, quiet)
        for s in eligible
        if mining.mines(
            s,
            controls_domain.mining_json_of(
                rows.get((s.namespace, s.name)), kind=s.kind, source_id=s.source_id
            ),
        )
    ]


# --- Discovery ---


async def discover(
    org: str, sources: list[Mining], clock: PassClock, result: MiningPassResult
) -> list[Mining]:
    """Make pending the documents of `sources` written since the org's last scan, and page
    each source in backfill further while `clock`'s discovery share lasts; the sources
    whose backfill has ended, which may be mined. One scan of the sources' homes, never one
    a source, by one process at a time: while another scans the org, the sources its last
    scan left ready."""
    try:
        async with leases.cluster_lease(_discovery_lease(org), ttl_s=MINING_LEASE_TTL_S):
            return await _discover(org, sources, clock, result)
    except leases.LeaseBusy:
        return await last_ready(org, sources)


async def last_ready(org: str, sources: list[Mining]) -> list[Mining]:
    """The sources of `sources` the org's last scan left ready: mining then, and with
    their backfill ended."""
    state = await _state(org)
    known, backfill = set(state.get("mining") or []), set(state.get("backfill") or [])
    return [m for m in sources if m.sid in known and m.sid not in backfill]


async def _state(org: str) -> dict[str, Any]:
    """An org's discovery state as its last writer left it, which may be another process's
    pass a moment ago: a replica behind on that write would take a source in backfill for
    one whose backlog is known."""
    with sequential_reads():
        return await _cursor(org).read()


async def _discover(
    org: str, sources: list[Mining], clock: PassClock, result: MiningPassResult
) -> list[Mining]:
    cursor = _cursor(org)
    state = await _state(org)
    now_version = time.time_ns() - DIRTY_GRACE_S * 10**9
    ids = {m.sid for m in sources}
    known = set(state.get("mining") or [])
    # A source that starts mining is backfilled from its first address; one that stopped
    # leaves the cursor.
    starting = ids - known
    backfill = (set(state.get("backfill") or []) & ids) | starting
    # With no source mining before, the scan starts at now: the backfill covers the rest.
    version = int(state["version"]) if known & ids and state.get("version") else now_version
    homes = _Homes(sources)
    for m in sources:
        if m.sid in starting:
            # A native source's first backfill takes what its sync mined before the scan
            # makes any of its documents pending.
            if served(m.src):
                await _import_mined(m)
            await code_index().set_state(org, m.src.namespace, _position_key(m.sid), "")
    if starting:
        # Named before any page is read: a pass cut short leaves each backfill where it
        # stands, and the next resumes it there rather than at its first address.
        await cursor.write(
            {"version": version, "mining": sorted(ids), "backfill": sorted(backfill)}
        )
    for _ in range(DISCOVERY_PAGES):
        found = await documents.written_since(
            org, version, limit=DISCOVERY_PAGE, namespaces=homes.namespaces
        )
        await _pend(org, homes, [(ns, uri) for ns, uri, _ in found], result)
        if len(found) < DISCOVERY_PAGE:
            # Every write older than the clock's grace is read; a later one has a later
            # version.
            version = max(version, now_version)
            break
        version = found[-1][2]
    for m in sources:
        if m.sid not in backfill:
            continue
        if not clock.time_to_scan():
            break  # the rest stay in backfill for a later pass
        if await _backfill(m, homes, clock, result):
            backfill.discard(m.sid)
    await cursor.write({"version": version, "mining": sorted(ids), "backfill": sorted(backfill)})
    result.scanned.append(org)
    return [m for m in sources if m.sid not in backfill]


async def _forget_stopped(kept: set[str], result: MiningPassResult) -> None:
    """Clear the discovery state of each org outside `kept` that still names a source, none
    of its sources mining now: one that mines again is backfilled again, and the org's
    scan starts at the pass that finds it. An org another process scans keeps its state
    until a later pass."""
    try:
        stored = await _cursors()
    except Exception as e:  # noqa: BLE001 — a later pass clears them; mining goes on
        log.warning("%s: discovery states unread: %s", WORKER, e)
        result.errors.append(f"discovery states {type(e).__name__}")
        return
    for org, raw in sorted(stored.items()):
        if org in kept or not raw:
            continue
        try:
            async with leases.cluster_lease(_discovery_lease(org), ttl_s=MINING_LEASE_TTL_S):
                await _cursor(org).clear()
        except leases.LeaseBusy:
            continue
        except Exception as e:  # noqa: BLE001 — one org's state must not stop the others' or the mining
            log.warning("%s: discovery state of %s not cleared: %s", WORKER, org, e)
            result.errors.append(f"{org}: discovery state {type(e).__name__}")


class _Homes:
    """Where an org's mining sources' documents live: each source by its namespace and
    the tag that marks a document its own (`copy_tag`)."""

    def __init__(self, sources: Iterable[Mining]) -> None:
        self.by_tag = {(m.src.namespace, copy_tag(m.src)): m for m in sources}
        self.by_namespace: dict[str, list[Mining]] = defaultdict(list)
        for m in self.by_tag.values():
            self.by_namespace[m.src.namespace].append(m)
        self.namespaces = sorted(self.by_namespace)

    def owner(self, namespace: str, head: MiningHead) -> Mining | None:
        """The mining source a live document of `namespace` is the sync's copy of; None
        for any other document."""
        if head["actor"] != SYNC_WORKER_ACTOR:
            return None
        return next(
            (m for t in head["tags"] if (m := self.by_tag.get((namespace, t))) is not None), None
        )


async def _backfill(m: Mining, homes: _Homes, clock: PassClock, result: MiningPassResult) -> bool:
    """Page `m`'s stored documents into pending rows from where its backfill stands, up to
    BACKFILL_PAGES pages while `clock`'s discovery share lasts, keeping where it stands
    after each full page; whether the source has no more."""
    src = m.src
    key = _position_key(m.sid)
    # Its last writer, a reset at the start or a page, may be another process's pass a
    # moment ago: a replica behind on a reset answers where an earlier backfill ended.
    with sequential_reads():
        after = await code_index().get_state(src.org, src.namespace, key)
    for _ in range(BACKFILL_PAGES):
        uris = await source_store.page_addresses(
            src.org, src.namespace, copy_tag(src), after, BACKFILL_PAGE
        )
        await _pend(src.org, homes, [(src.namespace, u) for u in uris], result)
        if len(uris) < BACKFILL_PAGE:
            return True
        after = uris[-1]
        await code_index().set_state(src.org, src.namespace, key, after)
        if not clock.time_to_scan():
            break
    return False


async def _import_mined(m: Mining) -> None:
    """Record as mined each revision a native source's sync state records as mined
    (`mined`, address -> revision, '' for a document with none), for each document with no
    row yet, then clear that map and the failed tries beside it (`_clear_mined`)."""
    src = m.src
    with sequential_reads():
        states = await source_store.read_states(
            src.org, src.namespace, {src.name: src.source_id}, maps=True
        )
    detail = json_object((states.get(src.name) or {}).get("detail", ""))
    stored = detail.get("mined")
    found = {
        u: r for u, r in (stored if isinstance(stored, dict) else {}).items() if isinstance(r, str)
    }
    if found:
        keys = [(src.source_id, src.namespace, u) for u in found]
        rows = await _rows(src.org, keys)
        at = datetime.fromtimestamp(0, UTC)  # unknown: a mined row is never chosen
        recorded = [
            MiningRow(
                src.namespace,
                src.source_id,
                src.namespace,
                u,
                str(r),
                "document",
                at,
                at,
                "mined",
                mined_revision=str(r),
                version=_version(None),
            )
            for u, r in sorted(found.items())
            if (src.source_id, src.namespace, u) not in rows
        ]
        await store.write(src.org, recorded)
    if "mined" in detail or "extract_waits" in detail:
        await _clear_mined(src)


async def _clear_mined(src: KnowledgeSource) -> None:
    """Remove the `mined` and `extract_waits` keys from a native source's sync state under
    the namespace's sources lease: the one write of the worker that takes it."""
    from server.knowledge.app import sources as source_ops  # it imports the sync

    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            if await source_ops.current_native_source(src) is None:
                return
            states = await source_store.read_states(
                src.org, src.namespace, {src.name: src.source_id}, maps=True
            )
        current = states.get(src.name) or {}
        detail = json_object(current.get("detail", ""))
        detail.pop("mined", None)
        detail.pop("extract_waits", None)
        await source_store.write_state(
            src.org,
            src.namespace,
            src.name,
            source_id=src.source_id,
            state_value=current.get("state_value", ""),
            detail=detail,
        )


async def _pend(
    org: str, homes: _Homes, keys: Sequence[tuple[str, str]], result: MiningPassResult
) -> None:
    """Bring the rows of the documents `keys` (namespace, address) up to their heads: a
    removed document's row is deleted, a live one whose revision is neither the row's nor
    the one last mined becomes pending. A document no mining source wrote is left out."""
    by_ns: dict[str, set[str]] = defaultdict(set)
    for ns, uri in keys:
        if ns in homes.by_namespace:
            by_ns[ns].add(uri)
    for ns, uris in sorted(by_ns.items()):
        heads = await documents.mining_heads(org, ns, sorted(uris))
        live = [(m, h) for h in heads if not h["gone"] and (m := homes.owner(ns, h))]
        gone = [h["source_uri"] for h in heads if h["gone"]]
        # A removed document's row, whichever source of the namespace holds it.
        wanted = [(m.sid, ns, h["source_uri"]) for m, h in live] + [
            (m.sid, ns, uri) for uri in gone for m in homes.by_namespace[ns]
        ]
        rows = await _rows(org, wanted)
        forgotten = sorted({uri for _sid, _ns, uri in rows} & set(gone))
        await store.forget(org, ns, forgotten)
        result.forgotten += len(forgotten)
        said = await discussion_turns.last_said(
            org, [(ns, h["source_uri"], h["revision"]) for _m, h in live]
        )
        writes = [
            row
            for m, h in live
            if (
                row := pending_row(
                    m,
                    ns,
                    h,
                    said.get((ns, h["source_uri"], h["revision"])),
                    rows.get((m.sid, ns, h["source_uri"])),
                )
            )
            is not None
        ]
        await store.write(org, writes)
        result.discovered += len(writes)


async def _rows(
    org: str, keys: Sequence[tuple[str, str, str]]
) -> dict[tuple[str, str, str], MiningRow]:
    """The mining rows of `keys` as their last writer left them. Each read decides a write
    of the rows, and that writer may be another process's pass a moment ago (an import, a
    page of a backfill, a settle) or this one's: a replica behind on it would make a
    document mined before pending again, or drop the outcome of a paid run."""
    with sequential_reads():
        return await store.rows_of(org, keys)


def pending_row(
    m: Mining, namespace: str, head: MiningHead, last_said: datetime | None, row: MiningRow | None
) -> MiningRow | None:
    """The pending row of a live document of `m`, or None when its stored row already has
    its revision (a metadata-only rewrite keeps it, so a new version alone never mines
    again) or was last mined at it."""
    revision = mining.mined_revision(head)
    if row is not None and revision in (row.revision, row.mined_revision):
        return None
    meta = dict(head)
    origin = mining.origin_of_doc(meta)
    said = mining.said_at_of(meta, last_said, as_aware_utc(head["ingested_at"]))
    return MiningRow(
        m.src.namespace,
        m.sid,
        namespace,
        head["source_uri"],
        revision,
        origin,
        said,
        mining.ripe_at(said, origin, m.quiet_s),
        "pending",
        mined_revision=row.mined_revision if row is not None else "",
        mined_at=row.mined_at if row is not None else None,
        version=_version(row),
    )


# --- Counts ---


async def keep_counts(org: str, sources: Sequence[Mining], result: MiningPassResult) -> None:
    """Keep the counts of the rows of `sources` (`store.counts`) where
    `knowledge.source.list` and `inspect` read them (`kept_counts`): one statement over
    every row of the org's sources a pass, rather than one at every read, and a state row
    written only where a count changed."""
    try:
        counted = await store.counts(org, [m.sid for m in sources])
        by_ns: dict[str, dict[str, str]] = defaultdict(dict)
        for m in sources:
            c = counted.get(m.sid) or store.Counts()
            by_ns[m.src.namespace][_counts_key(m.sid)] = _counts_json(c)
        for ns, values in sorted(by_ns.items()):
            # Another process's pass may have written them a moment ago.
            with sequential_reads():
                stored = await _states(org, ns, sorted(values))
            if changed := {k: v for k, v in values.items() if stored.get(k) != v}:
                await code_index().set_states(org, ns, changed)
    except Exception as e:  # noqa: BLE001 — the counts must not fail the mined pass
        log.warning("%s: counts of %s not kept: %s", WORKER, org, e)
        result.errors.append(f"{org}: counts {type(e).__name__}")


async def kept_counts(org: str, sources: Sequence[KnowledgeSource]) -> dict[str, store.Counts]:
    """source id -> the counts the last pass that scanned its org kept (`keep_counts`), for
    each of `sources` with some: one point read for each namespace."""
    by_ns: dict[str, list[str]] = defaultdict(list)
    for s in sources:
        by_ns[s.namespace].append(s.source_id)
    found: dict[str, store.Counts] = {}
    for ns, ids in sorted(by_ns.items()):
        stored = await _states(org, ns, [_counts_key(i) for i in ids])
        for i in ids:
            if raw := stored.get(_counts_key(i)):
                found[i] = _counts_of(raw)
    return found


async def _states(org: str, ns: str, keys: list[str]) -> dict[str, str]:
    """The values of the namespace's state rows `keys`, a form field's worth of keys a
    read."""
    found: dict[str, str] = {}
    for part in chunks(keys):
        found.update(await code_index().get_states(org, ns, part))
    return found


def _counts_json(c: store.Counts) -> str:
    """`c` as its state row holds it."""
    at = c.last_mined_at.isoformat() if c.last_mined_at is not None else ""
    return json.dumps({**dataclasses.asdict(c), "last_mined_at": at}, sort_keys=True)


def _counts_of(raw: str) -> store.Counts:
    """The counts a state row holds (`_counts_json`); a field it lacks reads 0 or ''."""
    kept = json.loads(raw)
    at = str(kept.get("last_mined_at") or "")
    return store.Counts(
        pending=int(kept.get("pending", 0)),
        mined=int(kept.get("mined", 0)),
        failed=int(kept.get("failed", 0)),
        last_mined_at=datetime.fromisoformat(at) if at else None,
        reason=str(kept.get("reason", "")),
    )


# --- Mining ---


async def _mine_orgs(
    work: list[tuple[str, list[Mining]]], clock: PassClock, result: MiningPassResult
) -> None:
    """Mine every org's ripe rows at once, under one gate for the pass
    (`PASS_CONCURRENCY`), until the pass's read time or a stop ends it."""
    from server.memory.app.decision_extract import no_model_error

    why = ""
    if error := no_model_error():
        # A missing key is a fault; the supervisor runs no pass under LOOM_LLM_PROVIDER=none.
        log.warning("%s: no decisions mined: %s", WORKER, error)
        why = "no_model"
    off: frozenset[str] = frozenset()
    try:
        off = await customer.switched_off_orgs()
    except customer.SwitchUnread as e:
        # Fail closed: no org's documents are mined until the switch is read.
        log.info("%s: no decisions mined: %s", WORKER, e)
        why = why or "switch_unread"
    gate = asyncio.Semaphore(PASS_CONCURRENCY)

    async def one(org: str, ready: list[Mining]) -> None:
        try:
            await mine_batch(org, ready, clock, result, why or _off(org, off), gate=gate)
        except Exception as e:  # noqa: BLE001 — one org's mining must not stop the others
            log.warning("%s: mining in %s failed: %s", WORKER, org, e)
            result.errors.append(f"{org}: mining {type(e).__name__}")

    # A stop (PassStopped), the one error `one` lets through, cancels the others before
    # it leaves the pass.
    await gather_or_cancel(*(one(org, ready) for org, ready in work))


async def mine_batch(
    org: str,
    ready: list[Mining],
    clock: PassClock,
    result: MiningPassResult,
    why: str = "",
    *,
    gate: asyncio.Semaphore | None = None,
) -> None:
    """Mine the ripe rows of `ready` (one `ripe_batch` for all of them), each source's
    newest said first, up to MINING_CONCURRENCY sources at once, each under its own lease
    and a place of `gate`, the pass's, which every org shares: its reads take one too.
    With `why` (the org's switch is off or unread, or no model) the rows wait with it."""
    gate = gate or asyncio.Semaphore(PASS_CONCURRENCY)
    async with gate:
        if result.stop or not clock.time_for_one():
            return
        rows = await store.ripe_batch(org, [m.sid for m in ready], utc_now(), BATCH)
        by_source: dict[str, list[MiningRow]] = defaultdict(list)
        for r in rows:
            by_source[r.source_id].append(r)
        sources = [m for m in ready if m.sid in by_source]
        if not sources:
            return
        if why:
            for m in sources:
                await _wait_all(org, by_source[m.sid], why, result)
            return
        # A source whose first row has a failed try (`ripe_batch` puts such rows first)
        # starts first, so a row that ran out of read time after a late start gets the most
        # of the pass.
        sources.sort(key=lambda m: by_source[m.sid][0].tries == 0)
        heads = await _heads(org, rows)
        notices = await _notices(org, sources)
    org_gate = asyncio.Semaphore(MINING_CONCURRENCY)

    async def one(m: Mining) -> None:
        async with org_gate, gate:
            if not result.stop:
                await _mine_source(m, by_source[m.sid], heads, notices.get(m.sid), clock, result)

    await gather_or_cancel(*(one(m) for m in sources))


async def _heads(org: str, rows: Sequence[MiningRow]) -> dict[tuple[str, str], MiningHead]:
    """The heads of the chosen rows' documents with their chunks' liveness, read once."""
    by_ns: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        by_ns[r.doc_namespace].add(r.source_uri)
    found: dict[tuple[str, str], MiningHead] = {}
    for ns, uris in sorted(by_ns.items()):
        for h in await documents.mining_heads(org, ns, sorted(uris), searchable=True):
            found[(ns, h["source_uri"])] = h
    return found


async def _notices(
    org: str, sources: Sequence[Mining]
) -> dict[str, Callable[[str], slack_domain.MiningHold]]:
    """source id -> why each of its channels' documents is held back (`slack.mining_hold_of`),
    for the chat sources of `sources`, from their sync states' follow members."""
    from server.knowledge.app import slack_sources  # it imports the sync

    chats: dict[str, list[KnowledgeSource]] = defaultdict(list)
    for m in sources:
        if m.src.kind == CHAT_KIND:
            chats[m.src.namespace].append(m.src)
    holds: dict[str, Callable[[str], slack_domain.MiningHold]] = {}
    for ns, srcs in sorted(chats.items()):
        states = await slack_sources.follow_states(org, ns, srcs)
        for s in srcs:
            holds[s.source_id] = slack_domain.mining_hold_of(
                states.get(s.source_id) or {}, source_mines=True
            )
    return holds


def _off(org: str, off: frozenset[str]) -> str:
    return "switched_off" if org in off else ""


async def _mine_source(
    m: Mining,
    rows: list[MiningRow],
    heads: dict[tuple[str, str], MiningHead],
    notice: Callable[[str], slack_domain.MiningHold] | None,
    clock: PassClock,
    result: MiningPassResult,
) -> None:
    """Mine one source's chosen rows in order under its lease, as the source's work
    (`as_source`: its tenant's model calls, the sync's writer actor, which wrote the
    decisions mined before); a busy lease leaves them to the process that holds it, and
    the rows a stop leaves are chosen again."""
    src = m.src
    if _HELD.left((src.org, src.namespace)) > 0:
        await _wait_all(src.org, rows, "held", result)
        return
    try:
        async with leases.cluster_lease(
            lease_name(src.org, src.source_id), ttl_s=MINING_LEASE_TTL_S
        ) as lease:
            # The rows were chosen before the lease, on a read that may trail the writes:
            # another process may have mined one since, or the scan made it pending again.
            # Only a row no write reached since is mined; a moved one is chosen again.
            current = await _rows(src.org, [r.key for r in rows])
            rows = [
                r for r in rows if (c := current.get(r.key)) is not None and c.version == r.version
            ]
            with (
                as_source(src, WORKER),
                source_context.for_source(src.source_id, operation=f"worker.{WORKER}"),
            ):

                def may_write() -> bool:
                    return lease.held and not pass_context.stop_requested()

                for n, row in enumerate(rows):
                    if result.stop or not clock.time_for_one():
                        return
                    head = heads.get((row.doc_namespace, row.source_uri))
                    stop = await _mine_row(m, row, head, notice, clock, may_write, result)
                    if stop is None:
                        continue
                    if stop.wait:
                        await _wait_all(src.org, rows[n:], stop.wait, result)
                    return
    except (leases.LeaseBusy, leases.LeaseLost):
        return
    except Exception as e:  # noqa: BLE001 — one source's failure must not stop the others
        log.warning("%s: mining %s/%s failed: %s", WORKER, src.namespace, src.name, e)
        result.errors.append(f"{src.namespace}/{src.name}: mining {type(e).__name__}")
        result.tally.handled(src, kind=type(e).__name__, failed_whole=True)


@dataclass(frozen=True)
class _Stop:
    """Why `_mine_row` leaves its row and the source's later ones: `wait` is recorded on
    them as why they wait, or nothing is when it is ''."""

    wait: str = ""


_STOPPED = _Stop()


async def _mine_row(
    m: Mining,
    row: MiningRow,
    head: MiningHead | None,
    notice: Callable[[str], slack_domain.MiningHold] | None,
    clock: PassClock,
    may_write: Callable[[], bool],
    result: MiningPassResult,
) -> _Stop | None:
    """Mine or settle one row: None to go on with the source's next row, else a `_Stop`."""
    src, org = m.src, m.src.org
    if head is None or head["gone"]:
        await store.forget(org, row.doc_namespace, [row.source_uri])
        result.forgotten += 1
        return None
    revision = mining.mined_revision(head)
    # A row never mined has '' too: a document with no revision is mined, and once mined
    # `pending_row` keeps it from being pending again at ''.
    if revision and revision == row.mined_revision:
        await _settle(org, row, _at(row, revision, state="mined", reason=""))
        return None
    if mining.machine_authored(head):
        result.skipped += 1
        await _settle(org, row, _at(row, revision, state="skipped", reason="machine_authored"))
        return None
    if not head["searchable"]:
        # Its chunks are written after its row, or embedded again: it waits, never given up.
        result.waiting += 1
        await _settle(org, row, _waited(row, revision, "not_searchable"))
        return None
    if notice is not None and (hold := notice(slack_domain.channel_of(row.source_uri))):
        result.waiting += 1
        await _settle(org, row, _waited(row, revision, _HOLD_REASONS[hold]))
        return None
    fleet_wait = (row.reason, row.revision) == (_ROLLOUT_WAIT, revision)
    if fleet_wait and not await decision_gates.removals_ready():
        # Its label would wait again: no model call before every live build keeps it.
        result.waiting += 1
        await _settle(org, row, _waited(row, revision, _ROLLOUT_WAIT))
        return None
    if settings.llm_disabled():
        result.stop = "no_model"  # applied mid-pass: the rest waits with no try spent
        return _STOPPED
    if await _over_cap(src):
        return _Stop("over_cap")
    if not await _still_mines(m):
        return _STOPPED  # turned off since the pass read it: no later document
    pass_context.check_stop()
    read_s = clock.read_deadline - time.monotonic()
    try:
        report, spent = await asyncio.create_task(
            _mine_one(src, row.source_uri, clock.read_deadline, may_write)
        )
    except LLMDisabledError:
        result.stop = "no_model"  # its client refused under a `none` applied since
        return _STOPPED
    except Exception as e:  # noqa: BLE001 — one document's failure must not stop the others
        log.warning("%s: mining %s failed: %s", WORKER, row.source_uri, e)
        await _failed(src, row, revision, f"failed:{type(e).__name__}", 0.0, result)
        return None
    return await _record(m, row, revision, report, spent, read_s >= clock.full_read_s, result)


async def _record(
    m: Mining,
    row: MiningRow,
    revision: str,
    report: ExtractReport,
    spent: float,
    full_read: bool,
    result: MiningPassResult,
) -> _Stop | None:
    """Settle `row` at `revision` from its run's `report`, which spent `spent` and had all
    the read time a pass gives when `full_read`: None to go on with the source's next row,
    else a `_Stop`."""
    src, org = m.src, m.src.org
    if report.error and settings.llm_disabled():
        result.stop = "no_model"
        return _STOPPED
    # A wait, not a try: what it wrote stays, and the row stays open.
    if report.write_stopped:
        if pass_context.stop_requested():
            result.stop = "stopped"
        return _STOPPED  # else the lease is lost: its holder mines the source now
    if (held := report.held) is not None:
        if isinstance(held, customer.GROUP_HOLDS):
            _HELD.hold([(org, src.namespace)], hold_seconds(held))
            return _Stop("held")
        result.stop = f"held:{held.code}"
        result.errors.append(f"{src.namespace}/{src.name}: mining held:{held.code}")
        return _STOPPED
    if report.out_of_time and full_read:
        # It had all the read time a pass gives and did not finish: no pass will do.
        result.tally.handled(src, kind="too_large_for_pass")
        result.given_up += 1
        gave_up = _at(row, revision, state="failed", reason="too_large_for_pass")
        await _settle(org, row, dataclasses.replace(gave_up, spent_usd=spent))
    elif report.label_wait:
        return await _label_waited(src, row, revision, report, spent, result)
    elif counts_as_try(report):
        log.warning(
            "%s: mining %s: %s",
            WORKER,
            row.source_uri,
            report.error or "; ".join(report.refused + [d.reason for d in report.dropped]),
        )
        reason = "out_of_time" if report.out_of_time else "not_run" if report.error else "refused"
        await _failed(src, row, revision, reason, spent, result)
    else:
        result.tally.handled(src)
        result.mined += 1
        result.flagged += len(report.flagged)
        mined = _at(row, revision, state="mined", reason="")
        await _settle(
            org,
            row,
            dataclasses.replace(
                mined, tries=0, mined_revision=revision, mined_at=utc_now(), spent_usd=spent
            ),
        )
    return None


# Why a chat document waits for its channel's notice, by `slack.mining_hold`'s answer.
_HOLD_REASONS = {"notice": "pending_notice", "no_entry": "no_entry"}
# Why a row waits for a label no live build may keep yet (`ExtractReport.label_wait`).
_ROLLOUT_WAIT = "label:rollout_incomplete"


async def _label_waited(
    src: KnowledgeSource,
    row: MiningRow,
    revision: str,
    report: ExtractReport,
    spent: float,
    result: MiningPassResult,
) -> _Stop | None:
    """Settle a row whose run waits for a label that cannot be derived or kept yet
    (`report.label_wait`): the document's own, or that of the decisions a candidate's
    placement or link scopes' search found; what the run wrote stays. None to go on with
    the source's next row, or a `_Stop` naming why its later rows wait with it: a document
    with no label of its own waits with every document of its namespace. A wait counts no
    try, but a candidate's comes after the run's model calls (`report.windows`), so past
    `failures.GIVE_UP_PASSES` waits in a row for the same label at the revision it counts
    one: a wait that does not clear stops paying for the document's reads every
    `mining.wait_s`. A wait for another reason before it (its chunks, a notice, the fleet
    mark) made no model call, so the count starts again."""
    why = f"label:{report.label_wait}"
    if not report.label_wait_own:
        return _Stop(why)
    counted = row if row.reason == why else dataclasses.replace(row, waits=0)
    waited = _waited(counted, revision, why)
    if report.windows and waited.waits > failures.GIVE_UP_PASSES:
        await _failed(src, row, revision, why, spent, result)
    else:
        result.waiting += 1
        await _settle(src.org, row, dataclasses.replace(waited, spent_usd=spent))
    return None


def counts_as_try(report: ExtractReport) -> bool:
    """Whether the run failed in a way a later run may not: it could not run, a window
    or a retire step was refused or lost, or a write was refused for a reason of the
    moment. A refusal every run gets (a blacklisted decision, a pinned peer) is not:
    the document is settled with the rest of its decisions written."""
    transient = [d for d in report.dropped if d.refused and not d.permanent]
    return bool(report.error or report.refused or transient)


async def _mine_one(
    src: KnowledgeSource, uri: str, read_deadline: float, may_write: Callable[[], bool]
) -> tuple[ExtractReport, float]:
    """`extract_document` on one document, its spend billed to the source's namespace,
    which the cap reads; the report and that spend. Run as its own task, so the cost
    accumulator it binds leaves the pass's own as it was. Once its writes finished, the
    decisions it recorded from a held document that quote a person a speaker erasure
    keeps out go (`speaker_saga.after_mined`): memory is not held."""
    from server.erasure.app import speaker_saga  # it imports this plane's app modules
    from server.memory.app.decision_extract import extract_document, finish_writes
    from server.workers.cost_event import emit_worker_cost_event_for

    started = time.monotonic()
    spend = cost_accumulator.begin_op()
    writes = TaskSet()
    try:
        report = await extract_document(
            src.org,
            src.namespace,
            uri,
            dry_run=False,
            read_deadline=read_deadline,
            may_write=may_write,
            writes=writes,
            # `_mine_row` left out the documents the channels' notices hold back.
            notice_checked=True,
        )
    finally:
        try:
            # A write unit a cancel left running bills to this accumulator (its task
            # copied this context): wait for this run's, so their spend is in the row.
            await finish_writes(writes)
        finally:
            spent = spend.cost_usd
            emit_worker_cost_event_for(
                org=src.org, namespace=src.namespace, operation=f"worker.{WORKER}", started=started
            )
    await speaker_saga.after_mined(src.org, src.namespace, uri)
    return report, spent


async def _over_cap(src: KnowledgeSource) -> bool:
    """Whether the worker's own spend in the namespace reached its share of the cap, or
    the whole cap is spent; a cap that cannot be read counts as reached. The calls
    finished so far are flushed first, so the read sees them."""
    from server.observability.budget import namespace_over_cap
    from server.observability.events import get_emitter

    await get_emitter().flush_now()
    return await namespace_over_cap(
        src.org,
        src.namespace,
        operation=f"worker.{WORKER}",
        share=float(settings.knowledge_source_sync_cap_share),
        fail_open=False,
    )


async def _still_mines(m: Mining) -> bool:
    """Whether the source still mines as its registration and controls read now."""
    src = m.src
    with sequential_reads():
        fresh = await source_store.get_source(src.org, src.namespace, src.name)
        if fresh is None or fresh.source_id != src.source_id:
            return False
        rows = (
            await controls_store.read_controls(src.org, src.namespace, [src.name])
            if is_assigned(fresh)
            else {}
        )
    raw = controls_domain.mining_json_of(
        rows.get(src.name), kind=fresh.kind, source_id=fresh.source_id
    )
    return mining.mines(fresh, raw)


def _at(row: MiningRow, revision: str, *, state: str, reason: str) -> MiningRow:
    """`row` at `revision` in `state`: its tries and waits count anew at a new revision."""
    same = revision == row.revision
    return dataclasses.replace(
        row,
        revision=revision,
        state=state,
        reason=reason,
        tries=row.tries if same else 0,
        waits=row.waits if same else 0,
    )


def _waited(row: MiningRow, revision: str, reason: str) -> MiningRow:
    """`row` waiting for `reason` at `revision`, chosen again after `mining.wait_s` of its
    waits there: no try counted."""
    waited = _at(row, revision, state="waiting", reason=reason)
    ripe = utc_now() + timedelta(seconds=mining.wait_s(waited.waits))
    return dataclasses.replace(waited, waits=min(waited.waits + 1, 65_535), ripe_at=ripe)


async def _failed(
    src: KnowledgeSource,
    row: MiningRow,
    revision: str,
    reason: str,
    spent: float,
    result: MiningPassResult,
) -> None:
    """One more failed try at `revision`; the row is given up after
    `failures.GIVE_UP_PASSES`, until its document is written again."""
    after = _at(row, revision, state="pending", reason=reason)
    tries = after.tries + 1
    result.tally.handled(src, kind=reason)
    result.failed += 1
    if tries >= failures.GIVE_UP_PASSES:
        result.given_up += 1
        after = dataclasses.replace(after, state="failed")
    await _settle(src.org, row, dataclasses.replace(after, tries=min(tries, 255), spent_usd=spent))


async def _wait_all(
    org: str, rows: Sequence[MiningRow], why: str, result: MiningPassResult
) -> None:
    """Record why the chosen `rows` were not mined, where it changed and no other write
    reached the row since it was chosen: each stays ripe and is chosen again."""
    result.waiting += len(rows)
    changed = [r for r in rows if (r.state, r.reason) != ("waiting", why)]
    current = await _rows(org, [r.key for r in changed])
    await store.write(
        org,
        [
            dataclasses.replace(r, state="waiting", reason=why, version=_version(r))
            for r in changed
            if (c := current.get(r.key)) is not None and c.version == r.version
        ],
    )


async def _settle(org: str, chosen: MiningRow, after: MiningRow) -> None:
    """Write `after`, the outcome of the row as it was chosen (`chosen`). Where another
    write reached the row since, only a document mined is recorded: a document removed
    meanwhile keeps no row, one the scan made pending again at a newer revision stays
    pending, recording what was mined, and one still at the mined revision is mined, so
    it is not mined again. Any other outcome is left to the newer write."""
    current = (await _rows(org, [chosen.key])).get(chosen.key)
    if current is None:
        return
    if current.version != chosen.version:
        if after.state != "mined":
            return
        if current.revision != after.revision:
            after = dataclasses.replace(
                current, mined_revision=after.mined_revision, mined_at=after.mined_at
            )
    await store.write(org, [dataclasses.replace(after, version=_version(current))])


__all__ = [
    "BACKFILL_PAGE",
    "BACKFILL_PAGES",
    "BATCH",
    "CURSOR_NS",
    "DISCOVERY_PAGE",
    "DISCOVERY_PAGES",
    "MINING_CONCURRENCY",
    "PASS_CONCURRENCY",
    "WORKER",
    "Mining",
    "MiningPassResult",
    "counts_as_try",
    "discover",
    "keep_counts",
    "kept_counts",
    "last_ready",
    "lease_name",
    "mine_batch",
    "mining_sources",
    "pending_row",
    "run_pass",
]
