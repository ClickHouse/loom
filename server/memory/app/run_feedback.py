"""What a closing run writes back into memory: usage events on the rows it
relied on, one procedure run per procedure it followed, and its reflection
with the edges to what the reflection rests on. `run.complete` decides what
to write and calls these with plain values; `run.retract_credit` cancels the
usage labels again."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import server.memory.store as memory_repo
from server.auth import namespace_labels
from server.auth.context import current_auth
from server.core import lease_writes, leases, rmt_carry
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError, OverloadedError
from server.erasure.domain.step_claims import StepClaimBusy, step_holder
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_graph import MemoryLinkInput
from server.memory.api.models_procedure import ProcedureRecordRunInput
from server.memory.app import ops as memory_ops
from server.memory.app import procedure as procedure_handlers
from server.memory.app import run_reads
from server.memory.app import write as write_mod
from server.memory.app.provenance import label_actor
from server.memory.domain.labels import Outcome as PerItemOutcome
from server.memory.store import usage as usage_store
from server.memory.store import usage_credit
from server.memory.store.usage import (
    EVIDENCE_EVENT,
    HARM_EVENT,
    LIKELY_USED_EVENT,
    MISLED_EVENT,
    USED_EVENT,
)
from server.observability.budgets import request_time_left_s
from server.settings import settings

log = logging.getLogger(__name__)

Outcome = Literal["positive", "negative", "none"]

# What a run's report says of a memory, strongest first: a run reports each once, under
# the strongest it was told.
REPORT_KINDS: tuple[str, ...] = (MISLED_EVENT, USED_EVENT, LIKELY_USED_EVENT)


@dataclass(frozen=True, slots=True)
class ReportRun:
    """The run a report is on, and how its credit counts: `outcome` judges the memories it
    used, `weight` is their events' count, and only rows inside `scope` take a label.
    `used_keys`, `misled_keys` and `likely_keys` are those the run's row holds as reported."""

    org: str
    namespace: str
    run_id: str
    agent: str
    outcome: Outcome
    weight: int
    scope: ReadFilters
    used_keys: set[str]
    misled_keys: set[str]
    likely_keys: set[str]


@dataclass(frozen=True, slots=True)
class ReportCounts:
    """What a report adds to the lists of the run's row, each key that holds a live memory
    under one kind, and how many memories got each event. A key whose label the run already
    has, and its row does not hold, is listed and gets none.
    `id_rows`: the used rows this report credited."""

    used_keys: list[str] = field(default_factory=list)
    misled_keys: list[str] = field(default_factory=list)
    likely_keys: list[str] = field(default_factory=list)
    id_rows: list[dict[str, Any]] = field(default_factory=list)
    used: int = 0
    evidence: int = 0
    harm: int = 0
    misled: int = 0
    likely_used: int = 0


def _events_due(run: ReportRun, kind: str, counted: set[str]) -> list[tuple[str, int]]:
    """The events, each with its count, a memory reported as `kind` has yet to get, where
    `counted` are its labels under the run. A use is labelled once and judged once,
    whichever op did either first. A memory that misled is charged its own `harm`, beside
    one a failed run put on its use."""
    if kind == USED_EVENT:
        due = [] if USED_EVENT in counted else [(USED_EVENT, run.weight)]
        if run.outcome != "none" and counted.isdisjoint((EVIDENCE_EVENT, HARM_EVENT)):
            due.append((EVIDENCE_EVENT if run.outcome == "positive" else HARM_EVENT, run.weight))
        return due
    if kind in counted:
        return []
    return [(kind, 1), (HARM_EVENT, 1)] if kind == MISLED_EVENT else [(kind, 1)]


async def record_report(
    run: ReportRun,
    *,
    used: Iterable[str],
    misled: Iterable[str],
    likely_used: Iterable[str],
    room: int,
    ch: Any,
) -> ReportCounts:
    """Label the memories a run's report names, each once a run, with the run and the
    caller's principal, so `run.retract_credit` can cancel the labels. A memory used gets
    `used`, and `evidence` or `harm` as the run ended; one that misled gets `misled` and
    `harm` however the run ended; one likely used gets `likely_used` alone. A key goes
    under the strongest kind it is named for, in this report, by the run's row or by a label
    the run already has (`memory.outcome` writes them too). One the row holds under that kind
    adds nothing: the row can know more than the usage events, which another process may
    still be holding. One with no live memory in scope is dropped. At most `room` used keys
    are taken.
    Best effort past the reads: a label that fails never fails the close."""
    lists = {MISLED_EVENT: misled, USED_EVENT: used, LIKELY_USED_EVENT: likely_used}
    held = {
        MISLED_EVENT: run.misled_keys,
        USED_EVENT: run.used_keys,
        LIKELY_USED_EVENT: run.likely_keys,
    }
    kinds: dict[str, str] = {}
    for kind in REPORT_KINDS:
        for key in lists[kind]:
            if key.strip():
                kinds.setdefault(key.strip(), kind)
    if not kinds:
        return ReportCounts()
    rows = {
        str(r["memory_key"]): r
        for r in await usage_store.live_memories_by_key(
            ch, run.org, run.namespace, list(kinds), scope=run.scope
        )
    }
    before = await usage_credit.reported_kinds(
        run.org,
        run.run_id,
        [(str(r["namespace"]), str(r["memory_id"]), bool(r["kept"])) for r in rows.values()],
        ch=ch,
    )
    keys: dict[str, list[str]] = {kind: [] for kind in REPORT_KINDS}
    credited: list[dict[str, Any]] = []
    written: Counter[str] = Counter()
    for key, named in kinds.items():
        row = rows.get(key)
        if row is None:
            continue
        memory_id, stored = str(row["memory_id"]), str(row["namespace"])
        counted = before.get((stored, memory_id), set())
        kind = next(k for k in REPORT_KINDS if k == named or k in counted or key in held[k])
        if key in held[kind] or (kind == USED_EVENT and len(keys[kind]) >= room):
            continue
        keys[kind].append(key)
        # A label the run already has is stronger than this report's: it stands alone.
        due = _events_due(run, kind, counted) if kind == named else []
        if due and kind == USED_EVENT:
            credited.append(row)
        try:
            for event_type, count in due:
                # Under the name the row is stored in, a labelled row's derived shadow, so a
                # kept version's label is told apart from the shared row's of its id.
                await memory_repo.record_usage_event(
                    memory_id=memory_id,
                    org=run.org,
                    namespace=stored,
                    event_type=event_type,
                    event_count=count,
                    agent=run.agent,
                    run_id=run.run_id,
                    actor=label_actor(),
                    ch=ch,
                )
                written[event_type] += 1
        except Exception as e:  # noqa: BLE001 — a label that fails must not fail the close
            log.warning("run.complete usage event failed for %s: %s", memory_id, e)
    return ReportCounts(
        used_keys=keys[USED_EVENT],
        misled_keys=keys[MISLED_EVENT],
        likely_keys=keys[LIKELY_USED_EVENT],
        id_rows=credited,
        used=written[USED_EVENT],
        evidence=written[EVIDENCE_EVENT],
        harm=written[HARM_EVENT],
        misled=written[MISLED_EVENT],
        likely_used=written[LIKELY_USED_EVENT],
    )


async def labels_landed(op: str) -> bool:
    """Whether every label this process buffered has landed (`usage.labels_landed`). The wait
    is the budget `op` has left, and never less than a flush loop's insert already sending
    takes to answer."""
    background_s = settings.ch_batched_insert_background_wait_max_ms / 1000 + 0.1
    return await usage_store.labels_landed(max(request_time_left_s(op), background_s))


@dataclass(frozen=True, slots=True)
class CreditRetraction:
    """What one retraction cancelled: distinct memories whose credit it took back, of any
    label kind (`memories`) and of each, the compensating events sent (a retried insert of
    the same block lands once), and whether credit is left in scope past `limit`."""

    memories: int
    used: int
    evidence: int
    harm: int
    misled: int
    likely_used: int
    events_written: int
    more: bool


async def retract_credit(
    org: str,
    namespace: str,
    *,
    ts_from: datetime,
    run_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    actors: list[str] | None = None,
    dry_run: bool,
    limit: int,
    ch: Any = None,
) -> CreditRetraction:
    """Cancel every label in scope that still counts: a run's (`run_id`), else the
    ones credited in [since, until), only `actors`' when given. Each non-zero net gets
    one event of the opposite count, so a second call finds nothing left.

    The namespace's retractions run one at a time, from the read to the insert, on every
    replica: two over overlapping scopes (an admin's and a writer's on one run, two
    windows) would read the same nets and both cancel them. The insert is fenced to end
    before the claim does, and one left unanswered (a cancelled call, a lost reply) keeps
    the claim until it can no longer commit, so the next retraction reads what it
    wrote. OverloadedError (503) when another keeps the claim past the wait; the lease
    store's refusal, an unanswered insert and a label of this process's buffer that did
    not land in time are 503s too, and so is a retraction that finds a mutation of the
    usage events still running or cannot read the mutation queue (BackendUnavailableError,
    Retry-After 5 s)."""
    # This process's buffered labels land first, so a retraction right after a
    # run.complete on the same process cancels them too. One that cannot land would be
    # left counting after the retraction: refuse instead.
    if not await labels_landed("run.retract_credit"):
        raise BackendUnavailableError("this process's usage labels have not landed; retry")

    # A dry run writes nothing, so it waits for no other retraction.
    claim = (
        nullcontext(True)
        if dry_run
        else leases.holding(
            _claim_name(org, namespace),
            ttl_s=lease_writes.lease_ttl_s(rmt_carry.send_bound_s()),
            wait_s=10,
            ch=ch,
            settle_writes=True,
        )
    )
    async with claim as held:
        if not held:
            raise OverloadedError(
                "another credit retraction or an erasure holds this namespace's claim; retry"
            )
        # An erasure step's mutation that outlived its claim (its wait ran out, or it lost
        # the lease) may have rewritten a compensation's run and principal but not its
        # label's yet: read then, the label nets alone and is cancelled again. Every
        # erasure mutation of a namespace's events starts under its claim, so while this
        # retraction holds it only such a mutation is left to wait for.
        if not dry_run and await usage_credit.mutation_running(ch):
            raise BackendUnavailableError(
                "a mutation of the usage events is still running; retry", retry_after_s=5
            )
        groups = await usage_credit.net_credit(
            org,
            namespace,
            ts_from=ts_from,
            run_id=run_id,
            since=since,
            until=until,
            actors=actors,
            limit=limit + 1,
            ch=ch,
        )
        more, groups = len(groups) > limit, groups[:limit]
        rows = usage_credit.compensating_rows(org, groups, now=naive_utc_now())
        if not dry_run:
            await usage_credit.insert_compensation(
                rows, token=usage_credit.compensation_token(org, namespace, groups), ch=ch
            )

    def memories(*kinds: str) -> int:
        # A group below zero is an over-cancel put back, not a credit retracted. A memory
        # with labels under both names (a build before stored-name credits wrote the
        # namespace's) is one memory.
        return len({str(g["mid"]) for g in groups if g["event_type"] in kinds and g["net"] > 0})

    return CreditRetraction(
        memories=memories(*usage_credit.RETRACTABLE_EVENT_TYPES),
        used=memories(USED_EVENT),
        evidence=memories(EVIDENCE_EVENT),
        harm=memories(HARM_EVENT),
        misled=memories(MISLED_EVENT),
        likely_used=memories(LIKELY_USED_EVENT),
        events_written=0 if dry_run else len(rows),
        more=more,
    )


def _claim_name(org: str, namespace: str) -> str:
    return f"run.retract_credit/{org}/{namespace}"


class ClaimBusyError(StepClaimBusy):
    """A namespace's credit-retraction claim stayed taken past an erasure step's wait
    (`retractions_held`). Another erasure's step keeps it for at most one mutation wait;
    a retraction's holder is the process's own (`leases.default_holder`)."""

    def __init__(self, namespace: str, *, holder: str | None, saga: str) -> None:
        super().__init__(
            f"namespace {namespace}: a credit retraction or another erasure holds its claim; "
            "recovery retries",
            holder=holder,
            saga=saga,
        )


@asynccontextmanager
async def retractions_held(
    org: str, namespaces: Iterable[str], *, saga: str
) -> AsyncIterator[None]:
    """Each namespace's retraction claim, for an erasure step that rewrites its usage
    events, renewed until the step's mutation has settled however long it runs. A
    retraction holds it from its read until its compensation can no longer land, so none
    lands after the step. ClaimBusyError when a claim stays taken past 30 s, as another
    erasure's step keeps it while its mutation runs: the claims taken first are released
    and the step fails. Each claim's holder names `saga` (the erasure id; '' outside a
    saga), so the step that finds a claim held can tell an erasure's step, and another
    run of its own saga, from a retraction."""
    holder = step_holder(saga, leases.default_holder())
    async with AsyncExitStack() as stack:
        for ns in sorted(set(namespaces)):
            try:
                await stack.enter_async_context(
                    leases.cluster_lease(
                        _claim_name(org, ns),
                        ttl_s=lease_writes.lease_ttl_s(rmt_carry.send_bound_s()),
                        wait_s=30,
                        holder=holder,
                    )
                )
            except leases.LeaseBusy as e:
                raise ClaimBusyError(ns, holder=e.holder, saga=saga) from e
        yield


async def run_has_labels(org: str, namespace: str, run_id: str, *, ch: Any = None) -> bool:
    """Whether any label a retraction could reach names the run in the namespace."""
    return await usage_credit.run_has_labels(org, namespace, run_id, ch=ch)


async def record_procedure_run(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_key: str,
    ok: bool,
    note: str,
    duration_ms: int,
) -> None:
    """One row in the procedure's run ledger. The path is empty and the step
    and token counts zero: a run report knows how the run ended and its wall
    clock, not which steps were visited."""
    await procedure_handlers.handle_procedure_record_run(
        ProcedureRecordRunInput(
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            memory_key=memory_key,
            path=[],
            ok=ok,
            note=note,
            steps_taken=0,
            duration_ms=duration_ms,
        )
    )


async def write_reflection(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    run_id: str,
    memory_key: str,
    value: dict[str, Any],
    tags: list[str],
    confidence: float,
    ttl_seconds: int | None,
    per_item_outcome: PerItemOutcome,
) -> None:
    """The run's `reflection` memory, through the normal memory.set path
    (blacklist, embedding, provenance) under the run's own identity, labelled as a
    memory.set over the wire is (`labelled`), citing the run (`_cited_run`): a lesson
    drawn from restricted items is kept or labelled as the run's other text is, with
    `per_item_outcome`."""
    body = MemorySetInput(
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        run_id=run_id,
        memory_key=memory_key,
        memory_type="reflection",
        value=value,
        tags=tags,
        confidence=confidence,
        source_trace=f"run:{run_id}",
        ttl_seconds=ttl_seconds,
        derived_from_run=await _cited_run(org, namespace, run_id),
        per_item_outcome=per_item_outcome,
    )
    await write_mod.handle_memory_set(body, labelled=True)


async def _cited_run(org: str, namespace: str, run_id: str) -> str:
    """The run a reflection on `run_id` into `namespace` cites (`derived_from_run`): that
    run, when its record is the writer's own and a write may still cite it, so the run's
    reads label the lesson and a run that read nothing declares no Loom source, as a
    memory.set citing it does. '' for a person's write into a namespace that does not
    label people's writes, which no run of theirs labels; for a run whose record is
    another family's, or that has none a write may cite (begun while nothing was
    recorded, or past retention): the request's own reads label the lesson then."""
    p = run_reads.principal(current_auth())
    if p is None:
        return ""
    if p.rule != "bot" and not await namespace_labels.label_person_writes(org, namespace):
        return ""
    begin = await run_reads.citable_begin(org, run_id)
    return run_id if begin is not None and begin.family == p.family else ""


async def link_derived_from(
    *,
    org: str,
    namespace: str,
    from_key: str,
    to_key: str,
    explanation: str,
    confidence: float,
    run_id: str,
) -> None:
    await memory_ops.handle_memory_link(
        MemoryLinkInput(
            org=org,
            namespace=namespace,
            from_key=from_key,
            to_key=to_key,
            relation="derived_from",
            explanation=explanation,
            confidence=confidence,
            run_id=run_id,
        )
    )
