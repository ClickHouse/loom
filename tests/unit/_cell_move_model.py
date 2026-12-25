"""Shared parts of the state models of moving an org between cells.

`loom cell move` moves org X from cell C1 to cell C2 under move id M. `precopy` copies X
while C1 serves; `apply` fences C1, copies what changed, seals C1 and flips; `abort` empties
C2 and returns X to C1. C1's `loom.tenancy` row for X goes `held`, `draining`, `moving`,
`sealed`, `moved`; C2's stays `incoming` until step 9c sets it `held`. The directory's
`moves` row goes `open`, `flipping` (9a), `flipped` (9d), then `done` or `aborted`.

Each tests/unit/test_cell_move_*_model.py file holds the models of one mechanism: a state
and the steps its actors can take from it. `explore` runs every interleaving breadth-first
and returns the shortest trace to a broken guarantee. Then I5: every reachable state still
reaches a finished one, and in the models that pass `before_abort` (flip, the three
owners_* stores at C2, erasure and routing) `apply` alone reaches `done` from every state
before an abort. Each BROKEN variant removes one element of the design and must reach the
violation it names.

- I1: every write C1 acknowledged for X is at C2 when C2 commits its first write for X.
- I2: no erased content stays at either cell once the move ends, and no erasure receipt
  completes while a copy may still hold the erased content.
- I3: at most one cell commits writes for X at any instant.
- I4: each cell gets an audit anchor naming M, and C1's own audit rows of X stay.
- I5: after a crash anywhere, re-running the same command reaches `done`, or `abort`
  reaches `aborted`.
- I6: no C1 answer for X starts after C2 commits its first write for X.
- I7: at the flip, X's rows and objects at C2 are exactly the units the move's owner
  recorded; after `abort`, C2 holds nothing of X.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Hashable, Iterable
from typing import Any, NamedTuple


class Violation(Exception):
    """A guarantee broken at a reachable state, or by a step a reachable state enables."""


I1_FLIP = "I1: the flip commits while C1 may hold a write C2 lacks"
I1_C2_FIRST = "I1: C2 commits its first write without every write C1 acknowledged"
I1_FENCE = "I1: the flip commits while C1 holds a write of X that C2 lacks"
I1_ACK = "I1: C1 acknowledges a write of X that C2 lacks after the flip"
I1_LAST = "I1: C1 acknowledges a write of X after the last pass read C1"
I1_DIRTY = "I1: the final check passes while C2 lacks a write C1 acknowledged"
I1_REVERSE = "I1: at the reverse move's flip, C1 lacks a unit M' kept"
I2_C1 = "I2: an erasure receipt completes while C1 holds the erased content"
I2_C2 = "I2: an erasure receipt completes while C2 holds the erased content"
I2_ENDED = "I2: a cell stores erased content once the move has ended"
I2_DELETED = "I2: an org deletion completes while a cell holds X's content"
I3_BOTH = "I3: both cells hold X"
I3_C1_WRITE = "I3: C1 commits a client write while C2 holds X"
I3_C2_WRITE = "I3: C2 commits a client write while C1 holds X"
I4_ANCHORS = "I4: the move finishes without both anchors naming M"
I4_KEPT = "I4: an abort deletes C1's own audit rows of X"
I5 = "I5: a reachable state reaches no finished one"
I5_APPLY = "I5: from a reachable state before any abort, apply reaches no done"
I6_FLIP = "I6: a C1 process serves X after C2's first write"
I6_ROUTED = "I6: C1 serves X after the flip"
I7_ABORTED = "I7: an aborted target holds rows or objects of X"
I7_FLIP = "I7: at the flip, C2's rows and objects of X differ from the recorded units"
I7_LATE = "I7: a superseded run's statement lands in a unit C2 serves"
I7_SERVED = "I7: what C2 serves of X differs from the recorded units"
I7_UNTAGGED = "I7: an untagged insert of X can land at C1 during the handover"
ABORT_HELD = "abort: succeeded with C2 held"
C1_ABORT_LEFT = "abort: C1 holds X while a loom_out_<m> constraint refuses its inserts"
C1_LIFT_LEFT = "lift: C1 holds X while a loom_out_<m> constraint refuses its inserts"
C2_EARLY = "C2 serves X before the flip"
C2_WORK = "C2 takes an item of X before the flip"
MOVE_ROWS_LEFT = "move tables: rows of M outlive the move"
CELLS_TAKEN = "move_cells: another move takes a cell of an unfinished move"
OTHER_ORG_DROPPED = "other org: an acknowledged write of another org is dropped"
REVOKED_MISSING = "revocation: one C1 acknowledged is missing at C2 at 9c"
REVOKED_AFTER_FLIP = "revocation: C1 acknowledges one after the flip"
REVOKED_WEAKER = "revocation: after a copy C2 accepts a token a cell's revocation refused"
REVOKED_LAPSED = "revocation: after a copy C2 refuses a token no unexpired row of the key refused"
REVOKED_FLOOR = "revocation: a narrowing at C2 gives back a token a cell's cutoff refused"
ORG_LIFT_LOST = "revocation: C2 refuses a person the cell that served X let back in"
REFRESH_TWICE = "refresh: C2's target folds a copied row twice"
REFRESH_MISSED = "refresh: C2's target misses a fold of a copied row"
OLD_TOKEN = "routing: C2 accepts a token from an earlier stay of X"
PLACED_DONE = "routing: the placement does not name the authority once done"
PLACED_ABORTED = "routing: the placement does not name the authority after abort"
REG_UNJUDGED = "registry: C2 judges a call of X after the flip without X's registry row"
UNENFORCED = "registry: C2 serves X before 9d while the directory has X suspended"
PAUSE = "window: while C2 answers, the write pause exceeds --max-window plus its path's bound"
STALE_SOURCE = "restore: C2 turns the authority without X's writes as of M's flip"
NO_CELL = "served by no cell: C1's row incoming under M' while C2's row is sealed under M"
CHECK_DROPPED = "table swap: a table at a cell a move names lacks the move's check"

# Tenancy states in which a process answers X, and in which the trigger admits its writes.
SERVES_READS = ("held", "draining", "moving")
ADMITS_WRITES = ("held", "draining")


class Outcome(NamedTuple):
    states: int
    violation: str  # "" when every guarantee holds
    # The shortest run of steps to the state that shows the violation.
    trace: tuple[str, ...]


class Steps[S](list[tuple[str, S]]):
    """The labelled successors of state `s`, in the order the actors offer them."""

    def __init__(self, s: S) -> None:
        super().__init__()
        self._s: Any = s  # a NamedTuple

    def go(self, label: str, **changes: Any) -> None:
        """A step to the state with `changes` applied."""
        self.append((label, self._s._replace(**changes)))


def _trace[S: Hashable](parent: dict[S, tuple[S, str] | None], s: S) -> tuple[str, ...]:
    labels: list[str] = []
    while (link := parent[s]) is not None:
        s, label = link
        labels.append(label)
    return tuple(reversed(labels))


def _reaching[S: Hashable](
    states: Iterable[S],
    back: dict[S, list[tuple[S, str]]],
    goal: Callable[[S], bool],
    edge: Callable[[str], bool],
) -> set[S]:
    """The states from which steps whose labels pass `edge` reach a state `goal` accepts."""
    reach = {s for s in states if goal(s)}
    queue = deque(reach)
    while queue:
        for s, label in back.get(queue.popleft(), ()):
            if s not in reach and edge(label):
                reach.add(s)
                queue.append(s)
    return reach


def explore[S: Hashable](
    init: S,
    steps: Callable[[S], list[tuple[str, S]]],
    check: Callable[[S], None],
    finished: Callable[[S], bool],
    before_abort: Callable[[S], bool] | None = None,
) -> Outcome:
    """Breadth-first search over every interleaving of the actors' steps from `init`.

    `steps(s)` lists the labelled successors of s and raises Violation for a step the
    guarantees forbid; `check(s)` raises Violation for a forbidden state. Then I5, and from
    every state `before_abort` accepts, steps not labelled `abort` must reach a finished
    state it still accepts."""
    parent: dict[S, tuple[S, str] | None] = {init: None}
    queue = deque([init])
    back: dict[S, list[tuple[S, str]]] = {}
    while queue:
        s = queue.popleft()
        try:
            check(s)
            nxt = steps(s)
        except Violation as e:
            return Outcome(len(parent), str(e), _trace(parent, s))
        for label, t in nxt:
            if t not in parent:
                parent[t] = (s, label)
                queue.append(t)
            back.setdefault(t, []).append((s, label))
    reach = _reaching(parent, back, finished, lambda label: True)
    for s in parent:  # in breadth-first order, so the first is the nearest
        if s not in reach:
            return Outcome(len(parent), I5, _trace(parent, s))
    if before_abort is not None:
        reach = _reaching(
            parent,
            back,
            lambda s: finished(s) and before_abort(s),
            lambda label: not label.startswith("abort"),
        )
        for s in parent:
            if before_abort(s) and s not in reach:
                return Outcome(len(parent), I5_APPLY, _trace(parent, s))
    return Outcome(len(parent), "", ())


def _shown(outcome: Outcome) -> str:
    steps = " / ".join(outcome.trace)
    return f"{outcome.violation or 'no violation'} in {outcome.states} states after: {steps}"


def assert_holds(outcome: Outcome) -> None:
    assert outcome.violation == "", _shown(outcome)


def assert_breaks(outcome: Outcome, violation: str) -> None:
    assert outcome.violation == violation, _shown(outcome)
    # An empty trace fails at the first state: any change that stalls the start would pass.
    assert outcome.trace, _shown(outcome)
