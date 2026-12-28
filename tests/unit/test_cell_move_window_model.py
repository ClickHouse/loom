"""State models of an org move's window, its reverse move and table swaps beside it
(tests/unit/_cell_move_model.py has the protocol).

`window`: the write pause from the `moving` commit, the lift at `--max-window` before 9a,
9b-9c, and the audit anchors. Guarantees: the pause stays within `--max-window` plus the
bound of its path, and I4.

`reverse`: a reverse move M' that hands M's `move_cells` rows and constraints over, M's
removal, an abort of M', restores of C2 while M is flipped or M' is open with `recover`,
and the next move into C1. Guarantees: I1, I4, no untagged insert of X lands at C1 in the
handover, X is always served by one cell, and no rows of M outlive M.

`table_swap`: the migration runner, an operator tool and `loom reconcile`'s projection step
swapping a table beside a move's open, or a reverse move's. Guarantee: no table at a cell a
move names lacks the move's check.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    CELLS_TAKEN,
    CHECK_DROPPED,
    I1_REVERSE,
    I4_ANCHORS,
    I4_KEPT,
    I5,
    I7_UNTAGGED,
    MOVE_ROWS_LEFT,
    NO_CELL,
    PAUSE,
    STALE_SOURCE,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

# =======================================================================================
# The window and the anchors
#
# Time in ticks from the `moving` commit, while C2 answers. 9c writes C2's `org.move_in`
# anchor in its own transaction; removal and a reverse move's opening write C1's
# `org.move_out` before they end M.
# =======================================================================================

# The pause runs to the lift's end or to 9c: each path has its own bound past --max-window.
MAX_WINDOW, LIFT, STEP_MAX, FLIP = 3, 1, 2, 3
# how M ends after the flip: the step that ends it, and the variant that writes the anchor after
WINDOW_ENDS = {
    "done": ("11: removal; done", "anchor_after_move_ends"),
    "reversed": ("a reverse move's (1): M reversed", "anchor_after_reverse_opens"),
}


class Window(NamedTuple):
    t: int = 0  # ticks since the `moving` commit: the write pause
    # window, lifting, lifted, flip, held, flipped, moved, then done or reversed, either one
    # first as "ending" in a variant that writes the anchor after it
    stage: str = "window"
    end: str = ""  # how the move ends, while "ending"
    step: int = 0  # the window's steps before 9a done so far
    el: int = 0  # ticks the running step or lift has taken
    anchor_in: bool = False  # C2's `org.move_in` row naming M
    anchor_out: bool = False  # C1's `org.move_out` row naming M


def _pause(s: Window, bound: int) -> None:
    """The pause ends within its own path's bound past --max-window."""
    if s.t > MAX_WINDOW + bound:
        raise Violation(PAUSE)


def _window_steps(s: Window, v: str, out: Steps[Window]) -> None:
    if s.stage == "window":
        deadline = s.t >= MAX_WINDOW and v != "no_deadline_lift"
        if deadline and (s.el == 0 or v != "deadline_between_steps"):
            out.go("--max-window passed: the lift starts", s._replace(stage="lifting", el=0))
            return
        if s.step < 3:
            if s.el < STEP_MAX:
                out.go(f"window step {s.step} runs a tick", s._replace(t=s.t + 1, el=s.el + 1))
            out.go(f"window step {s.step} ends", s._replace(step=s.step + 1, el=0))
        else:
            out.go("apply 9a: no lift from here", s._replace(stage="flip", el=0))
    elif s.stage == "lifting":
        if s.el < LIFT:
            out.go("the lift runs a tick", s._replace(t=s.t + 1, el=s.el + 1))
        else:
            _pause(s, LIFT)
            out.go("the lift ends: C1 held", s._replace(stage="lifted"))
    elif s.stage == "flip":
        if s.el < FLIP:
            out.go("apply 9b runs a tick", s._replace(t=s.t + 1, el=s.el + 1))
        if s.el > 0:
            _pause(s, FLIP)
            if v == "anchor_after_9c":
                out.go("apply 9c: C2 held; the anchor is written next", s._replace(stage="held"))
            else:
                out.go(
                    "apply 9c: C2 held, with the org.move_in anchor",
                    s._replace(stage="held", anchor_in=True),
                )
    elif s.stage == "held":
        if v == "anchor_after_9c" and not s.anchor_in:
            out.go("the org.move_in anchor commits", s._replace(anchor_in=True))
            out.go(
                "a crash; the re-run reads C2 held and goes on with 9d", s._replace(stage="flipped")
            )
        else:
            out.go("apply 9d: moves -> flipped", s._replace(stage="flipped"))
    elif s.stage == "flipped":
        out.go("10: C1 moved; the release at C1", s._replace(stage="moved"))
    elif s.stage == "moved":
        if not s.anchor_out:
            out.go(
                "removal or a reverse move's opening writes C1's org.move_out",
                s._replace(anchor_out=True),
            )
        for end, (label, late) in WINDOW_ENDS.items():
            if s.anchor_out:
                out.go(label, s._replace(stage=end))
            elif v == late:
                out.go(
                    f"{label}; C1's org.move_out is written next",
                    s._replace(stage="ending", end=end),
                )
    elif s.stage == "ending":
        out.go("C1's org.move_out commits", s._replace(stage=s.end, end="", anchor_out=True))
        out.go(
            "a crash; no command of the move runs after it ends", s._replace(stage=s.end, end="")
        )


def _window_check(s: Window) -> None:
    if s.stage in WINDOW_ENDS and not (s.anchor_in and s.anchor_out):
        raise Violation(I4_ANCHORS)


def window_model(variant: str = "") -> Outcome:
    def steps(s: Window) -> Steps[Window]:
        out = Steps[Window]()
        _window_steps(s, variant, out)
        return out

    def finished(s: Window) -> bool:
        return s.stage in ("done", "reversed", "lifted")

    return explore(Window(), steps, _window_check, finished)


# =======================================================================================
# The reverse move
#
# M' moves X back to C1 while M is `flipped`, once a backup of each C2 store holding M's
# copy is recorded: (1) the directory hands M's `move_cells` rows to M', (2) C1's row goes
# `moved` under M -> `incoming` under M' and the takeover's waits run, (3) `loom_in_<m'>` is
# added at C1, (4) `loom_out_<m>` is dropped. The opening reads M's owner and list, then
# both cells' rows, and (1) compares what it read.
# =======================================================================================


class Reverse(NamedTuple):
    step: str = "1"  # the handover's next step; "copy" once (4) is done
    cells: tuple[str, str] = ("M", "M")  # `move_cells` rows of C1 and C2
    m: str = "flipped"  # M's directory state
    m2: str = ""  # M''s directory state
    c1_row: str = "moved"  # C1's row: moved under M, incoming under M', "back" once aborted
    lin: bool = False  # `loom_in_<m'>` on C1's tables
    lout: bool = True  # `loom_out_<m>` on C1's tables
    copied: bool = False  # an M'-tagged insert landed at C1
    other: str = ""  # a third move asking for C1
    rm: str = ""  # M's removal: "", "started" (recorded on the directory row), "done"
    u1: bool = True  # C1 holds unit u as M recorded it
    judged: bool = False  # M' compared u at C1 with M's record
    m_rows: bool = True  # the cells' move tables hold rows of M
    gate: bool = False  # a backup of each C2 store that holds M's copy is recorded
    c2: str = "whole"  # C2's stores: "whole" (M's copy and C2's writes), "old" (before M's)
    c2_row: str = "held"  # C2's row: held, sealed (by a restore)
    stopped: bool = False  # a restore's token is on the rows; only `recover` takes them
    restores: int = 0  # of C2 to a backup before M's copy, at most two
    ab: str = ""  # the next step of M''s abort: "3" to "5", "done"
    kept: bool = True  # C1's own audit rows of X, from before M
    later: str = ""  # the next move into C1 once M' is aborted: "", "open", "copied"
    # a restore of C2 while M is flipped, before M' opens: "" none or ended, "tok" (its
    # directory write put a recovery's token on M's row), "restored" (C2's row sealed too),
    # "listed" (M's `recover` took the rows and stopped with the token listed), "cleared"
    # (its waits removed the token; it stopped before its 9c)
    m_rec: str = ""
    m_restored: bool = False  # that restore has happened, at most once
    m_ver: int = 0  # changes of M's owner or its list of unwaited owners
    seen: int = -1  # the `m_ver` the opening read before its row reads; -1 before them


def _reverse_end(s: Reverse, v: str, out: Steps[Reverse]) -> None:
    """M''s abort, a restore of C2 while M' is open and `recover`, and the next move."""
    if s.m2 == "open" and s.ab == "":
        if s.restores < 2:
            label = "C2 restored to a backup taken before M's copy; X's row sealed"
            out.go(
                label, s._replace(c2="old", restores=s.restores + 1, c2_row="sealed", stopped=True)
            )
        if s.gate:
            # The recorded backup holds M's move-table rows, which the rule deletes.
            m_rows = s.m_rows or v == "restore_keeps_finished_rows"
            label = "C2 restored to the recorded backup; X's row sealed"
            out.go(label, s._replace(c2="whole", m_rows=m_rows, c2_row="sealed", stopped=True))
    # `recover` refuses while a restored C2 store lacks M's copy.
    if s.stopped and (s.c2 == "whole" or v == "recover_ignores_source_point"):
        out.go(
            "recover takes the rows as an abort of M'",
            s._replace(stopped=False, ab="3", m2="aborted"),
        )
    if s.ab == "" and not s.stopped and s.m2 == "open" and s.c1_row == "incoming":
        if s.step != "done":
            out.go(
                "abort 1-2 of M': the rows taken over; M' -> aborted",
                s._replace(ab="3", m2="aborted"),
            )
    if s.ab == "3":
        kept = s.kept and v != "abort_deletes_kept"
        out.go("abort 3: C1 emptied of X's copied classes", s._replace(ab="4", u1=False, kept=kept))
    if s.ab == "4":
        out.go("abort 4: C2 -> held, move_id cleared", s._replace(ab="5", c2_row="held"))
    if s.ab == "5":
        label = "abort 5: loom_in_<m'> dropped at C1; C1 -> moved; move_cells freed"
        # Before step (2), M's rows are still live on both cells, and the abort deletes them.
        m_rows = s.m_rows and s.step not in ("1", "1b", "2")
        out.go(
            label, s._replace(ab="done", lin=False, c1_row="back", cells=("", ""), m_rows=m_rows)
        )
    if s.ab == "done" and s.later == "":
        lout = s.lout and v == "open_keeps_finished_constraints"
        label = "M'' opens at C1 and drops the constraints of finished moves"
        out.go(label, s._replace(later="open", lout=lout))
    if s.later == "open" and not s.lout:
        out.go("M'' copies into C1", s._replace(later="copied"))


def _reverse_m_recovery(s: Reverse, out: Steps[Reverse]) -> None:
    """A restore of C2 while M is flipped and M' has not opened, and M's `recover`."""
    # The restore writes the directory row first and can stop there, with C2's row held.
    if s.m == "flipped" and s.step in ("1", "1r") and s.rm == "" and not s.m_restored:
        label = "C2 restored to a point past W; its directory write puts a token on M's row"
        out.go(label, s._replace(m_rec="tok", m_restored=True, m_ver=s.m_ver + 1))
    if s.m_rec == "tok":
        out.go(
            "the restore seals C2's row; M's row unchanged",
            s._replace(m_rec="restored", c2_row="sealed"),
        )
    if s.m_rec == "restored":
        label = "M's recover takes the rows, the token listed, and stops before its waits"
        out.go(label, s._replace(m_rec="listed", m_ver=s.m_ver + 1))
    if s.m_rec == "listed":
        label = "M's recover: its waits clear the token; it stops before its 9c"
        out.go(label, s._replace(m_rec="cleared", m_ver=s.m_ver + 1))
    if s.m_rec and s.m == "flipped":
        out.go(
            "M's recover ends: C2's row held naming M again", s._replace(m_rec="", c2_row="held")
        )


def _reverse_steps(s: Reverse, v: str, out: Steps[Reverse]) -> None:
    # Only a backup taken while C2 holds M's copy can be recorded.
    if not s.gate and s.c2 == "whole" and not s.stopped:
        out.go("a backup of each C2 store holding M's copy is recorded", s._replace(gate=True))
    _reverse_m_recovery(s, out)
    _reverse_end(s, v, out)
    if s.stopped or s.ab:
        return
    # The opening refuses a recovery's token as M's owner or listed, and C2's row must read
    # `held` naming M.
    rows = s.c2_row == "held" or v == "opening_skips_row_reads"
    token = s.m_rec in ("tok", "restored", "listed") and v != "opening_reads_ignore_token"
    rows = rows and not token
    if s.step == "1" and s.rm == "" and (s.gate or v == "reverse_without_backup") and rows:
        label = "the opening reads M's owner and list, then C1's and C2's rows"
        out.go(label, s._replace(step="1r", seen=s.m_ver))
    # (1)'s compare-and-set finds the owner and list the opening read and no removal start.
    same = s.m_ver == s.seen or v == "opening_compares_no_owner"
    passes = s.rm == "" and same
    if s.step == "1r" and not passes:
        out.go(
            "(1) finds M's row changed since the reads; the opening reads again",
            s._replace(step="1", seen=-1),
        )
    if s.step == "1r" and passes:
        if v == "cells_freed_then_taken":
            out.go(
                "(1) M -> reversed; move_cells freed",
                s._replace(step="1b", m="reversed", cells=("", "")),
            )
        else:
            out.go(
                "(1) M -> reversed, M' open, move_cells handed to M'",
                s._replace(step="2", m="reversed", m2="open", cells=("M'", "M'")),
            )
    if s.step == "1b" and s.cells == ("", ""):
        out.go("(1b) M' open takes move_cells", s._replace(step="2", m2="open", cells=("M'", "M'")))
    first, second = ("4", "3") if v == "drop_before_add" else ("3", "4")
    if s.step == "2":
        # Once each cell's row names M', these transactions delete M's rows with
        # `loom.move_id` reset.
        label, m_rows = "(2) C1's row: moved under M -> incoming under M'", s.m_rows
        if v != "reverse_keeps_m_rows":
            label, m_rows = f"{label}; M's move-table rows deleted on both cells", False
        out.go(label, s._replace(step="wait", c1_row="incoming", m_rows=m_rows))
    if s.step == "wait":
        out.go("the takeover's waits return on both cells", s._replace(step=first))
    # Removal's start is a compare-and-set on M `flipped` with no M' open.
    if s.rm == "" and s.step in ("1", "1r") and s.m == "flipped" and s.gate and s.m_rec == "":
        out.go("M's removal records its start on the directory row", s._replace(rm="started"))
    if s.rm == "started":
        out.go(
            "M's removal deletes u at C1; moves -> done", s._replace(rm="done", u1=False, m="done")
        )
    if s.step == first or s.step == second:
        nxt = second if s.step == first else "copy"
        if s.step == "3":
            out.go(
                "(3) loom_in_<m'> added to C1's tables, verified", s._replace(step=nxt, lin=True)
            )
        else:
            out.go(
                "(4) loom_out_<m> dropped from C1's tables, verified",
                s._replace(step=nxt, lout=False),
            )
    # An insert tagged M' lands once `loom_out_<m>` is gone; an untagged one (a script, an
    # earlier build) must meet a constraint at every step.
    if not s.lout and not s.copied:
        out.go("an insert tagged M' lands at C1", s._replace(copied=True))
    if not s.lout and not s.lin and s.step != "done":
        raise Violation(I7_UNTAGGED)
    if s.other == "" and s.cells[0] == "":
        out.go(
            "another move takes C1's move_cells row",
            s._replace(other="took", cells=("other", s.cells[1])),
        )
    if s.step == "copy" and not s.judged:
        verdict = "equal to M's record, kept" if s.u1 else "missing, copied from C2"
        out.go(f"M' compares u at C1: {verdict}", s._replace(judged=True, u1=True))
    if s.step == "copy" and s.copied and s.judged:
        if not s.u1:
            raise Violation(I1_REVERSE)
        if s.m_rows:
            raise Violation(MOVE_ROWS_LEFT)
        out.go("M' copies and flips", s._replace(step="done"))


def _reverse_check(s: Reverse) -> None:
    if s.other == "took" and (s.m2 in ("", "open") and s.step != "done"):
        raise Violation(CELLS_TAKEN)
    if s.c2_row == "held" and s.c2 == "old":
        raise Violation(STALE_SOURCE)
    if not s.kept:
        raise Violation(I4_KEPT)
    if s.ab == "done" and s.m_rows:
        raise Violation(MOVE_ROWS_LEFT)
    if s.c1_row == "incoming" and s.c2_row == "sealed" and not s.stopped and s.ab == "":
        raise Violation(NO_CELL)


def reverse_model(variant: str = "") -> Outcome:
    def steps(s: Reverse) -> Steps[Reverse]:
        out = Steps[Reverse]()
        _reverse_steps(s, variant, out)
        return out

    def finished(s: Reverse) -> bool:
        return s.step == "done" or s.later == "copied" or s.m == "done"

    return explore(Reverse(), steps, _reverse_check, finished)


# =======================================================================================
# The `table_swap` race
#
# The open writes the cell's tenancy row, then reads the catalog, refusing while a twin
# stands, then adds the move's check. The runner and the tool create their twin from the
# target DDL, which holds no check, then read the tenancy and refuse on a row of an
# unfinished move; the projection step creates its twin `AS` the live table, which copies
# the checks standing then. The second start is a reverse move's opening over C1's kept
# `moved` row, under which the projection step goes on.
# =======================================================================================


class TableSwap(NamedTuple):
    opened: int = 0  # the open's steps done, in its order
    row: bool = False  # a tenancy row of the cell names an unfinished move
    kept: bool = False  # that row is the `moved` row M kept, which a reverse opening turns
    reverse: bool = False  # the second start: the opening is a reverse move's
    constrained: bool = False  # the open added the move's check to both tables
    runner: int = 0  # the runner's steps done; -1 once it refused
    runner_twin: bool = False  # `<a>_rebuild` stands: the runner's twin or its old table
    runner_checked: bool = False  # the runner's table carries the move's check
    tool: int = 0  # the tool's steps done; -1 once it refused
    tool_twin: bool = False  # `<b>_rebuild` or `<b>_pre_rebuild` stands
    tool_checked: bool = False  # the tool's table carries the move's check
    recon: int = 0  # the projection step's steps done; -1 once it refused
    recon_twin: bool = False  # `conversation_threads_rebuild` stands
    recon_copied: bool = False  # its twin copied the move's check at its CREATE
    recon_checked: bool = False  # the projection's table carries the move's check


def _recon_order(v: str) -> tuple[str, ...]:
    if v == "reconcile_reads_before_create":
        return ("read", "create", "exchange", "drop")
    if v == "reconcile_unchecked":
        return ("create", "exchange", "drop")
    return ("create", "read", "exchange", "drop")


def _opening(s: TableSwap, v: str, out: Steps[TableSwap]) -> None:
    order: tuple[str, ...] = ("write", "catalog", "check")
    if v == "open_reads_catalog_before_write":
        order = ("catalog", "write", "check")
    elif v == "catalog_unread" or (v == "reverse_catalog_unread" and s.reverse):
        order = ("write", "check")
    if s.opened >= len(order):
        return
    step, nxt = order[s.opened], s.opened + 1
    if step == "write" and s.reverse:
        label = "the reverse opening turns C1's row `moved` under M into `incoming`"
        out.go(label, s._replace(opened=nxt, row=True, kept=False))
    elif step == "write":
        out.go("the open writes the cell's tenancy row", s._replace(opened=nxt, row=True))
    elif step == "catalog" and not (s.runner_twin or s.tool_twin or s.recon_twin):
        who = "the reverse opening" if s.reverse else "the open"
        out.go(f"{who} syncs and reads the catalog: no twin stands", s._replace(opened=nxt))
    elif step == "check":
        label = "the open adds the move's check to each table; the passes follow"
        if s.reverse:
            label = "the reverse opening adds `loom_in_<m'>` to each table"
        out.go(
            label,
            s._replace(
                opened=nxt,
                constrained=True,
                runner_checked=True,
                tool_checked=True,
                recon_checked=True,
            ),
        )


def _runner(s: TableSwap, v: str, out: Steps[TableSwap]) -> None:
    order = ("create", "read", "exchange", "drop")
    if v == "runner_reads_before_create":
        order = ("read", "create", "exchange", "drop")
    if not 0 <= s.runner < len(order):
        return
    step, nxt = order[s.runner], s.runner + 1
    if step == "create":
        out.go(
            "the runner creates its twin from the target DDL",
            s._replace(runner=nxt, runner_twin=True),
        )
    elif step == "read" and s.row:
        out.go(
            "the runner reads the row, drops its twin and refuses",
            s._replace(runner=-1, runner_twin=False),
        )
    elif step == "read":
        out.go("the runner reads the tenancy: no row", s._replace(runner=nxt))
    elif step == "exchange":
        out.go("the runner exchanges the twin in", s._replace(runner=nxt, runner_checked=False))
    else:
        out.go("the runner drops the old table", s._replace(runner=nxt, runner_twin=False))


def _tool(s: TableSwap, v: str, out: Steps[TableSwap]) -> None:
    order = ("create", "read", "exchange")
    if v == "tool_reads_before_create":
        order = ("read", "create", "exchange")
    if 0 <= s.tool < len(order):
        step, nxt = order[s.tool], s.tool + 1
        if step == "create":
            out.go(
                "the tool creates its twin and copies the table",
                s._replace(tool=nxt, tool_twin=True),
            )
        elif step == "read" and s.row:
            out.go(
                "the tool reads the row, drops its twin and refuses",
                s._replace(tool=-1, tool_twin=False),
            )
        elif step == "read":
            out.go("the tool reads the tenancy: no row", s._replace(tool=nxt))
        else:
            label = "the tool exchanges its twin in and keeps <b>_pre_rebuild"
            out.go(label, s._replace(tool=nxt, tool_checked=False))
    elif s.tool == len(order) and s.tool_twin:
        out.go(
            "the operator drops <b>_pre_rebuild with --drop-pre-rebuild",
            s._replace(tool_twin=False),
        )


def _reconcile(s: TableSwap, v: str, out: Steps[TableSwap]) -> None:
    order = _recon_order(v)
    if not 0 <= s.recon < len(order):
        return
    step, nxt = order[s.recon], s.recon + 1
    if step == "create":
        label = "the projection step creates its twin AS the live table"
        out.go(label, s._replace(recon=nxt, recon_twin=True, recon_copied=s.recon_checked))
    elif step == "read" and s.row and not s.kept:
        label = "the projection step reads the row, drops its twin and refuses"
        out.go(label, s._replace(recon=-1, recon_twin=False))
    elif step == "read" and s.kept:
        out.go("the projection step reads the row M kept and goes on", s._replace(recon=nxt))
    elif step == "read":
        out.go("the projection step reads the tenancy: no row", s._replace(recon=nxt))
    elif step == "exchange":
        label = "the projection step fills its twin and exchanges it in"
        out.go(label, s._replace(recon=nxt, recon_checked=s.recon_copied))
    else:
        out.go("the projection step drops the old table", s._replace(recon=nxt, recon_twin=False))


def table_swap_model(variant: str = "") -> Outcome:
    def steps(s: TableSwap) -> Steps[TableSwap]:
        out = Steps[TableSwap]()
        _opening(s, variant, out)
        _runner(s, variant, out)
        _tool(s, variant, out)
        _reconcile(s, variant, out)
        return out

    def check(s: TableSwap) -> None:
        if s.constrained and not (s.runner_checked and s.tool_checked and s.recon_checked):
            raise Violation(CHECK_DROPPED)

    def finished(s: TableSwap) -> bool:
        done = s.runner in (0, -1, 4) and s.tool in (0, -1, 3)
        return s.constrained and done and s.recon in (0, -1, len(_recon_order(variant)))

    forward = explore(TableSwap(), steps, check, finished)
    if forward.violation:
        return forward
    reverse = explore(TableSwap(row=True, kept=True, reverse=True), steps, check, finished)
    return reverse._replace(states=forward.states + reverse.states)


MODELS = {"window": window_model, "reverse": reverse_model, "table_swap": table_swap_model}

BROKEN = (
    # nothing lifts at --max-window
    ("window", "no_deadline_lift", PAUSE),
    # the deadline is checked only between window steps
    ("window", "deadline_between_steps", PAUSE),
    # a crash between 9c and its anchor leaves C2 with none
    ("window", "anchor_after_9c", I4_ANCHORS),
    # removal ends M before C1's anchor commits
    ("window", "anchor_after_move_ends", I4_ANCHORS),
    # a reverse move records M reversed before C1's anchor commits
    ("window", "anchor_after_reverse_opens", I4_ANCHORS),
    # `loom_out_<m>` is dropped before `loom_in_<m'>` is added
    ("reverse", "drop_before_add", I7_UNTAGGED),
    # `move_cells` is freed and then taken, so another move takes C1 between
    ("reverse", "cells_freed_then_taken", CELLS_TAKEN),
    # M' opens with no recorded backup of C2, then C2 is restored to before M's copy
    ("reverse", "reverse_without_backup", I5),
    # recover takes the rows while C2's restored store lacks M's copy
    ("reverse", "recover_ignores_source_point", STALE_SOURCE),
    # the abort of M' deletes C1's own audit rows of X
    ("reverse", "abort_deletes_kept", I4_KEPT),
    # the next move keeps a finished move's constraint at C1
    ("reverse", "open_keeps_finished_constraints", I5),
    # a restore of the recorded backup brings M's move-table rows back for good
    ("reverse", "restore_keeps_finished_rows", MOVE_ROWS_LEFT),
    # step (2) keeps M's move-table rows
    ("reverse", "reverse_keeps_m_rows", MOVE_ROWS_LEFT),
    # the opening skips C2's row, which a restore sealed
    ("reverse", "opening_skips_row_reads", NO_CELL),
    # (1) compares no owner, so a restore after the reads goes unnoticed
    ("reverse", "opening_compares_no_owner", NO_CELL),
    # the opening passes a recovery's token as M's owner
    ("reverse", "opening_reads_ignore_token", NO_CELL),
    # the runner reads the tenancy before it creates its twin
    ("table_swap", "runner_reads_before_create", CHECK_DROPPED),
    # the tool reads the tenancy before it creates its twin
    ("table_swap", "tool_reads_before_create", CHECK_DROPPED),
    # the open reads the catalog before it writes the tenancy row
    ("table_swap", "open_reads_catalog_before_write", CHECK_DROPPED),
    # the open reads no catalog
    ("table_swap", "catalog_unread", CHECK_DROPPED),
    # the projection step reads the tenancy before it creates its twin
    ("table_swap", "reconcile_reads_before_create", CHECK_DROPPED),
    # the projection step trusts the checks its twin copied and reads nothing
    ("table_swap", "reconcile_unchecked", CHECK_DROPPED),
    # the reverse opening reads no catalog
    ("table_swap", "reverse_catalog_unread", CHECK_DROPPED),
)


@pytest.mark.parametrize("name", list(MODELS))
def test_the_design_keeps_every_guarantee(name: str) -> None:
    assert_holds(MODELS[name]())


@pytest.mark.parametrize(
    ("name", "variant", "violation"), BROKEN, ids=[f"{b[0]}-{b[1]}" for b in BROKEN]
)
def test_each_broken_variant_breaks_its_guarantee(name: str, variant: str, violation: str) -> None:
    assert_breaks(MODELS[name](variant), violation)
