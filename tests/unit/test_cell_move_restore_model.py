"""State model of the end of a move and of the store restores around it
(docs/architecture/cells.md, "Removal" and "Restoring a cell a move names").

From the flip, C1 keeps its whole copy of X, sealed, until removal. Actors: C2's backups
(a backup started an hour or more after the flip holds the copy), `backed-up`, `remove`
(its claim, a read of C2's row before each batch, two batches, the end), the loss of C2's
stores and `loom cell restore` from a backup (rule 1 while a move names C2: seal the row
and stop the move; rule 2 once it ended: refuse a point before an hour past the flip),
`recover` (C2 the authority when its stores hold the copy, else a copy from C1 again while
C1's copy is whole) and the deletion exit, `org.delete`, which the router refuses while
the move is unfinished. Each step is one durable write, so a crash between two steps is a
state the explorer reaches and a re-run goes on from.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    I2_DELETED,
    I5,
    STALE_SOURCE,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

LOST = "restore: X's copy is at no cell and in no backup removal rests on"
ARRIVAL_LOST = "restore: a cell a finished move left X on serves it from a backup lacking it"

# C1's copy of X: whole, partly deleted, or gone.
WHOLE, PART, EMPTY = "whole", "part", "empty"
# C2's stores: holding the copy, lost, restored from a backup that lacks it, X deleted.
HAS, LOSTSTORES, LACKS, DELETED = "has", "lost", "lacks", "deleted"


class S(NamedTuple):
    router: str = "flipped"  # flipped, removing, done
    stopped: bool = False  # a restore's owner holds the move
    recorded: str = ""  # the backup `backed-up` recorded: "", "late", "early"
    late_backup: bool = False  # a C2 backup started an hour past the flip exists
    c1: str = WHOLE
    c2: str = HAS
    c2_row: str = "held"  # held, sealed
    guarded: bool = False  # removal read C2's row held and may delete one batch
    disasters: int = 0


BROKEN = (
    "early_backup",
    "recover_ignores_point",
    "copy_again_after_removal",
    "restore_ignores_arrival",
    "delete_while_stopped",
    "no_copy_again",
)


def model(broken: str = ""):
    def steps(s: S) -> list[tuple[str, S]]:
        out: Steps[S] = Steps()
        # C2's backups and `backed-up`.
        if s.c2 == HAS and not s.late_backup:
            out.go("backup: C2, an hour past the flip", s._replace(late_backup=True))
        if s.router == "flipped" and not s.recorded and not s.stopped:
            if s.late_backup:
                out.go("backed-up: the late backup", s._replace(recorded="late"))
            if broken == "early_backup":
                out.go("backed-up: a backup started at the flip", s._replace(recorded="early"))
        # `remove`.
        if s.router == "flipped" and s.recorded and not s.stopped and s.c1 == WHOLE:
            out.go("remove: claim, removing", s._replace(router="removing"))
        if s.router == "removing" and s.c1 != EMPTY:
            if not s.guarded and s.c2_row == "held" and not s.stopped:
                out.go("remove: read C2's row", s._replace(guarded=True))
            if s.guarded:
                c1 = PART if s.c1 == WHOLE else EMPTY
                out.go(f"remove: delete a batch at C1 ({c1})", s._replace(c1=c1, guarded=False))
        if s.router == "removing" and s.c1 == EMPTY and not s.stopped and s.c2_row == "held":
            out.go("remove: done", s._replace(router="done"))
        # The loss of C2's stores, and `loom cell restore`.
        if s.c2 == HAS and s.disasters == 0:
            out.go("C2 loses its stores", s._replace(c2=LOSTSTORES, disasters=1))
        if s.c2 in (LOSTSTORES, LACKS):
            for label, got in (("a pre-flip backup", LACKS), ("the late backup", HAS)):
                if got == HAS and not s.late_backup:
                    continue
                if s.router == "done":
                    if got == LACKS and broken != "restore_ignores_arrival":
                        continue  # refused: before an hour past the flip
                    out.go(f"restore C2 from {label} (rule 2)", s._replace(c2=got, c2_row="held"))
                else:
                    out.go(
                        f"restore C2 from {label} (rule 1: seal, stop)",
                        s._replace(c2=got, c2_row="sealed", stopped=True, guarded=False),
                    )
        # `recover`.
        if s.stopped and s.c2 in (HAS, LACKS):
            if s.c2 == HAS or broken == "recover_ignores_point":
                out.go("recover: C2 the authority", s._replace(stopped=False, c2_row="held"))
            elif (s.router == "flipped" and broken != "no_copy_again") or (
                broken == "copy_again_after_removal"
            ):
                c2 = HAS if s.c1 == WHOLE else LACKS
                out.go(
                    "recover: copy from C1 again",
                    s._replace(stopped=False, c2_row="held", c2=c2),
                )
        # The deletion exit.
        if s.c2 == HAS and s.c2_row == "held" and not s.stopped:
            if s.router == "done":
                out.go("org.delete", s._replace(c2=DELETED))
        if s.stopped and broken == "delete_while_stopped":
            out.go("org.delete while stopped", s._replace(c2=DELETED, router="done", c1=s.c1))
        return out

    def check(s: S) -> None:
        if s.c2 == DELETED and s.c1 != EMPTY:
            raise Violation(I2_DELETED)
        if s.c1 != WHOLE and s.c2 not in (HAS, DELETED) and not s.late_backup:
            raise Violation(LOST)
        if s.c2_row == "held" and not s.stopped and s.c2 not in (HAS, DELETED, LOSTSTORES):
            raise Violation(ARRIVAL_LOST if s.router == "done" else STALE_SOURCE)

    def finished(s: S) -> bool:
        return (
            s.router == "done"
            and s.c1 == EMPTY
            and s.c2 in (HAS, DELETED)
            and s.c2_row == "held"
            and not s.stopped
        )

    return explore(S(), steps, check, finished)


def test_removal_and_restores_keep_x_whole():
    assert_holds(model())


@pytest.mark.parametrize(
    ("broken", "violation"),
    [
        ("early_backup", LOST),
        ("recover_ignores_point", STALE_SOURCE),
        ("copy_again_after_removal", STALE_SOURCE),
        ("restore_ignores_arrival", ARRIVAL_LOST),
        ("delete_while_stopped", I2_DELETED),
        # C2 lost before any late backup, with C1 whole: only a copy from C1 ends the move.
        ("no_copy_again", I5),
    ],
)
def test_each_broken_variant_fails(broken, violation):
    assert broken in BROKEN
    assert_breaks(model(broken), violation)
