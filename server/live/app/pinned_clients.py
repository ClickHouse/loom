"""The long-lived clients a live engine keeps in one process, each connected to the address
vetted for its registration's host: a ClickHouse client, a Postgres pool.

One client per key, which starts (org, source id, generation, host), at most a bound, the
least recently used retired. A client is kept while its host still resolves to the address
it connects to (`Pinned.admits`); another address builds a new one. A newer generation of
a source, or a new client of the same generation and host, retires the older ones, and one
built for an older generation than one held serves only the callers that asked for it. A
retired client closes once no call holds it. Building is shared per key and address, and a
failed build is not kept.
"""

from __future__ import annotations

import asyncio
import functools
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from server.core.background import TaskSet
from server.core.single_flight import SingleFlight
from server.live.app.registrations import Pinned
from server.live.domain.model import SourceRow

# (org, source id, generation, host), then whatever else an engine keys its clients by.
Key = tuple[Any, ...]


@dataclass(slots=True)
class Held[T]:
    client: T
    loop: asyncio.AbstractEventLoop
    # The address the client connects to, pinned when it was built.
    address: str
    # The calls and checks on the client now; a retired client closes after the last.
    users: int = 0
    retired: bool = False
    # Built for a caller of an older generation than one held: kept by no one but its
    # users, and retired after the last.
    stale: bool = False


class PinnedClients[T](ABC):
    """An engine's clients by key. An engine says how it opens and closes one, and may key
    them finer than (org, source id, generation, host)."""

    # The name of the task that closes a retired client.
    close_task: ClassVar[str]

    def __init__(self, max_held: int) -> None:
        self._held: OrderedDict[Key, Held[T]] = OrderedDict()
        self._building: SingleFlight[tuple[Key, str], Held[T]] = SingleFlight()
        self._closing = TaskSet()
        self._max = max_held

    def key(self, row: SourceRow, pinned: Pinned) -> Key:
        """What the client of `row` for `pinned` is kept under."""
        return (row.org, row.source_id, row.generation, pinned.host)

    @abstractmethod
    async def open(self, row: SourceRow, pinned: Pinned) -> T:
        """A new client of `row` connected to `pinned.address`."""

    @abstractmethod
    async def close(self, client: T) -> None:
        """Close a client no call holds any longer, without raising."""

    async def get(self, row: SourceRow, pinned: Pinned) -> Held[T]:
        """The client of `row` at an address `pinned` admits, with one more user, counted
        in the step that finds it live: one retired while its build was awaited is built
        again, so `release` never meets a client that closed under its user."""
        key = self.key(row, pinned)
        while True:
            held = self._held.get(key)
            if (
                held is not None
                and held.loop is asyncio.get_running_loop()
                and pinned.admits(held.address)
            ):
                self._held.move_to_end(key)
            else:
                build = functools.partial(self._build, key, row, pinned)
                held = await self._building.run((key, pinned.address), build)
            if not held.retired:
                held.users += 1
                return held

    def take(self, fits: Callable[[Held[T]], bool]) -> Held[T] | None:
        """The most recently used client of this event loop that `fits`, with one more
        user; None when none does."""
        loop = asyncio.get_running_loop()
        for held in reversed(self._held.values()):
            if held.loop is loop and fits(held):
                held.users += 1
                return held
        return None

    async def _build(self, key: Key, row: SourceRow, pinned: Pinned) -> Held[T]:
        held = Held(await self.open(row, pinned), asyncio.get_running_loop(), pinned.address)
        org, source_id, generation, host = key[:4]
        if any(k[:2] == (org, source_id) and k[2] > generation for k in self._held):
            held.stale = True
            return held
        # The source's older generations, and its clients of this one for the same host at
        # an address the host no longer resolves to.
        replaced = [
            k
            for k in self._held
            if k[:2] == (org, source_id) and (k[2] < generation or k[3] == host)
        ]
        for k in replaced:
            self.retire(self._held.pop(k))
        self._held[key] = held
        while len(self._held) > self._max:
            self.retire(self._held.popitem(last=False)[1])
        return held

    def retire(self, held: Held[T]) -> None:
        held.retired = True
        if held.users == 0:
            self._close(held)

    def _close(self, held: Held[T]) -> None:
        # A client of another event loop (a test's, ended) cannot close here: dropped.
        if held.loop is asyncio.get_running_loop():
            self._closing.spawn(self.close(held.client), name=self.close_task, detached=True)

    def release(self, held: Held[T]) -> None:
        held.users -= 1
        if held.users == 0 and (held.retired or held.stale):
            # Retired, so a caller of the same build that resumes after this builds again.
            self.retire(held)
