"""State model of moving one org between cells.

`loom cell move` moves org X from cell C1 to cell C2 under move id M. `precopy` copies X's
units while C1 serves; `apply` fences C1, copies what changed, seals C1 and flips; `abort`
empties C2 and returns X to C1. Each cell's `loom.tenancy` row for X carries the authority:
C1's goes `held`, `draining`, `moving`, `sealed`, `moved`; C2's stays `incoming` until step
9c sets it `held`, which is the switch. The directory's `moves` row goes `open`, `flipping`
at 9a, `flipped` at 9d with the placement, then `done`, or `aborted`. `tenancy_fence` reads
the row inside every Postgres write's transaction and refuses (`LT002`, answered
`ORG_MOVING`) what the state does not admit; the `loom_out_<m>` and `loom_in_<m>`
constraints refuse ClickHouse inserts of X.

Each model is a small state machine of the actors one mechanism involves, explored
breadth-first over every interleaving, with a crash after each durable write where a crash
changes what follows. A step that breaks a guarantee raises Violation and the test reports
the shortest trace to it. Then every reachable state must still reach a finished one (I5).
The guarantees:

- I1: every write C1 acknowledged for X is at C2 when C2 commits its first write for X.
- I2: no erased content is stored at either cell once the move is done, and no erasure
  receipt completes while a copy elsewhere may still hold it.
- I3: at most one cell commits writes for X at any instant.
- I4: the move never removes C1's audit rows for X; each cell gets an anchor naming M.
- I5: after a crash anywhere, re-running the same command reaches `done`, or `abort` reaches
  `aborted`.
- I6: no C1 answer for X starts after C2 commits its first write for X.
- I7: at the flip, X's rows at C2 are exactly the units the move's current owner recorded;
  after `abort`, C2 holds nothing of X.

And: `abort` never succeeds once C2's row says `held`; no restore leaves two cells holding
X; the write pause stays within `--max-window` plus the longer of the lift and 9b-9c; the
placement names the authority once the move is done; a revocation C1 acknowledged is at
C2 before 9c; no other org's write is refused or lost.

Each BROKEN entry removes one element of the mechanism from one model and names the
guarantee that then fails, so every element is shown to be needed. AMENDED holds rules that
several models share, switched by name; each is shown needed the same way. ASSUMPTIONS are
timing bounds the stores cannot enforce, shown needed by a variant that drops them."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Hashable
from typing import Any, NamedTuple

import pytest


class Violation(Exception):
    """A guarantee broken at a reachable state, or by a step a reachable state enables."""


class Outcome(NamedTuple):
    states: int
    violation: str  # "" when every guarantee holds
    trace: tuple[str, ...]  # the shortest run of steps that reaches the violation


Out = list[tuple[str, Any]]


def _trace(parent: dict[Hashable, Any], s: Hashable) -> tuple[str, ...]:
    labels: list[str] = []
    while (link := parent[s]) is not None:
        s, label = link
        labels.append(label)
    return tuple(reversed(labels))


def explore(
    init: Hashable,
    steps: Callable[[Any], Out],
    check: Callable[[Any], None],
    finished: Callable[[Any], bool],
) -> Outcome:
    """Breadth-first search over every interleaving of the actors' steps from `init`.

    `steps(s)` lists the labelled successors of s and raises Violation for a step the
    guarantees forbid; `check(s)` raises Violation for a forbidden state. Then I5: every
    reachable state can still reach a finished one, so no interleaving or crash leaves the
    move where no command completes it."""
    parent: dict[Hashable, Any] = {init: None}
    queue = deque([init])
    back: dict[Hashable, list[Hashable]] = {}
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
            back.setdefault(t, []).append(s)
    reach = {s for s in parent if finished(s)}
    queue = deque(reach)
    while queue:
        for s in back.get(queue.popleft(), ()):
            if s not in reach:
                reach.add(s)
                queue.append(s)
    for s in parent:  # in breadth-first order, so the first is the nearest
        if s not in reach:
            return Outcome(
                len(parent), "I5: a reachable state reaches no finished one", _trace(parent, s)
            )
    return Outcome(len(parent), "", ())


AMENDED = frozenset(
    {
        "held_owner",
        "abort_keeps_c2",
        "unconstrained_insert_guard",
        "restore_refuses_open",
        "restore_aborted_held",
        "restore_rereads",
    }
)

# =======================================================================================
# The flip
#
# `apply` and `abort` against C1 process P, whose cached state can be stale and which can
# lose Postgres, or Postgres and Keeper while its ClickHouse reads work; a C1 CLI, which
# consults no gate; a C1 process of an earlier build; and C2 process Q. `tenancy_fence`
# admits writes in `held` and `draining`, and after `moving` commits the xmax wait outlasts
# every write whose trigger read an earlier state, so the delta holds it. The seal
# acknowledgement waits until every participant lists `sealed` or is gated by its stale
# bound, so no C1 answer starts after 9c. `abort` takes C2's row first: a 9c of the aborted
# run compares the old owner and fails.
# =======================================================================================

SERVES_READS = ("held", "draining", "moving")
ADMITS_WRITES = ("held", "draining")


class Flip(NamedTuple):
    dir: str = "open"  # the directory's `moves` row
    c1: str = "held"  # C1's `loom.tenancy` row for X
    c1_owner: str = "r"  # "r" the apply run, "a" the abort
    c2: str = "incoming"
    c2_owner: str = "r"
    c1_data: int = 0  # client writes C1 acknowledged for X
    c2_data: int = 0  # client writes in the mover's copy at C2
    waited: bool = False  # the xmax wait after the fence write returned
    copied: bool = False  # the delta after that wait committed at C2
    acked: bool = False  # the seal acknowledgement completed
    p_cache: str = "held"  # C1 process P: the state its last cell-state read listed
    p_link: str = "ok"  # "ok", "no_pg", "no_pg_keeper" (its ClickHouse reads still work)
    p_gated: bool = False  # P's stale bound passed: gated cell-wide
    e_live: bool = False  # a C1 process of an earlier build is running
    write: str = ""  # a write of X by P or the CLI: "", "admitted", "passed"
    writes: int = 0
    q_cache: str = "incoming"  # C2 process Q: the state its last read listed
    c2_first: bool = False  # C2 committed its first client write for X
    abort: str = ""


def _flip_acked(s: Flip, v: str) -> bool:
    if v == "no_seal_ack" or s.p_cache in ("sealed", "moved") or s.p_gated:
        return True
    return v == "heartbeat_exit" and s.p_link == "no_pg_keeper"


def _flip_mover(s: Flip, v: str, out: Out) -> None:
    mine = s.c1_owner == "r"
    capable = not s.e_live or v == "no_capability_check"
    if s.dir == "open" and mine:
        if s.c1 == "held" and s.c2_owner == "r":
            out.append(("precopy: a pass copies C1 to C2", s._replace(c2_data=s.c1_data)))
        if s.c1 == "held" and capable:
            out.append(("apply 1: C1 held -> draining", s._replace(c1="draining")))
        if s.c1 == "draining":
            out.append(
                (
                    "apply 2: C1 draining -> moving",
                    s._replace(c1="moving", waited=False, copied=False),
                )
            )
        if s.c1 == "moving" and not s.waited and (v == "no_xmax_wait" or s.write != "passed"):
            out.append(("apply 2: the xmax wait returns", s._replace(waited=True)))
        if s.c1 == "moving" and s.waited and not s.copied and s.c2_owner == "r":
            out.append(
                ("apply 5: the delta commits at C2", s._replace(c2_data=s.c1_data, copied=True))
            )
        if s.c1 == "moving" and s.copied and capable:
            out.append(("apply 7: C1 moving -> sealed", s._replace(c1="sealed", acked=False)))
        if s.c1 == "sealed" and not s.acked and _flip_acked(s, v):
            out.append(("apply 7: the seal acknowledgement completes", s._replace(acked=True)))
        if s.c1 == "sealed" and s.acked and capable:
            out.append(("apply 9a: moves open -> flipping", s._replace(dir="flipping")))
    if s.dir == "flipping" and s.c2 == "incoming" and s.c2_owner == "r":
        if s.c2_data != s.c1_data or s.write == "passed":
            raise Violation("I1: the flip commits while C1 may hold a write C2 lacks")
        out.append(("apply 9c: C2 incoming -> held", s._replace(c2="held")))
    if s.dir == "flipping" and s.c2 == "held":
        out.append(("apply 9d: moves flipping -> flipped", s._replace(dir="flipped")))
    if s.dir == "flipped" and s.c1 == "sealed" and mine:
        out.append(("apply 10: C1 sealed -> moved", s._replace(c1="moved")))
    if s.dir == "flipped" and s.c1 == "moved":
        out.append(("apply 11: removal; moves flipped -> done", s._replace(dir="done")))
    lifts = s.dir == "open" or (v == "lift_after_9a" and s.dir == "flipping")
    if lifts and mine and s.c1 in ("draining", "moving", "sealed"):
        out.append(
            ("lift: C1 -> held", s._replace(c1="held", waited=False, copied=False, acked=False))
        )


def _flip_abort(s: Flip, v: str, out: Out) -> None:
    if s.abort == "" and s.dir in ("open", "flipping"):
        if s.c2 == "held":
            out.append(
                ("abort 1: the compare-and-set finds C2 held; refused", s._replace(abort="refused"))
            )
        elif v == "abort_without_takeover":
            out.append(("abort 1: reads C2 not held", s._replace(abort="took_c2")))
        elif s.c2 == "incoming":
            out.append(
                ("abort 1: C2's owner -> the abort", s._replace(c2_owner="a", abort="took_c2"))
            )
    if s.abort == "took_c2":
        out.append(("abort: C1's owner -> the abort", s._replace(c1_owner="a", abort="took_c1")))
    if s.abort == "took_c1" and s.dir in ("open", "flipping"):
        out.append(("abort 2: moves -> aborted", s._replace(dir="aborted", abort="2")))
    if s.abort == "2":
        out.append(("abort 3: C2 emptied of X", s._replace(c2_data=0, abort="3")))
    if s.abort == "3":
        out.append(("abort 4: C1 -> held, move_id cleared", s._replace(c1="held", abort="4")))
    if s.abort == "4":
        out.append(("abort 5: C2 -> moved", s._replace(c2="moved", abort="done")))


def _flip_processes(s: Flip, v: str, out: Out) -> None:
    if s.p_link == "ok":
        if (s.p_cache, s.p_gated) != (s.c1, False):
            out.append((f"P reads C1 {s.c1}", s._replace(p_cache=s.c1, p_gated=False)))
        out.append(("P loses Postgres", s._replace(p_link="no_pg")))
    else:
        out.append(("P reaches Postgres again", s._replace(p_link="ok")))
        if not s.p_gated:
            out.append(("P passes its stale bound: gated cell-wide", s._replace(p_gated=True)))
    if s.p_link == "no_pg":
        out.append(
            ("P loses Keeper too; its ClickHouse reads work", s._replace(p_link="no_pg_keeper"))
        )
    gate = s.p_link == "ok" and not s.p_gated
    if s.write == "" and s.writes < 1 and gate and s.p_cache in ADMITS_WRITES:
        out.append(("P admits a client write", s._replace(write="admitted", writes=s.writes + 1)))
    if s.write == "" and s.writes < 1:  # a CLI consults no gate: only the stores stop it
        out.append(
            ("a C1 CLI starts a write of X", s._replace(write="admitted", writes=s.writes + 1))
        )
    if s.write == "admitted":
        passes = s.c1 in ADMITS_WRITES or v == "fence_skips_marked"
        verdict = "passes" if passes else "refuses (ORG_MOVING)"
        out.append(
            (
                f"its trigger reads C1 {s.c1}: {verdict}",
                s._replace(write="passed" if passes else ""),
            )
        )
    if s.write == "passed":
        if s.c2 == "held" or s.c2_first:
            raise Violation("I3: C1 commits a client write while C2 holds X")
        out.append(("the write commits at C1", s._replace(write="", c1_data=s.c1_data + 1)))
        out.append(("the write rolls back", s._replace(write="")))
    if not s.e_live and s.c1 == "held":
        out.append(("an earlier-build C1 process starts", s._replace(e_live=True)))
    if s.e_live:
        out.append(("the earlier-build C1 process stops", s._replace(e_live=False)))
    if s.q_cache != s.c2:
        out.append((f"Q reads C2 {s.c2}", s._replace(q_cache=s.c2)))
    q_admits = s.q_cache == "held" or (v == "c2_serves_incoming" and s.q_cache == "incoming")
    c2_passes = s.c2 == "held" or (v == "c2_serves_incoming" and s.c2 == "incoming")
    if q_admits and c2_passes and not s.c2_first:
        if s.c1 in ADMITS_WRITES:
            raise Violation("I3: C2 commits a client write while C1 holds X")
        if s.c2_data != s.c1_data:
            raise Violation("I1: C2 commits its first write without every write C1 acknowledged")
        out.append(("Q commits C2's first client write", s._replace(c2_first=True)))


def _flip_check(s: Flip) -> None:
    if s.c1 in ADMITS_WRITES and s.c2 == "held":
        raise Violation("I3: both cells hold X")
    if s.c2_first and ((not s.p_gated and s.p_cache in SERVES_READS) or s.e_live):
        raise Violation("I6: a C1 process serves X after C2's first write")
    if s.dir == "aborted" and s.c2 == "held":
        raise Violation("abort: succeeded with C2 held")
    if s.abort == "done" and s.c2_data != 0:
        raise Violation("I7: an aborted target holds rows of X")


def flip_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Flip) -> Out:
        out: Out = []
        _flip_mover(s, variant, out)
        _flip_abort(s, variant, out)
        _flip_processes(s, variant, out)
        return out

    def finished(s: Flip) -> bool:
        return (s.dir, s.c1, s.c2) == ("done", "moved", "held") or s.abort == "done"

    return explore(Flip(), steps, _flip_check, finished)


# =======================================================================================
# Owners: two runs, a takeover and an abort
#
# Two `apply` runs and an `abort` race on one move. A takeover writes its owner on the
# directory's row, C1's row and C2's row, then waits: the xmax wait outlasts every Postgres
# transaction whose trigger read the old owner, and twice the statement bound outlasts every
# ClickHouse statement that read C2's row naming the old owner. The first pass clears X at
# C2 and sets `pass_done = 0`, so a row an earlier stay left there is gone before any unit
# is recorded. One model per store keeps each small.
# =======================================================================================

IN_FLIGHT = ("read", "sent")  # a ClickHouse statement after its owner read, before it ends


class Run(NamedTuple):
    phase: str = "start"  # the takeover's next write ("start", "c1", "c2"), "wait", "ready"
    pg: str = ""  # its Postgres copy: "", "read" (at C1), "written" (passed C2's trigger)
    ch: str = ""  # its ClickHouse unit copy: "", "read" (owner read), "sent", "record"


class Owners(NamedTuple):
    dir: str = "open"
    d_owner: str = "1"
    c1: str = "held"
    c1_owner: str = "1"
    c2: str = "incoming"
    c2_owner: str = "1"
    stray: bool = True  # a row of X an aborted earlier move left at C2, in no unit of M
    cleared: bool = False  # C2's pass_done = 0: the first pass cleared X at C2
    pg: bool = False  # C2 holds the Postgres unit's rows and its record (one transaction)
    ch: int = 0  # copies of the ClickHouse unit's block at C2
    ch_rec: bool = False  # C2 records the ClickHouse unit
    run1: Run = Run(phase="ready")
    run2: Run = Run()
    abort: str = "start"


RUN_FIELD = {"1": "run1", "2": "run2"}


def _owners_waited(s: Owners, me: str, v: str) -> bool:
    """The takeover's waits: the xmax wait on each cell outlasts every transaction that
    holds an xid, and twice the statement bound outlasts every ClickHouse statement whose
    owner read came before the owner change."""
    for r, run in (("1", s.run1), ("2", s.run2)):
        if r == me:
            continue
        if run.pg == "written" and v != "takeover_without_xmax_wait":
            return False
        waited = ("sent",) if v == "unbounded_send_gap" else IN_FLIGHT
        if run.ch in waited and v != "takeover_without_statement_wait":
            return False
    return True


def _owners_trigger(s: Owners, r: str, v: str, amend: frozenset[str]) -> bool:
    """Whether `tenancy_fence` at C2 admits a write of run r's move session."""
    if s.c2 == "held":
        # held_owner: in `held` a session that sets `loom.move_id` passes only with the
        # row's owner. Passing every write in `held` lets a run superseded before 9c land a
        # copy transaction, read before the takeover, in a unit C2 already serves.
        return "held_owner" not in amend or s.c2_owner == r
    return v == "trigger_without_owner_check" or s.c2_owner == r


def _owners_land(s: Owners) -> None:
    if s.c2 == "held":
        raise Violation("I7: a superseded run's copy lands in a unit C2 serves")


def _owners_takeover(s: Owners, r: str, run: Run, v: str, amend: frozenset[str], out: Out) -> None:
    def put(label: str, phase: str, **kw: Any) -> None:
        out.append(
            (f"run {r}: {label}", s._replace(**{RUN_FIELD[r]: run._replace(phase=phase)}, **kw))
        )

    if run.phase == "start" and s.dir in ("open", "flipping", "flipped"):
        put(f"the directory's owner -> {r}", "c1", d_owner=r)
    if run.phase == "c1":
        put(f"C1's owner -> {r}", "c2", c1_owner=r)
    if run.phase == "c2" and s.c2 in ("incoming", "held"):
        # abort_keeps_c2: a run never takes C2's row from an abort. Without it a re-run
        # takes the row back after the abort's step 1 and commits 9c before the abort's
        # directory write, and the abort then commits `aborted` with C2 `held`.
        if s.c2_owner == "a" and "abort_keeps_c2" in amend:
            put("finds an abort holding C2's row; refused", "stopped")
        else:
            put(f"C2's owner -> {r}", "wait", c2_owner=r)
    if run.phase == "wait" and _owners_waited(s, r, v):
        put("the takeover's xmax and statement-bound waits return", "ready")


def _owners_statements(
    s: Owners, r: str, run: Run, v: str, amend: frozenset[str], out: Out
) -> None:
    """Statements a run has started finish whether or not it still owns the move."""

    def put(label: str, run_kw: dict[str, str], **kw: Any) -> None:
        out.append(
            (f"run {r}: {label}", s._replace(**{RUN_FIELD[r]: run._replace(**run_kw)}, **kw))
        )

    if run.pg == "read":
        if _owners_trigger(s, r, v, amend):
            put("its C2 copy transaction passes the trigger", {"pg": "written"})
        else:
            put("its C2 copy transaction is refused by the trigger", {"pg": ""})
    if run.pg == "written":
        _owners_land(s)
        put("its C2 copy transaction commits the unit and its record", {"pg": ""}, pg=True)
    if run.ch == "read":
        put("sends its ClickHouse INSERT", {"ch": "sent"})
    if run.ch == "sent":
        _owners_land(s)
        put("its ClickHouse INSERT lands at C2", {"ch": "record"}, ch=min(s.ch + 1, 2))
    if run.ch == "record":
        if _owners_trigger(s, r, v, amend):
            put("records the ClickHouse unit at C2", {"ch": ""}, ch_rec=True)
        else:
            put("its record write is refused by the trigger", {"ch": ""})


def _owners_run(
    s: Owners, r: str, run: Run, store: str, v: str, amend: frozenset[str], out: Out
) -> None:
    def put(label: str, run_kw: dict[str, str] | None = None, **kw: Any) -> None:
        out.append(
            (
                f"run {r}: {label}",
                s._replace(**{RUN_FIELD[r]: run._replace(**(run_kw or {}))}, **kw),
            )
        )

    _owners_takeover(s, r, run, v, amend, out)
    _owners_statements(s, r, run, v, amend, out)
    if run.phase != "ready":
        return
    if s.dir == "open" and not s.cleared and s.c2 == "incoming" and _owners_trigger(s, r, v, amend):
        stray = s.stray and v == "no_clearing"
        put(
            "the first pass clears X at C2",
            cleared=True,
            stray=stray,
            pg=store != "postgres",
            ch=int(store != "clickhouse"),
            ch_rec=store != "clickhouse",
        )
    if store == "postgres" and s.dir == "open" and s.cleared and not s.pg and run.pg == "":
        put("reads the Postgres unit at C1", {"pg": "read"})
    owner_read = s.c2_owner == r or v == "no_owner_read"
    differs = s.ch != 1 or not s.ch_rec
    if (
        store == "clickhouse"
        and s.dir == "open"
        and s.cleared
        and differs
        and run.ch == ""
        and owner_read
    ):
        put(
            "reads C2's row naming itself, deletes the unit at C2",
            {"ch": "read"},
            ch=0,
            ch_rec=False,
        )
    if s.dir == "open" and s.c1 == "held" and s.c1_owner == r:
        put("C1 -> sealed (the window, abstracted)", c1="sealed")
    # The final check compares the units M recorded; a stray outside them does not show.
    checked = s.cleared and s.pg and s.ch == 1 and s.ch_rec
    if (
        s.dir == "open"
        and s.d_owner == r
        and s.c1 == "sealed"
        and checked
        and run.pg == run.ch == ""
    ):
        put("the final check passes; 9a: moves -> flipping", dir="flipping")
    if s.dir == "flipping" and s.c2 == "incoming" and s.c2_owner == r:
        if not checked or s.stray:
            raise Violation("I7: at the flip, C2's rows of X differ from the recorded units")
        put("9c: C2 -> held", c2="held")
    if s.dir == "flipping" and s.c2 == "held" and s.d_owner == r:
        put("9d: moves -> flipped", dir="flipped")
    if s.dir == "flipped" and s.c1 == "sealed" and s.c1_owner == r:
        put("10: C1 -> moved", c1="moved")
    if s.dir == "flipped" and s.c1 == "moved" and s.d_owner == r:
        put("removal; moves -> done", dir="done")


def _owners_abort(s: Owners, v: str, out: Out) -> None:
    a = s.abort

    def put(label: str, phase: str, **kw: Any) -> None:
        out.append((f"abort: {label}", s._replace(abort=phase, **kw)))

    if a in ("start", "failed") and s.dir in ("open", "flipping"):
        if s.c2 == "held":
            put("step 1: the compare-and-set finds C2 held; refused", "refused")
        elif s.c2 == "incoming":
            put("step 1: C2's owner -> the abort", "c1", c2_owner="a")
    if a == "c1":
        put("C1's owner -> the abort", "dir", c1_owner="a")
    if a == "dir" and s.dir in ("open", "flipping"):
        put("the directory's owner -> the abort", "wait", d_owner="a")
    if a == "wait" and _owners_waited(s, "a", v):
        put("the takeover waits return", "2")
    if a == "2" and s.dir in ("open", "flipping"):
        if s.d_owner == "a":
            put("step 2: moves -> aborted", "3", dir="aborted")
        else:
            put("step 2: the compare-and-set fails: another run took over", "failed")
    if a in ("3", "4", "5") and (s.c1_owner != "a" or s.c2_owner != "a"):
        put("a re-run takes C1's and C2's rows back", "w" + a, c1_owner="a", c2_owner="a")
    if a in ("w3", "w4", "w5") and _owners_waited(s, "a", v):
        put("the re-run's takeover waits return", a[1])
    if a == "3" and s.c2_owner == "a":
        put(
            "step 3: deletes X at C2", "4", stray=False, pg=False, ch=0, ch_rec=False, cleared=False
        )
    if a == "4" and s.c1_owner == "a":
        put("step 4: C1 -> held", "5", c1="held")
    if a == "5" and s.c2_owner == "a":
        put("step 5: C2 -> moved", "done", c2="moved")


def _owners_check(s: Owners) -> None:
    if s.c1 == "held" and s.c2 == "held":
        raise Violation("I3: both cells hold X")
    if s.dir == "aborted" and s.c2 == "held":
        raise Violation("abort: succeeded with C2 held")
    if s.abort == "done" and (s.pg or s.ch or s.ch_rec or s.stray):
        raise Violation("I7: an aborted target holds rows of X")
    if s.c2 == "held" and not (s.pg and s.ch == 1 and s.ch_rec and not s.stray):
        raise Violation("I7: C2 serves rows of X outside the recorded units")


def _owners_model(store: str, variant: str, amend: frozenset[str]) -> Outcome:
    def steps(s: Owners) -> Out:
        out: Out = []
        for r, run in (("1", s.run1), ("2", s.run2)):
            _owners_run(s, r, run, store, variant, amend, out)
        _owners_abort(s, variant, out)
        return out

    return explore(Owners(), steps, _owners_check, lambda s: s.dir == "done" or s.abort == "done")


def owners_postgres_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    return _owners_model("postgres", variant, amend)


def owners_clickhouse_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    return _owners_model("clickhouse", variant, amend)


# =======================================================================================
# The ClickHouse fence
#
# `loom_out_<m>` reaches C1's replicas one at a time. Once it is verified on every replica
# (t_verified), the settle waits for inserts that started before t_verified and for async
# entries queued before it, and SYSTEM SYNC REPLICA gathers parts that landed on the other
# replica before the delta reads. Stale-cache process S sends inserts, a mutation through
# `ch.mutate_org`, rows to `unfenced` tables, or rows of X batched with another org's. Each
# scenario holds one kind of write.
# =======================================================================================

BEFORE_VERIFY = ("add_a", "add_b", "verify")
BEFORE_ACK = (*BEFORE_VERIFY, "settle", "sync", "delta", "check", "seal", "ack")
SEALED = ("ack", "8a", "8b", "flip", "done")
IN_FLIGHT_INSERT = ("a", "b")  # passed its start on replica A or B, not yet ended


class Fence(NamedTuple):
    pc: str = "add_a"  # the mover's next step; C1 is already `moving`
    con_a: bool = False  # `loom_out_<m>` on replica A (the synced replica)
    con_b: bool = False
    six: bool = False  # step 6 has started
    c1_a: frozenset[str] = frozenset()  # X's rows on replica A
    c1_b: frozenset[str] = frozenset()  # X's rows on replica B that A has not fetched
    mutated: bool = False  # a mutation's change applied at C1
    c2: tuple[frozenset[str], bool] = (frozenset(), False)
    unf1: frozenset[str] = frozenset()  # X's rows in an `unfenced` table at C1
    unf2: frozenset[str] = frozenset()
    s_cache: str = "held"  # C1 process S: its last state read, stale
    s_gated: bool = False
    s_acked: bool = False  # S's `cell_readers` row lists M at sealed
    ins: str = ""  # S's sync insert of an X row
    # S's waited async insert: "q_pre" or "q_post" while queued before or after t_verified
    asy: str = ""
    mut: str = ""  # S's `ch.mutate_org` call
    req: str = ""  # a request S admitted that queues an unfenced row when it ends
    oth: str = ""  # a worker batch holding rows of X and of another org
    off: str = ""  # a fire-and-forget buffer holding rows of X and of another org
    flipped: bool = False


def _fence_c1(s: Fence) -> tuple[frozenset[str], bool]:
    return s.c1_a | s.c1_b, s.mutated


def _fence_after_flip(s: Fence) -> None:
    if s.flipped:
        raise Violation("I1: C1 acknowledges a write of X that C2 lacks after the flip")


def _fence_mover(s: Fence, v: str, amend: frozenset[str], out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    pc = s.pc
    if pc == "add_a":
        go("apply 4: the constraint reaches replica A", con_a=True, pc="add_b")
    elif pc == "add_b":
        go("apply 4: the constraint reaches replica B", con_b=True, pc="verify")
    elif pc == "verify":
        go("apply 4: the constraint is verified on every replica (t_verified)", pc="settle")
    elif pc == "settle":
        if v == "no_settle" or (
            s.ins not in IN_FLIGHT_INSERT and s.asy not in ("q_pre", *IN_FLIGHT_INSERT)
        ):
            go("apply 4: the settle returns", pc="sync")
    elif pc == "sync":
        if v == "no_sync_replica":
            go("apply 4: the delta reads replica A unsynced", pc="delta")
        else:
            go("apply 4: SYSTEM SYNC REPLICA", c1_a=s.c1_a | s.c1_b, c1_b=frozenset(), pc="delta")
    elif pc == "delta":
        go(
            "apply 5: the delta copies replica A; step 6 starts",
            c2=(s.c1_a, s.mutated),
            six=True,
            pc="check",
        )
    elif pc == "check":
        if s.c2 != (s.c1_a, s.mutated):
            go("apply 6: the final check finds a difference; re-copied", c2=(s.c1_a, s.mutated))
        elif s.mut != "reg_early" or v == "final_check_ignores_mutations":
            go("apply 6: the final check passes", pc="seal")
    elif pc == "seal":
        go("apply 7: C1 moving -> sealed", pc="ack")
    elif pc == "ack":
        _fence_ack(s, v, amend, out)
    elif pc == "8a":
        if v == "no_post_ack_check":
            go("apply 8a skipped", pc="8b")
        elif s.mut != "reg_late":
            go(
                "apply 8a: mutations since step 6 done; changed partitions re-copied",
                c2=(s.c1_a, s.mutated),
                pc="8b",
            )
    elif pc == "8b":
        if v == "no_unfenced_flush_wait" or "queued" not in (s.req, s.off):
            go(
                "apply 8b: entries present at the acknowledgement flushed; unfenced copied",
                unf2=s.unf1,
                pc="flip",
            )
    elif pc == "flip":
        if s.c2 != _fence_c1(s) or s.unf2 != s.unf1:
            raise Violation("I1: the flip commits while C1 holds a write of X that C2 lacks")
        go("apply 9c: the flip", flipped=True, pc="done")


def _fence_ack(s: Fence, v: str, amend: frozenset[str], out: Out) -> None:
    if s.s_acked:
        out.append(("apply 7: S has acknowledged the seal", s._replace(pc="8a")))
    # A gated participant counts once T has passed since its last read: T covers its last
    # ch.mutate_org call, answered or abandoned (`write_limit_s`).
    in_flight = s.mut == "sent" and v != "ack_without_write_limit"
    # unconstrained_insert_guard: an insert of X into a table with no constraint is sent
    # only while the participant lists X `held`, `draining` or `moving` and is not gated,
    # and counts as in flight until ClickHouse answers, as a `ch.mutate_org` call does.
    # Otherwise a read admitted earlier queues its row after 8b's read, and the copy
    # misses it.
    in_flight = in_flight or ("unconstrained_insert_guard" in amend and s.req == "sent")
    if s.s_gated and not in_flight:
        out.append(("apply 7: S's last read is older than T", s._replace(pc="8a")))


def _fence_s(s: Fence, v: str, scenario: str, amend: frozenset[str], out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if not s.s_gated:
        cache = "sealed" if s.pc in SEALED else "moving"
        holds = s.mut == "sent" and v != "ack_while_mutating"
        holds = holds or ("unconstrained_insert_guard" in amend and s.req == "sent")
        acked = s.s_acked or (cache == "sealed" and not holds)
        if (s.s_cache, s.s_acked) != (cache, acked):
            go(f"S reads C1 {cache}{'; lists M' if acked else ''}", s_cache=cache, s_acked=acked)
        go("S loses Postgres; gated at its stale bound", s_gated=True)
    writes = not s.s_gated and s.s_cache in ADMITS_WRITES
    reads = not s.s_gated and s.s_cache in SERVES_READS
    if scenario == "inserts":
        _fence_inserts(s, writes, out)
    if scenario == "mutation":
        if s.mut == "" and (writes or v == "mutate_org_unguarded"):
            go("S sends a fenced mutation through ch.mutate_org", mut="sent")
        if s.mut == "sent":
            _fence_after_flip(s)
            go("the mutation is registered and answered", mut="reg_late" if s.six else "reg_early")
            go("the mutation is abandoned unregistered", mut="gone")
        if s.mut in ("reg_early", "reg_late"):
            _fence_after_flip(s)
            go("the mutation is done at C1", mut="done", mutated=True)
    if scenario == "unfenced":
        if s.req == "" and reads:
            go("S admits a read of X", req="admitted")
        if s.req == "admitted":
            guarded = "unconstrained_insert_guard" in amend
            if guarded and (s.s_gated or s.s_cache not in SERVES_READS):
                go("the guard drops the read's row: S lists X sealed or is gated", req="dropped")
            else:
                go("the read sends its fire-and-forget row", req="sent")
        if s.req == "sent":
            go(
                "ClickHouse answers: the row is in its async queue",
                req="queued" if s.pc in BEFORE_ACK else "late",
            )
        if s.req in ("queued", "late"):
            _fence_after_flip(s)
            go("the unfenced row flushes at C1", req="flushed", unf1=s.unf1 | {"t"})
    if scenario == "other_org":
        _fence_other_org(s, v, writes, out)


def _fence_inserts(s: Fence, writes: bool, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    for r, con in (("a", s.con_a), ("b", s.con_b)):
        if s.ins == "" and writes:
            go(f"S's sync insert starts on replica {r.upper()}", ins="refused" if con else r)
        if s.asy in ("q_pre", "q_post"):
            go(f"the async entry flushes on replica {r.upper()}", asy="refused" if con else r)
    if s.asy == "" and writes:
        go("S queues a waited async insert", asy="q_pre" if s.pc in BEFORE_VERIFY else "q_post")
    for field, row in (("ins", "i"), ("asy", "j")):
        r = getattr(s, field)
        if r in IN_FLIGHT_INSERT:
            _fence_after_flip(s)
            rows = {"c1_a": s.c1_a | {row}} if r == "a" else {"c1_b": s.c1_b | {row}}
            go(
                f"the {field} lands on replica {r.upper()}, acknowledged",
                **{field: "landed"},
                **rows,
            )
    if s.c1_b:
        go("replica A fetches B's part", c1_a=s.c1_a | s.c1_b, c1_b=frozenset())


def _fence_other_org(s: Fence, v: str, writes: bool, out: Out) -> None:
    if s.oth == "" and writes:
        if not s.con_a:
            out.append(
                ("a worker batch of X and O lands", s._replace(oth="landed", c1_a=s.c1_a | {"o"}))
            )
        elif v == "no_batch_split":
            raise Violation("other org: a write of another org is refused")
        else:
            out.append(
                ("the batch is refused; ch.py retries split by org", s._replace(oth="split"))
            )
    if s.off == "" and writes:
        out.append(
            ("an X row and an O row share a fire-and-forget buffer", s._replace(off="queued"))
        )
    if s.off == "queued":
        if v == "fire_and_forget_fenced" and s.con_a:
            raise Violation("other org: an acknowledged write of another org is dropped")
        _fence_after_flip(s)
        out.append(("the buffer flushes", s._replace(off="flushed", unf1=s.unf1 | {"f"})))


def _fence_model(scenario: str, variant: str, amend: frozenset[str]) -> Outcome:
    def steps(s: Fence) -> Out:
        out: Out = []
        _fence_mover(s, variant, amend, out)
        _fence_s(s, variant, scenario, amend, out)
        return out

    return explore(Fence(), steps, lambda s: None, lambda s: s.pc == "done")


def fence_inserts_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    return _fence_model("inserts", variant, amend)


def fence_mutation_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    return _fence_model("mutation", variant, amend)


def fence_unfenced_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    return _fence_model("unfenced", variant, amend)


def fence_other_org_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    return _fence_model("other_org", variant, amend)


# =======================================================================================
# The dirty set
#
# Writer W updates key r while the mover drains, claims and copies. The trigger marks a
# passed row with ON CONFLICT DO UPDATE, which takes the dirty row's lock, so a claim's
# DELETE waits for W. The claim moves the keys into `cell_move_claimed` in the same
# transaction, C2 commits a key before C1 deletes its claim, and a run re-copies claimed
# keys first. The mover can crash after any step of a pass.
# =======================================================================================


class Dirty(NamedTuple):
    c1: str = "held"
    phase: str = "drain"  # drain, wait1, baseline, passes, wait2, done
    v1: int = 0  # key r's committed version at C1
    v2: int = -1  # its version at C2 (-1: not copied)
    # r's `cell_move_dirty` row: "", "c" committed, "wu" while W's uncommitted DO UPDATE
    # holds its lock, "wi" W's uncommitted insert, "md" deleted by an uncommitted claim
    mark: str = ""
    claimed: bool = False  # a committed `cell_move_claimed` row for r
    ps: str = ""  # the pass: "", "claiming", "claimed", "read", "copied"
    snap: int = -1  # the version the pass's read saw
    w: str = ""  # writer W: "", "unmarked" (read held), "mark", "marked", "nolock"
    writes: int = 0


def _dirty_writer(s: Dirty, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.w == "" and s.writes < 2 and s.c1 != "moving":
        stage = "unmarked" if s.c1 == "held" else "mark"
        go(f"W updates r; its trigger reads {s.c1}", w=stage, writes=s.writes + 1)
    if s.w == "mark":
        if s.mark == "":
            go("W's trigger inserts a dirty row", w="marked", mark="wi")
        elif s.mark == "c" and v == "dirty_mark_do_nothing":
            go("W's trigger finds the dirty row: DO NOTHING", w="nolock")
        elif s.mark == "c":
            go("W's trigger: DO UPDATE takes the dirty row's lock", w="marked", mark="wu")
    if s.w in ("unmarked", "marked", "nolock"):
        mark = "c" if s.mark in ("wi", "wu") else s.mark
        go("W commits", w="", v1=s.v1 + 1, mark=mark)


def _dirty_pass(s: Dirty, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.ps == "" and s.claimed and v != "rerun_skips_claimed":
        go("a run re-copies the claimed key first", ps="claimed")
    elif s.ps == "" and s.mark in ("c", "wu"):
        snap = s.v1 if v == "snapshot_before_claim" else -1
        go("a claim transaction starts its DELETE", ps="deleting", snap=snap)
    if s.ps == "deleting" and s.mark == "c":
        go("the claim's DELETE takes the dirty row", ps="claiming", mark="md")
    if s.ps == "claiming":
        claimed = v != "claim_without_claimed"
        go("the claim commits", ps="claimed", mark="", claimed=s.claimed or claimed)
    if s.ps == "claimed":
        snap = s.snap if v == "snapshot_before_claim" and s.snap >= 0 else s.v1
        claimed = s.claimed and v != "unclaim_before_c2"
        go("the REPEATABLE READ read of the claimed key", ps="read", snap=snap, claimed=claimed)
    if s.ps == "read":
        go("C2 commits the key", ps="copied", v2=s.snap)
    if s.ps == "copied":
        go("C1 deletes the claimed rows", ps="", claimed=False, snap=-1)
    if s.ps != "":
        go(
            "the mover crashes; a re-run starts",
            ps="",
            snap=-1,
            mark="c" if s.mark == "md" else s.mark,
        )


def _dirty_mover(s: Dirty, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.phase == "drain":
        go("apply 1: C1 held -> draining", c1="draining", phase="wait1")
    elif s.phase == "wait1" and (s.w != "unmarked" or v == "no_drain_xmax_wait"):
        go("apply 1: the xmax wait returns", phase="baseline")
    elif s.phase == "baseline":
        go("apply 1: the baseline pass copies r", v2=s.v1, phase="passes")
    elif s.phase == "passes":
        _dirty_pass(s, v, out)
        if s.c1 == "draining" and s.ps == "":
            go("apply 2: C1 draining -> moving", c1="moving", phase="wait2")
        claimed = s.claimed and v != "final_check_ignores_claimed"
        if s.c1 == "moving" and s.ps == "" and s.mark == "" and not claimed:
            if s.v2 != s.v1:
                raise Violation("I1: the final check passes while C2 lacks a write C1 acknowledged")
            go("apply 6: the final check passes", phase="done")
    elif s.phase == "wait2" and s.w == "":
        go("apply 2: the xmax wait returns", phase="passes")


def dirty_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Dirty) -> Out:
        out: Out = []
        _dirty_writer(s, variant, out)
        _dirty_mover(s, variant, out)
        return out

    return explore(Dirty(), steps, lambda s: None, lambda s: s.phase == "done")


# =======================================================================================
# Erasure across the move
#
# An erasure of d1 at C1 while precopy passes run, and one of d2 at C2 after the flip. A
# unit's objects follow its rows in five object steps: (1) record the keys the new rows
# reference, (2) copy the objects, (3) replace the rows, (4) delete recorded keys the rows
# no longer reference, (5) record the unit. `move_copies` keeps C1's erasure in progress
# until `pass_done` exceeds the `pass_started` it read, and C2's until `source_residue` is
# false. `abort` empties C2 before it clears C1's `move_id`.
# =======================================================================================

DOCS = frozenset({"d1", "d2"})
PASS_ORDER = {
    "": ("keys", "copy", "rows", "prune", "record", "complete"),
    "pass_done_before_prune": ("keys", "copy", "rows", "complete", "prune", "record"),
    "object_keys_after_copy": ("copy", "keys", "rows", "prune", "record", "complete"),
}


class Erase(NamedTuple):
    dir: str = "open"
    c1: str = "held"  # held (precopy), draining, moving, sealed, moved
    c1_move: bool = True  # C1's row records M (the staged-copy marker)
    residue: bool = False  # C2's `source_residue`
    rows1: frozenset[str] = DOCS  # X's document rows at C1
    objs1: frozenset[str] = DOCS  # their objects in C1's bucket
    rows2: frozenset[str] = frozenset()
    objs2: frozenset[str] = frozenset()
    keys: frozenset[str] = frozenset()  # C2's `cell_move_objects` for the unit
    rec: frozenset[str] | None = None  # the unit's record at C2
    ps: int = -1  # the current pass's next step in PASS_ORDER, -1: no pass running
    rd: frozenset[str] = frozenset()  # the rows the pass read
    e1: str = ""  # an erasure of d1 requested at C1
    e2: str = ""  # an erasure of d2 requested at C2 after the flip
    abort: str = ""


def _erase_pass(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    order = PASS_ORDER.get(v, PASS_ORDER[""])
    if s.ps == -1 and s.dir == "open" and s.c1 in SERVES_READS and s.abort == "":
        e1 = "wait1" if s.e1 == "wait0" else s.e1
        go("a pass increments pass_started and reads the unit at C1", ps=0, rd=s.rows1, e1=e1)
        return
    if s.ps == -1:
        return
    go("the mover crashes mid-pass", ps=-1)
    step, nxt = order[s.ps], s.ps + 1 if s.ps + 1 < len(order) else -1
    if s.ps == 0 and s.rd == s.rec:
        go("the unit is unchanged; pass_done set", ps=-1, e1="ready" if s.e1 == "wait1" else s.e1)
    elif step == "keys":
        go("object step (1) the keys the new rows reference recorded", ps=nxt, keys=s.keys | s.rd)
    elif step == "copy":
        go("object step (2) objects copied", ps=nxt, objs2=s.objs2 | (s.rd & s.objs1))
    elif step == "rows":
        go("object step (3) the unit's rows replaced", ps=nxt, rows2=s.rd)
    elif step == "prune":
        go(
            "object step (4) recorded keys the rows do not reference deleted",
            ps=nxt,
            objs2=s.objs2 - (s.keys - s.rd),
            keys=s.keys & s.rd,
        )
    elif step == "record":
        go("object step (5) the unit recorded", ps=nxt, rec=s.rd)
    elif step == "complete":
        go("pass_done set", ps=nxt, e1="ready" if s.e1 == "wait1" else s.e1)


def _erase_mover(s: Erase, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.dir == "open" and s.abort == "":
        if s.c1 == "held":
            go("apply 1: C1 held -> draining", c1="draining")
        if s.c1 == "draining" and s.e1 in ("", "done"):
            go("apply 2: no erasure open; C1 -> moving", c1="moving")
        if s.c1 == "moving" and s.ps == -1 and s.rows2 == s.rows1 == s.rec:
            go("apply 6-7: the final check passes; C1 -> sealed", c1="sealed")
        if s.c1 == "sealed":
            go("apply 9-10: the flip; C1 -> moved", dir="flipped", c1="moved", residue=True)
    if s.dir == "flipped" and s.rows1 | s.objs1:
        go(
            "removal deletes X at C1 (later under --keep-source)",
            rows1=frozenset(),
            objs1=frozenset(),
        )
    if s.dir == "flipped" and not s.rows1 | s.objs1:
        go("source_residue = false; moves -> done", residue=False, dir="done")


def _erase_abort(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    first, second = ("4", "3") if v == "abort_clears_move_first" else ("3", "4")
    if s.abort == "" and s.dir == "open" and s.c1 != "moved":
        go("abort: takes over; the running pass ends", abort=first, ps=-1)
    for step, nxt in ((first, second), (second, "5")):
        if s.abort == step == "3":
            go(
                "abort 3: C2 emptied of X",
                abort=nxt,
                rows2=frozenset(),
                objs2=frozenset(),
                keys=frozenset(),
                rec=None,
            )
        if s.abort == step == "4":
            e1 = "ready" if s.e1 in ("wait0", "wait1") else s.e1
            go("abort 4: C1 -> held, move_id cleared", abort=nxt, c1="held", c1_move=False, e1=e1)
    if s.abort == "5":
        go("abort 5: moves -> aborted", abort="done", dir="aborted")


def _erase_requests(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.e1 == "" and s.c1 in ADMITS_WRITES and s.dir in ("open", "aborted"):
        go("an erasure of d1 at C1 deletes its row", e1="objects", rows1=s.rows1 - {"d1"})
    if s.e1 == "objects":
        go("the erasure deletes d1's object at C1", e1="copies", objs1=s.objs1 - {"d1"})
    if s.e1 == "copies":
        if not s.c1_move or v == "no_move_copies":
            go("move_copies: C1's row records no move", e1="ready")
        elif v == "receipt_same_pass":
            go("move_copies reads pass_started (waits pass_done >= it)", e1="wait1")
        else:
            go("move_copies reads pass_started (waits pass_done > it)", e1="wait0")
    if s.e1 == "ready":
        if "d1" in s.rows2 | s.objs2:
            raise Violation("I2: an erasure receipt completes while C2 holds the erased content")
        go("the erasure of d1 completes", e1="done")
    if s.e2 == "" and s.dir in ("flipped", "done"):
        go(
            "an erasure of d2 at C2 deletes its row and object",
            e2="copies",
            rows2=s.rows2 - {"d2"},
            objs2=s.objs2 - {"d2"},
        )
    if s.e2 == "copies" and (not s.residue or v == "no_residue_wait"):
        if "d2" in s.rows1 | s.objs1:
            raise Violation("I2: an erasure receipt completes while C1 holds the erased content")
        go("move_copies at C2 sees source_residue false; completes", e2="done")


def _erase_check(s: Erase) -> None:
    if s.dir == "done":
        erased = {"d1"} if s.e1 not in ("", "objects") else set()
        erased |= {"d2"} if s.e2 else set()
        if erased & (s.rows1 | s.objs1 | s.rows2 | s.objs2):
            raise Violation("I2: a cell stores erased content once the move is done")


def erasure_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Erase) -> Out:
        out: Out = []
        _erase_pass(s, variant, out)
        _erase_mover(s, out)
        _erase_abort(s, variant, out)
        _erase_requests(s, variant, out)
        return out

    def finished(s: Erase) -> bool:
        return s.dir in ("done", "aborted") and s.e1 in ("", "done") and s.e2 in ("", "done")

    return explore(Erase(), steps, _erase_check, finished)


# =======================================================================================
# Revocations
#
# Revocations stay writable in `moving`. At the seal the `revocation` tables get
# `loom_out_<m>` and settle, and the last pass copies them before 9c.
# =======================================================================================


class Revoke(NamedTuple):
    pc: str = "moving"  # the mover's next step; C1 is `moving`
    con: bool = False  # `loom_out_<m>` on the `revocation` tables
    p_cache: str = "moving"  # C1 process P's last state read
    p_gated: bool = False
    p_acked: bool = False
    rev: str = ""  # a revocation P admitted: "", "sent", "passed", "landed", "refused"
    c1_rev: bool = False  # C1 acknowledged the revocation
    c2_rev: bool = False
    flipped: bool = False


def _revoke_steps(s: Revoke, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    pc = s.pc
    if pc == "moving":
        go("a delta pass copies the revocation tables", c2_rev=s.c1_rev)
        go("apply 7: C1 moving -> sealed", pc="constrain")
    elif pc == "constrain":
        go(
            "apply 7: loom_out_<m> on the revocation tables, verified",
            con=v != "no_revocation_constraint",
            pc="settle",
        )
    elif pc == "settle" and (s.rev != "passed" or v == "no_revocation_settle"):
        go("apply 7: the revocation tables settle", pc="ack")
    elif pc == "ack" and (s.p_acked or s.p_gated):
        go("apply 7: the seal acknowledgement completes", pc="last")
    elif pc == "last":
        c2_rev = s.c2_rev if v == "revocation_not_in_last_pass" else s.c1_rev
        go("apply 8b: the last pass copies the revocation tables", c2_rev=c2_rev, pc="flip")
    elif pc == "flip":
        if s.c1_rev and not s.c2_rev:
            raise Violation("revocation: one C1 acknowledged is missing at C2 at 9c")
        go("apply 9c: the flip", flipped=True, pc="done")
    if not s.p_gated:
        cache = "moving" if pc == "moving" else "sealed"
        if (s.p_cache, s.p_acked) != (cache, cache == "sealed"):
            go(f"P reads C1 {cache}", p_cache=cache, p_acked=cache == "sealed")
        go("P loses Postgres; gated at its stale bound", p_gated=True)
    if s.rev == "" and not s.p_gated and s.p_cache == "moving":
        go("P admits a revocation (allowed in moving)", rev="sent")
    if s.rev == "sent":
        go("its insert starts", rev="refused" if s.con else "passed")
    if s.rev == "passed":
        if s.flipped:
            raise Violation("revocation: C1 acknowledges one after the flip")
        go("its insert lands; acknowledged", rev="landed", c1_rev=True)


def revocation_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Revoke) -> Out:
        out: Out = []
        _revoke_steps(s, variant, out)
        return out

    return explore(Revoke(), steps, lambda s: None, lambda s: s.pc == "done")


# =======================================================================================
# Refresh targets
#
# A REFRESH ... APPEND TO view folds source rows up to its cell's clock less a lag and keeps
# the watermark `ts_hwm`; the two cells' clocks are unrelated. The last pass (1) refreshes
# C1 until its watermark covers X's source versions, (2) copies the sources, (3) refreshes
# C2 until its watermark covers the copied versions, and (4) replaces the target from C1.
# C2's target must then fold each source row exactly once.
# =======================================================================================

LAG, CLOCK_MAX = 1, 5  # a refresh folds rows up to its cell's clock minus LAG


class Refresh(NamedTuple):
    pc: str = "pick"  # the last pass's next refresh step
    src1: frozenset[int] = frozenset({1, 2})  # versions of X's source rows at C1, sealed
    now1: int = 2
    hwm1: int = 1  # C1's sentinel `ts_hwm`
    tgt1: frozenset[int] = frozenset({1})  # the source versions C1's target has folded
    src2: frozenset[int] = frozenset()
    now2: int = 0
    hwm2: int = -1
    tgt2: tuple[int, ...] = ()  # C2's target: a fold twice is a double count


REFRESH_ORDER = {
    "": ("r1", "copy", "r2", "tgt", "flip", "done"),
    "no_c1_refresh_wait": ("copy", "r2", "tgt", "flip", "done"),
    "no_c2_refresh_wait": ("r1", "copy", "tgt", "flip", "done"),
    "target_before_c2_refresh": ("r1", "copy", "tgt", "r2", "flip", "done"),
}


def _refresh_fold(src: frozenset[int], hwm: int, now: int) -> tuple[int, ...]:
    return tuple(sorted(v for v in src if hwm < v <= now - LAG))


def _refresh_steps(s: Refresh, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    order = REFRESH_ORDER.get(v, REFRESH_ORDER[""])
    if s.pc == "pick":
        go("C2's clock trails C1's", pc=order[0])
        go("C2's clock leads C1's", pc=order[0], now2=4, hwm2=3)
        return
    nxt = order[order.index(s.pc) + 1] if s.pc != "done" else "done"
    if s.pc == "r1" and s.hwm1 >= max(s.src1):
        go("(1) C1's sentinel covers X's source versions", pc=nxt)
    if s.pc == "copy":
        go("(2) the source units copied to C2", pc=nxt, src2=s.src1)
    if s.pc == "r2" and s.hwm2 >= max(s.src2, default=-1):
        go("(3) C2's sentinel covers the copied versions", pc=nxt)
    if s.pc == "tgt":
        go("(4) the target units replaced from C1", pc=nxt, tgt2=tuple(sorted(s.tgt1)))
    if s.pc == "flip":
        go("apply 9c: the flip", pc=nxt)
    for cell, now, hwm in (("1", s.now1, s.hwm1), ("2", s.now2, s.hwm2)):
        if now < CLOCK_MAX:
            go(f"C{cell}'s clock advances", **{f"now{cell}": now + 1})
        if hwm < now - LAG:
            src = s.src1 if cell == "1" else s.src2
            folded = _refresh_fold(src, hwm, now)
            if cell == "1":
                go("C1's refresh folds up to its clock", hwm1=now - LAG, tgt1=s.tgt1 | set(folded))
            else:
                go(
                    "C2's refresh folds up to its clock",
                    hwm2=now - LAG,
                    tgt2=tuple(sorted(s.tgt2 + folded)),
                )


def _refresh_check(s: Refresh) -> None:
    if s.pc in ("flip", "done") and len(set(s.tgt2)) < len(s.tgt2):
        raise Violation("refresh: C2's target folds a copied row twice")
    if s.pc == "done" and s.hwm2 >= max(s.src2) and set(s.tgt2) != s.src2:
        raise Violation("refresh: C2's target misses a fold of a copied row")


def refresh_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Refresh) -> Out:
        out: Out = []
        _refresh_steps(s, variant, out)
        return out

    def finished(s: Refresh) -> bool:
        return s.pc == "done" and s.hwm2 >= max(s.src2)

    return explore(Refresh(), steps, _refresh_check, finished)


# =======================================================================================
# Routing
#
# Two router replicas cache the placement; a C1 and a C2 process each cache the state
# listing, `_held` and `_elsewhere`; the client holds no token, a C1 token, or a C2 token
# from an earlier stay of X. The placement changes at 9d. A listing change evicts X from the
# caches and the listing answers first; C2 refuses a token minted before its row's `since`.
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
    h2: bool = False
    e2: bool = False  # its `_elsewhere[X] = C1`
    tok: str = "pick"  # the client's token: none, c1, c2, c2_old (from an earlier stay)
    served: bool = False  # the client was served at C2 after the flip


def _route_c1(s: Route, v: str) -> str:
    if v == "held_cache_answers" and s.h1:
        return "serve"
    if s.l1 == "sealed":
        return "503"
    if s.l1 == "moved":
        return "wrong:C2"
    return "serve" if s.h1 or s.c1 == "held" else "wrong:C2"


def _route_c2(s: Route) -> str:
    if s.l2 != "held":
        return "wrong:C1"
    if s.h2:
        return "serve"
    if s.e2:
        return "wrong:C1"
    return "serve" if s.c2 == "held" else "wrong:C1"


def _route_serve(s: Route, cell: str, v: str, tok: str) -> tuple[str, Route]:
    """The client's request at `cell` with token `tok`: the answer and the next state."""
    if cell == "C2" and tok == "c2_old" and v != "no_since_check":
        return "401: minted before the row's since", s._replace(tok="none")
    answer = _route_c1(s, v) if cell == "C1" else _route_c2(s)
    if answer == "serve":
        if cell == "C1" and s.c2 == "held":
            raise Violation("I6: C1 serves X after the flip")
        if cell == "C2" and s.c2 != "held":
            raise Violation("I3: C2 serves X before the flip")
        if cell == "C2" and tok == "c2_old":
            raise Violation("routing: C2 accepts a token from an earlier stay of X")
        return f"{cell} serves", s._replace(
            tok="c1" if cell == "C1" else "c2", served=s.served or cell == "C2"
        )
    if answer.startswith("wrong:"):
        host = answer[6:]
        follow = _route_c1(s, v) if host == "C1" else _route_c2(s)
        if follow == "serve":
            return _route_serve(s._replace(tok="none"), host, v, "none")
        return f"{cell} answers WRONG_CELL naming {host}; there {follow}", s._replace(tok="none")
    return f"{cell} answers {answer}", s


def _route_steps(s: Route, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.tok == "pick":
        for tok in ("none", "c1", "c2_old"):
            go(f"the client holds token {tok}", tok=tok)
        return
    if s.dir == "open" and s.c1 == "held":
        go("apply 1-7: C1 -> sealed", c1="sealed")
    if s.dir == "open" and s.c1 == "sealed" and s.l1 == "sealed":
        go(
            "apply 9a: moves -> flipping",
            dir="flipping",
            placement="C2" if v == "placement_at_9a" else s.placement,
        )
    if s.dir == "flipping" and s.c2 == "incoming":
        go("apply 9c: C2 -> held, since = now()", c2="held")
        go(
            "abort: C2 not held; moves -> aborted, C1 held, C2 moved",
            dir="aborted",
            c1="held",
            c2="moved",
        )
    if s.dir == "flipping" and s.c2 == "held":
        go(
            "apply 9d: moves -> flipped, placement C1 -> C2",
            dir="flipped",
            placement=s.placement if v == "placement_never_changed" else "C2",
        )
    if s.dir == "flipped" and s.c1 == "sealed":
        go("apply 10: C1 -> moved", c1="moved")
    if s.dir == "flipped" and s.c1 == "moved":
        go("apply 11: moves -> done", dir="done")
    for name in ("r1", "r2"):
        if getattr(s, name) != s.placement:
            go(f"router {name} reads the directory", **{name: s.placement})
    if s.l1 != s.c1:  # a listing change evicts X from the caches
        h1 = s.h1 if v == "held_cache_answers" else s.c1 == "held"
        go(f"the C1 process lists X {s.c1}", l1=s.c1, h1=h1)
    if s.l2 != s.c2:
        keep = v == "elsewhere_never_changes"
        go(f"the C2 process lists X {s.c2}", l2=s.c2, h2=False, e2=s.e2 and keep)
    if s.l2 != "held" and not s.e2:
        go("the C2 process caches _elsewhere[X] = C1", e2=True)
    if s.e2 and v != "elsewhere_never_changes":
        go("C2's _elsewhere entry expires", e2=False)
    if s.tok == "none":
        for name in ("r1", "r2"):
            label, t = _route_serve(s, getattr(s, name), v, "none")
            go(f"the client signs in through {name}: {label}", **t._asdict())
    elif s.tok in ("c1", "c2", "c2_old"):
        label, t = _route_serve(s, "C1" if s.tok == "c1" else "C2", v, s.tok)
        if t != s:
            go(f"the client's request: {label}", **t._asdict())


def _route_check(s: Route) -> None:
    if s.dir == "done" and s.placement != "C2":
        raise Violation("routing: the placement does not name the authority once done")
    if s.dir == "aborted" and s.placement != "C1":
        raise Violation("routing: the placement does not name the authority after abort")


def routing_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Route) -> Out:
        out: Out = []
        _route_steps(s, variant, out)
        return out

    def finished(s: Route) -> bool:
        return (s.dir == "done" and (s.served or s.tok == "pick")) or s.dir == "aborted"

    return explore(Route(), steps, _route_check, finished)


# =======================================================================================
# Restore
#
# An operator restores C1 from any backup the move's history allows, and C2 to before the
# flip, while `apply` and `abort` run and C2 may be unreadable. The restore reads the
# directory's `moves` row and C2's row, then writes C1's row: `moved` once 9c may have
# committed, `sealed` while flipping, `held` after an abort. It is refused while the move is
# open, and it reads again after its write until what it reads names the row it wrote.
# =======================================================================================


class Restore(NamedTuple):
    dir: str = "open"
    c1: str = "held"  # held (C1 the authority), sealed, moved
    c2: str = "incoming"
    c2_up: bool = True  # C2's row can be read
    c1_data: bool = True  # C1 still holds X's rows: removal has not finished
    c2_data: bool = False  # C2 holds the verified copy
    hist1: frozenset[str] = frozenset({"held"})  # rows of X a C1 backup can hold
    r1: str = ""  # C1's restore: "", "read:<read>", "wrote:<row>", "rewrite:<row>", "done"
    r2: bool = False  # the operator restored C2
    abort: str = ""


def _restore_c1_row(read: str, v: str, amend: frozenset[str], done: bool = False) -> str | None:
    """The row of X the restore writes for what it read (the directory's state and C2's
    row); None keeps the backup's own row."""
    d, c2 = read.split("/")
    if v == "restore_without_moved_repair":
        return None
    if v == "restore_keys_on_placement":
        return "moved" if d in ("flipped", "done") else None
    if d in ("flipped", "done") or (d == "flipping" and c2 == "held"):
        return "moved"
    if d == "flipping":
        return None if c2 == "unreadable" and v == "unreadable_restores_backup" else "sealed"
    # restore_aborted_held: after an abort the restore writes `held`, since the abort may
    # have skipped its step 4 (--target-only) or the restored database may have lost it.
    if d == "aborted" and "restore_aborted_held" in amend:
        return "held" if done or v == "restore_held_before_abort_ends" else "wait"
    return None  # the design names no row for these cases: the backup's stays


def _restore_operator(s: Restore, v: str, amend: frozenset[str], out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.r1 == "":
        c2 = (s.c2 if s.c2 == "held" else "not_held") if s.c2_up else "unreadable"
        # restore_refuses_open: refused while the move is open, so `abort` runs first. A
        # restore that read `open` writes the backup's `held` row, maybe after 9a and 9c.
        if s.dir != "open" or "restore_refuses_open" not in amend:
            go(f"C1 restore reads moves {s.dir}, C2 {c2}", r1=f"read:{s.dir}/{c2}")
    if s.r1.startswith("read:"):
        row = _restore_c1_row(s.r1[5:], v, amend, s.abort == "done")
        for b in [] if row == "wait" else sorted(s.hist1) if row is None else [row]:
            # restore_rereads: the restore reads the directory and C2's row again after its
            # write. Otherwise an abort that commits between the read and the write sets C1
            # `held`, the restore overwrites it with `sealed`, and nothing serves X.
            r1 = "wrote:" + b if "restore_rereads" in amend else "done"
            if row == "held" and s.dir == "aborted" and s.c2_data:
                raise Violation("I2: the restore clears C1's move_id while C2 holds a copy")
            go(f"C1 restore writes X's row {b}", r1=r1, c1=b, c1_data=True, hist1=s.hist1 | {b})
    if s.r1.startswith("rewrite:"):
        b = s.r1[8:]
        if b == "held" and s.dir == "aborted" and s.c2_data:
            raise Violation("I2: the restore clears C1's move_id while C2 holds a copy")
        go(f"C1 restore writes X's row {b}", r1="wrote:" + b, c1=b, hist1=s.hist1 | {b})
    if s.r1.startswith("wrote:") and s.c2_up:
        c2 = s.c2 if s.c2 == "held" else "not_held"
        row = _restore_c1_row(f"{s.dir}/{c2}", v, amend, s.abort == "done") or s.r1[6:]
        if row != "wait":
            again = "done" if row == s.r1[6:] else "rewrite:" + row
            go(f"C1 restore reads again moves {s.dir}, C2 {c2}", r1=again)
    c2_flipped = s.dir in ("flipped", "done") or (s.dir == "flipping" and s.c2 == "held")
    if not s.r2 and s.c2_up:
        c2 = "incoming" if c2_flipped else s.c2
        go(f"C2 restore to before the flip: X's row stays {c2}", r2=True, c2=c2, c2_data=False)
    if s.c2_up:
        go("C2 fails", c2_up=False)
    else:
        go("C2 answers again", c2_up=True)


def _restore_mover(s: Restore, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(hist1=s.hist1 | {kw.get("c1", s.c1)}, **kw)))

    if s.abort not in ("", "refused"):
        return
    if s.dir == "open":
        if s.c1 == "held" and s.c2_up:
            go("precopy and apply copy C1 to C2", c2_data=True)
        if s.c1 == "held" and s.c2_data:
            go("apply 1-7: C1 -> sealed", c1="sealed")
        if s.c1 == "sealed":
            go("lift: C1 -> held", c1="held")
        if s.c1 == "sealed" and s.c2_data:
            go("apply 9a: moves -> flipping", dir="flipping")
    if s.dir in ("flipping", "flipped", "done") and s.c2 == "incoming" and s.c2_up:
        if s.c2_data:
            go("apply 9c: C2 -> held", c2="held")
        elif s.c1_data:
            go("apply --recopy copies again from C1", c2_data=True)
        else:
            go("X recovered from C1's last backup before removal", c2_data=True)
    if s.dir == "flipping" and s.c2 == "held":
        go("apply 9d: moves -> flipped", dir="flipped")
    if s.dir in ("flipped", "done") and s.c1 == "sealed":
        go("apply 10: C1 -> moved", c1="moved")
    if s.dir in ("flipped", "done") and s.c1 == "moved" and s.c1_data:
        go("removal deletes X at C1", c1_data=False)
    if s.dir == "flipped" and s.c1 == "moved" and not s.c1_data and s.c2 == "held":
        go("moves -> done", dir="done")


def _restore_abort(s: Restore, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(hist1=s.hist1 | {kw.get("c1", s.c1)}, **kw)))

    if s.abort in ("", "refused") and s.dir in ("open", "flipping") and s.c2_up:
        if s.c2 == "held":
            if s.abort == "":
                go("abort 1: C2 held; refused", abort="refused")
        else:
            go("abort 1-2: C2's row taken over; moves -> aborted", abort="3", dir="aborted")
            if s.r1 == "":
                go("abort --target-only 1-2: moves -> aborted", abort="3t", dir="aborted")
    if s.abort in ("3", "3t"):
        go("abort 3: C2 emptied of X", abort="4" if s.abort == "3" else "5", c2_data=False)
    if s.abort == "4":
        go("abort 4: C1 -> held", abort="5", c1="held")
    if s.abort == "5" and s.c2_up:
        go("abort 5: C2 -> moved", abort="done", c2="moved")


def restore_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Restore) -> Out:
        out: Out = []
        _restore_operator(s, variant, amend, out)
        _restore_mover(s, out)
        _restore_abort(s, out)
        return out

    def check(s: Restore) -> None:
        if s.c1 == "held" and s.c2 == "held":
            raise Violation("restore: two cells hold X")

    def finished(s: Restore) -> bool:
        if s.dir == "done":
            return (s.c1, s.c2) == ("moved", "held")
        return s.dir == "aborted" and (s.c1, s.c2) == ("held", "moved")

    return explore(Restore(), steps, check, finished)


# =======================================================================================
# The window and the audit trail
#
# Time in ticks from the `moving` commit. Before 9a, `--max-window` passing starts the lift
# at once; from 9a on there is no lift. Removal keeps C1's audit rows, 9c writes C2's
# `org.move_in` anchor in its own transaction, and step 10 appends C1's `org.move_out`.
# =======================================================================================

# 9b-9c may take longer than the lift: the bound is --max-window plus the longer of the two.
MAX_WINDOW, LIFT, STEP_MAX, FLIP = 3, 1, 2, 3


class Window(NamedTuple):
    t: int = 0  # ticks since the `moving` commit: the write pause
    stage: str = "window"  # window, lifting, lifted, flip, held, flipped, done
    step: int = 0  # the window's steps before 9a done so far
    el: int = 0  # ticks the running step or lift has taken
    audit1: int = 1  # C1's audit rows for X
    anchor_in: bool = False  # C2's `org.move_in` row naming M
    anchor_out: bool = False  # C1's `org.move_out` row naming M


def _window_steps(s: Window, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.stage == "window":
        deadline = s.t >= MAX_WINDOW and v != "no_deadline_lift"
        if deadline and (s.el == 0 or v != "deadline_between_steps"):
            go("--max-window passed: the lift starts", stage="lifting", el=0)
            return
        if s.step < 3:
            if s.el < STEP_MAX:
                go(f"window step {s.step} runs a tick", t=s.t + 1, el=s.el + 1)
            go(f"window step {s.step} ends", step=s.step + 1, el=0)
        elif s.t < MAX_WINDOW or v == "no_deadline_lift":
            go("apply 9a: no lift from here", stage="flip", el=0)
    elif s.stage == "lifting":
        if s.el < LIFT:
            go("the lift runs a tick", t=s.t + 1, el=s.el + 1)
        else:
            _window_pause(s, LIFT)
            go("the lift ends: C1 held", stage="lifted")
    elif s.stage == "flip":
        if s.el < FLIP:
            go("apply 9b runs a tick", t=s.t + 1, el=s.el + 1)
        if s.el > 0:
            _window_pause(s, FLIP)
            if v == "anchor_after_9c":
                go("apply 9c: C2 held; the anchor is written next", stage="held")
            else:
                go("apply 9c: C2 held, with the org.move_in anchor", stage="held", anchor_in=True)
    elif s.stage == "held":
        if v == "anchor_after_9c" and not s.anchor_in:
            go("the org.move_in anchor commits", anchor_in=True)
        go("a crash; the re-run reads C2 held and goes on with 9d", stage="flipped")
    elif s.stage == "flipped" and not s.anchor_out:
        go("10: C1 moved, org.move_out appended", anchor_out=True, audit1=s.audit1 + 1)
    elif s.stage == "flipped":
        audit1 = 0 if v == "removal_deletes_audit" else s.audit1
        if audit1 < s.audit1:
            raise Violation("I4: C1's audit row count for X decreases")
        if not (s.anchor_in and s.anchor_out):
            raise Violation("I4: the move finishes without both anchors naming M")
        go("11: removal keeps audit_log; done", stage="done", audit1=audit1)


def _window_pause(s: Window, bound: int) -> None:
    """The pause ends inside its own path's bound: the lift's, or 9b-9c's, past
    --max-window; the design states the longer of the two."""
    if s.t > MAX_WINDOW + bound:
        raise Violation(PAUSE)


def window_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Window) -> Out:
        out: Out = []
        _window_steps(s, variant, out)
        return out

    return explore(Window(), steps, lambda s: None, lambda s: s.stage in ("done", "lifted"))


# =======================================================================================
# The reverse move's handover
#
# M' moves X back to C1 while M is `flipped`: (1) the directory hands M's `move_cells` rows
# to M' in one transaction, (2) C1's row goes from `moved` under M to `incoming` under M',
# (3) `loom_in_<m'>` is added to C1's tables, (4) `loom_out_<m>` is dropped. No untagged
# insert of X may land at C1 meanwhile.
# =======================================================================================


class Reverse(NamedTuple):
    step: str = "1"  # the handover's next step; "copy" once (4) is done
    cells: tuple[str, str] = ("M", "M")  # `move_cells` rows of C1 and C2
    m: str = "flipped"  # M's directory state
    m2: str = ""  # M''s directory state
    c1_row: str = "moved"  # C1's row: moved under M, then incoming under M'
    lin: bool = False  # `loom_in_<m'>` on C1's tables
    lout: bool = True  # `loom_out_<m>` on C1's tables
    copied: bool = False  # an M'-tagged insert landed at C1
    other: str = ""  # a third move asking for C1


def _reverse_steps(s: Reverse, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.step == "1":
        if v == "cells_freed_then_taken":
            go("(1) M -> reversed; move_cells freed", step="1b", m="reversed", cells=("", ""))
        else:
            go(
                "(1) M -> reversed, M' open, move_cells handed to M'",
                step="2",
                m="reversed",
                m2="open",
                cells=("M'", "M'"),
            )
    if s.step == "1b" and s.cells == ("", ""):
        go("(1b) M' open takes move_cells", step="2", m2="open", cells=("M'", "M'"))
    first, second = ("4", "3") if v == "drop_before_add" else ("3", "4")
    if s.step == "2":
        go("(2) C1's row: moved under M -> incoming under M'", step=first, c1_row="incoming")
    if s.step == first or s.step == second:
        nxt = second if s.step == first else "copy"
        if s.step == "3":
            go("(3) loom_in_<m'> added to C1's tables, verified", step=nxt, lin=True)
        else:
            go("(4) loom_out_<m> dropped from C1's tables, verified", step=nxt, lout=False)
    # An insert tagged M' (the copy) lands once `loom_out_<m>` is gone; an untagged one (a
    # script, an earlier build) must meet a constraint at every step.
    if not s.lout and not s.copied:
        go("an insert tagged M' lands at C1", copied=True)
    if not s.lout and not s.lin and s.step != "done":
        raise Violation("I7: an untagged insert of X can land at C1 during the handover")
    if s.other == "" and s.cells[0] == "":
        go("another move takes C1's move_cells row", other="took", cells=("other", s.cells[1]))
    if s.step == "copy" and s.copied:
        go("M' copies and flips", step="done")


def reverse_model(variant: str = "", amend: frozenset[str] = AMENDED) -> Outcome:
    def steps(s: Reverse) -> Out:
        out: Out = []
        _reverse_steps(s, variant, out)
        return out

    def check(s: Reverse) -> None:
        if s.other == "took" and (s.m2 in ("", "open") and s.step != "done"):
            raise Violation("move_cells: another move takes a cell of an unfinished move")

    return explore(Reverse(), steps, check, lambda s: s.step == "done")


# =======================================================================================
# Tests
# =======================================================================================

MODELS: dict[str, Callable[..., Outcome]] = {
    "flip": flip_model,
    "owners_postgres": owners_postgres_model,
    "owners_clickhouse": owners_clickhouse_model,
    "fence_inserts": fence_inserts_model,
    "fence_mutation": fence_mutation_model,
    "fence_unfenced": fence_unfenced_model,
    "fence_other_org": fence_other_org_model,
    "dirty": dirty_model,
    "erasure": erasure_model,
    "revocation": revocation_model,
    "refresh": refresh_model,
    "routing": routing_model,
    "restore": restore_model,
    "window": window_model,
    "reverse": reverse_model,
}

I1_FLIP = "I1: the flip commits while C1 may hold a write C2 lacks"
I1_ACK = "I1: C1 acknowledges a write of X that C2 lacks after the flip"
I1_DIRTY = "I1: the final check passes while C2 lacks a write C1 acknowledged"
I2_C2 = "I2: an erasure receipt completes while C2 holds the erased content"
I5 = "I5: a reachable state reaches no finished one"
I6_FLIP = "I6: a C1 process serves X after C2's first write"
I7_ABORTED = "I7: an aborted target holds rows of X"
TWO_HELD = "restore: two cells hold X"
PAUSE = "window: the write pause exceeds --max-window plus the longer of the lift and 9b-9c"
ABORT_HELD = "abort: succeeded with C2 held"

# (model, variant, the violation it reaches): each variant removes one element of the design
BROKEN = (
    ("flip", "no_xmax_wait", I1_FLIP),
    ("flip", "no_seal_ack", I6_FLIP),
    ("flip", "abort_without_takeover", ABORT_HELD),
    ("flip", "lift_after_9a", "I3: both cells hold X"),
    ("flip", "c2_serves_incoming", "I3: C2 commits a client write while C1 holds X"),
    ("flip", "no_capability_check", I6_FLIP),
    ("flip", "fence_skips_marked", I1_FLIP),
    ("flip", "heartbeat_exit", I6_FLIP),
    ("owners_postgres", "trigger_without_owner_check", I7_ABORTED),
    ("owners_postgres", "takeover_without_xmax_wait", I7_ABORTED),
    (
        "owners_postgres",
        "no_clearing",
        "I7: at the flip, C2's rows of X differ from the recorded units",
    ),
    ("owners_clickhouse", "takeover_without_statement_wait", I7_ABORTED),
    ("owners_clickhouse", "no_owner_read", I7_ABORTED),
    ("fence_inserts", "no_settle", I1_ACK),
    (
        "fence_inserts",
        "no_sync_replica",
        "I1: the flip commits while C1 holds a write of X that C2 lacks",
    ),
    ("fence_mutation", "final_check_ignores_mutations", I1_ACK),
    ("fence_mutation", "no_post_ack_check", I1_ACK),
    ("fence_mutation", "ack_while_mutating", I1_ACK),
    ("fence_mutation", "ack_without_write_limit", I1_ACK),
    ("fence_mutation", "mutate_org_unguarded", I1_ACK),
    ("fence_unfenced", "no_unfenced_flush_wait", I1_ACK),
    ("fence_other_org", "no_batch_split", "other org: a write of another org is refused"),
    (
        "fence_other_org",
        "fire_and_forget_fenced",
        "other org: an acknowledged write of another org is dropped",
    ),
    ("dirty", "dirty_mark_do_nothing", I1_DIRTY),
    ("dirty", "snapshot_before_claim", I1_DIRTY),
    ("dirty", "claim_without_claimed", I1_DIRTY),
    ("dirty", "unclaim_before_c2", I1_DIRTY),
    ("dirty", "rerun_skips_claimed", I5),
    ("dirty", "final_check_ignores_claimed", I1_DIRTY),
    ("dirty", "no_drain_xmax_wait", I1_DIRTY),
    ("erasure", "receipt_same_pass", I2_C2),
    ("erasure", "pass_done_before_prune", I2_C2),
    ("erasure", "object_keys_after_copy", I2_C2),
    ("erasure", "no_move_copies", I2_C2),
    (
        "erasure",
        "no_residue_wait",
        "I2: an erasure receipt completes while C1 holds the erased content",
    ),
    ("erasure", "abort_clears_move_first", I2_C2),
    ("revocation", "no_revocation_constraint", "revocation: C1 acknowledges one after the flip"),
    ("revocation", "no_revocation_settle", "revocation: C1 acknowledges one after the flip"),
    (
        "revocation",
        "revocation_not_in_last_pass",
        "revocation: one C1 acknowledged is missing at C2 at 9c",
    ),
    ("refresh", "no_c1_refresh_wait", "refresh: C2's target misses a fold of a copied row"),
    ("refresh", "no_c2_refresh_wait", "refresh: C2's target folds a copied row twice"),
    ("refresh", "target_before_c2_refresh", "refresh: C2's target folds a copied row twice"),
    (
        "routing",
        "placement_at_9a",
        "routing: the placement does not name the authority after abort",
    ),
    (
        "routing",
        "placement_never_changed",
        "routing: the placement does not name the authority once done",
    ),
    ("routing", "held_cache_answers", "I6: C1 serves X after the flip"),
    ("routing", "elsewhere_never_changes", I5),
    ("routing", "no_since_check", "routing: C2 accepts a token from an earlier stay of X"),
    ("restore", "restore_keys_on_placement", TWO_HELD),
    ("restore", "restore_without_moved_repair", TWO_HELD),
    ("restore", "unreadable_restores_backup", TWO_HELD),
    (
        "restore",
        "restore_held_before_abort_ends",
        "I2: the restore clears C1's move_id while C2 holds a copy",
    ),
    ("window", "no_deadline_lift", PAUSE),
    ("window", "deadline_between_steps", PAUSE),
    ("window", "removal_deletes_audit", "I4: C1's audit row count for X decreases"),
    ("window", "anchor_after_9c", "I4: the move finishes without both anchors naming M"),
    (
        "reverse",
        "drop_before_add",
        "I7: an untagged insert of X can land at C1 during the handover",
    ),
    (
        "reverse",
        "cells_freed_then_taken",
        "move_cells: another move takes a cell of an unfinished move",
    ),
)

# (model, amendment, the violation the model reaches without it)
AMENDMENTS = (
    ("owners_postgres", "held_owner", "I7: a superseded run's copy lands in a unit C2 serves"),
    ("owners_postgres", "abort_keeps_c2", ABORT_HELD),
    ("owners_clickhouse", "abort_keeps_c2", ABORT_HELD),
    ("fence_unfenced", "unconstrained_insert_guard", I1_ACK),
    ("restore", "restore_refuses_open", TWO_HELD),
    ("restore", "restore_aborted_held", I5),
    ("restore", "restore_rereads", I5),
)

# (model, variant, the violation it reaches): a timing bound the stores cannot enforce
ASSUMPTIONS = (("owners_clickhouse", "unbounded_send_gap", I7_ABORTED),)


def _shown(outcome: Outcome) -> str:
    return f"{outcome.violation or 'no violation'} in {outcome.states} states after: " + " / ".join(
        outcome.trace
    )


@pytest.mark.parametrize("name", list(MODELS))
def test_the_design_keeps_every_guarantee(name: str) -> None:
    outcome = MODELS[name]()
    assert outcome.violation == "", _shown(outcome)


@pytest.mark.parametrize(("name", "variant", "violation"), BROKEN, ids=[b[1] for b in BROKEN])
def test_each_broken_variant_breaks_its_guarantee(name: str, variant: str, violation: str) -> None:
    outcome = MODELS[name](variant)
    assert outcome.violation.startswith(violation), _shown(outcome)


@pytest.mark.parametrize(
    ("name", "amendment", "violation"), AMENDMENTS, ids=[f"{a[1]}-{a[0]}" for a in AMENDMENTS]
)
def test_each_amendment_is_needed(name: str, amendment: str, violation: str) -> None:
    assert amendment in AMENDED
    outcome = MODELS[name](amend=AMENDED - {amendment})
    assert outcome.violation.startswith(violation), _shown(outcome)


@pytest.mark.parametrize(
    ("name", "variant", "violation"), ASSUMPTIONS, ids=[a[1] for a in ASSUMPTIONS]
)
def test_each_timing_assumption_is_needed(name: str, variant: str, violation: str) -> None:
    outcome = MODELS[name](variant)
    assert outcome.violation.startswith(violation), _shown(outcome)


def test_every_amendment_is_tested() -> None:
    assert {a[1] for a in AMENDMENTS} == AMENDED
