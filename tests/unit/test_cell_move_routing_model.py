"""State models of routing, the org registry and org deletion across an org move
(tests/unit/_cell_move_model.py has the protocol).

`routing`: two router replicas with cached placements, a C1 and a C2 process with their
state listings and `_held` and `_elsewhere` caches, and a client holding no token, a C1
token or a token from an earlier stay at C2. Guarantees: I6, C2 serves nothing before the
flip, and the placement names the authority once the move ends.

`registry`: the mover's write of X's `loom.orgs` row at C2 after 9a, C2's sync, another
org's registry write at C2, C2 process Q's state read and its worker child, the admin's
updates of X, a create on C2, a restore of C2's Postgres between 9a and 9c, and `abort`.
Guarantees: C2 judges no call of X without its registry row, serves X before 9d only while
X is `active`, and takes no item of X before the flip; 9d is never refused; C2 catches up
with X's row.

`org_delete`: suspension, `org.delete`, the delete worker and the deletion exit against an
open, flipping, done or aborted move. Guarantee: no deletion completes while a cell holds
X's content.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    C2_EARLY,
    C2_WORK,
    I2_DELETED,
    I5,
    I6_ROUTED,
    I7_ABORTED,
    OLD_TOKEN,
    PLACED_ABORTED,
    PLACED_DONE,
    REG_UNJUDGED,
    UNENFORCED,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

# =======================================================================================
# Routing
#
# The placement changes at 9d. A listing change evicts X from a process's caches, and the
# listing answers first. `_elsewhere` entries expire, since a lookup that read no held row
# before 9c can fill one after the refresh that evicted X.
# =======================================================================================


class Route(NamedTuple):
    dir: str = "open"
    c1: str = "held"  # held, sealed, moved
    c2: str = "incoming"  # incoming, held, moved
    placement: str = "C1"  # the directory's placement of X
    r1: str = "C1"  # router replica 1's cached placement
    r2: str = "C1"
    l1: str = "held"  # a C1 process's latest state listing for X ("held": not listed)
    h1: bool = True  # its `_held` holds X
    l2: str = "incoming"  # a C2 process's latest listing
    h2: bool = False  # its `_held` holds X
    e2: bool = False  # its `_elsewhere[X] = C1`
    fill: bool = False  # a C2 lookup read no held row for X; its `_elsewhere` fill pending
    # the client's token: "pick" (not chosen yet), none, c1, c2, c2_old (an earlier stay's)
    tok: str = "pick"
    served: bool = False  # the client was served at C2 after the flip


def _route_c1(s: Route, v: str) -> str:
    """A C1 process's answer for X: "serve", "503", or "wrong" (WRONG_CELL naming C2)."""
    if v == "held_cache_answers" and s.h1:
        return "serve"
    if s.l1 == "sealed":
        return "503"
    if s.l1 == "moved":
        return "wrong"
    return "serve" if s.h1 or s.c1 == "held" else "wrong"


def _route_c2(s: Route) -> str:
    """A C2 process's answer for X: "serve", or "wrong" (WRONG_CELL naming C1)."""
    if s.l2 != "held":
        return "wrong"
    if s.h2:
        return "serve"
    if s.e2:
        return "wrong"
    return "serve" if s.c2 == "held" else "wrong"


def _serve(s: Route, cell: str, v: str, tok: str) -> tuple[str, Route]:
    """The client's request at `cell` with token `tok`: the answer and the next state."""
    if cell == "C2" and tok == "c2_old" and v != "no_since_check":
        return "401: minted before the row's since", s._replace(tok="none")
    answer = _route_c1(s, v) if cell == "C1" else _route_c2(s)
    if answer == "serve":
        if cell == "C1" and s.c2 == "held":
            raise Violation(I6_ROUTED)
        if cell == "C2" and s.c2 != "held":
            raise Violation(C2_EARLY)
        if cell == "C2" and tok == "c2_old":
            raise Violation(OLD_TOKEN)
        new_tok = "c1" if cell == "C1" else "c2"
        return f"{cell} serves", s._replace(tok=new_tok, served=s.served or cell == "C2")
    if answer == "wrong":
        host = "C2" if cell == "C1" else "C1"
        follow = _route_c1(s, v) if host == "C1" else _route_c2(s)
        if follow == "serve":
            return _serve(s._replace(tok="none"), host, v, "none")
        return f"{cell} answers WRONG_CELL naming {host}; there {follow}", s._replace(tok="none")
    return f"{cell} answers {answer}", s


def _route_steps(s: Route, v: str, out: Steps[Route]) -> None:
    if s.tok == "pick":
        for tok in ("none", "c1", "c2_old"):
            out.go(f"the client holds token {tok}", s._replace(tok=tok))
        return
    if s.dir == "open" and s.c1 == "held":
        out.go("apply 1-7: C1 -> sealed", s._replace(c1="sealed"))
    if s.dir == "open" and s.c1 == "sealed" and s.l1 == "sealed":
        placement = "C2" if v == "placement_at_9a" else s.placement
        out.go("apply 9a: moves -> flipping", s._replace(dir="flipping", placement=placement))
    if s.dir == "flipping" and s.c2 == "incoming":
        out.go("apply 9c: C2 -> held, since = now()", s._replace(c2="held"))
        label = "abort: C2 not held; moves -> aborted, C1 held, C2 moved"
        out.go(label, s._replace(dir="aborted", c1="held", c2="moved"))
    if s.dir == "flipping" and s.c2 == "held":
        placement = s.placement if v == "placement_never_changed" else "C2"
        out.go(
            "apply 9d: moves -> flipped, placement C1 -> C2",
            s._replace(dir="flipped", placement=placement),
        )
    if s.dir == "flipped" and s.c1 == "sealed":
        out.go("apply 10: C1 -> moved", s._replace(c1="moved"))
    if s.dir == "flipped" and s.c1 == "moved":
        out.go("apply 11: moves -> done", s._replace(dir="done"))
    if s.r1 != s.placement:
        out.go("router r1 reads the directory", s._replace(r1=s.placement))
    if s.r2 != s.placement:
        out.go("router r2 reads the directory", s._replace(r2=s.placement))
    if s.l1 != s.c1:
        h1 = s.h1 if v == "held_cache_answers" else s.c1 == "held"
        out.go(f"the C1 process lists X {s.c1}", s._replace(l1=s.c1, h1=h1))
    if s.l2 != s.c2:
        out.go(f"the C2 process lists X {s.c2}", s._replace(l2=s.c2, h2=False, e2=False))
    if not (s.h2 or s.e2 or s.fill):
        if s.c2 == "held":
            out.go("a C2 lookup reads X's held row: _held caches X", s._replace(h2=True))
        else:
            out.go("a C2 lookup reads no held row for X", s._replace(fill=True))
    if s.fill:
        out.go("the lookup caches _elsewhere[X] = C1", s._replace(fill=False, e2=True))
    if s.e2 and v != "elsewhere_never_expires":
        out.go("C2's _elsewhere entry expires", s._replace(e2=False))
    if s.tok == "none":
        for name, cell in (("r1", s.r1), ("r2", s.r2)):
            label, t = _serve(s, cell, v, "none")
            out.go(f"the client signs in through {name}: {label}", t)
    elif s.tok in ("c1", "c2", "c2_old"):
        label, t = _serve(s, "C1" if s.tok == "c1" else "C2", v, s.tok)
        if t != s:
            out.go(f"the client's request: {label}", t)


def _route_check(s: Route) -> None:
    if s.dir == "done" and s.placement != "C2":
        raise Violation(PLACED_DONE)
    if s.dir == "aborted" and s.placement != "C1":
        raise Violation(PLACED_ABORTED)


def routing_model(variant: str = "") -> Outcome:
    def steps(s: Route) -> Steps[Route]:
        out = Steps[Route]()
        _route_steps(s, variant, out)
        return out

    def finished(s: Route) -> bool:
        return (s.dir == "done" and s.served) or s.dir == "aborted"

    return explore(Route(), steps, _route_check, finished, lambda s: s.dir != "aborted")


# =======================================================================================
# The org registry at C2
#
# The feed carries X to C2 only from 9d, and `precopy` never copies `loom.orgs`. After 9a
# commits, `apply` writes X's directory row into C2's `loom.orgs`, then runs 9c. Every write
# of a tenancy or registry row takes the advisory lock, then the next `change_seq`, then
# commits (the writer contract), and Q reads every row past its cursor in one read.
# =======================================================================================

COPIED_SEQ = 99  # a `change_seq` from C1's sequence, far above C2's


class Registry(NamedTuple):
    # the directory's `moves` row: "" before the open, "refused", open, flipping (9a),
    # flipped (9d), aborted
    dir: str = ""
    x: str = "active"  # X's directory row: active or suspended
    name: int = 0  # renames of X's directory row
    updates: int = 0  # the admin's updates of X's row: a suspension, a reactivation, a rename
    free: int = 1  # C2's placements left below `placements_max`
    reserved: bool = False  # the open reserved one of them
    created: bool = False  # another org was created on C2
    seq: int = 1  # C2's `loom.orgs_change_seq`
    c2: str = ""  # C2's tenancy row of X: "" until precopy writes it `incoming`
    t_seq: int = 0  # its `change_seq`
    t_taken: int = 0  # `seq_without_writer_lock`: the seq 9c took and has not committed
    row: tuple[str, int] | None = None  # C2's `loom.orgs` row of X: (state, name)
    r_seq: int = 0  # its `change_seq`
    o_seq: int = 0  # the `change_seq` of another org's row C2's sync wrote while M flips
    by_move: bool = False  # the row is the one this move wrote after 9a
    wrote: bool = False  # the run remembers writing it
    entry: bool = False  # X's feed entry lies past C2's sync cursor
    restored: bool = False  # C2's Postgres was restored between 9a and 9c
    q_cur: int = 0  # Q's cursor: the largest `change_seq` it applied
    q_t: str = ""  # the tenancy state Q applied for X
    q_row: tuple[str, int] | None = None  # the registry row Q applied for X
    q_half: int = -1  # `orgs_read_before_tenancy`: the largest seq the first read saw
    served: bool = False  # Q judged a call of X and served it


def _write(t: Registry, tenancy: bool = False, registry: bool = False) -> Registry:
    """`t` written under the writer contract: the advisory lock, the next `change_seq`,
    commit. X's tenancy or registry row, when the write is one of them, takes that seq."""
    seq = t.seq + 1
    t = t._replace(seq=seq)
    if tenancy:
        t = t._replace(t_seq=seq)
    if registry:
        t = t._replace(r_seq=seq)
    return t


def _registry_mover(s: Registry, v: str, out: Steps[Registry]) -> None:
    if s.dir == "":
        if v == "open_reserves_no_slot":
            out.go("plan passes; the directory opens M", s._replace(dir="open"))
        elif s.free > 0:
            label = "plan passes; the directory opens M and reserves a placement on C2"
            out.go(label, s._replace(dir="open", free=s.free - 1, reserved=True))
        else:
            out.go("plan refuses: C2 is at placements_max", s._replace(dir="refused"))
        return
    if s.dir == "open" and s.c2 == "":
        t = _write(s._replace(c2="incoming"), tenancy=True)
        label = "precopy writes C2's row: incoming under M"
        if v == "orgs_copied":
            # Copied as a `fenced` table, the row keeps the `change_seq` C1 gave it.
            t = t._replace(row=(s.x, s.name), r_seq=COPIED_SEQ)
            label += "; it copies X's loom.orgs row with C1's change_seq"
        out.go(label, t)
    if s.dir == "open" and s.c2 == "incoming" and s.x == "active":
        out.go("apply 9a: X active; moves open -> flipping", s._replace(dir="flipping"))
    late = v == "row_written_after_9c"
    done = s.wrote if v == "rerun_skips_row_write" else s.by_move
    if s.dir == "flipping" and (s.c2 == "incoming" or late) and not done:
        label = "apply reads X's directory row after 9a and writes it to C2's loom.orgs"
        out.go(
            label, _write(s._replace(row=(s.x, s.name), by_move=True, wrote=True), registry=True)
        )
    if s.dir == "flipping" and s.c2 == "incoming" and (done or late):
        if v != "seq_without_writer_lock":
            out.go("apply 9c: C2 incoming -> held", _write(s._replace(c2="held"), tenancy=True))
        elif not s.t_taken:
            label = "apply 9c takes the next change_seq without the writer lock"
            out.go(label, s._replace(seq=s.seq + 1, t_taken=s.seq + 1))
        else:
            out.go(
                "apply 9c commits: C2 incoming -> held",
                s._replace(c2="held", t_seq=s.t_taken, t_taken=0),
            )
    if s.dir == "flipping" and s.c2 == "incoming" and not s.restored and not s.t_taken:
        # The backup holds what precopy wrote: C2's row `incoming` and, where precopy copied
        # `loom.orgs`, C1's row of X; the other org's later row is gone. C2's sequence goes
        # back, and its processes start again, so Q's cursor does too: one above the
        # restored sequence would skip the mover's re-written row and 9c.
        row, r_seq = (("active", 0), COPIED_SEQ) if v == "orgs_copied" else (None, 0)
        out.go(
            "C2's Postgres is restored to a backup from before 9a",
            s._replace(
                row=row,
                r_seq=r_seq,
                o_seq=0,
                by_move=False,
                seq=2,
                t_seq=2,
                restored=True,
                q_cur=0,
                q_t="",
                q_row=None,
                q_half=-1,
            ),
        )
    if s.dir == "flipping" and s.c2 == "held":
        # 9d places X on C2 and moves X's feed entry past every cell's cursor.
        entry = s.entry if v == "no_feed_entry_at_flip" else True
        if s.reserved:
            out.go(
                "apply 9d: moves -> flipped; X placed on C2", s._replace(dir="flipped", entry=entry)
            )
        elif s.free > 0:
            label = "apply 9d: moves -> flipped; X takes C2's last placement"
            out.go(label, s._replace(dir="flipped", entry=entry, free=s.free - 1))
    if s.dir in ("open", "flipping") and s.c2 != "held" and not s.t_taken:
        row = s.row if v == "abort_keeps_registry_row" else None
        t = _write(s._replace(c2="moved"), tenancy=True)
        t = t._replace(row=row, by_move=False, dir="aborted")
        if s.reserved:
            t = t._replace(free=s.free + 1, reserved=False)
        out.go("abort: moves -> aborted; C2's rows of X deleted, C2 moved", t)


def _q_read(s: Registry, v: str, out: Steps[Registry]) -> None:
    """Q's state read: every tenancy and registry row past its cursor."""
    t_new = s.t_seq > s.q_cur
    r_new = s.r_seq > s.q_cur and s.row is not None
    o_new = s.o_seq > s.q_cur
    if v != "orgs_read_before_tenancy":
        if t_new or r_new or o_new:
            q_t = s.c2 if t_new else s.q_t
            cur = max(s.q_cur, s.t_seq if t_new else 0, s.r_seq if r_new else 0)
            cur = max(cur, s.o_seq if o_new else 0)
            label = f"Q reads C2's rows past its cursor: X {q_t or 'unlisted'}"
            out.go(label, s._replace(q_t=q_t, q_row=s.row if r_new else s.q_row, q_cur=cur))
    elif s.q_half < 0 and (t_new or r_new or o_new):
        half = max(s.q_cur, s.r_seq if r_new else 0, s.o_seq if o_new else 0)
        label = "Q reads C2's loom.orgs rows past its cursor"
        out.go(label, s._replace(q_row=s.row if r_new else s.q_row, q_half=half))
    elif s.q_half >= 0:
        q_t = s.c2 if t_new else s.q_t
        cur = max(s.q_half, s.t_seq if t_new else 0)
        label = f"Q reads C2's tenancy rows past its cursor: X {q_t or 'unlisted'}"
        out.go(label, s._replace(q_t=q_t, q_cur=cur, q_half=-1))


def _registry_others(s: Registry, v: str, out: Steps[Registry]) -> None:
    # The admin's updates before 9d, each moving X's feed entry past every cell's cursor;
    # from 9a to 9d `org.update` refuses a state other than `active`.
    before = s.dir in ("", "open", "flipping") and s.updates < 3
    if before and (s.dir != "flipping" or v == "suspend_while_flipping"):
        other = "suspended" if s.x == "active" else "active"
        out.go(f"org.update: X {other}", s._replace(x=other, updates=s.updates + 1, entry=True))
    if before and s.name == 0:
        out.go("org.update renames X", s._replace(name=1, updates=s.updates + 1, entry=True))
    if not s.created and s.free > 0:
        out.go("another org is created on C2", s._replace(created=True, free=s.free - 1))
    # C2's sync reads the feed, which lists X only once X is placed on C2.
    if s.entry:
        if s.dir == "flipped":
            label = "C2's sync writes X's directory row to C2's loom.orgs"
            out.go(label, _write(s._replace(row=(s.x, s.name), entry=False), registry=True))
        else:
            out.go("C2's sync reads past X's entry: X is placed on C1", s._replace(entry=False))
    if s.dir == "flipping" and s.o_seq == 0:
        out.go("C2's sync writes another org's loom.orgs row", _write(s._replace(o_seq=s.seq + 1)))
    _q_read(s, v, out)
    admitted = s.q_row is not None and s.q_row[0] == "active"
    if admitted and (s.q_t == "held" or v == "work_refused_skips_incoming"):
        if s.c2 != "held":
            raise Violation(C2_WORK)
    if s.q_t == "held" and admitted and not s.served:
        if s.dir == "flipping" and s.x == "suspended":
            raise Violation(UNENFORCED)
        out.go("Q serves a call of X", s._replace(served=True))


def _registry_check(s: Registry) -> None:
    if s.q_t == "held" and s.q_row is None:
        raise Violation(REG_UNJUDGED)
    if s.dir == "aborted" and s.row is not None:
        raise Violation(I7_ABORTED)


def registry_model(variant: str = "") -> Outcome:
    def steps(s: Registry) -> Steps[Registry]:
        out = Steps[Registry]()
        _registry_mover(s, variant, out)
        _registry_others(s, variant, out)
        return out

    def finished(s: Registry) -> bool:
        if s.dir in ("refused", "aborted"):
            return True
        caught_up = s.row == (s.x, s.name) and s.q_row == s.row
        return s.dir == "flipped" and caught_up and (s.served or s.x == "suspended")

    return explore(Registry(), steps, _registry_check, finished)


# =======================================================================================
# Org deletion across the move
#
# `plan` and 9a require X `active`; from 9a to 9d `org.update` refuses a suspension; the
# router refuses `org.delete` while a move of X is unfinished. Once restores past 9a have
# lost C1's copy and a C2 store, neither `apply` nor `abort` can end the move: the deletion
# exit does, its first directory transaction moving X to `deleting` from `active` as well.
# =======================================================================================


class OrgDelete(NamedTuple):
    org: str = ""  # X at the router: "active", "suspended", "deleting", "deleted"
    dir: str = ""  # the move: "" (before plan), "open", "flipping", "done", "aborted", "refused"
    c1: bool = True  # C1 holds X's content
    c2: bool = False
    lost: bool = False  # restores past 9a lost C1's copy and found a C2 store lacking
    exit: bool = False  # the deletion exit wrote X `deleting`


def _deletion_exit(s: OrgDelete, v: str, out: Steps[OrgDelete]) -> None:
    admits = ("suspended",) if v == "exit_needs_suspension" else ("active", "suspended")
    if s.lost and not s.exit and s.org in admits:
        label = f"the deletion exit's first directory transaction: X {s.org} -> deleting"
        out.go(label, s._replace(org="deleting", exit=True))
    if s.exit and s.c1:
        out.go("the deletion exit deletes X at C1", s._replace(c1=False))
    if s.exit and s.c2:
        out.go("the deletion exit deletes X at C2", s._replace(c2=False))
    if s.exit and not (s.c1 or s.c2) and s.org == "deleting":
        label = "the deletion exit closes M as the placement reads; the deletion completes"
        out.go(label, s._replace(dir="aborted", org="deleted"))


def _org_delete_steps(s: OrgDelete, v: str, out: Steps[OrgDelete]) -> None:
    if s.org == "":
        out.go("X is active", s._replace(org="active"))
        out.go("X is suspended and its deletion accepted", s._replace(org="deleting"))
        return
    if s.dir == "":
        if s.org == "active" or v == "plan_moves_deleting_org":
            out.go("plan passes; M opens", s._replace(dir="open"))
        else:
            out.go("plan refuses: X is not active", s._replace(dir="refused"))
    if s.dir == "open":
        out.go("precopy copies X to C2", s._replace(c2=s.c1))
        if s.c2 and s.org == "active":
            out.go("apply 9a: X active; moves -> flipping", s._replace(dir="flipping"))
    if s.dir == "flipping" and not s.lost:
        out.go("apply flips and removes X at C1", s._replace(dir="done", c1=False))
        out.go("restores lose C1's copy and find a C2 store lacking", s._replace(lost=True))
    if s.dir == "open" or (s.dir == "flipping" and not s.lost):
        out.go("abort empties C2", s._replace(dir="aborted", c2=False))
    if s.org == "active" and s.dir != "flipping":
        out.go("the router suspends X", s._replace(org="suspended"))
    unfinished = s.dir in ("open", "flipping")
    if s.org == "suspended" and (not unfinished or v == "org_delete_during_move"):
        out.go("the router accepts org.delete", s._replace(org="deleting"))
    if s.org == "deleting" and not s.exit:
        if s.dir == "done":
            out.go("the org_delete worker erases X at C2", s._replace(c2=False))
        else:
            out.go("the org_delete worker erases X at C1", s._replace(c1=False))
        if not (s.c2 if s.dir == "done" else s.c1):
            if s.c1 or s.c2:
                raise Violation(I2_DELETED)
            out.go("the deletion completes", s._replace(org="deleted"))
    _deletion_exit(s, v, out)


def org_delete_model(variant: str = "") -> Outcome:
    def steps(s: OrgDelete) -> Steps[OrgDelete]:
        out = Steps[OrgDelete]()
        _org_delete_steps(s, variant, out)
        return out

    def finished(s: OrgDelete) -> bool:
        return s.dir in ("done", "aborted", "refused") and s.org != "deleting"

    return explore(OrgDelete(), steps, lambda s: None, finished)


MODELS = {"routing": routing_model, "registry": registry_model, "org_delete": org_delete_model}

BROKEN = (
    # the placement moves at 9a, so an abort after it leaves X placed on C2
    ("routing", "placement_at_9a", PLACED_ABORTED),
    # 9d leaves the placement on C1
    ("routing", "placement_never_changed", PLACED_DONE),
    # C1's `_held` cache answers X after the listing says sealed
    ("routing", "held_cache_answers", I6_ROUTED),
    # an `_elsewhere` entry filled after the eviction sends X to C1 for good
    ("routing", "elsewhere_never_expires", I5),
    # C2 accepts a token minted during an earlier stay of X
    ("routing", "no_since_check", OLD_TOKEN),
    # 9c commits before C2's loom.orgs holds X's row
    ("registry", "row_written_after_9c", REG_UNJUDGED),
    # a re-run after a restore of C2 skips the row it remembers writing
    ("registry", "rerun_skips_row_write", REG_UNJUDGED),
    # Q's cursor reads loom.orgs and the tenancy in two reads, skipping the row
    ("registry", "orgs_read_before_tenancy", REG_UNJUDGED),
    # 9c's seq is taken outside the lock, so Q's cursor passes it before it commits
    ("registry", "seq_without_writer_lock", I5),
    # a copied C1 change_seq puts every C2 cursor past C2's own writes
    ("registry", "orgs_copied", I5),
    # a suspension in `flipping` never reaches C2, which serves X
    ("registry", "suspend_while_flipping", UNENFORCED),
    # 9d appends no feed entry, so a rename made before it never reaches C2
    ("registry", "no_feed_entry_at_flip", I5),
    # a create fills C2 before 9d, which cannot then be refused
    ("registry", "open_reserves_no_slot", I5),
    # an abort leaves X's row in C2's loom.orgs
    ("registry", "abort_keeps_registry_row", I7_ABORTED),
    # Q's worker child takes an item of X while Q lists X `incoming`
    ("registry", "work_refused_skips_incoming", C2_WORK),
    # the router accepts org.delete while a move of X is unfinished
    ("org_delete", "org_delete_during_move", I2_DELETED),
    # plan moves an org whose deletion is pending
    ("org_delete", "plan_moves_deleting_org", I2_DELETED),
    # the exit refuses an active X, which nobody can suspend from 9a to 9d
    ("org_delete", "exit_needs_suspension", I5),
)


@pytest.mark.parametrize("name", list(MODELS))
def test_the_design_keeps_every_guarantee(name: str) -> None:
    assert_holds(MODELS[name]())


@pytest.mark.parametrize(
    ("name", "variant", "violation"), BROKEN, ids=[f"{b[0]}-{b[1]}" for b in BROKEN]
)
def test_each_broken_variant_breaks_its_guarantee(name: str, variant: str, violation: str) -> None:
    assert_breaks(MODELS[name](variant), violation)
