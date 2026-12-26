"""The replica's loops: two pickers, lease renewal, the reaper, the clear of the signals
ended turns left, the expiry of turns that waited too long for a slot, the poll for Stops
asked on other replicas, the retention sweep and the gauges, until a drain.

The admission picker leases stored turns, up to `inflight_per_replica` at once, and
takes no slot: a turn's checks and first signals reach the asker while every slot is
held. The answer picker takes one of the runner's `Slots` before it leases an admitted
turn and holds it until the turn's pass ends, so a replica whose slots are all held
leases nothing and the turn waits in the store for any replica with a free one. A drain
stops both pickers, waits up to `shutdown_grace_s` for the turns in flight, then cancels
the rest, each of which goes back to the pass it was picked for without counting the
attempt.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from loom_chat_app import logs, metrics
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.lifecycle import Runner
from loom_chat_app.progress import STOP_POLL_S
from loom_chat_app.store.base import State, Store, StoreUnavailable, Turn

Pick = Callable[[str, int], Awaitable[Turn | None]]

# How long an idle picker waits for a wake before it looks again.
_IDLE_S = 0.5
# How long a failed pick waits before the next.
_PICK_RETRY_S = 1.0
_SWEEP_EVERY_S = 3600.0
# The turns by state need a count of the whole table; the due turns, read over the open
# turns only, follow the queue closely.
_GAUGES_EVERY_S = 15.0
_QUEUE_GAUGES_EVERY_S = 5.0
_EXPIRE_EVERY_S = 5.0
_OPEN_STATES: tuple[State, ...] = ("stored", "admitted", "running")


class Scheduler:
    def __init__(self, store: Store, runner: Runner, cfg: ChatAppConfig, *, holder: str) -> None:
        self._store = store
        self._runner = runner
        self._cfg = cfg
        self._holder = holder
        self._ttl = cfg.store.lease_ttl_s
        self._slots = runner.slots
        self._admitting: dict[asyncio.Task[None], str] = {}  # task -> turn id
        self._running: dict[asyncio.Task[None], str] = {}
        self._wakes = (asyncio.Event(), asyncio.Event())
        self._draining = asyncio.Event()
        self._pickers: list[asyncio.Task[None]] = []
        self._background: list[asyncio.Task[None]] = []  # the loops a drain cancels
        self._lost: set[str] = set()  # leases the renewer found lost, counted once

    def wake(self) -> None:
        """A turn may be due: a new row, or an admission pass that ended."""
        for event in self._wakes:
            event.set()

    async def run(self) -> None:
        """Run the loops until `drain()` completes."""
        admit = self._picker(self._admitting, self._store.pick_stored, self._wakes[0])
        answer = self._picker(self._running, self._store.pick, self._wakes[1], slotted=True)
        self._pickers = [asyncio.create_task(admit), asyncio.create_task(answer)]
        loops: list[Coroutine[Any, Any, None]] = [
            self._every(lambda: self._ttl / 3, self._renew),
            self._every(lambda: self._ttl / 3 * random.uniform(1.0, 1.2), self._runner.maintain),
            # Apart from the reaper, which a platform slow to clear never delays.
            self._every(
                lambda: self._ttl / 3 * random.uniform(1.0, 1.2),
                self._runner.progress.settle_leftovers,
            ),
            self._every(lambda: _EXPIRE_EVERY_S, self._expire),
            self._every(lambda: STOP_POLL_S, self._runner.progress.poll_stops),
            self._every(lambda: _SWEEP_EVERY_S, self._sweep, first=True),
            self._every(lambda: _GAUGES_EVERY_S, self._gauges, first=True),
            self._every(lambda: _QUEUE_GAUGES_EVERY_S, self._queue_gauges, first=True),
        ]
        self._background = [asyncio.create_task(loop) for loop in loops]
        await asyncio.gather(*self._pickers, *self._background, return_exceptions=True)

    async def drain(self) -> None:
        self._draining.set()
        self.wake()
        await asyncio.gather(*self._pickers, return_exceptions=True)
        held = {*self._admitting, *self._running}
        if held:
            _done, left = await asyncio.wait(held, timeout=self._cfg.store.shutdown_grace_s)
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)
        for task in self._background:
            task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)

    async def _picker(
        self,
        tasks: dict[asyncio.Task[None], str],
        pick: Pick,
        woken: asyncio.Event,
        *,
        slotted: bool = False,
    ) -> None:
        """Lease turns with `pick` and run each in a task. With `slotted`, a slot is taken
        before the pick and released when the turn's task ends, or at once when nothing
        was due."""
        limit = self._cfg.limits.inflight_per_replica
        drained = asyncio.ensure_future(self._draining.wait())
        try:
            while not self._draining.is_set():
                busy = self._slots.full if slotted else len(tasks) >= limit
                if busy:
                    await asyncio.wait({*tasks, drained}, return_when=asyncio.FIRST_COMPLETED)
                    continue
                if slotted:
                    self._slots.take()
                woken.clear()
                turn = await self._pick(pick)
                if turn is None:
                    if slotted:
                        self._slots.release()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(woken.wait(), _IDLE_S)
                    continue
                task = asyncio.create_task(self._runner.run_turn(turn))
                tasks[task] = turn.turn_id
                task.add_done_callback(lambda done: self._ended(tasks, done, slotted))
        finally:
            drained.cancel()

    async def _pick(self, pick: Pick) -> Turn | None:
        try:
            return await pick(self._holder, self._ttl)
        except StoreUnavailable as e:
            logs.warning("pick_failed", error=str(e))
        except Exception as e:  # noqa: BLE001 — the picker must outlive one failed pick
            logs.error("pick_failed", error=type(e).__name__)
        await asyncio.sleep(_PICK_RETRY_S)
        return None

    def _ended(
        self, tasks: dict[asyncio.Task[None], str], task: asyncio.Task[None], slotted: bool
    ) -> None:
        if slotted:
            self._slots.release()
        self._lost.discard(tasks.pop(task, ""))
        if not task.cancelled() and (error := task.exception()) is not None:
            logs.error("turn_error", error=type(error).__name__)
        # An admitted turn, or a follower of the turn that ended, may be due now.
        self.wake()

    async def _every(
        self,
        interval: Callable[[], float],
        step: Callable[[], Awaitable[Any]],
        *,
        first: bool = False,
    ) -> None:
        if not first:
            await asyncio.sleep(interval())
        while True:
            try:
                await step()
            except StoreUnavailable as e:
                logs.warning("store_unavailable", error=str(e))
            except Exception as e:  # noqa: BLE001 — a background loop must outlive one failed pass
                logs.error("loop_error", error=type(e).__name__)
            await asyncio.sleep(interval())

    async def _renew(self) -> None:
        held = {**self._admitting, **self._running}
        if not held:
            return
        kept = await self._store.renew(list(held.values()), self._holder, self._ttl)
        # A turn whose lease another replica took is left running: its fence before a
        # post decides.
        for task, turn_id in held.items():
            if turn_id not in kept and not task.done() and turn_id not in self._lost:
                self._lost.add(turn_id)
                metrics.TURNS.add(1, {"event": "lease_lost"})

    async def _expire(self) -> None:
        """Refuse the turns whose wait for a slot passed `limits.queue_wait_s`, leasing
        each only when it is next. A turn leased and left unrefused would lapse to the
        reaper and start a fresh wait, so a failed note or a drain strands at most the
        turn it was posting for. Needs no slot: the refusal is one platform call."""
        wait = self._cfg.limits.queue_wait_s
        expire = self._store.expire_queued
        while (turn := await expire(self._holder, queue_wait_s=wait, ttl_s=self._ttl)) is not None:
            try:
                await self._runner.expire(turn)
            except Exception as e:  # noqa: BLE001 — one turn's failed note must not stop the rest
                logs.error("expire_failed", turn_id=turn.turn_id, error=type(e).__name__)

    async def _sweep(self) -> None:
        if await self._store.claim_daily("retention_sweep", self._holder):
            turns, feedback, prompts, verifiers = await self._store.sweep(
                self._cfg.store.retention_days
            )
            logs.info(
                "retention_sweep",
                turns=turns,
                feedback=feedback,
                prompts=prompts,
                verifiers=verifiers,
            )

    async def _gauges(self) -> None:
        counts = await self._store.counts()
        for state in _OPEN_STATES:
            metrics.OPEN_TURNS.set(counts.by_state.get(state, 0), {"state": state})
        metrics.DEAD_TURNS.set(counts.by_state.get("dead", 0))

    async def _queue_gauges(self) -> None:
        # The slots are this process's own: set before the store read, so a store outage
        # stops only the store's gauges.
        metrics.IN_FLIGHT.set(self._slots.in_use)
        due = await self._store.due()
        metrics.QUEUED.set(due.turns)
        metrics.STORE_LAG.set(due.oldest_s)
