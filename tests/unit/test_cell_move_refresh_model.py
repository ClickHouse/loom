"""State model of refresh targets across an org move (tests/unit/_cell_move_model.py has
the protocol).

Actors: a `REFRESH ... APPEND TO` view on each cell, folding the source rows above its
mark up to its own clock less a lag, with unrelated clocks; the passes copying X's source
rows and target units; a source row that arrives late. A cost or SLI view sums what it
folds; a memory-side view folds into states a second fold leaves as they are. Guarantee:
C2's target folds each copied row once.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    REFRESH_MISSED,
    REFRESH_TWICE,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

LAG, CLOCK_MAX = 1, 5  # a refresh folds rows up to its cell's clock minus LAG


class Refresh(NamedTuple):
    pc: str = "pick"  # "pick", "precopy", "last" (from the seal), "flipped"
    summing: bool = True  # a cost or SLI view; else a memory-side one
    src1: frozenset[int] = frozenset({1})  # watermark values of X's source rows at C1
    now1: int = 2
    hwm1: int = 1  # C1's mark
    tgt1: tuple[int, ...] = (1,)  # the rows C1's target has folded, one twice listed twice
    src2: frozenset[int] = frozenset()
    now2: int = 0
    hwm2: int = -1
    tgt2: tuple[int, ...] = ()
    late: int = 0  # the late row's watermark value; 0 before C1 takes it


def _fold(src: frozenset[int], hwm: int, now: int) -> tuple[int, ...]:
    return tuple(sorted(v for v in src if hwm < v <= now - LAG))


def _steps(s: Refresh, v: str, out: Steps[Refresh]) -> None:
    if s.pc == "pick":
        for summing in (True, False):
            kind = "a cost or SLI view" if summing else "a memory-side view"
            out.go(f"{kind}; C2's clock trails C1's", s._replace(pc="precopy", summing=summing))
            out.go(
                f"{kind}; C2's clock leads C1's",
                s._replace(pc="precopy", summing=summing, now2=4, hwm2=3),
            )
        return
    if s.pc in ("precopy", "last"):
        # For a summing view a pass copies only the rows C2's mark has passed.
        rows = s.src1 - s.src2
        if s.summing and v != "copies_above_c2_mark":
            rows = frozenset(r for r in rows if r <= s.hwm2)
        if rows:
            out.go("a pass copies the source rows", s._replace(src2=s.src2 | rows))
    if s.pc == "precopy":
        # The late row's event time is the first row's; its watermark is C1's clock.
        if not s.late and s.now1 + LAG <= CLOCK_MAX:
            out.go("C1 takes the late row", s._replace(src1=s.src1 | {s.now1}, late=s.now1))
        if s.tgt2 != s.tgt1:
            out.go("a pass replaces the target units from C1", s._replace(tgt2=s.tgt1))
        out.go("the seal: C1 takes no more rows of X", s._replace(pc="last"))
    if s.pc == "last" and s.src2 == s.src1:
        # The last pass copies the target units once C1's mark has passed X's newest row by
        # the column the view folds by: the cost and SLI views fold by `ingested_at`.
        newest = max(s.src1)
        if v == "waits_on_event_time" and s.summing:
            newest = max(1 if r == s.late else r for r in s.src1)
        if s.hwm1 >= newest or (v == "no_c1_refresh_wait" and not s.summing):
            out.go(
                "the target units replaced from C1; the flip", s._replace(pc="flipped", tgt2=s.tgt1)
            )
    if s.now1 < CLOCK_MAX:
        out.go("C1's clock advances", s._replace(now1=s.now1 + 1))
    if s.hwm1 < s.now1 - LAG:
        folded = _fold(s.src1, s.hwm1, s.now1)
        out.go(
            "C1's refresh folds up to its clock",
            s._replace(hwm1=s.now1 - LAG, tgt1=s.tgt1 + folded),
        )
    if s.now2 < CLOCK_MAX:
        out.go("C2's clock advances", s._replace(now2=s.now2 + 1))
    if s.hwm2 < s.now2 - LAG:
        folded = _fold(s.src2, s.hwm2, s.now2)
        tgt2 = tuple(sorted(s.tgt2 + folded))
        out.go("C2's refresh folds up to its clock", s._replace(hwm2=s.now2 - LAG, tgt2=tgt2))


def _check(s: Refresh) -> None:
    if s.pc != "flipped":
        return
    if s.summing and len(set(s.tgt2)) < len(s.tgt2):
        raise Violation(REFRESH_TWICE)
    if s.hwm2 >= max(s.src2) and set(s.tgt2) != s.src2:
        raise Violation(REFRESH_MISSED)


def refresh_model(variant: str = "") -> Outcome:
    def steps(s: Refresh) -> Steps[Refresh]:
        out = Steps[Refresh]()
        _steps(s, variant, out)
        return out

    def finished(s: Refresh) -> bool:
        return s.pc == "flipped" and s.hwm2 >= max(s.src2)

    return explore(Refresh(), steps, _check, finished)


BROKEN = (
    # C2's target is replaced before C1's refresh has folded X's newest row
    ("no_c1_refresh_wait", REFRESH_MISSED),
    # the last pass waits on the late row's event time, not on `ingested_at`
    ("waits_on_event_time", REFRESH_MISSED),
    # a pass copies a source row C2's summing view then folds again
    ("copies_above_c2_mark", REFRESH_TWICE),
)


def test_the_design_keeps_every_guarantee() -> None:
    assert_holds(refresh_model())


@pytest.mark.parametrize(("variant", "violation"), BROKEN, ids=[b[0] for b in BROKEN])
def test_each_broken_variant_breaks_its_guarantee(variant: str, violation: str) -> None:
    assert_breaks(refresh_model(variant), violation)
