"""State model of moving one org between cells.

`loom cell move` moves org X from cell C1 to cell C2 under move id M. `precopy` copies X's
units while C1 serves; `apply` fences C1, copies what changed, seals C1 and flips; `abort`
empties C2 and returns X to C1. Each cell's `loom.tenancy` row for X carries the authority:
C1's goes `held`, `draining`, `moving`, `sealed`, `moved`; C2's stays `incoming` until step
9c sets it `held`, which is the switch. Every write of a row's state takes the next
`change_seq` under the org registry's writer contract, and each process reads the rows not
`held` beside `loom.orgs` in that order. The directory's `moves` row goes `open`,
`flipping` at 9a, `flipped` at 9d with the placement, then `done`, or `aborted`.
`tenancy_fence` reads the row inside every Postgres write's transaction and refuses
(`LT002`, answered `ORG_MOVING`) what the state does not admit; the `loom_out_<m>` and
`loom_in_<m>` constraints refuse ClickHouse inserts of X, and `ch.mutate_org` refuses a
mutation of X unless the process lists X `held` or `draining` with its gate open.

Each model is a small state machine of the actors one mechanism involves, explored
breadth-first over every interleaving, with a crash after each durable write where a crash
changes what follows. A step that breaks a guarantee raises Violation and the test reports
the shortest trace to the state that shows it. Then I5: every reachable state must still
reach a finished one, and in a model with `abort`, steps of `apply` and the other actors
must reach `done` from every state before an abort, so `abort` cannot stand in for `apply`.
The guarantees:

- I1: every write C1 acknowledged for X is at C2 when C2 commits its first write for X.
- I2: no erased content is stored at either cell once the move is done or aborted, and no
  erasure receipt completes while a copy elsewhere may still hold it.
- I3: at most one cell commits writes for X at any instant.
- I4: each cell gets an audit anchor naming M. That the move never deletes C1's audit rows
  for X rests on the inventory's `kept` class and on removal and the reverse move touching
  no `kept` table, which a test of both delete paths holds, not this model.
- I5: after a crash anywhere, re-running the same command reaches `done`, or `abort` reaches
  `aborted`.
- I6: no C1 answer for X starts after C2 commits its first write for X.
- I7: at the flip, X's rows and objects at C2 are exactly the units the move's current owner
  recorded; after `abort`, C2 holds nothing of X.

And: `abort` never succeeds once C2's row says `held`; no org deletion completes while a
cell holds X's content; C2 serves nothing of X before the flip, and its workers take no
item of X; while C2 answers, the write pause stays within `--max-window` plus the bound of
the path it takes, the lift's or 9b-9c's, so within the longer of the two; no lift or abort
leaves C1 holding X while a constraint of the move refuses its inserts; the placement names
the authority once the move is done; a revocation C1 acknowledged is at C2 before 9c, no
copy leaves C2 accepting a token either cell's revocation of the same key refused, or, at
the copy, refusing one no unexpired row of the key refused, and no narrowing of the merged
row at C2 gives back a token either cell's cutoff refused; C2 judges no call of X after
the flip without X's registry row, and serves X before 9d only while the directory has X
`active`; no reverse move leaves X served by no cell; no rows of M stay in the move tables
once M ends; no other org's write is refused or lost.

Not modelled as actors of their own: a job worker, whose updates in `draining` are writes
like any other and whose drain waits for a count the trigger keeps from growing; and the
batch workers (payload clear, recall counts), whose picks leave out every org
`org_registry.work_refused` lists, the orgs not `active` and the ones a cell lists
`moving`, `sealed`, `moved` or `incoming`, whose ClickHouse mutations are the fence's
mutations, and whose multi-org Postgres batch the trigger refuses whole when a stale
listing let X in, to be retried without X. Every process runs a build that reads the move
states, as the rolling-upgrade rule requires of a cell a move names or that holds a row in
any state but `held`, except one C1 process of an earlier build in the flip model, which
`apply` must catch before 9a by the live processes' `READER_MIGRATION`, and one C2 process
in the erasure model's `floor_ends_at_flip`. A C2 process of an earlier build would serve X
in `incoming`; only that rule excludes it.

Each BROKEN entry removes one element of the mechanism from one model, or from each model
that has it, and names the guarantee that then fails, so every element is shown to be
needed. ASSUMPTIONS are bounds the model takes as given, each shown needed by a variant
that drops it: the start guard on the mover's inserts and the per-run ClickHouse user,
which D2 verifies."""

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
    # The shortest run of steps to the state that shows the violation: a forbidden state, or
    # the state whose next step the guarantees forbid, which the violation names.
    trace: tuple[str, ...]


Out = list[tuple[str, Any]]

I5 = "I5: a reachable state reaches no finished one"
I5_APPLY = "I5: from a reachable state before any abort, apply reaches no done"


def _trace(parent: dict[Hashable, Any], s: Hashable) -> tuple[str, ...]:
    labels: list[str] = []
    while (link := parent[s]) is not None:
        s, label = link
        labels.append(label)
    return tuple(reversed(labels))


def _reaching(
    parent: dict[Hashable, Any],
    back: dict[Hashable, list[tuple[Hashable, str]]],
    goal: Callable[[Any], bool],
    edge: Callable[[str], bool],
) -> set[Hashable]:
    """The states from which steps whose labels pass `edge` reach a state `goal` accepts."""
    reach = {s for s in parent if goal(s)}
    queue = deque(reach)
    while queue:
        for s, label in back.get(queue.popleft(), ()):
            if s not in reach and edge(label):
                reach.add(s)
                queue.append(s)
    return reach


def explore(
    init: Hashable,
    steps: Callable[[Any], Out],
    check: Callable[[Any], None],
    finished: Callable[[Any], bool],
    before_abort: Callable[[Any], bool] | None = None,
) -> Outcome:
    """Breadth-first search over every interleaving of the actors' steps from `init`.

    `steps(s)` lists the labelled successors of s and raises Violation for a step the
    guarantees forbid; `check(s)` raises Violation for a forbidden state. Then I5: every
    reachable state can still reach a finished one, so no interleaving or crash leaves the
    move where no command completes it; and from every state `before_abort` accepts, steps
    not labelled `abort` reach a finished state it still accepts, so re-running `apply`
    completes the move without an abort."""
    parent: dict[Hashable, Any] = {init: None}
    queue = deque([init])
    back: dict[Hashable, list[tuple[Hashable, str]]] = {}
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


# =======================================================================================
# The flip
#
# `apply` and `abort` against C1 process P, whose cached state can be stale and which can
# lose Postgres, or Postgres and Keeper while its ClickHouse reads work; a C1 CLI, which
# consults no gate; a C1 process of an earlier build, which can start at any time before 9a;
# and C2 process Q and a C2 CLI, whose call of X can reach C2 at any time. `tenancy_fence`
# admits writes in `held` and `draining`, and after `moving` commits the xmax wait outlasts
# every write whose trigger read an earlier state, so the delta holds it. Every write of a
# tenancy row's state takes the next `change_seq` under the org registry's writer contract,
# and P's state read runs as the registry's does: it enrolls (its `cell_readers` row at seq
# 0 with a fresh `read_at`), takes its snapshot, applies it, then acknowledges the seq it
# applied. The seal acknowledgement waits until P's row acknowledges a seq at or past the
# seal's or is older than T, which comes after P's stale bound, so no C1 answer starts
# after 9c. T is the row's `window_s`, which enrollment and each acknowledgement write as
# P's own `fence_window()` plus `write_limit_s()`; judged by the mover's settings, which are
# C2's, T can fall short (`window_from_mover`). `abort` takes C2's row first: a 9c of the
# aborted run compares the old owner and fails.
# =======================================================================================

SERVES_READS = ("held", "draining", "moving")
ADMITS_WRITES = ("held", "draining")
C2_EARLY = "C2 serves X before the flip"


class Flip(NamedTuple):
    dir: str = "open"  # the directory's `moves` row
    c1: str = "held"  # C1's `loom.tenancy` row for X
    c2: str = "incoming"
    c2_owner: str = "r"  # "r" the apply run, "a" the abort
    c1_data: int = 0  # client writes C1 acknowledged for X
    c2_data: int = 0  # client writes in the mover's copy at C2
    waited: bool = False  # the xmax wait after the fence write returned
    copied: bool = False  # the delta after that wait committed at C2
    acked: bool = False  # the seal acknowledgement completed
    crashed: bool = False  # apply crashed after 9a; a re-run reads C2's row
    # apply crashed in `moving` before its xmax wait returned, and a re-run took over; it
    # crashes there at most once a run
    rerun: bool = False
    p_cache: str = "held"  # C1 process P: the state its last applied state read listed
    p_link: str = "ok"  # "ok", "no_pg", "no_pg_keeper" (its ClickHouse reads still work)
    p_gated: bool = False  # P's stale bound passed: gated cell-wide
    p_snap: str = ""  # P's state read in flight: the state its snapshot read
    # the state P's `cell_readers` row acknowledges, "" for seq 0 (enrolled) or a seq below
    # the seal's
    p_ack: str = "held"
    p_old: bool = False  # P's row's `read_at` is older than its T
    e_live: bool = False  # a C1 process of an earlier build is running
    write: str = ""  # a write of X by P or the CLI: "", "admitted", "passed"
    mark: bool = False  # the write's trigger read `draining` or `moving`: it marks M's keys dirty
    writes: int = 0
    q_cache: str = "incoming"  # C2 process Q: the state its last read listed
    c2_call: bool = False  # a call of X, to Q or by a C2 CLI, has reached C2
    c2_first: bool = False  # C2 committed its first client write for X
    abort: str = ""  # "", "refused", the abort's next step "2" to "5", "done"
    rows1: bool = True  # C1's move tables hold rows of M
    rows2: bool = True  # C2's
    failed_over: bool = False  # C1's Postgres failed over during this seal's acknowledgement


def _flip_acked(s: Flip, v: str) -> bool:
    if v == "no_seal_ack":
        return True
    if s.p_ack in ("sealed", "moved") or s.p_old:
        return True
    # Without Keeper P writes no heartbeat, yet it answers from its cache until its stale
    # bound: counted gone once its heartbeat stops, it can still serve X after 9c.
    return v == "heartbeat_exit" and s.p_link == "no_pg_keeper"


def _flip_mover(s: Flip, v: str, out: Out) -> None:
    if s.dir == "open":
        if s.c1 == "held":
            out.append(("precopy: a pass copies C1 to C2", s._replace(c2_data=s.c1_data)))
            out.append(("apply 1: C1 held -> draining", s._replace(c1="draining")))
        if s.c1 == "draining":
            out.append(
                (
                    "apply 2: C1 draining -> moving",
                    s._replace(c1="moving", waited=False, copied=False),
                )
            )
        if s.c1 == "moving" and not s.waited and not s.rerun and s.abort == "":
            # The re-run's takeover ends only the mover's own sessions, which hold no client
            # write, so a write whose trigger read `draining` may still be open.
            label = "apply crashes before its xmax wait returns; a re-run takes over"
            out.append((label, s._replace(rerun=True)))
        # The re-run runs the database-wide wait again.
        skips = v == "no_xmax_wait" or (s.rerun and v == "rerun_skips_fence_wait")
        if s.c1 == "moving" and not s.waited and (skips or s.write != "passed"):
            who = "the re-run's" if s.rerun else "the"
            out.append((f"apply 2: {who} xmax wait returns", s._replace(waited=True, rerun=False)))
        if s.c1 == "moving" and s.waited and not s.copied:
            out.append(
                ("apply 5: the delta commits at C2", s._replace(c2_data=s.c1_data, copied=True))
            )
        if s.c1 == "moving" and s.copied:
            # An acknowledgement at a seq below the seal's does not count.
            sealed = s._replace(c1="sealed", acked=False, p_ack="")
            out.append(("apply 7: C1 moving -> sealed", sealed))
        if s.c1 == "sealed" and not s.acked and _flip_acked(s, v):
            done = s._replace(acked=True, failed_over=False)
            out.append(("apply 7: the seal acknowledgement completes", done))
        # apply refuses at the drain, the seal and 9a unless every live process of both
        # cells runs `READER_MIGRATION` or later, and the seal while C1 holds a recent
        # reader row with no `window_s`, which only an earlier build writes, so that it does
        # not start a window it would lift; I6 needs only the check at 9a, since an
        # earlier-build process can start at any time before it.
        if s.c1 == "sealed" and s.acked and (not s.e_live or v == "no_reader_migration_check"):
            out.append(("apply 9a: moves open -> flipping", s._replace(dir="flipping")))
    if s.dir == "flipping" and s.c2 == "incoming" and s.c2_owner == "r":
        if not s.crashed:
            out.append(("apply crashes after 9a; a re-run starts", s._replace(crashed=True)))
        if not (s.crashed and v == "rerun_skips_9c"):
            if s.c2_data != s.c1_data or s.write == "passed":
                raise Violation("I1: the flip commits while C1 may hold a write C2 lacks")
            label = "apply 9c, after reading C2's row not held" if s.crashed else "apply 9c"
            out.append((f"{label}: C2 incoming -> held", s._replace(c2="held", crashed=False)))
    if s.dir == "flipping" and s.c2 == "held":
        out.append(("apply 9d: moves flipping -> flipped", s._replace(dir="flipped")))
    if s.dir == "flipped" and s.c1 == "sealed":
        out.append(("apply 10: C1 sealed -> moved", s._replace(c1="moved")))
    if s.dir == "flipped" and s.c1 == "moved":
        # Both rows still record M here, so `cell_move_owner` admits the deletes.
        label, done = "apply 11: removal; moves flipped -> done", s._replace(dir="done")
        if v != "done_keeps_m_rows":
            label = f"{label}; M's move-table rows deleted"
            done = done._replace(rows1=False, rows2=False)
        out.append((label, done))
    lifts = s.dir == "open" or (v == "lift_after_9a" and s.dir == "flipping")
    if lifts and s.c1 in ("draining", "moving", "sealed"):
        out.append(
            (
                "lift: C1 -> held",
                s._replace(
                    c1="held",
                    waited=False,
                    rerun=False,
                    copied=False,
                    acked=False,
                    failed_over=False,
                ),
            )
        )


def _flip_abort(s: Flip, v: str, out: Out) -> None:
    if s.abort == "" and s.dir in ("open", "flipping"):
        if s.c2 == "held":
            out.append(
                ("abort 1: the compare-and-set finds C2 held; refused", s._replace(abort="refused"))
            )
        elif v == "abort_without_takeover":
            out.append(("abort 1: reads C2 not held", s._replace(abort="2", rerun=False)))
        elif s.c2 == "incoming":
            took = s._replace(c2_owner="a", abort="2", rerun=False)
            out.append(("abort 1: C2's owner -> the abort", took))
    if s.abort == "2" and s.dir in ("open", "flipping"):
        out.append(("abort 2: moves -> aborted", s._replace(dir="aborted", abort="3")))
    if s.abort == "3":
        out.append(("abort 3: C2 emptied of X", s._replace(c2_data=0, abort="4")))
    if s.abort == "4":
        # Its session passes `cell_move_owner` while C1's row still records M.
        label = "abort 4: deletes M's C1 move-table rows; C1 -> held, move_id cleared"
        out.append((label, s._replace(c1="held", abort="5", rows1=False)))
    # A write whose trigger read `draining` or `moving` before step 4's commit can commit its
    # dirty mark after it. Step 5 deletes those late rows at C1 only after its end waits and
    # the database-wide xmax wait at C1, which outlasts that write, and with `loom.move_id`
    # reset, since no session of M passes `cell_move_owner` once C1's row no longer records M.
    if s.abort == "5" and (s.write != "passed" or v == "abort_deletes_before_end_waits"):
        label = "abort 5: deletes M's C2 move-table rows, C2 -> moved; then C1's late ones"
        out.append((label, s._replace(c2="moved", abort="done", rows1=False, rows2=False)))


def _flip_processes(s: Flip, v: str, out: Out) -> None:
    if s.p_link == "ok":
        if s.p_snap:  # its stale bound counts from the read's start
            p = s._replace(p_cache=s.p_snap, p_gated=False, p_snap="", p_ack=s.p_snap, p_old=False)
            out.append((f"P's state read lands; P applies C1 {s.p_snap}, then acknowledges", p))
        elif (s.p_cache, s.p_gated, s.p_ack) != (s.c1, False, s.c1):
            # Enrolling first keeps an old row from standing for a read whose snapshot
            # predates the seal; acknowledging at the snapshot would leave P serving its
            # earlier state until it applies this one.
            label = f"P enrolls; its state read takes its snapshot: C1 {s.c1}"
            p = s._replace(p_snap=s.c1, p_ack="", p_old=False)
            if v == "read_without_enrolling":
                label = f"P's state read takes its snapshot, not enrolled: C1 {s.c1}"
                p = s._replace(p_snap=s.c1)
            elif v == "ack_before_apply":
                label, p = f"{label}; acknowledges it", p._replace(p_ack=s.c1)
            out.append((label, p))
        out.append(("P loses Postgres", s._replace(p_link="no_pg", p_snap="")))
    else:
        out.append(("P reaches Postgres again", s._replace(p_link="ok")))
        if not s.p_gated:
            out.append(("P passes its stale bound: gated cell-wide", s._replace(p_gated=True)))
    if s.p_gated and not s.p_snap and not s.p_old:
        out.append(("P's row's read_at is older than T", s._replace(p_old=True)))
    # Enrollment writes P's `window_s` with its row, so an enrolled row ages by P's own T.
    # Judged by the mover's settings instead, P's row can age out sooner than P's gate.
    if v == "window_from_mover" and s.p_snap and not s.p_gated and not s.p_old:
        label = "by the mover's shorter window P's enrolled row is older than T"
        out.append((label, s._replace(p_old=True)))
    # A failover can promote a standby that missed P's latest acknowledgements, which commit
    # locally, so P's row shows an older seq and an older read_at while P's gate is open. Its
    # enrollment commits durably, so the row is still there. The acknowledgement counts a
    # row's age from the later of its read_at and the run's first read on C1's current
    # timeline, which follows the failover, so P's row still ages only once P is gated. Here
    # only the seal acknowledgement reads the rows, so the failover comes while it waits.
    if not s.failed_over and s.c1 == "sealed" and not s.acked:
        label = "C1 fails over; P's row shows an older seq and read_at"
        fo = s._replace(failed_over=True, p_ack="")
        if v == "age_ignores_failover" and not s.p_gated:
            label, fo = f"{label}, already older than T", fo._replace(p_old=True)
        out.append((label, fo))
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
        mark = passes and s.c1 in ("draining", "moving")
        out.append(
            (
                f"its trigger reads C1 {s.c1}: {verdict}",
                s._replace(write="passed" if passes else "", mark=mark),
            )
        )
    if s.write == "passed":
        if s.c2 == "held" or s.c2_first:
            raise Violation("I3: C1 commits a client write while C2 holds X")
        label = "the write commits at C1" + (", with its dirty mark" if s.mark else "")
        done = s._replace(write="", mark=False, c1_data=s.c1_data + 1, rows1=s.rows1 or s.mark)
        out.append((label, done))
        out.append(("the write rolls back", s._replace(write="", mark=False)))
    if not s.e_live and s.dir == "open":
        out.append(("an earlier-build C1 process starts", s._replace(e_live=True)))
    if s.e_live:
        out.append(("the earlier-build C1 process stops", s._replace(e_live=False)))
    if s.q_cache != s.c2:
        out.append((f"Q reads C2 {s.c2}", s._replace(q_cache=s.c2)))
    # A call that C2 refuses is retried, so once it reaches C2 it stays until C2 admits it.
    if not s.c2_call:
        out.append(("a call of X reaches C2", s._replace(c2_call=True)))
        return
    # Q's gate answers X only once its listing says `held`.
    q_admits = s.q_cache == "held" or (v == "c2_gate_serves_incoming" and s.q_cache == "incoming")
    if q_admits and s.c2 != "held":
        raise Violation(C2_EARLY)
    # A write by Q, or by a C2 CLI, which consults no gate: the trigger admits it in `held`.
    c2_passes = s.c2 == "held" or (v == "c2_trigger_passes_incoming" and s.c2 == "incoming")
    if c2_passes and not s.c2_first:
        if s.c1 in ADMITS_WRITES:
            raise Violation("I3: C2 commits a client write while C1 holds X")
        if s.c2_data != s.c1_data:
            raise Violation("I1: C2 commits its first write without every write C1 acknowledged")
        out.append(("C2 commits its first client write", s._replace(c2_first=True)))


def _flip_check(s: Flip) -> None:
    if s.c1 in ADMITS_WRITES and s.c2 == "held":
        raise Violation("I3: both cells hold X")
    if s.c2_first and ((not s.p_gated and s.p_cache in SERVES_READS) or s.e_live):
        raise Violation("I6: a C1 process serves X after C2's first write")
    if s.dir == "aborted" and s.c2 == "held":
        raise Violation("abort: succeeded with C2 held")
    if s.abort == "done" and s.c2_data != 0:
        raise Violation(I7_ABORTED)
    if (s.dir == "done" or s.abort == "done") and (s.rows1 or s.rows2):
        raise Violation(MOVE_ROWS_LEFT)


def flip_model(variant: str = "") -> Outcome:
    def steps(s: Flip) -> Out:
        out: Out = []
        _flip_mover(s, variant, out)
        _flip_abort(s, variant, out)
        _flip_processes(s, variant, out)
        return out

    def finished(s: Flip) -> bool:
        return (s.dir, s.c1, s.c2) == ("done", "moved", "held") or s.abort == "done"

    return explore(Flip(), steps, _flip_check, finished, lambda s: s.abort in ("", "refused"))


# =======================================================================================
# Owners at C2: two runs, a takeover and an abort
#
# Two `apply` runs and an `abort` race on one move. A takeover writes its owner on the
# directory's row, C1's row and C2's row, appending the directory's old owner to the row's
# list of owners no takeover has outlasted, then handles every listed owner, a run an
# earlier takeover replaced and that takeover stopped before its waits included: it ends
# that run's Postgres sessions at once, the only ones whose trigger read that owner; that
# run's user, dropped and confirmed gone on every replica, starts no statement, and the wait
# for its queries to end outlasts every ClickHouse statement that read C2's row naming that
# owner. Once its waits return it removes the owners it handled from the list. A bucket
# request is signed after a read of C2's row naming its owner and expires at that read plus
# the bucket bound, so the bucket wait outlasts it, a retry included; `plan` probes that the
# store refuses an expired request and refuses the move when it does not. The first pass
# clears X at C2 and sets C2's `cleared_by = M`, so a row or object an earlier stay left
# there is gone before any unit is recorded. One model per store keeps each small. Objects
# are verified only when copied, so the final check before 9a sees the bucket's record, not
# its bytes; a superseded run's late DELETE stands for its clearing and its step (4).
# =======================================================================================


class Run(NamedTuple):
    # the takeover's next write ("start", "c1", "c2"), then "wait", "ready", or "stopped"
    phase: str = "start"
    pg: str = ""  # its Postgres copy: "", "read" (at C1), "written" (passed C2's trigger)
    # its ClickHouse statement at C2 after the owner read before it: "clear_read",
    # "delete_read", "insert_read" until the statement starts, "clearing", "deleting",
    # "inserting" while it runs, and "cleared", "deleted", "inserted" once it has ended
    ch: str = ""


STATEMENTS = ("clear_read", "clearing", "delete_read", "deleting", "insert_read", "inserting")
SENDS = {
    "clickhouse": {
        "clear_read": ("sends its clearing DELETE", "clearing"),
        "delete_read": ("sends its batched DELETE", "deleting"),
        "insert_read": ("sends its ClickHouse INSERT", "inserting"),
    },
    "bucket": {
        "clear_read": ("sends its signed DELETEs under X's prefixes", "clearing"),
        "insert_read": ("sends its signed PUT of the unit's object", "inserting"),
    },
}
# the statements, read but not started, the takeover stops waiting for without a start bound
UNBOUNDED = {
    "unbounded_send_gap": ("insert_read",),
    "unbounded_delete_gap": ("clear_read", "delete_read"),
    # boto3 signs each retry when it sends it, so an unexpiring request can start any time
    "bucket_request_without_expiry": ("clear_read", "insert_read"),
}


class Owners(NamedTuple):
    dir: str = "open"
    d_owner: str = "1"
    c1: str = "held"
    c1_owner: str = "1"
    c2: str = "incoming"
    c2_owner: str = "1"
    stray: bool = True  # a row or object of X an aborted earlier move left at C2
    cleared: bool = False  # C2's `cleared_by = M`: the first pass cleared X at C2
    pg: bool = False  # C2 holds the Postgres unit's rows and its record (one transaction)
    ch: int = 0  # copies of the ClickHouse unit's block, or of the unit's object, at C2
    ch_rec: bool = False  # C2 records the ClickHouse unit, or the unit's object
    run1: Run = Run(phase="ready")
    run2: Run = Run()
    abort: str = "start"
    # the directory row's list of owners no takeover has outlasted yet: "1", "2", "a" or
    # "r", a restore's recovery token
    unwaited: frozenset[str] = frozenset()
    # a restore of C1 wrote a recovery's token "r" on the directory row and C1's row; the
    # abort's actor is then `recover`, the one command that takes the rows from it
    restored: bool = False
    # the bucket's answer to plan's probe: "" until probed, "ok" (it refuses an expired
    # request), "ignores" (it accepts one), "refused" (plan refused the move)
    probe: str = "ok"


RUN_FIELD = {"1": "run1", "2": "run2"}


def _owners_listed(s: Owners, me: str, v: str) -> frozenset[str]:
    """The directory row's list once `me` writes its owner there: the owner it replaces is
    appended, and a run's own token is never listed."""
    kept = frozenset() if v == "takeover_waits_only_replaced" else s.unwaited
    return (kept | {s.d_owner}) - {me}


def _owners_waited(s: Owners, me: str, v: str) -> bool:
    """The takeover's waits, for each listed owner: its Postgres sessions are gone (ended,
    or their transactions ended first), and the statement and bucket waits outlast every
    statement or request whose owner read came before the owner change, since each starts
    within its bound after that read (ASSUMPTIONS, and a bucket request's expiry)."""
    unbounded = UNBOUNDED.get("bucket_request_without_expiry" if s.probe == "ignores" else v, ())
    for r, run in (("1", s.run1), ("2", s.run2)):
        if r == me or r not in s.unwaited:
            continue
        if run.pg == "written" and v != "takeover_without_session_wait":
            return False
        waited = run.ch in STATEMENTS and run.ch not in unbounded
        if waited and v != "takeover_without_statement_wait":
            return False
    return True


def _owners_end_sessions(s: Owners, me: str, who: str, v: str, out: Out) -> None:
    """A takeover ends the listed runs' Postgres sessions at once: a copy transaction rolls
    back, and every later write of that run is refused."""
    if v == "takeover_without_session_wait":
        return
    for r, run in (("1", s.run1), ("2", s.run2)):
        if r != me and r in s.unwaited and run.pg != "":
            ended = s._replace(**{RUN_FIELD[r]: run._replace(pg="")})
            out.append((f"{who}: ends run {r}'s Postgres sessions", ended))


def _owners_trigger(s: Owners, r: str, v: str) -> bool:
    """Whether `tenancy_fence` at C2 admits a write of run r's move session: only with the
    row's owner, in `incoming` and in `held` alike."""
    if s.c2 == "held":
        # Passing every write in `held` lets a run superseded before 9c land a copy
        # transaction, read before the takeover, in a unit C2 already serves.
        return v == "held_passes_every_session" or s.c2_owner == r
    return v == "trigger_without_owner_check" or s.c2_owner == r


def _owners_land(s: Owners) -> None:
    if s.c2 == "held":
        raise Violation("I7: a superseded run's statement lands in a unit C2 serves")


def _owners_takeover(s: Owners, r: str, run: Run, v: str, out: Out) -> None:
    def put(label: str, phase: str, **kw: Any) -> None:
        out.append(
            (f"run {r}: {label}", s._replace(**{RUN_FIELD[r]: run._replace(phase=phase)}, **kw))
        )

    if run.phase in ("start", "c1") and s.restored:
        put("finds a recovery's token on the rows; refused", "stopped")
    elif run.phase == "start" and s.dir in ("open", "flipping", "flipped"):
        put(f"the directory's owner -> {r}", "c1", d_owner=r, unwaited=_owners_listed(s, r, v))
    elif run.phase == "c1":
        put(f"C1's owner -> {r}", "c2", c1_owner=r)
    if run.phase == "c2" and s.c2 in ("incoming", "held"):
        # A run never takes C2's row from an abort. Otherwise a re-run takes the row back
        # after the abort's step 1 and commits 9c before the abort's directory write, and
        # the abort then commits `aborted` with C2 `held`.
        if s.c2_owner == "a" and v != "run_retakes_c2_from_abort":
            put("finds an abort holding C2's row; refused", "stopped")
        else:
            put(f"C2's owner -> {r}", "wait", c2_owner=r)
    if run.phase == "wait":
        _owners_end_sessions(s, r, f"run {r}", v, out)
        if _owners_waited(s, r, v):
            # It removes every owner it handled; its own token, listed only once another
            # takeover has replaced it, stays.
            put("the takeover's waits return on both cells", "ready", unwaited=s.unwaited & {r})


def _owners_statements(s: Owners, r: str, run: Run, store: str, v: str, out: Out) -> None:
    """Statements a run has started finish whether or not it still owns the move."""

    def put(label: str, run_kw: dict[str, str], **kw: Any) -> None:
        out.append(
            (f"run {r}: {label}", s._replace(**{RUN_FIELD[r]: run._replace(**run_kw)}, **kw))
        )

    if run.pg == "read":
        if _owners_trigger(s, r, v):
            put("its C2 copy transaction passes the trigger", {"pg": "written"})
        else:
            put("its C2 copy transaction is refused by the trigger", {"pg": ""})
    if run.pg == "written":
        _owners_land(s)
        put("its C2 copy transaction commits the unit and its record", {"pg": ""}, pg=True)
    bucket = store == "bucket"
    sends = SENDS.get(store, {})
    if run.ch in sends:
        label, sent = sends[run.ch]
        put(label, {"ch": sent})
        if bucket and v != "bucket_request_without_expiry" and s.probe != "ignores":
            put("its signed request expires unsent; the bucket refuses it", {"ch": ""})
    if run.ch in ("clearing", "deleting", "inserting"):
        _owners_land(s)
    if run.ch == "clearing":
        stray = s.stray and v == "no_clearing"
        # The final check's detection sees a ClickHouse DELETE, not a bucket DELETE.
        ch_rec = s.ch_rec and bucket
        put("its clearing DELETE ends at C2", {"ch": "cleared"}, ch=0, ch_rec=ch_rec, stray=stray)
    if run.ch == "deleting":
        put("its batched DELETE ends at C2", {"ch": "deleted"}, ch=0, ch_rec=False)
    if run.ch == "inserting":
        landed = 1 if bucket else min(s.ch + 1, 2)  # a PUT of one key is idempotent
        label = "its PUT lands at C2" if bucket else "its INSERT lands at C2"
        put(label, {"ch": "inserted"}, ch=landed)
    if run.ch == "cleared":
        if _owners_trigger(s, r, v):
            put("sets C2's cleared_by = M", {"ch": ""}, cleared=True, pg=True)
        else:
            put("its cleared_by write is refused by the trigger", {"ch": ""})
    if run.ch == "inserted":
        if _owners_trigger(s, r, v):
            put("records the unit at C2", {"ch": ""}, ch_rec=True)
        else:
            put("its record write is refused by the trigger", {"ch": ""})


def _owners_run(s: Owners, r: str, run: Run, store: str, v: str, out: Out) -> None:
    def put(label: str, run_kw: dict[str, str] | None = None, **kw: Any) -> None:
        out.append(
            (
                f"run {r}: {label}",
                s._replace(**{RUN_FIELD[r]: run._replace(**(run_kw or {}))}, **kw),
            )
        )

    _owners_takeover(s, r, run, v, out)
    _owners_statements(s, r, run, store, v, out)
    if run.phase != "ready":
        return
    owner_read = s.c2_owner == r or v == "no_owner_read"
    if s.dir == "open" and not s.cleared and s.c2 == "incoming" and run.ch == "":
        if store == "postgres" and _owners_trigger(s, r, v):
            stray = s.stray and v == "no_clearing"
            put(
                "the first pass clears X at C2 and sets cleared_by = M",
                cleared=True,
                stray=stray,
                ch=1,
                ch_rec=True,
            )
        if store != "postgres" and owner_read:
            put("reads C2's row naming itself for the clearing", {"ch": "clear_read"})
    if store == "postgres" and s.dir == "open" and s.cleared and not s.pg and run.pg == "":
        put("reads the Postgres unit at C1", {"pg": "read"})
    if store == "clickhouse" and s.dir == "open" and s.cleared and owner_read:
        if run.ch == "" and (s.ch != 1 or not s.ch_rec):
            put("reads C2's row naming itself for its batched DELETE", {"ch": "delete_read"})
        if run.ch == "deleted":
            put("reads C2's row naming itself for its INSERT", {"ch": "insert_read"})
    if store == "bucket" and s.dir == "open" and s.cleared and owner_read:
        if run.ch == "" and not s.ch_rec:
            put("reads C2's row naming itself; signs the object's PUT", {"ch": "insert_read"})
    if s.dir == "open" and s.c1 == "held" and s.c1_owner == r:
        put("C1 -> sealed (the window, abstracted)", c1="sealed")
    # The final check compares the units M recorded; a stray outside them does not show, nor
    # does an object deleted after its copy was verified.
    checked = s.cleared and s.pg and s.ch == 1 and s.ch_rec
    seen = s.cleared and s.pg and s.ch_rec if store == "bucket" else checked
    if s.dir == "open" and s.d_owner == r and s.c1 == "sealed" and seen and run.pg == run.ch == "":
        put("the final check passes; 9a: moves -> flipping", dir="flipping")
    if s.dir == "flipping" and s.c2 == "incoming" and s.c2_owner == r:
        if not checked or s.stray:
            raise Violation(I7_FLIP)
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

    if s.restored:
        _owners_recover(s, v, out)
    elif a in ("start", "failed") and s.dir in ("open", "flipping"):
        if s.c2 == "held":
            put("step 1: the compare-and-set finds C2 held; refused", "refused")
        elif s.c2 == "incoming":
            put("step 1: C2's owner -> the abort", "c1", c2_owner="a")
    if a == "c1":
        put("C1's owner -> the abort", "dir", c1_owner="a")
    if a == "dir" and s.dir in ("open", "flipping"):
        listed = _owners_listed(s, "a", v)
        put("the directory's owner -> the abort", "wait", d_owner="a", unwaited=listed)
    if a in ("wait", "w3", "w4", "w5"):
        _owners_end_sessions(s, "a", "abort", v, out)
    if a == "wait" and _owners_waited(s, "a", v):
        put("the takeover waits return", "2", unwaited=s.unwaited & {"a"})
    if a == "2" and s.dir in ("open", "flipping"):
        if s.d_owner == "a":
            put("step 2: moves -> aborted", "3", dir="aborted")
        else:
            put("step 2: the compare-and-set fails: another run took over", "failed")
    if a in ("3", "4", "5") and (s.c1_owner != "a" or s.c2_owner != "a"):
        put("a re-run takes C1's and C2's rows back", "w" + a, c1_owner="a", c2_owner="a")
    if a in ("w3", "w4", "w5") and _owners_waited(s, "a", v):
        put("the re-run's takeover waits return", a[1], unwaited=s.unwaited & {"a"})
    if a == "3" and s.c2_owner == "a":
        put(
            "step 3: deletes X at C2", "4", stray=False, pg=False, ch=0, ch_rec=False, cleared=False
        )
    if a == "4" and s.c1_owner == "a":
        put("step 4: C1 -> held", "5", c1="held")
    if a == "5" and s.c2_owner == "a":
        put("step 5: C2 -> moved", "done", c2="moved")


def _owners_restore(s: Owners, v: str, out: Out) -> None:
    """A restore of C1 while M is open: `loom cell restore` writes a recovery's token on the
    directory row, listing the owner it replaces, and C1's row `sealed` under it. A run's
    open copy transaction at C2, which the restore does not reach, can still commit."""
    if s.restored or s.dir != "open" or s.abort != "start":
        return
    listed = s.unwaited if v == "restore_change_unlisted" else _owners_listed(s, "r", v)
    label = "a restore of C1: the directory's owner -> a recovery's token; C1 sealed under it"
    out.append(
        (label, s._replace(restored=True, d_owner="r", unwaited=listed, c1="sealed", c1_owner="r"))
    )


def _owners_recover(s: Owners, v: str, out: Out) -> None:
    """`recover` once the restore has ended: it takes the directory row, C1's row and C2's,
    then runs the takeover's waits and, with M open, abort steps 2-5."""

    def put(label: str, phase: str, **kw: Any) -> None:
        out.append((f"recover: {label}", s._replace(abort=phase, **kw)))

    if s.abort == "start":
        listed = _owners_listed(s, "a", v)
        put("the directory's owner -> recover", "rc1", d_owner="a", unwaited=listed)
    if s.abort == "rc1":
        put("C1's owner -> recover", "rc2", c1_owner="a")
    if s.abort == "rc2":
        put("C2's owner -> recover", "wait", c2_owner="a")


def _owners_check(s: Owners) -> None:
    if s.c1 == "held" and s.c2 == "held":
        raise Violation("I3: both cells hold X")
    if s.dir == "aborted" and s.c2 == "held":
        raise Violation("abort: succeeded with C2 held")
    if s.abort == "done" and (s.pg or s.ch or s.ch_rec or s.stray):
        raise Violation(I7_ABORTED)
    if s.c2 == "held" and not (s.pg and s.ch == 1 and s.ch_rec and not s.stray):
        raise Violation("I7: what C2 serves of X differs from the recorded units")


def _owners_model(store: str, variant: str) -> Outcome:
    def steps(s: Owners) -> Out:
        out: Out = []
        if s.probe == "":
            # Nothing in CI shows that the deployment's store refuses an expired request.
            ignores = "ignores" if variant == "no_bucket_probe" else "refused"
            label = "nothing probes it" if ignores == "ignores" else "plan refuses the move"
            out.append(
                ("plan's probe: the bucket refuses expired requests", s._replace(probe="ok"))
            )
            out.append((f"the bucket accepts expired requests; {label}", s._replace(probe=ignores)))
            # A store that tolerates clock skew accepts a request sent soon after its expiry
            # and refuses one sent long after, so the probe sends within 1 s of expiry.
            late = variant == "probe_long_after_expiry"
            label = "a later probe passes" if late else "plan's probe, 1 s past expiry, refuses"
            tolerant = "ignores" if late else "refused"
            label = f"the bucket accepts requests up to a minute past expiry; {label}"
            out.append((label, s._replace(probe=tolerant)))
            return out
        for r, run in (("1", s.run1), ("2", s.run2)):
            _owners_run(s, r, run, store, variant, out)
        _owners_abort(s, variant, out)
        if store == "postgres":
            _owners_restore(s, variant, out)
        return out

    return explore(
        Owners(probe="" if store == "bucket" else "ok"),
        steps,
        _owners_check,
        lambda s: s.dir == "done" or s.abort == "done" or s.probe == "refused",
        lambda s: s.abort in ("start", "refused") and not s.restored,
    )


def owners_postgres_model(variant: str = "") -> Outcome:
    return _owners_model("postgres", variant)


def owners_clickhouse_model(variant: str = "") -> Outcome:
    return _owners_model("clickhouse", variant)


def owners_bucket_model(variant: str = "") -> Outcome:
    return _owners_model("bucket", variant)


# =======================================================================================
# Owners at C1
#
# C1's tables live in a Replicated database: an ALTER runs once, and the database's DDL log
# carries it to every replica, which applies the log in order whenever its worker reaches
# it. A statement is sent to either replica and ends once that replica has applied it. Each
# ADD names a fresh constraint, `loom_out_<m>_<owner>`, verified by that name on every
# replica, so a replica that shows it has applied every entry logged before it. A lift or an
# abort drops every `loom_out_<m>_*` the replica it sends the DROP to shows, waits until
# every replica that answers has applied the log to its end, and drops again while one of
# them shows a name: a replica's names are a function of the entries it has applied, so a
# replica that stopped answering shows none once it applies the same entries, and refuses
# X's inserts until then. Run 1 has one C1 statement in flight, its lift's DROP or step 4's
# ADD, when run 2 or an abort takes over; or it lifts on its own, after its ADD reached only
# replica A or while an ADD it gave up on before it was logged still runs, which the lift
# waits out first. Run 2 may instead lift once its own fence wait in `moving` passes
# `--wait`, which comes only after the takeover's waits have returned, since the takeover
# ends run 1's Postgres sessions at once rather than stop at `--wait`: until then run 1's
# user and statement remain. Either replica may stop answering during a lift, or during an
# abort's drops once its waits have returned. Stale process S sends an untagged insert of X,
# which a replica showing no constraint admits. Every mover ClickHouse statement at C1
# starts only after a read of C1's row naming its run's owner, and the takeover waits out
# every one whose read came first, as at C2.
# =======================================================================================

C1_DDL = {"drop": "its lift's DROP", "add": "step 4's ADD"}
C1_ABORT_LEFT = "abort: C1 holds X while a loom_out_<m> constraint refuses its inserts"
C1_LIFT_LEFT = "lift: C1 holds X while a loom_out_<m> constraint refuses its inserts"


class C1Owner(NamedTuple):
    kind: str = ""  # run 1's statement in flight: "drop" or "add"; "" until chosen
    # who takes over from run 1: "2" (a second run), "a" (an abort), "" (run 1 lifts alone)
    taker: str = ""
    c1: str = "moving"  # C1's row for X
    owner: str = "1"  # its owner
    # C1's database DDL log: "+n" adds `loom_out_<m>_n`, "-..." drops each name it lists
    log: tuple[str, ...] = ()
    at_a: int = 0  # entries replica A, the one the mover reads, has applied
    at_b: int = 0
    down: str = ""  # the replica that stopped answering for good: "", "a" or "b"
    run1: str = "ddl"  # "ddl", "read" (its owner read), "sent" (its entry logged), "ended"
    r1_at: int = -1  # the log index of run 1's entry
    r1_via: str = ""  # the replica run 1 sent it to: "a" or "b"
    # the taker: "start", "wait", "ready", then run 2's "verify", "copied" (its last pass
    # read C1) and "flipped", or its lift's "lift", "lifting" and "lifted", or the abort's
    # "dropping" and "done"
    t: str = "start"
    a_at: int = -1  # the log index of the abort's DROP
    landed: bool = False  # S's insert landed at C1, acknowledged
    stray: bool = False  # run 1's step 4 ADD, given up on before it was logged, still runs


def _c1_names(log: tuple[str, ...], applied: int) -> frozenset[str]:
    """The `loom_out_<m>_*` names a replica shows once it has applied `applied` entries."""
    names: set[str] = set()
    for entry in log[:applied]:
        if entry[0] == "+":
            names.add(entry[1:])
        else:
            names.difference_update(entry[1:])
    return frozenset(names)


def _c1_entry(entry: str) -> str:
    if entry[0] == "+":
        return f"ADD loom_out_<m>_{entry[1:]}"
    return f"DROP {', '.join(f'loom_out_<m>_{n}' for n in entry[1:]) or 'of nothing'}"


def _c1_answering(s: C1Owner) -> tuple[str, ...]:
    return tuple(r for r in ("a", "b") if r != s.down)


def _c1_dropped(s: C1Owner, every: bool) -> bool | None:
    """After a DROP: None until every replica the wait covers, each one or those that
    answer, has applied the log to its end, then whether none of them shows a
    `loom_out_<m>_*`."""
    waited = ("a", "b") if every else _c1_answering(s)
    if any(getattr(s, f"at_{r}") < len(s.log) for r in waited):
        return None
    return not any(_c1_names(s.log, getattr(s, f"at_{r}")) for r in waited)


def _c1_run1(s: C1Owner, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    what = C1_DDL[s.kind]
    # The lift first waits until none of the run's own statements is still running.
    if s.run1 == "ddl" and s.stray and v != "lift_ignores_own_add":
        return
    if s.run1 == "ddl":
        if s.owner == "1" or v == "c1_ddl_without_owner_read":
            go(f"run 1: reads C1's row naming itself for {what}", run1="read")
        else:
            go("run 1: reads C1's row naming another owner; stops", run1="ended")
    elif s.run1 == "read":
        for r in _c1_answering(s):
            names = _c1_names(s.log, getattr(s, f"at_{r}"))
            entry = "-" + "".join(sorted(names)) if s.kind == "drop" else "+1"
            go(
                f"run 1: sends {what} to replica {r.upper()}; logged as {_c1_entry(entry)}",
                run1="sent",
                log=(*s.log, entry),
                r1_at=len(s.log),
                r1_via=r,
            )
    elif s.run1 == "sent" and getattr(s, f"at_{s.r1_via}") > s.r1_at:
        if s.kind == "drop" and s.owner == "1":
            done = f"run 1: {what} ends; no replica that answers shows a name"
            dropped = _c1_dropped(s, v == "lift_waits_on_every_replica")
            if v == "lift_drops_once":
                done, dropped = f"run 1: {what} ends", True
            if dropped:
                go(f"{done}; C1 -> held, exit 3", run1="ended", c1="held")
            elif dropped is False:
                go(f"run 1: {what} ends; a replica still shows a name, drops again", run1="ddl")
        else:
            go(f"run 1: {what} ends", run1="ended")
    elif s.run1 == "sent" and s.r1_via == s.down:
        # The entry is in the log, which the other replica applies; the call itself fails.
        go(f"run 1: {what} fails with its replica; it drops again", run1="ddl")


def _c1_taker(s: C1Owner, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    who = "run 2" if s.taker == "2" else "abort"
    name = "1" if v == "reused_constraint_name" else "2"
    if s.t == "start":
        go(f"{who}: C1's owner -> {s.taker}", t="wait", owner=s.taker)
    elif s.t == "wait":
        waited = ("sent",) if v == "unbounded_c1_ddl_gap" else ("read", "sent")
        if s.run1 not in waited:
            go(f"{who}: the takeover's waits return on both cells", t="ready")
        if s.taker == "2" and v == "lift_before_takeover_waits":
            go("run 2: past --wait, lifts before the takeover's waits return", t="lift")
    elif s.t == "ready" and s.taker == "2":
        again = "apply again, C1 -> moving; " if s.c1 == "held" else ""
        go(
            f"run 2: {again}ADD loom_out_<m>_{name} logged",
            t="verify",
            c1="moving",
            log=(*s.log, "+" + name),
        )
        go("run 2: past --wait, lifts once the takeover's waits have returned", t="lift")
    elif s.t == "lift":
        for r in _c1_answering(s):
            entry = "-" + "".join(sorted(_c1_names(s.log, getattr(s, f"at_{r}"))))
            go(
                f"run 2's lift: drops every loom_out_<m>_* replica {r.upper()} shows; logged as "
                + _c1_entry(entry),
                t="lifting",
                log=(*s.log, entry),
                a_at=len(s.log),
            )
    elif s.t == "lifting" and all(getattr(s, f"at_{r}") > s.a_at for r in _c1_answering(s)):
        dropped = _c1_dropped(s, False)
        if dropped:
            done = "run 2's lift: no replica that answers shows a name; C1 -> held, exit 3"
            go(done, t="lifted", c1="held")
        elif dropped is False:
            go("run 2's lift: a replica still shows a loom_out_<m>_*; drops again", t="lift")
    elif s.t == "verify":
        if name in _c1_names(s.log, s.at_a) and name in _c1_names(s.log, s.at_b):
            go(f"run 2: loom_out_<m>_{name} on every replica; the last pass reads C1", t="copied")
    elif s.t == "copied":
        go("run 2: the flip", t="flipped")
    elif s.t == "ready":
        for r in _c1_answering(s):
            entry = "-" + "".join(sorted(_c1_names(s.log, getattr(s, f"at_{r}"))))
            go(
                f"abort 4: drops every loom_out_<m>_* replica {r.upper()} shows; logged as "
                + _c1_entry(entry),
                t="dropping",
                log=(*s.log, entry),
                a_at=len(s.log),
            )
    elif s.t == "dropping" and all(getattr(s, f"at_{r}") > s.a_at for r in _c1_answering(s)):
        # A replica that lagged behind an ADD another replica ended shows no name to drop.
        dropped = _c1_dropped(s, v == "abort_waits_on_every_replica")
        if v == "abort_held_without_name_check" or dropped:
            go("abort 4: no loom_out_<m>_* on any replica; C1 -> held", t="done", c1="held")
        elif dropped is False and v != "drop_once":
            go("abort 4: a replica still shows a loom_out_<m>_*; drops again", t="ready")


# (run 1's statement, the taker, whether run 1's given-up ADD still runs, the scenario)
C1_SCENARIOS = (
    ("drop", "2", False, "run 1 has its lift's DROP in flight; run 2 takes over"),
    ("drop", "a", False, "run 1 has its lift's DROP in flight; an abort takes over"),
    ("add", "2", False, "run 1 has step 4's ADD in flight; run 2 takes over"),
    ("add", "a", False, "run 1 has step 4's ADD in flight; an abort takes over"),
    ("drop", "", False, "run 1 lifts after its ADD reached only replica A"),
    ("drop", "", True, "run 1 lifts while the step 4 ADD it gave up on may still be logged"),
)


def _c1_owner_steps(s: C1Owner, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.kind == "":
        for kind, taker, stray, label in C1_SCENARIOS:
            log, at_b = (("+1",), 0 if taker == "" else 1) if kind == "drop" else ((), 0)
            log = () if stray else log
            go(label, kind=kind, taker=taker, log=log, at_a=len(log), at_b=at_b, stray=stray)
        return
    _c1_run1(s, v, out)
    if s.stray:
        go("run 1's abandoned ADD is logged as ADD loom_out_<m>_1", log=(*s.log, "+1"), stray=False)
        go("run 1's abandoned ADD ends unlogged", stray=False)
    if s.taker:
        _c1_taker(s, v, out)
    # A replica can stop answering during a lift or an abort's drops; a takeover's waits and
    # run 2's verification need every replica and refuse meanwhile, which fails closed.
    lifting = s.taker == "2" and s.t in ("lift", "lifting")
    dropping = s.taker == "a" and s.t not in ("start", "wait")
    if s.down == "" and (s.taker == "" or lifting or dropping):
        for r in ("a", "b"):
            go(f"replica {r.upper()} stops answering", down=r)
    for r in _c1_answering(s):
        at = getattr(s, f"at_{r}")
        if at < len(s.log):
            go(f"replica {r.upper()} applies {_c1_entry(s.log[at])}", **{f"at_{r}": at + 1})
        if not s.landed and not _c1_names(s.log, at):
            if s.t in ("copied", "flipped"):
                raise Violation(I1_LAST)
            go(f"S's untagged insert of X lands on replica {r.upper()}, acknowledged", landed=True)


def _c1_owner_check(s: C1Owner) -> None:
    if s.t == "done" and _c1_names(s.log, len(s.log)):
        raise Violation(C1_ABORT_LEFT)
    if (s.taker == "" or s.t == "lifted") and s.c1 == "held" and _c1_names(s.log, len(s.log)):
        raise Violation(C1_LIFT_LEFT)


def owners_c1_model(variant: str = "") -> Outcome:
    def steps(s: C1Owner) -> Out:
        out: Out = []
        _c1_owner_steps(s, variant, out)
        return out

    def finished(s: C1Owner) -> bool:
        return s.run1 == "ended" and (s.t in ("flipped", "done", "lifted") or s.taker == "")

    return explore(C1Owner(), steps, _c1_owner_check, finished)


# =======================================================================================
# The ClickHouse fence
#
# `loom_out_<m>` reaches C1's replicas one at a time. Once it is verified on every replica
# (t_verified), the settle waits for the inserts and async entries present then. A part or a
# patch part can land on replica B and reach A later, so step 8a syncs every replica with a
# lightweight `SYSTEM SYNC REPLICA` before it reads A and compares; step 4's sync, which
# keeps such parts out of the read outage, is not needed for the guarantees and is not
# modelled. Stale-cache process S, a request handler, a worker or a CLI that writes org
# data, sends inserts, a mutation through `ch.mutate_org`, rows to `unfenced` tables, or
# rows of X batched with another org's. Each scenario holds one kind of write. S's state
# read takes its snapshot, S applies it, then acknowledges the seq it applied, or, while an
# attempt it admitted is unanswered, the seq applied at that attempt's check. A CLI runs the
# same read as a participant; one that did not would have no row for the acknowledgement to
# wait on. `ch.mutate_org` and the guard on inserts into tables with no constraint check
# inside each attempt of `ch.py`'s retry ladder and count the attempt in flight from its
# check until ClickHouse answers it. A client deadline of `write_limit_s()` around each
# attempt, the driver's resend after a remote close included, bounds how late it can start.
# In the mutation and unfenced scenarios S can also stop: main records a process retired
# only once its retirement gate is quiescent, with no admitted call or tracked sender
# running, and its queries have settled, and the acknowledgement then counts its row as
# gone.
# =======================================================================================

BEFORE_VERIFY = ("add_a", "add_b", "verify")
BEFORE_ACK = (*BEFORE_VERIFY, "settle", "delta", "check", "seal", "ack")
SEALED = ("ack", "8a", "8a_check", "8b", "flip", "done")
IN_FLIGHT_INSERT = ("a", "b")  # passed its start on replica A or B, not yet ended
# a guarded call's attempt between its check and ClickHouse's answer
IN_FLIGHT_CALL = ("checked", "sent", "resend")
CALL_ENDED = ("", "reg_early", "reg_late", "done", "gone")  # no call of S in progress
ROW_ENDED = ("", "dropped", "queued", "late", "flushed")  # no row of S's read on its way


class Fence(NamedTuple):
    pc: str = "add_a"  # the mover's next step; C1 is already `moving`
    con_a: bool = False  # `loom_out_<m>` on replica A (the replica the mover reads)
    con_b: bool = False
    six: bool = False  # step 6 has started
    c1_a: frozenset[str] = frozenset()  # X's rows on replica A
    c1_b: frozenset[str] = frozenset()  # X's rows on replica B that A has not fetched
    mutated: bool = False  # an ALTER UPDATE's change applied at C1
    patched: bool = False  # a lightweight UPDATE's patch part on replica A
    patch_b: bool = False  # the patch part on replica B, not yet fetched by A
    c2: tuple[frozenset[str], bool, bool] = (frozenset(), False, False)
    rec6: tuple[frozenset[str], bool, bool] = (frozenset(), False, False)  # C1 at step 6
    unf1: frozenset[str] = frozenset()  # X's rows in an `unfenced` table at C1
    unf2: frozenset[str] = frozenset()
    s_cache: str = "held"  # C1 process S: the listing it applied last, stale
    s_read: str = ""  # a state read S committed and has not applied yet: the listing
    s_gated: bool = False
    s_acked: bool = False  # S's `cell_readers` row acknowledges the seal's seq
    ins: str = ""  # S's sync insert of an X row
    # S's waited async insert: "q_pre" or "q_post" while queued before or after t_verified
    asy: str = ""
    # S's `ch.mutate_org` call: "checked" (an attempt passed the check), "sent", "resend"
    # (the driver resends the attempt after a remote close), "retry" (an attempt died and
    # ch.py retries it), "unchecked" (a retry sent without a check), then "reg_early" or
    # "reg_late" (registered before or after step 6 started), "done", "gone"
    mut: str = ""
    kind: str = ""  # its statement: "alter" (ALTER UPDATE) or "patch" (a lightweight UPDATE)
    # a read S admitted, whose row for an `unfenced` table it sends when the read ends:
    # "admitted", "checked" (the guard passed it and counts it in flight), "sent", "resend",
    # "queued" or "late" (in ClickHouse's async queue before or after the acknowledgement),
    # "flushed", "dropped"
    req: str = ""
    oth: str = ""  # a worker batch of X's and O's rows: "sent", "landed", "split", "refused"
    off: str = ""  # a fire-and-forget buffer of X's and O's rows: "queued", "flushed", "dropped"
    stopped: bool = False  # main recorded S retired, so its `cell_readers` row counts as gone
    flipped: bool = False


def _fence_after_flip(s: Fence) -> None:
    if s.flipped:
        raise Violation("I1: C1 acknowledges a write of X that C2 lacks after the flip")


def _fence_c1(s: Fence) -> tuple[frozenset[str], bool, bool]:
    """X at C1 as a read of replica A finds it: a FINAL read applies patch parts."""
    return (s.c1_a, s.mutated, s.patched)


def _fence_mover(s: Fence, v: str, out: Out) -> None:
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
        # The settle cannot tell an async entry still queued from one being flushed, so it
        # waits for every entry present at t_verified; a queued one alone would meet the
        # constraint at its flush.
        if v == "no_settle" or (
            s.ins not in IN_FLIGHT_INSERT and s.asy not in ("q_pre", *IN_FLIGHT_INSERT)
        ):
            go("apply 4: the settle returns", pc="delta")
    elif pc == "delta":
        go(
            "apply 5: the delta copies replica A; step 6 starts",
            c2=_fence_c1(s),
            six=True,
            pc="check",
        )
    elif pc == "check":
        if s.c2 != _fence_c1(s):
            go("apply 6: the final check finds a difference; re-copied", c2=_fence_c1(s))
        elif s.mut != "reg_early" or v == "final_check_ignores_mutations":
            go("apply 6: the final check passes", pc="seal", rec6=_fence_c1(s))
    elif pc == "seal":
        go("apply 7: C1 moving -> sealed", pc="ack")
    elif pc == "ack":
        _fence_ack(s, v, out)
    elif pc == "8a":
        if v == "no_post_ack_check":
            go("apply 8a skipped", pc="8b")
        elif v == "post_ack_check_unsynced":
            go("apply 8a: reads replica A unsynced", pc="8a_check")
        else:
            go(
                "apply 8a: SYSTEM SYNC REPLICA LIGHTWEIGHT on every replica",
                c1_a=s.c1_a | s.c1_b,
                c1_b=frozenset(),
                patched=s.patched or s.patch_b,
                patch_b=False,
                pc="8a_check",
            )
    elif pc == "8a_check":
        if s.mut != "reg_late":
            # A patch part's partition is named after the one it patches; unmapped, a
            # patched partition's own part set looks unchanged.
            patched = s.rec6[2] if v == "patch_part_unmapped" else s.patched
            if (s.c1_a, s.mutated, patched) != s.rec6:
                go(
                    "apply 8a: mutations since step 6 done; what changed since then re-copied",
                    c2=_fence_c1(s),
                    pc="8b",
                )
            else:
                go("apply 8a: mutations since step 6 done; nothing changed since then", pc="8b")
    elif pc == "8b":
        if v == "no_unfenced_flush_wait" or "queued" not in (s.req, s.off):
            go(
                "apply 8b: entries present at the acknowledgement flushed; unfenced copied",
                unf2=s.unf1,
                pc="flip",
            )
    elif pc == "flip":
        if s.c2 != (s.c1_a | s.c1_b, s.mutated, s.patched or s.patch_b) or s.unf2 != s.unf1:
            raise Violation("I1: the flip commits while C1 holds a write of X that C2 lacks")
        go("apply 9c: the flip", flipped=True, pc="done")


def _fence_ack(s: Fence, v: str, out: Out) -> None:
    if s.s_acked:
        out.append(("apply 7: S has acknowledged the seal", s._replace(pc="8a")))
    if s.stopped:
        out.append(("apply 7: S is recorded retired; its row counts as gone", s._replace(pc="8a")))
    if v == "cli_not_participant":
        out.append(("apply 7: the CLI never wrote a cell_readers row", s._replace(pc="8a")))
    # A gated participant counts once T has passed since its last read. T covers an attempt
    # S checked before it was gated, answered or abandoned: it starts, resends included,
    # within its client deadline of `write_limit_s()` after its check and runs at most
    # `write_limit_s()`. A retry sent without a check starts after the attempt before it
    # ended, past what T covers.
    guarded = v != "unconstrained_insert_unguarded"
    mut_start = ("checked", "resend") if v != "attempt_without_client_deadline" else ()
    req_start = ("checked", "resend") if v != "guarded_insert_without_client_deadline" else ()
    in_flight = s.mut == "sent" and v != "ack_without_write_limit"
    in_flight = in_flight or s.mut in mut_start
    in_flight = in_flight or (guarded and s.req in req_start)
    sent = guarded and s.req == "sent" and v != "guarded_insert_without_write_limit"
    if s.s_gated and not (in_flight or sent):
        out.append(("apply 7: S's last read is older than T", s._replace(pc="8a")))


def _fence_stale_process(s: Fence, v: str, scenario: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    # An insert of X into a table with no constraint is sent only while S lists X `held`,
    # `draining` or `moving` and is not gated, and counts in flight from its check until
    # ClickHouse answers, as a `ch.mutate_org` call does. Otherwise a read admitted earlier
    # queues its row after 8b's read, and the copy misses it.
    guarded = v != "unconstrained_insert_unguarded"
    # S acknowledges at most the seq before the change that sealed X while a `ch.mutate_org`
    # call of X it sent is unanswered, so an acknowledgement means none is in flight.
    holds = s.mut in IN_FLIGHT_CALL and v != "ack_past_seal_while_mutating"
    holds = holds or (guarded and s.req in IN_FLIGHT_CALL)
    if scenario in ("mutation", "unfenced") and not s.stopped:
        # Main records a stopped process retired only once its retirement gate is quiescent,
        # no admitted call or tracked sender running, and its queries have settled: a call
        # or a sender in progress may still check and send an attempt.
        ended = s.mut in CALL_ENDED if scenario == "mutation" else s.req in ROW_ENDED
        if ended or v == "row_deleted_in_flight":
            label = "S stops; main records it retired"
            go(label, stopped=True, s_gated=True, s_read="")
    # A CLI that is not a participant checks X once at connect and reads no cell state.
    reads = v != "cli_not_participant"
    if reads and s.s_read:
        acked = s.s_acked or (s.s_read == "sealed" and not holds)
        then = "; then acknowledges the seal" if acked and not s.s_acked else ""
        go(f"S applies C1 {s.s_read}{then}", s_cache=s.s_read, s_read="", s_acked=acked)
    elif reads and not s.s_gated:
        cache = "sealed" if s.pc in SEALED else "moving"
        if s.s_cache != cache or (cache == "sealed" and not s.s_acked):
            # A coroutine can pass the check between the snapshot and the apply.
            early = v == "ack_before_apply" and cache == "sealed" and not holds
            then = "; acknowledges the seal" if early and not s.s_acked else ""
            label = f"S's state read takes its snapshot: C1 {cache}{then}"
            go(label, s_read=cache, s_acked=s.s_acked or early)
        go("S loses Postgres; gated at its stale bound", s_gated=True)
    writes = not s.s_gated and s.s_cache in ADMITS_WRITES
    reads = not s.s_gated and s.s_cache in SERVES_READS
    if scenario == "inserts":
        _fence_inserts(s, writes, out)
    if scenario == "mutation":
        _fence_mutation(s, v, writes, out)
    if scenario == "unfenced":
        if s.req == "" and reads:
            go("S admits a read of X", req="admitted")
        if s.req == "admitted":
            if not guarded:
                go("the read sends its fire-and-forget row", req="sent")
            elif s.s_gated or s.s_cache not in SERVES_READS:
                go("the guard drops the read's row: S lists X sealed or is gated", req="dropped")
            else:
                go("the guard passes the read's row and counts it in flight", req="checked")
        if s.req == "checked":
            go("the read sends its fire-and-forget row", req="sent")
        if s.req == "resend":
            go("the driver resends the row", req="sent")
        if s.req == "sent":
            go("the connection closes remotely; the driver will resend the row", req="resend")
            go(
                "ClickHouse answers: the row is in its async queue",
                req="queued" if s.pc in BEFORE_ACK else "late",
            )
        if s.req in ("queued", "late"):
            _fence_after_flip(s)
            go("the unfenced row flushes at C1", req="flushed", unf1=s.unf1 | {"t"})
    if scenario == "other_org":
        _fence_other_org(s, v, writes, out)


MUTATIONS = {"alter": "ALTER UPDATE", "patch": "lightweight UPDATE"}


def _fence_mutation(s: Fence, v: str, writes: bool, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    # A lightweight UPDATE writes a patch part and leaves no `system.mutations` entry.
    if s.mut == "":
        for kind, what in MUTATIONS.items():
            if writes:
                go(f"S's {what} of X passes ch.mutate_org's check", mut="checked", kind=kind)
            elif v == "mutate_org_unguarded" or (
                kind == "patch" and v == "lightweight_update_unguarded"
            ):
                go(f"S sends its {what} of X outside ch.mutate_org", mut="checked", kind=kind)
    if s.mut == "checked":
        go("the attempt is sent", mut="sent")
    if s.mut == "resend":
        go("the driver resends the attempt", mut="sent")
    if s.mut in ("sent", "unchecked"):
        _fence_after_flip(s)
        if s.kind == "patch":
            for r, kw in (("A", {"patched": True}), ("B", {"patch_b": True})):
                go(
                    f"the lightweight UPDATE writes its patch part on replica {r}; answered",
                    mut="done",
                    **kw,
                )
        else:
            go("the mutation is registered and answered", mut="reg_late" if s.six else "reg_early")
        go("the attempt is abandoned unregistered", mut="gone")
        go("the attempt dies; ch.py retries the call", mut="retry")
    if s.mut == "sent":
        go("the connection closes remotely; the driver will resend the attempt", mut="resend")
    if s.patch_b:
        go("replica A fetches B's patch part", patched=True, patch_b=False)
    if s.mut == "retry":
        if v == "check_once_per_call":
            go("the retry is sent without a check", mut="unchecked")
        elif writes:
            go("the retry's check passes", mut="checked")
        else:
            go("the retry's check refuses: S lists X sealed or is gated", mut="gone")
    if s.mut in ("reg_early", "reg_late"):
        _fence_after_flip(s)
        go("the mutation is done at C1", mut="done", mutated=True)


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
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.oth == "" and writes:
        go("a worker sends one batch of X's and O's rows", oth="sent")
    if s.oth == "sent":
        if not s.con_a:
            go("the batch lands", oth="landed", c1_a=s.c1_a | {"o"})
        elif v == "no_batch_split":
            go("the constraint refuses the whole batch", oth="refused")
        else:
            go("the constraint refuses the batch; ch.py retries it split by org", oth="split")
    if s.off == "" and writes:
        go("an X row and an O row enter a fire-and-forget buffer, both answered", off="queued")
    if s.off == "queued":
        # A `wait_for_async_insert = 0` table carries no constraint: its flush would drop
        # every row in the buffer, other orgs' included, and tell no caller.
        if v == "fire_and_forget_fenced" and s.con_a:
            go("the constraint refuses the buffer's flush; its rows are dropped", off="dropped")
        else:
            _fence_after_flip(s)
            go("the buffer flushes", off="flushed", unf1=s.unf1 | {"f"})


def _fence_check(s: Fence) -> None:
    if s.oth == "refused":
        raise Violation("other org: a write of another org is refused")
    if s.off == "dropped":
        raise Violation("other org: an acknowledged write of another org is dropped")


def _fence_model(scenario: str, variant: str) -> Outcome:
    def steps(s: Fence) -> Out:
        out: Out = []
        _fence_mover(s, variant, out)
        _fence_stale_process(s, variant, scenario, out)
        return out

    return explore(Fence(), steps, _fence_check, lambda s: s.pc == "done")


def fence_inserts_model(variant: str = "") -> Outcome:
    return _fence_model("inserts", variant)


def fence_mutation_model(variant: str = "") -> Outcome:
    return _fence_model("mutation", variant)


def fence_unfenced_model(variant: str = "") -> Outcome:
    return _fence_model("unfenced", variant)


def fence_other_org_model(variant: str = "") -> Outcome:
    return _fence_model("other_org", variant)


# =======================================================================================
# The dirty set
#
# Writer W updates key r while the mover drains, claims and copies: a request or a job
# worker in `draining`, or a delivery worker's bookkeeping update, which passes in `moving`
# until the delivery drain. The trigger marks a passed row with ON CONFLICT DO UPDATE, which
# takes the dirty row's lock, so a claim's DELETE waits for W. The claim moves the keys into
# `cell_move_claimed` in the same transaction, C2 commits a key before C1 deletes its claim,
# and a run re-copies claimed keys first. The mover can crash after any step of a pass, or
# be superseded by a takeover after C2's commit with its DELETE of the batch's claimed rows
# still to come; `cell_move_owner` refuses a move session's write to the move tables unless
# it carries the tenancy row's owner. A lift deletes M's dirty and claimed rows, and the
# next baseline re-copies the unit if its detection value differs from the one its last full
# copy recorded. The trigger marks a partition's row under its partitioned table, its parent
# in `pg_inherits`, the table the inventory copies: under the partition's own name the mark
# would name a table the inventory does not copy, which the dirty pass deletes unread
# (`marks_partition_name`). The baseline's re-copy of r's unit can be refused (a lock or DDL
# refusal at C2): a changed unit that holds a record is first marked unrecorded in a durable
# C2 transaction of its own, so every later pass copies it and the final check counts it;
# without that mark the refused re-copy keeps the old rows and the old record, and no later
# pass copies the unit (`refused_recopy_keeps_record`). A pass copies an unrecorded unit
# whole, its C1 read and its C2 commit two steps, and claims or re-copies no key while one
# is in flight, nor starts one while a batch is: a batch that claimed, read and committed r
# between them would be overwritten by the older read, its claim gone
# (`whole_copy_overlaps_batch`). The drain ends only after a pass that set `pass_done`: one
# that left no unit refused and no key claimed. A unit of another table that C1 writes
# during every read while it takes X's writes, as an org in use does, is replaced in each
# drain pass but never verified there (F1 != F3); the delta, after the fence, copies and
# verifies it. Such a failure holds nothing and counts toward no stop: a drain that waited
# for it to be verified would never end (`drain_waits_verified`), and while the drain's
# waits outlast three passes, a run that stopped at its third such failure in a row would
# stop again on every re-run (`read_change_strikes`). With such writes, or so long a wait,
# left to chance a quiet read or a short drain is always reachable, so each stall shows only
# under its assumption. A C2 transaction that replaces r, a unit's or a key's, deletes r's
# rows there, and `ON DELETE CASCADE` takes with them the rows of another table that
# reference r (a job's `job_users`). Those rows belong to r's unit: one change detection
# covers a parent range's rows and their children, and the transaction that deletes r's rows
# copies the children of the parent rows it writes from the same C1 snapshot. Kept as a unit
# of their own, unchanged at C1, the children keep their record, so no pass copies them
# again (`replace_cascades_children`).
# =======================================================================================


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
    # a superseded run's DELETE of its batch's claimed rows: "" none, "pending", "ended"
    stale: str = ""
    # apply crashed in `draining` before its xmax wait returned, and a re-run took over
    rerun: bool = False
    forgotten: bool = False  # r's unit is marked unrecorded at C2 (`FORGOTTEN`)
    refused: bool = False  # a baseline re-copy of r's unit was refused once
    whole: int = -1  # the version a whole copy of r's unit read at C1, -1: none in flight
    # another table's unit, replaced in a drain pass while C1 wrote it during its read, so
    # it stays unrecorded (F1 != F3) until the delta copies it after the fence
    hot: bool = False
    slow: bool = False  # the drain's waits outlast three passes, on every run
    dpass: int = 0  # drain passes ended since `draining`, up to 3
    fails: int = 0  # `read_change_strikes`: that unit's failed verifications in a row
    # the rows of another table that reference r `ON DELETE CASCADE`, unchanged at C1: held
    # at C2 (`kids`), and under `replace_cascades_children`, where they form a unit of their
    # own, recorded there by that unit's copy (`krec`)
    kids: bool = False
    krec: bool = False


def _dirty_kids(s: Dirty, v: str) -> bool:
    """Whether C2 holds r's children after a C2 transaction that deletes r's rows and
    copies C1's: the design copies them in it, as rows of r's unit; as a unit of their own,
    only a pass that finds that unit unrecorded copies them."""
    return v != "replace_cascades_children" or not s.krec


def _dirty_writer(s: Dirty, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.w == "" and s.writes < 2 and (s.c1 != "moving" or not s.drained):
        bookkeeping = s.c1 == "moving"
        unmarked = s.c1 == "held" or (bookkeeping and v == "bookkeeping_unmarked")
        what = "makes a bookkeeping update of r" if bookkeeping else "updates r"
        go(
            f"W {what}; its trigger reads {s.c1}",
            w="unmarked" if unmarked else "mark",
            writes=s.writes + 1,
        )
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

    free = s.whole < 0 or v == "whole_copy_overlaps_batch"
    if s.ps == "" and s.claimed and v != "rerun_skips_claimed" and free:
        go("a run re-copies the claimed key first", ps="claimed")
    elif s.ps == "" and s.mark == "c" and v == "marks_partition_name":
        go("the dirty pass deletes unread a mark that names r's partition", mark="")
    elif s.ps == "" and s.mark in ("c", "wu") and free:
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
        # With one key, the unit's value at C2's commit stands for keys of the unit that the
        # pass did not copy.
        rec = s.v1 if v == "dirty_pass_records_unit" else s.rec
        go("C2 commits the key", ps="copied", v2=s.snap, rec=rec, kids=_dirty_kids(s, v))
    if s.ps == "copied":
        go("C1 deletes the claimed rows", ps="", claimed=False, snap=-1)
        if s.stale == "":
            go(
                "a takeover supersedes the run before its claimed-row DELETE",
                ps="",
                snap=-1,
                stale="pending",
            )
    if s.stale == "pending":
        # The DELETE names (move_id, tbl, pk), so it would take a claim the new run made.
        if v == "move_tables_unfenced":
            go("the superseded run deletes the claimed rows", stale="ended", claimed=False)
        else:
            go("cell_move_owner refuses the superseded run's DELETE", stale="ended")
    if s.ps != "" or s.whole >= 0:
        go(
            "the mover crashes; a re-run starts",
            ps="",
            snap=-1,
            whole=-1,
            mark="c" if s.mark == "md" else s.mark,
        )


def _dirty_mover(s: Dirty, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.phase == "drain":
        go("apply 1: C1 held -> draining", c1="draining", phase="wait1", dpass=0, fails=0)
        if not s.slow:
            label = "the drain's waits outlast three passes on every run, as a compaction's can"
            go(label, slow=True)
    elif s.phase == "wait1":
        if not s.rerun:
            # The re-run's takeover ends only the mover's own sessions, which hold no client
            # write, so a write whose trigger read `held` may still be open.
            go("apply crashes before its xmax wait returns; a re-run takes over", rerun=True)
        # The re-run runs the database-wide wait again.
        skips = v == "no_drain_xmax_wait" or (s.rerun and v == "rerun_skips_fence_wait")
        if s.w != "unmarked" or skips:
            who = "the re-run's" if s.rerun else "the"
            go(f"apply 1: {who} xmax wait returns", phase="baseline", rerun=False)
    elif s.phase == "baseline" and (s.v1 != s.rec or s.forgotten):
        label = "apply 1: the baseline pass copies r's unit"
        kids = _dirty_kids(s, v)
        go(label, v2=s.v1, rec=s.v1, forgotten=False, phase="passes", kids=kids, krec=True)
        if s.rec >= 0 and not s.refused:
            forgotten = v != "refused_recopy_keeps_record"
            label = "apply 1: the baseline's re-copy of r's unit is refused at C2"
            go(label, forgotten=forgotten, refused=True, phase="passes")
    elif s.phase == "baseline":
        go("apply 1: the baseline pass finds r's unit as last recorded", phase="passes")
    elif s.phase == "passes":
        _dirty_pass(s, v, out)
        alone = s.ps == "" or v == "whole_copy_overlaps_batch"
        if s.forgotten and s.whole < 0 and alone:
            go("a pass's whole copy of r's unit, which is unrecorded, reads C1", whole=s.v1)
        if s.whole >= 0:
            label = "C2 commits r's unit whole"
            kids = _dirty_kids(s, v)
            go(label, v2=s.whole, rec=s.whole, forgotten=False, whole=-1, kids=kids)
        if s.c1 == "draining" and not s.hot:
            label = "a drain pass replaces another table's unit; C1 writes it during the read"
            go(label, hot=True)
        if s.c1 == "draining" and s.dpass < 3 and s.ps == "" and s.whole < 0:
            label = "a drain pass ends"
            if v == "read_change_strikes" and s.hot and s.fails == 2:
                label += "; the unit's third failure in a row stops the run (exit 5); a re-run"
                go(label, dpass=0, fails=0)
            elif v == "read_change_strikes" and s.hot:
                go(f"{label}, the unit failed again", dpass=s.dpass + 1, fails=s.fails + 1)
            else:
                go(label, dpass=s.dpass + 1)
        if s.c1 == "moving" and s.hot:
            go("the delta copies and verifies that unit, C1's writes fenced", hot=False)
        verified = not s.hot or v != "drain_waits_verified"
        waited = not s.slow or s.dpass >= 3
        settled = not s.forgotten and s.whole < 0 and not s.claimed and verified and waited
        if s.c1 == "draining" and s.ps == "" and settled:
            go("apply 2: C1 draining -> moving", c1="moving", phase="wait2", dpass=0, fails=0)
        if s.c1 == "moving" and not s.drained and s.w == "":
            go("apply 3: X's delivery rows number 0", drained=True)
        claimed = s.claimed and v != "final_check_ignores_claimed"
        recorded = not s.forgotten and not s.hot
        if s.drained and s.ps == "" and s.mark == "" and not claimed and recorded:
            go("apply 6: the final check passes", phase="done")
    elif s.phase == "wait2" and s.w == "":
        go("apply 2: the xmax wait returns", phase="passes")
    # The lift's DELETE of the dirty rows waits for a lock W holds and misses W's
    # uncommitted insert, which commits after it.
    window = s.c1 in ("draining", "moving") and s.phase != "done"
    if window and s.ps == "" and s.whole < 0 and s.mark != "wu" and not s.lifted:
        go(
            "lift: C1 -> held; M's dirty and claimed rows deleted",
            c1="held",
            phase="drain",
            mark="" if s.mark == "c" else s.mark,
            claimed=False,
            drained=False,
            lifted=True,
            rerun=False,
            dpass=0,
            fails=0,
        )


def _dirty_check(s: Dirty) -> None:
    if s.phase == "done" and (s.v2 != s.v1 or not s.kids):
        raise Violation("I1: the final check passes while C2 lacks a write C1 acknowledged")


def dirty_model(variant: str = "") -> Outcome:
    def steps(s: Dirty) -> Out:
        out: Out = []
        _dirty_writer(s, variant, out)
        _dirty_mover(s, variant, out)
        return out

    return explore(Dirty(), steps, _dirty_check, lambda s: s.phase == "done")


# =======================================================================================
# Erasure across the move
#
# An erasure of d1 at C1 while precopy passes run, and one of d2 at C2 after the flip, which
# may come before a reverse move M' opens, while C1 keeps its copy. A unit's objects follow
# its rows in five object steps: (1) record the keys the new rows reference, (2) copy the
# objects, (3) replace the rows, (4) delete recorded keys the rows no longer reference, (5)
# record the unit. Every erasure completes at its census, as main's saga does. Its Postgres
# completion reads the cell's row, with no lock, and records `pass_started` in `move_pass`
# when the row records `source_residue`, or a move with that cell as source. Its receipts,
# the requester's own answer, its status and its `erasure.completed` audit row, read in
# progress while `source_residue` is true, or while the row records that move and
# `pass_done` has not passed `move_pass`. The delta is a pass. The release that follows each
# commit ending a hold, once the fence admits it, selects the holds that ended, writes their
# audit rows, then clears their `move_pass`; a crash between the two leaves the hold for the
# next release. `done` and abort step 5 wait until each cell's release has run since the
# last commit there that ended holds. A completion that read the row before such a commit,
# and commits after that commit's release, records a hold already ended: at C1 after abort
# step 4 and at C2 after removal's end, a `held` row that records neither a source nor a
# residue, the recovery worker's release, in one statement, is the only one that clears it.
# A completion that records no hold while none of its tries answers leaves its audit row to
# `backfill`, which on a later recovery pass writes the audit row of every recently
# completed row with no hold and none in `audit_log`, whatever the state of the cell's row,
# since it writes no Postgres row; removal writes the ones C1 still owes before it deletes
# X's ledger rows there, and a reverse move's step (2) before M''s pass replaces them with
# copies the rule leaves out. The erasure of d1 can run before M opens. C2's row takes
# `move_id = M'` in the transaction that clears `source_residue`. Removal records its start
# on the directory row, then deletes X's rows at C1, then its objects; M' opens only before
# that start. `abort` commits `aborted`, then empties C2 before it clears C1's `move_id`.
# Its takeover ends the running pass: the owners models show that no statement or bucket
# request of a superseded pass lands after the takeover's waits. The model has no abort or
# `recover` of M', and one step opens M' with step (2)'s receipts and C1 transaction. An
# abort of M' passes only once C1's row reads `incoming`, after those receipts, so only
# `recover` going back, which can find C1 still `moved`, depends on them there; a unit test
# holds that case. A unit's replacement can be refused at C2 (a lock or DDL refusal): the
# unit, marked unrecorded before it, stays so, and the pass ends without setting
# `pass_done`, which only a pass that replaced every unit it found changed or unrecorded
# sets; a pass that set it anyway would end the hold while C2 kept the erased rows
# (`refused_recopy_sets_done`). A unit replaced whose verification fails, C1 having changed
# during the read, stays unrecorded, and the pass still sets `pass_done`: C2 holds only the
# rows the pass read. The model checks what each state can reach, not how long a hold lasts,
# and C1 changes here only by the erasure, so a rule that let such a unit block `pass_done`
# would only delay the release; the `dirty` model shows the drain's stall. A replacement can
# also leave C2 holding rows the read did not write. F2's read also counts C2's rows, which
# the mover compares with the rows its insert wrote: a different count is a C2 difference
# whatever F1 and F3 say, and the pass sets no `pass_done`. One that set it anyway would end
# the hold while C2 kept an erased row (`c2_mismatch_sets_done`), and so would one that
# judged F1 != F3 first when C1 also changed during the read, classing the unit as C1's
# change (`read_change_judged_first`).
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
# `lost` and `dropped` among them: `erasure.status` answers a completed row with no hold
# `completed`.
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
    # C1's erasure of d1: "", objects, census, read_held and read_free (its completion read
    # C1's row, recording a hold or none, and has not committed), wait0
    # (completed, held, no pass begun since), wait1 (a pass begun since), ready (its hold
    # ended), written (its audit row written, `move_pass` still set), cleared (only
    # `release_clears_first`: `move_pass` cleared, its audit row not yet written), lost
    # (completed with no hold while no try answered: `backfill` owes its audit row), dropped
    # (only `removal_skips_owed_receipts` and `reverse_skips_owed_receipts`: removal deleted
    # its ledger row, or a pass of M' replaced it, with that audit row owed), done
    e1: str = ""
    told1: bool = False  # the requester's answer reads completed
    rel1: bool = False  # a commit ended holds at C1 and its release has not run
    pend1: bool = False  # `release_clears_first`: ids the release cleared, held in memory
    e2: str = ""  # C2's erasure of d2, after the flip: as e1
    told2: bool = False
    rel2: bool = False  # a commit ended holds at C2 and its release has not run
    pend2: bool = False
    abort: str = ""  # the abort's next step: "3", "4", "5", then done


def _erase_counts(s: Erase, v: str) -> bool:
    """Whether the running pass moves C1's pass counters (`delta_skips_counters`: not in
    `moving`)."""
    return not (v == "delta_skips_counters" and s.c1 == "moving")


def _erase_pass(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    order = PASS_ORDER.get(v, PASS_ORDER[""])
    counts = _erase_counts(s, v)
    if s.ps == -1 and s.dir == "open" and s.c1 in SERVES_READS:
        e1 = "wait1" if s.e1 == "wait0" and counts else s.e1
        label = "a pass increments pass_started and reads the unit at C1"
        go(label, ps=0, rd=s.rows1, e1=e1, dm=s.c1 == "moving")
        return
    if s.ps == -1:
        return
    go("the mover crashes mid-pass", ps=-1)
    step, nxt = order[s.ps], s.ps + 1 if s.ps + 1 < len(order) else -1
    # pass_done set: the holds it ends are released after the commit
    done = {
        "e1": "ready" if s.e1 == "wait1" and counts else s.e1,
        "rel1": True,
        "delta": s.delta or s.dm,
    }
    if s.ps == 0 and s.rd == s.rec:
        go("the unit is unchanged; pass_done set", ps=-1, **done)
    elif step == "keys":
        go("object step (1) the keys the new rows reference recorded", ps=nxt, keys=s.keys | s.rd)
    elif step == "copy":
        go("object step (2) objects copied", ps=nxt, objs2=s.objs2 | (s.rd & s.objs1))
    elif step == "rows":
        go("object step (3) the unit's rows replaced", ps=nxt, rows2=s.rd)
        label = "object step (3) the unit's rows replaced; C2 keeps rows the read did not write"
        go(label, ps=nxt, rows2=s.rows2 | s.rd)
        if v == "refused_recopy_sets_done":
            label = "object step (3) refused at C2; the pass goes on to set pass_done"
            go(label, ps=order.index("complete"), rec=None)
        else:
            label = "object step (3) refused at C2; the unit stays unrecorded, no pass_done"
            go(label, ps=-1, rec=None)
    elif step == "prune":
        go(
            "object step (4) recorded keys the rows do not reference deleted",
            ps=nxt,
            objs2=s.objs2 - (s.keys - s.rd),
            keys=s.keys & s.rd,
        )
    elif step == "record" and s.rows2 != s.rd:
        # C2 kept rows: F2's count is not the rows written, whether or not C1 also changed
        # during the read.
        label = "object step (5) verification fails, F2's count is not the rows written"
        if v == "c2_mismatch_sets_done":
            go(f"{label}; the pass goes on to set pass_done", ps=nxt, rec=None)
        else:
            go(f"{label}: unrecorded, no pass_done", ps=-1, rec=None)
        label = "object step (5) verification fails, C1 also changed during the read (F1 != F3)"
        if v == "read_change_judged_first":
            go(f"{label}: judged first, unrecorded, holds nothing", ps=nxt, rec=None)
        else:
            go(f"{label}; F2's count is not the rows written: no pass_done", ps=-1, rec=None)
    elif step == "record":
        go("object step (5) the unit recorded", ps=nxt, rec=s.rd)
        label = "object step (5) verification fails, C1 changed during the read: unrecorded"
        go(label, ps=nxt, rec=None)
    elif step == "complete":
        go("pass_done set", ps=nxt, **done)


def _erase_release(s: Erase, n: str, v: str, out: Out, who: str = "the release") -> None:
    """The release at C<n>: it selects the holds that ended, writes each one's audit row
    unless `audit_log` holds it, then clears their `move_pass`. `release_clears_first` clears
    first and keeps the ids in memory, which a crash loses."""
    e, pend = (s.e1, s.pend1) if n == "1" else (s.e2, s.pend2)
    ends = {f"rel{n}": False} if who == "the release" else {}

    def go(label: str, e_new: str, pend_new: bool, **kw: Any) -> None:
        new = s._replace(**{f"e{n}": e_new, f"pend{n}": pend_new}, **kw)
        out.append((f"{who} at C{n} {label}", new))

    if e == "ready" and v == "release_clears_first":
        go("clears the move_pass of the hold that ended", "cleared", True)
    elif e == "ready":
        go("writes the audit row of the hold that ended", "written", False)
    elif e == "written":
        go("clears its move_pass", "done", False, **ends)
    elif e == "cleared" and pend:
        go("writes the audit row of the hold it cleared", "done", False, **ends)
    elif ends:
        go("finds no hold that ended", e, pend, **ends)
    if pend:
        out.append((f"{who} crashes after its clear", s._replace(**{f"pend{n}": False})))


def _erase_worker(s: Erase, v: str, out: Out) -> None:
    """The recovery worker's release at a `held` row that records neither a source nor a
    residue, whose condition is a filter of the release's one statement."""
    who = "the recovery worker's release"
    ended = ("ready", "written")
    if v == "no_worker_release":
        return
    if s.c1 == "held" and not s.c1_move and (s.e1 in ended or s.pend1):
        _erase_release(s, "1", v, out, who)
    if s.dir in ("flipped", "done") and not s.residue and (s.e2 in ended or s.pend2):
        _erase_release(s, "2", v, out, who)


def _erase_released(s: Erase) -> bool:
    """Whether each cell's release has run since the last commit there that ended holds: a
    hold committed after it, at a `held` row with no source and no residue, is the recovery
    worker's."""
    return not s.rel1 and not s.rel2


def _erase_mover(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    # In `moving` the fence refuses the release's write, and the release of the holds the
    # delta ended waits for the flip's 9c; once M is done or abort step 5 has freed its cells,
    # no command of M runs it.
    active = s.dir in ("open", "flipped", "reversed") or s.abort not in ("", "done")
    if s.rel1 and s.c1 not in ("moving", "sealed") and active:
        _erase_release(s, "1", v, out)
    if s.dir == "":
        go("precopy opens M: C1's row records M with C1 the source", dir="open", c1_move=True)
    if s.dir == "open":
        if s.c1 == "held":
            go("apply 1: C1 held -> draining", c1="draining")
        if s.c1 == "draining" and s.e1 not in RUNNING:
            go("apply 2: every erasure completed; C1 -> moving", c1="moving")
        if s.c1 == "moving" and s.ps == -1 and s.delta and s.rows2 == s.rows1 == s.rec:
            go("apply 5-7: the delta ran; the final check passes; C1 -> sealed", c1="sealed")
        if s.c1 == "sealed":
            go("apply 9-10: the flip; C1 -> moved", dir="flipped", c1="moved", residue=True)
    if s.dir != "flipped":
        return
    if not s.removing:
        go(
            "removal records its start on the directory row (at any time after the flip)",
            removing=True,
        )
    elif s.rows1:
        go("removal deletes X's rows at C1", rows1=frozenset())
    elif s.objs1:
        go("removal deletes X's objects at C1", objs1=frozenset())
    elif s.residue:
        # Last, removal deletes X's Postgres ledger rows at C1, writing first the audit rows
        # C1 still owes, which `backfill` would write only while the rows remain.
        e2 = "ready" if s.e2 in ("wait0", "wait1") else s.e2
        end = "C2's source_residue = false, its move_id kept"
        if s.e1 == "lost" and v == "removal_skips_owed_receipts":
            label = f"removal deletes X's ledger rows at C1 with an audit row owed; {end}"
            go(label, residue=False, e2=e2, rel2=True, e1="dropped")
        elif s.e1 == "lost":
            label = f"removal writes the audit row C1 owes, deletes its ledger rows; {end}"
            go(label, residue=False, e2=e2, rel2=True, e1="done")
        else:
            go(f"removal deletes X's ledger rows at C1; {end}", residue=False, e2=e2, rel2=True)
    elif _erase_released(s):
        go("moves -> done, the release having cleared every hold", dir="done")
    elif v == "done_before_release":
        go("moves -> done while a hold awaits the release", dir="done")


def _erase_reverse(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    # Step (1) refuses once the directory records removal's start, so removal has deleted
    # nothing at C1, and step (2)'s C1 transaction records every key C1's rows reference: the
    # pass's object step (4) prunes C1's own objects as it prunes copied ones.
    opens = not s.removing or v == "reverse_after_removal_start"
    # Before its C1 transaction step (2) writes the audit rows C1 still owes, since M''s pass
    # replaces C1's ledger rows with copies `backfill` leaves out.
    e1 = "done" if s.e1 == "lost" and v != "reverse_skips_owed_receipts" else s.e1
    if s.dir == "flipped" and s.rows1 | s.objs1 and opens:
        opened = "reverse 1-2: M -> reversed, M' open"
        if e1 != s.e1:
            opened += "; the audit row C1 owes written"
        if v == "reverse_skips_c1_keys":
            go(opened, dir="reversed", e1=e1)
        else:
            label = f"{opened}; C1 records the keys its rows reference"
            go(label, dir="reversed", keys1=s.rows1, e1=e1)
    if s.dir == "reversed" and not s.c2_move:
        if v != "residue_cleared_before_move_id":
            go(
                "reverse 2: C2's row takes M' and clears source_residue",
                c2_move=True,
                residue=False,
            )
        elif s.residue:
            e2 = "ready" if s.e2 in ("wait0", "wait1") else s.e2  # no move recorded: released
            go("reverse 2: C2's source_residue cleared", residue=False, e2=e2, rel2=True)
        else:
            go("reverse 2: C2's row takes M'", c2_move=True)
    if s.c2_move and not s.back:
        e2 = "wait1" if s.e2 == "wait0" else s.e2
        go("a pass of M' increments pass_started at C2 and reads C2", back=True, rd=s.rows2, e2=e2)
    if s.back:
        go(
            "the pass replaces C1's copy, pruning recorded keys its rows do not reference",
            back=False,
            rows1=s.rd,
            objs1=(s.objs1 | (s.rd & s.objs2)) - (s.keys1 - s.rd),
            keys1=s.keys1 & s.rd,
            e1="dropped" if s.e1 == "lost" else s.e1,
            e2="ready" if s.e2 == "wait1" else s.e2,
            rel2=True,
        )


def _erase_abort(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    first, second = ("4", "3") if v == "abort_clears_move_first" else ("3", "4")
    if s.abort == "" and s.dir == "open":
        go(
            "abort 1-2: takes over; its waits outlast the running pass; moves -> aborted",
            abort=first,
            ps=-1,
            dir="aborted",
        )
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
            label = "abort 4: C1 -> held, move_id cleared"
            go(label, abort=nxt, c1="held", c1_move=False, e1=e1, rel1=True)
    if s.abort == "5" and _erase_released(s):
        go("abort 5: move_cells freed, the release having cleared every hold", abort="done")
    elif s.abort == "5" and v == "done_before_release":
        go("abort 5: move_cells freed while a hold awaits the release", abort="done")


def _erase_complete1(s: Erase, held: bool, v: str) -> tuple[str, Erase]:
    """C1's erasure completes at its census: both ledgers, as main writes them, and on a
    cell `move_pass` from the C1 row its completion statement read, without a lock."""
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
        return f"{census} with the pass_started it read; that hold has ended", s._replace(
            e1="ready"
        )
    if v == "receipt_same_pass":
        return f"{census} and records pass_started (held until pass_done reaches it)", s._replace(
            e1="wait1"
        )
    return f"{census} and records pass_started (held until pass_done passes it)", s._replace(
        e1="wait0"
    )


def _erase_requests(s: Erase, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.e1 == "" and s.c1 in ADMITS_WRITES and s.dir in ("", "open", "aborted"):
        go("an erasure of d1 at C1 deletes its row", e1="objects", rows1=s.rows1 - {"d1"})
    if s.e1 == "objects":
        go("the erasure deletes d1's object at C1", e1="census", objs1=s.objs1 - {"d1"})
    held = s.c1_move and v != "no_receipt_hold"
    if s.e1 == "census":
        label = "the census reads zero; the completion statement reads C1's row"
        go(label, e1="read_held" if held else "read_free")
    if s.e1 == "read_free":
        go("the erasure's completion commits, records no hold; no try answers", e1="lost")
    # `backfill`'s audit rule writes no Postgres row, so no state of C1's row stops it.
    if s.e1 == "lost" and v != "backfill_fills_open_rows_only":
        label = "a recovery pass's backfill writes the audit row of a row completed with no hold"
        go(label, e1="done")
    if s.e1 in ("read_held", "read_free"):
        out.append(_erase_complete1(s, s.e1 == "read_held", v))
    if s.e2 == "" and s.dir in ("flipped", "done", "reversed"):
        go(
            "an erasure of d2 at C2 deletes its row and object",
            e2="census",
            rows2=s.rows2 - {"d2"},
            objs2=s.objs2 - {"d2"},
        )
    # C2's row records a hold: M' with C2 its source, or the residue, or, in
    # `source_role_ignores_cleared_by`, M itself, which cleared X at C2, read as its source.
    named = v == "source_role_ignores_cleared_by" and s.dir == "done"
    held2 = s.c2_move or (s.residue and v != "no_residue_hold") or named
    if s.e2 == "census":
        label = "the census of d2 reads zero; the completion statement reads C2's row"
        go(label, e2="read_held" if held2 else "read_free")
    commit = "the completion of d2 commits"
    told = v == "answer_ignores_hold"  # a held erasure's answer reads in progress
    if s.e2 == "read_held" and held2:
        label = f"{commit} and records pass_started (held until C2's row ends it)"
        go(label, e2="wait0", told2=told)
    elif s.e2 == "read_held":
        label = f"{commit} with the hold it read, which removal's end has ended"
        go(label, e2="ready", told2=told)
    if s.e2 == "read_free":
        label = f"{commit}, records no hold, answers completed and writes its audit row"
        go(label, e2="done", told2=True)
    if s.e2 in ("wait0", "wait1") and v == "floor_ends_at_flip":
        go("a C2 process of a build below K answers e2 from the ledger alone", e2="ready")
    if s.rel2 and s.dir in ("flipped", "reversed"):  # a command of M or M' runs it at C2
        _erase_release(s, "2", v, out)


def _erase_check(s: Erase) -> None:
    if (s.e1 in RELEASED or s.told1) and "d1" in s.rows2 | s.objs2:
        raise Violation(I2_C2)
    if (s.e2 in RELEASED or s.told2) and "d2" in s.rows1 | s.objs1:
        raise Violation(I2_C1)
    if s.dir == "done" or s.abort == "done":
        erased = {"d1"} if s.e1 not in ("", "objects") else set()
        erased |= {"d2"} if s.e2 else set()
        if erased & (s.rows1 | s.objs1 | s.rows2 | s.objs2):
            raise Violation("I2: a cell stores erased content once the move has ended")
    if s.abort == "done" and s.rows2 | s.objs2:
        raise Violation(I7_ABORTED)


def erasure_model(variant: str = "") -> Outcome:
    def steps(s: Erase) -> Out:
        out: Out = []
        _erase_pass(s, variant, out)
        _erase_mover(s, variant, out)
        _erase_reverse(s, variant, out)
        _erase_abort(s, variant, out)
        _erase_requests(s, variant, out)
        _erase_worker(s, variant, out)
        return out

    def finished(s: Erase) -> bool:
        moved_on = s.dir in ("done", "aborted") or (s.c2_move and not s.back)
        quiet = s.abort in ("", "done") and s.e1 in ("", "done") and s.e2 in ("", "done")
        return moved_on and quiet

    return explore(
        Erase(),
        steps,
        _erase_check,
        finished,
        lambda s: s.abort == "" and s.dir != "reversed",
    )


# =======================================================================================
# The delivery drain and the rows it leaves
#
# At the Postgres fence C1 owes a delivery of X. `pg_memory._complete_in` deletes the row of
# a delivery cleared under `FIRST_TOKEN`, a first claim, which no earlier sender can still
# be sending, and leaves settled one cleared under a token past `FIRST_TOKEN`. Only
# `sweep_settled` deletes a settled row, after the insert bound, and from `moving` on the
# sweeps leave X out. Step 3 waits until X owes no delivery, and the flip follows. C2 then
# erases X's content; the erasure completes at its census, and its receipt reads in progress
# while C2's `source_residue` is true. Removal deletes X's rows from every table the inventory
# marks deleted at C1, the `drained` ones included, and ends once the erasure census at C1
# reads zero. Or, before removal starts, a reverse move M' opens: step (2)'s C1 transaction
# deletes X's rows of every table the census counts and M' does not copy, the `drained` ones
# among them, and M''s first pass replaces C1's copy, which ends the erasure's hold. C1's
# `code_index_state` also holds, under org `''`, keys that name a memory of X by its
# identity: X's own (`seq/<X>/`, `rescan/<X>/`, `seen/<X>/`) and the shared ones (the link
# worker's cursors, the anchor worker's keys). The census counts that table by org and does
# not see them, and C2's erasure of X does not scrub them at C1. Removal runs main's erasure
# scrubs for every namespace of X, which delete X's own keys and rewrite the shared ones
# without X, as the reverse move's step (2) does. One that skipped them
# (`removal_skips_orgless_keys`, `reverse_keeps_orgless_keys`), or that deleted X's keys by
# their prefixes, which leaves the shared ones naming X (`removal_deletes_by_prefix`,
# `reverse_deletes_by_prefix`), leaves C1 holding the erased memory's identity.
# =======================================================================================


class Drain(NamedTuple):
    c1: str = "moving"  # moving, flipped (steps 4-10), removing, done, or reversed (M' open)
    owed: bool = True  # X's delivery is owed
    settled: bool = False  # C1 holds X's settled delivery row
    erasure: str = ""  # C2's erasure of X after the flip: "", held (its receipt), done
    own: bool = True  # C1's `code_index_state` holds X's own keys under org ''
    shared: bool = True  # a shared key under org '' there names a memory of X


def _drain_scrubs(s: Drain, v: str, who: str) -> tuple[bool, bool, str]:
    """X's keys under org '' at C1 after `who`'s step, and what the step did with them."""
    if v == f"{who}_deletes_by_prefix":
        return False, s.shared, "deletes X's own link keys by their prefixes"
    if v in ("removal_skips_orgless_keys", "reverse_keeps_orgless_keys") and v.startswith(who):
        return s.own, s.shared, "keeps X's link keys"
    return False, False, "runs main's link scrubs for each namespace of X"


def drain_model(variant: str = "") -> Outcome:
    def steps(s: Drain) -> Out:
        out: Out = []

        def go(label: str, **kw: Any) -> None:
            out.append((label, s._replace(**kw)))

        if s.owed:
            go("the first claim clears X's delivery and deletes its row", owed=False)
            label = "a later claim clears X's delivery; the row stays settled"
            go(label, owed=False, settled=True)
        counted = s.owed or (s.settled and variant == "drain_counts_settled")
        if s.c1 == "moving" and not counted:
            go("step 3: X owes no delivery; steps 4-10 flip", c1="flipped")
        if s.c1 == "flipped":
            if not s.erasure:
                go("C2 erases X's content; it completes, its receipt held", erasure="held")
            go("removal records its start", c1="removing")
            label = "reverse 1-2: M' opens; C1's transaction deletes X's rows M' does not copy"
            if variant == "reverse_keeps_drained":
                label = "reverse 1-2: M' opens; C1 keeps the rows of the drained tables"
            own, shared, what = _drain_scrubs(s, variant, "reverse")
            settled = s.settled and variant == "reverse_keeps_drained"
            go(f"{label}; step (2) {what}", c1="reversed", settled=settled, own=own, shared=shared)
        if s.c1 == "removing" and s.settled and variant != "removal_keeps_drained":
            go("removal deletes X's rows of the drained tables too", settled=False)
        if s.c1 == "removing" and not s.settled:
            own, shared, what = _drain_scrubs(s, variant, "removal")
            label = f"removal {what}; the census at C1, which counts by org, reads zero; done"
            go(label, c1="done", own=own, shared=shared)
        if s.c1 == "done" and s.erasure == "held":
            go("C2's erasure receipt reads completed", erasure="done")
        if s.c1 == "reversed" and s.erasure == "held":
            go(
                "a pass of M' replaces C1's copy; C2's erasure receipt reads completed",
                erasure="done",
            )
        return out

    def check(s: Drain) -> None:
        if s.erasure == "done" and (s.settled or s.own or s.shared):
            raise Violation(I2_C1)

    def finished(s: Drain) -> bool:
        return s.c1 in ("done", "reversed") and s.erasure != "held"

    return explore(Drain(), steps, check, finished)


# =======================================================================================
# Revocations
#
# Revocations stay writable in `moving`. Every move opens under the Postgres authority,
# where every `revocation` table is a Postgres table: the trigger passes a narrowing write
# (a token's revoke, an org SCIM token's revoke, a bot's disable, an SSO unlink) while C1's
# row reads `moving` in the transaction's snapshot, which a repeatable-read transaction
# takes at its start, and refuses it from `sealed`; the seal then waits until no transaction
# older than it is open, and the last pass copies the tables before 9c.
#
# One key k of `revoked_tokens` holds for every org of the cell that writes it (a subject's,
# main's rule 437), so C2 can hold its own row of k for its own orgs when a pass copies
# C1's. Each row is a cutoff or outright, and each cell stamps its version with its own
# clock. A copy keeps the more restrictive row, as main keeps an operator's and SCIM's
# revocations of one subject under two keys so that either holds; taking the higher version,
# the row written last, can replace one cell's outright revocation with the other cell's
# cutoff (`revoked_merge_by_version`). Only unexpired rows take part: an outright row that
# lapsed is still stored for ten days, and counted, it would make the merged row outright
# where neither live row is (`merge_counts_lapsed`).
#
# Times are ticks of real time: each write of k takes the tick after every earlier one as
# its `revoked_at`, and a cutoff's `issued_before` lies past it, one tick for a cutoff from
# now on (`revocation.from_now_on`) and LATER ticks for one an operator sets at a later
# time, which `--issued-before` admits. Main refuses a narrowing below a row's floor, its
# `issued_before`, or for an outright row one tick past its `revoked_at`
# (`access._revocation_floor`). The merged outright row takes as `revoked_at` the latest of
# both rows' `revoked_at` and the losing cutoff, so a narrowing to its floor keeps every
# token that cutoff refused. The winner's own `revoked_at` sets the floor below a cutoff
# written after it (`merged_keeps_winner_revoked_at`), and the later `revoked_at` of the two
# below one set at a later time (`merged_ignores_losing_cutoff`).
#
# k can instead be one of X's `org_scim` keys, the deactivations of X's own SCIM token,
# which the pass selects by the prefix `X/` only where X's name is a DNS label
# (`org_names.label_refusal`), as only such an org holds a SCIM token, so the prefix then
# takes X's keys alone, and which only the cell that serves X writes: C2's row of it is left
# from an earlier stay of X there, or by the last pass of an earlier move into C2 that was
# aborted or of a superseded run, and C2 writes none before 9c. Here C2 holds X's outright
# row of k from that stay, and C1 lifted its own to a cutoff before the move, as a
# reactivation by X's SCIM token does. The pass deletes C2's rows of X's `org_scim` keys and
# writes C1's as they stand; merged as a subject's key, C2's old outright row outranks the
# lift, and the person C1 let back in is refused at C2
# (`org_rows_merged_from_earlier_stay`).
#
# Or k is an `org_admin` key under `X/` that another org at C2 wrote: an org name from
# before the DNS-label rule may hold `/`, so org `X/eu`'s removal of its admin s is the key
# `X/eu/s`. C2 holds that org's cutoff of k and C1 none. An `org_admin` row is only ever a
# cutoff, which its one writer only advances, so the pass merges these keys as a subject's
# cutoff; deleted by X's prefix as the `org_scim` keys are, C2's cutoff is gone and C2
# accepts the token it ended (`org_admin_replaced_by_prefix`).
#
# Or X's own name is from before that rule and holds `/`, as `acme/eu` does: X holds no SCIM
# token, and an `org_scim` key under `X/` is a DNS-label org's, `acme`'s deactivation of a
# subject that begins `eu/`, which only acme's cell writes. C2 holds that deactivation
# outright and C1 none, and C1, which does not serve acme, admits no write of it. The pass
# leaves every `org_scim` key alone for such an X; replaced by the prefix, C2's row is gone
# and C2 accepts the token it refused (`org_scim_replaced_for_legacy_name`). The prefix by
# which a pass selects X's org keys is a read the model leaves out, and so is the version it
# writes a replaced key with, above the deleted row's, which a C2 process compares with the
# version it holds of the key.
#
# Variants: seal_skips_wait (the last pass follows the seal with no wait),
# trigger_admits_sealed (the trigger passes a narrowing write at `sealed` too),
# revocation_not_in_last_pass (the last pass leaves the revocation tables out),
# revoked_merge_by_version (a copy keeps the row of k written last), merge_counts_lapsed (a
# copy merges with C2's lapsed row), merged_keeps_winner_revoked_at (the merged row keeps
# the stronger row's `revoked_at`), merged_ignores_losing_cutoff (the merged row takes the
# later `revoked_at` of the two), org_rows_merged_from_earlier_stay (the pass merges X's
# `org_scim` key with C2's row from X's earlier stay), org_admin_replaced_by_prefix (the
# pass deletes C2's `org_admin` rows under X's prefix as it deletes the `org_scim` ones),
# org_scim_replaced_for_legacy_name (the pass replaces the `org_scim` keys under X's prefix
# whatever X's name).
# =======================================================================================


class Revoke(NamedTuple):
    pc: str = "moving"  # the mover's next step; C1 is `moving`
    p_cache: str = "moving"  # C1 process P's last state read
    p_gated: bool = False
    p_acked: bool = False
    rev: str = ""  # a revocation P admitted: "", "sent", "passed", "landed", "refused"
    old: bool = False  # the revocation's snapshot was taken before the seal
    c1_rev: bool = False  # C1 acknowledged the revocation
    c2_rev: bool = False
    flipped: bool = False
    # k's row, "" none, "cut" a cutoff or "out" outright, of the revocation P admits at C1
    # and at C2, each with its `revoked_at` and a cutoff's `issued_before`, in ticks (0 for
    # none); the row written last has the higher version
    c1_kind: str = ""
    c1_at: int = 0
    c1_ib: int = 0
    c2_key: str = ""
    c2_at: int = 0
    c2_ib: int = 0
    lapsed: bool = False  # C2's outright row of k lapsed and is still stored
    weak: bool = False  # a copy left C2's row of k weaker than a cell's
    strong: bool = False  # a copy left C2's row of k stronger than every unexpired one
    lost_ib: int = 0  # the `issued_before` of a cutoff a copy merged under an outright row
    narrowed: bool = False  # a C2 operator narrowed k to its floor after the flip
    # k is an org key: "scim", X's, C2's row of it left from X's earlier stay there;
    # "admin", an `org_admin` key under X's prefix whose cutoff another org at C2 wrote; or
    # "legacy", an `org_scim` key under the prefix of an X whose name holds `/`, which a
    # DNS-label org at C2 wrote
    org: str = ""
    lift_lost: bool = False  # a copy left C2's row of X's org key stronger than C1's


_STRENGTH = {"": 0, "cut": 1, "out": 2}
LATER = 3  # how far past its write an operator's cutoff at a later time lies, in ticks


def _revoke_merge(s: Revoke, v: str) -> dict[str, Any]:
    """C2's row of k once a pass copies C1's: of the unexpired rows the more restrictive
    one, or by version the row written last, whichever cell's clock stamped it, with its
    `revoked_at` and `issued_before`; whether it is weaker than either row or stronger than
    both; and the cutoff it holds under an outright row."""
    if not (s.c1_rev and s.c1_kind):  # nothing of k to copy
        return {}
    c1 = (s.c1_kind, s.c1_at, s.c1_ib)
    live = "" if s.lapsed else s.c2_key
    counted = s.c2_key if v == "merge_counts_lapsed" else live
    rows = [c1] + ([(counted, s.c2_at, s.c2_ib)] if counted else [])
    lost_ib = 0
    if v == "revoked_merge_by_version":
        kind, at, ib = max(rows, key=lambda r: r[1])
    elif len(rows) == 1:  # C1's row whole
        kind, at, ib = c1
    else:
        win, lose = sorted(rows, key=lambda r: (_STRENGTH[r[0]], r[2]), reverse=True)
        kind, ib = win[0], win[2]  # outright, or the later `issued_before` of two cutoffs
        if v == "merged_keeps_winner_revoked_at":
            at = win[1]
        elif v == "merged_ignores_losing_cutoff":
            at = max(win[1], lose[1])
        else:
            at = max(win[1], lose[1], lose[2])
        if kind == "out":
            lost_ib = lose[2]
    top = max(_STRENGTH[c1[0]], _STRENGTH[live])
    return {
        "c2_key": kind,
        "c2_at": at,
        "c2_ib": ib,
        "lapsed": False,
        "weak": s.weak or _STRENGTH[kind] < top,
        "strong": s.strong or _STRENGTH[kind] > top,
        "lost_ib": lost_ib,
    }


def _org_copy(s: Revoke, v: str) -> dict[str, Any]:
    """C2's row of org key k once a pass copies C1's. X's `org_scim` key: C1's row as it
    stands, C2's row from X's earlier stay deleted first, or, merged as a subject's key, the
    more restrictive of the two, which loses C1's lift where it is stronger than C1's row.
    An `org_admin` key: the later cutoff of the two, or, deleted by X's prefix, C1's row
    alone. Another org's `org_scim` key under a legacy X's prefix: C2's row as it stands,
    or, replaced by the prefix, C1's row alone. Where either of the last two takes C1's row
    alone, it is weaker than C2's, the other org's decision, unless C1's is as strong."""
    c1 = (s.c1_kind, s.c1_at, s.c1_ib)
    c2 = (s.c2_key, s.c2_at, s.c2_ib)
    merged = max(c1, c2, key=lambda r: (_STRENGTH[r[0]], r[2]))
    if s.org == "scim":
        kind, at, ib = merged if v == "org_rows_merged_from_earlier_stay" else c1
        lost = s.lift_lost or _STRENGTH[kind] > _STRENGTH[s.c1_kind]
        return {"c2_key": kind, "c2_at": at, "c2_ib": ib, "lift_lost": lost}
    if s.org == "admin":
        kind, at, ib = c1 if v == "org_admin_replaced_by_prefix" else merged
    else:
        kind, at, ib = c1 if v == "org_scim_replaced_for_legacy_name" else c2
    weak = (_STRENGTH[kind], ib) < (_STRENGTH[s.c2_key], s.c2_ib)
    return {"c2_key": kind, "c2_at": at, "c2_ib": ib, "weak": s.weak or weak}


def _revoke_steps(s: Revoke, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    pc = s.pc
    in_flight = s.old and s.rev in ("sent", "passed")
    if pc == "moving":
        go("apply 7: C1 moving -> sealed", pc="wait")
    elif pc == "wait" and (not in_flight or v == "seal_skips_wait"):
        go("apply 7: no C1 transaction older than the seal is open", pc="ack")
    elif pc == "ack" and (s.p_acked or s.p_gated):
        go("apply 7: the seal acknowledgement completes", pc="last")
    elif pc == "last" and v == "revocation_not_in_last_pass":
        go("apply 8b: the last pass leaves the revocation tables out", pc="flip")
    elif pc == "last":
        label = "apply 8b: the last pass copies the revocation tables"
        copy = _org_copy(s, v) if s.org else _revoke_merge(s, v)
        go(label, c2_rev=s.c1_rev, pc="flip", **copy)
    elif pc == "flip":
        if s.c1_rev and not s.c2_rev:
            raise Violation("revocation: one C1 acknowledged is missing at C2 at 9c")
        go("apply 9c: the flip", flipped=True, pc="done")
    if not s.p_gated:
        cache = "moving" if pc == "moving" else "sealed"
        if (s.p_cache, s.p_acked) != (cache, cache == "sealed"):
            go(f"P reads C1 {cache}", p_cache=cache, p_acked=cache == "sealed")
        go("P loses Postgres; gated at its stale bound", p_gated=True)
    if s == Revoke():
        label = "k is X's org_scim key: C2 holds X's outright row of it from an earlier "
        label += "stay, and C1 lifted its own to a cutoff before the move"
        go(label, org="scim", c2_key="out", c2_at=1, c1_kind="cut", c1_at=2, c1_ib=3)
        label = "k is an org_admin key under X's prefix: an org at C2 whose name extends "
        label += "X's by `/` removed its admin by a cutoff of k, and C1 holds no row of k"
        go(label, org="admin", c2_key="cut", c2_at=1, c2_ib=2)
        label = "k is an org_scim key under the prefix of an X whose name holds `/`: a "
        label += "DNS-label org at C2 deactivated the subject k names, and C1 holds no "
        label += "row of k"
        go(label, org="legacy", c2_key="out", c2_at=1)
    tick = 1 + max(s.c1_at, s.c2_at)  # a new write's `revoked_at`
    if s.c2_key == "" and not s.flipped and not s.org:
        go("a C2 admin revokes k for C2's orgs outright", c2_key="out", c2_at=tick)
        label = "a C2 admin writes a cutoff on k from now on for C2's orgs"
        go(label, c2_key="cut", c2_at=tick, c2_ib=tick + 1)
        label = "a C2 operator writes a cutoff on k at a later time, as --issued-before admits"
        go(label, c2_key="cut", c2_at=tick, c2_ib=tick + LATER)
    if s.c2_key == "out" and not s.lapsed and pc not in ("flip", "done") and not s.org:
        go("C2's outright row of k lapses at its expires_at, still stored", lapsed=True)
    if s.flipped and s.c2_key == "out" and not s.narrowed and not s.org:
        label = "a C2 operator narrows k to a cutoff at its floor, as main admits"
        go(label, c2_key="cut", c2_ib=s.c2_at + 1, narrowed=True)
    # A legacy k is acme's, a key of an org C1 does not serve, so P admits no write of it.
    if s.rev == "" and not s.p_gated and s.p_cache == "moving" and s.org != "legacy":
        old = pc == "moving"
        label = "P admits an outright revocation of k (allowed in moving)"
        go(label, rev="sent", old=old, c1_kind="out", c1_at=tick)
        label = "P admits a cutoff on k from now on (allowed in moving)"
        go(label, rev="sent", old=old, c1_kind="cut", c1_at=tick, c1_ib=tick + 1)
    if s.rev == "sent":
        passes = s.old or v == "trigger_admits_sealed"
        label = "its UPDATE runs; the trigger reads C1's row in its snapshot"
        go(label, rev="passed" if passes else "refused")
    if s.rev == "passed":
        if s.flipped:
            raise Violation("revocation: C1 acknowledges one after the flip")
        go("it commits; acknowledged", rev="landed", c1_rev=True)


def revocation_model(variant: str = "") -> Outcome:
    def steps(s: Revoke) -> Out:
        out: Out = []
        _revoke_steps(s, variant, out)
        return out

    def check(s: Revoke) -> None:
        if s.weak:
            raise Violation(REVOKED_WEAKER)
        if s.strong:
            raise Violation(REVOKED_LAPSED)
        if s.narrowed and s.c2_ib < s.lost_ib:
            raise Violation(REVOKED_FLOOR)
        if s.lift_lost:
            raise Violation(ORG_LIFT_LOST)

    return explore(Revoke(), steps, check, lambda s: s.pc == "done")


# =======================================================================================
# Refresh targets
#
# A REFRESH ... APPEND TO view folds the source rows whose watermark column is above its
# mark and at most its cell's clock less a lag, then raises the mark to that bound; the two
# cells' clocks are unrelated. The three cost and SLI views sum what they fold, so a row
# folded twice counts twice; the five memory-side views fold into states a second fold
# leaves as they are. X's source rows are copied in precopy and the last pass; for a summing
# view a pass copies only the rows C2's mark has passed, so C2 never folds one, and the last
# pass copies the rest once it has. The target units are copied from C1 in each pass, and in
# the last pass once C1's mark has passed X's newest row by the column the view folds by. One
# row arrives late: its event time is that of the first row, and its watermark column is C1's
# clock when C1 takes it.
# =======================================================================================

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


def _refresh_fold(src: frozenset[int], hwm: int, now: int) -> tuple[int, ...]:
    return tuple(sorted(v for v in src if hwm < v <= now - LAG))


def _refresh_steps(s: Refresh, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.pc == "pick":
        for summing in (True, False):
            kind = "a cost or SLI view" if summing else "a memory-side view"
            go(f"{kind}; C2's clock trails C1's", pc="precopy", summing=summing)
            go(f"{kind}; C2's clock leads C1's", pc="precopy", summing=summing, now2=4, hwm2=3)
        return
    if s.pc in ("precopy", "last"):
        rows = s.src1 - s.src2
        if s.summing and v != "copies_above_c2_mark":
            rows = frozenset(r for r in rows if r <= s.hwm2)
        if rows:
            go("a pass copies the source rows", src2=s.src2 | rows)
    if s.pc == "precopy":
        if not s.late and s.now1 + LAG <= CLOCK_MAX:
            go("C1 takes the late row", src1=s.src1 | {s.now1}, late=s.now1)
        if s.tgt2 != s.tgt1:
            go("a pass replaces the target units from C1", tgt2=s.tgt1)
        go("the seal: C1 takes no more rows of X", pc="last")
    if s.pc == "last" and s.src2 == s.src1:
        # The cost and SLI views fold by `ingested_at`, which the late row has new.
        newest = max(s.src1)
        if v == "waits_on_event_time" and s.summing:
            newest = max(1 if r == s.late else r for r in s.src1)
        if s.hwm1 >= newest or (v == "no_c1_refresh_wait" and not s.summing):
            go("the target units replaced from C1; the flip", pc="flipped", tgt2=s.tgt1)
    for cell, now, hwm in (("1", s.now1, s.hwm1), ("2", s.now2, s.hwm2)):
        if now < CLOCK_MAX:
            go(f"C{cell}'s clock advances", **{f"now{cell}": now + 1})
        if hwm < now - LAG:
            if cell == "1":
                folded = _refresh_fold(s.src1, hwm, now)
                go("C1's refresh folds up to its clock", hwm1=now - LAG, tgt1=s.tgt1 + folded)
            else:
                folded = _refresh_fold(s.src2, hwm, now)
                go(
                    "C2's refresh folds up to its clock",
                    hwm2=now - LAG,
                    tgt2=tuple(sorted(s.tgt2 + folded)),
                )


def _refresh_check(s: Refresh) -> None:
    if s.pc != "flipped":
        return
    if s.summing and len(set(s.tgt2)) < len(s.tgt2):
        raise Violation("refresh: C2's target folds a copied row twice")
    if s.hwm2 >= max(s.src2) and set(s.tgt2) != s.src2:
        raise Violation(REFRESH_MISSED)


def refresh_model(variant: str = "") -> Outcome:
    def steps(s: Refresh) -> Out:
        out: Out = []
        _refresh_steps(s, variant, out)
        return out

    def finished(s: Refresh) -> bool:
        return s.pc == "flipped" and s.hwm2 >= max(s.src2)

    return explore(Refresh(), steps, _refresh_check, finished)


# =======================================================================================
# Routing
#
# Two router replicas cache the placement; a C1 and a C2 process each cache the state
# listing, `_held` and `_elsewhere`; the client holds no token, a C1 token, or a C2 token
# from an earlier stay of X. The placement changes at 9d. A listing change evicts X from the
# caches and the listing answers first; C2 refuses a token minted before its row's `since`.
# A C2 lookup that read no held row before 9c can fill `_elsewhere` after the refresh that
# evicted X, so `_elsewhere` entries expire. Eviction alone only makes C2 serve X at that
# refresh rather than at the entry's expiry, which a model without a clock cannot tell.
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
            raise Violation(C2_EARLY)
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
        e2 = s.e2 and v == "elsewhere_not_evicted"
        go(f"the C2 process lists X {s.c2}", l2=s.c2, h2=False, e2=e2)
    if not (s.h2 or s.e2 or s.fill):
        if s.c2 == "held":
            go("a C2 lookup reads X's held row: _held caches X", h2=True)
        else:
            go("a C2 lookup reads no held row for X", fill=True)
    if s.fill:
        go("the lookup caches _elsewhere[X] = C1", fill=False, e2=True)
    if s.e2 and v != "elsewhere_never_expires":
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


def routing_model(variant: str = "") -> Outcome:
    def steps(s: Route) -> Out:
        out: Out = []
        _route_steps(s, variant, out)
        return out

    def finished(s: Route) -> bool:
        return (s.dir == "done" and s.served) or s.dir == "aborted"

    return explore(Route(), steps, _route_check, finished, lambda s: s.dir != "aborted")


# =======================================================================================
# The org registry at C2
#
# `ensure_held` judges a call of X by the process's tenancy map first and then by X's
# `loom.orgs` row: a `held` org with no row is refused once the registry is required, and a
# suspension reaches a cell only through that row. The router's feed carries an org only to
# the cell it is placed on, so C2's sync writes no row of X before 9d, and `precopy` never
# copies `loom.orgs` (class `registry`). Once 9a has committed, `apply` reads X's directory
# row and writes it to C2's `loom.orgs` through the sync worker's apply function under the
# writer contract, so the row takes C2's own `change_seq`, and only then runs 9c, which takes
# the next one. 9a requires X `active` under the directory row lock that `org.update` takes,
# and from 9a until 9d `org.update` refuses any other state (503 ORG_MOVING), so the row
# holds X's state until 9d places X on C2 and appends X's entry to the feed, which carries a
# rename made in between. C2 process Q reads tenancy and registry rows past its cursor in
# one `change_seq` order, so a read that sees 9c's `held` also sees the row. Q's worker
# child takes an item of X only once `org_registry.work_refused` leaves X out, which it does
# not while Q lists X `incoming`. The open reserves one of C2's placements, so a create
# cannot fill C2 before 9d, which nothing may refuse once 9c has committed. A restore of
# C2's Postgres between 9a and 9c takes the row back, and the re-run writes it again before
# its 9c. `abort` deletes C2's row with the rest of X.
# =======================================================================================

REG_UNJUDGED = "registry: C2 judges a call of X after the flip without X's registry row"
C2_WORK = "C2 takes an item of X before the flip"
UNENFORCED = "registry: C2 serves X before 9d while the directory has X suspended"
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
    row: tuple[str, int] | None = None  # C2's `loom.orgs` row of X: (state, name)
    r_seq: int = 0  # its `change_seq`
    by_move: bool = False  # the row is the one this move wrote after 9a
    wrote: bool = False  # the run remembers writing it
    entry: bool = False  # X's feed entry lies past C2's sync cursor
    restored: bool = False  # C2's Postgres was restored between 9a and 9c
    q_cur: int = 0  # Q's cursor: the largest `change_seq` it applied
    q_t: str = ""  # the tenancy state Q applied for X
    q_row: tuple[str, int] | None = None  # the registry row Q applied for X
    served: bool = False  # Q judged a call of X and served it


def _registry_write(s: Registry, **kw: Any) -> Registry:
    """A write under the writer contract: the advisory lock, the next `change_seq`, commit."""
    seq = s.seq + 1
    if "c2" in kw:
        kw["t_seq"] = seq
    if kw.get("row") is not None:
        kw["r_seq"] = seq
    return s._replace(seq=seq, **kw)


def _registry_mover(s: Registry, v: str, out: Out) -> None:
    def go(label: str, t: Registry) -> None:
        out.append((label, t))

    if s.dir == "":
        if v == "open_reserves_no_slot":
            go("plan passes; the directory opens M", s._replace(dir="open"))
        elif s.free > 0:
            label = "plan passes; the directory opens M and reserves a placement on C2"
            go(label, s._replace(dir="open", free=s.free - 1, reserved=True))
        else:
            go("plan refuses: C2 is at placements_max", s._replace(dir="refused"))
        return
    if s.dir == "open" and s.c2 == "":
        t = _registry_write(s, c2="incoming")
        if v == "orgs_copied":
            # Copied as a `fenced` table: the row keeps the `change_seq` C1 gave it.
            t = t._replace(row=(s.x, s.name), r_seq=COPIED_SEQ)
        label = "precopy writes C2's row: incoming under M"
        if v == "orgs_copied":
            label += "; it copies X's loom.orgs row with C1's change_seq"
        go(label, t)
    if s.dir == "open" and s.c2 == "incoming" and s.x == "active":
        go("apply 9a: X active; moves open -> flipping", s._replace(dir="flipping"))
    late = v == "row_written_after_9c"
    done = s.wrote if v == "rerun_skips_row_write" else s.by_move
    if s.dir == "flipping" and (s.c2 == "incoming" or late) and not done:
        label = "apply reads X's directory row after 9a and writes it to C2's loom.orgs"
        go(label, _registry_write(s, row=(s.x, s.name), by_move=True, wrote=True))
    if s.dir == "flipping" and s.c2 == "incoming" and (done or late):
        go("apply 9c: C2 incoming -> held", _registry_write(s, c2="held"))
    if s.dir == "flipping" and s.c2 == "incoming" and not s.restored:
        # The backup holds what precopy wrote: C2's row `incoming` and, where precopy copied
        # `loom.orgs`, C1's row of X. C2's sequence goes back, and its processes start again.
        row, r_seq = (("active", 0), COPIED_SEQ) if v == "orgs_copied" else (None, 0)
        restored = s._replace(row=row, r_seq=r_seq, by_move=False, seq=2, t_seq=2)
        restored = restored._replace(restored=True, q_cur=0, q_t="", q_row=None)
        go("C2's Postgres is restored to a backup from before 9a", restored)
    if s.dir == "flipping" and s.c2 == "held":
        # 9d places X on C2 and moves X's feed entry past every cell's cursor.
        entry = s.entry if v == "no_feed_entry_at_flip" else True
        if s.reserved:
            go("apply 9d: moves -> flipped; X placed on C2", s._replace(dir="flipped", entry=entry))
        elif s.free > 0:
            label = "apply 9d: moves -> flipped; X takes C2's last placement"
            go(label, s._replace(dir="flipped", entry=entry, free=s.free - 1))
    if s.dir in ("open", "flipping") and s.c2 != "held":
        row = s.row if v == "abort_keeps_registry_row" else None
        t = _registry_write(s, c2="moved")._replace(row=row, by_move=False)
        if s.reserved:
            t = t._replace(free=s.free + 1, reserved=False)
        go("abort: moves -> aborted; C2's rows of X deleted, C2 moved", t._replace(dir="aborted"))


def _registry_others(s: Registry, v: str, out: Out) -> None:
    def go(label: str, t: Registry) -> None:
        out.append((label, t))

    # The admin's updates before 9d, each one moving X's feed entry past every cell's cursor.
    # From 9d on, X's row reaches C2 as any placed org's does.
    before = s.dir in ("", "open", "flipping") and s.updates < 3
    if before and (s.dir != "flipping" or v == "suspend_while_flipping"):
        other = "suspended" if s.x == "active" else "active"
        go(f"org.update: X {other}", s._replace(x=other, updates=s.updates + 1, entry=True))
    if before and s.name == 0:
        go("org.update renames X", s._replace(name=1, updates=s.updates + 1, entry=True))
    if not s.created and s.free > 0:
        go("another org is created on C2", s._replace(created=True, free=s.free - 1))
    # C2's sync reads the feed, which lists X only once X is placed on C2.
    if s.entry:
        if s.dir == "flipped":
            label = "C2's sync writes X's directory row to C2's loom.orgs"
            go(label, _registry_write(s, row=(s.x, s.name), entry=False))
        else:
            go("C2's sync reads past X's entry: X is placed on C1", s._replace(entry=False))
    # Q's state read: every row past its cursor, tenancy and registry in `change_seq` order.
    t_new, r_new = s.t_seq > s.q_cur, s.r_seq > s.q_cur and s.row is not None
    if t_new or r_new:
        q = s._replace(
            q_t=s.c2 if t_new else s.q_t,
            q_row=s.row if r_new else s.q_row,
            q_cur=max(s.q_cur, s.t_seq if t_new else 0, s.r_seq if r_new else 0),
        )
        go(f"Q reads C2's rows past its cursor: X {q.q_t or 'unlisted'}", q)
    admitted = s.q_row is not None and s.q_row[0] == "active"
    if admitted and (s.q_t == "held" or v == "work_refused_skips_incoming"):
        if s.c2 != "held":
            raise Violation(C2_WORK)
    if s.q_t == "held" and admitted and not s.served:
        if s.dir == "flipping" and s.x == "suspended":
            raise Violation(UNENFORCED)
        go("Q serves a call of X", s._replace(served=True))


def _registry_check(s: Registry) -> None:
    if s.q_t == "held" and s.q_row is None:
        raise Violation(REG_UNJUDGED)
    if s.dir == "aborted" and s.row is not None:
        raise Violation(I7_ABORTED)


def registry_model(variant: str = "") -> Outcome:
    def steps(s: Registry) -> Out:
        out: Out = []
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
# The router suspends X and accepts `org.delete` for a suspended X; the `org_delete` worker
# then erases X at the cell its placement names and records the deletion, which completes
# it. A move copies X to C2 while it is open. `plan` refuses an org that is not `active`;
# 9a requires X `active`, and from 9a until the placement moves at 9d `org.update` refuses
# a suspension; and the router refuses `org.delete` (409 PRECONDITION_FAILED, reason
# `org_moving`) while a move of X is unfinished, so an admin suspends X, aborts the move,
# then deletes it.
# =======================================================================================

I2_DELETED = "I2: an org deletion completes while a cell holds X's content"


class OrgDelete(NamedTuple):
    org: str = ""  # X at the router: "active", "suspended", "deleting", "deleted"
    # the move: "" (before plan), "open", "flipping", "done", "aborted", "refused"
    dir: str = ""
    c1: bool = True  # C1 holds X's content
    c2: bool = False


def _org_delete_steps(s: OrgDelete, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.org == "":
        go("X is active", org="active")
        go("X is suspended and its deletion accepted", org="deleting")
        return
    if s.dir == "":
        if s.org == "active" or v == "plan_moves_deleting_org":
            go("plan passes; M opens", dir="open")
        else:
            go("plan refuses: X is not active", dir="refused")
    if s.dir == "open":
        go("precopy copies X to C2", c2=s.c1)
        if s.c2 and s.org == "active":
            go("apply 9a: X active; moves -> flipping", dir="flipping")
    if s.dir == "flipping":
        go("apply flips and removes X at C1", dir="done", c1=False)
    if s.dir in ("open", "flipping"):
        go("abort empties C2", dir="aborted", c2=False)
    if s.org == "active" and s.dir != "flipping":
        go("the router suspends X", org="suspended")
    unfinished = s.dir in ("open", "flipping")
    if s.org == "suspended" and (not unfinished or v == "org_delete_during_move"):
        go("the router accepts org.delete", org="deleting")
    if s.org == "deleting":
        cell = "C2" if s.dir == "done" else "C1"
        go(f"the org_delete worker erases X at {cell}", **{cell.lower(): False})
    if s.org == "deleting" and not (s.c1 if s.dir != "done" else s.c2):
        if s.c1 or s.c2:
            raise Violation(I2_DELETED)
        go("the deletion completes", org="deleted")


def org_delete_model(variant: str = "") -> Outcome:
    def steps(s: OrgDelete) -> Out:
        out: Out = []
        _org_delete_steps(s, variant, out)
        return out

    def finished(s: OrgDelete) -> bool:
        return s.dir in ("done", "aborted", "refused") and s.org != "deleting"

    return explore(OrgDelete(), steps, lambda s: None, finished)


# =======================================================================================
# The window and the anchors
#
# Time in ticks from the `moving` commit, while C2 answers. Before 9a, `--max-window`
# passing starts the lift at once; from 9a on there is no lift. 9c writes C2's `org.move_in`
# anchor in its own transaction. Step 10 writes no anchor: the two commands that end the
# move after the flip write C1's `org.move_out` first, removal before it records `done` and
# a reverse move's opening before its step (1) records M `reversed`, so a crash between them
# leaves the move open for a re-run.
# =======================================================================================

# The pause runs to the lift's end or to 9c: each path has its own bound past --max-window.
MAX_WINDOW, LIFT, STEP_MAX, FLIP = 3, 1, 2, 3
I4_ANCHORS = "I4: the move finishes without both anchors naming M"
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
        else:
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
        else:
            go("apply 9d: moves -> flipped", stage="flipped")
    elif s.stage == "flipped":
        go("10: C1 moved; the release at C1", stage="moved")
    elif s.stage == "moved":
        if not s.anchor_out:
            go("removal or a reverse move's opening writes C1's org.move_out", anchor_out=True)
        for end, (label, late) in WINDOW_ENDS.items():
            if s.anchor_out:
                go(label, stage=end)
            elif v == late:
                go(f"{label}; C1's org.move_out is written next", stage="ending", end=end)
    elif s.stage == "ending":
        go("C1's org.move_out commits", stage=s.end, end="", anchor_out=True)
        go("a crash; no command of the move runs after it ends", stage=s.end, end="")


def _window_check(s: Window) -> None:
    if s.stage in WINDOW_ENDS and not (s.anchor_in and s.anchor_out):
        raise Violation(I4_ANCHORS)


def _window_pause(s: Window, bound: int) -> None:
    """The pause ends inside its own path's bound past --max-window: the lift's, or 9b-9c's;
    the design states the longer of the two."""
    if s.t > MAX_WINDOW + bound:
        raise Violation(PAUSE)


def window_model(variant: str = "") -> Outcome:
    def steps(s: Window) -> Out:
        out: Out = []
        _window_steps(s, variant, out)
        return out

    def finished(s: Window) -> bool:
        return s.stage in ("done", "reversed", "lifted")

    return explore(Window(), steps, _window_check, finished)


# =======================================================================================
# The reverse move's handover, its abort, and a restore of its source
#
# M' moves X back to C1 while M is `flipped`, once a backup of each C2 store that holds M's
# copy is recorded, as removal needs: (1) the directory hands M's `move_cells` rows to M' in
# one transaction, (2) C1's row goes from `moved` under M to `incoming` under M', then
# the takeover's waits run on both cells, (3) `loom_in_<m'>` is added to C1's tables,
# (4) `loom_out_<m>` is dropped. No untagged insert of X may land at C1 meanwhile. M's
# `remove`, which needs the same recorded backup, records its start on the directory row
# before it deletes anything, and (1) refuses once it has, so M' keeps a unit of C1 equal to
# M's record and copies the others from C2. Step (2)'s transactions also delete M's rows
# from both cells' move tables. M' can be aborted once C1's row is `incoming`, and C2
# restored while M' is open, to the recorded backup or to one taken before M's copy;
# `recover` then ends M' as an abort does, which makes C2 the authority, so it waits until
# C2 holds M's copy. The abort deletes at C1 only the copied classes, and the next move into
# C1 drops at its open the constraints a finished move left there. Before M' opens, C2 can
# be restored while M is `flipped`, to a point judged whole: the restore writes a recovery's
# token on M's row and seals C2's row, and M's `recover` can stop after its owner change,
# with the token listed, or after its waits cleared it and before its 9c. The opening reads
# M's owner and list, then both cells' rows, and writes C1's anchor before (1), so the
# restore and `recover` can land between its reads and (1); (1) compares the owner and list
# it read, and on a mismatch the opening starts again from its reads.
# =======================================================================================

STALE_SOURCE = "restore: C2 turns the authority without X's writes as of M's flip"
NO_CELL = "served by no cell: C1's row incoming under M' while C2's row is sealed under M"
I4_KEPT = "I4: an abort deletes C1's own audit rows of X"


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
    # directory write put a recovery's token on M's row; C2's row still held), "restored"
    # (C2's row sealed too), "listed" (M's `recover` took the rows and stopped with the token
    # listed), "cleared" (its waits removed the token; it stopped before its 9c)
    m_rec: str = ""
    m_restored: bool = False  # that restore has happened, at most once
    m_ver: int = 0  # changes of M's owner or its list of unwaited owners
    seen: int = -1  # the `m_ver` the opening read before its row reads; -1 before them


def _reverse_end(s: Reverse, v: str, out: Out) -> None:
    """M''s abort, a restore of C2 while M' is open and `recover`, and the next move."""

    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    if s.m2 == "open" and s.ab == "":
        sealed = {"c2_row": "sealed", "stopped": True}
        if s.restores < 2:
            label = "C2 restored to a backup taken before M's copy; X's row sealed"
            go(label, c2="old", restores=s.restores + 1, **sealed)
        if s.gate:
            # The recorded backup holds M's move-table rows, which the rule deletes.
            m_rows = s.m_rows or v == "restore_keeps_finished_rows"
            label = "C2 restored to the recorded backup; X's row sealed"
            go(label, c2="whole", m_rows=m_rows, **sealed)
    # `recover` judges C2's restored stores against M's copy, as it judges a target's, and
    # refuses while one lacks it.
    if s.stopped and (s.c2 == "whole" or v == "recover_ignores_source_point"):
        go("recover takes the rows as an abort of M'", stopped=False, ab="3", m2="aborted")
    if s.ab == "" and not s.stopped and s.m2 == "open" and s.c1_row == "incoming":
        if s.step != "done":
            go("abort 1-2 of M': the rows taken over; M' -> aborted", ab="3", m2="aborted")
    if s.ab == "3":
        kept = s.kept and v != "abort_deletes_kept"
        go("abort 3: C1 emptied of X's copied classes", ab="4", u1=False, kept=kept)
    if s.ab == "4":
        go("abort 4: C2 -> held, move_id cleared", ab="5", c2_row="held")
    if s.ab == "5":
        label = "abort 5: loom_in_<m'> dropped at C1; C1 -> moved; move_cells freed"
        # Before step (2) has run, M's rows are still live on both cells: the abort deletes
        # them as (2) would. Only `recover` going back reaches this, since abort 1-2 needs
        # C1's row `incoming`, which (2) writes.
        m_rows = s.m_rows and s.step not in ("1", "1b", "2")
        go(label, ab="done", lin=False, c1_row="back", cells=("", ""), m_rows=m_rows)
    if s.ab == "done" and s.later == "":
        lout = s.lout and v == "open_keeps_finished_constraints"
        go("M'' opens at C1 and drops the constraints of finished moves", later="open", lout=lout)
    if s.later == "open" and not s.lout:
        go("M'' copies into C1", later="copied")


def _reverse_m_recovery(s: Reverse, out: Out) -> None:
    """A restore of C2 while M is flipped and M' has not opened, and M's `recover`."""

    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    # The restore writes the directory row first and can stop there, with C2's row held.
    if s.m == "flipped" and s.step in ("1", "1r") and s.rm == "" and not s.m_restored:
        label = "C2 restored to a point past W; its directory write puts a token on M's row"
        go(label, m_rec="tok", m_restored=True, m_ver=s.m_ver + 1)
    if s.m_rec == "tok":
        go("the restore seals C2's row; M's row unchanged", m_rec="restored", c2_row="sealed")
    if s.m_rec == "restored":
        go(
            "M's recover takes the rows, the token listed, and stops before its waits",
            m_rec="listed",
            m_ver=s.m_ver + 1,
        )
    if s.m_rec == "listed":
        label = "M's recover: its waits clear the token; it stops before its 9c"
        go(label, m_rec="cleared", m_ver=s.m_ver + 1)
    if s.m_rec and s.m == "flipped":
        go("M's recover ends: C2's row held naming M again", m_rec="", c2_row="held")


def _reverse_steps(s: Reverse, v: str, out: Out) -> None:
    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    # Only a backup taken while C2 holds M's copy can be recorded.
    if not s.gate and s.c2 == "whole" and not s.stopped:
        go("a backup of each C2 store holding M's copy is recorded", gate=True)
    _reverse_m_recovery(s, out)
    _reverse_end(s, v, out)
    if s.stopped or s.ab:
        return
    # The opening reads M's owner and list, refusing a recovery's token as owner or listed,
    # then C1's row (always `moved` under M before (1) here) and C2's row, which must read
    # `held` naming M; it then writes C1's anchor.
    rows = s.c2_row == "held" or v == "opening_skips_row_reads"
    token = s.m_rec in ("tok", "restored", "listed") and v != "opening_reads_ignore_token"
    rows = rows and not token
    if s.step == "1" and s.rm == "" and (s.gate or v == "reverse_without_backup") and rows:
        label = "the opening reads M's owner and list, then C1's and C2's rows"
        go(label, step="1r", seen=s.m_ver)
    # (1)'s compare-and-set finds the owner and list the opening read and no removal start.
    # A token written after the reads changes the owner, so (1) needs no token check.
    same = s.m_ver == s.seen or v == "opening_compares_no_owner"
    passes = s.rm == "" and same
    if s.step == "1r" and not passes:
        label = "(1) finds M's row changed since the reads; the opening reads again"
        go(label, step="1", seen=-1)
    if s.step == "1r" and passes:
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
        # Once each cell's row names M', no session of M passes `cell_move_owner` there, so
        # these transactions delete M's rows with `loom.move_id` reset for those statements.
        label, m_rows = "(2) C1's row: moved under M -> incoming under M'", s.m_rows
        if v != "reverse_keeps_m_rows":
            label, m_rows = f"{label}; M's move-table rows deleted on both cells", False
        go(label, step="wait", c1_row="incoming", m_rows=m_rows)
    if s.step == "wait":
        go("the takeover's waits return on both cells", step=first)
    # Removal's start is a compare-and-set on M `flipped` with no M' open.
    if s.rm == "" and s.step in ("1", "1r") and s.m == "flipped" and s.gate and s.m_rec == "":
        go("M's removal records its start on the directory row", rm="started")
    if s.rm == "started":
        go("M's removal deletes u at C1; moves -> done", rm="done", u1=False, m="done")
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
    if s.step == "copy" and not s.judged:
        verdict = "equal to M's record, kept" if s.u1 else "missing, copied from C2"
        go(f"M' compares u at C1: {verdict}", judged=True, u1=True)
    if s.step == "copy" and s.copied and s.judged:
        if not s.u1:
            raise Violation(REVERSE_LOST)
        if s.m_rows:
            raise Violation(MOVE_ROWS_LEFT)
        go("M' copies and flips", step="done")


def reverse_model(variant: str = "") -> Outcome:
    def steps(s: Reverse) -> Out:
        out: Out = []
        _reverse_steps(s, variant, out)
        return out

    def check(s: Reverse) -> None:
        if s.other == "took" and (s.m2 in ("", "open") and s.step != "done"):
            raise Violation("move_cells: another move takes a cell of an unfinished move")
        if s.c2_row == "held" and s.c2 == "old":
            raise Violation(STALE_SOURCE)
        if not s.kept:
            raise Violation(I4_KEPT)
        if s.ab == "done" and s.m_rows:
            raise Violation(MOVE_ROWS_LEFT)
        if s.c1_row == "incoming" and s.c2_row == "sealed" and not s.stopped and s.ab == "":
            raise Violation(NO_CELL)

    def finished(s: Reverse) -> bool:
        return s.step == "done" or s.later == "copied" or s.m == "done"

    return explore(Reverse(), steps, check, finished)


# =======================================================================================
# The `table_swap` race
#
# A swap replaces a live table with a twin. The migration runner and an operator tool build
# theirs from the migration's target `CREATE TABLE`, which holds none of the move's checks;
# `loom reconcile`'s projection step creates its twin `AS` the live table, which copies the
# checks that stand at that moment. At each cell the open writes the cell's tenancy row,
# then syncs and reads the catalog, refusing while a twin stands, and only then adds the
# move's check to each table, before any pass. The runner, inside
# `table_rebuild.exchange_twin`, the tool and the projection step each create their twin
# first and then read the tenancy: the runner and the tool drop the twin and refuse while a
# row names an unfinished move, and the projection step while the row is one under which the
# move can still add a check. One Postgres primary orders that read against the open's
# write. So either the swapper reads the row, or its twin stood before the open's catalog
# read, which refuses until the twin is gone, or its exchange came before the open added the
# check, which then lands on the new table. The runner and the projection step drop the old
# table after their exchange, and the tool keeps it as `<b>_pre_rebuild` until the operator
# drops it.
#
# The model runs from two starts. In the first the cell holds no row of the move. In the
# second it holds C1's `moved` row that a move M kept, which the runner and the tool refuse
# at and under which the projection step keeps its exchange, and a reverse move's opening
# turns that row into `incoming` under M', reads the catalog and adds `loom_in_<m'>`.
#
# A swapper that reads before it creates (`runner_reads_before_create`,
# `tool_reads_before_create`, `reconcile_reads_before_create`), a projection step that
# trusts the checks its twin copied and reads nothing (`reconcile_unchecked`), an open that
# reads the catalog before its write (`open_reads_catalog_before_write`) or not at all
# (`catalog_unread`), and a reverse opening that reads no catalog (`reverse_catalog_unread`)
# each let an exchange after the check drop it. No crash is modelled: one between a
# swapper's create and its read leaves a twin, on which the open refuses until the operator,
# or for the projection the next reconcile, drops it.
# =======================================================================================

CHECK_DROPPED = "table swap: a table at a cell a move names lacks the move's check"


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


def _table_swap_steps(s: TableSwap, v: str) -> Out:
    out: Out = []

    def go(label: str, **kw: Any) -> None:
        out.append((label, s._replace(**kw)))

    opening = ("write", "catalog", "check")
    if v == "open_reads_catalog_before_write":
        opening = ("catalog", "write", "check")
    elif v == "catalog_unread" or (v == "reverse_catalog_unread" and s.reverse):
        opening = ("write", "check")
    if s.opened < len(opening):
        step, nxt = opening[s.opened], s.opened + 1
        if step == "write" and s.reverse:
            label = "the reverse opening turns C1's row `moved` under M into `incoming`"
            go(label, opened=nxt, row=True, kept=False)
        elif step == "write":
            go("the open writes the cell's tenancy row", opened=nxt, row=True)
        elif step == "catalog" and not (s.runner_twin or s.tool_twin or s.recon_twin):
            who = "the reverse opening" if s.reverse else "the open"
            go(f"{who} syncs and reads the catalog: no twin stands", opened=nxt)
        elif step == "check":
            label = "the open adds the move's check to each table; the passes follow"
            if s.reverse:
                label = "the reverse opening adds `loom_in_<m'>` to each table"
            checked = {"runner_checked": True, "tool_checked": True, "recon_checked": True}
            go(label, opened=nxt, constrained=True, **checked)
    runner = ("create", "read", "exchange", "drop")
    if v == "runner_reads_before_create":
        runner = ("read", "create", "exchange", "drop")
    if 0 <= s.runner < len(runner):
        step, nxt = runner[s.runner], s.runner + 1
        if step == "create":
            label = "the runner creates its twin from the target DDL"
            go(label, runner=nxt, runner_twin=True)
        elif step == "read" and s.row:
            label = "the runner reads the row, drops its twin and refuses"
            go(label, runner=-1, runner_twin=False)
        elif step == "read":
            go("the runner reads the tenancy: no row", runner=nxt)
        elif step == "exchange":
            go("the runner exchanges the twin in", runner=nxt, runner_checked=False)
        else:
            go("the runner drops the old table", runner=nxt, runner_twin=False)
    tool = ("create", "read", "exchange")
    if v == "tool_reads_before_create":
        tool = ("read", "create", "exchange")
    if 0 <= s.tool < len(tool):
        step, nxt = tool[s.tool], s.tool + 1
        if step == "create":
            go("the tool creates its twin and copies the table", tool=nxt, tool_twin=True)
        elif step == "read" and s.row:
            label = "the tool reads the row, drops its twin and refuses"
            go(label, tool=-1, tool_twin=False)
        elif step == "read":
            go("the tool reads the tenancy: no row", tool=nxt)
        else:
            label = "the tool exchanges its twin in and keeps <b>_pre_rebuild"
            go(label, tool=nxt, tool_checked=False)
    elif s.tool == len(tool) and s.tool_twin:
        go("the operator drops <b>_pre_rebuild with --drop-pre-rebuild", tool_twin=False)
    recon = _recon_order(v)
    if 0 <= s.recon < len(recon):
        step, nxt = recon[s.recon], s.recon + 1
        if step == "create":
            label = "the projection step creates its twin AS the live table"
            go(label, recon=nxt, recon_twin=True, recon_copied=s.recon_checked)
        elif step == "read" and s.row and not s.kept:
            label = "the projection step reads the row, drops its twin and refuses"
            go(label, recon=-1, recon_twin=False)
        elif step == "read" and s.kept:
            go("the projection step reads the row M kept and goes on", recon=nxt)
        elif step == "read":
            go("the projection step reads the tenancy: no row", recon=nxt)
        elif step == "exchange":
            label = "the projection step fills its twin and exchanges it in"
            go(label, recon=nxt, recon_checked=s.recon_copied)
        else:
            go("the projection step drops the old table", recon=nxt, recon_twin=False)
    return out


def table_swap_model(variant: str = "") -> Outcome:
    def check(s: TableSwap) -> None:
        if s.constrained and not (s.runner_checked and s.tool_checked and s.recon_checked):
            raise Violation(CHECK_DROPPED)

    def finished(s: TableSwap) -> bool:
        done = s.runner in (0, -1, 4) and s.tool in (0, -1, 3)
        return s.constrained and done and s.recon in (0, -1, len(_recon_order(variant)))

    def run(start: TableSwap) -> Outcome:
        return explore(start, lambda s: _table_swap_steps(s, variant), check, finished)

    forward = run(TableSwap())
    if forward.violation:
        return forward
    reverse = run(TableSwap(row=True, kept=True, reverse=True))
    return reverse._replace(states=forward.states + reverse.states)


# =======================================================================================
# Tests
# =======================================================================================

MODELS: dict[str, Callable[..., Outcome]] = {
    "flip": flip_model,
    "owners_postgres": owners_postgres_model,
    "owners_clickhouse": owners_clickhouse_model,
    "owners_bucket": owners_bucket_model,
    "owners_c1": owners_c1_model,
    "fence_inserts": fence_inserts_model,
    "fence_mutation": fence_mutation_model,
    "fence_unfenced": fence_unfenced_model,
    "fence_other_org": fence_other_org_model,
    "dirty": dirty_model,
    "erasure": erasure_model,
    "drain": drain_model,
    "revocation": revocation_model,
    "refresh": refresh_model,
    "routing": routing_model,
    "registry": registry_model,
    "org_delete": org_delete_model,
    "window": window_model,
    "reverse": reverse_model,
    "table_swap": table_swap_model,
}

I1_FLIP = "I1: the flip commits while C1 may hold a write C2 lacks"
I1_FENCE = "I1: the flip commits while C1 holds a write of X that C2 lacks"
I1_ACK = "I1: C1 acknowledges a write of X that C2 lacks after the flip"
I1_LAST = "I1: C1 acknowledges a write of X after the last pass read C1"
I1_DIRTY = "I1: the final check passes while C2 lacks a write C1 acknowledged"
I2_C2 = "I2: an erasure receipt completes while C2 holds the erased content"
I2_C1 = "I2: an erasure receipt completes while C1 holds the erased content"
I6_FLIP = "I6: a C1 process serves X after C2's first write"
I7_ABORTED = "I7: an aborted target holds rows or objects of X"
I7_FLIP = "I7: at the flip, C2's rows and objects of X differ from the recorded units"
PAUSE = "window: while C2 answers, the write pause exceeds --max-window plus its path's bound"
ABORT_HELD = "abort: succeeded with C2 held"
REVERSE_LOST = "I1: at the reverse move's flip, C1 lacks a unit M' kept"
MOVE_ROWS_LEFT = "move tables: rows of M outlive the move"
REFRESH_MISSED = "refresh: C2's target misses a fold of a copied row"
REVOKED_WEAKER = "revocation: after a copy C2 accepts a token a cell's revocation refused"
REVOKED_LAPSED = "revocation: after a copy C2 refuses a token no unexpired row of the key refused"
REVOKED_FLOOR = "revocation: a narrowing at C2 gives back a token a cell's cutoff refused"
ORG_LIFT_LOST = "revocation: C2 refuses a person the cell that served X let back in"

# (model, variant, the violation it reaches): each variant removes one element of the design
BROKEN = (
    ("flip", "no_xmax_wait", I1_FLIP),
    ("flip", "no_seal_ack", I6_FLIP),
    ("flip", "read_without_enrolling", I6_FLIP),
    ("flip", "ack_before_apply", I6_FLIP),
    ("flip", "abort_without_takeover", ABORT_HELD),
    ("flip", "lift_after_9a", "I3: both cells hold X"),
    ("flip", "c2_gate_serves_incoming", C2_EARLY),
    ("flip", "c2_trigger_passes_incoming", "I3: C2 commits a client write while C1 holds X"),
    ("flip", "no_reader_migration_check", I6_FLIP),
    ("flip", "fence_skips_marked", I1_FLIP),
    ("flip", "heartbeat_exit", I6_FLIP),
    ("flip", "rerun_skips_9c", I5_APPLY),
    ("flip", "abort_deletes_before_end_waits", MOVE_ROWS_LEFT),
    ("flip", "rerun_skips_fence_wait", I1_FLIP),
    ("flip", "age_ignores_failover", I6_FLIP),
    ("flip", "window_from_mover", I6_FLIP),
    ("flip", "done_keeps_m_rows", MOVE_ROWS_LEFT),
    ("owners_postgres", "trigger_without_owner_check", I7_ABORTED),
    ("owners_postgres", "takeover_without_session_wait", I7_ABORTED),
    ("owners_postgres", "takeover_waits_only_replaced", I7_ABORTED),
    ("owners_postgres", "restore_change_unlisted", I7_ABORTED),
    ("owners_postgres", "no_clearing", I7_FLIP),
    (
        "owners_postgres",
        "held_passes_every_session",
        "I7: a superseded run's statement lands in a unit C2 serves",
    ),
    ("owners_postgres", "run_retakes_c2_from_abort", ABORT_HELD),
    ("owners_clickhouse", "takeover_without_statement_wait", I7_ABORTED),
    ("owners_clickhouse", "takeover_waits_only_replaced", I7_ABORTED),
    ("owners_clickhouse", "no_owner_read", I7_ABORTED),
    ("owners_clickhouse", "run_retakes_c2_from_abort", ABORT_HELD),
    ("owners_bucket", "bucket_request_without_expiry", I7_ABORTED),
    ("owners_bucket", "no_owner_read", I7_ABORTED),
    ("owners_bucket", "no_bucket_probe", I7_ABORTED),
    ("owners_bucket", "probe_long_after_expiry", I7_ABORTED),
    ("owners_c1", "c1_ddl_without_owner_read", C1_ABORT_LEFT),
    ("owners_c1", "reused_constraint_name", I1_LAST),
    ("owners_c1", "drop_once", I5),
    ("owners_c1", "abort_held_without_name_check", C1_ABORT_LEFT),
    ("owners_c1", "lift_drops_once", C1_LIFT_LEFT),
    ("owners_c1", "lift_waits_on_every_replica", I5),
    ("owners_c1", "lift_ignores_own_add", C1_LIFT_LEFT),
    ("owners_c1", "abort_waits_on_every_replica", I5),
    ("owners_c1", "lift_before_takeover_waits", C1_LIFT_LEFT),
    ("fence_inserts", "no_settle", I1_ACK),
    ("fence_mutation", "final_check_ignores_mutations", I1_ACK),
    ("fence_mutation", "no_post_ack_check", I1_FENCE),
    ("fence_mutation", "ack_past_seal_while_mutating", I1_ACK),
    ("fence_mutation", "ack_without_write_limit", I1_ACK),
    ("fence_mutation", "mutate_org_unguarded", I1_ACK),
    ("fence_mutation", "lightweight_update_unguarded", I1_ACK),
    ("fence_mutation", "patch_part_unmapped", I1_FENCE),
    ("fence_mutation", "check_once_per_call", I1_ACK),
    ("fence_mutation", "ack_before_apply", I1_ACK),
    ("fence_mutation", "attempt_without_client_deadline", I1_ACK),
    ("fence_mutation", "post_ack_check_unsynced", I1_FENCE),
    ("fence_mutation", "cli_not_participant", I1_ACK),
    ("fence_mutation", "row_deleted_in_flight", I1_ACK),
    ("fence_unfenced", "no_unfenced_flush_wait", I1_ACK),
    ("fence_unfenced", "unconstrained_insert_unguarded", I1_ACK),
    ("fence_unfenced", "guarded_insert_without_write_limit", I1_ACK),
    ("fence_unfenced", "ack_before_apply", I1_ACK),
    ("fence_unfenced", "guarded_insert_without_client_deadline", I1_ACK),
    ("fence_unfenced", "cli_not_participant", I1_ACK),
    ("fence_unfenced", "row_deleted_in_flight", I1_ACK),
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
    ("dirty", "rerun_skips_fence_wait", I1_DIRTY),
    ("dirty", "bookkeeping_unmarked", I1_DIRTY),
    ("dirty", "dirty_pass_records_unit", I1_DIRTY),
    ("dirty", "move_tables_unfenced", I1_DIRTY),
    ("dirty", "marks_partition_name", I1_DIRTY),
    ("dirty", "refused_recopy_keeps_record", I1_DIRTY),
    ("dirty", "whole_copy_overlaps_batch", I1_DIRTY),
    ("dirty", "drain_waits_verified", I5),
    ("dirty", "read_change_strikes", I5),
    ("dirty", "replace_cascades_children", I1_DIRTY),
    ("erasure", "receipt_same_pass", I2_C2),
    ("erasure", "refused_recopy_sets_done", I2_C2),
    ("erasure", "c2_mismatch_sets_done", I2_C2),
    ("erasure", "read_change_judged_first", I2_C2),
    ("erasure", "pass_done_before_prune", I2_C2),
    ("erasure", "object_keys_after_copy", I2_C2),
    ("erasure", "no_receipt_hold", I2_C2),
    ("erasure", "audit_at_census", I2_C2),
    ("erasure", "answer_ignores_hold", I2_C2),
    ("erasure", "release_clears_first", I5),
    ("erasure", "backfill_fills_open_rows_only", I5),
    ("erasure", "done_before_release", I5),
    ("erasure", "removal_skips_owed_receipts", I5),
    ("erasure", "reverse_skips_owed_receipts", I5),
    ("erasure", "no_worker_release", I5),
    ("erasure", "delta_skips_counters", I5),
    ("erasure", "no_residue_hold", I2_C1),
    ("erasure", "floor_ends_at_flip", I2_C1),
    ("erasure", "source_role_ignores_cleared_by", I5),
    ("erasure", "abort_clears_move_first", I2_C2),
    ("erasure", "residue_cleared_before_move_id", I2_C1),
    ("erasure", "reverse_skips_c1_keys", I2_C1),
    ("erasure", "reverse_after_removal_start", I2_C1),
    ("drain", "drain_counts_settled", I5),
    ("drain", "removal_keeps_drained", I5),
    ("drain", "reverse_keeps_drained", I2_C1),
    ("drain", "removal_skips_orgless_keys", I2_C1),
    ("drain", "reverse_keeps_orgless_keys", I2_C1),
    ("drain", "removal_deletes_by_prefix", I2_C1),
    ("drain", "reverse_deletes_by_prefix", I2_C1),
    (
        "revocation",
        "revocation_not_in_last_pass",
        "revocation: one C1 acknowledged is missing at C2 at 9c",
    ),
    ("revocation", "seal_skips_wait", "revocation: C1 acknowledges one after the flip"),
    ("revocation", "trigger_admits_sealed", "revocation: C1 acknowledges one after the flip"),
    ("revocation", "revoked_merge_by_version", REVOKED_WEAKER),
    ("revocation", "merge_counts_lapsed", REVOKED_LAPSED),
    ("revocation", "merged_keeps_winner_revoked_at", REVOKED_FLOOR),
    ("revocation", "merged_ignores_losing_cutoff", REVOKED_FLOOR),
    ("revocation", "org_rows_merged_from_earlier_stay", ORG_LIFT_LOST),
    ("revocation", "org_admin_replaced_by_prefix", REVOKED_WEAKER),
    ("revocation", "org_scim_replaced_for_legacy_name", REVOKED_WEAKER),
    ("refresh", "no_c1_refresh_wait", REFRESH_MISSED),
    ("refresh", "waits_on_event_time", REFRESH_MISSED),
    ("refresh", "copies_above_c2_mark", "refresh: C2's target folds a copied row twice"),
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
    ("routing", "elsewhere_never_expires", I5),
    ("routing", "no_since_check", "routing: C2 accepts a token from an earlier stay of X"),
    ("registry", "row_written_after_9c", REG_UNJUDGED),
    ("registry", "rerun_skips_row_write", REG_UNJUDGED),
    ("registry", "orgs_copied", I5),
    ("registry", "suspend_while_flipping", UNENFORCED),
    ("registry", "no_feed_entry_at_flip", I5),
    ("registry", "open_reserves_no_slot", I5),
    ("registry", "abort_keeps_registry_row", I7_ABORTED),
    ("registry", "work_refused_skips_incoming", C2_WORK),
    ("org_delete", "org_delete_during_move", I2_DELETED),
    ("org_delete", "plan_moves_deleting_org", I2_DELETED),
    ("window", "no_deadline_lift", PAUSE),
    ("window", "deadline_between_steps", PAUSE),
    ("window", "anchor_after_9c", I4_ANCHORS),
    ("window", "anchor_after_move_ends", I4_ANCHORS),
    ("window", "anchor_after_reverse_opens", I4_ANCHORS),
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
    ("reverse", "reverse_without_backup", I5),
    ("reverse", "recover_ignores_source_point", STALE_SOURCE),
    ("reverse", "abort_deletes_kept", I4_KEPT),
    ("reverse", "open_keeps_finished_constraints", I5),
    ("reverse", "restore_keeps_finished_rows", MOVE_ROWS_LEFT),
    ("reverse", "reverse_keeps_m_rows", MOVE_ROWS_LEFT),
    ("reverse", "opening_skips_row_reads", NO_CELL),
    ("reverse", "opening_compares_no_owner", NO_CELL),
    ("reverse", "opening_reads_ignore_token", NO_CELL),
    ("table_swap", "runner_reads_before_create", CHECK_DROPPED),
    ("table_swap", "tool_reads_before_create", CHECK_DROPPED),
    ("table_swap", "open_reads_catalog_before_write", CHECK_DROPPED),
    ("table_swap", "catalog_unread", CHECK_DROPPED),
    ("table_swap", "reconcile_reads_before_create", CHECK_DROPPED),
    ("table_swap", "reconcile_unchecked", CHECK_DROPPED),
    ("table_swap", "reverse_catalog_unread", CHECK_DROPPED),
)

# (model, variant, the violation it reaches): a timing bound the model takes as given
ASSUMPTIONS = (
    ("owners_clickhouse", "unbounded_send_gap", I7_ABORTED),
    ("owners_clickhouse", "unbounded_delete_gap", I7_FLIP),
    ("owners_c1", "unbounded_c1_ddl_gap", C1_ABORT_LEFT),
)


def _shown(outcome: Outcome) -> str:
    return f"{outcome.violation or 'no violation'} in {outcome.states} states after: " + " / ".join(
        outcome.trace
    )


@pytest.mark.parametrize("name", list(MODELS))
def test_the_design_keeps_every_guarantee(name: str) -> None:
    outcome = MODELS[name]()
    assert outcome.violation == "", _shown(outcome)


@pytest.mark.parametrize(
    ("name", "variant", "violation"), BROKEN, ids=[f"{b[1]}-{b[0]}" for b in BROKEN]
)
def test_each_broken_variant_breaks_its_guarantee(name: str, variant: str, violation: str) -> None:
    outcome = MODELS[name](variant)
    assert outcome.violation == violation, _shown(outcome)
    # An empty trace fails at the first state: any change that stalls the start would pass.
    assert outcome.trace, _shown(outcome)


@pytest.mark.parametrize(
    ("name", "variant", "violation"), ASSUMPTIONS, ids=[f"{a[1]}-{a[0]}" for a in ASSUMPTIONS]
)
def test_each_timing_assumption_is_needed(name: str, variant: str, violation: str) -> None:
    outcome = MODELS[name](variant)
    assert outcome.violation == violation, _shown(outcome)
    assert outcome.trace, _shown(outcome)
