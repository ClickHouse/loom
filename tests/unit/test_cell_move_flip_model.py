"""State model of an org move's flip (tests/unit/_cell_move_model.py has the protocol).

Actors: `apply` and `abort`; C1 process P, whose cached state can be stale and which can
lose Postgres, or Postgres and Keeper, while C1 can fail over during the seal
acknowledgement; a C1 CLI, which consults no gate; a C1 process of an earlier build; C2
process Q and a C2 CLI. Guarantees: I1, I3, I6, I7 after an abort, no abort once C2 is
`held`, and no move-table rows of M once M ends.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    ABORT_HELD,
    ADMITS_WRITES,
    C2_EARLY,
    I1_C2_FIRST,
    I1_FLIP,
    I3_BOTH,
    I3_C1_WRITE,
    I3_C2_WRITE,
    I5_APPLY,
    I6_FLIP,
    I7_ABORTED,
    MOVE_ROWS_LEFT,
    SERVES_READS,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)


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
    rerun: bool = False  # apply crashed in `moving` before its xmax wait; a re-run took over
    p_cache: str = "held"  # C1 process P: the state its last applied state read listed
    p_link: str = "ok"  # "ok", "no_pg", "no_pg_keeper" (its ClickHouse reads still work)
    p_gated: bool = False  # P's stale bound passed: gated cell-wide
    p_snap: str = ""  # P's state read in flight: the state its snapshot read
    p_ack: str = "held"  # the state P's `cell_readers` row acknowledges; "" below the seal's
    p_old: bool = False  # P's row's `read_at` is older than its window_s (T)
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


def _acked(s: Flip, v: str) -> bool:
    """Whether the seal acknowledgement counts P: its row acknowledges the seal, or it is
    older than the window_s P wrote with it."""
    if v == "no_seal_ack":
        return True
    if s.p_ack in ("sealed", "moved") or s.p_old:
        return True
    # Without Keeper P writes no heartbeat, yet it answers from its cache until its stale bound.
    return v == "heartbeat_exit" and s.p_link == "no_pg_keeper"


def _mover(s: Flip, v: str, out: Steps[Flip]) -> None:
    if s.dir == "open":
        if s.c1 == "held":
            out.go("precopy: a pass copies C1 to C2", s._replace(c2_data=s.c1_data))
            out.go("apply 1: C1 held -> draining", s._replace(c1="draining"))
        if s.c1 == "draining":
            out.go(
                "apply 2: C1 draining -> moving",
                s._replace(c1="moving", waited=False, copied=False),
            )
        if s.c1 == "moving" and not s.waited and not s.rerun and s.abort == "":
            # The takeover ends only the mover's own sessions: a client write stays open.
            out.go(
                "apply crashes before its xmax wait returns; a re-run takes over",
                s._replace(rerun=True),
            )
        skips = v == "no_xmax_wait" or (s.rerun and v == "rerun_skips_fence_wait")
        if s.c1 == "moving" and not s.waited and (skips or s.write != "passed"):
            who = "the re-run's" if s.rerun else "the"
            out.go(f"apply 2: {who} xmax wait returns", s._replace(waited=True, rerun=False))
        if s.c1 == "moving" and s.waited and not s.copied:
            out.go("apply 5: the delta commits at C2", s._replace(c2_data=s.c1_data, copied=True))
        if s.c1 == "moving" and s.copied:
            # An acknowledgement of a seq below the seal's does not count.
            out.go("apply 7: C1 moving -> sealed", s._replace(c1="sealed", acked=False, p_ack=""))
        if s.c1 == "sealed" and not s.acked and _acked(s, v):
            out.go(
                "apply 7: the seal acknowledgement completes",
                s._replace(acked=True, failed_over=False),
            )
        # 9a refuses while a live process runs a build below `READER_MIGRATION`.
        if s.c1 == "sealed" and s.acked and (not s.e_live or v == "no_reader_migration_check"):
            out.go("apply 9a: moves open -> flipping", s._replace(dir="flipping"))
    if s.dir == "flipping" and s.c2 == "incoming" and s.c2_owner == "r":
        if not s.crashed:
            out.go("apply crashes after 9a; a re-run starts", s._replace(crashed=True))
        if not (s.crashed and v == "rerun_skips_9c"):
            if s.c2_data != s.c1_data or s.write == "passed":
                raise Violation(I1_FLIP)
            label = "apply 9c, after reading C2's row not held" if s.crashed else "apply 9c"
            out.go(f"{label}: C2 incoming -> held", s._replace(c2="held", crashed=False))
    if s.dir == "flipping" and s.c2 == "held":
        out.go("apply 9d: moves flipping -> flipped", s._replace(dir="flipped"))
    if s.dir == "flipped" and s.c1 == "sealed":
        out.go("apply 10: C1 sealed -> moved", s._replace(c1="moved"))
    if s.dir == "flipped" and s.c1 == "moved":
        # Both rows still record M here, so `cell_move_owner` admits the deletes.
        if v == "done_keeps_m_rows":
            out.go("apply 11: removal; moves flipped -> done", s._replace(dir="done"))
        else:
            label = "apply 11: removal; moves flipped -> done; M's move-table rows deleted"
            out.go(label, s._replace(dir="done", rows1=False, rows2=False))
    lifts = s.dir == "open" or (v == "lift_after_9a" and s.dir == "flipping")
    if lifts and s.c1 in ("draining", "moving", "sealed"):
        out.go(
            "lift: C1 -> held",
            s._replace(
                c1="held", waited=False, rerun=False, copied=False, acked=False, failed_over=False
            ),
        )


def _abort(s: Flip, v: str, out: Steps[Flip]) -> None:
    if s.abort == "" and s.dir in ("open", "flipping"):
        if s.c2 == "held":
            out.go(
                "abort 1: the compare-and-set finds C2 held; refused", s._replace(abort="refused")
            )
        elif v == "abort_without_takeover":
            out.go("abort 1: reads C2 not held", s._replace(abort="2", rerun=False))
        elif s.c2 == "incoming":
            out.go(
                "abort 1: C2's owner -> the abort", s._replace(c2_owner="a", abort="2", rerun=False)
            )
    if s.abort == "2" and s.dir in ("open", "flipping"):
        out.go("abort 2: moves -> aborted", s._replace(dir="aborted", abort="3"))
    if s.abort == "3":
        out.go("abort 3: C2 emptied of X", s._replace(c2_data=0, abort="4"))
    if s.abort == "4":
        # Its session passes `cell_move_owner` while C1's row still records M.
        label = "abort 4: deletes M's C1 move-table rows; C1 -> held, move_id cleared"
        out.go(label, s._replace(c1="held", abort="5", rows1=False))
    # A write whose trigger read `draining` or `moving` can commit its dirty mark after step
    # 4; step 5 deletes C1's late rows only after the end waits and C1's xmax wait.
    if s.abort == "5" and (s.write != "passed" or v == "abort_deletes_before_end_waits"):
        label = "abort 5: deletes M's C2 move-table rows, C2 -> moved; then C1's late ones"
        out.go(label, s._replace(c2="moved", abort="done", rows1=False, rows2=False))


def _p_read(s: Flip, v: str, out: Steps[Flip]) -> None:
    """P's state read: it enrolls, takes its snapshot, applies it, then acknowledges."""
    if s.p_snap:  # its stale bound counts from the read's start
        out.go(
            f"P's state read lands; P applies C1 {s.p_snap}, then acknowledges",
            s._replace(p_cache=s.p_snap, p_gated=False, p_snap="", p_ack=s.p_snap, p_old=False),
        )
    elif (s.p_cache, s.p_gated, s.p_ack) != (s.c1, False, s.c1):
        label = f"P enrolls; its state read takes its snapshot: C1 {s.c1}"
        if v == "read_without_enrolling":
            out.go(
                f"P's state read takes its snapshot, not enrolled: C1 {s.c1}",
                s._replace(p_snap=s.c1),
            )
        elif v == "ack_before_apply":
            out.go(f"{label}; acknowledges it", s._replace(p_snap=s.c1, p_ack=s.c1, p_old=False))
        else:
            out.go(label, s._replace(p_snap=s.c1, p_ack="", p_old=False))


def _p_link(s: Flip, v: str, out: Steps[Flip]) -> None:
    if s.p_link == "ok":
        _p_read(s, v, out)
        out.go("P loses Postgres", s._replace(p_link="no_pg", p_snap=""))
    else:
        out.go("P reaches Postgres again", s._replace(p_link="ok"))
        if not s.p_gated:
            out.go("P passes its stale bound: gated cell-wide", s._replace(p_gated=True))
    if s.p_gated and not s.p_snap and not s.p_old:
        out.go("P's row's read_at is older than T", s._replace(p_old=True))
    # Judged by the mover's settings, P's row can age out before P's gate closes.
    if v == "window_from_mover" and s.p_snap and not s.p_gated and not s.p_old:
        out.go(
            "by the mover's shorter window P's enrolled row is older than T", s._replace(p_old=True)
        )
    # A promoted standby can miss P's latest acknowledgements. The row's age counts from the
    # run's first read on the new timeline, so it still ages only once P is gated.
    if not s.failed_over and s.c1 == "sealed" and not s.acked:
        label = "C1 fails over; P's row shows an older seq and read_at"
        if v == "age_ignores_failover" and not s.p_gated:
            out.go(
                f"{label}, already older than T", s._replace(failed_over=True, p_ack="", p_old=True)
            )
        else:
            out.go(label, s._replace(failed_over=True, p_ack=""))
    if s.p_link == "no_pg":
        out.go("P loses Keeper too; its ClickHouse reads work", s._replace(p_link="no_pg_keeper"))


def _c1_write(s: Flip, v: str, out: Steps[Flip]) -> None:
    gate = s.p_link == "ok" and not s.p_gated
    if s.write == "" and s.writes < 1 and gate and s.p_cache in ADMITS_WRITES:
        out.go("P admits a client write", s._replace(write="admitted", writes=s.writes + 1))
    if s.write == "" and s.writes < 1:  # a CLI consults no gate: only the stores stop it
        out.go("a C1 CLI starts a write of X", s._replace(write="admitted", writes=s.writes + 1))
    if s.write == "admitted":
        passes = s.c1 in ADMITS_WRITES or v == "fence_skips_marked"
        verdict = "passes" if passes else "refuses (ORG_MOVING)"
        mark = passes and s.c1 in ("draining", "moving")
        label = f"its trigger reads C1 {s.c1}: {verdict}"
        out.go(label, s._replace(write="passed" if passes else "", mark=mark))
    if s.write == "passed":
        if s.c2 == "held" or s.c2_first:
            raise Violation(I3_C1_WRITE)
        label = "the write commits at C1" + (", with its dirty mark" if s.mark else "")
        out.go(
            label, s._replace(write="", mark=False, c1_data=s.c1_data + 1, rows1=s.rows1 or s.mark)
        )
        out.go("the write rolls back", s._replace(write="", mark=False))
    if not s.e_live and s.dir == "open":
        out.go("an earlier-build C1 process starts", s._replace(e_live=True))
    if s.e_live:
        out.go("the earlier-build C1 process stops", s._replace(e_live=False))


def _c2(s: Flip, v: str, out: Steps[Flip]) -> None:
    if s.q_cache != s.c2:
        out.go(f"Q reads C2 {s.c2}", s._replace(q_cache=s.c2))
    # A call C2 refuses is retried, so once it reaches C2 it stays until C2 admits it.
    if not s.c2_call:
        out.go("a call of X reaches C2", s._replace(c2_call=True))
        return
    q_admits = s.q_cache == "held" or (v == "c2_gate_serves_incoming" and s.q_cache == "incoming")
    if q_admits and s.c2 != "held":
        raise Violation(C2_EARLY)
    # A write by Q, or by a C2 CLI, which consults no gate: the trigger admits it in `held`.
    c2_passes = s.c2 == "held" or (v == "c2_trigger_passes_incoming" and s.c2 == "incoming")
    if c2_passes and not s.c2_first:
        if s.c1 in ADMITS_WRITES:
            raise Violation(I3_C2_WRITE)
        if s.c2_data != s.c1_data:
            raise Violation(I1_C2_FIRST)
        out.go("C2 commits its first client write", s._replace(c2_first=True))


def _check(s: Flip) -> None:
    if s.c1 in ADMITS_WRITES and s.c2 == "held":
        raise Violation(I3_BOTH)
    if s.c2_first and ((not s.p_gated and s.p_cache in SERVES_READS) or s.e_live):
        raise Violation(I6_FLIP)
    if s.dir == "aborted" and s.c2 == "held":
        raise Violation(ABORT_HELD)
    if s.abort == "done" and s.c2_data != 0:
        raise Violation(I7_ABORTED)
    if (s.dir == "done" or s.abort == "done") and (s.rows1 or s.rows2):
        raise Violation(MOVE_ROWS_LEFT)


def flip_model(variant: str = "") -> Outcome:
    def steps(s: Flip) -> Steps[Flip]:
        out = Steps[Flip]()
        _mover(s, variant, out)
        _abort(s, variant, out)
        _p_link(s, variant, out)
        _c1_write(s, variant, out)
        _c2(s, variant, out)
        return out

    def finished(s: Flip) -> bool:
        return (s.dir, s.c1, s.c2) == ("done", "moved", "held") or s.abort == "done"

    return explore(Flip(), steps, _check, finished, lambda s: s.abort in ("", "refused"))


BROKEN = (
    # a write whose trigger read `draining` commits after the delta
    ("no_xmax_wait", I1_FLIP),
    # a re-run's takeover leaves open a write the first run's wait would have outlasted
    ("rerun_skips_fence_wait", I1_FLIP),
    # the trigger passes a write after `moving`, which no pass copies
    ("fence_skips_marked", I1_FLIP),
    # 9c runs while P still answers X from its cache
    ("no_seal_ack", I6_FLIP),
    # an old acknowledgement stands for a read whose snapshot predates the seal
    ("read_without_enrolling", I6_FLIP),
    # P acknowledges the seal before it applies it, while still answering its earlier state
    ("ack_before_apply", I6_FLIP),
    # P, with no Keeper heartbeat, is counted gone while its cache still answers
    ("heartbeat_exit", I6_FLIP),
    # a failover makes P's row look older than its window while P answers
    ("age_ignores_failover", I6_FLIP),
    # the mover's own window_s ages P's row out before P's gate closes
    ("window_from_mover", I6_FLIP),
    # an earlier-build process reads X as held after 9c
    ("no_reader_migration_check", I6_FLIP),
    # the aborted run's 9c still commits
    ("abort_without_takeover", ABORT_HELD),
    # C1 returns to held after 9a, and 9c then sets C2 held
    ("lift_after_9a", I3_BOTH),
    # Q answers X while C2 is `incoming`
    ("c2_gate_serves_incoming", C2_EARLY),
    # a C2 CLI's write of X passes while C2 is `incoming`
    ("c2_trigger_passes_incoming", I3_C2_WRITE),
    # a re-run after a crash past 9a never runs 9c
    ("rerun_skips_9c", I5_APPLY),
    # a dirty mark that read `moving` commits after abort step 5's delete
    ("abort_deletes_before_end_waits", MOVE_ROWS_LEFT),
    # removal ends M with its move-table rows still there
    ("done_keeps_m_rows", MOVE_ROWS_LEFT),
)


def test_the_design_keeps_every_guarantee() -> None:
    assert_holds(flip_model())


@pytest.mark.parametrize(("variant", "violation"), BROKEN, ids=[b[0] for b in BROKEN])
def test_each_broken_variant_breaks_its_guarantee(variant: str, violation: str) -> None:
    assert_breaks(flip_model(variant), violation)
