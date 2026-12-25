"""State model of an org move's dirty set (tests/unit/_cell_move_model.py has the protocol).

Actors: writer W, which updates key r while the mover drains, claims and copies (a request
or a job worker in `draining`, a delivery worker's bookkeeping in `moving`); the mover's
baseline, claim passes and whole-unit copies, which can crash after any step or be
superseded with a claimed-row DELETE still to come; a lift between runs; another table's
unit that C1 writes during every drain read. Guarantee: I1 at the final check, and the
drain ends.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    I1_DIRTY,
    I5,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)


class Dirty(NamedTuple):
    c1: str = "held"
    phase: str = "drain"  # drain, wait1, baseline, passes, wait2, done
    v1: int = 0  # key r's committed version at C1
    v2: int = -1  # its version at C2 (-1: not copied)
    rec: int = -1  # the detection value r's unit recorded at its last full copy
    # r's `cell_move_dirty` row: "", "c" committed, "wu" while W's uncommitted DO UPDATE
    # holds its lock, "wi" W's uncommitted insert, "md" deleted by an uncommitted claim
    mark: str = ""
    claimed: bool = False  # a committed `cell_move_claimed` row for r
    ps: str = ""  # the pass: "", "deleting", "claiming", "claimed", "read", "copied"
    snap: int = -1  # the version the pass's read saw
    w: str = ""  # writer W: "", "unmarked" (passed unmarked), "mark", "marked", "nolock"
    writes: int = 0
    drained: bool = False  # apply 3: X's delivery rows number 0
    lifted: bool = False  # the window lifted once
    stale: str = ""  # a superseded run's DELETE of its claimed rows: "", "pending", "ended"
    rerun: bool = False  # apply crashed in `draining` before its xmax wait; a re-run took over
    forgotten: bool = False  # r's unit is marked unrecorded at C2 (`FORGOTTEN`)
    refused: bool = False  # a baseline re-copy of r's unit was refused once
    whole: int = -1  # the version a whole copy of r's unit read at C1, -1: none in flight
    # another table's unit, replaced in a drain pass while C1 wrote it during its read, so
    # it stays unrecorded until the delta copies it after the fence
    hot: bool = False
    slow: bool = False  # the drain's waits outlast three passes, on every run
    dpass: int = 0  # drain passes ended since `draining`, up to 3
    fails: int = 0  # `read_change_strikes`: that unit's failed verifications in a row
    # the rows of another table that reference r `ON DELETE CASCADE`, unchanged at C1: held
    # at C2 (`kids`), and, under `replace_cascades_children`, recorded as a unit of their own
    kids: bool = False
    krec: bool = False


def _kids(s: Dirty, v: str) -> bool:
    """Whether C2 holds r's children after a C2 transaction that deletes r's rows: the
    design copies them in it, as rows of r's unit."""
    return v != "replace_cascades_children" or not s.krec


def _writer(s: Dirty, v: str, out: Steps[Dirty]) -> None:
    if s.w == "" and s.writes < 2 and (s.c1 != "moving" or not s.drained):
        bookkeeping = s.c1 == "moving"
        unmarked = s.c1 == "held" or (bookkeeping and v == "bookkeeping_unmarked")
        what = "makes a bookkeeping update of r" if bookkeeping else "updates r"
        label = f"W {what}; its trigger reads {s.c1}"
        out.go(label, s._replace(w="unmarked" if unmarked else "mark", writes=s.writes + 1))
    if s.w == "mark":
        if s.mark == "":
            out.go("W's trigger inserts a dirty row", s._replace(w="marked", mark="wi"))
        elif s.mark == "c" and v == "dirty_mark_do_nothing":
            out.go("W's trigger finds the dirty row: DO NOTHING", s._replace(w="nolock"))
        elif s.mark == "c":
            out.go(
                "W's trigger: DO UPDATE takes the dirty row's lock",
                s._replace(w="marked", mark="wu"),
            )
    if s.w in ("unmarked", "marked", "nolock"):
        mark = "c" if s.mark in ("wi", "wu") else s.mark
        out.go("W commits", s._replace(w="", v1=s.v1 + 1, mark=mark))


def _claim_pass(s: Dirty, v: str, out: Steps[Dirty]) -> None:
    free = s.whole < 0 or v == "whole_copy_overlaps_batch"
    if s.ps == "" and s.claimed and v != "rerun_skips_claimed" and free:
        out.go("a run re-copies the claimed key first", s._replace(ps="claimed"))
    elif s.ps == "" and s.mark == "c" and v == "marks_partition_name":
        out.go("the dirty pass deletes unread a mark that names r's partition", s._replace(mark=""))
    elif s.ps == "" and s.mark in ("c", "wu") and free:
        snap = s.v1 if v == "snapshot_before_claim" else -1
        out.go("a claim transaction starts its DELETE", s._replace(ps="deleting", snap=snap))
    if s.ps == "deleting" and s.mark == "c":
        out.go("the claim's DELETE takes the dirty row", s._replace(ps="claiming", mark="md"))
    if s.ps == "claiming":
        claimed = v != "claim_without_claimed"
        out.go("the claim commits", s._replace(ps="claimed", mark="", claimed=s.claimed or claimed))
    if s.ps == "claimed":
        snap = s.snap if v == "snapshot_before_claim" and s.snap >= 0 else s.v1
        claimed = s.claimed and v != "unclaim_before_c2"
        label = "the REPEATABLE READ read of the claimed key"
        out.go(label, s._replace(ps="read", snap=snap, claimed=claimed))
    if s.ps == "read":
        rec = s.v1 if v == "dirty_pass_records_unit" else s.rec
        out.go("C2 commits the key", s._replace(ps="copied", v2=s.snap, rec=rec, kids=_kids(s, v)))
    if s.ps == "copied":
        out.go("C1 deletes the claimed rows", s._replace(ps="", claimed=False, snap=-1))
        if s.stale == "":
            label = "a takeover supersedes the run before its claimed-row DELETE"
            out.go(label, s._replace(ps="", snap=-1, stale="pending"))
    if s.stale == "pending":
        # The DELETE names (move_id, tbl, pk), so it would take a claim the new run made.
        if v == "move_tables_unfenced":
            out.go(
                "the superseded run deletes the claimed rows",
                s._replace(stale="ended", claimed=False),
            )
        else:
            out.go("cell_move_owner refuses the superseded run's DELETE", s._replace(stale="ended"))
    if s.ps != "" or s.whole >= 0:
        mark = "c" if s.mark == "md" else s.mark
        out.go(
            "the mover crashes; a re-run starts", s._replace(ps="", snap=-1, whole=-1, mark=mark)
        )


def _passes(s: Dirty, v: str, out: Steps[Dirty]) -> None:
    _claim_pass(s, v, out)
    alone = s.ps == "" or v == "whole_copy_overlaps_batch"
    if s.forgotten and s.whole < 0 and alone:
        out.go(
            "a pass's whole copy of r's unit, which is unrecorded, reads C1", s._replace(whole=s.v1)
        )
    if s.whole >= 0:
        label = "C2 commits r's unit whole"
        out.go(
            label, s._replace(v2=s.whole, rec=s.whole, forgotten=False, whole=-1, kids=_kids(s, v))
        )
    if s.c1 == "draining" and not s.hot:
        out.go(
            "a drain pass replaces another table's unit; C1 writes it during the read",
            s._replace(hot=True),
        )
    if s.c1 == "draining" and s.dpass < 3 and s.ps == "" and s.whole < 0:
        label = "a drain pass ends"
        if v == "read_change_strikes" and s.hot and s.fails == 2:
            label += "; the unit's third failure in a row stops the run (exit 5); a re-run"
            out.go(label, s._replace(dpass=0, fails=0))
        elif v == "read_change_strikes" and s.hot:
            out.go(
                f"{label}, the unit failed again", s._replace(dpass=s.dpass + 1, fails=s.fails + 1)
            )
        else:
            out.go(label, s._replace(dpass=s.dpass + 1))
    if s.c1 == "moving" and s.hot:
        out.go("the delta copies and verifies that unit, C1's writes fenced", s._replace(hot=False))
    verified = not s.hot or v != "drain_waits_verified"
    waited = not s.slow or s.dpass >= 3
    settled = not s.forgotten and s.whole < 0 and not s.claimed and verified and waited
    if s.c1 == "draining" and s.ps == "" and settled:
        out.go(
            "apply 2: C1 draining -> moving",
            s._replace(c1="moving", phase="wait2", dpass=0, fails=0),
        )
    if s.c1 == "moving" and not s.drained and s.w == "":
        out.go("apply 3: X's delivery rows number 0", s._replace(drained=True))
    claimed = s.claimed and v != "final_check_ignores_claimed"
    recorded = not s.forgotten and not s.hot
    if s.drained and s.ps == "" and s.mark == "" and not claimed and recorded:
        out.go("apply 6: the final check passes", s._replace(phase="done"))


def _mover(s: Dirty, v: str, out: Steps[Dirty]) -> None:
    if s.phase == "drain":
        out.go(
            "apply 1: C1 held -> draining",
            s._replace(c1="draining", phase="wait1", dpass=0, fails=0),
        )
        if not s.slow:
            label = "the drain's waits outlast three passes on every run, as a compaction's can"
            out.go(label, s._replace(slow=True))
    elif s.phase == "wait1":
        if not s.rerun:
            # The takeover ends only the mover's own sessions: a client write stays open.
            out.go(
                "apply crashes before its xmax wait returns; a re-run takes over",
                s._replace(rerun=True),
            )
        skips = v == "no_drain_xmax_wait" or (s.rerun and v == "rerun_skips_fence_wait")
        if s.w != "unmarked" or skips:
            who = "the re-run's" if s.rerun else "the"
            out.go(f"apply 1: {who} xmax wait returns", s._replace(phase="baseline", rerun=False))
    elif s.phase == "baseline" and (s.v1 != s.rec or s.forgotten):
        label = "apply 1: the baseline pass copies r's unit"
        kids = _kids(s, v)
        out.go(
            label,
            s._replace(v2=s.v1, rec=s.v1, forgotten=False, phase="passes", kids=kids, krec=True),
        )
        if s.rec >= 0 and not s.refused:
            # A refused re-copy marks the unit unrecorded first, so a later pass copies it.
            forgotten = v != "refused_recopy_keeps_record"
            label = "apply 1: the baseline's re-copy of r's unit is refused at C2"
            out.go(label, s._replace(forgotten=forgotten, refused=True, phase="passes"))
    elif s.phase == "baseline":
        out.go(
            "apply 1: the baseline pass finds r's unit as last recorded", s._replace(phase="passes")
        )
    elif s.phase == "passes":
        _passes(s, v, out)
    elif s.phase == "wait2" and s.w == "":
        out.go("apply 2: the xmax wait returns", s._replace(phase="passes"))
    # The lift's DELETE of the dirty rows waits for a lock W holds and misses W's
    # uncommitted insert, which commits after it.
    window = s.c1 in ("draining", "moving") and s.phase != "done"
    if window and s.ps == "" and s.whole < 0 and s.mark != "wu" and not s.lifted:
        out.go(
            "lift: C1 -> held; M's dirty and claimed rows deleted",
            s._replace(
                c1="held",
                phase="drain",
                mark="" if s.mark == "c" else s.mark,
                claimed=False,
                drained=False,
                lifted=True,
                rerun=False,
                dpass=0,
                fails=0,
            ),
        )


def _check(s: Dirty) -> None:
    if s.phase == "done" and (s.v2 != s.v1 or not s.kids):
        raise Violation(I1_DIRTY)


def dirty_model(variant: str = "") -> Outcome:
    def steps(s: Dirty) -> Steps[Dirty]:
        out = Steps[Dirty]()
        _writer(s, variant, out)
        _mover(s, variant, out)
        return out

    return explore(Dirty(), steps, _check, lambda s: s.phase == "done")


BROKEN = (
    # W's mark takes no lock, so a claim's DELETE does not wait for W's commit
    ("dirty_mark_do_nothing", I1_DIRTY),
    # the pass's snapshot predates its claim and misses W's write
    ("snapshot_before_claim", I1_DIRTY),
    # the claim moves no key into cell_move_claimed, so a crash before C2's commit loses it
    ("claim_without_claimed", I1_DIRTY),
    # the claimed row is deleted before C2 commits the key, so a crash loses it
    ("unclaim_before_c2", I1_DIRTY),
    # a re-run never re-copies a claimed key
    ("rerun_skips_claimed", I5),
    # the final check passes with a claimed key not yet at C2
    ("final_check_ignores_claimed", I1_DIRTY),
    # a write whose trigger read `held` commits unmarked after the baseline
    ("no_drain_xmax_wait", I1_DIRTY),
    # a re-run's takeover leaves open a write the first run's wait would have outlasted
    ("rerun_skips_fence_wait", I1_DIRTY),
    # a bookkeeping update in `moving` leaves no mark
    ("bookkeeping_unmarked", I1_DIRTY),
    # a key's copy records its whole unit, so the unit's other changes are never copied
    ("dirty_pass_records_unit", I1_DIRTY),
    # a superseded run's DELETE takes a claim the new run made
    ("move_tables_unfenced", I1_DIRTY),
    # a mark under the partition's name is deleted unread
    ("marks_partition_name", I1_DIRTY),
    # a refused re-copy keeps the old rows and the old record
    ("refused_recopy_keeps_record", I1_DIRTY),
    # an older whole-unit read overwrites a batch's newer copy
    ("whole_copy_overlaps_batch", I1_DIRTY),
    # the drain waits for a unit C1 keeps changing
    ("drain_waits_verified", I5),
    # a unit C1 keeps changing stops every run at its third failure
    ("read_change_strikes", I5),
    # children kept as a unit of their own lose their rows when r is replaced
    ("replace_cascades_children", I1_DIRTY),
)


def test_the_design_keeps_every_guarantee() -> None:
    assert_holds(dirty_model())


@pytest.mark.parametrize(("variant", "violation"), BROKEN, ids=[b[0] for b in BROKEN])
def test_each_broken_variant_breaks_its_guarantee(variant: str, violation: str) -> None:
    assert_breaks(dirty_model(variant), violation)
