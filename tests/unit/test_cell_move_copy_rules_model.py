"""The copy rules of `loom cell move precopy` (server/cli/cell_move_copy.py) as a state
model on tests/unit/_cell_move_model.py: one unit of X, copied by a run that a crash can
end, again by a later pass, while C1 keeps taking X's writes or deletes the unit's rows.

The copier's steps follow `copy_ch_unit`: C1's fingerprint (F1), the rows, F1 again (F3),
the unit marked unrecorded at C2, C2's copy deleted, the rows inserted under a token of
the owner and the attempt, then C2's count judged against the rows written, F3 against F1
(C1 changed during the read: the unit stays unrecorded and nothing failed) and C2's
fingerprint (F2) against F1, the unit recorded. A Postgres unit (`copy_pg_unit`) deletes,
copies, reads back and records in one transaction. Before a run records its first unit,
the move's first pass clears X at C2, where an earlier move's copy may have left a row in
a unit C1 no longer has. A pass that finds a recorded unit C1 no longer lists deletes it
at C2 (`drop_ch_unit`: marked unrecorded, deleted, then its record; `drop_pg_unit`: one
transaction).

Guarantees: a unit C2 records is the rows C2 holds (I7), C2 holds no row of X outside the
recorded units once the copy is done (I7), a pass that began after C1 deleted rows of X
leaves C2 holding none of them (I2), and a run with one lost answer, one crash and C1
changing the unit during every read still finishes its pass (I5). Each BROKEN variant
removes one rule and reaches the violation it names.
"""

from __future__ import annotations

import dataclasses
from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    I5,
    I7_SERVED,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

FORGOTTEN = "forgotten"
ATTEMPTS = 3
STRAY = "I7: once the copy is done, C2 holds a row of X in a unit no record names"
VANISHED = "I2: a pass that began after C1 deleted rows of X ends with C2 holding them"


@dataclasses.dataclass(frozen=True)
class Rules:
    mark_before_delete: bool = True
    reread: bool = True  # F3
    verify: bool = True  # the rows written and F2
    attempt_in_token: bool = True
    clear_first: bool = True
    moving_fails: bool = False  # a change at C1 during the read counts as a failed attempt
    one_transaction: bool = True  # Postgres
    drop_vanished: bool = True


class S(NamedTuple):
    c1: frozenset[int]
    c2: frozenset[int]
    stray: frozenset[int]  # X's rows at C2 in a unit C1 does not have
    record: str  # "" when absent
    landed: frozenset[str]  # insert tokens C2 deduplicates
    pc: str
    owner: int
    attempt: int
    f1: str
    f3: str
    block: frozenset[int]
    written: int
    changes: int  # C1 writes or deletes left
    erased: frozenset[int]  # X's rows C1 deleted
    fresh: frozenset[int]  # X's rows C1 had deleted when this pass began
    lost: int  # lost answers left
    crashes: int
    passes: int  # precopy passes left after this one


def fp(rows: frozenset[int]) -> str:
    return ",".join(str(r) for r in sorted(rows)) or "-"


INIT = S(
    c1=frozenset({1, 2}),
    c2=frozenset(),
    stray=frozenset({9}),
    record="",
    landed=frozenset(),
    pc="start",
    owner=1,
    attempt=1,
    f1="",
    f3="",
    block=frozenset(),
    written=0,
    changes=1,
    erased=frozenset(),
    fresh=frozenset(),
    lost=1,
    crashes=1,
    passes=1,
)


def _retry(s: S) -> S:
    if s.attempt == ATTEMPTS:
        return s._replace(pc="failed")
    return s._replace(pc="f1", attempt=s.attempt + 1)


def _listed(s: S, rules: Rules, copy: str, drop: str) -> S:
    """A pass's listing of C1's units: the unit is copied while C1 has rows of it, and a
    recorded unit C1 no longer has is deleted at C2."""
    if s.c1:
        return s._replace(pc=copy)
    if rules.drop_vanished and s.record:
        return s._replace(pc=drop)
    return s._replace(pc="done")


def _clickhouse(s: S, rules: Rules) -> S:
    """The copier's next step."""
    match s.pc:
        case "start":
            if rules.clear_first and not s.record:
                return s._replace(pc="list", c2=frozenset(), stray=frozenset())
            return s._replace(pc="list")
        case "list":
            return _listed(s, rules, "f1", "drop mark")
        case "drop mark":
            return s._replace(pc="drop delete", record=FORGOTTEN)
        case "drop delete":
            return s._replace(pc="drop record", c2=frozenset())
        case "drop record":
            return s._replace(pc="done", record="")
        case "f1":
            return s._replace(pc="read", f1=fp(s.c1))
        case "read":
            return s._replace(pc="f3", block=s.c1)
        case "f3":
            return s._replace(pc="mark", f3=fp(s.c1))
        case "mark":
            record = FORGOTTEN if rules.mark_before_delete else s.record
            return s._replace(pc="delete", record=record)
        case "delete":
            return s._replace(pc="insert", c2=frozenset())
        case "insert":
            token = f"{s.owner}/{s.attempt}" if rules.attempt_in_token else f"{s.owner}"
            if token in s.landed:
                return s._replace(pc="judge", written=0)
            return s._replace(
                pc="judge",
                c2=s.c2 | s.block,
                landed=s.landed | {token},
                written=len(s.block),
            )
        case "judge":
            if rules.verify and len(s.c2) != s.written:
                return _retry(s)  # C2 holds other rows than the insert sent
            if rules.reread and s.f3 != s.f1:
                # C1 changed during the read: C2 holds this pass's read, unrecorded.
                return _retry(s) if rules.moving_fails else s._replace(pc="done")
            if rules.verify and fp(s.c2) != s.f1:
                return _retry(s)
            return s._replace(pc="done", record=s.f1)
    raise AssertionError(s.pc)


def _postgres(s: S, rules: Rules) -> S:
    match s.pc:
        case "start":
            if rules.clear_first and not s.record:
                return s._replace(pc="list", c2=frozenset(), stray=frozenset())
            return s._replace(pc="list")
        case "list":
            return _listed(s, rules, "read", "drop")
        case "drop":  # the unit's rows and its record together
            return s._replace(pc="done", c2=frozenset(), record="")
        case "read":  # one snapshot of C1
            return s._replace(pc="delete" if not rules.one_transaction else "commit", block=s.c1)
        case "delete":  # committed on its own
            return s._replace(pc="commit", c2=frozenset())
        case "commit":  # delete, copy, read back and record together
            return s._replace(pc="done", c2=s.block, record=fp(s.block))
    raise AssertionError(s.pc)


def model(store: str, rules: Rules, changes: int = 1) -> tuple:
    copier = _clickhouse if store == "clickhouse" else _postgres

    def steps(s: S) -> list[tuple[str, S]]:
        out: Steps[S] = Steps()
        if s.pc not in ("done", "failed"):
            out.go(f"copy {s.pc}", copier(s, rules))
        if s.pc == "done" and s.passes:
            # A later precopy pass: a new run under a new owner.
            out.go(
                "precopy again",
                s._replace(
                    pc="start",
                    owner=s.owner + 1,
                    attempt=1,
                    passes=s.passes - 1,
                    fresh=s.erased,
                ),
            )
        if s.changes:
            out.go("C1 write", s._replace(c1=s.c1 | {10 + s.changes}, changes=s.changes - 1))
            out.go(
                "C1 delete",
                s._replace(c1=frozenset(), erased=s.erased | s.c1, changes=s.changes - 1),
            )
        if s.pc == "judge" and s.lost and s.written:
            # The insert landed and its answer was lost: the driver sends the same token.
            out.go("answer lost", s._replace(pc="insert", lost=s.lost - 1))
        if s.crashes and s.pc not in ("done", "failed", "start"):
            out.go(
                "crash",
                s._replace(
                    pc="start",
                    owner=s.owner + 1,
                    attempt=1,
                    crashes=s.crashes - 1,
                    fresh=s.erased,
                ),
            )
        return out

    def check(s: S) -> None:
        if s.record not in ("", FORGOTTEN) and s.record != fp(s.c2):
            raise Violation(I7_SERVED)
        if s.pc == "done" and s.stray:
            raise Violation(STRAY)
        if s.pc == "done" and s.c2 & s.fresh:
            raise Violation(VANISHED)

    return INIT._replace(changes=changes), steps, check


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
def test_the_copy_rules_hold(store: str) -> None:
    init, steps, check = model(store, Rules())
    assert_holds(explore(init, steps, check, lambda s: s.pc == "done"))


def test_a_unit_c1_changes_during_every_read_finishes_its_pass() -> None:
    # An org in use writes its current partitions on almost every request: a pass whose
    # every attempt C1 changes still finishes, which it does not when such a read counts
    # as a failed attempt.
    init, steps, check = model("clickhouse", Rules(), changes=ATTEMPTS)
    assert_holds(explore(init, steps, check, lambda s: s.pc == "done"))
    init, steps, check = model("clickhouse", Rules(moving_fails=True), changes=ATTEMPTS)
    assert_breaks(explore(init, steps, check, lambda s: s.pc == "done"), I5)


@pytest.mark.parametrize("dropped", ["reread", "verify"])
def test_either_fingerprint_check_alone_catches_a_write_during_the_read(dropped: str) -> None:
    init, steps, check = model("clickhouse", Rules(**{dropped: False}))
    assert_holds(explore(init, steps, check, lambda s: s.pc == "done"))


BROKEN = [
    # A crash between C2's delete and the record leaves the last pass's record naming rows
    # C2 no longer holds.
    ("clickhouse", Rules(mark_before_delete=False), I7_SERVED),
    # With neither F3 nor F2, a write at C1 between F1 and the read records F1 over rows
    # that differ from it.
    ("clickhouse", Rules(reread=False, verify=False), I7_SERVED),
    # An insert token without the attempt: after a lost answer every later attempt's rows
    # are dropped as the first attempt's, and the unit is never recorded.
    ("clickhouse", Rules(attempt_in_token=False), I5),
    # Without the first pass's clear, an earlier move's row outlives the copy.
    ("clickhouse", Rules(clear_first=False), STRAY),
    ("postgres", Rules(clear_first=False), STRAY),
    # A delete committed apart from its copy leaves the last pass's record over nothing.
    ("postgres", Rules(one_transaction=False), I7_SERVED),
    # A pass that skips a unit C1 no longer lists leaves the copy of rows C1 deleted.
    ("clickhouse", Rules(drop_vanished=False), VANISHED),
    ("postgres", Rules(drop_vanished=False), VANISHED),
]


@pytest.mark.parametrize(("store", "rules", "violation"), BROKEN)
def test_each_broken_rule_reaches_its_violation(store: str, rules: Rules, violation: str) -> None:
    init, steps, check = model(store, rules)
    assert_breaks(explore(init, steps, check, lambda s: s.pc == "done"), violation)
