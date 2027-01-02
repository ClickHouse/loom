"""The lineage worker's pass (docs/architecture/decision-lineage.md): for each namespace
holding mined decisions, the backfill gives each standing extractor row that has no edge
of its own one, so a row an older build wrote, or one written while its edge failed, is
read through its lineage like any other; then the cascade retires, deletes or keeps the
decisions whose document left every read, and brings back those whose document is back;
a decision its act changed sends its lineage link set (`decision_lineage_links`): after the
act, or, when a privacy removal reached one of its sources, before it under the decision's
review lease held through the act, so the key settles only once no link row names the
removed item.

A pass visits the namespaces that hold edges and those a discovery read found holding
extractor rows, in key order from the cursor the worker supervisor stores, so a pass cut
by its deadline continues where it stopped. A namespace is backfilled only when its write
mark moved, its last run stopped at its row bound, or six hours went by, and swept by the
cascade only when its write mark or the fingerprint of the documents its edges cite
moved, its last sweep left work, or six hours went by, and its derived shadow is read for
what a purge of the namespace's name alone left there (`decision_residue`) at a process's
first turn, while the last read cut its page or left a key, and every six hours: a
quiet namespace costs no statement. One namespace's turn runs under its lease.
`decision_cascade_enabled` off stops the cascade and the residue leg at the next pass; the
backfill goes on.

Before the ring, the review leg (`decision_review.review_records_leg`) brings each
org's decision attestations in line with their review records and stores an upgrade
record for each attestation no record explains; it takes at most REVIEW_SHARE of the
pass. After the ring, the decision maker backfill (`decision_backfill.maker_leg`) empties
the extractor from the decision maker of the records an older build mined, for at most
MAKER_SHARE of the pass and never past STOP_SHARE of it, so it takes only the time the
ring's retirements and purges leave. Once the ring's cursor and counts are stored, the pass
counts the open decisions whose owner left past the alert days over every org of the
namespace directory it may take, for their gauge and a log line that names where they wait
(`decision_owners.aged_open`), round-robin from the cursor's `owners_after` until
OWNERS_STOP_SHARE of the deadline, so a ring cut at STOP_SHARE still counts them."""

from __future__ import annotations

import bisect
import itertools
import json
import logging
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, NamedTuple

from server.auth import namespace_labels
from server.core import label_scope, leases, namespace_write_marks, org_registry
from server.core.background import bounded_gather
from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.naming import is_mirror_name, is_shadow
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.assigned_source import is_copy_address
from server.knowledge.domain.removals import PRIVACY_CAUSES, Removal
from server.knowledge.domain.sources import json_object
from server.memory.app import (
    decision_backfill,
    decision_causes,
    decision_gates,
    decision_governing,
    decision_lineage,
    decision_lineage_links,
    decision_owners,
    decision_purge,
    decision_residue,
    decision_review,
)
from server.memory.app.decision_cascade_acts import (
    Batch,
    act,
    act_deletes,
    act_versions,
    by_version,
    judged_whole,
    note_gone_whole,
    retire_for_privacy,
    verdict_of,
)
from server.memory.domain import protection
from server.memory.domain.decision_lineage_links import source_address
from server.memory.domain.delete_marks import is_cascade, is_cascade_privacy
from server.memory.domain.labels import left_by_a_move
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    DECIDABLE_STATUSES,
    EXTRACTOR_AGENT,
    MEMORY_RESTORE_WINDOW,
    LineageEdge,
    MemoryKey,
    Verdict,
    cited_section,
    item_time_of,
    item_type_of,
    origin_of,
    orphan_marked,
    own_edges,
    source_name_of,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.domain.trust import row_content_sha256
from server.memory.store import MemoryRow, decision_reviews, memory_rows_by_identity_keys
from server.memory.store import decision_sources as store
from server.memory.store.decision_sources import Candidate
from server.memory.store.rows import IdentityKey
from server.observability import audit, metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass, set_worker_identity

log = logging.getLogger(__name__)

WORKER: Final = "decision_cascade"
# not a setting: pass bounds
ROWS_PER_NAMESPACE: Final = 2000
BACKFILL_BATCH: Final = 500  # not a setting: pass bound
DISCOVERY_EVERY: Final = timedelta(hours=6)
DISCOVERY_RETRY: Final = timedelta(minutes=30)  # after a failed discovery
FORCED_SWEEP_EVERY: Final = timedelta(hours=6)
STOP_SHARE: Final = 0.8  # no namespace starts past 80% of the deadline
OWNERS_STOP_SHARE: Final = 0.95  # no org's owners count starts past 95% of the deadline
# not a setting: the namespaces the owners count's log line names, the most decisions first
OWNERS_LOGGED: Final = 20
NAMESPACE_LEASE_TTL_S: Final = 120  # not a setting: the lease one namespace's pass holds
SEEN_MAX: Final = 20000  # not a setting: the process memory bound of _SEEN
CASCADE_BATCH: Final = 500  # not a setting: the keys one cascade batch reads and decides
ROTATE_EVERY_S: Final = 300  # not a setting: the pass interval; re-seeds the page order
# The verdicts whose act changes which sources a decision's lineage keeps, or whether it
# is served, and so its lineage links.
RELINKED: Final = frozenset({"retire", "keep", "revive", "release", "drop"})
# The counts a pass's status row keeps (server.workers.status.PUBLIC_COUNTS).
PUBLIC: Final = frozenset(
    {
        "retired",
        "deleted",
        "derived_deleted",
        "kept",
        "backfilled",
        "namespaces",
        "review_records_backfilled",
        "versions_purged",
        "versions_retired",
        "owners_capped_orgs",
        "owners_unread_orgs",
        "makers_emptied",
        "versions_rederiving",
    }
)
REVIEW_SHARE: Final = 0.3  # not a setting: the share of the pass the review leg may use
MAKER_SHARE: Final = 0.2  # not a setting: the share the decision maker backfill may use

Docs = tuple[tuple[str, int, int], ...]  # (doc namespace, newest version, rows), sorted


@dataclass(slots=True)
class _Seen:
    """What this process last did in a namespace; losing it costs one extra backfill, one
    extra sweep and a walk through the shadow whose reads of the audit start at each
    key's version."""

    mark: datetime | None = None  # the write mark at the last backfill
    backfilled_at: float = 0.0
    backfill_behind: bool = False  # the last backfill stopped at ROWS_PER_NAMESPACE
    backfill_after: str = ""  # the last key that run read, where the next one starts
    docs: Docs | None = None  # the document fingerprint at the last cascade sweep
    cascade_mark: datetime | None = None  # the write mark at the last cascade sweep
    swept_at: float = 0.0
    checked_at: float = 0.0  # the last visit, swept or not
    behind: bool = False  # the last sweep left work
    left_since: float | None = None  # the oldest gone document behind a left key
    purge_waiting_since: float | None = None  # the oldest privacy tombstone awaiting purge
    residue_at: float = 0.0  # the last turn of the shadow's residue leg
    residue_behind: bool = False  # that turn cut its page or left a key
    residue_after: str = ""  # the last key that turn read, where the next one starts
    # the residue leg's walks through the shadow and the audit ids they found
    audit_mark: decision_residue.AuditMark = field(default_factory=decision_residue.AuditMark)


@dataclass(slots=True)
class SweepResult:
    """One namespace's cascade sweep. `left` counts the keys whose work is unfinished:
    deferred or unconfirmed purges, failed or contended acts, unknown authors."""

    cut: bool = False  # the candidate read found more than ROWS_PER_NAMESPACE keys
    left: int = 0
    oldest_left_at: float | None = None
    lag_s: float = 0.0
    purge_waiting_since: float | None = None

    def leave(self, rows: Sequence[Candidate]) -> None:
        """Count left keys and the oldest gone document behind them (when it was deleted;
        now with no row)."""
        now = time.time()
        for row in rows:
            self.left += 1
            if (gone := _gone_since(row, now)) is not None:
                self.oldest_left_at = min(self.oldest_left_at or now, gone)

    def wait_purge(self, rows: Sequence[Candidate], heads: Mapping[str, MemoryRow]) -> None:
        """`leave(rows)`, and lower `purge_waiting_since` to their heads' tombstones (now
        for one tombstoned this pass)."""
        self.leave(rows)
        now = time.time()
        for row in rows:
            head = heads.get(row.memory_key)
            at = head.tombstoned_at if head is not None else None
            self._purge_since(as_aware_utc(at).timestamp() if at is not None else now)

    def wait_version_purge(self, row: Candidate) -> None:
        """`leave([row])` for a served decision whose versions' purge waits for the
        mutation tables, or for the purge under the key's other name, which leaves rows
        there (`decision_cascade_acts._take_beside`), or whose keep of its row stored apart
        waits for the mutation tables or for that row's history
        (`decision_cascade_acts._settle_apart`), and lower `purge_waiting_since` to when the
        oldest gone document behind it left (now with none): its head is not tombstoned, so
        the removal of that document starts the wait."""
        self.leave([row])
        now = time.time()
        gone = _gone_since(row, now)
        self._purge_since(now if gone is None else gone)

    def _purge_since(self, since: float) -> None:
        self.purge_waiting_since = min(self.purge_waiting_since or since, since)


def _gone_epoch(edge: Any, now: float) -> float:
    """When a candidate edge's document left: its tombstone, now with no row."""
    return as_aware_utc(edge.superseded_at).timestamp() if edge.superseded_at is not None else now


def _gone_since(row: Candidate, now: float) -> float | None:
    """When the oldest gone document behind `row` left (`_gone_epoch`); None with none."""
    return min((_gone_epoch(e, now) for e in row.edges if not e.live), default=None)


_SEEN: OrderedDict[tuple[str, str], _Seen] = OrderedDict()  # LRU, at most SEEN_MAX
_DISCOVERED: set[tuple[str, str]] = set()  # the last good discovery
_discovered_here = False
_first_pass_at: float | None = None  # when this process's first pass started
# The pass an edge was written by, and the keys whose unparsable citation it logged.
_PASS_ID: ContextVar[str] = ContextVar("decision_cascade_pass_id", default="")
_UNPARSABLE: ContextVar[set[tuple[str, str]] | None] = ContextVar(
    "decision_cascade_unparsable", default=None
)


class Backfill(NamedTuple):
    read: int  # the keys the run read
    written: int  # the edges it wrote or rewrote
    after: str  # the last key it read


async def run(worker: str = WORKER) -> dict[str, Any]:
    """One pass; its outcome counts the edges backfilled, the decisions retired, deleted
    and kept (`retired` also counts a row under a decision's other name that no verdict
    judges and that a version plan's pass tombstones, so one decision can count under it
    and under `versions`), the decision makers emptied, and the namespaces reached. A
    candidate page cut at its bound or a stop at the deadline share marks the pass
    behind; purges waiting on a mutation do not. The pass has no caller: each write
    judges its peers as no principal (`label_scope.peers_judged_as`), and reads the
    decision's own row, held to its hash, as it would outside."""
    from server.workers.registry import pass_deadline_seconds

    global _first_pass_at
    if _first_pass_at is None:
        _first_pass_at = time.time()
    with (
        record_pass(worker) as rec,
        label_scope.peers_judged_as(namespace_labels.unattended_loader()),
    ):
        started = time.monotonic()
        deadline = pass_deadline_seconds(worker)
        refused = await org_registry.work_refused()
        if refused is None:  # a shut cell gate: nothing may be taken
            pass_context.mark_idle()
            rec.outcome = {"idle": "cell_gate"}
            return rec.outcome
        _PASS_ID.set(uuid.uuid4().hex)
        _UNPARSABLE.set(set())
        # {"discovered_at": epoch, "retry_at": epoch, "after": [org, namespace],
        # "review_after": org, "maker": {"org": org, "after": [namespace, record id]} or
        # {"done_at": epoch}, "owners_after": org}: under 1,024 characters, an org and a
        # namespace being at most 128 each.
        cursor = json_object(pass_context.resume_cursor())
        namespaces = await _namespaces(refused, cursor)
        counts: Counter[str] = Counter()
        await _review_leg(refused, namespaces, cursor, counts, started + REVIEW_SHARE * deadline)
        order = sorted(namespaces)
        after = _after(cursor)
        start = bisect.bisect_right(order, after) if after else 0
        ring = order[start:] + order[:start]
        marks: dict[str, dict[str, datetime]] = {}
        prints: dict[str, Mapping[str, tuple[int, int]] | None] = {}
        lags: list[float] = []
        reached: set[tuple[str, str]] = set()
        finished = True
        for org, ns in ring:
            pass_context.check_stop()
            if time.monotonic() - started > STOP_SHARE * deadline:
                pass_context.mark_behind()
                finished = False
                break
            if org not in marks:
                marks[org] = await _write_marks(org, [n for o, n in ring if o == org])
                prints[org] = await _fingerprints(org, namespaces)
            await sweep_namespace(
                org,
                ns,
                namespaces[(org, ns)],
                counts,
                refused,
                mark=marks[org].get(ns),
                docs=_docs(prints[org], namespaces[(org, ns)]),
                lags=lags,
            )
            reached.add((org, ns))
            cursor["after"] = [org, ns]
            pass_context.set_cursor(json.dumps(cursor))
        if finished:
            cursor.pop("after", None)
        # The ring's retirements and purges come first: the backfill takes what it leaves.
        maker_stop = min(started + STOP_SHARE * deadline, time.monotonic() + MAKER_SHARE * deadline)
        await decision_backfill.maker_leg(refused, cursor, counts, maker_stop)
        if counts["page_cut"]:
            pass_context.mark_behind()
        _record_lags(lags, ring, reached)
        pass_context.set_cursor(json.dumps(cursor))
        pass_context.public_counts(**{k: n for k, n in counts.items() if k in PUBLIC})
        await _owners_gauge(refused, cursor, started + OWNERS_STOP_SHARE * deadline)
        rec.outcome = dict(counts)
        return rec.outcome


async def _review_leg(
    refused: Collection[str],
    namespaces: Collection[tuple[str, str]],
    cursor: dict[str, Any],
    counts: Counter[str],
    stop_at: float,
) -> None:
    """The review leg of every org holding mined decisions or review records, round-robin
    across passes from the cursor's `review_after`, until `stop_at` (monotonic). It runs
    whatever decision_cascade_enabled says: a decision's attestation follows its records.
    When the orgs with records cannot be read, the ring's orgs are visited alone."""
    try:
        reviewed = await decision_reviews.reviewed_orgs(refused=refused)
    except Exception as e:  # noqa: BLE001 — the review leg must not stop the lineage ring
        pass_context.note_failure(e, "review_leg")
        reviewed = []
    review_orgs = sorted({o for o, _ in namespaces} | set(reviewed))
    last = str(cursor.get("review_after") or "")
    first = bisect.bisect_right(review_orgs, last) if last else 0
    for org in review_orgs[first:] + review_orgs[:first]:
        pass_context.check_stop()
        if time.monotonic() > stop_at:
            return
        try:
            leg = await decision_review.review_records_leg(org, refused, stop_at=stop_at)
        except Exception as e:  # noqa: BLE001 — one org's review leg must not stop the pass
            pass_context.note_failure(e, "review_leg")
            continue
        counts.update(
            {
                name: n
                for name, n in (
                    ("review_records_backfilled", leg.backfilled),
                    ("review_records_reconciled", leg.reconciled),
                )
                if n
            }
        )
        cursor["review_after"] = org
        pass_context.set_cursor(json.dumps(cursor))
    cursor.pop("review_after", None)


async def _fingerprints(
    org: str, namespaces: Mapping[tuple[str, str], tuple[str, ...]]
) -> Mapping[str, tuple[int, int]] | None:
    """The org's cited document namespaces' fingerprints, one read per org and pass; None
    when the cascade is off or the read failed (every namespace is then swept)."""
    if not settings.decision_cascade_enabled:
        return None
    cited = {d for (o, _ns), dnss in namespaces.items() if o == org for d in dnss}
    try:
        return await store.document_fingerprints(org, sorted(cited))
    except Exception as e:  # noqa: BLE001 — an unread fingerprint sweeps the org's namespaces
        pass_context.note_failure(e, "fingerprints")
        return None


def _docs(prints: Mapping[str, tuple[int, int]] | None, doc_nss: Sequence[str]) -> Docs | None:
    """A namespace's document fingerprint over the namespaces its edges cite."""
    if prints is None:
        return None
    return tuple(sorted((d, *prints.get(d, (0, 0))) for d in doc_nss))


def _record_lags(
    lags: Sequence[float], ring: Sequence[tuple[str, str]], reached: Collection[tuple[str, str]]
) -> None:
    """Publish the cascade lag (the swept namespaces' fresh lag, the namespaces left with
    work, the namespaces this pass did not reach) and the decision purge lag, over this
    pass's namespaces only: one that left them (erased, its org refused) is no lag."""
    now = time.time()
    terms = list(lags)
    waiting = []
    for key in ring:
        seen = _SEEN.get(key)
        if key not in reached:
            since = seen.checked_at if seen is not None and seen.checked_at else _first_pass_at
            terms.append(now - (since or now))
        if seen is None:
            continue
        if seen.left_since is not None:
            terms.append(now - seen.left_since)
        if seen.purge_waiting_since is not None:
            waiting.append(now - seen.purge_waiting_since)
    metrics_gauges.set_lineage_lag(metrics_gauges.CASCADE_LAG, max(terms, default=0.0))
    metrics_gauges.set_lineage_lag(metrics_gauges.DECISION_PURGE_LAG, max(waiting, default=0.0))


async def _owners_gauge(refused: Collection[str], cursor: dict[str, Any], stop_at: float) -> None:
    """Publish `loom.decision.owners_inactive`: the open decisions whose owner left past the
    alert days, over every org of the namespace directory the pass may take
    (`decision_owners.gauge_orgs`), one org at a time, round-robin across passes from the
    cursor's `owners_after`, until `stop_at` (monotonic), and log the org and namespace each
    waits in, the OWNERS_LOGGED with the most first. A pass out of time counts the orgs it
    left in `owners_unread_orgs`, marks no pass behind (a gauge earns no shorter
    interval), and publishes the sum of the orgs it read when above 0, a floor, as the
    alert asks only whether any wait; a 0 would claim the orgs left hold none, so it
    publishes nothing. A read that fails is noted and publishes nothing. The gauge goes
    quiet an hour after the last count published. An org whose directory holds more people
    who left than one read takes adds its floor, counted in `owners_capped_orgs`: a lasting
    state no operator clears is no failed leg."""
    now = utc_now()
    found: dict[tuple[str, str], int] = {}
    capped = 0
    try:
        orgs = await decision_owners.gauge_orgs(refused)
        last = str(cursor.get("owners_after") or "")
        first = bisect.bisect_right(orgs, last) if last else 0
        ring = [*orgs[first:], *orgs[:first]]
        unread = len(ring)
        for org in ring:
            pass_context.check_stop()
            if time.monotonic() > stop_at:
                break
            counts, is_floor = await decision_owners.aged_open(org, now)
            capped += is_floor
            found.update(((org, namespace), n) for namespace, n in counts.items())
            unread -= 1
            cursor["owners_after"] = org
            pass_context.set_cursor(json.dumps(cursor))
    except Exception as e:  # noqa: BLE001 — the owners gauge must not fail the cascade's pass
        pass_context.note_failure(e, "owners_inactive")
        return
    if not unread:
        cursor.pop("owners_after", None)
        pass_context.set_cursor(json.dumps(cursor))
    total = sum(found.values())
    if total or not unread:
        metrics_gauges.set_decision_owners_inactive(total)
    pass_context.public_counts(owners_capped_orgs=capped, owners_unread_orgs=unread)
    if found:
        places = sorted(found.items(), key=lambda place: (-place[1], place[0]))
        more = len(places) - OWNERS_LOGGED
        log.info(
            "%s: open decisions whose owner left past the alert days, by org/namespace: %s%s",
            WORKER,
            ", ".join(f"{org}/{ns} {n}" for (org, ns), n in places[:OWNERS_LOGGED]),
            f" and {more} more" if more > 0 else "",
        )


async def _namespaces(
    refused: Collection[str], cursor: dict[str, Any]
) -> dict[tuple[str, str], tuple[str, ...]]:
    """The (org, namespace) pairs holding edges, each with the namespaces of the documents
    its edges cite, and those the last good discovery found holding extractor rows (none
    cited yet). Discovery runs at a process's first pass and every DISCOVERY_EVERY; a
    failed one keeps the pairs found before and is retried after DISCOVERY_RETRY. Updates
    `cursor`'s `discovered_at` and `retry_at`."""
    global _discovered_here
    found = {(org, ns): docs for org, ns, docs in await store.edge_namespaces(refused=refused)}
    now = time.time()
    due = not _discovered_here or _epoch(cursor.get("discovered_at")) + _s(DISCOVERY_EVERY) <= now
    if due and _epoch(cursor.get("retry_at")) <= now:
        try:
            discovered = await store.extractor_namespaces(refused=refused)
        except Exception as e:  # noqa: BLE001 — a failed discovery keeps the namespaces found before
            pass_context.note_failure(e, "discovery")
            cursor["retry_at"] = int(now + _s(DISCOVERY_RETRY))
        else:
            _DISCOVERED.clear()
            _DISCOVERED.update(discovered)
            _discovered_here = True
            cursor["discovered_at"] = int(now)
            cursor.pop("retry_at", None)
    return dict.fromkeys(_DISCOVERED, ()) | found


def _s(span: timedelta) -> float:
    return span.total_seconds()


def _epoch(raw: Any) -> float:
    """A stored epoch second; 0 for anything else (a cursor an operator edited)."""
    return float(raw) if type(raw) in (int, float) else 0.0


def _after(cursor: Mapping[str, Any]) -> tuple[str, str] | None:
    raw = cursor.get("after")
    if isinstance(raw, list) and len(raw) == 2 and all(isinstance(p, str) for p in raw):
        return (raw[0], raw[1])
    return None


async def _write_marks(org: str, namespaces: list[str]) -> dict[str, datetime]:
    """namespace → its last write (`namespace_write_marks.last_writes`, this process's
    unflushed marks folded in), raised to the org-wide mark, which every writing process
    moves when it starts."""
    return await namespace_write_marks.raised_marks(org, namespaces)


def _backfill_due(seen: _Seen | None, mark: datetime | None) -> bool:
    """Never backfilled here, its write mark moved, its last run stopped at the row
    bound, or the forced interval went by."""
    return (
        seen is None
        or seen.backfill_behind
        or mark != seen.mark
        or time.time() - seen.backfilled_at >= _s(FORCED_SWEEP_EVERY)
    )


def _cascade_due(seen: _Seen | None, mark: datetime | None, docs: Docs | None) -> bool:
    """Never swept here, its last sweep left work, the documents its edges cite or its
    write mark moved, the fingerprint was not read, or the forced interval went by."""
    return (
        seen is None
        or seen.behind
        or docs is None
        or docs != seen.docs
        or mark != seen.cascade_mark
        or time.time() - seen.swept_at >= _s(FORCED_SWEEP_EVERY)
    )


def _residue_due(namespace: str, seen: _Seen | None) -> bool:
    """A namespace's derived shadow never read here, its last read cut its page or left a
    key, or the forced interval went by; never for a shadow's own name, whose residue its
    target's turn reads."""
    if is_shadow(namespace):
        return False
    return (
        seen is None
        or seen.residue_behind
        or time.time() - seen.residue_at >= _s(FORCED_SWEEP_EVERY)
    )


def _remember(key: tuple[str, str], entry: _Seen) -> None:
    _SEEN[key] = entry
    _SEEN.move_to_end(key)
    while len(_SEEN) > SEEN_MAX:
        _SEEN.popitem(last=False)


async def sweep_namespace(
    org: str,
    namespace: str,
    doc_namespaces: Sequence[str],
    counts: Counter[str],
    refused: Collection[str] | None,
    *,
    mark: datetime | None = None,
    docs: Docs | None = None,
    lags: list[float] | None = None,
) -> None:
    """One namespace's turn: the backfill, the cascade and the residue leg, each when it
    is due, under the namespace's lease. A namespace another holder keeps is left to it;
    a failure is noted and retried at the next pass."""
    if not org_registry.takes_work(org, refused):
        return
    seen = _SEEN.get((org, namespace))
    backfill = _backfill_due(seen, mark)
    cascade = settings.decision_cascade_enabled and _cascade_due(seen, mark, docs)
    residue = settings.decision_cascade_enabled and _residue_due(namespace, seen)
    if not backfill and not cascade and not residue:
        if seen is not None:
            seen.checked_at = time.time()  # visited, nothing moved: the lag gauge's bound
        return  # no lease, no statement
    set_worker_identity(WORKER, org=org, namespace=namespace)
    try:
        async with leases.cluster_lease(f"{WORKER}:{org}:{namespace}", ttl_s=NAMESPACE_LEASE_TTL_S):
            entry = seen or _Seen()
            if backfill:
                start = entry.backfill_after if entry.backfill_behind else ""
                done = await backfill_namespace(org, namespace, after=start)
                counts["backfilled"] += done.written
                entry.mark, entry.backfilled_at = mark, time.time()
                entry.backfill_behind = done.read >= ROWS_PER_NAMESPACE
                entry.backfill_after = done.after if entry.backfill_behind else ""
            if cascade:
                res = await cascade_namespace(org, namespace, doc_namespaces, counts)
                _swept(entry, res, mark, docs, counts)
                if lags is not None:
                    lags.append(res.lag_s)
            if residue:
                await _residue_leg(org, namespace, entry, counts)
            _remember((org, namespace), entry)
            counts["namespaces"] += 1
    except leases.LeaseBusy:
        return
    except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
        log.warning("%s: %s/%s failed: %s", WORKER, org, namespace, e)
        pass_context.note_failure(e, "namespace")  # not remembered: retried next pass


async def _residue_leg(org: str, namespace: str, entry: _Seen, counts: Counter[str]) -> None:
    """One page of the residue a purge of the namespace's name alone left in its derived
    shadow (`decision_residue.sweep`), from where the last turn stopped while it was
    behind; a page cut or a key left is owed at the next pass, and a page cut marks the
    pass behind, as the cascade's does (`counts["page_cut"]`), so the walk goes on at the
    worker's behind interval. The keys a turn held for the next walk are counted
    (`counts["residue_waiting"]`) and owe no turn: the next walk reads them again."""
    after = entry.residue_after if entry.residue_behind else ""
    try:
        swept = await decision_residue.sweep(
            org,
            namespace,
            after=after,
            audit_mark=entry.audit_mark,
            pass_id=_PASS_ID.get() or uuid.uuid4().hex,
            counts=counts,
        )
    except Exception as e:  # noqa: BLE001 — the shadow's residue waits for the next pass; the cascade's sweep stands
        log.warning("%s: residue of %s/%s failed: %s", WORKER, org, namespace, e)
        pass_context.note_failure(e, "residue")
        entry.residue_behind, entry.residue_after = True, after
        return
    entry.residue_at = time.time()
    entry.residue_behind, entry.residue_after = swept.behind, swept.after
    if swept.waiting:
        counts["residue_waiting"] += swept.waiting  # not public
    if swept.cut:
        counts["page_cut"] += 1  # not public


def _swept(
    entry: _Seen, res: SweepResult, mark: datetime | None, docs: Docs | None, counts: Counter[str]
) -> None:
    """Remember a sweep: a page cut or a key left keeps the namespace behind (swept next
    pass whatever its fingerprint), and a page cut marks the pass behind."""
    entry.docs, entry.cascade_mark = docs, mark
    entry.swept_at = entry.checked_at = time.time()
    entry.behind = res.cut or res.left > 0
    entry.left_since = (entry.left_since or res.oldest_left_at) if res.left else None
    entry.purge_waiting_since = res.purge_waiting_since
    if res.cut:
        counts["page_cut"] += 1  # not public


async def cascade_namespace(
    org: str, namespace: str, doc_namespaces: Sequence[str], counts: Counter[str]
) -> SweepResult:
    """Decide and act on the namespace's candidate keys, at most ROWS_PER_NAMESPACE, in
    batches of CASCADE_BATCH; one audit insert per batch. In a mirror, a per-item decision
    the act leaves whose governing item left every read is handed to the item that governs
    it now (`decision_governing.reassign`), whose handoffs take one more audit insert."""
    rows = await store.candidates(
        org,
        namespace,
        doc_namespaces,
        ROWS_PER_NAMESPACE + 1,
        rotation=int(time.time()) // ROTATE_EVERY_S,
    )
    res = SweepResult(cut=len(rows) > ROWS_PER_NAMESPACE)
    pass_id = _PASS_ID.get() or uuid.uuid4().hex  # the pass's own id (`run` sets it)
    for part in itertools.batched(rows[:ROWS_PER_NAMESPACE], CASCADE_BATCH):
        pass_context.check_stop()
        batch = await _read_batch(org, namespace, part, pass_id, counts)
        res.lag_s = max(res.lag_s, _fresh_lag(part, batch.records))
        await _decide_batch(batch.batch, part, batch.authors, batch.others, res)
        await audit.emit_many(
            "decision.cascade",
            org=org,
            namespace=namespace,
            actor=CASCADE_ACTOR,
            subjects=batch.batch.subjects,
        )
        if is_mirror_name(namespace):
            # After the batch's audit: a failed handoff leaves no landed act unaudited.
            b = batch.batch
            await decision_governing.reassign(
                org,
                namespace,
                [r.memory_key for r in part],
                b.edges,
                b.heads,
                batch.facts,
                pass_id=pass_id,
            )
    return res


class _Read(NamedTuple):
    batch: Batch
    records: Mapping[tuple[str, str], Sequence[Removal]]
    authors: Mapping[str, str]
    others: set[str]
    facts: Mapping[tuple[str, str], HeadFacts]


async def _read_batch(
    org: str, namespace: str, rows: Sequence[Candidate], pass_id: str, counts: Counter[str]
) -> _Read:
    """Everything a batch decides on: the keys' edges as stored, their heads where the
    decisions are stored and the rows beside them under the keys' other name, served or
    the cascade's tombstone under a privacy cause, and the keys whose other name holds a
    row the cascade does not judge (`_where_stored`), the documents they
    cite where the last write is (any owner, `facts`), the removal records of the gone
    ones, each gone edge's cause, the authors of the served heads and of the served rows
    beside them (`decision_lineage.content_authors_of`), and for each revive candidate
    whether another writer holds the key."""
    keys = [(namespace, EXTRACTOR_AGENT, "-", "-", r.memory_key) for r in rows]
    with own_write_reads():
        stored = await store.edges_of_decisions(org, keys)
    edges = {
        k[4]: sorted((e for e in stored.get(k, ()) if e.state != "deleted"), key=_address)
        for k in keys
    }
    idents = [(org, *k) for k in keys]
    found = await memory_rows_by_identity_keys(idents, sequential=True, include_tombstoned=True)
    where = await _where_stored(idents, found)
    heads = {k[5]: row for k, row in where.heads.items()}
    beside = {k[5]: row for k, row in where.beside.items()}
    every = [e for es in edges.values() for e in es]
    facts = await _facts(org, every)
    # Every address with no live head, a PR's too: a privacy record there tells a purged
    # document from a PR's description.
    removed = await decision_causes.removal_records(
        org,
        [
            e.address
            for e in every
            if not is_copy_address(e.source_uri) and decision_causes.is_gone(facts, e.address)
        ],
    )

    def live(ref: tuple[str, str]) -> bool:
        return _doc_live(facts, removed, ref)

    causes = await decision_causes.causes(
        org, [e for e in every if not live(e.address)], facts, removed
    )
    batch = Batch(org, namespace, pass_id, heads, edges, live, causes, counts, beside=beside)
    batch.unjudged_there = {k[5]: row for k, row in where.unjudged.items()}
    served = [h for h in heads.values() if decision_lineage.served(h)]
    authors = await decision_lineage.content_authors_of(org, namespace, served)
    batch.beside_authors = await decision_lineage.content_authors_of(
        org, namespace, [b for b in beside.values() if decision_lineage.served(b)]
    )
    others = {
        key
        for key in _revive_candidates(batch)
        if await decision_lineage.other_writer(org, namespace, key)
    }
    return _Read(batch, removed, authors, others, facts)


class _Stored(NamedTuple):
    heads: dict[IdentityKey, MemoryRow]
    beside: dict[IdentityKey, MemoryRow]
    # The row under the other name that is neither the head nor beside it, by the key's
    # identity.
    unjudged: dict[IdentityKey, MemoryRow]


async def _where_stored(
    idents: Sequence[IdentityKey], found: Mapping[IdentityKey, MemoryRow]
) -> _Stored:
    """Each key's head where its decision is stored, and the row beside it under the
    key's other name, by the key's identity. Every key is read under its other name
    (`decision_purge.rows_under_other_name`), in one statement, fewer than the reads that
    tell whether the org may hold a labelled row
    (`namespace_labels.may_hold_labelled_rows_now`) would take. The head is the key's
    newest row under the namespace's name (`found`), or for a key with none there, or
    whose newest row there is the tombstone a move left (`labels.left_by_a_move`), its
    row under the other name, unless that is a move's tombstone too, which stands for no
    row there. Where the head stays under the namespace's name and the other name holds a
    served row too (a supersede that failed), or the cascade's tombstone under a privacy
    cause, whose purge is owed, that row is beside it. So a verdict judges the row its
    readers are served, a person or a process behind the row beside keeps that row from
    the purge, which otherwise takes a key's rows under both names
    (`decision_purge.purge_decisions`), and a version plan that takes the version that
    row states takes it too (`decision_cascade_acts._take_beside`). A row there that is
    neither (a move back's tombstone, another hand's, a row in a status the cascade does
    not judge) is one no verdict judged, `unjudged`: a version plan redacts there only
    the versions that state a text it purges or strips."""
    elsewhere = await decision_purge.rows_under_other_name(idents)
    heads, beside, unjudged = dict(found), {}, {}
    for ident, there in elsewhere.items():
        here = found.get(ident)
        if left_by_a_move(there):
            unjudged[ident] = there
        elif here is None or left_by_a_move(here):
            heads[ident] = there
        elif decision_lineage.served(there) or (
            there.tombstoned_at is not None and is_cascade_privacy(there.source_trace or "")
        ):
            beside[ident] = there
        else:
            unjudged[ident] = there
    return _Stored(heads, beside, unjudged)


def _address(e: LineageEdge) -> tuple[str, str]:
    return e.address


def _doc_live(
    facts: Mapping[tuple[str, str], HeadFacts],
    records: Mapping[tuple[str, str], Sequence[Removal]],
    ref: tuple[str, str],
) -> bool:
    """Whether a cited document is live where its last write is (`facts`, `_facts`). A
    copy's address is, and so is a PR's description (`decision_causes.is_pr_description`)."""
    return (
        is_copy_address(ref[1])
        or not decision_causes.is_gone(facts, ref)
        or decision_causes.is_pr_description(facts, records, ref)
    )


async def _facts(org: str, edges: Sequence[LineageEdge]) -> dict[tuple[str, str], HeadFacts]:
    """The head of each cited document where its last write is, one read per namespace."""
    by_ns: dict[str, set[str]] = {}
    for e in edges:
        by_ns.setdefault(e.doc_namespace, set()).add(e.source_uri)
    facts: dict[tuple[str, str], HeadFacts] = {}
    for dns, uris in sorted(by_ns.items()):
        got = await document_state.head_facts(org, dns, uris)
        facts.update(((dns, uri), f) for uri, f in got.items())
    return facts


def _revive_candidates(batch: Batch) -> list[str]:
    """The keys R3 may revive: a head the cascade tombstoned, every own document live, and
    an own retired edge younger than the restore window."""
    now = utc_now()
    out = []
    for key, head in batch.heads.items():
        if head.tombstoned_at is None or not is_cascade(head.source_trace):
            continue
        own = own_edges(head.memory_id, batch.edges.get(key, []))
        if (
            own
            and all(batch.live(e.address) for e in own)
            and any(
                e.state == "retired"
                and e.changed_at is not None
                and now - as_aware_utc(e.changed_at) < MEMORY_RESTORE_WINDOW
                for e in own
            )
        ):
            out.append(key)
    return sorted(out)


def _fresh_lag(
    rows: Sequence[Candidate], records: Mapping[tuple[str, str], Sequence[Removal]]
) -> float:
    """Seconds since the oldest gone document behind a fresh row: its tombstone, or with
    no row the newest removal record's time; 0 with none."""
    now = time.time()
    oldest: float | None = None
    for row in rows:
        if not row.fresh:
            continue
        for e in row.edges:
            if e.earlier or e.state != "live" or e.live:
                continue
            if e.superseded_at is not None:
                at: float | None = as_aware_utc(e.superseded_at).timestamp()
            else:
                stamps = [r.changed_at for r in records.get(e.address, ()) if r.changed_at]
                at = as_aware_utc(max(stamps)).timestamp() if stamps else None
            if at is not None:
                oldest = at if oldest is None else min(oldest, at)
    return max(0.0, now - oldest) if oldest is not None else 0.0


async def _decide_batch(
    batch: Batch,
    rows: Sequence[Candidate],
    authors: Mapping[str, str],
    others: set[str],
    res: SweepResult,
) -> None:
    """Decide each key and act; the deletes run their phase 1 together, then their purge
    unless the mutation tables are behind. Once every live server keeps one record per
    mined decision, a served decision some of whose documents a removal took is judged
    version by version first (`act_versions`): its row moves off what goes at once, as a
    delete's phase 1 takes the row out of every read, and its purge waits too while the
    mutation tables are behind. The whole decision's verdict runs only when no version
    stays. A decision stored apart, under the key's other name, is judged whole
    (`judged_whole`), and no plan moves its row. The keys whose act changed what their
    lineage keeps send their lineage link sets together once every act is done
    (`_relink`)."""
    now = utc_now()
    deletes = []
    relink: list[str] = []
    versions_ready: bool | None = None
    behind = False
    for row in rows:
        if not batch.edges.get(row.memory_key):
            continue  # every edge deleted since the candidate read
        verdict, frozen = verdict_of(batch, row.memory_key, authors, others, now)
        # An orphaned purge takes the whole key, under a privacy cause too: no version is
        # kept for anyone.
        whole = orphan_marked(batch.edges[row.memory_key])
        if verdict is not None and not whole:
            verdict = judged_whole(batch, row.memory_key, verdict, frozen)
        if verdict is not None and not whole and by_version(batch, row.memory_key):
            if versions_ready is None:
                versions_ready = await decision_gates.versions_ready()
            # Read again for each key until they are behind: a plan's purge adds mutations.
            if versions_ready and not behind:
                behind = await decision_purge.mutations_behind()
            if versions_ready:
                # The plan keeps what a person stands behind unless a provider's terms
                # took its source, so no protection rule judges its writes, as none
                # judges the delete's.
                with protection.exempt("source_purge"):
                    verdict = await act_versions(
                        batch,
                        row.memory_key,
                        verdict,
                        frozen,
                        now,
                        behind=behind,
                        removed=_privately_removed(batch, row.memory_key, verdict),
                    )
        if verdict is None:
            _left(batch, row, res)  # an author not read, or a version act left for the next pass
        elif verdict.action == "delete":
            deletes.append((row, verdict))
        elif verdict.action not in RELINKED:
            if not await act(batch, row.memory_key, verdict):
                res.leave([row])
        elif (removed := _privately_removed(batch, row.memory_key, verdict)) is not None:
            if not await _act_privately(batch, row.memory_key, verdict, removed):
                _left(batch, row, res)
        elif await act(batch, row.memory_key, verdict):
            relink.append(row.memory_key)
        else:
            _left(batch, row, res)
    await _relink(batch, relink)
    if not deletes:
        return
    # What is mined goes with a source its owner took away, whoever stands behind it.
    with protection.exempt("source_purge"):
        await _delete_batch(batch, deletes, now, res)


def _left(batch: Batch, row: Candidate, res: SweepResult) -> None:
    """Leave the key for the next pass, as one whose purge waits for the mutation tables
    or for its rows under the other name (`SweepResult.wait_version_purge`) where its act
    named it in `batch.purge_waits`: a version plan's, or the keep of a decision stored
    apart (`decision_cascade_acts._settle_apart`)."""
    if row.memory_key in batch.purge_waits:
        res.wait_version_purge(row)
    else:
        res.leave([row])


def _privately_removed(batch: Batch, memory_key: str, verdict: Verdict) -> set[str] | None:
    """The item addresses of the key's sources a privacy removal reached, by the edge's
    own cause or its document's; None when no privacy cause reached the key, by its
    verdict or a source."""
    edges = [
        e
        for e in batch.edges[memory_key]
        if e.cause in PRIVACY_CAUSES or batch.cause_of(memory_key, e) in PRIVACY_CAUSES
    ]
    if not edges and verdict.cause not in PRIVACY_CAUSES:
        return None
    return {a for e in edges if (a := source_address(e)) is not None}


async def _act_privately(
    batch: Batch, memory_key: str, verdict: Verdict, removed: set[str]
) -> bool:
    """Act on a key a privacy removal reached, the erase first: under the decision's review
    lease, held through the act, its set is sent without the `removed` sources and with
    `erase`, then the act runs, then the set as the act left it. A set not sent (the lease
    busy, a write error) leaves the key for the next pass, acted on by none, so the key
    settles only once no link row names a removed item; once the erase landed, a set
    after the act that is not sent waits for the key's next lineage event. Before the
    gates open no link row is written, and the act runs alone. The sets are the
    cascade's (`CASCADE_ACTOR`); the act writes as it does alone, and a step of it that
    takes the decision's review lease runs under the one held (`batch.leased`)."""
    if not await decision_lineage_links.ready():
        return await act(batch, memory_key, verdict)
    try:
        async with decision_lineage_links.holding(batch.org, batch.namespace, memory_key) as held:
            with pipeline_actor(CASCADE_ACTOR):
                await held.send(without=removed, erase=True)
            batch.leased.add(memory_key)
            try:
                acted = await act(batch, memory_key, verdict)
            finally:
                batch.leased.discard(memory_key)
            if not acted:
                return False
            try:
                with pipeline_actor(CASCADE_ACTOR):
                    await held.send()
            except Exception as e:  # noqa: BLE001 — the erase landed; the rest waits for its next event
                log.warning("decision_cascade: lineage links of %s not sent: %s", memory_key, e)
    except Exception as e:  # noqa: BLE001 — one key's links must not stop the batch
        log.warning(
            "decision_cascade: %s left for the next pass, its lineage links not erased: %s",
            memory_key,
            e,
        )
        return False
    return True


async def _relink(batch: Batch, memory_keys: Sequence[str]) -> None:
    """The lineage link sets of the keys whose act changed what their lineage keeps,
    `decision_lineage_links.SENDS_AT_ONCE` at a time. A set not sent (a busy lease, a
    failure) waits for its key's next lineage event."""
    if not memory_keys:
        return
    with pipeline_actor(CASCADE_ACTOR):
        sent = await bounded_gather(
            decision_lineage_links.SENDS_AT_ONCE,
            (decision_lineage_links.assert_set(batch.org, batch.namespace, k) for k in memory_keys),
            return_exceptions=True,
        )
    for memory_key, got in zip(memory_keys, sent, strict=True):
        if isinstance(got, BaseException):
            log.warning("decision_cascade: lineage links of %s not sent: %s", memory_key, got)


async def _delete_batch(
    batch: Batch, deletes: Sequence[tuple[Candidate, Verdict]], now: datetime, res: SweepResult
) -> None:
    """The deletes of `_decide_batch`: out of every read at once, the versions their
    remaining sources could have stated again noted purged, then purged."""
    done = await retire_for_privacy(batch, [(r.memory_key, v) for r, v in deletes])
    res.leave([r for r, _v in deletes if r.memory_key not in done])
    ready = [(r, v) for r, v in deletes if r.memory_key in done]
    if not ready:
        return
    await note_gone_whole(batch, [(r.memory_key, v) for r, v in ready])
    if await decision_purge.mutations_behind():
        batch.counts["purge_deferred"] += len(ready)  # R2p next pass
        res.wait_purge([r for r, _v in ready], batch.heads)
        return
    pending = set(await act_deletes(batch, [(r.memory_key, v) for r, v in ready], now))
    batch.counts["purge_pending"] += len(pending)
    res.wait_purge([r for r, _v in ready if r.memory_key in pending], batch.heads)


async def backfill_namespace(org: str, namespace: str, *, after: str = "") -> Backfill:
    """Own edges for the namespace's standing extractor rows that have none, at most
    ROWS_PER_NAMESPACE rows after key `after`; running it twice writes the same edges.

    The edge of a row whose document is live is `live`. The edge of a served row whose
    document is gone is `kept` when the row is frozen (cause `unknown`, so the cascade
    infers it), else `live`; a row whose author is not read gets none this run. An edge
    an earlier incarnation left at the cited address is rewritten over the version read,
    unless it is refused or erasure-marked."""
    read = written = 0
    while read < ROWS_PER_NAMESPACE:
        pass_context.check_stop()
        keys = await store.unbacked_keys(org, namespace, BACKFILL_BATCH, after=after)
        if not keys:
            break
        after = keys[-1]
        read += len(keys)
        written += await _backfill_batch(org, namespace, keys)
        if len(keys) < BACKFILL_BATCH:
            break
    return Backfill(read, written, after)


async def backfill_cited(
    org: str, namespace: str, doc: decision_lineage.DocRef, *, dry_run: bool = False
) -> int:
    """Own edges at the document `doc` for the namespace's standing extractor rows whose
    citation names it and that have none there, at most ROWS_PER_NAMESPACE; the edges
    written, or with `dry_run` the edges it would write, writing none. A row whose
    citation resolves to a longer address (a heading holding a `#`) is that document's,
    left to the pass. The extractor runs it before it reads its rows on the document, so
    a row an older build mined there, or one whose edge write failed, is read as its own
    before a pass reaches the namespace."""
    keys = await store.unbacked_keys(org, namespace, ROWS_PER_NAMESPACE, doc=doc)
    written = 0
    for part in itertools.batched(keys, BACKFILL_BATCH):
        written += await _backfill_batch(org, namespace, part, dry_run=dry_run, doc=doc)
    return written


async def _backfill_batch(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    dry_run: bool = False,
    doc: decision_lineage.DocRef | None = None,
) -> int:
    """The edges written for `keys`' rows (those citing `doc` alone, when given), or with
    `dry_run` the edges it would write."""
    mkeys: list[MemoryKey] = [(namespace, EXTRACTOR_AGENT, "-", "-", k) for k in keys]
    found = await memory_rows_by_identity_keys([(org, *k) for k in mkeys], sequential=True)
    cited, heads = await decision_lineage.cited_heads(org, list(found.values()))
    rows = [r for r in found.values() if doc is None or cited.get(r.memory_key) == doc]
    # A new edge is written at the time its absence was read: an edge the extractor
    # writes for the row since (with its quotes) outranks it under FINAL. The read is
    # sequential, so one it wrote before, perhaps through another replica, is seen here
    # and never written over by an edge without its quotes.
    read_at = time.time_ns()
    with own_write_reads():
        stored = await store.edges_of_decisions(
            org, [decision_lineage.memory_key_of(r) for r in rows]
        )
    widened = await decision_gates.versions_ready()
    authors = await store.content_authors(
        org,
        namespace,
        [
            (r.memory_key, row_content_sha256(r))
            for r in rows
            if r.status in DECIDABLE_STATUSES and _gone(heads, cited.get(r.memory_key))
        ],
    )
    pass_id = _PASS_ID.get()
    edges: list[LineageEdge] = []
    rewrites: list[tuple[LineageEdge, int]] = []
    for row in rows:
        ref = cited.get(row.memory_key)
        if ref is None:
            _log_unparsable(org, row.memory_key)  # never an edge
            continue
        doc_ns, uri = ref
        head = heads.get(ref)
        state, kept_by = "live", ""
        # A standing row that is not served stays live; the cascade judges it.
        if _gone(heads, ref) and row.status in DECIDABLE_STATUSES:
            author = authors.get(row.memory_key)
            if author is None:
                continue  # unknown author: no edge this run
            kept_by = decision_lineage.frozen_by(row, None, content_author=author)
            state = "kept" if kept_by else "live"
        md: Mapping[str, Any] = head.metadata if head is not None else {}
        edge = LineageEdge(
            org=org,
            key=decision_lineage.memory_key_of(row),
            doc_namespace=doc_ns,
            source_uri=uri,
            memory_id=row.memory_id,
            section=cited_section(row.source_resource_id, doc_ns, uri),
            doc_revision=0,
            origin=origin_of(md, widened=widened),
            item_type=item_type_of(md),
            item_time=item_time_of(md),
            quotes=(),
            outcome_quote_sha256="",
            check_flags=(),
            state=state,
            cause="unknown" if state == "kept" else "",
            kept_by=kept_by,
            pass_id=pass_id,
            source_name=source_name_of(head.tags if head is not None else ()),
            judged_version=0,
            doc_user_id=head.user_id if head is not None else "",
        )
        at = decision_lineage.stored_at(stored.get(edge.key, ()), ref)
        if at is None:
            edges.append(edge)
        elif at.memory_id != row.memory_id and decision_lineage.replaceable(at):
            # An earlier incarnation's edge at the cited address: rewritten over the
            # version read, never written over, so a scrub stamped since stays.
            rewrites.append((edge, at.version))
        # A refused or erasure-marked edge stays, and the key is answered again next run;
        # the row's own edge here means another writer recorded it since the key read.
    if dry_run:
        return len(edges) + len(rewrites)
    await store.write_edges(edges, version=read_at)
    # One rewritten since the read is left to the next pass.
    missed = await store.rewrite_edges(rewrites, form="lineage" if widened else "plain")
    return len(edges) + len(rewrites) - len(missed)


def _gone(heads: Mapping[tuple[str, str], Any], ref: tuple[str, str] | None) -> bool:
    """The cited document has no head, or a deleted one."""
    if ref is None:
        return False
    head = heads.get(ref)
    return head is None or bool(head.deleted)


def _log_unparsable(org: str, key: str) -> None:
    """Warn once per pass for each key whose citation names no document; never its text."""
    logged = _UNPARSABLE.get()
    if logged is not None:
        if (org, key) in logged:
            return
        logged.add((org, key))
    log.warning("%s: decision %s cites no document it can parse", WORKER, key)
