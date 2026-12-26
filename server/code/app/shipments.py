"""The two state reads an answer about an entry another Loom instance indexes takes.

Another process applies such an entry's shipments, so a code call reads the entry's state
once before its first read of index rows and once after its last, sequentially
consistent, and builds its freshness from them; a fan-out reads all its members in one
statement each time (`fan_out_round`). Entries this deployment indexes read nothing here.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from server.code.domain.index.repos import externally_indexed, repo_for_namespace
from server.code.domain.index.state import (
    SHIPMENT_KEY,
    IndexState,
    shipment_unfinished,
)
from server.core import request_work
from server.core.ch import sequential_reads
from server.observability import degradations
from server.settings import settings

# The stale_reason of a block whose rows were, or may have been, read while a shipment
# was half applied.
SHIPMENT_UNFINISHED = "shipment_unfinished"


@dataclass(frozen=True)
class ShipmentWatch:
    """What one state read says of an entry's shipments: one half applied, the head, the
    shipment applied last; `unread` when the read failed."""

    unfinished: bool = False
    head: str = ""
    applied: str = ""
    unread: bool = False

    def moved(self, later: ShipmentWatch) -> bool:
        """Whether a shipment was half applied at either read or was applied between
        them (it leaves another last shipment, and often another head)."""
        named = self.unfinished or later.unfinished
        return named or (self.head, self.applied) != (later.head, later.applied)


def watch_of(state: IndexState | None) -> ShipmentWatch:
    """The watch of one state read's rows; `unread` for None."""
    if state is None:
        return ShipmentWatch(unread=True)
    return ShipmentWatch(
        unfinished=shipment_unfinished(state, external=True),
        head=str((state.get("git_head") or {}).get("value") or ""),
        applied=str((state.get(SHIPMENT_KEY) or {}).get("value") or ""),
    )


def external(org: str, ns: str) -> bool:
    """Whether another Loom instance indexes the namespace's entry."""
    return externally_indexed(repo_for_namespace(org, ns))


@dataclass
class Round:
    """One code call's state reads of the externally indexed namespaces it reads, by
    namespace: `before` its first index read, `after` its last (None for a failed read).
    It lasts as long as the request or worker pass that made it. `deferred`: a fan-out
    reads `after` once every member has answered."""

    repo: Any
    org: str
    deferred: bool = False
    before: dict[str, IndexState | None] = field(default_factory=dict)
    after: dict[str, IndexState | None] = field(default_factory=dict)
    # by namespace, the watch of the read the first served build at one head started
    # from (`stable_head.at_stable_head`): a retried attempt's rows are dropped, and the
    # retry moves `before` on to its later read
    built: dict[str, ShipmentWatch] = field(default_factory=dict)
    # ClickHouse's clock in ns at the read before, 0 when no row was read
    clock_ns: int = 0
    # only this task reads `after` for an answer; a task it starts reads none
    owner: asyncio.Task[Any] | None = field(default_factory=asyncio.current_task)
    # the request or worker pass this belongs to; None outside both
    work: request_work.RequestWork | None = field(default_factory=request_work.current)

    def reads_after(self) -> bool:
        """Whether an answer made in this task reads `after` itself."""
        return not self.deferred and asyncio.current_task() is self.owner

    def covers(self, ns: str) -> bool:
        return ns in self.before

    def watch(self, ns: str) -> ShipmentWatch:
        """The watch of the `before` read."""
        return watch_of(self.before.get(ns))

    def latest(self, ns: str) -> IndexState | None:
        """The rows of the newest read of `ns`."""
        return self.after[ns] if ns in self.after else self.before.get(ns)

    def recent(self, ns: str) -> bool:
        """Whether the namespace's last shipment was applied less than
        `ch_read_your_writes_window_s` before the `before` read, on ClickHouse's clock:
        the answer's reads of its rows are then sequentially consistent too."""
        window_ns = float(settings.ch_read_your_writes_window_s) * 1e9
        row = (self.before.get(ns) or {}).get(SHIPMENT_KEY) or {}
        version = int(row.get("version") or 0)
        if window_ns <= 0 or not row.get("value") or not version or not self.clock_ns:
            return False
        return self.clock_ns - version < window_ns

    async def read_before(self, namespaces: list[str]) -> None:
        """Read `before` for those of `namespaces` not read yet, in one statement. A
        failed read is noted and leaves them unread."""
        missing = [ns for ns in dict.fromkeys(namespaces) if ns not in self.before]
        if not missing:
            return
        try:
            with sequential_reads():
                states, clock_ns = await self.repo.state_with_clock(self.org, missing)
        except Exception as err:  # noqa: BLE001 — unknown freshness, not an error
            degradations.partial("code_index", "as_of_unread", err)
            self.before.update(dict.fromkeys(missing))
            return
        self.before.update({ns: states.get(ns, {}) for ns in missing})
        self.clock_ns = clock_ns or self.clock_ns

    async def settle(self, namespaces: list[str]) -> None:
        """Read `after` for those of `namespaces` read before, in one statement. A failed
        read is noted and leaves them unread."""
        wanted = [ns for ns in dict.fromkeys(namespaces) if ns in self.before]
        if not wanted:
            return
        try:
            with sequential_reads():
                states, _ = await self.repo.state_with_clock(self.org, wanted)
        except Exception as err:  # noqa: BLE001 — unknown freshness, not an error
            degradations.partial("code_index", "as_of_unread", err)
            self.after.update(dict.fromkeys(wanted))
            return
        self.after.update({ns: states.get(ns, {}) for ns in wanted})


# The reads of the code call this task serves; a task it starts inherits them.
_ROUND: ContextVar[Round | None] = ContextVar("code_shipment_round", default=None)


def current(org: str) -> Round | None:
    """The call's reads for `org`; None when there are none, or they belong to an earlier
    request or worker pass of this task."""
    rnd = _ROUND.get()
    if rnd is None or rnd.org != org or rnd.work is not request_work.current():
        return None
    return rnd


async def begin(repo: Any, org: str, namespaces: list[str]) -> Round | None:
    """The call's reads, with `before` read for the externally indexed namespaces of
    `namespaces` not read yet (one statement at most); None when it has none."""
    shipped = [ns for ns in dict.fromkeys(namespaces) if external(org, ns)]
    rnd = current(org)
    if not shipped:
        return rnd
    if rnd is None:
        rnd = Round(repo, org)
        _ROUND.set(rnd)
    await rnd.read_before(shipped)
    return rnd


@asynccontextmanager
async def fan_out_round(repo: Any, org: str, namespaces: list[str]) -> AsyncIterator[Round | None]:
    """A fan-out's reads: `before` for its externally indexed members in one statement;
    the members read no `after`, the fan-out does once all answered. None, and no
    statement, when no member is externally indexed."""
    shipped = [ns for ns in dict.fromkeys(namespaces) if external(org, ns)]
    if not shipped:
        yield None
        return
    rnd = Round(repo, org, deferred=True)
    token = _ROUND.set(rnd)
    try:
        await rnd.read_before(shipped)
        yield rnd
    finally:
        _ROUND.reset(token)


def recorded_state(org: str, ns: str) -> IndexState | None:
    """The newest state rows the call read for an externally indexed namespace, None when
    it read none: what a stamp reader takes instead of a read of its own."""
    rnd = current(org)
    return rnd.latest(ns) if rnd is not None else None
