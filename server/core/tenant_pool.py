"""The reserve every per-process pool keeps for light tenants (`TenantPool`): request and
held slots, body and upload bytes and uploads (`server.core.admission`), ClickHouse
statement slots (`server.core.ch`) and Postgres connections (`server.core.pg`).

A pool of S units keeps R of them in reserve, ceil(S x LOOM_TENANT_POOL_RESERVE) unless the
pool says otherwise. Any key takes units while the pool, with them, holds at most S - R;
past that only a key holding at most f units, counting the new ones, may: f is R / 8
rounded up, at least the pool's floor. A pool that waits hands a freed unit to the waiter
the rule admits whose key holds the fewest, the oldest among equals; a pool that refuses
answers at once. Keys holding more than f units therefore hold at most S - R together, and a
key holding nothing is refused only when other light keys fill the reserve, however many
heavy keys there are (docs/architecture/failure-and-recovery.md#tenant-reserve).

The key is the running request's org (`current_key`), "-" outside a request. A unit taken
before its request's key is known counts in the pool's total alone until the request claims
it (`claim`), which the rule may refuse. Only a process that serves requests keeps the
reserve: at 0, the default, and in the workers child or a command, a pool admits as a plain
counter or semaphore does, room only and first come first served.
"""

from __future__ import annotations

import asyncio
import contextvars
import itertools
import math
from collections import deque
from collections.abc import Callable, Iterable
from typing import NamedTuple

from server.core import retirement
from server.settings import settings

# The key of work outside any request.
OUTSIDE = "-"
# not a setting: the reserve holds eight light keys at the floor
FLOOR_SHARE = 8

_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("loom_tenant_key", default=OUTSIDE)


def current_key() -> str:
    """The running request's tenant key, "-" outside a request."""
    return _KEY.get()


def set_key(key: str) -> str:
    """Make `key` the running request's tenant key; the key before is returned."""
    before = _KEY.get()
    _KEY.set(key)
    return before


def serving() -> bool:
    """Whether this process serves requests; the workers child and a command run none."""
    return retirement.get_gate().role == "server"


def reserve_fraction() -> float:
    """LOOM_TENANT_POOL_RESERVE where requests run, else 0."""
    return settings.tenant_pool_reserve if serving() else 0.0


def share_reserve(size: int) -> int:
    """R for a pool of `size` units: its LOOM_TENANT_POOL_RESERVE share."""
    return min(size, math.ceil(size * reserve_fraction()))


def no_reserve(size: int) -> int:
    """R for a pool that keeps none."""
    return 0


class Bounds(NamedTuple):
    size: int  # S; 0 = no limit
    reserve: int  # R
    floor: int  # f


class _Waiter:
    __slots__ = ("future", "key", "order")

    def __init__(self, key: str | None, future: asyncio.Future[None], order: int) -> None:
        self.key = key
        self.future = future
        self.order = order


def _first_waiting(queue: Iterable[_Waiter]) -> _Waiter | None:
    """The oldest waiter still waiting: one handed a unit stays queued until it runs."""
    return next((w for w in queue if not w.future.done()), None)


class TenantPool:
    """One per-process pool of `size()` units (0: no limit), `reserve(size)` of them kept
    for keys holding at most the floor, and the units each key holds."""

    def __init__(
        self,
        size: Callable[[], int],
        *,
        reserve: Callable[[int], int] = share_reserve,
        floor: int = 1,
    ) -> None:
        self.size = size
        self.reserve = reserve
        self.floor = floor
        self.in_use = 0
        self.held: dict[str, int] = {}
        # Every waiter, oldest first, and each key's: a freed unit goes to the oldest, or
        # with a reserve to the head of one key's queue, so no hand-off reads every waiter.
        # A waiter leaves both as its wait ends (`enter`).
        self._queue: deque[_Waiter] = deque()
        self._by_key: dict[str | None, deque[_Waiter]] = {}
        self._order = itertools.count()

    @property
    def waiters(self) -> int:
        return sum(1 for w in self._queue if not w.future.done())

    def bounds(self) -> Bounds:
        """S, R and f now."""
        size = self.size()
        if size <= 0:
            return Bounds(0, 0, 0)
        reserve = self.reserve(size)
        return Bounds(size, reserve, max(self.floor, math.ceil(reserve / FLOOR_SHARE)))

    def unreserved(self) -> int:
        """S - R, at least 1: the most one ask may take; 0 = no limit."""
        size, reserve, _ = self.bounds()
        return max(1, size - reserve) if size else 0

    def has_room(self, n: int = 1) -> bool:
        """Whether `n` more units fit in the pool, whatever their key."""
        size = self.size()
        return size <= 0 or self.in_use + n <= size

    def admits(self, key: str | None, n: int = 1) -> bool:
        """Whether the rule lets `key` take `n` more units now. A key not known yet
        (None) needs room alone: the request claims the units once it knows its key."""
        return self._admits(self.bounds(), key, n)

    def _admits(self, bounds: Bounds, key: str | None, n: int) -> bool:
        if not bounds.size:
            return True
        if self.in_use + n > bounds.size:
            return False
        if key is None or self.in_use + n <= bounds.size - bounds.reserve:
            return True
        return self._held(key) + n <= bounds.floor

    def take(self, key: str | None = None, n: int = 1) -> bool:
        """Take `n` units for `key` when the rule admits them now; False, taking nothing,
        otherwise. A waiter the rule admits is served first."""
        self._hand_off()
        if not self.admits(key, n):
            return False
        self._add(key, n)
        return True

    async def enter(self, timeout_s: float | None, key: str | None = None) -> bool:
        """One unit for `key`, waiting up to `timeout_s` seconds (None: however long it
        takes); False when none came."""
        if self.take(key):
            return True
        waiter = _Waiter(key, asyncio.get_running_loop().create_future(), next(self._order))
        self._queue.append(waiter)
        self._by_key.setdefault(key, deque()).append(waiter)
        try:
            async with asyncio.timeout(timeout_s):
                await waiter.future
        except TimeoutError:
            # True when the unit was handed over as the wait ended
            return waiter.future.done() and not waiter.future.cancelled()
        except BaseException:
            if waiter.future.done() and not waiter.future.cancelled():
                self.give(key)
            raise
        finally:
            self._leave(waiter)
        return True

    def give(self, key: str | None = None, n: int = 1) -> None:
        """Give back `n` units `key` holds, to the waiters first."""
        self.in_use -= n
        if key is not None:
            left = self.held[key] - n
            if left:
                self.held[key] = left
            else:
                del self.held[key]
        self._hand_off()

    def full(self, key: str | None = None) -> bool:
        """Whether `key` would wait for a unit now: the rule refuses it, or a waiter the
        rule admits goes first."""
        return not self.admits(key) or self._next_waiter() is not None

    def claimable(self, key: str, n: int) -> bool:
        """Whether the rule would have let `key` take the `n` units a request of it took
        before its key was known."""
        bounds = self.bounds()
        if not bounds.reserve or self.in_use <= bounds.size - bounds.reserve:
            return True
        return self._held(key) + n <= bounds.floor

    def claim(self, key: str, n: int) -> None:
        """Count `n` units taken with no key as `key`'s (`claimable` first)."""
        self.held[key] = self.held.get(key, 0) + n

    def _held(self, key: str | None) -> int:
        return self.held.get(key, 0) if key is not None else 0

    def _add(self, key: str | None, n: int) -> None:
        self.in_use += n
        if key is not None:
            self.held[key] = self.held.get(key, 0) + n

    def _leave(self, waiter: _Waiter) -> None:
        self._queue.remove(waiter)
        queue = self._by_key[waiter.key]
        queue.remove(waiter)
        if not queue:
            del self._by_key[waiter.key]

    def _hand_off(self) -> None:
        while (waiter := self._next_waiter()) is not None:
            self._add(waiter.key, 1)
            waiter.future.set_result(None)

    def _next_waiter(self) -> _Waiter | None:
        """The waiter a free unit goes to: none while the pool is full; with no reserve, the
        oldest; else the one the rule admits whose key holds the fewest, the oldest among
        equals. The keys' queues are read, not every waiter."""
        if not self._queue:
            return None
        bounds = self.bounds()
        if bounds.size and self.in_use >= bounds.size:
            return None
        if not bounds.reserve:
            return _first_waiting(self._queue)
        heads = (_first_waiting(queue) for queue in self._by_key.values())
        admitted = [w for w in heads if w is not None and self._admits(bounds, w.key, 1)]
        return min(admitted, key=lambda w: (self._held(w.key), w.order), default=None)
