"""The fence between an ingest pass and a pin toggle of one store member.

An ingest pass writes by the mapping it read: a pinned member's rows of its own and a
publish of them into the store, an unpinned member's member rows. A toggle that copies or
drops rows while a pass runs under the mapping it replaces loses the pass's write: a pin
whose copy is done before the pass writes leaves the file in the member rows only, and an
unpin that drops the own rows before the pass publishes leaves it in no row at all. Both
windows are as wide as the pass, and a process that has not yet read the switch begins
passes under the old mapping until it does.

The fence is the entry's lease (`entry_lock.entry_lease_name`), taken by both sides:

1. A pass holds it for every store member it serves, from before its first write to the
   end of its last (`pass_holds`, `EntryHolds.take`); an entry whose lease another holder
   keeps is left to the next pass. A pass over a repository with no store takes nothing.
2. A toggle holds it from before its copy until every live process has read its switch
   (`fenced`, `Fence.settle`): no pass can run under the old mapping while it is held, and
   one that starts after it is released reads the new one. A toggle waits for the lease up
   to `code_store_lease_wait_seconds` and answers OVERLOADED (retry) when a pass holds it
   longer.
   A toggle that stops waiting for the fleet, or ends by an error or a cancellation after
   its switch, hands the lease to a task of this process that keeps renewing it, finishes
   the toggle's last step (`then`) once the fleet has read the switch and releases it
   then: the lease is never released before. If the process dies the lease expires by its
   TTL, longer than two registry refreshes.

The ingest of a commit takes no other entry lock; the compiler-tier passes and a seed
copy take the same lease through `entry_lock`, and a seed copy inside a pass is let through
for the entries that pass holds.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextvars import ContextVar
from typing import Any

from server.code.app.index import entry_lock
from server.code.app.index.store_control.keeper import fleet
from server.code.domain.index import stores
from server.core import leases
from server.core.background import TaskSet
from server.core.errors import OverloadedError
from server.settings import settings

logger = logging.getLogger("loom.code_index.entry_fence")

# How often a toggle asks whether the fleet has read its switch.
_SETTLE_POLL_S = 1.0  # not a setting: the pace of one poll, inside the toggle's own bound
# The tasks that hold a lease for a toggle whose caller stopped waiting.
_SETTLING = TaskSet()
# How often the hand-off's last step is tried before the lease is released and the step is
# left to the registry refresh and the sweep.
_THEN_ATTEMPTS = 5  # not a setting: bounds the loop that renews a lease on a failing step
# How often a pass asks whether a member it holds has begun to be erased.
_ERASED_CHECK_S = 5.0  # not a setting: the pace of one ledger read between units of work
# The holds of the pass this task belongs to (the commit lanes are tasks of it).
_CURRENT: ContextVar[EntryHolds | None] = ContextVar("loom_entry_holds", default=None)


class EntryHolds:
    """The entry leases one ingest pass holds, released when the pass ends, or sooner for a
    member whose erasure has begun and which the pass is not working on (`release_erased`)."""

    def __init__(self, stack: contextlib.AsyncExitStack) -> None:
        self._stack = stack
        self._held: dict[tuple[str, str], contextlib.AsyncExitStack] = {}
        self.departed: set[tuple[str, str]] = set()
        self._checked = 0.0

    async def take(self, org: str, namespace: str) -> bool:
        """Hold the entry's lease for the rest of the pass; False when another holder
        keeps it. `EntryLockUnavailable` when the lease store cannot answer."""
        if (org, namespace) in self._held or entry_lock.fenced_here(org, namespace):
            return True
        try:
            lease = await entry_lock.take_lease(org, namespace, wait_s=0.0)
        except entry_lock.EntryLockHeld:
            return False
        # a lost lease cancels the pass and raises LeaseLost at its end
        inner = contextlib.AsyncExitStack()
        await inner.enter_async_context(lease.renewed())
        self._stack.push_async_callback(inner.aclose)
        self._held[(org, namespace)] = inner
        entry_lock.set_fenced(entry_lock.fenced_entries() | {(org, namespace)})
        return True

    async def release(self, org: str, namespace: str) -> None:
        """Let go of one entry's lease before the pass ends; the pass starts no more work
        on it (`departed`)."""
        inner = self._held.pop((org, namespace), None)
        if inner is None:
            return
        self.departed.add((org, namespace))
        entry_lock.set_fenced(entry_lock.fenced_entries() - {(org, namespace)})
        await inner.aclose()

    async def release_erased(self, busy: Collection[tuple[str, str]] = ()) -> list[str]:
        """Release the lease of each held member whose erasure has begun (`erasing`),
        except the ones in `busy` ((org, namespace) the pass is writing now: their purge waits
        for that work). `busy` is the pass's live set, read again once the ledger has
        answered: a lane that began writing an entry meanwhile keeps its lease. Asked at most
        every `_ERASED_CHECK_S`. Without it an erasure waits for the whole pass, the length of
        every member's work together, and an erased member's lease would be kept for work the
        pass no longer starts on it."""
        from server.code.app.index import erasing

        now = time.monotonic()
        if now - self._checked < _ERASED_CHECK_S:
            return []
        self._checked = now
        out: list[str] = []
        for org, namespace in sorted(self._held):
            if (org, namespace) in busy or not await erasing.being_erased(org, namespace):
                continue
            # No await between this check and the release taking the entry out of `_held`
            # and into `departed`: a lane that claims the entry later finds it departed.
            if (org, namespace) not in busy and (org, namespace) in self._held:
                await self.release(org, namespace)
                out.append(namespace)
        return out


@contextlib.asynccontextmanager
async def pass_holds(*, inherit: bool = False) -> AsyncIterator[EntryHolds]:
    """The leases an ingest pass takes as it goes, all released at the end of the block.
    A pass holds only what it takes itself: another pass nested in or spawned from the
    same task is a second holder. With `inherit` the entries the enclosing task already
    holds for a write of its own (`member_write`) stay held here, so a write that runs a
    pass over its own member takes no second lease of it, which its first would refuse."""
    token = entry_lock.set_fenced(entry_lock.fenced_entries() if inherit else frozenset())
    holds_token = None
    try:
        async with contextlib.AsyncExitStack() as stack:
            holds = EntryHolds(stack)
            holds_token = _CURRENT.set(holds)
            yield holds
    finally:
        if holds_token is not None:
            _CURRENT.reset(holds_token)
        entry_lock.reset_fenced(token)


async def release_erased(busy: Collection[tuple[str, str]] = ()) -> list[str]:
    """`EntryHolds.release_erased` for the pass this task belongs to; nothing outside one."""
    holds = _CURRENT.get()
    return await holds.release_erased(busy) if holds is not None else []


def departed(org: str, namespace: str) -> bool:
    """The pass this task belongs to let go of the entry (its erasure began): no more work
    on it starts."""
    holds = _CURRENT.get()
    return holds is not None and (org, namespace) in holds.departed


def is_member(org: str, namespace: str) -> bool:
    """The entry belongs to a store (no I/O); false before the registry is read, where
    no write of a member can run either."""
    return not stores.stores_unread() and stores.member(org, namespace) is not None


@contextlib.asynccontextmanager
async def member_write(org: str, namespace: str) -> AsyncIterator[None]:
    """Hold a store member's entry lease for a write of its rows made outside an ingest
    pass: `scip_apply`, `code_embed_recovery`, `loom code backfill`. The write a pin, an
    unpin or a move copies or drops under the lease would otherwise land in rows that
    toggle has just moved or dropped. A repository with no store, an entry this task
    already holds for a pass or a toggle, and a registry not yet read take nothing.
    `EntryLockHeld` when another holder keeps the lease (the caller leaves the write to
    its next tick), `EntryLockUnavailable` when the lease store cannot answer."""
    if entry_lock.fenced_here(org, namespace) or not is_member(org, namespace):
        yield
        return
    lease = await entry_lock.take_lease(org, namespace, wait_s=0.0)
    async with lease.renewed():
        token = entry_lock.set_fenced(entry_lock.fenced_entries() | {(org, namespace)})
        try:
            yield
        finally:
            entry_lock.reset_fenced(token)


class Fence:
    """A toggle's hold on one entry."""

    def __init__(self, lease: leases.Lease) -> None:
        self.lease = lease
        self._body: asyncio.Task[Any] | None = asyncio.current_task()
        self._repo: Any = None
        self._key = ""
        self._rev = 0
        self._then: Callable[[], Awaitable[None]] | None = None
        self._switched = False
        self._written = False
        self.settled = False

    def switch_written(
        self,
        repo: Any,
        key: str,
        rev: int,
        then: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """The switch is in `key` at revision `rev`: from here the lease is released only
        once every live process has read the key at that revision, and then `then` (the
        toggle's last step, which needs the fleet to have read the switch) has run."""
        self._repo, self._key, self._rev, self._then, self._switched = repo, key, rev, then, True
        self._written = True

    def switch_started(self) -> None:
        """The write of the switch is about to be sent, so a process may read it from here
        on and the revision it lands at is not known to the fence yet (`switch_written`
        follows once the write is answered). From here the lease is never released at the end
        of the block: if the write is never answered it is left to expire by its TTL, which
        covers the fleet's next read. A write the backend answers not landed clears the mark
        again (`write_not_landed`)."""
        self._switched = True

    def write_not_landed(self) -> None:
        """A write the fence was told to expect did not land: the compare-and-set answered
        False, or a new attempt starts before it is sent. No switch of this call is in the
        key, so the pending mark goes and the block's end releases the lease as for any block
        with no switch; a switch already written (`switch_written`) keeps it until the fleet
        has read that revision."""
        if not self._written:
            self._switched = False

    async def reached(self) -> bool:
        return await fleet.reached(self._repo, self._key, self._rev)

    async def settle(self, *, wait: bool = True) -> bool:
        """Whether every live process has read the switch, waiting for them up to two
        refresh intervals when `wait`. True marks the fence settled, and the caller runs
        `then` itself; False leaves the lease to the background task that ends the block
        (`fenced`)."""
        bound = 2.0 * settings.code_repos_refresh_seconds
        deadline = time.monotonic() + (bound if wait else 0.0)
        while True:
            if await self.reached():
                self.settled = True
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(min(_SETTLE_POLL_S, max(0.05, bound / 20)))

    def lost(self) -> None:
        """The lease was lost: stop the call that holds it (a task that took it over has
        nothing to stop)."""
        if self._body is not None and not self._body.done():
            self._body.cancel()

    def hand_off(self) -> None:
        """Keep the lease in a task of its own until the fleet has read the switch."""
        self._body = None
        _SETTLING.spawn(_hold_until_settled(self), name=f"entry fence {self.lease.name}")


async def _hold_until_settled(fence: Fence) -> None:
    lease = fence.lease
    done = False
    failed = 0
    try:
        while not lease.lost:
            try:
                if await fence.reached():
                    if fence._then is not None:
                        try:
                            await fence._then()
                        except Exception as e:  # noqa: BLE001 — bounded below
                            failed += 1
                            logger.warning(
                                "entry fence %s: last step failed (%d of %d): %s: %s",
                                lease.name,
                                failed,
                                _THEN_ATTEMPTS,
                                type(e).__name__,
                                e,
                            )
                            if failed >= _THEN_ATTEMPTS:
                                # The fleet has read the switch: the lease is free to go, and
                                # the registry refresh and the sweep run the step again.
                                done = True
                                return
                            await asyncio.sleep(_SETTLE_POLL_S * 2**failed)
                            continue
                    done = True
                    return
            except Exception as e:  # noqa: BLE001 — asked again until the lease is lost
                logger.warning("entry fence %s: %s: %s", lease.name, type(e).__name__, e)
            await asyncio.sleep(_SETTLE_POLL_S)
    finally:
        if not done:
            lease.let_expire()  # stopped before the fleet read the switch: not released early
        await leases.release_shielded(lease)


@contextlib.asynccontextmanager
async def fenced(org: str, namespace: str, *, wait_s: float) -> AsyncIterator[Fence]:
    """Hold the entry's lease for the block, waiting up to `wait_s` for a pass or another
    toggle to let it go: OVERLOADED (retry) when it stays held. The lease is released at
    the end of the block, except once `Fence.switch_written` has run and the fleet has not
    been seen to read the switch (`Fence.settle` returned False, or the block ended by an
    error or a cancellation): a task then keeps it, finishes the toggle and releases it. A
    block that ends after `Fence.switch_started` and before `switch_written` leaves the
    lease to expire, unless the write was answered not landed (`Fence.write_not_landed`
    cleared the pending mark): then it is released as any block with no switch."""
    try:
        lease = await entry_lock.take_lease(
            org, namespace, wait_s=wait_s, poll_s=0.25, poll_max_s=2.0
        )
    except BaseException as e:  # two known refusals become OVERLOADED; the rest is re-raised
        if isinstance(e, entry_lock.EntryLockHeld):
            raise OverloadedError(
                f"{namespace} is being indexed or toggled by another process; retry"
            ) from e
        if isinstance(e, entry_lock.EntryLockUnavailable):
            raise OverloadedError(f"{namespace}: the entry lease could not be taken; retry") from e
        raise
    fence = Fence(lease)
    token = entry_lock.set_fenced(entry_lock.fenced_entries() | {(org, namespace)})
    lease.keep_renewed(on_lost=fence.lost)
    try:
        yield fence
    except asyncio.CancelledError:
        if lease.lost and fence._body is not None and fence._body.uncancel() == 0:
            raise leases.LeaseLost(lease.name) from None
        raise
    finally:
        entry_lock.reset_fenced(token)
        if fence._switched and not fence.settled and not lease.lost and fence._repo is not None:
            fence.hand_off()
        else:
            if fence._switched and not fence.settled:
                lease.let_expire()  # lost after the switch: the TTL covers the fleet's read
            await leases.release_shielded(lease)
