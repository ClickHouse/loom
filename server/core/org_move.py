"""An org's move between cells, as a cell's processes read it (docs/architecture/cells.md,
"Moving an org"). Each process holds the tenancy rows that are not `held` beside its org
registry (`server.core.org_registry`) and answers an org by its row's state: the tenancy
check (`server.auth.tenancy`), the worker passes (`org_registry.work_refused`) and the
ClickHouse mutations (`ch.mutate_org`). This build writes no state but `held`.

A process counts each `ch.mutate_org` call in flight for the orgs it touches, so its
acknowledgement of a change that fenced one of them waits until ClickHouse can no longer run
what the call sent (`org_registry.acknowledge`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import math
import time
from collections.abc import Callable, Collection, Iterator

# The ClickHouse migration whose build reads a tenancy row's move state: every step of a
# move that writes a state waits for every live process of both cells at it or later
# (`instances.every_live_replica_at`). Tied to the file by tests/unit/test_org_move.py.
READER_MIGRATION = 502
# The ClickHouse migration whose build sends every mutation of an org's rows through
# `ch.mutate_org`, which a move also waits for: neither the mutation check nor the in-flight
# count sees a mutation a process sends itself. None while a module still does (the census
# in tests/unit/test_org_move.py lists them), so no move may start
# (`server.cli.cell_move.check_versions` refuses).
MUTATIONS_MIGRATION: int | None = None

HELD = "held"
# The states in which this cell still serves the org (`server.auth.tenancy`).
SERVED = frozenset({"draining", "moving"})
# The states whose calls are answered 409 `WRONG_CELL` naming the peer cell.
ELSEWHERE = frozenset({"moved", "incoming"})
# The states whose org this cell's worker passes and sweeps leave out.
REFUSES_WORK = frozenset({"moving", "sealed", "moved", "incoming"})
# The states in which a process may still send a ClickHouse mutation of the org.
MUTABLE = frozenset({HELD, "draining"})
# The key a call that names no org is counted under: it may touch any org.
ANY_ORG = "*"
# The states that refuse such a call. A `moved` row is never deleted, and its org's rows
# left here are residue no reader is served and removal deletes, so a statement over every
# org's rows may touch them.
FENCES_ANY = frozenset({"moving", "sealed", "incoming"})


def sql_list(states: Collection[str]) -> str:
    """`states` as the items of a SQL `IN (...)`."""
    return ", ".join(f"'{state}'" for state in sorted(states))


@dataclasses.dataclass(frozen=True)
class Listing:
    """A tenancy row that is not `held`, as a process holds it."""

    state: str
    peer_cell: str
    peer_host: str


_ids = itertools.count()
# Each counted call's orgs, and until when it counts (monotonic): inf while it runs.
_in_flight: dict[int, tuple[frozenset[str], float]] = {}
_now = time.monotonic  # the seam the tests replace


def _reset_for_tests() -> None:
    _in_flight.clear()


@contextlib.contextmanager
def counted(orgs: Collection[str], linger_s: float) -> Iterator[Callable[[], None]]:
    """Count the block in flight for `orgs` (`ANY_ORG` for a call that names none) from the
    first call of the function it yields, which an attempt makes once its check passed, until
    the block returns. A block that raises once counted stays counted `linger_s` more, the
    longest ClickHouse may still run what it was sent; one refused before any attempt was
    counted sent nothing and is not counted."""
    call = next(_ids)
    named = frozenset(orgs)

    def start() -> None:
        _in_flight.setdefault(call, (named, math.inf))

    try:
        yield start
    except BaseException:
        if call in _in_flight:
            _in_flight[call] = (named, _now() + linger_s)
        raise
    _in_flight.pop(call, None)


def in_flight() -> frozenset[str]:
    """The orgs some counted call may still be mutating."""
    now = _now()
    for call, (_, until) in list(_in_flight.items()):
        if until <= now:
            _in_flight.pop(call, None)
    return frozenset().union(*(orgs for orgs, _ in _in_flight.values()))
