"""State models of erasures across an org move (tests/unit/_cell_move_model.py has the
protocol).

`erasure`: an erasure of d1 at C1 while precopy passes run and one of d2 at C2 after the
flip; the passes, whose five object steps record the keys the new rows reference, copy the
objects, replace the rows, prune unreferenced recorded keys and record the unit; the
release at each cell, the recovery worker's release and `backfill`; removal; a reverse move
M' opening; an abort; a C2 process of an earlier build. Guarantee: I2, and I7 after an
abort.

`drain`: the delivery drain in `moving`, a settled delivery row, removal, a reverse move's
deletes, and X's keys under org '' in `code_index_state`. Guarantee: I2.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    ADMITS_WRITES,
    I2_C1,
    I2_C2,
    I2_ENDED,
    I5,
    I7_ABORTED,
    SERVES_READS,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

# =======================================================================================
# Erasure
#
# A completion that reads a row recording a move with the cell as source, or C2's
# `source_residue`, records `pass_started` in `move_pass`, and its receipt reads in
# progress until a later pass sets `pass_done` past it; the release that follows each
# commit ending holds writes their audit rows, then clears `move_pass`.
# =======================================================================================

DOCS = frozenset({"d1", "d2"})
PASS_ORDER = {
    "": ("keys", "copy", "rows", "prune", "record", "complete"),
    "pass_done_before_prune": ("keys", "copy", "rows", "complete", "prune", "record"),
    "object_keys_after_copy": ("copy", "keys", "rows", "prune", "record", "complete"),
}
# An erasure whose saga has not completed: its steps or its census still to run.
RUNNING = ("objects", "census", "read_held", "read_free")
# An erasure whose status reads completed: its hold ended, its audit row owed or written.
RELEASED = ("ready", "written", "cleared", "lost", "dropped", "done")


class Erase(NamedTuple):
    dir: str = ""  # "" (M not yet open), open, flipped, done, aborted, reversed once M' opens
    c1: str = "held"  # held (precopy), draining, moving, sealed, moved
    c1_move: bool = False  # C1's row records M with C1 the source
    residue: bool = False  # C2's `source_residue`
    removing: bool = False  # the directory records removal's start
    c2_move: bool = False  # C2's row records M', with C2 the source
    rows1: frozenset[str] = DOCS  # X's document rows at C1
    objs1: frozenset[str] = DOCS  # their objects in C1's bucket
    rows2: frozenset[str] = frozenset()
    objs2: frozenset[str] = frozenset()
    keys: frozenset[str] = frozenset()  # C2's `cell_move_objects` for the unit
    keys1: frozenset[str] = frozenset()  # C1's `cell_move_objects` for the unit, under M'
    rec: frozenset[str] | None = None  # the unit's record at C2
    ps: int = -1  # the current pass's next step in PASS_ORDER, -1: no pass running
    rd: frozenset[str] = frozenset()  # the rows the pass read
    back: bool = False  # a pass of M' has read C2 and not yet replaced C1's copy
    dm: bool = False  # the running pass began in `moving`
    delta: bool = False  # a pass that began in `moving` has ended
    # C1's erasure of d1: "", objects, census, read_held or read_free (its completion read
    # C1's row, recording a hold or none, and has not committed), wait0 (completed, held, no
    # pass begun since), wait1 (a pass begun since), ready (its hold ended), written (its
    # audit row written, `move_pass` still set), cleared (`release_clears_first` only),
    # lost (completed with no hold while no try answered: `backfill` owes its audit row),
    # dropped (its ledger row deleted with that audit row owed), done
    e1: str = ""
    told1: bool = False  # the requester's answer reads completed
    rel1: bool = False  # a commit ended holds at C1 and its release has not run
    pend1: bool = False  # `release_clears_first`: ids the release cleared, held in memory
    e2: str = ""  # C2's erasure of d2, after the flip: as e1
    told2: bool = False
    rel2: bool = False
    pend2: bool = False
    abort: str = ""  # the abort's next step: "3", "4", "5", then done


def _counts(s: Erase, v: str) -> bool:
    """Whether the running pass moves C1's pass counters (`delta_skips_counters`: not in
    `moving`)."""
    return not (v == "delta_skips_counters" and s.c1 == "moving")


def _pass(s: Erase, v: str, out: Steps[Erase]) -> None:
    order = PASS_ORDER.get(v, PASS_ORDER[""])
    counts = _counts(s, v)
    if s.ps == -1 and s.dir == "open" and s.c1 in SERVES_READS:
        e1 = "wait1" if s.e1 == "wait0" and counts else s.e1
        label = "a pass increments pass_started and reads the unit at C1"
        out.go(label, s._replace(ps=0, rd=s.rows1, e1=e1, dm=s.c1 == "moving"))
        return
    if s.ps == -1:
        return
    out.go("the mover crashes mid-pass", s._replace(ps=-1))
    step, nxt = order[s.ps], s.ps + 1 if s.ps + 1 < len(order) else -1
    # pass_done set: the holds it ends are released after the commit
    e1_done = "ready" if s.e1 == "wait1" and counts else s.e1
    delta_done = s.delta or s.dm
    if s.ps == 0 and s.rd == s.rec:
        out.go(
            "the unit is unchanged; pass_done set",
            s._replace(ps=-1, e1=e1_done, rel1=True, delta=delta_done),
        )
    elif step == "keys":
        label = "object step (1) the keys the new rows reference recorded"
        out.go(label, s._replace(ps=nxt, keys=s.keys | s.rd))
    elif step == "copy":
        out.go(
            "object step (2) objects copied", s._replace(ps=nxt, objs2=s.objs2 | (s.rd & s.objs1))
        )
    elif step == "rows":
        out.go("object step (3) the unit's rows replaced", s._replace(ps=nxt, rows2=s.rd))
        label = "object step (3) the unit's rows replaced; C2 keeps rows the read did not write"
        out.go(label, s._replace(ps=nxt, rows2=s.rows2 | s.rd))
        # A refused replacement leaves the unit unrecorded and the pass without pass_done.
        if v == "refused_recopy_sets_done":
            label = "object step (3) refused at C2; the pass goes on to set pass_done"
            out.go(label, s._replace(ps=order.index("complete"), rec=None))
        else:
            label = "object step (3) refused at C2; the unit stays unrecorded, no pass_done"
            out.go(label, s._replace(ps=-1, rec=None))
    elif step == "prune":
        out.go(
            "object step (4) recorded keys the rows do not reference deleted",
            s._replace(ps=nxt, objs2=s.objs2 - (s.keys - s.rd), keys=s.keys & s.rd),
        )
    elif step == "record" and s.rows2 != s.rd:
        # C2 kept rows: F2's count is not the rows written, whether or not C1 also changed
        # during the read, and the pass sets no pass_done.
        label = "object step (5) verification fails, F2's count is not the rows written"
        if v == "c2_mismatch_sets_done":
            out.go(f"{label}; the pass goes on to set pass_done", s._replace(ps=nxt, rec=None))
        else:
            out.go(f"{label}: unrecorded, no pass_done", s._replace(ps=-1, rec=None))
        label = "object step (5) verification fails, C1 also changed during the read (F1 != F3)"
        if v == "read_change_judged_first":
            out.go(
                f"{label}: judged first, unrecorded, holds nothing", s._replace(ps=nxt, rec=None)
            )
        else:
            out.go(
                f"{label}; F2's count is not the rows written: no pass_done",
                s._replace(ps=-1, rec=None),
            )
    elif step == "record":
        out.go("object step (5) the unit recorded", s._replace(ps=nxt, rec=s.rd))
        # C2 holds only the rows the pass read, so pass_done may still end holds.
        label = "object step (5) verification fails, C1 changed during the read: unrecorded"
        out.go(label, s._replace(ps=nxt, rec=None))
    elif step == "complete":
        out.go("pass_done set", s._replace(ps=nxt, e1=e1_done, rel1=True, delta=delta_done))


def _released(s: Erase, cell: str, e: str, pend: bool, rel_ran: bool) -> Erase:
    """s with C<cell>'s erasure at `e` and its pending clear at `pend`; `rel_ran` marks the
    release after that cell's last hold-ending commit as run."""
    if cell == "1":
        return s._replace(e1=e, pend1=pend, rel1=s.rel1 and not rel_ran)
    return s._replace(e2=e, pend2=pend, rel2=s.rel2 and not rel_ran)


def _release(s: Erase, cell: str, v: str, out: Steps[Erase], who: str = "the release") -> None:
    """The release at C<cell>: it selects the holds that ended, writes each one's audit row
    unless `audit_log` holds it, then clears their `move_pass`. `release_clears_first`
    clears first and keeps the ids in memory, which a crash loses."""
    e, pend = (s.e1, s.pend1) if cell == "1" else (s.e2, s.pend2)
    ran = who == "the release"  # the recovery worker's release follows no commit of its own
    at = f"{who} at C{cell}"
    if e == "ready" and v == "release_clears_first":
        label = f"{at} clears the move_pass of the hold that ended"
        out.go(label, _released(s, cell, "cleared", True, False))
    elif e == "ready":
        label = f"{at} writes the audit row of the hold that ended"
        out.go(label, _released(s, cell, "written", False, False))
    elif e == "written":
        out.go(f"{at} clears its move_pass", _released(s, cell, "done", False, ran))
    elif e == "cleared" and pend:
        label = f"{at} writes the audit row of the hold it cleared"
        out.go(label, _released(s, cell, "done", False, ran))
    elif ran:
        out.go(f"{at} finds no hold that ended", _released(s, cell, e, pend, True))
    if pend:
        out.go(f"{who} crashes after its clear", _released(s, cell, e, False, False))


def _worker(s: Erase, v: str, out: Steps[Erase]) -> None:
    """The recovery worker's release at a `held` row that records neither a source nor a
    residue: the one release for a hold a completion recorded after its cell's release."""
    who = "the recovery worker's release"
    ended = ("ready", "written")
    if v == "no_worker_release":
        return
    if s.c1 == "held" and not s.c1_move and (s.e1 in ended or s.pend1):
        _release(s, "1", v, out, who)
    if s.dir in ("flipped", "done") and not s.residue and (s.e2 in ended or s.pend2):
        _release(s, "2", v, out, who)


def _all_released(s: Erase) -> bool:
    """Whether each cell's release has run since the last commit there that ended holds."""
    return not s.rel1 and not s.rel2


def _mover(s: Erase, v: str, out: Steps[Erase]) -> None:
    # In `moving` the fence refuses the release's write; once M is done or abort step 5 has
    # freed its cells, no command of M runs it.
    active = s.dir in ("open", "flipped", "reversed") or s.abort not in ("", "done")
    if s.rel1 and s.c1 not in ("moving", "sealed") and active:
        _release(s, "1", v, out)
    if s.dir == "":
        out.go(
            "precopy opens M: C1's row records M with C1 the source",
            s._replace(dir="open", c1_move=True),
        )
    if s.dir == "open":
        if s.c1 == "held":
            out.go("apply 1: C1 held -> draining", s._replace(c1="draining"))
        if s.c1 == "draining" and s.e1 not in RUNNING:
            out.go("apply 2: every erasure completed; C1 -> moving", s._replace(c1="moving"))
        if s.c1 == "moving" and s.ps == -1 and s.delta and s.rows2 == s.rows1 == s.rec:
            out.go(
                "apply 5-7: the delta ran; the final check passes; C1 -> sealed",
                s._replace(c1="sealed"),
            )
        if s.c1 == "sealed":
            out.go(
                "apply 9-10: the flip; C1 -> moved",
                s._replace(dir="flipped", c1="moved", residue=True),
            )
    if s.dir != "flipped":
        return
    if not s.removing:
        label = "removal records its start on the directory row (at any time after the flip)"
        out.go(label, s._replace(removing=True))
    elif s.rows1:
        out.go("removal deletes X's rows at C1", s._replace(rows1=frozenset()))
    elif s.objs1:
        out.go("removal deletes X's objects at C1", s._replace(objs1=frozenset()))
    elif s.residue:
        # Removal writes the audit rows C1 still owes before it deletes X's ledger rows,
        # which `backfill` needs to write them.
        e2 = "ready" if s.e2 in ("wait0", "wait1") else s.e2
        end = "C2's source_residue = false, its move_id kept"
        if s.e1 == "lost" and v == "removal_skips_owed_receipts":
            label = f"removal deletes X's ledger rows at C1 with an audit row owed; {end}"
            out.go(label, s._replace(residue=False, e2=e2, rel2=True, e1="dropped"))
        elif s.e1 == "lost":
            label = f"removal writes the audit row C1 owes, deletes its ledger rows; {end}"
            out.go(label, s._replace(residue=False, e2=e2, rel2=True, e1="done"))
        else:
            label = f"removal deletes X's ledger rows at C1; {end}"
            out.go(label, s._replace(residue=False, e2=e2, rel2=True))
    elif _all_released(s):
        out.go("moves -> done, the release having cleared every hold", s._replace(dir="done"))
    elif v == "done_before_release":
        out.go("moves -> done while a hold awaits the release", s._replace(dir="done"))


def _reverse(s: Erase, v: str, out: Steps[Erase]) -> None:
    # The opening refuses once removal has started, so C1's rows are whole, and step (2)'s
    # C1 transaction records every key they reference for the pass to prune.
    opens = not s.removing or v == "reverse_after_removal_start"
    # Step (2) writes the audit rows C1 owes before M''s pass replaces C1's ledger rows.
    e1 = "done" if s.e1 == "lost" and v != "reverse_skips_owed_receipts" else s.e1
    if s.dir == "flipped" and s.rows1 | s.objs1 and opens:
        opened = "reverse 1-2: M -> reversed, M' open"
        if e1 != s.e1:
            opened += "; the audit row C1 owes written"
        if v == "reverse_skips_c1_keys":
            out.go(opened, s._replace(dir="reversed", e1=e1))
        else:
            label = f"{opened}; C1 records the keys its rows reference"
            out.go(label, s._replace(dir="reversed", keys1=s.rows1, e1=e1))
    if s.dir == "reversed" and not s.c2_move:
        if v != "residue_cleared_before_move_id":
            label = "reverse 2: C2's row takes M' and clears source_residue"
            out.go(label, s._replace(c2_move=True, residue=False))
        elif s.residue:
            e2 = "ready" if s.e2 in ("wait0", "wait1") else s.e2  # no move recorded: released
            label = "reverse 2: C2's source_residue cleared"
            out.go(label, s._replace(residue=False, e2=e2, rel2=True))
        else:
            out.go("reverse 2: C2's row takes M'", s._replace(c2_move=True))
    if s.c2_move and not s.back:
        e2 = "wait1" if s.e2 == "wait0" else s.e2
        label = "a pass of M' increments pass_started at C2 and reads C2"
        out.go(label, s._replace(back=True, rd=s.rows2, e2=e2))
    if s.back:
        out.go(
            "the pass replaces C1's copy, pruning recorded keys its rows do not reference",
            s._replace(
                back=False,
                rows1=s.rd,
                objs1=(s.objs1 | (s.rd & s.objs2)) - (s.keys1 - s.rd),
                keys1=s.keys1 & s.rd,
                e1="dropped" if s.e1 == "lost" else s.e1,
                e2="ready" if s.e2 == "wait1" else s.e2,
                rel2=True,
            ),
        )


def _abort(s: Erase, v: str, out: Steps[Erase]) -> None:
    first, second = ("4", "3") if v == "abort_clears_move_first" else ("3", "4")
    if s.abort == "" and s.dir == "open":
        # Its takeover's waits outlast the running pass.
        label = "abort 1-2: takes over; its waits outlast the running pass; moves -> aborted"
        out.go(label, s._replace(abort=first, ps=-1, dir="aborted"))
    for step, nxt in ((first, second), (second, "5")):
        if s.abort == step == "3":
            out.go(
                "abort 3: C2 emptied of X",
                s._replace(
                    abort=nxt, rows2=frozenset(), objs2=frozenset(), keys=frozenset(), rec=None
                ),
            )
        if s.abort == step == "4":
            e1 = "ready" if s.e1 in ("wait0", "wait1") else s.e1
            label = "abort 4: C1 -> held, move_id cleared"
            out.go(label, s._replace(abort=nxt, c1="held", c1_move=False, e1=e1, rel1=True))
    if s.abort == "5" and _all_released(s):
        out.go(
            "abort 5: move_cells freed, the release having cleared every hold",
            s._replace(abort="done"),
        )
    elif s.abort == "5" and v == "done_before_release":
        out.go(
            "abort 5: move_cells freed while a hold awaits the release", s._replace(abort="done")
        )


def _complete1(s: Erase, held: bool, v: str) -> tuple[str, Erase]:
    """C1's erasure completes at its census, recording in `move_pass` the hold its
    completion statement read from C1's row, without a lock."""
    census = "the erasure's completion commits"
    if not held:
        label = f"{census}, records no hold, answers completed and writes its audit row"
        return label, s._replace(e1="done", told1=True)
    if v == "audit_at_census":
        return f"{census}, records pass_started and writes its audit row", s._replace(e1="done")
    if v == "answer_ignores_hold":
        label = f"{census} and records pass_started; the requester's answer reads completed"
        return label, s._replace(e1="wait0", told1=True)
    if not s.c1_move:  # abort step 4 ended the hold it read, after the release that followed
        label = f"{census} with the pass_started it read; that hold has ended"
        return label, s._replace(e1="ready")
    if v == "receipt_same_pass":
        label = f"{census} and records pass_started (held until pass_done reaches it)"
        return label, s._replace(e1="wait1")
    label = f"{census} and records pass_started (held until pass_done passes it)"
    return label, s._replace(e1="wait0")


def _requests(s: Erase, v: str, out: Steps[Erase]) -> None:
    if s.e1 == "" and s.c1 in ADMITS_WRITES and s.dir in ("", "open", "aborted"):
        out.go(
            "an erasure of d1 at C1 deletes its row",
            s._replace(e1="objects", rows1=s.rows1 - {"d1"}),
        )
    if s.e1 == "objects":
        out.go(
            "the erasure deletes d1's object at C1", s._replace(e1="census", objs1=s.objs1 - {"d1"})
        )
    held = s.c1_move and v != "no_receipt_hold"
    if s.e1 == "census":
        label = "the census reads zero; the completion statement reads C1's row"
        out.go(label, s._replace(e1="read_held" if held else "read_free"))
    if s.e1 == "read_free":
        out.go(
            "the erasure's completion commits, records no hold; no try answers",
            s._replace(e1="lost"),
        )
    # `backfill`'s audit rule writes no Postgres row, so no state of C1's row stops it.
    if s.e1 == "lost" and v != "backfill_fills_open_rows_only":
        label = "a recovery pass's backfill writes the audit row of a row completed with no hold"
        out.go(label, s._replace(e1="done"))
    if s.e1 in ("read_held", "read_free"):
        out.append(_complete1(s, s.e1 == "read_held", v))
    if s.e2 == "" and s.dir in ("flipped", "done", "reversed"):
        out.go(
            "an erasure of d2 at C2 deletes its row and object",
            s._replace(e2="census", rows2=s.rows2 - {"d2"}, objs2=s.objs2 - {"d2"}),
        )
    # C2's row records a hold: M' with C2 its source, or the residue, or, in
    # `source_role_ignores_cleared_by`, M itself, read as its source.
    named = v == "source_role_ignores_cleared_by" and s.dir == "done"
    held2 = s.c2_move or (s.residue and v != "no_residue_hold") or named
    if s.e2 == "census":
        label = "the census of d2 reads zero; the completion statement reads C2's row"
        out.go(label, s._replace(e2="read_held" if held2 else "read_free"))
    commit = "the completion of d2 commits"
    told = v == "answer_ignores_hold"  # a held erasure's answer reads in progress
    if s.e2 == "read_held" and held2:
        label = f"{commit} and records pass_started (held until C2's row ends it)"
        out.go(label, s._replace(e2="wait0", told2=told))
    elif s.e2 == "read_held":
        label = f"{commit} with the hold it read, which removal's end has ended"
        out.go(label, s._replace(e2="ready", told2=told))
    if s.e2 == "read_free":
        label = f"{commit}, records no hold, answers completed and writes its audit row"
        out.go(label, s._replace(e2="done", told2=True))
    if s.e2 in ("wait0", "wait1") and v == "floor_ends_at_flip":
        out.go(
            "a C2 process of an earlier build answers e2 from the ledger alone",
            s._replace(e2="ready"),
        )
    if s.rel2 and s.dir in ("flipped", "reversed"):  # a command of M or M' runs it at C2
        _release(s, "2", v, out)


def _check(s: Erase) -> None:
    if (s.e1 in RELEASED or s.told1) and "d1" in s.rows2 | s.objs2:
        raise Violation(I2_C2)
    if (s.e2 in RELEASED or s.told2) and "d2" in s.rows1 | s.objs1:
        raise Violation(I2_C1)
    if s.dir == "done" or s.abort == "done":
        erased = {"d1"} if s.e1 not in ("", "objects") else set()
        erased |= {"d2"} if s.e2 else set()
        if erased & (s.rows1 | s.objs1 | s.rows2 | s.objs2):
            raise Violation(I2_ENDED)
    if s.abort == "done" and s.rows2 | s.objs2:
        raise Violation(I7_ABORTED)


def erasure_model(variant: str = "") -> Outcome:
    def steps(s: Erase) -> Steps[Erase]:
        out = Steps[Erase]()
        _pass(s, variant, out)
        _mover(s, variant, out)
        _reverse(s, variant, out)
        _abort(s, variant, out)
        _requests(s, variant, out)
        _worker(s, variant, out)
        return out

    def finished(s: Erase) -> bool:
        moved_on = s.dir in ("done", "aborted") or (s.c2_move and not s.back)
        quiet = s.abort in ("", "done") and s.e1 in ("", "done") and s.e2 in ("", "done")
        return moved_on and quiet

    return explore(
        Erase(), steps, _check, finished, lambda s: s.abort == "" and s.dir != "reversed"
    )


# =======================================================================================
# The delivery drain and the rows it leaves
#
# Step 3 waits until X owes no delivery; a delivery cleared under a token past
# `FIRST_TOKEN` leaves a settled row. Removal and a reverse move's step (2) delete X's rows
# of the `drained` tables and run the link scrubs for each namespace of X, which delete X's
# own keys under org '' and rewrite the shared ones without X.
# =======================================================================================


class Drain(NamedTuple):
    c1: str = "moving"  # moving, flipped (steps 4-10), removing, done, or reversed (M' open)
    owed: bool = True  # X's delivery is owed
    settled: bool = False  # C1 holds X's settled delivery row
    erasure: str = ""  # C2's erasure of X after the flip: "", held (its receipt), done
    own: bool = True  # C1's `code_index_state` holds X's own keys under org ''
    shared: bool = True  # a shared key under org '' there names a memory of X


def _scrubs(s: Drain, by_prefix: bool, skips: bool) -> tuple[bool, bool, str]:
    """X's keys under org '' at C1 after removal's or the reverse move's step, and what the
    step did with them."""
    if by_prefix:
        return False, s.shared, "deletes X's own link keys by their prefixes"
    if skips:
        return s.own, s.shared, "keeps X's link keys"
    return False, False, "runs the link scrubs for each namespace of X"


def drain_model(variant: str = "") -> Outcome:
    def steps(s: Drain) -> Steps[Drain]:
        out = Steps[Drain]()
        if s.owed:
            out.go(
                "the first claim clears X's delivery and deletes its row", s._replace(owed=False)
            )
            label = "a later claim clears X's delivery; the row stays settled"
            out.go(label, s._replace(owed=False, settled=True))
        counted = s.owed or (s.settled and variant == "drain_counts_settled")
        if s.c1 == "moving" and not counted:
            out.go("step 3: X owes no delivery; steps 4-10 flip", s._replace(c1="flipped"))
        if s.c1 == "flipped":
            if not s.erasure:
                out.go(
                    "C2 erases X's content; it completes, its receipt held",
                    s._replace(erasure="held"),
                )
            out.go("removal records its start", s._replace(c1="removing"))
            label = "reverse 1-2: M' opens; C1's transaction deletes X's rows M' does not copy"
            if variant == "reverse_keeps_drained":
                label = "reverse 1-2: M' opens; C1 keeps the rows of the drained tables"
            by_prefix = variant == "reverse_deletes_by_prefix"
            own, shared, what = _scrubs(s, by_prefix, variant == "reverse_keeps_orgless_keys")
            settled = s.settled and variant == "reverse_keeps_drained"
            label = f"{label}; step (2) {what}"
            out.go(label, s._replace(c1="reversed", settled=settled, own=own, shared=shared))
        if s.c1 == "removing" and s.settled and variant != "removal_keeps_drained":
            out.go("removal deletes X's rows of the drained tables too", s._replace(settled=False))
        if s.c1 == "removing" and not s.settled:
            by_prefix = variant == "removal_deletes_by_prefix"
            own, shared, what = _scrubs(s, by_prefix, variant == "removal_skips_orgless_keys")
            label = f"removal {what}; the census at C1, which counts by org, reads zero; done"
            out.go(label, s._replace(c1="done", own=own, shared=shared))
        if s.c1 == "done" and s.erasure == "held":
            out.go("C2's erasure receipt reads completed", s._replace(erasure="done"))
        if s.c1 == "reversed" and s.erasure == "held":
            label = "a pass of M' replaces C1's copy; C2's erasure receipt reads completed"
            out.go(label, s._replace(erasure="done"))
        return out

    def check(s: Drain) -> None:
        if s.erasure == "done" and (s.settled or s.own or s.shared):
            raise Violation(I2_C1)

    def finished(s: Drain) -> bool:
        return s.c1 in ("done", "reversed") and s.erasure != "held"

    return explore(Drain(), steps, check, finished)


MODELS = {"erasure": erasure_model, "drain": drain_model}

BROKEN = (
    # a completion in a pass's middle ends its hold at that pass's pass_done
    ("erasure", "receipt_same_pass", I2_C2),
    # a pass whose replacement was refused sets pass_done
    ("erasure", "refused_recopy_sets_done", I2_C2),
    # a pass whose C2 count differs from the rows written sets pass_done
    ("erasure", "c2_mismatch_sets_done", I2_C2),
    # F1 != F3 is judged first, so a C2 difference is classed C1's change
    ("erasure", "read_change_judged_first", I2_C2),
    # pass_done is set before the erased object is pruned at C2
    ("erasure", "pass_done_before_prune", I2_C2),
    # an object is copied before its key is recorded, so no prune finds it
    ("erasure", "object_keys_after_copy", I2_C2),
    # a completion during the move records no hold
    ("erasure", "no_receipt_hold", I2_C2),
    # the audit row is written at the census, before the hold ends
    ("erasure", "audit_at_census", I2_C2),
    # the requester's answer reads completed while the hold stands
    ("erasure", "answer_ignores_hold", I2_C2),
    # a crash after the release's clear loses the audit rows it owed
    ("erasure", "release_clears_first", I5),
    # backfill skips a row completed with no hold once C1's row changed
    ("erasure", "backfill_fills_open_rows_only", I5),
    # done or abort step 5 ends M while a hold awaits its release
    ("erasure", "done_before_release", I5),
    # removal deletes a ledger row whose audit row is owed
    ("erasure", "removal_skips_owed_receipts", I5),
    # the reverse move's pass replaces a ledger row whose audit row is owed
    ("erasure", "reverse_skips_owed_receipts", I5),
    # a hold recorded after its cell's release is never released
    ("erasure", "no_worker_release", I5),
    # the delta moves no pass counter, so a hold from `draining` never ends
    ("erasure", "delta_skips_counters", I5),
    # C2's erasure records no hold while C1 keeps its copy
    ("erasure", "no_residue_hold", I2_C1),
    # an earlier-build C2 process answers from the ledger alone
    ("erasure", "floor_ends_at_flip", I2_C1),
    # C2 reads the move that cleared it as its source, so a hold outlives M
    ("erasure", "source_role_ignores_cleared_by", I5),
    # abort clears C1's move_id before emptying C2, ending holds early
    ("erasure", "abort_clears_move_first", I2_C2),
    # the reverse move clears the residue before C2's row records M'
    ("erasure", "residue_cleared_before_move_id", I2_C1),
    # C1 records no keys at the reverse opening, so no prune finds the erased object
    ("erasure", "reverse_skips_c1_keys", I2_C1),
    # a reverse move opens after removal started deleting at C1
    ("erasure", "reverse_after_removal_start", I2_C1),
    # the drain waits for a settled row only the sweep deletes, which leaves X out
    ("drain", "drain_counts_settled", I5),
    # removal keeps the drained tables' rows, so its census never reads zero
    ("drain", "removal_keeps_drained", I5),
    # the reverse move keeps the drained tables' rows at C1
    ("drain", "reverse_keeps_drained", I2_C1),
    # removal leaves X's keys under org '' at C1
    ("drain", "removal_skips_orgless_keys", I2_C1),
    # the reverse move leaves X's keys under org '' at C1
    ("drain", "reverse_keeps_orgless_keys", I2_C1),
    # removal deletes X's own keys by prefix and leaves the shared ones naming X
    ("drain", "removal_deletes_by_prefix", I2_C1),
    # the reverse move deletes X's own keys by prefix and leaves the shared ones naming X
    ("drain", "reverse_deletes_by_prefix", I2_C1),
)


@pytest.mark.parametrize("name", list(MODELS))
def test_the_design_keeps_every_guarantee(name: str) -> None:
    assert_holds(MODELS[name]())


@pytest.mark.parametrize(
    ("name", "variant", "violation"), BROKEN, ids=[f"{b[0]}-{b[1]}" for b in BROKEN]
)
def test_each_broken_variant_breaks_its_guarantee(name: str, variant: str, violation: str) -> None:
    assert_breaks(MODELS[name](variant), violation)
