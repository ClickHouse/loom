"""The re-derivation of a decision version a privacy removal stripped while another source
still supports it (docs/architecture/decision-lineage.md, "Re-derivation"): an erasure
step, never mining.

In the removal's pass the cascade asks which of a decision's versions may be stated again
(`rederivable`): those whose remaining sources include one whose people were told that a
model reads it, up to `memory_decision_rederive_max_per_removal` versions a removal. It
queues them (`queue`), strips each of its texts and of the people fields the removed
author's source gave it, purges the others and, once that purge landed, releases the
queued versions to the worker (`after_purge`). The worker then states each again from its
remaining sources' quotes (`run_one`): one model call, its quotes found in those words,
the texts written back in place under the same record id, and the row moved to it when it
is current. A failed try waits 60 s doubled each try, at most an hour; the namespace's
cost cap and an org hold wait with no try counted. The mining switch, budget, queue and
quiet period are not read. A version not stated again by its deadline, 24 hours after the
removal, is purged and the current version recomputed (`expire`), the decision whole when
no version is left or its row cannot move to the one left. Each version that ends, stated
again or purged, leaves an audit row with the removal's counts
(`decision_rederivations.receipt`), read from its rows, which a decision purge leaves
once ended, and counts one `loom.decision.rederive`.

A narrowing of a source queues the versions of its collection's kept decisions that the
collection's other sources support while a narrowing item gave their words
(`for_change`), each row with `on_fail` `move`: the version's copy, with those words, is
in the mirror already, so a version not stated again by its deadline, or past the cap, is
purged from the collection the same way and its row ends `moved`, never `purged`.

Every write over a pending row runs under the decision's review lease, after a read of the
row under it that finds it pending as it was read (`_unmoved`): a copy of the worker
holding an older read leaves the row to the copy that moved it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, NamedTuple

import httpx
from fastapi import HTTPException

from server.auth import namespace_labels
from server.core import label_scope, org_registry
from server.core import source_context as turns
from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import LoomServerError, OverloadedError, PreconditionFailedError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.domain.removals import TERMS_CAUSES, privacy_removal, removal_id_for
from server.knowledge.domain.slack import channel_of
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.llm import customer
from server.memory.app import (
    decision_current,
    decision_gates,
    decision_lineage,
    decision_purge,
    labels,
)
from server.memory.app import decision_lineage_write as placing
from server.memory.app import decisions as svc
from server.memory.app.decision_review import review_lease
from server.memory.app.records import RecordChange, restamp_records
from server.memory.domain import decision_extract as dx
from server.memory.domain import lock
from server.memory.domain.decision_rederive import (
    CAP,
    DEADLINE,
    DELETED,
    DONE,
    MOVED,
    NOTICE,
    ON_FAIL_MOVE,
    ON_FAIL_PURGE,
    OPERATION,
    PENDING,
    PROVIDER,
    PURGED,
    REFUSED,
    REMOVAL_CAP,
    RETRY_FIRST,
    SUPPORT,
    WORKER,
    WRITE,
    address_of,
    due_at,
    ended_state,
    retry_after,
    sources_text,
    was_queued,
    within_cap,
)
from server.memory.domain.decision_removal import DocRef, VersionPlan, expiry_plan
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_versions import supports
from server.memory.domain.labels import LabelSet
from server.memory.domain.lineage import (
    RESTORED,
    SUPPORTING_STATES,
    LineageEdge,
    MemoryKey,
    restore_edge,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import MemoryRow, decision_sources, get_by_key
from server.memory.store import decision_rederivations as store
from server.memory.store.decision_rederivations import Rederivation
from server.memory.store.pg_memory import AdmissionContendedError
from server.observability import cost_accumulator, metrics
from server.observability.genai import llm_stage
from server.settings import settings
from server.settings.budgets import llm_max_tokens
from server.workers import pass_context

log = logging.getLogger(__name__)

# Why a try failed beside the domain's reasons: the remaining sources' label cannot be
# kept on the decision, which is recorded only where every reader of its namespace reads.
LABEL: Final = "label"
# Why a row ended with nothing to state again: the decision or the version went meanwhile.
GONE: Final = "gone"
# A wait that counts no try and names no cause, so the row keeps the reason it holds: a
# busy lease, a label not yet storable, too little of the pass left for a call, or a row
# another copy of the worker moved since it was read.
WAIT: Final = "wait"
# not a setting: the rows one pass reads of each kind, the expired ones and the due ones
PASS_ROWS: Final = 200
# What a write raises when the record or the row moved since the read, or the store was
# too busy for it: a failed try, tried again after its backoff.
_MOVED: Final = (PreconditionFailedError, OverloadedError, AdmissionContendedError)


def call_seconds() -> float:
    """The longest one model call may take, past which it fails as the provider's: what
    the deployment gives every call (`llm_request_timeout_s`), so a slower model, a local
    or a reasoning one, states a version again as it mines one. A call starts only with
    this much of the pass left (`run_pass`, `_call`), and the worker's pass deadline holds
    one such call after the span in which tries start, so its end never cuts one short."""
    return float(settings.llm_request_timeout_s)


class _Stop(Exception):
    """A try that ends short of stating the version again: why (`reason`), and whether it
    counts as a failed try (`tried`); a wait counts none."""

    def __init__(self, reason: str, *, tried: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.tried = tried


@dataclass(frozen=True, slots=True)
class Queueing:
    """What a removal's pass does with one decision's versions its remaining sources may
    state again: the removal, by its id, and its deadline; the told remaining sources of
    each version queued, by record id; why each other one is purged (`NOTICE`,
    `REMOVAL_CAP`, the reason of the row an earlier pass of the removal purged it with, or
    `GONE` for one an earlier pass queued that this plan purges otherwise or that has no
    told remaining source left); the versions an earlier pass queued that their remaining
    sources stated again already (`restated`), which stay as they are; the decision's
    rows of the removal so far, by record id (`prior`), which a replay keeps; and what a
    version not stated again becomes (`on_fail`: `move` for a narrowing's)."""

    removal_id: str
    due_at: datetime
    sources: Mapping[str, tuple[DocRef, ...]]
    purged: Mapping[str, str]
    restated: frozenset[str] = frozenset()
    prior: Mapping[str, Rederivation] = field(default_factory=dict)
    on_fail: str = ON_FAIL_PURGE

    @property
    def scrub(self) -> frozenset[int]:
        """The memory versions an earlier pass of the removal read as holding words it
        took (`Rederivation.scrub`), before its strip hid them from any later read."""
        return frozenset(n for d in self.prior.values() for n in d.scrub)


async def rederivable(
    org: str,
    key: MemoryKey,
    plan: VersionPlan,
    edges: Sequence[LineageEdge],
    removed: Mapping[DocRef, datetime | None],
) -> Queueing | None:
    """Which versions of the decision `key` that `plan` names restatable (each with its
    remaining sources) are queued, and why the others are purged (`_sorted`). `edges`
    are the decision's own edges, which name each document's source; `removed` holds each
    removed document with the time its privacy record was written (None when unknown). A
    row of the removal shows that a pass past the gate wrote it, so a replay keeps the
    removal's rows whatever the gate answers now; the gate (`decision_gates.rederive_ready`,
    closed while a build that lacks the table runs or the fleet cannot be read) decides
    only whether a version with no row is queued. None with no row of the removal and no
    candidate or the gate closed: each such version is purged. A plan that neither
    restates nor purges a version reads no row: none of the removal's rows could change
    it."""
    candidates = plan.restatable_steps
    if not removed or not (candidates or plan.purged):
        return None
    stored = await store.of_key(org, key)
    opened = bool(candidates) and await decision_gates.rederive_ready()
    if not opened and not stored:
        return None
    removal_id, removed_at = await _removal(org, plan.cause, removed)
    prior = {d.record_id: d for d in stored if d.removal_id == removal_id}
    if not opened and not prior:
        return None
    # With the gate closed, a version with no row is purged with none, as before the gate.
    remaining = {s.record_id: s.remaining for s in candidates if opened or s.record_id in prior}
    sources, purged, restated = await _sorted(
        org, removal_id, remaining, prior, edges, purging=plan.purged, opened=opened
    )
    return Queueing(removal_id, due_at(removed_at), sources, purged, restated, prior)


async def for_change(
    org: str,
    key: MemoryKey,
    candidates: Mapping[str, tuple[DocRef, ...]],
    edges: Sequence[LineageEdge],
    change_id: str,
    *,
    purging: Collection[str] = (),
) -> Queueing | None:
    """What a narrowing, the change `change_id`, does with the versions of the decision
    `key` that the collection's other sources may state again (`candidates`, each with
    those sources' documents), as a removal's pass does with its own (`_sorted`), each
    queued with `on_fail` `move`; each other one is named for the pass to purge from the
    collection, since the mirror holds its copy. `purging` names the versions the
    narrowing purges otherwise, whose pending rows of the change end `GONE`. `edges` are
    the decision's own edges, which name each document's source. Reads only: `queue` and
    `after_purge` write. None while the gate is closed (`rederive_ready`): every
    candidate is then purged from the collection with no row."""
    if not candidates or not await decision_gates.rederive_ready():
        return None
    prior = {d.record_id: d for d in await store.of_key(org, key) if d.removal_id == change_id}
    sources, purged, restated = await _sorted(
        org, change_id, candidates, prior, edges, purging=purging
    )
    return Queueing(
        change_id, due_at(utc_now()), sources, purged, restated, prior, on_fail=ON_FAIL_MOVE
    )


async def _sorted(
    org: str,
    removal_id: str,
    candidates: Mapping[str, tuple[DocRef, ...]],
    prior: Mapping[str, Rederivation],
    edges: Sequence[LineageEdge],
    *,
    purging: Collection[str],
    opened: bool = True,
) -> tuple[dict[str, tuple[DocRef, ...]], dict[str, str], frozenset[str]]:
    """The versions of `candidates` (record id -> its remaining sources) the removal
    `removal_id` queues, each with its told remaining sources; why each other one is
    purged; and those stated again already. A version is queued while one of its
    remaining sources' people were told that a model reads it (the notice mining reads)
    and the removal stays under its cap of queued versions
    (`memory_decision_rederive_max_per_removal`; none with the gate closed, `opened`).
    A replay keeps what an earlier pass of the removal did (`prior`, its rows of the
    decision by record id): a version it queued stays queued, one stated again since stays
    as it is (`restated`), one it purged is purged again, and one it queued that the pass
    purges otherwise (`purging`), or whose told remaining sources went since, is purged
    `GONE`. `edges` name each document's source."""
    # A version an earlier pass of the removal ended stays as it ended: no notice is read.
    ended = {rid for rid, d in prior.items() if d.state != PENDING}
    names = {e.address: e.source_name for e in edges}
    told = await _told(
        org, {r for rid, refs in candidates.items() if rid not in ended for r in refs}, names
    )
    # This decision's queued rows of the removal (a replay's) count once, as this pass's.
    taken = sum(was_queued(d.state, d.reason) for d in prior.values())
    cap = int(settings.memory_decision_rederive_max_per_removal)
    room = within_cap(await store.removal_count(org, removal_id) - taken, cap) if opened else 0
    sources: dict[str, tuple[DocRef, ...]] = {}
    purged: dict[str, str] = {}
    restated: set[str] = set()
    for rid in sorted(candidates):
        had = prior.get(rid)
        if had is not None and had.state != PENDING:
            if had.state == DONE:
                restated.add(rid)
            else:
                purged[rid] = had.reason
            continue
        left = tuple(r for r in candidates[rid] if told[r])
        if not left:
            # Queued by an earlier pass: its told sources went since, as in the replay below.
            purged[rid] = NOTICE if had is None else GONE
        elif had is None and taken >= room:
            purged[rid] = REMOVAL_CAP
        else:
            sources[rid] = left
            taken += had is None
    for rid, had in prior.items():
        if had.state == PENDING and rid not in candidates and rid in purging:
            purged[rid] = GONE
    return sources, purged, frozenset(restated)


async def _removal(
    org: str, cause: str, removed: Mapping[DocRef, datetime | None]
) -> tuple[str, datetime]:
    """The removal behind a decision's strip, by its id, and when it was made: the
    earliest privacy record of its removed documents, else an id the documents fix and
    the earliest time known (now when none is)."""
    from server.memory.app.decision_causes import removal_records

    now = utc_now()
    records = await removal_records(org, removed)
    found = [r for ref in sorted(removed) if (r := privacy_removal(records.get(ref, []), None))]
    if found:
        first = min(found, key=lambda r: (as_aware_utc(r.changed_at or now), r.removal_id))
        return first.removal_id, as_aware_utc(first.changed_at or now)
    first_ref = min(removed)
    known = [as_aware_utc(at) for at in removed.values() if at is not None]
    return removal_id_for(cause, address_of(first_ref)), min(known, default=now)


async def _told(
    org: str, refs: Collection[DocRef], names: Mapping[DocRef, str]
) -> dict[DocRef, bool]:
    """Whether the people whose words each document of `refs` holds were told that a model
    reads it, as mining reads it: the answer of the source its edge names (`names`) in its
    namespace (`mining_notice.notice_holds`, one source read and one sync state read for
    the documents of a source), and for a document of no registered source, told unless
    its address names a chat channel, whose notice only its source records (mining holds
    such a copy `no_entry`). A failed read raises: the caller judges the key again."""
    from server.knowledge.app.mining_notice import notice_holds
    from server.knowledge.app.source_names import source_named

    by_source: defaultdict[tuple[str, str], list[DocRef]] = defaultdict(list)
    for ref in refs:
        by_source[ref[0], names.get(ref, "")].append(ref)

    async def of_source(namespace: str, name: str, docs: list[DocRef]) -> dict[DocRef, bool]:
        src = await source_named(org, namespace, name)
        if src is None:
            return {ref: not channel_of(ref[1]) for ref in docs}
        held = await notice_holds(org, src, [ref[1] for ref in docs])
        return {ref: not held[ref[1]] for ref in docs}

    found = await asyncio.gather(*(of_source(ns, n, docs) for (ns, n), docs in by_source.items()))
    return {ref: told for part in found for ref, told in part.items()}


async def queue(
    org: str,
    key: MemoryKey,
    plan: VersionPlan,
    q: Queueing,
    cause: str,
    *,
    held: Mapping[str, Collection[int]] | None = None,
) -> None:
    """Queue each version `plan` strips (`plan.rederived`), before the strip lands: a
    pending row with its told remaining sources, due at the removal's deadline, left by
    the worker until the removal's purge releases it (`after_purge`), and with the memory
    versions the plan redacts (`plan.scrub`), read while the version still states its
    words: once the strip changed its statement, no read maps those memory versions to
    it, so a replay or an expiry redacts them from the row. A narrowing names the memory
    versions each version held as read (`held`, by record id), and its row keeps only
    those of them: their content hashes are what a person who confirmed the version
    confirmed, which the Review queue names its confirmer by (`returned`). A version an
    earlier pass of the removal queued keeps its row, with its tries, next try and spend,
    the memory versions this read finds added. The caller holds the decision's review
    lease."""
    rows: list[Rederivation] = []
    for s in plan.rederived:
        scrub = set(plan.scrub)
        if held is not None:
            scrub.intersection_update(held.get(s.record_id, ()))
        had = q.prior.get(s.record_id)
        if had is None:
            rows.append(
                Rederivation(
                    key=key,
                    record_id=s.record_id,
                    removal_id=q.removal_id,
                    cause=cause,
                    due_at=q.due_at,
                    sources=q.sources[s.record_id],
                    state=PENDING,
                    scrub=tuple(sorted(scrub)),
                    on_fail=q.on_fail,
                )
            )
        elif not scrub.issubset(had.scrub):
            rows.append(had.moved(scrub=tuple(sorted(scrub.union(had.scrub)))))
    await store.write(org, rows)


async def after_purge(
    org: str, key: MemoryKey, q: Queueing, cause: str, now: datetime, *, head: object | None
) -> None:
    """Once the removal's pass purged what its plan purges: each version `q.purged` names
    noted purged with why, so the removal's receipt counts it, and each version queued
    released to the worker, its next try `now`. Until then the worker leaves it (`queue`),
    so it never states a version again before the memory versions that held the removed
    words are redacted. The caller holds the decision's review lease. The receipt carries
    the label of `head`, the decision's row the pass read (`_receipt`)."""
    stored = await _of_removal(org, key, q.removal_id)
    ended = _ending(key, q, cause, stored, q.purged)
    released = [
        d.moved(released=True, next_at=now)
        for rid in sorted(q.sources)
        if (d := stored.get(rid)) is not None and d.state == PENDING and not d.released
    ]
    await store.write(org, [*ended, *released])
    await _receipt(org, key, q.removal_id, ended, head=head)


async def purged_whole(
    org: str, key: MemoryKey, q: Queueing, cause: str, *, head: object | None
) -> None:
    """The versions of `q` once the delete of the whole decision took it out of every
    read, so the removal's receipt counts them: each version `q.purged` names noted
    purged with why, each queued one as gone (`GONE`), and each one never queued, the
    decision gone whole before any write (no version left, or a lock), as `DELETED`, which
    takes no room under the removal's cap. Written with no lease, as the worker ends a row
    of a decision gone: no read serves the decision, and no try starts on it. The receipt
    carries the label of `head`, the decision's row the pass read (`_receipt`)."""
    stored = await _of_removal(org, key, q.removal_id)
    left = {rid: GONE if rid in stored else DELETED for rid in q.sources}
    ended = _ending(key, q, cause, stored, {**left, **q.purged})
    await store.write(org, ended)
    await _receipt(org, key, q.removal_id, ended, head=head)


async def _of_removal(org: str, key: MemoryKey, removal_id: str) -> dict[str, Rederivation]:
    """The decision's rows of the removal as stored now, by record id."""
    return {d.record_id: d for d in await store.of_key(org, key) if d.removal_id == removal_id}


def _ending(
    key: MemoryKey,
    q: Queueing,
    cause: str,
    stored: Mapping[str, Rederivation],
    reasons: Mapping[str, str],
) -> list[Rederivation]:
    """Each version of `reasons` ended with its reason, `purged` (`moved` for a
    narrowing's, `ended_state`): a new row, or its pending row moved; a row an earlier
    pass ended stays as it is."""
    state = ended_state(q.on_fail)
    ended: list[Rederivation] = []
    for rid, reason in sorted(reasons.items()):
        had = stored.get(rid)
        if had is None:
            ended.append(
                Rederivation(
                    key=key,
                    record_id=rid,
                    removal_id=q.removal_id,
                    cause=cause,
                    due_at=q.due_at,
                    sources=(),
                    state=state,
                    reason=reason,
                    on_fail=q.on_fail,
                )
            )
        elif had.state == PENDING:
            ended.append(had.moved(state=state, reason=reason))
    return ended


@dataclass(slots=True)
class PassResult:
    """What one pass did: rows stated again, purged, failed and waiting, and errors."""

    done: int = 0
    purged: int = 0
    failed: int = 0
    waiting: int = 0
    errors: list[str] = field(default_factory=list)


async def run_pass(deadline_s: float) -> PassResult:
    """One pass until `deadline_s` runs out: every pending row past its deadline is purged
    (`expire`), then each row whose next try came is tried (`run_one`), the earliest next
    try first (`decision_rederivations.due`), so a row that waited goes behind the rows
    whose try came before it; no try starts with less than `call_seconds()` left. Each
    kind is read apart, at most PASS_ROWS of each, so rows whose purge keeps waiting never
    crowd out a try. The orgs the cell refuses are left as they are. The pass has no
    caller: each write of a version judges its peers as no principal
    (`label_scope.peers_judged_as`), and reads the decision's own row, held to its hash,
    as it would outside."""
    result = PassResult()
    deadline = time.monotonic() + deadline_s
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    with label_scope.peers_judged_as(namespace_labels.unattended_loader()):
        now = utc_now()
        late = [
            (org, row)
            for org, row in await store.late(now, PASS_ROWS, refused=refused)
            if org_registry.takes_work(org, refused)
        ]
        await expire(late, result, deadline=deadline)
        for org, row in await store.due(now, PASS_ROWS, refused=refused):
            if not org_registry.takes_work(org, refused):
                continue
            if deadline - time.monotonic() < call_seconds() or pass_context.stop_requested():
                break
            try:
                outcome = await run_one(org, row, deadline=deadline)
            except Exception as e:  # noqa: BLE001 — one row's failure must not stop the pass
                log.warning("%s: %s of %s failed: %s", WORKER, row.record_id, row.key[4], e)
                result.errors.append(f"{row.key[0]}: {type(e).__name__}")
                continue
            if outcome == DONE:
                result.done += 1
            elif outcome in (PURGED, MOVED):
                result.purged += 1
            elif outcome == WAIT:
                result.waiting += 1
            else:
                result.failed += 1
    return result


async def run_one(org: str, row: Rederivation, *, deadline: float) -> str:
    """State the stripped version of `row` again from its remaining sources, under the
    decision's review lease (a busy lease waits), once a read under it finds the row
    pending as read (`_unmoved`) and the namespace's daily cost cap not reached: their
    quotes are read, the label they give the decision computed
    (`placing.decision_label`, the label of every worker-side derivation), one model call
    restates the version from the quotes, and the reply's quotes must be found in them.
    Then the version's texts are written back in place, its record id and every other
    field kept, with `rederived_from` the sources' addresses (no scrub, so the decision
    schema checks the write), the memory row moved to it when the row stands empty, and
    the row turned `done`. Answers `done`, `purged` (the decision or the version went
    meanwhile), a failed try's reason, which the row keeps with its next try, or `wait`
    for a wait that counts no try: the cost cap, an org hold, a busy lease, a label that
    cannot be stored yet, too little of the pass left for a call, or a row moved since it
    was read."""
    head = await _head(org, row.key)
    if head is None:
        if not await _unmoved(org, row.key, [row]):
            return WAIT
        await _end(org, row, PURGED, GONE)
        return PURGED
    try:
        async with review_lease(org, str(head.memory_id), wait_s=0):
            if not await _unmoved(org, row.key, [row]):
                return WAIT
            return await _try(org, row, head, deadline)
    except OverloadedError:
        return WAIT


async def _try(org: str, row: Rederivation, head: MemoryRow, deadline: float) -> str:
    """`run_one`'s work under the decision's review lease: the cost cap, then the version
    stated again (`_rederive`). A try that stops short is written to the row with what
    its call cost: a failure with one try more, a wait with none."""
    spend = _Spend()
    try:
        if await _over_cap(org, row.key[0]):
            raise _Stop(CAP, tried=False)
        return await _rederive(org, row, head, deadline, spend)
    except _Stop as stop:
        await _later(org, row, stop.reason, tried=stop.tried, spent=spend.usd)
        return stop.reason if stop.tried else WAIT


async def _rederive(
    org: str, row: Rederivation, head: MemoryRow, deadline: float, spend: _Spend
) -> str:
    """The version stated again and the row turned `done`, or `purged` when the version
    went meanwhile; `_Stop` for a try that stops short. A write that fails after the call
    is a failed try (`write`), or ends the wait at once when the blacklist or a lock
    refuses the restated texts (`refused`); any other failure is written to the row with
    the call's cost before it goes up, so no pass pays for another call at once."""
    namespace, memory_key = row.key[0], row.key[4]
    held = {
        r.record_id: r for r in await decision_current.held_versions(org, namespace, memory_key)
    }
    stored = held.get(row.record_id)
    if stored is None:
        await _end(org, row, PURGED, GONE)
        return PURGED
    active = next((r.record_id for r in held.values() if r.status == "active"), None)
    sources = set(row.sources)
    edges = [
        e
        for e in await decision_current.key_edges(org, row.key, str(head.memory_id))
        if e.address in sources
        and e.state in SUPPORTING_STATES
        and supports(e, row.record_id, active_id=active)
    ]
    windows = _windows(edges, row.record_id)
    if not windows:
        raise _Stop(SUPPORT)
    label = await _label(org, namespace, edges)
    record = svc.parse_record_json(stored.record_json)
    source = await _source(org, edges)
    try:
        got = await asyncio.create_task(_call(org, row, record, windows, source, deadline, spend))
    finally:
        await _record_spend(org, row, source, spend)
    restated = {
        **record,
        "scenario": got.scenario,
        "reasoning": got.reasoning,
        "outcome": got.outcome,
        # One a line, as a record stores them (`decisions.record_fields`).
        "alternatives": "\n".join(svc.clean_alternatives(list(got.alternatives))),
        "rederived_from": sources_text({e.address for e in edges}),
    }
    try:
        await _write_back(org, row, stored.version, restated, label=label, head=head)
    except _MOVED as e:
        raise _Stop(WRITE) from e
    except Exception as e:
        if decision_current.row_refusal(e):
            raise _Stop(REFUSED) from e
        await _later(org, row, WRITE, spent=spend.usd)
        raise
    await _end(org, row, DONE, "", spent=spend.usd)
    return DONE


async def _write_back(
    org: str,
    row: Rederivation,
    read_version: int,
    restated: Mapping[str, Any],
    *,
    label: LabelSet | None,
    head: MemoryRow,
) -> None:
    """The restated record written in place over the record version read, its record id
    and every other field kept (no scrub, so the decision schema checks the write), and
    the memory row moved to it with `label` when `head`, the decision's row the worker
    read, stands empty; the settle's audit row carries the label of `head`. A record moved
    since the read raises PreconditionFailedError."""
    namespace, memory_key = row.key[0], row.key[4]
    change = {row.record_id: RecordChange(dict(restated), read_version=read_version)}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        if not await restamp_records(org, namespace, SCHEMA_NAME, memory_key, change):
            raise PreconditionFailedError(
                f"decision {memory_key!r} changed while its version was stated again"
            )
        await decision_current.retire_versions(
            org, namespace, memory_key, (), move_row=head.value == "", label=label, row=head
        )


def _windows(edges: Sequence[LineageEdge], record_id: str) -> list[str]:
    """What the model reads of each remaining source: the quotes of its edge that support
    the version, one window an edge."""
    out = []
    for e in edges:
        quotes = [q.text for q in e.quotes if q.text and q.record_id in ("", record_id)]
        if quotes:
            out.append("\n".join(quotes))
    return out


async def _label(org: str, namespace: str, edges: Sequence[LineageEdge]) -> LabelSet | None:
    """The label the remaining sources give the decision's row (`placing.decision_label`
    over their documents' served rows). `_Stop` with `label` when it cannot be kept (it
    names a namespace, a source is gone or refused), with `wait` when it cannot be stored
    yet."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app.document_reads import ordinary_read

    heads: list[labels.SourceRef] = []
    for dns, uri in sorted({e.address for e in edges}):
        _doc, served = await ordinary_read(
            KnowledgeGetInput(org=org, namespace=dns, source_uri=uri)
        )
        if served is None:
            raise _Stop(LABEL)
        heads.append(served)
    try:
        label = await placing.decision_label(org, namespace, heads)
    except LoomServerError as e:
        if e.status_code == 503:
            raise _Stop(WAIT, tried=False) from e
        raise _Stop(LABEL) from e
    if label is not None and label.stored_apart:
        raise _Stop(LABEL)
    return label


async def _source(org: str, edges: Sequence[LineageEdge]) -> KnowledgeSource | None:
    """The source the ledger and the spend table book the call to: of the remaining
    documents, by address, the first whose registered source is per item
    (`source_names.spend_marked`), else the first that has a registered source, else the
    uploads of the first upload's namespace (`mining.uploads_source`), which the mining
    worker books an upload's work to; None when every remaining document names a source
    no longer registered. The call reads every remaining edge's quotes, so when any of
    them is a per-item source's words its row is marked (`_call`) and its spend is that
    source's."""
    from server.knowledge.app.source_names import source_named, spend_marked
    from server.knowledge.domain import mining

    found: dict[tuple[str, str], KnowledgeSource | None] = {}
    ordered = sorted(edges, key=lambda e: e.address)
    for e in ordered:
        named = (e.doc_namespace, e.source_name)
        if not e.source_name or named in found:
            continue
        found[named] = await source_named(org, *named)
        if (src := found[named]) is not None and spend_marked(src):
            return src
    if registered := next((src for src in found.values() if src is not None), None):
        return registered
    upload = next((e for e in ordered if not e.source_name), None)
    return None if upload is None else mining.uploads_source(org, upload.doc_namespace)


@dataclass(slots=True)
class _Spend:
    usd: float = 0.0
    calls: int = 0


async def _call(
    org: str,
    row: Rederivation,
    record: Mapping[str, Any],
    windows: Sequence[str],
    source: KnowledgeSource | None,
    deadline: float,
    spend: _Spend,
) -> dx.Restated:
    """The one model call that states the version again, run as its own task so the cost
    accumulator it binds leaves the pass's as it was: booked to the decision's namespace,
    to `source` and to the removal on the ledger, in a marked row for a per-item `source`
    (`source_names.spend_marked`), its spend kept in `spend`. It starts only
    with `call_seconds()` of the pass left and takes at most that long. Answers the
    restated decision with its quotes found in `windows`; `_Stop` otherwise, with
    `provider` (no model, a failed call or one past `call_seconds()`, or an unreadable
    reply), `support` (no scenario or outcome, or none of its quotes found), `cap` (an org
    hold, a wait) or `wait` (too little of the pass left to start it, which says nothing
    of the provider)."""
    from server.knowledge.app.source_names import spend_marked
    from server.llm.client import get_llm_client
    from server.llm.json_text import strip_code_fence
    from server.memory.app.decision_extract import no_model_error
    from server.workers.cost_event import emit_worker_cost_event_for, write_marked_cost_event_for
    from server.workers.status import set_worker_identity

    namespace, limit = row.key[0], call_seconds()
    if deadline - time.monotonic() < limit:
        raise _Stop(WAIT, tried=False)
    if no_model_error():
        raise _Stop(PROVIDER)
    set_worker_identity(WORKER, org=org, namespace=namespace)
    started = time.monotonic()
    acc = cost_accumulator.begin_op()
    source_id = source.source_id if source is not None else ""
    with (
        customer.for_org(org, namespace=namespace),
        turns.for_source(source_id, operation=OPERATION, removal_id=row.removal_id),
    ):
        try:
            with llm_stage("decision_rederive"):
                async with asyncio.timeout(limit):
                    res = await get_llm_client().complete(
                        dx.REDERIVE_SYSTEM,
                        dx.rederive_prompt(record, windows),
                        max_tokens=llm_max_tokens("decision_rederive"),
                        response_format={"type": "json_object"},
                    )
        except customer.HOLDS as e:
            raise _Stop(CAP, tried=False) from e
        except (TimeoutError, httpx.HTTPError, LoomServerError) as e:
            raise _Stop(PROVIDER) from e
        finally:
            spend.usd, spend.calls = acc.cost_usd, acc.llm_calls
            # A per-item source's words are read only by the readers each item's list
            # admits: the call's row is marked, as a mining run of the source is.
            if source is not None and spend_marked(source):
                await write_marked_cost_event_for(
                    org=org, namespace=namespace, operation=OPERATION, started=started
                )
            else:
                emit_worker_cost_event_for(
                    org=org, namespace=namespace, operation=OPERATION, started=started
                )
    parsed = dx.parse_restated(strip_code_fence(res.text))
    if parsed is None:
        raise _Stop(PROVIDER)
    grounded = dx.ground_restated(parsed, windows)
    if grounded is None:
        raise _Stop(SUPPORT)
    return grounded


async def _record_spend(
    org: str, row: Rederivation, source: KnowledgeSource | None, spend: _Spend
) -> None:
    """The call's spend on its source's spend rows, kind `rederive`, under the removal: a
    registered source's, or a namespace's uploads' under the uploads id
    (`mining.uploads_source`), where their mining spend goes; a call booked to no source,
    or of none spent, writes none."""
    from server.knowledge.app.mining_budget import record_rederive

    if source is None or not spend.calls:
        return
    try:
        await record_rederive(org, source, spend.usd, spend.calls, row.removal_id)
    except Exception as e:  # noqa: BLE001 — an unwritten spend row must not fail the version
        log.warning("%s: spend of %s unrecorded: %s", WORKER, source.source_id, e)


async def _head(org: str, key: MemoryKey) -> MemoryRow | None:
    """The decision's live row, read where its last write went."""
    ident = decision_current.extractor_identity(org, key[0])
    return await get_by_key(ident, key[4], scope=WHOLE_NAMESPACE, fresh=True, strong=True)


async def _over_cap(org: str, namespace: str) -> bool:
    """Whether the namespace's daily cost cap is reached, the calls flushed first so the
    read sees them; a cap that cannot be read counts as reached."""
    from server.observability.budget import namespace_over_cap
    from server.observability.events import get_emitter

    await get_emitter().flush_now()
    return await namespace_over_cap(org, namespace, operation=OPERATION, fail_open=False)


async def _unmoved(org: str, key: MemoryKey, rows: Sequence[Rederivation]) -> list[Rederivation]:
    """The rows of `rows` (of the decision `key`) still pending as they were read, by a
    read where the last write went: another copy of the worker or a removal's pass may
    have tried or ended one since."""
    now = {
        (d.record_id, d.removal_id): d.version
        for d in await store.of_key(org, key)
        if d.state == PENDING
    }
    return [r for r in rows if now.get((r.record_id, r.removal_id)) == r.version]


async def _later(
    org: str, row: Rederivation, reason: str, *, tried: bool = True, spent: float = 0.0
) -> None:
    """The row's next try after a failed one (`retry_after`, one try more) or after a
    wait (`RETRY_FIRST`, no try counted), with what its call cost. A failure keeps
    `reason`, and so does the cost cap, which a purge at the deadline names; a wait of the
    moment (`WAIT`) leaves the reason the row holds. A refusal every later try meets
    (`REFUSED`) brings the deadline to now, so the next pass purges the version."""
    now = utc_now()
    wait = retry_after(row.tries) if tried else RETRY_FIRST
    await store.write(
        org,
        [
            row.moved(
                tries=row.tries + tried,
                next_at=now + wait,
                due_at=min(row.due_at, now) if reason == REFUSED else row.due_at,
                reason=row.reason if reason == WAIT else reason,
                spent_usd=row.spent_usd + spent,
            )
        ],
    )


async def _end(org: str, row: Rederivation, state: str, reason: str, spent: float = 0.0) -> None:
    """The row turned `state` with `reason` (`purged` read as the row's own ending,
    `ended_state`), and the removal's receipt written."""
    if state == PURGED:
        state = ended_state(row.on_fail)
    ended = row.moved(state=state, reason=reason, spent_usd=row.spent_usd + spent)
    await store.write(org, [ended])
    await _receipt(org, row.key, row.removal_id, [ended])


# The audit action of a row that ended, by its state.
_RECEIPT_ACTIONS: Final = {DONE: "rederived", MOVED: "rederive_moved"}


async def _receipt(
    org: str,
    key: MemoryKey,
    removal_id: str,
    ended: Sequence[Rederivation],
    *,
    head: object | None = None,
) -> None:
    """The audit row of each version that ended (`decision.version`), with the removal's
    counts as its rows hold them now: the versions stated again, purged and still
    pending, and what the calls cost; and one `loom.decision.rederive` each, by its
    state. With `head`, the decision's row a removal's pass or a narrowing read without
    noting it, each row carries its label (`decision_current.audit_version`); the
    worker's own receipts take the note its read of the head left (`_head`)."""
    if not ended:
        return
    with own_write_reads():
        counts = await store.receipt(org, removal_id)
    for row in ended:
        metrics.record_decision_rederive(row.state)
        await decision_current.audit_version(
            org,
            key[0],
            {
                "memory_key": key[4],
                "action": _RECEIPT_ACTIONS.get(row.state, "rederive_purged"),
                "record_id": row.record_id,
                "removal_id": removal_id,
                "reason": row.reason,
                "decision_versions_rederived": counts.rederived,
                "decision_versions_purged": counts.purged,
                "decision_versions_pending": counts.pending,
                "decision_rederive_usd": round(counts.spent_usd, 6),
            },
            row=head,
        )


async def expire(
    late: Sequence[tuple[str, Rederivation]], result: PassResult, *, deadline: float
) -> None:
    """Purge each version of `late` (pending rows past their deadline, whatever their next
    try), one removal's rows of a decision at a time in the order `late` names them (the
    earliest deadline first), until `deadline` or a stop: under the decision's review
    lease the rows still pending as read (`_unmoved`) are purged through the removal's own
    steps (`expiry_plan`), which make the latest said of the rest current, and turn
    `purged`; a decision left with no version, or whose row a lock or the blacklist keeps
    from moving to the version left, is purged whole, outside the lease, which its purge
    takes. Each row turns `purged` with the reason its last try failed or waited for, else
    `deadline`. A busy lease or store leaves the rows for a later pass,
    as a wait; while the mutation tables are behind (`decision_purge.mutations_behind`)
    every purge waits."""
    if not late or await decision_purge.mutations_behind():
        return
    groups: dict[tuple[str, MemoryKey, str], list[Rederivation]] = defaultdict(list)
    for org, row in late:
        groups[(org, row.key, row.removal_id)].append(row)
    for (org, key, _removal), rows in groups.items():
        if time.monotonic() >= deadline or pass_context.stop_requested():
            return
        try:
            result.purged += await _expire_key(org, key, rows)
        except OverloadedError:
            result.waiting += len(rows)
        except Exception as e:  # noqa: BLE001 — one decision's failure must not stop the pass
            log.warning("%s: expiry of %s failed: %s", WORKER, key[4], e)
            pass_context.note_failure(e, "expire")
            result.errors.append(f"{key[0]}: expire {type(e).__name__}")


async def _expire_key(org: str, key: MemoryKey, rows: Sequence[Rederivation]) -> int:
    """Purge the versions `rows` (one removal's late rows of the decision `key`) name,
    those still pending as read, with the memory versions their rows say held the words
    the removal took (`Rederivation.scrub`); how many rows turned `purged`. A decision
    gone meanwhile ends them `GONE`. A decision left with no version, or whose row cannot
    move to the version left (`_settled`), is purged whole, under both names of its key
    unless a person or a process stands behind its row under the other name
    (`_kept_under_other_name`; `decision_purge.purge_decisions`' `kept_there`, which writes
    why to the key's `deleted` edges, a restore the row's `kept` edge records first), whose
    history first loses the decision's texts as before the cascade's delete under such a
    row (`_redacted_there`); once that purge deleted its pending rows, they are written
    again `purged`, so the removal's counts keep them."""
    from server.memory.app import decision_versions_read

    namespace, memory_key = key[0], key[4]
    head = await _head(org, key)
    if head is None:
        return await _purged(org, key, await _unmoved(org, key, rows), reason=GONE)
    async with review_lease(org, str(head.memory_id), wait_s=0):
        left = await _unmoved(org, key, rows)
        if not left:
            return 0
        with own_write_reads():
            read = await decision_versions_read.versions(org, namespace, [memory_key])
        edges = [
            e
            for e in await decision_current.key_edges(org, key, str(head.memory_id))
            if e.state != "deleted"
        ]
        plan = expiry_plan(
            read.get(key, []),
            edges,
            {r.record_id for r in left},
            cause=left[0].cause,
            row_tags=head.tags or (),
            prior_scrub={n for r in left for n in r.scrub},
        )
        if plan.current is not None and await _settled(org, key, head, plan):
            return await _purged(org, key, left)
    kept = await _kept_under_other_name(org, key, left[0].cause)
    if kept is None:
        return 0  # the author of the row under the other name not read: a later pass
    if kept.row is not None and not await _redacted_there(org, key, kept.row):
        return 0  # a version of the kept row's history left: tried again by a later pass
    await decision_purge.purge_decisions(
        org,
        [key],
        cause=left[0].cause,
        pass_id=f"{WORKER}:{left[0].removal_id}",
        vectors="now",
        kept_there={memory_key: kept.mark} if kept.mark else decision_purge.NONE_KEPT,
    )
    if await _unmoved(org, key, left):
        return 0  # the purge did not reach the rows yet: tried again by a later pass
    return await _purged(org, key, left)


class _KeptThere(NamedTuple):
    """Why a purge leaves the decision's row under its key's other name ('' for none): the
    mark its `deleted` edges take, `RESTORED` where that row's own `kept` edge records a
    person's restore, whatever reason comes first; and the row when one stays."""

    mark: str
    row: MemoryRow | None = None


async def _kept_under_other_name(org: str, key: MemoryKey, cause: str) -> _KeptThere | None:
    """Why a person or a process stands behind the served row of the decision `key` under
    the key's other name, where a labelled write stored it (`frozen_by`; '' for none), for
    a removal whose `cause` is not a provider's terms, whether its own `kept` edge records
    a restore, whatever reason comes first (`restore_recorded`), and that row when one
    does. The plan the expiry's rows came from may have read the namespace's row alone (a
    build that read no other name, or a freeze written since), so the expiry's purge leaves
    that row, as the cascade keeps it (R8). None when the author of the row's content was
    not read: the frozen rule is never guessed."""
    if cause in TERMS_CAUSES:
        return _KeptThere("")
    ident = (org, *key)
    row = (await decision_purge.heads_under_other_name([ident])).get(ident)
    if row is None or not decision_lineage.served(row):
        return _KeptThere("")
    author = (await decision_lineage.content_authors_of(org, key[0], [row])).get(key[4])
    if author is None:
        return None
    edges = await decision_current.key_edges(org, key, str(row.memory_id))
    kept = restore_edge(edges)
    reason = decision_lineage.frozen_by(row, kept, content_author=author)
    if not reason:
        return _KeptThere("")
    return _KeptThere(RESTORED if decision_lineage.restore_recorded(row, kept) else reason, row)


async def _redacted_there(org: str, key: MemoryKey, row: MemoryRow) -> bool:
    """Whether the purge of the whole decision `key` may take the namespace's name alone
    under `row`, the row a person or a process keeps under the key's other name: the memory
    versions of that row's history that state a text the purge takes redacted, none left
    (`decision_purge.redact_kept_history`). A strip an earlier build queued, which read no
    other name, or a plan's redaction there still waiting at the deadline, leaves such a
    version; a read that finds no text of the decision waits too (under the Postgres
    authority, before the publication reaches ClickHouse). A version the redaction refuses
    as the row's live head, which only a head written there since the read can be, ends the
    wait, logged and noted a failure of the pass, as in the cascade's redaction
    (`decision_cascade_acts._redact_there`)."""
    out = await decision_purge.redact_kept_history(org, key, row)
    if out.refused:
        log.warning(
            "%s: %d version(s) of %s refused under the other name", WORKER, out.refused, key[4]
        )
        pass_context.note_failure(RuntimeError("HEAD_REFUSED"), "redact_other_name")
        return True
    return not out.left


async def _settled(org: str, key: MemoryKey, head: MemoryRow, plan: VersionPlan) -> bool:
    """The expiry's `plan` applied to the decision `key` under its review lease: the
    versions settled and purged, the latest said of the rest current, and the edges that
    name no record dropped. False, with nothing left to purge but the whole decision, when
    the row cannot move to the version left: a lock refuses the change of value (read
    before any write, so the records stay as they are) or the move is refused
    (`decision_current.row_refusal`: the blacklist, or a lock set since the read). The
    rows are a privacy removal's, and its whole delete goes past any lock, as the
    removal's pass does (`decision_cascade_acts._after_refusal`)."""
    if plan.moves and lock.refuses(head, "value"):
        return False
    try:
        with pipeline_actor(SYNC_WORKER_ACTOR):
            await decision_purge.settle_versions(org, key, plan, row=head)
            await decision_purge.purge_versions(org, key, plan)
    except (LoomServerError, HTTPException) as e:
        if decision_current.row_refusal(e) is None:
            raise
        return False
    if plan.dropped:
        await decision_sources.drop_edges(org, plan.dropped, wait=True, any_state=True)
    return True


def _expired(rows: Sequence[Rederivation], reason: str = "") -> list[Rederivation]:
    """`rows` turned `purged` (`moved` for a narrowing's, `ended_state`) with `reason`,
    else the reason their last try failed or waited for, else `deadline`."""
    return [
        r.moved(state=ended_state(r.on_fail), reason=reason or r.reason or DEADLINE) for r in rows
    ]


async def _purged(
    org: str, key: MemoryKey, rows: Sequence[Rederivation], *, reason: str = ""
) -> int:
    """`rows`, of one removal, turned `purged` (`_expired`), and the removal's receipt
    written; how many."""
    if not rows:
        return 0
    ended = _expired(rows, reason)
    await store.write(org, ended)
    await _receipt(org, key, rows[0].removal_id, ended)
    return len(ended)


__all__ = [
    "GONE",
    "LABEL",
    "PASS_ROWS",
    "WAIT",
    "PassResult",
    "Queueing",
    "after_purge",
    "call_seconds",
    "expire",
    "for_change",
    "purged_whole",
    "queue",
    "rederivable",
    "run_one",
    "run_pass",
]
