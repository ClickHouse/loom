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
import math
from collections.abc import Callable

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


def quarter_reserve(size: int) -> int:
    """R for a pool of `size` units: its share at LOOM_TENANT_POOL_RESERVE."""
    return min(size, math.ceil(size * reserve_fraction()))


def no_reserve(size: int) -> int:
    """R for a pool that keeps none."""
    return 0


class _Waiter:
    __slots__ = ("future", "key")

    def __init__(self, key: str | None, future: asyncio.Future[None]) -> None:
        self.key = key
        self.future = future


class TenantPool:
    """One per-process pool of `size()` units (0: no limit), `reserve(size)` of them kept
    for keys holding at most the floor, and the units each key holds."""

    def __init__(
        self,
        size: Callable[[], int],
        *,
        reserve: Callable[[int], int] = quarter_reserve,
        floor: int = 1,
    ) -> None:
        self.size = size
        self.reserve = reserve
        self.floor = floor
        self.in_use = 0
        self.held: dict[str, int] = {}
        self._waiters: list[_Waiter] = []

    @property
    def waiters(self) -> int:
        return sum(1 for w in self._waiters if not w.future.done())

    def bounds(self) -> tuple[int, int, int]:
        """S, R and f now; S = 0 is no limit."""
        size = self.size()
        if size <= 0:
            return 0, 0, 0
        reserve = self.reserve(size)
        return size, reserve, max(self.floor, -(-reserve // FLOOR_SHARE))

    def unreserved(self) -> int:
        """S - R, at least 1: the most one ask may take; 0 = no limit."""
        size, reserve, _ = self.bounds()
        return max(1, size - reserve) if size else 0

    def admits(self, key: str | None, n: int = 1) -> bool:
        """Whether the rule lets `key` take `n` more units now. A key not known yet
        (None) needs room alone: the request claims the units once it knows its key."""
        return self._admits(self.bounds(), key, n)

    def _admits(self, bounds: tuple[int, int, int], key: str | None, n: int) -> bool:
        size, reserve, floor = bounds
        if not size:
            return True
        if self.in_use + n > size:
            return False
        if key is None or self.in_use + n <= size - reserve:
            return True
        return self.held.get(key, 0) + n <= floor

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
        waiter = _Waiter(key, asyncio.get_running_loop().create_future())
        self._waiters.append(waiter)
        try:
            async with asyncio.timeout(timeout_s):
                await waiter.future
        except TimeoutError:
            if waiter.future.done() and not waiter.future.cancelled():
                return True  # handed over as the wait ended
            self._waiters.remove(waiter)
            return False
        except BaseException:
            if waiter.future.done() and not waiter.future.cancelled():
                self.give(key)
            else:
                self._waiters.remove(waiter)
            raise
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
        """Whether `key` would wait for a unit now."""
        self._hand_off()
        return not self.admits(key)

    def claimable(self, key: str, n: int) -> bool:
        """Whether the rule would have let `key` take the `n` units a request of it took
        before its key was known."""
        size, reserve, floor = self.bounds()
        if not reserve or self.in_use <= size - reserve:
            return True
        return self.held.get(key, 0) + n <= floor

    def claim(self, key: str, n: int) -> None:
        """Count `n` units taken with no key as `key`'s (`claimable` first)."""
        self.held[key] = self.held.get(key, 0) + n

    def _add(self, key: str | None, n: int) -> None:
        self.in_use += n
        if key is not None:
            self.held[key] = self.held.get(key, 0) + n

    def _hand_off(self) -> None:
        while (waiter := self._next_waiter()) is not None:
            self._waiters.remove(waiter)
            self._add(waiter.key, 1)
            waiter.future.set_result(None)

    def _next_waiter(self) -> _Waiter | None:
        """The waiter a free unit goes to: the one the rule admits whose key holds the
        fewest, the oldest among equals; with no reserve, the oldest."""
        if not self._waiters:
            return None
        bounds = self.bounds()
        chosen: _Waiter | None = None
        for waiter in self._waiters:
            if waiter.future.done() or not self._admits(bounds, waiter.key, 1):
                continue
            if not bounds[1]:
                return waiter
            if chosen is None or self._holding(waiter) < self._holding(chosen):
                chosen = waiter
        return chosen

    def _holding(self, waiter: _Waiter) -> int:
        return self.held.get(waiter.key, 0) if waiter.key is not None else 0
