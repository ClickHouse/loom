"""WorkerSupervisor — restart-with-backoff for background loops.

A crashed worker stays alive across pass failures instead of dying
silently:

  - Each supervised worker runs in a wrapper that catches exceptions,
    records the failure in `WorkerStatusRegistry`, and sleeps for an
    exponentially-backed-off interval before retrying its pass.
  - After `alert_threshold` consecutive failures, the supervisor logs
    an ERROR and marks the worker `degraded` in the status registry —
    operators see it on `/v1/admin/workers.status` immediately, not
    after the K8s liveness probe finally restarts the pod.
  - Graceful shutdown drains the supervisor: each task is cancelled,
    given a chance to finish its current pass, then awaited with a
    bounded timeout before exit.

The pass function (`WorkerSpec.pass_callable`) is the only thing the
worker module has to provide. The supervisor owns the loop, the
backoff, the failure tracking, and the lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
import time
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.core.ch import query_tag
from server.core.model_work_gate import get_model_work_gate
from server.core.retirement import ProcessStopping, get_gate
from server.observability.traffic_class import bind_background
from server.settings import settings
from server.workers import leader, loop_hold, pass_context, status_store
from server.workers.pass_waits import pass_waits
from server.workers.registry import (
    FIRST_PASS_DUE_TIMEOUT_SECONDS,
    WorkerSpec,
    enabled_workers,
    held_for_llm,
)
from server.workers.status import get_registry, public_counts_of, set_worker_identity

log = logging.getLogger(__name__)


# Failed passes in a row at which a worker is alerting (logged at ERROR, listed by
# ops.incidents).
ALERT_THRESHOLD = 3
# The document sync worker (`source_sync.WORKER`), whose passes publish the sources'
# freshness: a process that stops running it stops exporting that too.
SOURCE_SYNC_WORKER = "knowledge_source_sync"
# The decision mining worker (`decision_mining.WORKER`), whose passes publish the chat
# documents held back for their channel's notice.
DECISION_MINING_WORKER = "decision_mining"
# The governance journal drainer (`governance_journal_drainer.WORKER`), whose drain state
# holds only while its workers run: another process may drain once they stop.
JOURNAL_DRAINER = "governance_journal_drainer"


@dataclass
class _FailureStreaks:
    """Private retry control never advances the ordinary diagnostic streak."""

    ordinary: int = 0
    private: int = 0

    def completed(self, ctx: pass_context.PassContext) -> int:
        self.private = (self.private + 1 if ctx.count else 0) if ctx.private_work else 0
        return self.private if ctx.private_work else self.ordinary

    def failed(self, ctx: pass_context.PassContext) -> int:
        if ctx.private_work:
            self.private += 1
            return self.private
        self.private = 0
        self.ordinary += 1
        return self.ordinary


# How long before its deadline a pass logs where it waits (`_bounded_pass`).
# not a setting: close enough to the cut that the chains are the ones it is cancelled in
_WAITS_LEAD_S = 1.0


def _log_waits(ctx: pass_context.PassContext, supervisor_task: asyncio.Task[Any] | None) -> None:
    """Log where the tasks still running for the pass `ctx` wait, one line per distinct
    await chain, at WARNING: the pass may still finish in time, and the deadline's own
    line is the ERROR. A private pass logs nothing: its work stays out of shared
    diagnostics."""
    if ctx.private_work:
        return
    lines, more = pass_waits(ctx, supervisor_task)
    for line in lines:
        log.warning("%s: pass near its deadline waits in %s", ctx.worker, line)
    if more:
        log.warning("%s: pass near its deadline waits in %d more chains", ctx.worker, more)


def _arm_deadline(spec: WorkerSpec, ctx: pass_context.PassContext) -> float:
    """The admitted pass's deadline, read from the live settings: a runtime update reaches
    the next pass, not this one. The git timeout it is priced at is the one the pass's
    checkout steps run under (`pass_context.git_fetch_timeout_s`)."""
    ctx.git_fetch_timeout_s = float(settings.code_git_fetch_timeout_s)
    deadline = spec.deadline_seconds(ctx.git_fetch_timeout_s)
    ctx.deadline_at = time.monotonic() + deadline
    return deadline


async def _bounded_pass(spec: WorkerSpec, ctx: pass_context.PassContext, deadline: float) -> None:
    """Run the pass under `deadline` (TimeoutError past it). A pass still running a second
    before the deadline logs where each of its tasks waits."""
    waits = None
    if deadline > _WAITS_LEAD_S:
        waits = asyncio.get_running_loop().call_later(
            deadline - _WAITS_LEAD_S, _log_waits, ctx, asyncio.current_task()
        )
    try:
        async with asyncio.timeout(deadline):
            await spec.pass_callable()
    finally:
        if waits is not None:
            waits.cancel()


def _record_cancelled(
    spec: WorkerSpec,
    started: float,
    ctx: pass_context.PassContext,
    state: LoopState,
    failures: _FailureStreaks,
) -> float:
    """Record a pass a stop cut before it finished, and give the wait its row records.

    A stop that finds the workers lease's renewals current (a hand-over, a shutdown whose
    renewals were current when the lease loop ended) is not one a hold of the event loop
    caused, nor is any stop in a workers child, whose passes cannot hold its parent's loop
    (`leader.lease_lapsed`), and a sharded pass stops only when its pod stands aside: such a
    cut records no wait and runs again at once after a restart, a rerun included. When a
    lapse cuts a pass:

    - one whose own hold of the loop (`loop_hold`) ended within the loss window
      (`lose_after`, T/2) before the lapse was judged (the cut, or on a shutdown the end of
      the lease loop) can have lapsed the lease itself. It is recorded as a failed pass,
      `LoopHeld`, that counts in its streak and waits as a pass cut at its deadline does, at
      least its interval, so it lapses the lease once a run;
    - a rerun records its interval when a hold may have come within that window
      (`loop_hold.may_have_held`), so a holder no cut pass is named for cuts each other
      pass at most twice a run;
    - any other records no wait."""
    # The window reaches back from where the lapse was judged, not from this cut.
    window = leader.lease_config(int(settings.supervisor_lease_ttl_s)).lose_after
    window += leader.since_lapse_judged()
    lapsed = not ctx.sharded and leader.lease_lapsed()
    held = loop_hold.hold_before_cut(ctx, window) if lapsed else None
    if held is not None:
        wait = _count_failure(spec, held, ctx, failures)
    elif lapsed and state.trigger == "rerun" and loop_hold.may_have_held(window):
        wait = float(spec.interval_seconds)
    else:
        wait = 0.0
    _record_status_row(
        spec.name,
        started=started,
        success=False,
        error=held,
        partial=ctx,
        spec=spec,
        state=state,
        streak=failures.ordinary,
        cancelled=held is None,
        next_wait=wait,
    )
    if held is not None:
        _report_failure(spec, held, ctx, started, 0.0, failures.ordinary)
    return wait


def _count_failure(
    spec: WorkerSpec, exc: Exception, ctx: pass_context.PassContext, failures: _FailureStreaks
) -> float:
    """Count a failed pass in its streak, and return the wait after it: the backoff of 1,
    2, 4 … s, capped, or longer (`failure_hold_seconds`)."""
    streak = failures.failed(ctx)
    backoff = min(
        settings.worker_backoff_cap_s, settings.worker_backoff_base_s * (2 ** (streak - 1))
    )
    return failure_hold_seconds(spec, exc, backoff)


def _report_failure(
    spec: WorkerSpec, exc: Exception, ctx: Any, started: float, deadline: float, streak: int
) -> None:
    """Publish and log a failed pass: the streak and partial gauges, the error, and
    the DEGRADED line once the streak reaches the alert threshold."""
    if ctx.private_work:
        log.warning("%s: SYNC_FAILED", spec.name)
        return
    # The DEGRADED line below is a log; this is the alertable form.
    _publish_streak(spec.name, _exported_streak(spec, streak))
    _publish_partial(spec.name, ctx.count)
    duration_ms = int((time.monotonic() - started) * 1000)
    if isinstance(exc, TimeoutError):
        log.error(
            "%s: pass exceeded its deadline of %.0fs and was cancelled "
            "(consecutive_failures=%d, duration_ms=%d)",
            spec.name,
            deadline,
            streak,
            duration_ms,
        )
    elif isinstance(exc, loop_hold.LoopHeld):
        # Recorded where a stop cut the pass: there is no traceback of its own to log.
        log.error(
            "%s: %s (consecutive_failures=%d, duration_ms=%d)",
            spec.name,
            exc,
            streak,
            duration_ms,
        )
    else:
        log.exception(
            "%s: pass failed (consecutive_failures=%d, duration_ms=%d)",
            spec.name,
            streak,
            duration_ms,
        )
    if streak >= ALERT_THRESHOLD:
        log.error(
            "%s: DEGRADED — %d consecutive failures. Check upstream "
            "(ClickHouse, Langfuse, external API) and operator dashboard.",
            spec.name,
            streak,
        )


class WorkerSupervisor:
    """Spawns one supervised task per worker spec; manages shutdown."""

    def __init__(self) -> None:
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = asyncio.Event()
        self._workers: list[WorkerSpec] = []

    def start_all(self, *, sharded_only: bool = False) -> None:
        """Boot all enabled workers, or with `sharded_only` the sharded ones alone (a
        workers pod that does not lead, `leader.runs_shards()`). A worker whose task still
        runs is not started a second time. Only a sharded worker on a workers pod can be one,
        started before the pod took the lease (`boot.start_sharded_workers`) or kept across a
        lost one (`stop_all(keep_sharded=True)`), and it runs on: `stop_all` returns once
        every task it stopped has ended."""
        self._tasks = [t for t in self._tasks if not t.done()]
        running = {t.get_name() for t in self._tasks}
        # A supervisor stopped by a lost lease starts again when it is regained.
        self._stopping.clear()

        workers = enabled_workers()
        if sharded_only:
            workers = [spec for spec in workers if _runs_sharded(spec)]
        self._workers = workers
        if not self._workers:
            log.info("WorkerSupervisor: no workers enabled")
            return

        log.info(
            "WorkerSupervisor: starting %d workers — %s",
            len(self._workers),
            [w.name for w in self._workers],
        )
        for spec in self._workers:
            if _task_name(spec) not in running:
                self._spawn(spec)

    def _spawn(self, spec: WorkerSpec) -> None:
        # Seed the gauges at 0 for every supervised worker so "no series"
        # means "not supervised", never "has not failed yet".
        _publish_streak(spec.name, 0)
        _publish_partial(spec.name, 0)
        task = asyncio.create_task(self._supervise_as_background(spec), name=_task_name(spec))
        get_gate().track(task)
        self._tasks.append(task)

    async def stop_all(self, drain_timeout_s: float = 10.0, *, keep_sharded: bool = False) -> None:
        """Cancel every supervised task and wait until each has ended; with `keep_sharded`
        (a lost lease on a workers pod) the sharded workers run on.

        A cancelled worker's `asyncio.CancelledError` bubbles through its loop, which queues
        the cut pass's row on the way out, and the queue is flushed before this returns, so
        a start after it reads that row. A pass that ignores cancellation holds the wait:
        past `drain_timeout_s` the tasks are cancelled again, and a warning is logged once
        they have ended.
        """
        kept = {_task_name(s) for s in self._workers if keep_sharded and _runs_sharded(s)}
        stopping = [t for t in self._tasks if t.get_name() not in kept]
        if not stopping:
            return
        if not kept:
            self._stopping.set()
        log.info("WorkerSupervisor: cancelling %d workers", len(stopping))
        for t in stopping:
            t.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(*stopping, return_exceptions=True),
                timeout=drain_timeout_s,
            )
        except TimeoutError:
            # Raised once every task has ended: `wait_for` waits out the gather it cancels.
            log.warning("WorkerSupervisor: the workers took over %ss to drain", drain_timeout_s)
        # A process that lost the lease runs no more passes, so it stops exporting a
        # streak, a tier sweep, a shipped-index backlog or a count of unsafe live sources
        # the new holder's passes would never clear. A workers pod keeps its sharded
        # passes, and so their streaks, its sweeps and its backlog; the live source check
        # is never sharded.
        from server.observability import metrics, metrics_gauges

        for spec in self._workers:
            if _task_name(spec) not in kept:
                _publish_streak(spec.name, 0)
                # Its success age would grow here and fire beside the new holder's.
                metrics_gauges.clear_worker_success(spec.name)
                if spec.name == SOURCE_SYNC_WORKER:
                    # The snapshot holds absolute deadlines: left in place, every source
                    # would read behind within one bound.
                    metrics_gauges.clear_source_freshness()
                    # Its held sources would count beside the new holder's.
                    metrics.set_tier_held(0)
                elif spec.name == DECISION_MINING_WORKER:
                    # Its held documents would count beside the new holder's.
                    metrics.clear_mining_held()
                elif spec.name == JOURNAL_DRAINER:
                    # Its readings would stand for the new holder's, and its first pass once
                    # the workers start here again would skip the take-over.
                    from server.workers import governance_journal_drainer

                    governance_journal_drainer.forget()
        metrics.clear_live_registration_gauges()
        if not kept:
            metrics_gauges.clear_code_tier_sweeps()
            metrics_gauges.clear_code_paths_apply_backlog()
        # The last pass of a stopping colour reaches the store.
        await status_store.drain()
        # Drop the ended tasks; the sharded workers a workers pod keeps run on.
        self._tasks = [t for t in self._tasks if not t.done()]

    def publish_llm_holds(self) -> None:
        """Publish a zero failure streak, and stop exporting the success age
        (`_hold_success`), for each supervised worker held for an LLM (`held_for_llm`). A
        configuration applied at runtime calls it, since a held worker in a wait publishes
        nothing of its own."""
        for spec in self._workers:
            if held_for_llm(spec.needs_llm):
                _publish_streak(spec.name, 0)
                _hold_success(spec)

    def status(self) -> list[dict[str, object]]:
        """Snapshot for `/v1/admin/workers.status`. Reads from the existing
        WorkerStatusRegistry to avoid duplicating state."""
        reg = get_registry()
        snap = reg.snapshot()
        return [
            {
                "name": spec.name,
                "interval_seconds": spec.interval_seconds,
                "max_pass_seconds": spec.deadline_seconds(),
                # Only the specs that have one; every other
                # worker's snapshot is unchanged.
                **(
                    {"idle_interval_seconds": spec.idle_interval_seconds}
                    if spec.idle_interval_seconds
                    else {}
                ),
                "task_alive": any(
                    t.get_name().endswith(f":{spec.name}") and not t.done() for t in self._tasks
                ),
                **snap.get(spec.name, {}),
            }
            for spec in self._workers
        ]

    # ------------------------------------------------------------------

    async def _supervise_as_background(self, spec: WorkerSpec) -> None:
        """The worker's task runs as `background` —
        every read a pass issues carries the class's ClickHouse settings
        (lower priority, capped threads, cache-bypass), never the unclassified
        base bucket, which competes with production reads on equal terms. Bound
        here, in the task, so a direct `_supervise` call (a test) binds nothing."""
        bind_background(f"worker:{spec.name}")
        await self._supervise(spec)

    async def _supervise(self, spec: WorkerSpec) -> None:
        """One supervised worker loop: run the pass, sleep, repeat. On failure,
        sleep a backed-off duration and reset the backoff on the next success."""
        failures = _FailureStreaks()
        # Each supervised loop is its own task, so this ContextVar write is
        # scoped to the worker: every llm.*/embed.* span the pass creates
        # carries loom.operation=worker.<name> (per-repo code adds org/ns).
        set_worker_identity(spec.name)
        deadline = spec.deadline_seconds()  # refreshed at each pass's admission
        boot_wait, state = await _begin_loop(spec)
        if boot_wait > 0:
            await self._sleep_or_drain(boot_wait)

        while not self._stopping.is_set():
            if (held := _hold_back(spec)) is not None:
                await self._sleep_or_drain(held)
                continue
            started = time.monotonic()
            # A pass is a paid operation like a request. The
            # accumulator bound here is what the pass's LLM / embedder calls
            # report into; it is drained into one ledger row afterwards.
            acc = _begin_pass_accounting()
            # Legs that fail and continue note it here.
            ctx = pass_context.begin(
                spec.name, resume_cursor=state.cursor, sharded=_runs_sharded(spec)
            )
            # True only while the pass itself is awaited, so a
            # stop that lands in the interval sleep writes no `cancelled` row
            # — a row is what a pass did, and no pass was running.
            in_pass = False
            try:
                # A pass past its deadline is cancelled and counted as a
                # failure (TimeoutError).
                async with get_gate().admit(), get_model_work_gate().admit(wait=True):
                    # Read again once admitted: the configuration applied while the
                    # worker waited at a closed model-work gate may set
                    # LOOM_LLM_PROVIDER=none, and then no pass runs.
                    if held_for_llm(spec.needs_llm):
                        # Nothing ran, so nothing is recorded; the loop top waits the
                        # held wait with both gates left, so it holds no admission.
                        continue
                    # Maintenance waiting consumes neither the pass deadline
                    # nor its duration/accounting. An admitted pass finishes
                    # normally; changing models never cancels it mid-write.
                    started = time.monotonic()
                    in_pass = True
                    deadline = _arm_deadline(spec, ctx)
                    await _bounded_pass(spec, ctx, deadline)
                in_pass = False
                wait = _after_pass(spec, acc, ctx, state, started=started, failures=failures)
                # A pass that ended held for an LLM waits the held wait instead; its row
                # keeps the wait it chose, since a held worker reads no last pass at start.
                await self._sleep_or_drain(_wait_after_pass(spec, wait))
            except ProcessStopping:
                return
            except pass_context.PassStopped:
                # The pass saw a stop or a stale lease between batches. Recorded
                # like a cancel, and waits what its row records; the loop top then waits
                # until the lease is fresh.
                log.warning("%s: pass stopped (lease not fresh); no further writes", spec.name)
                wait = _record_cancelled(spec, started, ctx, state, failures)
                if wait > 0:
                    await self._sleep_or_drain(_wait_after_pass(spec, wait))
            except asyncio.CancelledError:
                log.info("%s: cancelled, exiting supervised loop", spec.name)
                # The store says the colour stopped mid-pass.
                # Only when it did — a stop during the interval sleep would
                # write a `cancelled` row that repeats the previous pass's
                # counts with the sleep as its duration.
                if in_pass:
                    _record_cancelled(spec, started, ctx, state, failures)
                raise
            except Exception as exc:  # noqa: BLE001 — a failed pass must not end the loop
                # A pass cut at its deadline, or any failed pass of a worker whose interval
                # is longer than its deadline, waits the interval — a 1 s backoff would
                # re-run a weekly pass from its first namespace every few minutes.
                wait = _count_failure(spec, exc, ctx, failures)
                _finish_pass(
                    spec.name,
                    acc,
                    started=started,
                    success=False,
                    error_code=type(exc).__name__,
                    error=exc,
                    partial=ctx,
                    spec=spec,
                    state=state,
                    streak=failures.ordinary,
                    deadline=deadline if isinstance(exc, TimeoutError) else 0.0,
                    next_wait=wait,
                )
                _report_failure(spec, exc, ctx, started, deadline, failures.ordinary)
                # One that failed held for an LLM waits the held wait; its failure still counts.
                await self._sleep_or_drain(_wait_after_pass(spec, wait))
            finally:
                # Work of this pass still running (a thread, a cut at the
                # deadline) stops at its next check_stop().
                ctx.stopped.set()
                pass_context.clear()

    async def _sleep_or_drain(self, seconds: float) -> None:
        """Sleep but wake immediately when stop_all() is called."""
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)
        except TimeoutError:
            pass  # normal — interval elapsed without a stop signal


def _task_name(spec: WorkerSpec) -> str:
    return f"loom-worker:{spec.name}"


_STALE_LEASE_RECHECK_SECONDS = 1.0
# The longest a `needs_llm` worker waits under LOOM_LLM_PROVIDER=none before it reads the
# setting again: a weekly worker would otherwise start up to a week after an LLM comes
# into force.
# not a setting: a look reads no statement, so a shorter wait costs nothing worth tuning
_LLM_DISABLED_RECHECK_SECONDS = 60.0
# The shortest such wait: some interval settings have no lower bound, and a wait of 0
# would look again without pause, a busy loop for as long as none holds.
# not a setting: it only keeps the wait above zero, and a minute bounds it from above
_LLM_DISABLED_RECHECK_MIN_SECONDS = 1.0


def _runs_sharded(spec: WorkerSpec) -> bool:
    """A sharded worker on a workers pod: it runs whether or not this process leads."""
    return leader.runs_shards() and spec.sharded


def _hold_back(spec: WorkerSpec) -> float | None:
    """How long to wait before looking again when no pass may start now, else None: a
    holder that missed its renewals starts nothing until it renews, and a `needs_llm`
    worker starts no pass while LOOM_LLM_PROVIDER=none, so an LLM put in force at runtime
    starts it within a minute (`_llm_recheck_seconds`). A held worker exports no success
    age, and its first look once the hold ends starts one (`_resume_success`)."""
    if not _lease_fresh(spec):
        return _STALE_LEASE_RECHECK_SECONDS
    if held_for_llm(spec.needs_llm):
        _hold_success(spec)
        return _llm_recheck_seconds(spec)
    if spec.needs_llm:  # only such a worker can be here exporting no age
        _resume_success(spec)
    return None


def _exported_streak(spec: WorkerSpec, streak: int) -> int:
    """The failure streak an ended pass of `spec` publishes: `streak`, else 0 once the
    worker is held for an LLM (`held_for_llm`). A pass admitted before
    LOOM_LLM_PROVIDER=none took effect (a reset that keeps the embedding applies it with no
    drain) may end after it."""
    return 0 if held_for_llm(spec.needs_llm) else streak


def _wait_after_pass(spec: WorkerSpec, wait: float) -> float:
    """How long an ended pass of `spec` holds the loop: `wait`, else the held wait
    (`_llm_recheck_seconds`) once the worker is held for an LLM, so its interval or
    failure hold does not delay an LLM configured meanwhile."""
    return _llm_recheck_seconds(spec) if held_for_llm(spec.needs_llm) else wait


def _llm_recheck_seconds(spec: WorkerSpec) -> float:
    """The wait between a held worker's looks at the setting: its idle interval, else its
    interval, a second at least and a minute at most."""
    interval = spec.idle_interval_seconds or spec.interval_seconds
    return max(_LLM_DISABLED_RECHECK_MIN_SECONDS, min(interval, _LLM_DISABLED_RECHECK_SECONDS))


def _lease_fresh(spec: WorkerSpec) -> bool:
    """The supervisor lease was renewed recently enough to start a pass
    (always, outside `auto`, or with no lease set). A sharded worker on a workers
    pod asks instead that the pod does not stand aside: each entry's lease fences
    its writes."""
    if _runs_sharded(spec):
        return not leader.stand_aside_reason()
    lease = leader.current()
    return lease is None or lease.fresh()


async def first_pass_is_due(spec: WorkerSpec) -> bool:
    """The worker's own answer to "is your output missing or stale?", bounded by
    FIRST_PASS_DUE_TIMEOUT_SECONDS and fail-quiet — an error or a slow ClickHouse reads as
    "not due", the default behaviour (the boot wait, then the interval). No hook → not
    due. A spec with owned tables and no hook of its own derives one — due when an owned
    table holds no row for a namespace in scope."""
    hook = spec.first_pass_hook()
    if hook is None:
        return False
    try:
        async with asyncio.timeout(FIRST_PASS_DUE_TIMEOUT_SECONDS):
            return bool(await hook())
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 — the check never blocks the loop
        log.warning(
            "%s: first_pass_due failed (%s: %s); keeping the boot wait",
            spec.name,
            type(e).__name__,
            e,
        )
        return False


def next_interval_seconds(
    spec: WorkerSpec,
    ctx: pass_context.PassContext | None,
    *,
    partial: bool = False,
    streak: int = 1,
) -> float:
    """How long a finished pass holds the loop. A clean pass
    that marked itself idle (`pass_context.mark_idle()`: no stub, no orphan,
    no unentitied row) on a spec with an `idle_interval_seconds` waits that
    long, and one that marked itself behind (`pass_context.mark_behind()`) on a
    spec with a `behind_interval_seconds` waits that long. A pass with a noted failed
    leg, unless it called `pass_context.skip_partial_retry()`, on a worker whose
    interval is longer than `worker_partial_retry_s` retries after that long, doubled
    for each further failing pass in a row (`streak`), never past the interval. Such a
    pass marked behind `despite_failures` waits the shorter of that and the behind
    interval; a plain behind mark does not shorten it. Every other pass waits the
    interval, so the poll follows the work instead of running hundreds of empty passes
    an hour."""
    idle = spec.idle_interval_seconds
    if idle is not None and idle > 0 and not partial and ctx is not None and ctx.idle:
        return float(idle)
    interval = float(spec.interval_seconds)
    wait = interval
    retry_sooner = partial and not (ctx is not None and ctx.skip_partial_retry)
    if retry_sooner and interval > settings.worker_partial_retry_s:
        wait = min(interval, settings.worker_partial_retry_s * float(2 ** max(streak - 1, 0)))
    behind = spec.behind_interval_seconds
    if behind is not None and behind > 0 and ctx is not None and ctx.behind:
        if not partial:
            return float(behind)
        # The pass moved work although a leg failed: never later than a partial pass.
        if ctx.behind_despite_failures:
            return min(float(behind), wait)
    return wait


def failure_hold_seconds(spec: WorkerSpec, exc: BaseException, backoff: float) -> float:
    """How long a failed pass holds the loop. A pass cut at its deadline (TimeoutError)
    has just spent `deadline` seconds of the database and would spend them again at once;
    one a lapsed lease cut after it held the event loop (`LoopHeld`) would lapse it
    again; a worker whose interval is longer than its deadline (the weekly and daily
    passes) has nothing a quick retry can fix that the next boot's first-pass check or the
    next interval would not. Each waits the interval, never less than the backoff.
    Everything else — a sub-minute worker, a transient error on a frequent pass — keeps the
    exponential backoff (1, 2, 4 … ≤ 60 s), which is what "retry soon" was written for."""
    cut = isinstance(exc, TimeoutError | loop_hold.LoopHeld)
    if cut or spec.interval_seconds > spec.deadline_seconds():
        return max(float(backoff), float(spec.interval_seconds))
    return float(backoff)


@dataclass
class LoopState:
    """What one supervised loop carries between passes for the store row:
    why the next pass runs (`trigger`) and the cursor the
    last pass left (`cursor`, read from the store once at loop start so a
    new colour continues where the old one stopped)."""

    trigger: str = "boot"
    cursor: str = ""


async def _begin_loop(spec: WorkerSpec) -> tuple[float, LoopState]:
    """The first pass's delay and the loop's initial state.

    A worker whose last pass is known runs its first pass when the wait that pass chose ends
    (`_delay_until_due`). One with none waits `crc32(name) % interval`, so the workers do
    not all query ClickHouse in the boot tick; a sub-2-second loop starts at once
    (`_has_boot_wait`). A worker whose output is missing runs now — the boot wait must not
    hold a table empty. A worker held for an LLM at boot (`held_for_llm`) looks first within
    one held wait instead. The resume cursor is read here, once, fail-quiet (an empty cursor
    starts from the beginning), and so are the worker's last pass and last success, which
    the due time and the success age share; a held worker skips that read."""
    stagger = boot_stagger(spec)
    boot_wait = stagger
    waits = _has_boot_wait(spec)
    state = LoopState()
    objective = _success_objective(spec)
    held = held_for_llm(spec.needs_llm)
    reads = not held and (waits or objective is not None)
    last = await _last_passes(spec) if reads else None
    if held:
        # Offset by its name, a phase the held workers keep between looks, so an LLM
        # coming into force does not start them all in one second.
        recheck = _llm_recheck_seconds(spec)
        boot_wait = _name_phase(spec, recheck)
    elif waits and await first_pass_is_due(spec):
        log.info("%s: first pass is due — running now instead of after the boot wait", spec.name)
        boot_wait = 0.0
        state.trigger = "first_pass"
    elif waits and last is not None and last.finished is not None:
        boot_wait, state.trigger = _delay_until_due(
            spec, stagger, last.finished, wait=last.wait, interval=last.interval, cut=last.cut
        )
    # A workers pod's sharded worker continues where this pod's last pass stopped: each pod
    # runs its own entries.
    state.cursor = await status_store.resume_cursor(spec.name, this_host=_runs_sharded(spec))
    if last is not None:
        # The age starts at the last success, or at the process start when none is
        # recorded, so a worker that never succeeds still crosses its objective.
        _publish_success(spec, last.succeeded.timestamp() if last.succeeded else None)
    return boot_wait, state


async def _last_passes(spec: WorkerSpec) -> status_store.LastPasses:
    """The worker's last pass and last success in this deployment family, one read. A
    workers pod's sharded worker reads this pod's last pass, when it has one: each pod
    runs its own entries."""
    from server.observability.instance import instance_label

    family = status_store.label_family(instance_label())
    with query_tag("worker.supervisor.last_passes"):
        return await status_store.last_passes(spec.name, family, this_host=_runs_sharded(spec))


# The span of the name phase added to a due time, so the workers a boot finds due do not
# start in one tick.
# not a setting: any few minutes keep them apart, so there is nothing to tune
DUE_SPREAD_SECONDS = 300.0


def _delay_until_due(
    spec: WorkerSpec, stagger: float, last: datetime, *, wait: float, interval: float, cut: bool
) -> tuple[float, str]:
    """The first delay of a worker whose last pass (`_last_passes`) finished at `last`, ran
    with `interval`, chose to `wait` that long before the next (`_record_status_row`) and
    was `cut` short by a stop or not, and the first pass's trigger.

    The pass is due at `min(last, now) + wait`, so a skewed clock adds no more than `wait`.
    A wait no longer than `interval` counts at most the current interval. A longer one (an
    idle wait, or a behind wait or backoff longer than the interval) counts at most the
    current idle interval, or the longer of the current interval and behind wait for a
    worker with no idle interval. So a lowered setting holds no first pass to its old value
    where it is the bound: the interval, the idle interval for a longer wait, or, for a
    worker with no idle interval, a behind wait longer than the current interval. The delay
    is the time left until the due time plus the phase its name picks within the shorter of
    DUE_SPREAD_SECONDS and its crc32 `stagger`. The trigger is `rerun` for a cut pass with
    no wait, which resumes from the cursor `resume_cursor` reads, `overdue` once the due
    time has passed, else `interval`."""
    now = time.time()
    age = now - last.timestamp()
    current = float(spec.interval_seconds)
    if wait > interval:
        bound = spec.idle_interval_seconds or max(current, spec.behind_interval_seconds or 0.0)
    else:
        bound = current
    wait = min(wait, float(bound))
    rerun = cut and wait <= 0
    due = min(last.timestamp(), now) + wait
    left = max(0.0, due - now)
    delay = left + _name_phase(spec, min(stagger, DUE_SPREAD_SECONDS))
    log.info(
        "%s: last pass %.0fs ago%s, next due at %s (%.0fs wait) — first pass in %.0fs",
        spec.name,
        age,
        ", cut by a stop" if cut else "",
        datetime.fromtimestamp(due, UTC).isoformat(timespec="seconds"),
        wait,
        delay,
    )
    if rerun:
        return delay, "rerun"
    return delay, "overdue" if left == 0 else "interval"


def boot_stagger(spec: WorkerSpec) -> float:
    """The boot stagger, `crc32(name) % interval`, stable across processes and restarts
    (Python's `hash()` is salted per process); 0 for sub-2-second intervals, so tests and
    hot loops start at once. It holds the first pass of a worker with no known last pass,
    so the workers' first reads do not hit ClickHouse in one boot tick, and bounds the
    phase added to a known pass's due time."""
    if not _has_boot_wait(spec):
        return 0.0
    return _name_phase(spec, int(spec.interval_seconds))


def _has_boot_wait(spec: WorkerSpec) -> bool:
    """A worker with an interval of 2 s or more waits at boot; a faster loop starts at once."""
    return int(spec.interval_seconds) >= 2


def _name_phase(spec: WorkerSpec, span: float) -> float:
    """Whole seconds into `span` that the worker's name picks, `crc32(name) % span`."""
    return float(zlib.crc32(spec.name.encode("utf-8")) % max(1, int(span)))


def _begin_pass_accounting() -> Any:
    """Bind a fresh cost accumulator to this worker task (fail-quiet), the
    ClickHouse work bag (statements, read bytes, elapsed) the pass's store row
    reads, and an empty list of degradation notes: no pass reads the last one's."""
    try:
        from server.core import request_work
        from server.observability import degradations

        request_work.begin()
        degradations.begin()
    except Exception:  # noqa: BLE001 — accounting never breaks the loop
        pass
    try:
        from server.observability import cost_accumulator

        return cost_accumulator.begin_op()
    except Exception:  # noqa: BLE001 — accounting never breaks the loop
        return None


def _after_pass(
    spec: WorkerSpec,
    acc: Any,
    ctx: pass_context.PassContext,
    state: LoopState,
    *,
    started: float,
    failures: _FailureStreaks,
) -> float:
    """Record a pass that returned, with the wait before the next one, and give that wait. A
    pass with a failed leg finished, but adds one to the streak (DEGRADED from three failing
    passes in a row). A clean pass resets the streak; a pass that did private source work
    leaves it as it was. `next_interval_seconds` gives the wait: a clean pass that found
    nothing waits the spec's idle interval, one that left work its behind interval, one that
    noted a failed leg retries sooner on a long-interval worker, and any other keeps the
    interval."""
    partial = ctx.count
    if not partial:
        _publish_success(spec, time.time())
    previous = failures.ordinary
    if not ctx.private_work:
        failures.ordinary = previous + 1 if partial else 0
    retry_streak = failures.completed(ctx)
    wait = next_interval_seconds(spec, ctx, partial=bool(partial), streak=retry_streak)
    _finish_pass(
        spec.name,
        acc,
        started=started,
        success=True,
        partial=ctx,
        spec=spec,
        state=state,
        streak=failures.ordinary,
        next_wait=wait,
    )
    if ctx.private_work:
        return wait
    _publish_partial(spec.name, partial)
    _publish_streak(spec.name, _exported_streak(spec, failures.ordinary))
    if partial:
        first = ctx.first()
        log.warning(
            "%s: pass completed with %d failed leg(s) (consecutive_failures=%d): %s",
            spec.name,
            partial,
            failures.ordinary,
            (f"{first[0]} {first[1]}: {first[2]}" if first else ""),
        )
        if failures.ordinary >= ALERT_THRESHOLD:
            log.error(
                "%s: DEGRADED — %d consecutive passes with a failed leg. "
                "Check the leg named above.",
                spec.name,
                failures.ordinary,
            )
    elif previous > 0:
        log.info("%s: recovered after %d consecutive failures", spec.name, previous)
    return wait


def _finish_pass(
    name: str,
    acc: Any,
    *,
    started: float,
    success: bool,
    error_code: str = "",
    error: BaseException | None = None,
    partial: pass_context.PassContext | None = None,
    spec: WorkerSpec | None = None,
    state: LoopState | None = None,
    streak: int = 0,
    deadline: float = 0.0,
    next_wait: float,
) -> None:
    """The two rows a finished pass leaves: `loom.worker_status` (health,
    where the web tier and the dashboard read it) and the
    `agent_events` ledger row (spend). Status first: the
    ledger row drains the cost accumulator the status row peeks at."""
    _record_status_row(
        name,
        started=started,
        success=success,
        error=error,
        partial=partial,
        spec=spec,
        state=state,
        streak=streak,
        deadline=deadline,
        next_wait=next_wait,
    )
    _emit_pass_row(
        name,
        acc,
        started=started,
        success=success,
        error_code=error_code,
        error=error,
        partial=partial,
        outcome=_pass_outcome(partial),
    )


def _pass_outcome(partial: pass_context.PassContext | None) -> dict[str, Any]:
    """The outcome this pass recorded (`record_pass` on a clean exit), or
    empty: a pass that raised or was cancelled carries no counts."""
    ctx = partial if partial is not None else pass_context.current()
    return dict(ctx.outcome or {}) if ctx is not None else {}


def _record_status_row(
    name: str,
    *,
    started: float,
    success: bool,
    error: BaseException | None = None,
    partial: pass_context.PassContext | None = None,
    spec: WorkerSpec | None = None,
    state: LoopState | None = None,
    streak: int = 0,
    deadline: float = 0.0,
    cancelled: bool = False,
    next_wait: float,
) -> None:
    """Queue this pass's `loom.worker_status` row: status, error, the worker's counters
    (from the registry outcome the pass wrote), what it read and spent (the work bag and the
    cost accumulator, peeked before the ledger drains it), the trigger, the cursor, the last
    namespace the pass reached (pass_context.set_namespace) and `next_wait`, the wait the
    loop takes before the next pass, which a restart counts its first pass from
    (`_delay_until_due`): its idle, behind or interval wait, a failed leg's retry or a
    failure's backoff (`next_interval_seconds`, `failure_hold_seconds`), or, for a pass a
    stop cut, the wait `_record_cancelled` gives. A pass that did private source work
    records its interval instead: an idle, behind or retry wait would tell how the private
    work went. Idle passes write a row too. Never raises."""
    ctx = partial if partial is not None else pass_context.current()
    if state is not None and ctx is not None and ctx.cursor:
        state.cursor = ctx.cursor
    if ctx is not None and ctx.private_work:
        interval = float(spec.interval_seconds) if spec is not None else 0.0
        _record_private_status(
            name, started, success, ctx, state, error, cancelled, interval=interval
        )
        return
    try:
        from server.core import request_work
        from server.observability import cost_accumulator

        outcome = _pass_outcome(partial)
        noted = partial.count if partial is not None else 0
        status = status_store.classify(
            success=success,
            partial_failures=noted,
            deadline_seconds=deadline,
            cancelled=cancelled,
            outcome=outcome,
        )
        reason = (
            f"pass exceeded its deadline of {deadline:.0f}s and was cancelled"
            if status == "timeout"
            else ""
        )
        degraded = streak if streak >= ALERT_THRESHOLD else 0
        error_class, error_text = status_store.error_fields(
            error,
            reason=reason,
            partial=partial,
            degraded_streak=degraded,
        )
        planned, done, written = status_store.counts(outcome)
        bag = request_work.current()
        acc = cost_accumulator.current()
        pass_started, pass_finished = status_store.wall_from_monotonic(started)
        extra: dict[str, Any] = {"degraded": True} if degraded else {}
        if ctx is not None and ctx.loop_hold_at is not None:
            # A pass that held the event loop long enough to cut a lease renewal says how long.
            extra["loop_hold_s"] = round(ctx.loop_hold_s, 1)
        # The cursor this pass left (pass_context.set_cursor), whether or not
        # the caller handed the context over — it is still bound here.
        status_store.record_pass(
            name,
            status=status,
            started=pass_started,
            finished=pass_finished,
            error_class=error_class,
            error=error_text,
            deadline_s=spec.deadline_seconds() if spec is not None else 0.0,
            interval_s=spec.interval_seconds if spec is not None else 0.0,
            trigger=state.trigger if state is not None else "",
            consecutive_failures=streak,
            items_planned=planned,
            items_done=done,
            rows_written=written,
            statements=getattr(bag, "ch_statements", 0),
            read_bytes=getattr(bag, "ch_read_bytes", 0),
            ch_elapsed_ms=int(getattr(bag, "ch_elapsed_ms", 0) or 0),
            llm_calls=getattr(acc, "llm_calls", 0),
            spent_usd=getattr(acc, "cost_usd", 0.0),
            resume_cursor=state.cursor if state is not None else "",
            namespace=ctx.namespace if ctx is not None else "",
            partial_failures=noted,
            # The counts the pass declared (pass_context.public_counts) ride beside its
            # outcome, so one declared by a pass that did no private work is kept too.
            detail=status_store.detail_text(outcome, {**extra, **public_counts_of(ctx)}),
            next_wait_s=next_wait,
        )
        if state is not None:
            state.trigger = "interval" if success else "retry_backoff"
    except Exception:
        log.debug("%s: worker_status row failed", name, exc_info=True)


def _record_private_status(
    name: str,
    started: float,
    success: bool,
    ctx: pass_context.PassContext,
    state: LoopState | None,
    error: BaseException | None,
    cancelled: bool,
    *,
    interval: float,
) -> None:
    """The row of a pass that did private source work. Its wait is its `interval`."""
    try:
        failed = not success or bool(ctx.count) or error is not None or cancelled
        at, _ = status_store.wall_from_monotonic(started)
        # The declared counts and the code, never a duration, an outcome or an error's
        # text; a pass that declared none leaves the detail empty.
        counts = public_counts_of(ctx)
        code = "SYNC_FAILED" if failed else "ok"
        status_store.record_pass(
            name,
            status="failed" if failed else "ok",
            started=at,
            finished=at,
            error_class="SYNC_FAILED" if failed else "",
            error="SYNC_FAILED" if failed else "",
            partial_failures=0,
            resume_cursor=state.cursor if state is not None else "",
            namespace=ctx.namespace,
            trigger=state.trigger if state is not None else "",
            detail=status_store.detail_text({"code": code, **counts}) if counts else "",
            interval_s=interval,
            next_wait_s=interval,
        )
        if state is not None:
            state.trigger = "interval" if success else "retry_backoff"
    except Exception:  # noqa: BLE001 — private status reporting must not fail the worker
        pass


def _emit_pass_row(
    name: str,
    acc: Any,
    *,
    started: float,
    success: bool,
    error_code: str = "",
    error: BaseException | None = None,
    partial: pass_context.PassContext | None = None,
    outcome: dict[str, Any] | None = None,
) -> None:
    """One `agent_events` row per worker pass: operation
    `worker.<name>.pass`, kind='worker', with the model, tokens and dollars
    the pass spent, also ticked on the cost counters. A pass that spent nothing
    and did not fail writes no row, so idle intervals do not fill the
    table; loom.worker_status records every pass. Never
    raises."""
    try:
        from server.observability import cost_accumulator
        from server.settings import settings
        from server.workers import cost_event

        if not bool(settings.worker_ledger_rows):
            return
        # Drain whatever accumulator is bound NOW: a worker that begins its
        # own op inside the pass (entity_extractor, code_summary) has
        # replaced ours and drained it into its own row already, so this
        # reads zero for it and writes nothing — the spend appears once.
        bound = cost_accumulator.current()
        snap = bound.drain() if bound is not None else None
        did_spend = cost_event.spent(snap)
        noted = partial.count if partial is not None else 0
        if success and not did_spend and not noted:
            return
        # `.pass` keeps the supervisor's one-row-per-pass apart from the
        # per-item `worker.<name>` rows workers emit themselves; `LIKE
        # 'worker.%'` still sums both for spend.
        private = partial is not None and partial.private_work
        cost_event.emit_worker_event(
            snap,
            org="-",
            namespace="-",
            operation=f"worker.{name}.pass",
            started=started,
            success=success,
            error_code=("SYNC_FAILED" if error is not None or noted else "")
            if private
            else error_code,
            args={}
            if private
            else _pass_args(name, spent=did_spend, error=error, partial=partial, outcome=outcome),
            latency_ms=0 if private else None,
        )
    except Exception:
        log.debug("%s: pass ledger row failed", name, exc_info=True)


# At most this many outcome scalars ride the pass row.
_OUTCOME_ARGS_MAX = 16


def _pass_args(
    name: str,
    *,
    spent: bool,
    error: BaseException | None,
    partial: pass_context.PassContext | None = None,
    outcome: dict[str, Any] | None = None,
) -> dict[str, str]:
    """The pass row's args. A failed pass carries the same bounded error
    the request ops carry: class name plus the first line
    with quoted spans elided, cut at 200 characters, so a failure's cause is
    on its own row rather than only its class name."""
    args = {"worker": name, "spent": "true" if spent else "false"}
    if error is not None:
        try:
            from server.observability.event_args import bounded_error

            cls, msg = bounded_error(error)
            args["error_class"] = cls
            if msg:
                args["error"] = msg
        except Exception:  # noqa: BLE001 — the row goes out without the text
            args.setdefault("error_class", type(error).__name__)
    # Legs that failed inside a pass that otherwise finished.
    # The count, and the first failure's leg / class / bounded message under
    # `partial_*` so it never masks a pass-level `error`.
    if partial is not None and partial.count:
        args["partial_failures"] = str(partial.count)
        first = partial.first()
        if first is not None:
            what, cls, msg = first
            if what:
                args["partial_leg"] = what
            args["partial_error_class"] = cls
            if msg:
                args["partial_error"] = msg
    # The counts the pass recorded on its outcome (rows written, items, a
    # partial flag …) ride the row as `outcome_<key>`. Scalars only, bounded.
    for key, value in list((outcome or {}).items())[:_OUTCOME_ARGS_MAX]:
        if isinstance(value, bool | int | float | str):
            args[f"outcome_{key}"] = str(value)[:200]
    return args


def _publish_partial(name: str, count: int) -> None:
    """`loom.worker.partial_failures{worker}` — fail-quiet."""
    try:
        from server.observability import metrics_gauges as _gauges

        _gauges.set_worker_partial_failures(name, count)
    except Exception:  # noqa: BLE001 — telemetry never breaks the loop
        pass


def _success_objective(spec: WorkerSpec) -> float | None:
    """The longest the worker may go without a pass that ends ok or idle, as
    `/v1/admin/workers.status` judges a stall; None for a worker with no cadence."""
    return status_store.stall_bound_s(
        spec.interval_seconds, spec.idle_interval_seconds or 0, spec.deadline_seconds()
    )


def _publish_success(spec: WorkerSpec, finished: float | None) -> None:
    """`loom.worker.success_age_seconds{worker}` and its objective — fail-quiet; nothing
    for a worker with no cadence, or one held for an LLM (`_hold_success`)."""
    try:
        from server.observability import metrics_gauges as _gauges

        if held_for_llm(spec.needs_llm):
            return
        if (objective := _success_objective(spec)) is not None:
            _gauges.set_worker_success(spec.name, finished, objective)
    except Exception:  # noqa: BLE001 — telemetry never breaks the loop
        pass


def _hold_success(spec: WorkerSpec) -> None:
    """Stop exporting the success age of a worker held for an LLM: it runs no pass that
    could end the age, and `/v1/admin/workers.status` reads it off — fail-quiet."""
    try:
        from server.observability import metrics_gauges as _gauges

        _gauges.clear_worker_success(spec.name)
    except Exception:  # noqa: BLE001 — telemetry never breaks the loop
        pass


def _resume_success(spec: WorkerSpec) -> None:
    """Start the success age now for a worker that may start a pass and exports none, one
    whose hold for an LLM ended, so a worker held past its objective is not late the
    moment an LLM comes into force — fail-quiet; nothing for a worker with no cadence."""
    try:
        from server.observability import metrics_gauges as _gauges

        if (objective := _success_objective(spec)) is not None:
            _gauges.start_worker_success(spec.name, time.time(), objective)
    except Exception:  # noqa: BLE001 — telemetry never breaks the loop
        pass


def _publish_streak(name: str, count: int) -> None:
    """`loom.worker.consecutive_failures{worker}` — fail-quiet."""
    try:
        from server.observability import metrics_gauges as _gauges

        _gauges.set_worker_consecutive_failures(name, count)
    except Exception:  # noqa: BLE001 — telemetry never breaks the loop
        pass


# Module-level singleton — lifespan in server.main wires the start/stop.
_supervisor = WorkerSupervisor()


def get_supervisor() -> WorkerSupervisor:
    return _supervisor
