"""The one path of every live leg: reach, in-flight share, breaker, deadline, span and one
audit row each.

`run(legs, deadline, reach)` classifies every leg first (the caller's reach on the leg's
namespace and the operation's audience, the caller's identity, the registration's state),
all reads at once, then starts every admitted leg in the same loop turn, so their starts
differ by less than 50 ms. Each leg then:

- takes a slot of its org's in-flight share in this process (`org_cap`): a leg over the
  share waits in arrival order and reads `skipped: budget` once less than
  `live_leg_min_ms` would be left;
- asks its registration's breaker (`SourceCircuit` per process, its thresholds the
  `live_breaker_*` settings) and reads `unavailable: breaker_open` with the cooldown left
  when it refuses;
- runs under its own deadline, the request's cut less a cancel window for a ClickHouse
  leg, inside a span named after its operation (`live <operation>`, `live search
  <source>`) whose `traceparent` the runner sends upstream;
- counts the items its runner placed outside the registration's scope in
  `withheld.unplaceable`.

One rule (`outcomes.breaker_verdict`) judges every final outcome, returned or raised. A
leg still running at the request's cut reads `cut_off: deadline`, and a cancelled run
cancels its legs. Each leg leaves one `live.leg` audit row (`live.service_run` for Loom's
own legs), holding ids, counts and digests, never a value; the rows of a run go in one
fail-open insert per namespace, awaited through a shield so a late cancel never drops one.
Per-process breakers report their transitions as `live.breaker` audit rows, which
`leg_states` reads across the deployment. Under private work a leg's metric, span and log
lines are dropped, as all of that work's are, and its audit row names only its
registration and operation: its state, reason, counts and time, and its breaker's
transitions, say what a person's own account answered, which no reader of the namespace
may learn.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import secrets
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from server.auth.context import principal_of
from server.core import instances, request_work, tenant_slots
from server.core.background import TaskSet, retrieve_task
from server.core.ch import get_client
from server.core.diagnostics import codes_only
from server.core.logging_config import request_id_var
from server.core.read_envelope import LegState
from server.core.ttl_cache import TtlCache
from server.live.app.reach import LiveReach
from server.live.domain import digests, outcomes
from server.live.domain.model import (
    CANCEL_WAIT_S,
    Engine,
    EngineAnswer,
    Leg,
    LegContext,
    LegFailure,
    LegResult,
    LegStats,
    Registration,
)
from server.live.store import audit_reads
from server.memory.app.provenance import writer_actor
from server.observability import audit, metrics, otel
from server.operations.base import Role
from server.settings import settings
from server.tracker.domain.source_circuit import SourceCircuit

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

log = logging.getLogger(__name__)

# The time a run keeps after its last leg for the audit insert and the caller's
# assembly: every leg is cut this long before the run's deadline.
# not a setting: a share of the caller's deadline
_RESERVE_S = 0.05
# How long legs at the cut get to end by their own deadline before they are cancelled.
# not a setting: a share of the caller's deadline
_UNWIND_S = 0.1
# not a setting: a memory bound; an evicted breaker restarts closed
_BREAKERS_MAX = 4096
_BREAKERS: TtlCache[tuple[str, str], SourceCircuit] = TtlCache(
    math.inf, name="live.breakers", maxsize=_BREAKERS_MAX
)
# Breaker transition rows, and the leg rows of every run (shielded when awaited).
_TASKS = TaskSet()
# The audit actor of a leg run outside any caller's token.
_SYSTEM_ACTOR: Final = "system:live"

# Legs one request may run at once in any process, within the org's cap.
# not a setting: the floor of a request's fan-out, alike on every deployment
ORG_FLOOR: Final = 4


def org_cap() -> int:
    """This process's share of `live_legs_in_flight_per_org`, never below the lower of
    the cap and `ORG_FLOOR`, so up to `ORG_FLOOR` legs of one request never wait for each
    other when the processes outnumber the cap. Its legs past the share wait for its own
    slots."""
    cap = settings.live_legs_in_flight_per_org
    return max(tenant_slots.process_share(cap), min(cap, ORG_FLOOR))


@dataclass(slots=True, eq=False)
class _Waiter:
    org: str
    # Set by `give` once the slot is counted for this waiter.
    granted: asyncio.Future[None]


class _Caps:
    """This process's live legs in flight per org. A leg over its org's share waits for a
    slot in arrival order until `until`, then is refused. One event loop: a slot is
    counted in the step that checks it, so no lock is needed."""

    def __init__(self) -> None:
        self._running: dict[str, int] = {}
        self._waiting: deque[_Waiter] = deque()

    def _fits(self, org: str) -> bool:
        return self._running.get(org, 0) < org_cap()

    def _count(self, org: str) -> None:
        self._running[org] = self._running.get(org, 0) + 1

    async def take(self, org: str, *, until: float) -> bool:
        """A slot for a leg of `org`, waited for until the monotonic instant `until`;
        False when none came."""
        if self._fits(org):
            self._count(org)
            return True
        waiter = _Waiter(org, asyncio.get_running_loop().create_future())
        self._waiting.append(waiter)
        try:
            async with asyncio.timeout_at(until):
                await asyncio.shield(waiter.granted)
            return True
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            if waiter.granted.done():
                self.give(org)  # granted, then cut: hand the slot on
            else:
                self._waiting.remove(waiter)
            raise
        if waiter.granted.done():
            return True  # granted in the turn the wait ended
        self._waiting.remove(waiter)
        return False

    def give(self, org: str) -> None:
        """Free a slot of `org`, then grant every waiter that now fits, oldest first. A
        waiter of a full org never holds back a waiter of another."""
        left = self._running.get(org, 0) - 1
        if left > 0:
            self._running[org] = left
        else:
            self._running.pop(org, None)
        kept: deque[_Waiter] = deque()
        for waiter in self._waiting:
            if self._fits(waiter.org):
                self._count(waiter.org)
                waiter.granted.set_result(None)
            else:
                kept.append(waiter)
        self._waiting = kept


_CAPS = _Caps()


class _ServiceReach(LiveReach):
    """The reach of Loom's own legs: no caller, every namespace."""

    async def admits(self, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        return True

    async def audience_admits(self, namespace: str, audience: Sequence[str]) -> bool | None:
        return True


_SERVICE_REACH: Final = _ServiceReach(org="", subject="", principal="service", headless=True)


def request_reach(auth: AuthInfo | None) -> LiveReach:
    """The reach of the request's caller. A request with no caller, or whose token cannot
    be read, has a reach every leg reads `unavailable: reach_unverified` under. Never
    raises."""
    if auth is None:
        return LiveReach(org="", subject="", principal="", headless=True, unreadable=True)
    try:
        principal = principal_of(auth)
    except Exception as e:  # noqa: BLE001 — a token that cannot be read refuses every leg
        log.warning("live reach: the token could not be read: %s", type(e).__name__)
        return LiveReach(org=auth.org, subject="", principal="", headless=True, unreadable=True)
    return LiveReach(
        org=auth.org,
        subject=auth.subject,
        principal=principal,
        headless=bool(auth.is_service_account and not auth.reads_as_creator),
    )


async def run(legs: Sequence[Leg], deadline: float, reach: LiveReach) -> list[LegResult]:
    """Run `legs` for the caller `reach` names, until the monotonic instant `deadline`.
    The results follow the order of `legs`, and the request's record of live legs
    (`request_legs`) gains them. Raises nothing but the caller's own cancellation, which
    cancels every leg first."""
    return await _run(legs, deadline, reach, event="live.leg")


async def run_service_legs(legs: Sequence[Leg], deadline: float) -> list[LegResult]:
    """`run` for Loom's own legs, under no caller's reach: audited as `live.service_run`,
    and kept out of the request's record, since their results never reach a caller
    unfiltered."""
    return await _run(legs, deadline, _SERVICE_REACH, event="live.service_run")


def not_run(leg: Leg, state: LegState, reason: str) -> LegResult:
    """The result of a leg its caller does not start, such as a source past a fan-out
    limit, built as a run builds a leg's: it takes no slot, asks no breaker and leaves no
    audit row, since it reads nothing."""
    return _ended(leg, time.monotonic(), state, reason)


def request_legs() -> tuple[LegResult, ...]:
    """The live legs this request ran so far, in order; () outside a request."""
    return request_work.live_legs()


async def _run(
    legs: Sequence[Leg], deadline: float, reach: LiveReach, *, event: str
) -> list[LegResult]:
    started = time.monotonic()
    service = reach is _SERVICE_REACH
    audit_rows = functools.partial(
        _audit,
        legs,
        caller_org=reach.org,
        event=event,
        actor=_SYSTEM_ACTOR if service else writer_actor(_SYSTEM_ACTOR),
        request_id=request_id_var.get() or "",
        private=codes_only(),
    )
    # Every classification reads at once, and before any leg starts.
    early = await asyncio.gather(*(_classify(leg, reach, started) for leg in legs))
    # No await between creations: every leg starts in this loop turn.
    tasks = {
        i: asyncio.create_task(_one(i, leg, deadline, reach, started), name=f"live.leg.{i}")
        for i, leg in enumerate(legs)
        if early[i] is None
    }
    done: set[asyncio.Task[LegResult]] = set()
    if tasks:
        try:
            done, pending = await asyncio.wait(
                tasks.values(), timeout=max(0.0, deadline - _RESERVE_S - time.monotonic())
            )
            if pending:  # a leg cut at the request's cut ends by its own deadline
                ended, pending = await asyncio.wait(pending, timeout=_UNWIND_S)
                done |= ended
        except asyncio.CancelledError:
            # The caller ended first: `wait` cancels none of the legs, so each is cut here.
            for task in tasks.values():
                task.cancel()
                task.add_done_callback(retrieve_task)
            cut = [
                r if r is not None else _cut(legs[i], tasks[i], started)
                for i, r in enumerate(early)
            ]
            _TASKS.spawn(audit_rows(cut), name=f"{event}.audit")
            raise
        for task in pending:  # a runner that ignores its deadline
            task.cancel()
            task.add_done_callback(retrieve_task)
    finished: list[LegResult] = []
    for i, r in enumerate(early):
        if r is None:
            task = tasks[i]
            r = task.result() if task in done else _ended(legs[i], started, "cut_off", "deadline")
        finished.append(r)
    if not service:
        request_work.note_live_legs(finished)
    for r in finished:
        metrics.record_live_leg(
            kind=r.engine,
            state=r.state,
            reason=outcomes.metric_reason(r.reason),
            seconds=(r.stats.elapsed_ms if r.stats else 0) / 1000,
        )
    await asyncio.shield(_TASKS.spawn(audit_rows(finished), name=f"{event}.audit"))
    return finished


async def _classify(leg: Leg, reach: LiveReach, started: float) -> LegResult | None:
    """The result of a leg that must not start, or None for one that may. Never raises:
    a reach that could not be read refuses the leg."""
    reg = leg.registration
    if reach is not _SERVICE_REACH and reg.org != reach.org and not reach.unreadable:
        return _ended(leg, started, "not_found", None)
    admitted = await reach.admits(reg.namespace)
    if admitted and leg.operation is not None and leg.operation.audience:
        admitted = await reach.audience_admits(reg.namespace, leg.operation.audience)
    if admitted is None:
        return _ended(leg, started, "unavailable", "reach_unverified")
    if not admitted:
        return _ended(leg, started, "not_found", None)
    if reach.headless and reg.credential_mode in ("connected", "obo"):
        return _ended(leg, started, "skipped", "identity")
    if reg.state != "ready":
        return _ended(leg, started, "unavailable", "registration_refused")
    return None


async def _one(
    index: int, leg: Leg, deadline: float, reach: LiveReach, started: float
) -> LegResult:
    """One admitted leg: its slot, breaker, deadline, span and runner."""
    reg = leg.registration
    min_s = settings.live_leg_min_ms / 1000
    cut = deadline - _RESERVE_S
    # A wait for a slot is a wait on the org's other upstream calls, which the request's
    # latency budget leaves out as it does the calls themselves.
    with request_work.provider_wait():
        taken = await _CAPS.take(reg.org, until=cut - min_s)
    if not taken:
        return _ended(leg, started, "skipped", "budget")
    try:
        breaker = _breaker(reg)
        if not breaker.allow():
            cooldown = breaker.retry_after_s()
            return _ended(leg, started, "unavailable", "breaker_open", retry_after_s=cooldown)
        now = time.monotonic()
        if cut - now < min_s:
            breaker.release()
            return _ended(leg, started, "cut_off", "deadline")
        # A ClickHouse runner stops its statement this long before the cut, to cancel it.
        window = min(CANCEL_WAIT_S, (cut - now) / 2) if reg.engine == "clickhouse" else 0.0
        leg_deadline = min(now + reg.limits.max_execution_s, cut - window)
        request_deadline = min(leg_deadline + window, cut)
        name = f"live {leg.operation.id}" if leg.operation else f"live search {reg.source_name}"
        attrs = {"loom.live.engine": reg.engine, "loom.live.registration": reg.source_id}
        with otel.traced(name, **attrs) as span:
            ctx = LegContext(
                org=reg.org,
                request_id=request_id_var.get() or "svc",
                index=index,
                deadline=leg_deadline,
                request_deadline=request_deadline,
                principal=reach.principal,
                traceparent=_traceparent() if span is not None and span.is_recording() else "",
                nonce=secrets.token_hex(4),
            )
            answer, state, reason, retry, detail = await _attempt(leg, ctx, breaker)
            if span is not None:
                span.set_attribute("loom.live.outcome", state)
        return _ended(
            leg, started, state, reason, answer=answer, retry_after_s=retry, detail=detail, ran=True
        )
    finally:
        _CAPS.give(reg.org)


async def _attempt(
    leg: Leg, ctx: LegContext, breaker: SourceCircuit
) -> tuple[EngineAnswer | None, LegState, str | None, float | None, dict[str, str]]:
    """Run the leg's runner once under its deadline and judge the outcome for the
    breaker. The outcome as (answer, state, reason, retry_after_s, detail)."""
    answer: EngineAnswer | None = None
    retry: float | None = None
    detail: dict[str, str] = {}
    try:
        # A wait on an upstream extends the request's latency budget, as a provider's does.
        with request_work.provider_wait():
            async with asyncio.timeout_at(ctx.request_deadline):
                answer = await leg.runner(leg, ctx)
    except asyncio.CancelledError:  # cut from outside: no verdict on the upstream
        breaker.release()
        raise
    except LegFailure as f:
        state, reason, retry, detail = f.state, f.reason, f.retry_after_s, dict(f.detail)
        verdict = (
            "none"
            if f.breaker is False
            else outcomes.breaker_verdict(state, reason, detail.get("class", ""))
        )
    except TimeoutError:
        state, reason, verdict = "cut_off", "deadline", "fail"
    except Exception as e:  # noqa: BLE001 — one leg's failure is its own outcome, never the request's
        state, reason, verdict = "unavailable", "upstream_error", "fail"
        log.warning("live leg %s failed: %s", leg.registration.source_id, type(e).__name__)
    else:
        state, reason, detail = answer.state, answer.reason, dict(answer.detail)
        verdict = outcomes.breaker_verdict(state, reason, detail.get("class", ""))
    if verdict == "fail":
        breaker.record(False)
    elif verdict == "ok":
        breaker.record(True)
    else:
        breaker.release()
    return answer, state, reason, retry, detail


def _traceparent() -> str:
    """The W3C `traceparent` of the current span."""
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent", "")


def _ended(
    leg: Leg,
    started: float,
    state: LegState,
    reason: str | None,
    *,
    answer: EngineAnswer | None = None,
    retry_after_s: float | None = None,
    detail: dict[str, str] | None = None,
    ran: bool = False,
) -> LegResult:
    """The leg's result in `state`, with what `answer` returned when the runner answered.
    A runner that ran and reported no count made one upstream call."""
    reg = leg.registration
    op = leg.operation
    if op is not None:
        operation_id, digest = op.id, digests.op_digest(op.id, leg.params)
    elif leg.statement is not None:
        operation_id, digest = "adhoc", digests.statement_digest(leg.statement)
    else:
        operation_id, digest = "", ""
    elapsed_ms = int((time.monotonic() - started) * 1000)
    reported = answer.stats if answer is not None else None
    stats = (
        replace(reported, elapsed_ms=elapsed_ms)
        if reported is not None
        else LegStats(elapsed_ms=elapsed_ms, upstream_calls=int(ran))
    )
    items = answer.items if answer is not None else ()
    table = answer.table if answer is not None else None
    unplaceable = answer.unplaceable if answer is not None else 0
    return LegResult(
        id=leg.id,
        namespace=reg.namespace,
        registration_id=reg.source_id,
        source_name=reg.source_name,
        engine=reg.engine,
        operation_id=operation_id,
        credential_mode=reg.credential_mode,
        state=state,
        reason=reason,
        rows=len(table.rows) if table is not None else len(items),
        bytes=answer.bytes if answer is not None else 0,
        locators=tuple(item.locator for item in items if item.locator),
        params_digest=digests.params_digest(leg.params),
        digest=digest,
        retry_after_s=retry_after_s,
        table=table,
        items=items,
        withheld={"unplaceable": unplaceable} if unplaceable > 0 else {},
        stats=stats,
        detail=detail or {},
    )


def _cut(leg: Leg, task: asyncio.Task[LegResult], started: float) -> LegResult:
    """A leg's result when its run was cancelled: what it answered if it had finished,
    else `cut_off: deadline`."""
    if task.done() and not task.cancelled() and task.exception() is None:
        return task.result()
    return _ended(leg, started, "cut_off", "deadline")


# The subject fields that name a leg's registration, or an operation of its spec.
_REGISTRATION_FIELDS: Final = (
    "source_id",
    "source_name",
    "engine",
    "credential_mode",
    "operation_id",
    "digest",
)


def _subject(r: LegResult, *, private: bool) -> dict[str, Any]:
    """A leg's audit subject: ids, counts and digests, never a value, a parameter or a
    query. A leg run under private work keeps only the fields that name its registration
    and operation, and `private`: its outcome and work figures say what a person's own
    account answered, which no reader of the row may learn."""
    named = {
        "source_id": r.registration_id,
        "source_name": r.source_name,
        "engine": r.engine,
        "credential_mode": r.credential_mode,
        "operation_id": r.operation_id,
        "digest": r.digest,
    }
    if private:
        return {**named, "private": True}
    stats = r.stats
    return {
        **named,
        "params_digest": r.params_digest,
        "state": r.state,
        "reason": r.reason or "",
        "rows": r.rows,
        "bytes": r.bytes,
        "rows_read": stats.rows_read if stats else None,
        "bytes_read": stats.bytes_read if stats else None,
        "remote_query_id": stats.remote_query_id if stats else "",
        "elapsed_ms": stats.elapsed_ms if stats else 0,
        "from_cache": r.from_cache,
    }


async def _audit(
    legs: Sequence[Leg],
    results: Sequence[LegResult],
    caller_org: str,
    *,
    event: str,
    actor: str,
    request_id: str,
    private: bool,
) -> None:
    """One audit row per leg, one fail-open insert per (org, namespace), all at once. A
    row goes to `caller_org`, or to the registration's org for a run without one (""). The
    row of a leg on another org's registration goes to `caller_org` under no namespace and
    names none of the registration, so that org never learns of the call and the caller's
    log never holds its names. The rows of a `private` run hold no outcome or work
    figure (`_subject`)."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for leg, r in zip(legs, results, strict=True):
        subject = _subject(r, private=private)
        scope = (leg.registration.org, r.namespace)
        if caller_org and caller_org != scope[0]:
            scope = (caller_org, "")
            subject.update(dict.fromkeys(_REGISTRATION_FIELDS, ""))
        groups.setdefault(scope, []).append(subject)
    await asyncio.gather(
        *(
            _emit(event, org, namespace, actor, subjects, request_id)
            for (org, namespace), subjects in groups.items()
        )
    )


async def _emit(
    event: str,
    org: str,
    namespace: str,
    actor: str,
    subjects: list[dict[str, Any]],
    request_id: str = "",
) -> None:
    """The broker's one audit write: fail open, answered once ClickHouse queued the
    rows."""
    await audit.emit_many(
        event,
        org=org,
        namespace=namespace,
        actor=actor,
        subjects=subjects,
        request_id=request_id,
        wait=False,
    )


def _breaker(reg: Registration) -> SourceCircuit:
    """The registration's breaker in this process. Its transitions are reported under
    `reg` as the latest leg names it, so a renamed or moved source is audited under its
    current name and namespace."""
    key = (reg.org, reg.source_id)
    breaker = _BREAKERS.get(key)
    if breaker is None:
        breaker = SourceCircuit(name=f"live/{reg.source_id}", thresholds=_thresholds)
        _BREAKERS.put(key, breaker)
    breaker.on_change = functools.partial(_breaker_changed, reg)
    return breaker


def _thresholds() -> tuple[int, float]:
    return settings.live_breaker_failures, settings.live_breaker_cooldown_s


def _breaker_changed(reg: Registration, old: str, new: str) -> None:
    """A breaker's transition, outside private work: written as a `live.breaker` audit
    row, which `leg_states` reads across the deployment, counted and logged. A transition
    under private work leaves no record, since it says whether a person's own account
    answers."""
    metrics.record_live_breaker_transition(kind=reg.engine, state=new.lower())
    log.info("live breaker %s: %s -> %s", reg.source_id, old.lower(), new.lower())
    if codes_only():
        return
    subject = {
        "source_id": reg.source_id,
        "source_name": reg.source_name,
        "engine": reg.engine,
        "from": old.lower(),
        "to": new.lower(),
    }
    row = _emit("live.breaker", reg.org, reg.namespace, _SYSTEM_ACTOR, [subject])
    _TASKS.spawn(row, name="live.breaker.audit")


@dataclass(frozen=True)
class LiveLegState:
    """A registration's live legs across the deployment, from their audit rows."""

    namespace: str
    source_name: str
    engine: Engine
    # Open when any live process's last transition opened it, half open when any is
    # probing, closed otherwise.
    breaker: Literal["closed", "open", "half_open"]
    # The earliest open transition among live processes.
    opened_at: datetime | None
    # "<state>" or "<state>:<reason>" -> legs over the last day.
    outcomes_24h: dict[str, int]
    # Per process, not served.
    in_flight: int | None
    org_cap: int


async def leg_states(org: str, namespaces: Sequence[str] | None) -> list[LiveLegState]:
    """Each registration's live legs in `namespaces` of `org` (None: every namespace),
    from the `live.leg` and `live.breaker` audit rows of live processes. An unreadable
    audit or instance read raises: a state is never answered closed unread."""
    if namespaces is not None and not namespaces:
        return []
    ns = list(namespaces) if namespaces is not None else None
    outcome_rows, head_rows, live = await asyncio.gather(
        audit_reads.outcomes_24h(org, ns),
        audit_reads.breaker_heads(org, ns),
        instances.read_live(get_client()),
    )
    alive = {f"{row['host']}:{row['pid']}" for row in live}
    found: dict[tuple[str, str], dict[str, Any]] = {}

    def entry(row: dict[str, Any]) -> dict[str, Any]:
        return found.setdefault(
            (row["namespace"], row["source_id"]),
            {"name": row["source_name"], "engine": row["engine"], "outcomes": {}, "heads": []},
        )

    for row in outcome_rows:
        entry(row)["outcomes"][row["outcome"]] = int(row["n"])
    for row in head_rows:
        if row["instance"] in alive:
            entry(row)["heads"].append((row["state"], row["at"]))
    cap = settings.live_legs_in_flight_per_org
    return [
        LiveLegState(
            namespace=namespace,
            source_name=e["name"],
            engine=e["engine"],
            breaker=_replica_breaker([state for state, _ in e["heads"]]),
            opened_at=min((at for state, at in e["heads"] if state == "open"), default=None),
            outcomes_24h=e["outcomes"],
            in_flight=None,
            org_cap=cap,
        )
        for (namespace, _), e in sorted(found.items(), key=lambda kv: (kv[0][0], kv[1]["name"]))
    ]


def _replica_breaker(states: Sequence[str]) -> Literal["closed", "open", "half_open"]:
    if "open" in states:
        return "open"
    if "half_open" in states:
        return "half_open"
    return "closed"
