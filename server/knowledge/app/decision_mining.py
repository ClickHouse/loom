"""The `decision_mining` worker's pass (docs/features/knowledge.md#mining-decisions): it
finds the documents of every source that mines (`mining.mines`), records each one's mining
state in `loom.decision_mining`, and mines the ripe ones into decision rows in the
source's namespace (`decision_extract.extract_document`, as `loom decisions extract`
does), each source's newest said first.

Discovery. One scan of an org's mining homes a pass (`documents.written_since` bound to
their namespaces, behind one org cursor) finds the documents written since the last one; a
document of a mining source whose revision is not the one last mined becomes `pending`,
ripe at once or, for a thread, the source's quiet period after its last message. A
source that starts mining, or mines again after a pass found it stopped, is first
backfilled: its stored documents are paged into `pending` rows over as many passes as
they take, and it is mined only once its whole backlog is known, so its newest documents
go first. A native source's first backfill takes the revisions its sync state records as
mined, so nothing is mined again. A removed document's row is deleted when the scan reads
its tombstone. The scan and the backfills read each home's derived shadow too, where a
document written under a label that names a namespace or a person, or carries items, is
stored: no decision is mined from one, since a decision is kept only in its namespace
itself, so it takes no row, and the pass's outcome counts those of its sources with no
live document at their address in the home (`stored_apart`), naming none. Orgs are
scanned in turn while the pass's first half lasts, and a backfill pages only then,
resuming at the next pass where it stands; an org not scanned in it mines the sources its
last scan left ready.

Uploads. A namespace whose `mine_uploads` is on mines its uploads, the documents no
source wrote, as one more source of the org (`mining.uploads_source`): the scan matches
a document of that namespace with no `source:` tag to it, unless a writer of its own
documents wrote it (`sources.SOURCE_ACTORS`) or a machine did (`mining.machine_authored`),
its backfill pages the namespace's live uploads, and it mines with the deployment's quiet
period and daily budget under its own lease, its spend and ledger rows booked to its id.
Turning the switch off stops it before its next document, as a source's does.

Per-item sources. A per-item source's documents live in its namespace's mirror
(`mining.mines_per_item`): its scan and backfill read the mirror, and each document is
mined into the mirror, each decision keyed by the document's list origin and read only by
the people that list admits. Until every live process reads such a decision there
(`decision_gates.per_item_ready`), its rows wait in state `waiting` with reason
`rollout`, no model called.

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
that label. A candidate left because the decision it would be placed onto is being
stated again after a privacy removal (`ExtractReport.rederive_wait`) waits too, never
counting a try, so its document is mined again until the re-derivation ended. Each
decision is labelled from its document and the decisions its placement read
(`decision_lineage_write.CandidateReads`), a derivation leg
(`derivation_census.DERIVATION_LEGS`). The org's switch, a hold on the namespace's model
calls and the namespace's share of its daily cost cap (`knowledge_source_sync_cap_share`)
leave the rows waiting. A failed try is counted on the revision and given up after
`failures.GIVE_UP_PASSES`; a document that ran out of a whole pass's read time is given
up at once. A document with a failed try comes first at the next pass, waiting since or
not, and its source first among its org's, so one that ran out of read time after a late
start gets the most of that pass. A document whose decisions a mining of another link
scope asked to compare again (`compare_keys`, `decision_lineage_write.ask_compare`) is
mined again at its revision, comparing them as decisions that run no link from it yet.
Once it is mined, a key stays only for a decision the run left on the document without
comparing it (`ExtractReport.asked_left`), for the document's next mining. A rolling
source mines only once an admin turned mining on for it, a per-item source a worker
feeds never under a window (`mining.switch_of`): before its
copies are mined, each one's revision and derivation time is recorded in its sync state,
which the governance pass stamps the decisions by before the copy's window ends, and a
copy whose decisions would come due too soon waits for its next derivation
(`_record_rolling`); a turn does not start while the pass asks for the source's lease,
and yields it once asked (`_stamp_wanted`). Nothing runs before every live process runs
`DECISION_MINING_MIGRATION`.

Options and budget. A source's mining options skip what they leave out
(`mining.not_mined_for`: a container not selected, a facet value excluded); a turn that
skipped some reads the options again once its rows are done, and reopens what it skipped
if an update changed them meanwhile. While a source has exclusion rules, a document whose
facets are not derived at its revision waits for them, never mined on facets it may not
hold. Each source mines within its daily budget (`mining_budget`): a turn reads the day's
spend once under the source's lease, and every document's spend, its lineage calls apart,
is recorded before the next document's check. Once the budget is spent, or set to 0,
every ripe pending row of the source is queued; a pass leaves the queued rows of a source
with nothing left unchosen, and the next UTC day's passes choose them with the pending
ones, newest said first: nothing is dropped. The cap and the org's holds are checked
first, and leave the rows waiting as before.

Counts. Once it has mined, the process that scanned an org counts each of its mining
sources' rows by state and keeps them in a state row of the source's namespace
(`keep_counts`), which `knowledge.source.list` and `inspect` read (`kept_counts`). The
process that runs the sharded workers' deployment-wide part also publishes the chat
documents held for their channel and how many sources whose budget is spent have had a
document queued for it longer than `knowledge_mining_queue_alert_days`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import logging
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.code.app.anchor_reads import Cursor
from server.code.app.reads import code_index
from server.core import instances, leases, naming, org_registry, source_context
from server.core.background import TaskSet, gather_or_cancel
from server.core.ch import sequential_reads
from server.core.ch_params import chunks
from server.core.datetimes import as_aware_utc, parse_iso_aware, utc_now
from server.core.errors import LLMDisabledError
from server.identity.app import upload_mining
from server.knowledge.app import (
    collection_wide_ack,
    mining_budget,
    mirrors,
    source_names,
    source_windows,
)
from server.knowledge.app.anchor_pass import DIRTY_GRACE_S
from server.knowledge.app.mining_budget import TurnBudget
from server.knowledge.app.source_sync import SourceTally, as_source
from server.knowledge.domain import failures, mining, rolling
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain.sources import (
    CHAT_KIND,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    copy_tag,
    has_home,
    home,
    json_object,
    served,
)
from server.knowledge.store import decision_mining as store
from server.knowledge.store import (
    discussion_turns,
    document_facets,
    documents,
    item_links,
    mining_spend,
)
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.decision_mining import MiningRow
from server.llm import customer
from server.memory.app import decision_gates
from server.observability import cost_accumulator, metrics, metrics_gauges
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
# not a setting: the source and discovery leases' takeover wait once a holder dies; a
# live holder renews them
MINING_LEASE_TTL_S = 120.0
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
# The values of one facet a document's exclusion check reads: past any field's values.
_FACET_VALUES_READ = 1_000  # not a setting: a bound on one keyed read per document
# Namespaces whose model calls are held, each until its hold ends: their rows wait.
_HELD: Held[tuple[str, str]] = Held()
_turns = itertools.count()  # each pass starts one org further on


@dataclass(frozen=True)
class Mining:
    """A source that mines, with the quiet period its threads wait and its mining options."""

    src: KnowledgeSource
    quiet_s: int
    options: controls_domain.MiningOptions = field(default_factory=controls_domain.MiningOptions)

    @property
    def sid(self) -> str:
        return self.src.source_id

    @property
    def is_uploads(self) -> bool:
        """Whether this is a namespace's uploads (`mining.uploads_source`)."""
        return mining.is_uploads_source(self.src)

    @property
    def budget_usd(self) -> float:
        """What the source may spend mining in a UTC day, as the settings read now."""
        return self.options.budget_usd(float(settings.knowledge_source_mining_daily_budget_usd))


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
    # Rows left to wait: not searchable, facets not derived, a hold, the cap.
    waiting: int = 0
    queued: int = 0  # chosen rows queued for a spent or paused daily budget
    # Rows the sources' mining options left out: a container not selected, a facet excluded.
    left_out: int = 0
    # The mined orgs' chat documents held back because their channel's members were not
    # told that a model reads it (`notice`), or the source records no entry for it
    # (`no_entry`), as the table holds them after the pass.
    held_notice: int = 0
    held_no_entry: int = 0
    # (org, shadow, address) of each document of a mining source the scans and backfills
    # found stored in its home's derived shadow alone (`_stored_apart`): never mined, and
    # counted with no address in the outcome.
    stored_apart: set[tuple[str, str, str]] = field(default_factory=set)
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


async def backfilling(org: str, source_ids: Iterable[str]) -> set[str]:
    """Those of `source_ids` whose stored documents the scan has not all found: in
    backfill, or not mining at its last pass, which backfills a source that starts. One
    read of the org's discovery state (`_state`)."""
    state = await _state(org)
    known, backfill = set(state.get("mining") or []), set(state.get("backfill") or [])
    return {sid for sid in source_ids if sid in backfill or sid not in known}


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
    # whose sources or uploads this pass does not read.
    kept: set[str] = set()
    mining_of: dict[str, list[Mining]] = {}
    for s in await source_store.all_active_sources():
        if not org_registry.takes_work(s.org, refused):
            kept.add(s.org)
        elif mining.eligible(s):
            by_org[s.org].append(s)
    uploads: dict[str, list[str]] = {}
    for org, namespaces in (await upload_mining.homes()).items():
        if org_registry.takes_work(org, refused):
            uploads[org] = namespaces
        else:
            kept.add(org)
    orgs = sorted(set(by_org) | set(uploads))
    start = next(_turns) % len(orgs) if orgs else 0
    work: list[tuple[str, list[Mining]]] = []
    for org in orgs[start:] + orgs[:start]:
        if pass_context.stop_requested():
            return result
        try:
            if not (sources := await mining_sources(org, by_org[org], uploads.get(org, ()))):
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
    await _publish_counts(work, result)
    if not (result.discovered or result.mined or result.failed or result.errors):
        pass_context.mark_idle()
    return result


async def _publish_counts(work: list[tuple[str, list[Mining]]], result: MiningPassResult) -> None:
    """Publish the pass's counts of `work` from the process that runs the sharded workers'
    deployment-wide part: the held chat documents (`_count_held`) and the sources queued
    past the alert days (`_count_queued_past`)."""
    if not leader.runs_deployment_part():
        # The counts are every pod's: one process exports them, and they stand for none here.
        metrics.clear_mining_held()
        metrics_gauges.set_decision_mining_queued_past(0)
        return
    if await _count_held(work, result):
        metrics.set_mining_held(notice=result.held_notice, no_entry=result.held_no_entry)
    await _count_queued_past(work, result)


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


async def _count_queued_past(
    work: list[tuple[str, list[Mining]]], result: MiningPassResult
) -> None:
    """Publish how many sources of `work` whose budget is spent now have had a document
    queued for it longer than `knowledge_mining_queue_alert_days`, logging each. Per org,
    one keyed read of the day's spend, this pass's included, then one count read of its
    spent sources alone: a source with budget left has its queued rows chosen meanwhile,
    and one paused at 0 holds them on purpose, so neither is read. A read that fails
    publishes nothing, rather than a count short of that org: the gauge reports the
    previous pass's count for up to an hour after it."""
    now = utc_now()
    before = now - timedelta(days=int(settings.knowledge_mining_queue_alert_days))
    cut = int(before.timestamp() * 1_000_000) * 1_000
    past_alert: list[str] = []
    for org, ready in work:
        budgets = [(m.src.namespace, m.sid, m.budget_usd) for m in ready if m.budget_usd > 0]
        try:
            spent = await mining_budget.spent(org, budgets, now) if budgets else frozenset()
            found = await store.counts(org, sorted(spent)) if spent else {}
        except Exception as e:  # noqa: BLE001 — a count read must not fail the mined pass
            log.warning("%s: queued counts in %s unread: %s", WORKER, org, e)
            result.errors.append(f"{org}: queued counts {type(e).__name__}")
            return
        past_alert += [
            f"{org}/{sid}" for sid, c in sorted(found.items()) if 0 < c.queued_since < cut
        ]
    metrics_gauges.set_decision_mining_queued_past(len(past_alert))
    if past_alert:
        log.warning(
            "%s: %d sources with documents queued for a spent budget past the alert days, "
            "by org/source: %s",
            WORKER,
            len(past_alert),
            ", ".join(past_alert[:20]),
        )


async def mining_sources(
    org: str, eligible: Sequence[KnowledgeSource], uploads: Sequence[str] = ()
) -> list[Mining]:
    """The sources of `eligible` that mine, with their quiet periods and options: one
    controls read for all of them, since a native source's options are in its controls
    too. A controls row that does not decode reads as no mining option: an assigned source
    does not mine, a native one mines with the deployment's quiet period and budget. An
    assigned source whose switch no admin set, and a per-item one whatever its switch,
    mines only while no window bounds its copies (`mining.window_holds`): the windows of
    those are read once, a read that fails failing the org's pass. A source withheld for
    an acknowledgement or a declaration past its deadline (`collection_wide_ack.withheld`)
    mines nothing until a person acknowledges or declares. Then the uploads of each of the
    namespaces `uploads`, with the deployment's quiet period and budget. A per-item source
    names its namespace's mirror, where its documents live; one whose namespace has no
    mirror holds no document and is left out."""
    rows = await controls_store.read_controls_across(org, [(s.namespace, s.name) for s in eligible])
    found, held = [], []
    # A per-item source's documents live in its namespace's mirror; one with none holds none.
    for s in await mirrors.homed_all(org, eligible):
        if not has_home(s):
            continue
        raw = controls_domain.mining_json_of(
            rows.get((s.namespace, s.name)), kind=s.kind, source_id=s.source_id
        )
        if mining.mines(s, raw) and not collection_wide_ack.withheld(s):
            options = controls_domain.MiningOptions.parse(raw)
            quiet = options.quiet_s(settings.knowledge_mining_quiet_period_seconds)
            found.append(Mining(s, quiet, options))
            if mining.window_holds(s, raw):
                held.append(s)
    if held:
        windows = await source_windows.windows(held)
        found = [m for m in found if windows.get(m.sid) is None]
    quiet_s = settings.knowledge_mining_quiet_period_seconds
    found.extend(Mining(mining.uploads_source(org, ns), quiet_s) for ns in uploads)
    return found


# --- Discovery ---


async def discover(
    org: str, sources: list[Mining], clock: PassClock, result: MiningPassResult
) -> list[Mining]:
    """Make pending the documents of `sources` written since the org's last scan, and page
    each source in backfill further while `clock`'s discovery share lasts; the sources
    whose backfill has ended, which may be mined. One scan of the sources' homes and their
    derived shadows (`_Homes.scanned`), never one a source, by one process at a time: while
    another scans the org, the sources its last scan left ready."""
    try:
        async with leases.cluster_lease(_discovery_lease(org), ttl_s=MINING_LEASE_TTL_S):
            return await _discover(org, sources, clock, result)
    except leases.LeaseBusy:
        return await last_ready(org, sources)


async def last_ready(org: str, sources: list[Mining]) -> list[Mining]:
    """The sources of `sources` the org's last scan left ready: mining then, and with
    their backfill ended (none `backfilling`)."""
    starting = await backfilling(org, [m.sid for m in sources])
    return [m for m in sources if m.sid not in starting]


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
            org, version, limit=DISCOVERY_PAGE, namespaces=homes.scanned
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
    """Where an org's mining sources' documents live: each source by its home (`home`: its
    namespace, or a per-item source's mirror) and the tag that marks a document its own
    (`copy_tag`), and a namespace's uploads by the namespace. A home that is no mirror has
    a derived shadow, where a document of its sources written under a label that names a
    namespace or a person, or carries items, is stored (`shadows`, by name): the scan reads
    it beside the homes (`scanned`), to count what it holds and never mine it."""

    def __init__(self, sources: Iterable[Mining]) -> None:
        sources = list(sources)
        self.by_tag = {home(m.src): m for m in sources if not m.is_uploads}
        self.uploads = {m.src.namespace: m for m in sources if m.is_uploads}
        self.by_namespace: dict[str, list[Mining]] = defaultdict(list)
        for (namespace, _tag), m in self.by_tag.items():
            self.by_namespace[namespace].append(m)
        for namespace, m in self.uploads.items():
            self.by_namespace[namespace].append(m)
        self.namespaces = sorted(self.by_namespace)
        self.shadows = {
            naming.shadow_of(ns): ns for ns in self.namespaces if not naming.is_reserved_name(ns)
        }
        self.scanned = sorted([*self.namespaces, *self.shadows])

    def owner(self, namespace: str, head: MiningHead) -> Mining | None:
        """The mining source a live document of `namespace` is the sync's copy of, or the
        namespace's uploads for an upload (`mining.is_upload`); None for any other document.
        A machine-authored upload is left out here, never mined, rather than given a row
        that takes a place in its batch (`BATCH`) at each choice."""
        if mining.is_upload(head["tags"], head["actor"]):
            return None if mining.machine_authored(head) else self.uploads.get(namespace)
        if head["actor"] != SYNC_WORKER_ACTOR:
            return None
        return next(
            (m for t in head["tags"] if (m := self.by_tag.get((namespace, t))) is not None), None
        )


async def _backfill(m: Mining, homes: _Homes, clock: PassClock, result: MiningPassResult) -> bool:
    """Page `m`'s stored documents (a namespace's uploads: its live uploads) into pending
    rows from where its backfill stands, up to BACKFILL_PAGES pages while `clock`'s
    discovery share lasts, keeping where it stands after each full page; whether the source
    has no more. A source's documents are read at its home (`home`), and those stored in
    the home's derived shadow beside them, which are counted and never mined (`_pend`): a
    page of each name from the same address, the page ending at the smaller last address
    of the full reads, so neither name's addresses past it are skipped."""
    src = m.src
    key = _position_key(m.sid)
    stored_at = src.namespace if m.is_uploads else home(src)[0]
    shadow = naming.shadow_of(stored_at)
    names = [stored_at, *([shadow] if shadow in homes.shadows else [])]
    # Its last writer, a reset at the start or a page, may be another process's pass a
    # moment ago: a replica behind on a reset answers where an earlier backfill ended.
    with sequential_reads():
        after = await code_index().get_state(src.org, src.namespace, key)
    for _ in range(BACKFILL_PAGES):
        pages = [await _page(m, name, after) for name in names]
        end = min((uris[-1] for uris in pages if len(uris) == BACKFILL_PAGE), default=None)
        keys = [
            (name, u)
            for name, uris in zip(names, pages, strict=True)
            for u in uris
            if end is None or u <= end
        ]
        await _pend(src.org, homes, keys, result)
        if end is None:
            return True
        after = end
        await code_index().set_state(src.org, src.namespace, key, after)
        if not clock.time_to_scan():
            break
    return False


async def _page(m: Mining, namespace: str, after: str) -> list[str]:
    """The next BACKFILL_PAGE addresses past `after` in `namespace`, a home of `m` or its
    derived shadow, that hold a document of `m`: a copy its sync wrote, or an upload."""
    src = m.src
    if m.is_uploads:
        return await source_store.upload_addresses(src.org, namespace, after, BACKFILL_PAGE)
    return await source_store.page_addresses(
        src.org, namespace, copy_tag(src), after, BACKFILL_PAGE
    )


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
    """Remove the `mined` and `extract_waits` keys from a native source's sync state
    (`sources.update_sync_state`)."""
    from server.knowledge.app import sources as source_ops  # it imports the sync

    def clear(detail: dict[str, Any]) -> None:
        detail.pop("mined", None)
        detail.pop("extract_waits", None)

    await source_ops.update_sync_state(src, clear)


async def _record_rolling(
    turn: _Turn,
    window: rolling.Rolling | None,
    rows: Sequence[MiningRow],
    heads: Mapping[tuple[str, str], MiningHead],
) -> dict[str, rolling.Recorded | None] | None:
    """Before the turn of a source under `window` (`source_windows.window`) mines its
    `rows`, record in one state write the revision and derivation time of each copy it
    hands to the extractor (`rolling.MINED_KEY`, `rolling.record_mined`), under the
    source's mining lease the caller holds: the governance pass judges the edges under
    that lease, so it never reads an edge of a copy this turn mines before the copy's
    range. Address -> the copy recorded, at the revision the extractor mines, or None for
    one whose decisions would come due within `rolling.MINING_MARGIN`, which is not mined;
    an address the read of the live revisions missed is absent. None for a source under no
    window (docs/architecture/source-governance.md#rolling-sources)."""
    if window is None:
        return None
    src = turn.m.src
    handed = []
    for r in rows:
        head = heads.get((r.doc_namespace, r.source_uri))
        if head is None or head["gone"]:
            continue
        turn.judged[r.key] = await _settle_as(turn, r, head, mining.mined_revision(head))
        if turn.judged[r.key] is None:
            handed.append(r.source_uri)
    if not handed:
        return {}
    namespace, tag = home(src)
    with sequential_reads():
        states = await source_store.read_states(
            src.org,
            src.namespace,
            {src.name: src.source_id},
            entries={src.name: {rolling.MINED_KEY: handed}},
        )
        live = await source_store.revisions_at(src.org, namespace, tag, handed)
    detail = json_object((states.get(src.name) or {}).get("detail", ""))
    since = parse_iso_aware(detail.get(rolling.SINCE_KEY))
    stored = rolling.mined_map(detail)
    soonest = utc_now() + rolling.MINING_MARGIN
    recorded: dict[str, rolling.Recorded | None] = {}
    added: dict[str, list[list[Any]]] = {}
    for d in live:
        uri, revision = d["source_uri"], int(d["revision"])
        at = rolling.counted_from(parse_iso_aware(d["derived_at"]), since)
        if at is None or (copy := rolling.Recorded.of(revision, at, window)).due <= soonest:
            recorded[uri] = None
            continue
        recorded[uri] = copy
        ranges = stored.get(uri, [])
        if (more := rolling.record_mined(ranges, revision, at)) != ranges:
            added[uri] = rolling.stored_ranges(more)
    if added:
        from server.knowledge.app import sources as source_ops  # it imports the sync

        def record(latest: dict[str, Any]) -> None:
            kept = latest.get(rolling.MINED_KEY)
            latest[rolling.MINED_KEY] = (kept if isinstance(kept, dict) else {}) | added

        await source_ops.update_sync_state(src, record)
    return recorded


async def _stamp_wanted(src: KnowledgeSource) -> bool:
    """Whether the governance pass found a turn of the rolling source holding its mining
    lease within `rolling.STAMP_WAIT` (`rolling.STAMP_WANTED_KEY`): its decision step
    waits for the lease, so the turn stops before its next document."""
    with sequential_reads():
        states = await source_store.read_states(src.org, src.namespace, {src.name: src.source_id})
    detail = json_object((states.get(src.name) or {}).get("detail", ""))
    wanted = parse_iso_aware(detail.get(rolling.STAMP_WANTED_KEY))
    return wanted is not None and utc_now() - wanted < rolling.STAMP_WAIT


async def _pend(
    org: str, homes: _Homes, keys: Sequence[tuple[str, str]], result: MiningPassResult
) -> None:
    """Bring the rows of the documents `keys` (namespace, address) up to their heads: a
    removed document's row is deleted, a live one whose revision is neither the row's nor
    the one last mined becomes pending. A document no mining source wrote is left out, and
    one in a home's derived shadow takes no row (`_stored_apart`)."""
    by_ns: dict[str, set[str]] = defaultdict(set)
    apart: dict[str, set[str]] = defaultdict(set)
    for ns, uri in keys:
        if ns in homes.by_namespace:
            by_ns[ns].add(uri)
        elif ns in homes.shadows:
            apart[ns].add(uri)
    for shadow, uris in sorted(apart.items()):
        found = await _stored_apart(org, homes, shadow, sorted(uris))
        result.stored_apart.update((org, shadow, uri) for uri in found)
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


async def _stored_apart(org: str, homes: _Homes, shadow: str, uris: Sequence[str]) -> list[str]:
    """Those of `uris` whose live document in `shadow`, a home's derived shadow, is a
    mining source's (`_Homes.owner`) while the home holds no live document there: one
    stored under a label that names a namespace or a person, or carries items. No decision
    is mined from it, since a decision is kept only in its namespace itself and would carry
    that label (`decision_extract.extract_document` refuses one), so it takes no row: the
    pass counts it. One beside a live document of the home, a person's kept version of
    it, is no such document: the home's is mined. Keyed reads of the heads, no text."""
    target = homes.shadows[shadow]
    heads = await documents.mining_heads(org, shadow, uris)
    owned = [h["source_uri"] for h in heads if not h["gone"] and homes.owner(target, h)]
    if not owned:
        return []
    shared = await documents.mining_heads(org, target, owned)
    live = {h["source_uri"] for h in shared if not h["gone"]}
    return [uri for uri in owned if uri not in live]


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
        compare_keys=row.compare_keys if row is not None else (),
    )


# --- Counts ---


async def keep_counts(org: str, sources: Sequence[Mining], result: MiningPassResult) -> None:
    """Keep the counts of the rows of `sources` (`store.counts`) where
    `knowledge.source.list` and `inspect` read them (`kept_counts`): one statement over
    every row of the org's sources a pass, rather than one at every read, and a state row
    written only where a count changed. A namespace's uploads are left out: no source row
    lists them, so nothing reads their counts."""
    sources = [m for m in sources if not m.is_uploads]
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
        queued=int(kept.get("queued", 0)),
        queued_since=int(kept.get("queued_since", 0)),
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
    With `why` (the org's switch is off or unread, or no model) the rows wait with it.
    The queued rows of a source whose budget the day's spend leaves nothing of are not
    chosen: they wait for a later day, or for a raised budget, with no read of theirs."""
    gate = gate or asyncio.Semaphore(PASS_CONCURRENCY)
    async with gate:
        if result.stop or not clock.time_for_one():
            return
        now = utc_now()
        spent: frozenset[str] = frozenset()
        if not why:
            budgets = [(m.src.namespace, m.sid, m.budget_usd) for m in ready]
            spent = await mining_budget.spent(org, budgets, now)
        rows = await store.ripe_batch(org, [m.sid for m in ready], now, BATCH, spent=spent)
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
        facets = await _facets(org, sources, by_source, heads)
    org_gate = asyncio.Semaphore(MINING_CONCURRENCY)

    async def one(m: Mining) -> None:
        async with org_gate, gate:
            if not result.stop:
                await _mine_source(
                    m, notices.get(m.sid, {}), facets, by_source[m.sid], heads, clock, result
                )

    await gather_or_cancel(*(one(m) for m in sources))


@dataclass(slots=True)
class _Turn:
    """One source as a pass mines it under its lease: its channel entries a chat
    document's notice hold reads, its budget for the turn, the facets of its chosen
    documents an exclusion rule names, its window and a rolling source's recorded
    revisions, and how many rows its options left out."""

    m: Mining
    # `mining.notice_entries`: {} for a source of another kind.
    channels: Mapping[str, Any]
    budget: TurnBudget
    # (document namespace, address) -> facet -> values: only the excluded facets' values,
    # of the documents whose facets are derived at their revision.
    facets: Mapping[tuple[str, str], Mapping[str, Sequence[str]]]
    # The source's window as the turn read it (`source_windows.window`), by which the
    # extractor judges each copy with no read of its own.
    window: rolling.Rolling | None
    # A rolling source's copies recorded before they are mined (`_record_rolling`): address
    # -> the copy recorded, None for one whose decisions would come due too soon. None for
    # a source that is not rolling.
    rolling_copies: Mapping[str, rolling.Recorded | None] | None = None
    # Row key -> how `_settle_as` judged it when `_record_rolling` read it, which
    # `_settled` takes in place of judging it again: what it reads holds for the turn.
    judged: dict[tuple[str, str, str], MiningRow | None] = field(default_factory=dict)
    left_out: int = 0
    # Whether a per-item source's documents may be mined (`decision_gates.per_item_ready`).
    per_item_ready: bool = False

    def not_mined(self, row: MiningRow, head: MiningHead) -> str:
        """Why the source's options leave the document out, or leave it to wait for its
        facets (`mining.FACETS_PENDING`); '' when they do not."""
        return mining.not_mined_for(
            self.m.options,
            self.m.src.kind,
            row.source_uri,
            head["tags"],
            self.facets.get((row.doc_namespace, row.source_uri)),
        )


async def _facets(
    org: str,
    sources: Sequence[Mining],
    by_source: Mapping[str, Sequence[MiningRow]],
    heads: Mapping[tuple[str, str], MiningHead],
) -> dict[tuple[str, str], dict[str, list[str]]]:
    """(document namespace, address) -> facet -> values of the chosen rows of each source
    with exclusion rules, of the facets those rules name, for each document whose facets
    are derived at its head's revision: its derivation record reads `current` there. A
    document left out has its facets still to derive, or derived at an older revision.
    One keyed read of the records per namespace, then one per facet named, both on every
    replica's writes and in that order, so a record read current has its facets: its
    derive wrote them first."""
    wanted: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for m in sources:
        for facet, _values in m.options.exclude:
            wanted[facet].update((r.doc_namespace, r.source_uri) for r in by_source[m.sid])
    by_ns: dict[str, set[str]] = defaultdict(set)
    for ns, uri in {item for items in wanted.values() for item in items}:
        by_ns[ns].add(uri)
    found: dict[tuple[str, str], dict[str, list[str]]] = {}
    for ns, uris in sorted(by_ns.items()):
        for uri, r in (await item_links.derivation_records(org, ns, sorted(uris))).items():
            head = heads.get((ns, uri))
            if head is not None and r.state == "current" and r.revision == head["revision"]:
                found[(ns, uri)] = {}
    with sequential_reads():
        for facet, items in sorted(wanted.items()):
            if derived := sorted(items & found.keys()):
                held = await document_facets.items_facets(
                    org, derived, limit=_FACET_VALUES_READ, field=facet
                )
                for item, by_field in held.items():
                    found[item].update(by_field)
    return found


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


async def _notices(org: str, sources: Sequence[Mining]) -> dict[str, Mapping[str, Any]]:
    """source id -> the channel entries `mining.notice_hold` reads, for the chat sources of
    `sources`, from their sync states' follow members: one read per namespace, which takes
    no lease."""
    from server.knowledge.app import slack_sources  # it imports the sync

    chats: dict[str, list[KnowledgeSource]] = defaultdict(list)
    for m in sources:
        if m.src.kind == CHAT_KIND:
            chats[m.src.namespace].append(m.src)
    entries: dict[str, Mapping[str, Any]] = {}
    for ns, srcs in sorted(chats.items()):
        states = await slack_sources.follow_states(org, ns, srcs)
        for s in srcs:
            entries[s.source_id] = mining.notice_entries(s, states.get(s.source_id) or {})
    return entries


def _off(org: str, off: frozenset[str]) -> str:
    return "switched_off" if org in off else ""


async def _mine_source(
    m: Mining,
    channels: Mapping[str, Any],
    facets: Mapping[tuple[str, str], Mapping[str, Sequence[str]]],
    rows: list[MiningRow],
    heads: dict[tuple[str, str], MiningHead],
    clock: PassClock,
    result: MiningPassResult,
) -> None:
    """Mine one source's chosen rows in order under its lease, as the source's work
    (`as_source`: its tenant's model calls, the sync's writer actor, which wrote the
    decisions mined before); a busy lease leaves them to the process that holds it, and
    the rows a stop leaves are chosen again. The turn of a source under a window
    (`source_windows.window`, a worker-fed source's from its terms in force) does not
    start while the governance pass waits for the lease (`_stamp_wanted`), and its copies
    are recorded before any is mined (`_record_rolling`). The source's budget is read once the
    lease is held, so it counts what every earlier turn of the source spent. A turn whose
    options left rows out checks them against the stored ones before the lease goes
    (`_rejudge`)."""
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
                source_context.for_source(src.source_id, operation=mining.LEDGER_OPERATION),
            ):

                def may_write() -> bool:
                    return lease.held and not pass_context.stop_requested()

                # A read that fails fails the turn, which mines nothing.
                window = (await source_windows.windows([src]))[src.source_id]
                # A window that bounded the copies since the pass read it keeps a per-item
                # source from being mined (`mining.window_refuses`).
                if window is not None and mining.window_refuses(src):
                    return
                if window is not None and await _stamp_wanted(src):
                    return  # the lease goes to the decision step; the rows are chosen again
                budget = await TurnBudget.open(
                    src.org, src.namespace, src.source_id, m.budget_usd, utc_now()
                )
                ready = mining.mines_per_item(src) and await decision_gates.per_item_ready()
                turn = _Turn(m, channels, budget, facets, window, per_item_ready=ready)
                turn.rolling_copies = await _record_rolling(turn, window, rows, heads)
                try:
                    await _mine_rows(turn, rows, heads, clock, may_write, result)
                finally:
                    if turn.left_out:
                        await _rejudge(turn)
    except (leases.LeaseBusy, leases.LeaseLost):
        return
    except Exception as e:  # noqa: BLE001 — one source's failure must not stop the others
        log.warning("%s: mining %s/%s failed: %s", WORKER, src.namespace, src.name, e)
        result.errors.append(f"{src.namespace}/{src.name}: mining {type(e).__name__}")
        result.tally.handled(src, kind=type(e).__name__, failed_whole=True)


@dataclass(frozen=True)
class _Stop:
    """Why `_mine_row` leaves its row and the source's later ones: `wait` is recorded on
    them as why they wait, or nothing is when it is ''. A budget's reason
    (`mining.QUEUED_SPENT`, `QUEUED_PAUSED`) queues them instead (`_queue`)."""

    wait: str = ""


_STOPPED = _Stop()


async def _mine_rows(
    turn: _Turn,
    rows: list[MiningRow],
    heads: dict[tuple[str, str], MiningHead],
    clock: PassClock,
    may_write: Callable[[], bool],
    result: MiningPassResult,
) -> None:
    """Mine the turn's rows in order, until the pass's time, a stop or a row that leaves
    the rest: a spent budget queues the source's ripe rows (`_queue`), any other reason
    leaves them waiting with it. A turn that spent the rest of the budget queues them too,
    since a later pass that finds it spent chooses none of the queued ones; one that spent
    nothing leaves them to the next document's check."""
    src = turn.m.src
    for n, row in enumerate(rows):
        if result.stop or not clock.time_for_one():
            return
        head = heads.get((row.doc_namespace, row.source_uri))
        stop = await _mine_row(turn, row, head, clock, may_write, result)
        if stop is None:
            continue
        if stop.wait in (mining.QUEUED_SPENT, mining.QUEUED_PAUSED):
            await _queue(src, rows[n:], stop.wait, result)
        elif stop.wait:
            await _wait_all(src.org, rows[n:], stop.wait, result)
        return
    if turn.budget.turn_usd > 0 and (why := turn.budget.left().reason):
        await _queue(src, [], why, result)


async def _rejudge(turn: _Turn) -> None:
    """Make pending again the source's rows skipped for its options when the stored
    selection or exclusion is no longer the one the turn judged by: an update reopens the
    rows skipped before its write, not those this turn skipped after it on the options the
    pass read. Read after the turn's skips, so one of the two always reopens them.
    Best-effort: a failed check leaves them skipped until their documents change, and
    never hides how the turn ended."""
    src, judged = turn.m.src, turn.m.options
    try:
        with sequential_reads():
            rows = await controls_store.read_controls(src.org, src.namespace, [src.name])
            raw = controls_domain.mining_json_of(
                rows.get(src.name), kind=src.kind, source_id=src.source_id
            )
            stored = controls_domain.MiningOptions.parse(raw)
            if (stored.select, stored.exclude) != (judged.select, judged.exclude):
                await store.reopen(
                    src.org, src.source_id, (mining.NOT_SELECTED, mining.EXCLUDED), time.time_ns()
                )
    except Exception as e:  # noqa: BLE001 — the check must not hide how the turn ended
        log.warning("%s: options of %s/%s unchecked: %s", WORKER, src.namespace, src.name, e)


async def _mine_row(
    turn: _Turn,
    row: MiningRow,
    head: MiningHead | None,
    clock: PassClock,
    may_write: Callable[[], bool],
    result: MiningPassResult,
) -> _Stop | None:
    """Mine or settle one row: None to go on with the source's next row, else a `_Stop`."""
    src, org = turn.m.src, turn.m.src.org
    if head is None or head["gone"]:
        await store.forget(org, row.doc_namespace, [row.source_uri])
        result.forgotten += 1
        return None
    revision = mining.mined_revision(head)
    if await _settled(turn, row, head, revision, result):
        return None
    if (stop := await _not_now(turn, result)) is not None:
        return stop
    pass_context.check_stop()
    read_s = clock.read_deadline - time.monotonic()
    spend = _Spend()
    report: ExtractReport | None = None
    try:
        report = await asyncio.create_task(
            _mine_one(
                src,
                row.doc_namespace,
                row.source_uri,
                clock.read_deadline,
                may_write,
                spend,
                compare_again=row.compare_keys,
                rolling_copy=(turn.rolling_copies or {}).get(row.source_uri),
                window=turn.window,
            )
        )
    except LLMDisabledError:
        result.stop = "no_model"  # its client refused under a `none` applied since
        return _STOPPED
    except Exception as e:  # noqa: BLE001 — one document's failure must not stop the others
        log.warning("%s: mining %s failed: %s", WORKER, row.source_uri, e)
        await _failed(src, row, revision, f"failed:{type(e).__name__}", spend.usd, result)
        return None
    finally:
        # Whatever ended the run, a cancel included: its spend is filled once it ends.
        await _book_spend(turn.budget, spend, report)
    return await _record(
        turn.m, row, revision, report, spend.usd, read_s >= clock.full_read_s, result
    )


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
    elif report.rederive_wait:
        # A wait, never a try: the re-derivation may last until its removal's deadline.
        await _wait_spent(org, row, _waited(row, revision, _REDERIVE_WAIT), spent, result)
    else:
        result.tally.handled(src)
        result.mined += 1
        result.flagged += len(report.flagged)
        mined = _at(row, revision, state="mined", reason="")
        await _settle(
            org,
            row,
            dataclasses.replace(
                mined,
                tries=0,
                mined_revision=revision,
                mined_at=utc_now(),
                spent_usd=spent,
                compare_keys=tuple(report.asked_left),
            ),
        )
    return None


def _mined_there(row: MiningRow, revision: str) -> bool:
    """Whether the row was mined at `revision` with no decision asked to be compared again.
    A row never mined has '' too: a document with no revision is mined, and once mined
    `pending_row` keeps it from being pending again at ''."""
    return bool(revision) and revision == row.mined_revision and not row.compare_keys


async def _settled(
    turn: _Turn, row: MiningRow, head: MiningHead, revision: str, result: MiningPassResult
) -> bool:
    """Settle a row that is not mined at `revision` (`_settle_as`, as the turn judged it
    already when it recorded a rolling source's copies), or a rolling copy the turn may not
    mine now (`_rolling_wait`). Whether it did."""
    if row.key in turn.judged:
        settled = turn.judged.pop(row.key)
    else:
        settled = await _settle_as(turn, row, head, revision)
    if settled is None and turn.rolling_copies is not None:
        settled = _rolling_wait(row, revision, turn.rolling_copies)
    if settled is None:
        return False
    if settled.state == "waiting":
        result.waiting += 1
    elif settled.reason == _MACHINE_AUTHORED:
        result.skipped += 1
    elif settled.state == "skipped":
        result.left_out += 1
        turn.left_out += 1
    await _settle(turn.m.src.org, row, settled)
    return True


def _rolling_wait(
    row: MiningRow, revision: str, copies: Mapping[str, rolling.Recorded | None]
) -> MiningRow | None:
    """A rolling copy the turn may not mine now, judged right before its model calls, or
    None. One whose decisions come due within `rolling.MINING_MARGIN` now, recorded or not
    (`_record_rolling`), waits for its next derivation, never given up, checked again only
    at the longest wait, since only that derivation, which makes it pending anyway, or a
    new clock moves its due time. One the turn did not record for another reason (the
    read of the live revisions missed it, or it was settled when the turn recorded its
    copies) waits for a later turn to record it, as any wait."""
    if row.source_uri not in copies:
        return _waited(row, revision, _ROLLING_UNRECORDED)
    copy = copies[row.source_uri]
    if copy is None or copy.due <= utc_now() + rolling.MINING_MARGIN:
        return _waited(row, revision, _ROLLING_WAIT, wait_s=mining.LAST_WAIT_S)
    return None


async def _settle_as(
    turn: _Turn, row: MiningRow, head: MiningHead, revision: str
) -> MiningRow | None:
    """The row as it is settled at `revision` with no model call: mined there already with
    no decision asked to be compared again, left out by the source's options,
    machine-authored, or waiting (for its facets, its chunks, its channel's notice, every
    live build to read a per-item decision in its mirror (`_PER_ITEM_ROLLOUT_WAIT`) or every
    live build to keep its label); None for a row that goes to the extractor, a
    rolling copy's wait aside (`_rolling_wait`). The one judgement both the settling and a
    rolling source's record of what its turn mines (`_record_rolling`) read."""
    if _mined_there(row, revision):
        return _at(row, revision, state="mined", reason="")
    if left_out := turn.not_mined(row, head):
        if left_out == mining.FACETS_PENDING:
            # Derived after its write, or again: it waits, never judged on facets it may
            # not hold, and is never given up.
            return _waited(row, revision, left_out)
        return _at(row, revision, state="skipped", reason=left_out)
    if mining.machine_authored(head):
        return _at(row, revision, state="skipped", reason=_MACHINE_AUTHORED)
    if not head["searchable"]:
        # Its chunks are written after its row, or embedded again: it waits, never given up.
        return _waited(row, revision, "not_searchable")
    if hold := mining.notice_hold(turn.m.src, row.source_uri, turn.channels):
        return _waited(row, revision, _HOLD_REASONS[hold])
    if mining.mines_per_item(turn.m.src) and not turn.per_item_ready:
        # No decision of a mirror is read through its item's list on an older build.
        return _waited(row, revision, _PER_ITEM_ROLLOUT_WAIT)
    fleet_wait = (row.reason, row.revision) == (_ROLLOUT_WAIT, revision)
    if fleet_wait and not await decision_gates.removals_ready():
        # Its label would wait again: no model call before every live build keeps it.
        return _waited(row, revision, _ROLLOUT_WAIT)
    return None


async def _not_now(turn: _Turn, result: MiningPassResult) -> _Stop | None:
    """Why the source mines no document now, as `_mine_row` answers: no model, the cap,
    its switch turned off since the pass read it, the governance pass waiting for a
    rolling source's lease (`_stamp_wanted`), or its budget spent or paused; None when it
    mines."""
    if settings.llm_disabled():
        result.stop = "no_model"  # applied mid-pass: the rest waits with no try spent
        return _STOPPED
    if await _over_cap(turn.m.src):
        return _Stop("over_cap")
    if not await _still_mines(turn.m):
        return _STOPPED  # turned off since the pass read it: no later document
    if turn.rolling_copies is not None and await _stamp_wanted(turn.m.src):
        return _STOPPED  # the lease goes to the decision step; the rows are chosen again
    # After the cap and the holds, which leave the rows waiting: checked before every
    # document, with this pass's spend for the source counted.
    reason = turn.budget.left().reason
    return _Stop(reason) if reason else None


# Why a chat document waits for its channel's notice, by `mining.notice_hold`'s answer.
_HOLD_REASONS = {"notice": "pending_notice", "no_entry": "no_entry"}
# Why a per-item source's row waits for every live build to read a decision in a mirror
# through its item's list (`decision_gates.per_item_ready`).
_PER_ITEM_ROLLOUT_WAIT = "rollout"
# Why a row waits for a label no live build may keep yet (`ExtractReport.label_wait`).
_ROLLOUT_WAIT = "label:rollout_incomplete"
# Why a rolling source's copy waits: for its next derivation, the decisions mined from it
# now coming due too soon, or for a later turn to record it (`_rolling_wait`).
_ROLLING_WAIT = "rolling_due"
_ROLLING_UNRECORDED = "rolling_unrecorded"
# Why a row a machine wrote is skipped.
_MACHINE_AUTHORED = "machine_authored"
# Why a row waits for a decision a candidate would be placed onto, which its remaining
# sources are stating again after a privacy removal (`ExtractReport.rederive_wait`).
_REDERIVE_WAIT = "rederiving"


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
        await _wait_spent(src.org, row, waited, spent, result)
    return None


async def _wait_spent(
    org: str, row: MiningRow, waited: MiningRow, spent: float, result: MiningPassResult
) -> None:
    """Settle `row` as `waited`, a wait that counts no try, with what its run spent."""
    result.waiting += 1
    await _settle(org, row, dataclasses.replace(waited, spent_usd=spent))


def counts_as_try(report: ExtractReport) -> bool:
    """Whether the run failed in a way a later run may not: it could not run, a window
    or a retire step was refused or lost, or a write was refused for a reason of the
    moment. A refusal every run gets (a blacklisted decision, a pinned peer) is not:
    the document is settled with the rest of its decisions written."""
    transient = [d for d in report.dropped if d.refused and not d.permanent]
    return bool(report.error or report.refused or transient)


@dataclass(slots=True)
class _Spend:
    """What one document's mining spent on model calls, filled once its run ends, a failed
    run's included."""

    usd: float = 0.0
    calls: int = 0


async def _book_spend(budget: TurnBudget, spend: _Spend, report: ExtractReport | None) -> None:
    """Record one document's spend against its source's budget: its lineage calls
    (`report`) apart from the rest, which is mining, both counted before their one write.
    Rows that cannot be written leave the spend counted for the rest of the turn alone."""
    lineage_usd = report.lineage_usd if report is not None else 0.0
    lineage_calls = report.lineage_calls if report is not None else 0
    mined = (max(spend.usd - lineage_usd, 0.0), max(spend.calls - lineage_calls, 0))
    try:
        await budget.record(
            {mining_spend.MINING: mined, mining_spend.LINEAGE: (lineage_usd, lineage_calls)}
        )
    except Exception as e:  # noqa: BLE001 — a spend row that cannot be written must not fail the mined document
        log.warning("%s: spend of %s unrecorded: %s", WORKER, budget.source_id, e)


async def _queue(
    src: KnowledgeSource, rows: Sequence[MiningRow], why: str, result: MiningPassResult
) -> None:
    """Queue the source's ripe rows for its spent or paused budget (`why`): the chosen
    `rows` left, every pending row of the source ripe now, so its queued count holds them
    all, and every row queued for the other reason (`store.queue_ripe`). None is dropped:
    a later pass chooses them with the pending ones. The statement reads on every
    replica's writes: one that missed the row this turn just settled as mined would queue
    it again at a newer version, and a later day would mine it again."""
    result.queued += len(rows)
    with sequential_reads():
        await store.queue_ripe(src.org, src.source_id, utc_now(), why, time.time_ns())
    await _leave(src.org, rows, "queued", why)


async def _mine_one(
    src: KnowledgeSource,
    doc_namespace: str,
    uri: str,
    read_deadline: float,
    may_write: Callable[[], bool],
    spend: _Spend,
    *,
    compare_again: Sequence[str] = (),
    window: rolling.Rolling | None,
    rolling_copy: rolling.Recorded | None = None,
) -> ExtractReport:
    """`extract_document` on one document of `src` stored in `doc_namespace` (its
    namespace, or a per-item source's mirror), comparing the decisions `compare_again` names
    with the link scopes again (`MiningRow.compare_keys`), a rolling copy as
    `_record_rolling` recorded it alone (`rolling_copy`), the copy judged with no read by
    `src` and `window`, the window its turn read, its spend billed to the source's
    namespace, which the cap reads, in a marked row for a per-item source
    (`source_names.spend_marked`), and kept in `spend`, whether the run ends or raises.
    Run as its own task, so the cost accumulator it binds leaves the pass's own as it was.
    Once its writes finished, the decisions it recorded from a held document that quote a
    person a speaker erasure keeps out go (`speaker_saga.after_mined`): memory is not
    held."""
    from server.erasure.app import speaker_saga  # it imports this plane's app modules
    from server.memory.app.decision_extract import extract_document, finish_writes
    from server.workers.cost_event import emit_worker_cost_event_for, write_marked_cost_event_for

    started = time.monotonic()
    acc = cost_accumulator.begin_op()
    writes = TaskSet()
    try:
        report = await extract_document(
            src.org,
            doc_namespace,
            uri,
            dry_run=False,
            read_deadline=read_deadline,
            may_write=may_write,
            writes=writes,
            # `_mine_row` left out the documents the channels' notices hold back.
            notice_checked=True,
            compare_again=compare_again,
            rolling_copy=rolling_copy,
            mined_for=(src, window),
        )
    finally:
        try:
            # A write unit a cancel left running bills to this accumulator (its task
            # copied this context): wait for this run's, so their spend is in the row.
            await finish_writes(writes)
        finally:
            spend.usd, spend.calls = acc.cost_usd, acc.llm_calls
            org, namespace, op = src.org, src.namespace, mining.LEDGER_OPERATION
            # A per-item source's run read copies only some readers may read: its row is
            # marked, so its spend goes where a marked request's goes.
            if source_names.spend_marked(src):
                await write_marked_cost_event_for(
                    org=org, namespace=namespace, operation=op, started=started
                )
            else:
                emit_worker_cost_event_for(
                    org=org, namespace=namespace, operation=op, started=started
                )
    await speaker_saga.after_mined(src.org, doc_namespace, uri)
    return report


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
        operation=mining.LEDGER_OPERATION,
        share=float(settings.knowledge_source_sync_cap_share),
        fail_open=False,
    )


async def _still_mines(m: Mining) -> bool:
    """Whether the source still mines as its registration and controls read now, and is
    not withheld for an acknowledgement past its deadline; a namespace's uploads, as its
    `mine_uploads` reads now."""
    src = m.src
    if m.is_uploads:
        return await upload_mining.mines(src.org, src.namespace)
    with sequential_reads():
        fresh = await source_store.get_source(src.org, src.namespace, src.name)
        if fresh is None or fresh.source_id != src.source_id:
            return False
        rows = (
            await controls_store.read_controls(src.org, src.namespace, [src.name])
            if mining.switch_in_controls(fresh)
            else {}
        )
    raw = controls_domain.mining_json_of(
        rows.get(src.name), kind=fresh.kind, source_id=fresh.source_id
    )
    return mining.mines(fresh, raw) and not collection_wide_ack.withheld(fresh)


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


def _waited(row: MiningRow, revision: str, reason: str, *, wait_s: int | None = None) -> MiningRow:
    """`row` waiting for `reason` at `revision`, chosen again after `wait_s`, else
    `mining.wait_s` of its waits there: no try counted."""
    waited = _at(row, revision, state="waiting", reason=reason)
    ripe = utc_now() + timedelta(seconds=mining.wait_s(waited.waits) if wait_s is None else wait_s)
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
    """Leave the chosen `rows` waiting for `why`, counted (`_leave`)."""
    result.waiting += len(rows)
    await _leave(org, rows, "waiting", why)


async def _leave(org: str, rows: Sequence[MiningRow], state: str, why: str) -> None:
    """Record why the chosen `rows` were not mined (`state`, `why`), where it changed and
    no other write reached the row since it was chosen: each stays ripe and is chosen
    again."""
    changed = [r for r in rows if (r.state, r.reason) != (state, why)]
    current = await _rows(org, [r.key for r in changed])
    await store.write(
        org,
        [
            dataclasses.replace(r, state=state, reason=why, version=_version(r))
            for r in changed
            if (c := current.get(r.key)) is not None and c.version == r.version
        ],
    )


async def _settle(org: str, chosen: MiningRow, after: MiningRow) -> None:
    """Write `after`, the outcome of the row as it was chosen (`chosen`). Where another
    write reached the row since, only a document mined is recorded: a document removed
    meanwhile keeps no row; one the scan made pending again at a newer revision stays
    pending, recording what was mined; and one still at the mined revision is mined, so
    it is not mined again, unless it holds decisions asked to be compared again
    (`store.ask_compare`): it then stays pending. Either keeps every key the newer write
    left, since an ask made meanwhile may name again a decision the run compared before
    the decision that asks was written. Any other outcome is left to the newer write."""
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
        elif current.compare_keys:
            after = dataclasses.replace(after, state="pending", compare_keys=current.compare_keys)
    await store.write(org, [dataclasses.replace(after, version=_version(current))])


async def ask_compare(org: str, namespace: str, asks: Sequence[tuple[str, str, str]]) -> None:
    """Ask the next mining of each document of `asks` (document namespace, address,
    decision key) by a source of `namespace` to compare the decision with the link scopes
    again, as one that runs no link from the document yet (`MiningRow.compare_keys`): a
    document mined at its revision is mined again there, within its source's budget, at
    the cost of a whole mining of it. A document no source of `namespace` mines, or one
    skipped or given up, is not. The statement reads on every replica's writes: one that
    missed a row's settle (mined, given up, or gone with its document) would write the
    earlier row back over it at a newer version."""
    with sequential_reads():
        await store.ask_compare(org, namespace, asks, _version(None))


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
    "ask_compare",
    "backfilling",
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
