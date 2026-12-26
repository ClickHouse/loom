"""State models of an org move's owners (tests/unit/_cell_move_model.py has the protocol).

At C2, one model per store (Postgres, ClickHouse, the bucket): two `apply` runs and an
`abort` race on one move, a superseded run still sends statements, a takeover stops before
its waits and a later one takes over from it, and, in the Postgres model, a restore of C1
hands the rows to `recover`. Guarantee: I7 at the flip and after an abort.

At C1: a lift's DROP or step 4's ADD of `loom_out_<m>_<owner>` in flight at two replicas
that apply the Replicated database's DDL log at different times, a takeover by a second run
or an abort, a replica that stops answering, and a stale process's untagged insert.
Guarantee: no lift or abort leaves C1 `held` with a constraint refusing X's inserts.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    ABORT_HELD,
    C1_ABORT_LEFT,
    C1_LIFT_LEFT,
    I1_LAST,
    I3_BOTH,
    I5,
    I7_ABORTED,
    I7_FLIP,
    I7_LATE,
    I7_SERVED,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

# =======================================================================================
# Owners at C2
#
# A takeover writes its owner on the directory's row, C1's and C2's, lists the owner it
# replaces, ends the listed runs' Postgres sessions and waits out every statement or bucket
# request whose owner read came first, then unlists them.
# =======================================================================================


class Run(NamedTuple):
    # the takeover's next write ("start", "c1", "c2"), then "wait", "ready", or "stopped"
    phase: str = "start"
    pg: str = ""  # its Postgres copy: "", "read" (at C1), "written" (passed C2's trigger)
    # its ClickHouse statement or bucket request at C2: "clear_read", "delete_read",
    # "insert_read" after its owner read, "clearing", "deleting", "inserting" once sent,
    # "cleared", "deleted", "inserted" once ended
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
# The statements, read but not sent, that a takeover stops waiting for with no start bound.
UNBOUNDED = {
    "unbounded_send_gap": ("insert_read",),
    "unbounded_delete_gap": ("clear_read", "delete_read"),
    # boto3 signs each retry when it sends it, so an unexpiring request can start any time
    "bucket_request_without_expiry": ("clear_read", "insert_read"),
}
# An abort step and the takeover wait of the re-run that takes the rows back before it.
RERUN_WAIT = {"3": "w3", "4": "w4", "5": "w5"}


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
    # the directory row's owners no takeover has outlasted: "1", "2", "a", or "r" (a restore)
    unwaited: frozenset[str] = frozenset()
    # a restore of C1 wrote a recovery's token "r" on the directory row and C1's row; the
    # abort's actor is then `recover`, the one command that takes the rows from it
    restored: bool = False
    # the bucket's answer to plan's probe: "" until probed, "ok" (it refuses an expired
    # request), "ignores" (it accepts one), "refused" (plan refused the move)
    probe: str = "ok"


def _run_go(out: Steps[Owners], r: str, run: Run, label: str, t: Owners) -> None:
    """A step of run r to its new record `run`, in shared state `t`."""
    out.go(f"run {r}: {label}", t._replace(run1=run) if r == "1" else t._replace(run2=run))


def _listed(s: Owners, me: str, v: str) -> frozenset[str]:
    """The directory row's list once `me` writes its owner there: the owner it replaces is
    added, and a run's own token is never listed."""
    kept = frozenset() if v == "takeover_waits_only_replaced" else s.unwaited
    return (kept | {s.d_owner}) - {me}


def _waited(s: Owners, me: str, v: str) -> bool:
    """Whether the takeover's waits have returned for every listed run: its Postgres
    sessions are gone, and no statement or request it read for is unanswered."""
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


def _end_sessions(s: Owners, me: str, who: str, v: str, out: Steps[Owners]) -> None:
    """A takeover ends the listed runs' Postgres sessions at once."""
    if v == "takeover_without_session_wait":
        return
    for r, run in (("1", s.run1), ("2", s.run2)):
        if r != me and r in s.unwaited and run.pg != "":
            ended = run._replace(pg="")
            new = s._replace(run1=ended) if r == "1" else s._replace(run2=ended)
            out.go(f"{who}: ends run {r}'s Postgres sessions", new)


def _trigger(s: Owners, r: str, v: str) -> bool:
    """Whether `tenancy_fence` at C2 admits a write of run r's move session: only with the
    row's owner, in `incoming` and in `held` alike."""
    if s.c2 == "held":
        return v == "held_passes_every_session" or s.c2_owner == r
    return v == "trigger_without_owner_check" or s.c2_owner == r


def _land(s: Owners) -> None:
    if s.c2 == "held":
        raise Violation(I7_LATE)


def _takeover(s: Owners, r: str, run: Run, v: str, out: Steps[Owners]) -> None:
    if run.phase in ("start", "c1") and s.restored:
        _run_go(out, r, run._replace(phase="stopped"), "finds a recovery's token; refused", s)
    elif run.phase == "start" and s.dir in ("open", "flipping", "flipped"):
        label = f"the directory's owner -> {r}"
        _run_go(
            out,
            r,
            run._replace(phase="c1"),
            label,
            s._replace(d_owner=r, unwaited=_listed(s, r, v)),
        )
    elif run.phase == "c1":
        _run_go(out, r, run._replace(phase="c2"), f"C1's owner -> {r}", s._replace(c1_owner=r))
    if run.phase == "c2" and s.c2 in ("incoming", "held"):
        # A run never takes C2's row from an abort, which would let 9c commit before the
        # abort's step 2.
        if s.c2_owner == "a" and v != "run_retakes_c2_from_abort":
            label = "finds an abort holding C2's row; refused"
            _run_go(out, r, run._replace(phase="stopped"), label, s)
        else:
            _run_go(
                out, r, run._replace(phase="wait"), f"C2's owner -> {r}", s._replace(c2_owner=r)
            )
    if run.phase == "wait":
        _end_sessions(s, r, f"run {r}", v, out)
        if _waited(s, r, v):
            # Its own token, listed only once another takeover replaced it, stays.
            label = "the takeover's waits return on both cells"
            _run_go(
                out, r, run._replace(phase="ready"), label, s._replace(unwaited=s.unwaited & {r})
            )


def _statements(s: Owners, r: str, run: Run, store: str, v: str, out: Steps[Owners]) -> None:
    """Statements a run has started finish whether or not it still owns the move."""
    if run.pg == "read":
        if _trigger(s, r, v):
            label = "its C2 copy transaction passes the trigger"
            _run_go(out, r, run._replace(pg="written"), label, s)
        else:
            label = "its C2 copy transaction is refused by the trigger"
            _run_go(out, r, run._replace(pg=""), label, s)
    if run.pg == "written":
        _land(s)
        label = "its C2 copy transaction commits the unit and its record"
        _run_go(out, r, run._replace(pg=""), label, s._replace(pg=True))
    bucket = store == "bucket"
    sends = SENDS.get(store, {})
    if run.ch in sends:
        label, sent = sends[run.ch]
        _run_go(out, r, run._replace(ch=sent), label, s)
        if bucket and v != "bucket_request_without_expiry" and s.probe != "ignores":
            label = "its signed request expires unsent; the bucket refuses it"
            _run_go(out, r, run._replace(ch=""), label, s)
    if run.ch in ("clearing", "deleting", "inserting"):
        _land(s)
    if run.ch == "clearing":
        stray = s.stray and v == "no_clearing"
        ch_rec = s.ch_rec and bucket  # the final check sees a ClickHouse DELETE, not a bucket's
        label = "its clearing DELETE ends at C2"
        _run_go(
            out, r, run._replace(ch="cleared"), label, s._replace(ch=0, ch_rec=ch_rec, stray=stray)
        )
    if run.ch == "deleting":
        label = "its batched DELETE ends at C2"
        _run_go(out, r, run._replace(ch="deleted"), label, s._replace(ch=0, ch_rec=False))
    if run.ch == "inserting":
        landed = 1 if bucket else min(s.ch + 1, 2)  # a PUT of one key is idempotent
        label = "its PUT lands at C2" if bucket else "its INSERT lands at C2"
        _run_go(out, r, run._replace(ch="inserted"), label, s._replace(ch=landed))
    if run.ch == "cleared":
        if _trigger(s, r, v):
            label = "sets C2's cleared_by = M"
            _run_go(out, r, run._replace(ch=""), label, s._replace(cleared=True, pg=True))
        else:
            _run_go(
                out, r, run._replace(ch=""), "its cleared_by write is refused by the trigger", s
            )
    if run.ch == "inserted":
        if _trigger(s, r, v):
            _run_go(out, r, run._replace(ch=""), "records the unit at C2", s._replace(ch_rec=True))
        else:
            _run_go(out, r, run._replace(ch=""), "its record write is refused by the trigger", s)


def _run(s: Owners, r: str, run: Run, store: str, v: str, out: Steps[Owners]) -> None:
    _takeover(s, r, run, v, out)
    _statements(s, r, run, store, v, out)
    if run.phase != "ready":
        return
    owner_read = s.c2_owner == r or v == "no_owner_read"
    if s.dir == "open" and not s.cleared and s.c2 == "incoming" and run.ch == "":
        if store == "postgres" and _trigger(s, r, v):
            stray = s.stray and v == "no_clearing"
            label = "the first pass clears X at C2 and sets cleared_by = M"
            _run_go(out, r, run, label, s._replace(cleared=True, stray=stray, ch=1, ch_rec=True))
        if store != "postgres" and owner_read:
            label = "reads C2's row naming itself for the clearing"
            _run_go(out, r, run._replace(ch="clear_read"), label, s)
    if store == "postgres" and s.dir == "open" and s.cleared and not s.pg and run.pg == "":
        _run_go(out, r, run._replace(pg="read"), "reads the Postgres unit at C1", s)
    if store == "clickhouse" and s.dir == "open" and s.cleared and owner_read:
        if run.ch == "" and (s.ch != 1 or not s.ch_rec):
            label = "reads C2's row naming itself for its batched DELETE"
            _run_go(out, r, run._replace(ch="delete_read"), label, s)
        if run.ch == "deleted":
            label = "reads C2's row naming itself for its INSERT"
            _run_go(out, r, run._replace(ch="insert_read"), label, s)
    if store == "bucket" and s.dir == "open" and s.cleared and owner_read:
        if run.ch == "" and not s.ch_rec:
            label = "reads C2's row naming itself; signs the object's PUT"
            _run_go(out, r, run._replace(ch="insert_read"), label, s)
    if s.dir == "open" and s.c1 == "held" and s.c1_owner == r:
        _run_go(out, r, run, "C1 -> sealed (the window, abstracted)", s._replace(c1="sealed"))
    # The final check compares the units M recorded: a stray outside them does not show, nor
    # does an object deleted after its copy was verified.
    checked = s.cleared and s.pg and s.ch == 1 and s.ch_rec
    seen = s.cleared and s.pg and s.ch_rec if store == "bucket" else checked
    if s.dir == "open" and s.d_owner == r and s.c1 == "sealed" and seen and run.pg == run.ch == "":
        _run_go(
            out, r, run, "the final check passes; 9a: moves -> flipping", s._replace(dir="flipping")
        )
    if s.dir == "flipping" and s.c2 == "incoming" and s.c2_owner == r:
        if not checked or s.stray:
            raise Violation(I7_FLIP)
        _run_go(out, r, run, "9c: C2 -> held", s._replace(c2="held"))
    if s.dir == "flipping" and s.c2 == "held" and s.d_owner == r:
        _run_go(out, r, run, "9d: moves -> flipped", s._replace(dir="flipped"))
    if s.dir == "flipped" and s.c1 == "sealed" and s.c1_owner == r:
        _run_go(out, r, run, "10: C1 -> moved", s._replace(c1="moved"))
    if s.dir == "flipped" and s.c1 == "moved" and s.d_owner == r:
        _run_go(out, r, run, "removal; moves -> done", s._replace(dir="done"))


def _abort(s: Owners, v: str, out: Steps[Owners]) -> None:
    a = s.abort
    if s.restored:
        _recover(s, v, out)
    elif a in ("start", "failed") and s.dir in ("open", "flipping"):
        if s.c2 == "held":
            out.go(
                "abort: step 1: the compare-and-set finds C2 held; refused",
                s._replace(abort="refused"),
            )
        elif s.c2 == "incoming":
            out.go("abort: step 1: C2's owner -> the abort", s._replace(abort="c1", c2_owner="a"))
    if a == "c1":
        out.go("abort: C1's owner -> the abort", s._replace(abort="dir", c1_owner="a"))
    if a == "dir" and s.dir in ("open", "flipping"):
        label = "abort: the directory's owner -> the abort"
        out.go(label, s._replace(abort="wait", d_owner="a", unwaited=_listed(s, "a", v)))
    if a in ("wait", "w3", "w4", "w5"):
        _end_sessions(s, "a", "abort", v, out)
    if a == "wait" and _waited(s, "a", v):
        out.go(
            "abort: the takeover waits return", s._replace(abort="2", unwaited=s.unwaited & {"a"})
        )
    if a == "2" and s.dir in ("open", "flipping"):
        if s.d_owner == "a":
            out.go("abort: step 2: moves -> aborted", s._replace(abort="3", dir="aborted"))
        else:
            out.go(
                "abort: step 2: the compare-and-set fails: another run took over",
                s._replace(abort="failed"),
            )
    for step, wait in RERUN_WAIT.items():
        if a == step and (s.c1_owner != "a" or s.c2_owner != "a"):
            label = "abort: a re-run takes C1's and C2's rows back"
            out.go(label, s._replace(abort=wait, c1_owner="a", c2_owner="a"))
        if a == wait and _waited(s, "a", v):
            label = "abort: the re-run's takeover waits return"
            out.go(label, s._replace(abort=step, unwaited=s.unwaited & {"a"}))
    if a == "3" and s.c2_owner == "a":
        label = "abort: step 3: deletes X at C2"
        out.go(
            label, s._replace(abort="4", stray=False, pg=False, ch=0, ch_rec=False, cleared=False)
        )
    if a == "4" and s.c1_owner == "a":
        out.go("abort: step 4: C1 -> held", s._replace(abort="5", c1="held"))
    if a == "5" and s.c2_owner == "a":
        out.go("abort: step 5: C2 -> moved", s._replace(abort="done", c2="moved"))


def _restore(s: Owners, v: str, out: Steps[Owners]) -> None:
    """A restore of C1 while M is open writes a recovery's token on the directory row,
    listing the owner it replaces, and C1's row `sealed` under it."""
    if s.restored or s.dir != "open" or s.abort != "start":
        return
    listed = s.unwaited if v == "restore_change_unlisted" else _listed(s, "r", v)
    label = "a restore of C1: the directory's owner -> a recovery's token; C1 sealed under it"
    out.go(
        label, s._replace(restored=True, d_owner="r", unwaited=listed, c1="sealed", c1_owner="r")
    )


def _recover(s: Owners, v: str, out: Steps[Owners]) -> None:
    """`recover` takes the three rows, then runs the takeover's waits and abort steps 2-5."""
    if s.abort == "start":
        label = "recover: the directory's owner -> recover"
        out.go(label, s._replace(abort="rc1", d_owner="a", unwaited=_listed(s, "a", v)))
    if s.abort == "rc1":
        out.go("recover: C1's owner -> recover", s._replace(abort="rc2", c1_owner="a"))
    if s.abort == "rc2":
        out.go("recover: C2's owner -> recover", s._replace(abort="wait", c2_owner="a"))


def _probe(s: Owners, v: str, out: Steps[Owners]) -> None:
    """Plan probes that the bucket refuses an expired request, 1 s past its expiry."""
    out.go("plan's probe: the bucket refuses expired requests", s._replace(probe="ok"))
    if v == "no_bucket_probe":
        out.go(
            "the bucket accepts expired requests; nothing probes it", s._replace(probe="ignores")
        )
    else:
        out.go(
            "the bucket accepts expired requests; plan refuses the move",
            s._replace(probe="refused"),
        )
    # A store that tolerates clock skew accepts a request sent soon after its expiry.
    label = "the bucket accepts requests up to a minute past expiry"
    if v == "probe_long_after_expiry":
        out.go(f"{label}; a later probe passes", s._replace(probe="ignores"))
    else:
        out.go(f"{label}; plan's probe, 1 s past expiry, refuses", s._replace(probe="refused"))


def _check(s: Owners) -> None:
    if s.c1 == "held" and s.c2 == "held":
        raise Violation(I3_BOTH)
    if s.dir == "aborted" and s.c2 == "held":
        raise Violation(ABORT_HELD)
    if s.abort == "done" and (s.pg or s.ch or s.ch_rec or s.stray):
        raise Violation(I7_ABORTED)
    if s.c2 == "held" and not (s.pg and s.ch == 1 and s.ch_rec and not s.stray):
        raise Violation(I7_SERVED)


def _owners_model(store: str, variant: str) -> Outcome:
    def steps(s: Owners) -> Steps[Owners]:
        out = Steps[Owners]()
        if s.probe == "":
            _probe(s, variant, out)
            return out
        _run(s, "1", s.run1, store, variant, out)
        _run(s, "2", s.run2, store, variant, out)
        _abort(s, variant, out)
        if store == "postgres":
            _restore(s, variant, out)
        return out

    return explore(
        Owners(probe="" if store == "bucket" else "ok"),
        steps,
        _check,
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
# Each ADD names a fresh `loom_out_<m>_<owner>`. A lift or an abort drops every name the
# replica it sends to shows, waits until every replica that answers has applied the DDL log
# to its end, and drops again while one of them shows a name.
# =======================================================================================


class Ddl(NamedTuple):
    """An entry of C1's database DDL log."""

    add: bool  # ADD, or DROP of each name it lists
    names: frozenset[str]


C1_DDL = {"drop": "its lift's DROP", "add": "step 4's ADD"}


class C1Owner(NamedTuple):
    kind: str = ""  # run 1's statement in flight: "drop" or "add"; "" until chosen
    # who takes over from run 1: "2" (a second run), "a" (an abort), "" (run 1 lifts alone)
    taker: str = ""
    c1: str = "moving"  # C1's row for X
    owner: str = "1"  # its owner
    log: tuple[Ddl, ...] = ()  # C1's database DDL log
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
    a_at: int = -1  # the log index of the taker's DROP
    landed: bool = False  # S's insert landed at C1, acknowledged
    stray: bool = False  # run 1's step 4 ADD, given up on before it was logged, still runs


def _at(s: C1Owner, replica: str) -> int:
    return s.at_a if replica == "a" else s.at_b


def _names(log: tuple[Ddl, ...], applied: int) -> frozenset[str]:
    """The `loom_out_<m>_*` names a replica shows once it has applied `applied` entries."""
    names: frozenset[str] = frozenset()
    for entry in log[:applied]:
        names = names | entry.names if entry.add else names - entry.names
    return names


def _drop_shown(s: C1Owner, replica: str) -> Ddl:
    return Ddl(add=False, names=_names(s.log, _at(s, replica)))


def _entry(entry: Ddl) -> str:
    if entry.add:
        return f"ADD loom_out_<m>_{''.join(sorted(entry.names))}"
    return f"DROP {', '.join(f'loom_out_<m>_{n}' for n in sorted(entry.names)) or 'of nothing'}"


def _answering(s: C1Owner) -> tuple[str, ...]:
    return tuple(r for r in ("a", "b") if r != s.down)


def _dropped(s: C1Owner, every: bool) -> bool | None:
    """After a DROP: None until every replica the wait covers, each one or those that
    answer, has applied the log to its end, then whether none of them shows a name."""
    waited = ("a", "b") if every else _answering(s)
    if any(_at(s, r) < len(s.log) for r in waited):
        return None
    return not any(_names(s.log, _at(s, r)) for r in waited)


def _c1_run1(s: C1Owner, v: str, out: Steps[C1Owner]) -> None:
    what = C1_DDL[s.kind]
    # The lift first waits until none of the run's own statements is still running.
    if s.run1 == "ddl" and s.stray and v != "lift_ignores_own_add":
        return
    if s.run1 == "ddl":
        if s.owner == "1" or v == "c1_ddl_without_owner_read":
            out.go(f"run 1: reads C1's row naming itself for {what}", s._replace(run1="read"))
        else:
            out.go("run 1: reads C1's row naming another owner; stops", s._replace(run1="ended"))
    elif s.run1 == "read":
        for r in _answering(s):
            entry = _drop_shown(s, r) if s.kind == "drop" else Ddl(True, frozenset({"1"}))
            out.go(
                f"run 1: sends {what} to replica {r.upper()}; logged as {_entry(entry)}",
                s._replace(run1="sent", log=(*s.log, entry), r1_at=len(s.log), r1_via=r),
            )
    elif s.run1 == "sent" and _at(s, s.r1_via) > s.r1_at:
        if s.kind == "drop" and s.owner == "1":
            done = f"run 1: {what} ends; no replica that answers shows a name"
            dropped = _dropped(s, v == "lift_waits_on_every_replica")
            if v == "lift_drops_once":
                done, dropped = f"run 1: {what} ends", True
            if dropped:
                out.go(f"{done}; C1 -> held, exit 3", s._replace(run1="ended", c1="held"))
            elif dropped is False:
                out.go(
                    f"run 1: {what} ends; a replica still shows a name, drops again",
                    s._replace(run1="ddl"),
                )
        else:
            out.go(f"run 1: {what} ends", s._replace(run1="ended"))
    elif s.run1 == "sent" and s.r1_via == s.down:
        # The entry is in the log, which the other replica applies; the call itself fails.
        out.go(f"run 1: {what} fails with its replica; it drops again", s._replace(run1="ddl"))


def _c1_drop(s: C1Owner, who: str, t: str, out: Steps[C1Owner]) -> None:
    """The taker's DROP of every name the replica it sends to shows."""
    for r in _answering(s):
        entry = _drop_shown(s, r)
        label = f"{who}: drops every loom_out_<m>_* replica {r.upper()} shows; logged as "
        out.go(label + _entry(entry), s._replace(t=t, log=(*s.log, entry), a_at=len(s.log)))


def _c1_taker(s: C1Owner, v: str, out: Steps[C1Owner]) -> None:
    who = "run 2" if s.taker == "2" else "abort"
    name = "1" if v == "reused_constraint_name" else "2"
    every_applied = all(_at(s, r) > s.a_at for r in _answering(s))
    if s.t == "start":
        out.go(f"{who}: C1's owner -> {s.taker}", s._replace(t="wait", owner=s.taker))
    elif s.t == "wait":
        waited = ("sent",) if v == "unbounded_c1_ddl_gap" else ("read", "sent")
        if s.run1 not in waited:
            out.go(f"{who}: the takeover's waits return on both cells", s._replace(t="ready"))
        if s.taker == "2" and v == "lift_before_takeover_waits":
            out.go(
                "run 2: past --wait, lifts before the takeover's waits return", s._replace(t="lift")
            )
    elif s.t == "ready" and s.taker == "2":
        again = "apply again, C1 -> moving; " if s.c1 == "held" else ""
        add = Ddl(True, frozenset({name}))
        out.go(
            f"run 2: {again}{_entry(add)} logged",
            s._replace(t="verify", c1="moving", log=(*s.log, add)),
        )
        out.go(
            "run 2: past --wait, lifts once the takeover's waits have returned",
            s._replace(t="lift"),
        )
    elif s.t == "lift":
        _c1_drop(s, "run 2's lift", "lifting", out)
    elif s.t == "lifting" and every_applied:
        dropped = _dropped(s, False)
        if dropped:
            done = "run 2's lift: no replica that answers shows a name; C1 -> held, exit 3"
            out.go(done, s._replace(t="lifted", c1="held"))
        elif dropped is False:
            out.go(
                "run 2's lift: a replica still shows a loom_out_<m>_*; drops again",
                s._replace(t="lift"),
            )
    elif s.t == "verify":
        if name in _names(s.log, s.at_a) and name in _names(s.log, s.at_b):
            out.go(
                f"run 2: loom_out_<m>_{name} on every replica; the last pass reads C1",
                s._replace(t="copied"),
            )
    elif s.t == "copied":
        out.go("run 2: the flip", s._replace(t="flipped"))
    elif s.t == "ready":
        _c1_drop(s, "abort 4", "dropping", out)
    elif s.t == "dropping" and every_applied:
        # A replica that lagged behind an ADD another replica ended shows no name to drop.
        dropped = _dropped(s, v == "abort_waits_on_every_replica")
        if v == "abort_held_without_name_check" or dropped:
            out.go(
                "abort 4: no loom_out_<m>_* on any replica; C1 -> held",
                s._replace(t="done", c1="held"),
            )
        elif dropped is False and v != "drop_once":
            out.go(
                "abort 4: a replica still shows a loom_out_<m>_*; drops again",
                s._replace(t="ready"),
            )


# (run 1's statement, the taker, whether run 1's given-up ADD still runs, the scenario)
C1_SCENARIOS = (
    ("drop", "2", False, "run 1 has its lift's DROP in flight; run 2 takes over"),
    ("drop", "a", False, "run 1 has its lift's DROP in flight; an abort takes over"),
    ("add", "2", False, "run 1 has step 4's ADD in flight; run 2 takes over"),
    ("add", "a", False, "run 1 has step 4's ADD in flight; an abort takes over"),
    ("drop", "", False, "run 1 lifts after its ADD reached only replica A"),
    ("drop", "", True, "run 1 lifts while the step 4 ADD it gave up on may still be logged"),
)
ADD_1 = Ddl(True, frozenset({"1"}))


def _c1_steps(s: C1Owner, v: str, out: Steps[C1Owner]) -> None:
    if s.kind == "":
        for kind, taker, stray, label in C1_SCENARIOS:
            log, at_b = ((ADD_1,), 0 if taker == "" else 1) if kind == "drop" else ((), 0)
            log = () if stray else log
            out.go(
                label,
                s._replace(kind=kind, taker=taker, log=log, at_a=len(log), at_b=at_b, stray=stray),
            )
        return
    _c1_run1(s, v, out)
    if s.stray:
        out.go(
            f"run 1's abandoned ADD is logged as {_entry(ADD_1)}",
            s._replace(log=(*s.log, ADD_1), stray=False),
        )
        out.go("run 1's abandoned ADD ends unlogged", s._replace(stray=False))
    if s.taker:
        _c1_taker(s, v, out)
    # A replica can stop answering during a lift or an abort's drops; a takeover's waits and
    # run 2's verification need every replica and refuse meanwhile, which fails closed.
    lifting = s.taker == "2" and s.t in ("lift", "lifting")
    dropping = s.taker == "a" and s.t not in ("start", "wait")
    if s.down == "" and (s.taker == "" or lifting or dropping):
        out.go("replica A stops answering", s._replace(down="a"))
        out.go("replica B stops answering", s._replace(down="b"))
    for r in _answering(s):
        at = _at(s, r)
        if at < len(s.log):
            label = f"replica {r.upper()} applies {_entry(s.log[at])}"
            out.go(label, s._replace(at_a=at + 1) if r == "a" else s._replace(at_b=at + 1))
        if not s.landed and not _names(s.log, at):
            if s.t in ("copied", "flipped"):
                raise Violation(I1_LAST)
            out.go(
                f"S's untagged insert of X lands on replica {r.upper()}, acknowledged",
                s._replace(landed=True),
            )


def _c1_check(s: C1Owner) -> None:
    if s.t == "done" and _names(s.log, len(s.log)):
        raise Violation(C1_ABORT_LEFT)
    if (s.taker == "" or s.t == "lifted") and s.c1 == "held" and _names(s.log, len(s.log)):
        raise Violation(C1_LIFT_LEFT)


def owners_c1_model(variant: str = "") -> Outcome:
    def steps(s: C1Owner) -> Steps[C1Owner]:
        out = Steps[C1Owner]()
        _c1_steps(s, variant, out)
        return out

    def finished(s: C1Owner) -> bool:
        return s.run1 == "ended" and (s.t in ("flipped", "done", "lifted") or s.taker == "")

    return explore(C1Owner(), steps, _c1_check, finished)


MODELS = {
    "owners_postgres": owners_postgres_model,
    "owners_clickhouse": owners_clickhouse_model,
    "owners_bucket": owners_bucket_model,
    "owners_c1": owners_c1_model,
}

BROKEN = (
    # a superseded run's copy transaction passes the trigger after the abort's step 3
    ("owners_postgres", "trigger_without_owner_check", I7_ABORTED),
    # a superseded run's open copy transaction commits after the abort's step 3
    ("owners_postgres", "takeover_without_session_wait", I7_ABORTED),
    # a takeover unlists an owner an earlier, stopped takeover never waited out
    ("owners_postgres", "takeover_waits_only_replaced", I7_ABORTED),
    # recover never waits out the owner the restore replaced
    ("owners_postgres", "restore_change_unlisted", I7_ABORTED),
    # a row an earlier stay left at C2 is served after 9c
    ("owners_postgres", "no_clearing", I7_FLIP),
    # a run superseded before 9c lands a copy in a unit C2 serves
    ("owners_postgres", "held_passes_every_session", I7_LATE),
    # a run takes C2's row back from an abort and commits 9c before the abort's step 2
    ("owners_postgres", "run_retakes_c2_from_abort", ABORT_HELD),
    # a superseded run's ClickHouse INSERT lands after the abort's step 3
    ("owners_clickhouse", "takeover_without_statement_wait", I7_ABORTED),
    # a takeover unlists an owner an earlier, stopped takeover never waited out
    ("owners_clickhouse", "takeover_waits_only_replaced", I7_ABORTED),
    # a run that no longer owns the move still sends its statements
    ("owners_clickhouse", "no_owner_read", I7_ABORTED),
    # a run takes C2's row back from an abort and commits 9c before the abort's step 2
    ("owners_clickhouse", "run_retakes_c2_from_abort", ABORT_HELD),
    # a retried bucket request, signed when sent, lands after the abort's step 3
    ("owners_bucket", "bucket_request_without_expiry", I7_ABORTED),
    # a run that no longer owns the move still sends its bucket requests
    ("owners_bucket", "no_owner_read", I7_ABORTED),
    # a store that accepts expired requests goes unnoticed
    ("owners_bucket", "no_bucket_probe", I7_ABORTED),
    # a probe sent long after expiry passes on a store that tolerates skew
    ("owners_bucket", "probe_long_after_expiry", I7_ABORTED),
    # a superseded run's DROP or ADD lands after the abort's drops
    ("owners_c1", "c1_ddl_without_owner_read", C1_ABORT_LEFT),
    # run 1's late ADD shows run 2's name, so an insert lands after the last pass's read
    ("owners_c1", "reused_constraint_name", I1_LAST),
    # an abort whose DROP missed a name never drops again
    ("owners_c1", "drop_once", I5),
    # an abort sets C1 held without checking that no replica shows a name
    ("owners_c1", "abort_held_without_name_check", C1_ABORT_LEFT),
    # a lift sets C1 held after one DROP that missed a name
    ("owners_c1", "lift_drops_once", C1_LIFT_LEFT),
    # a lift waits for a replica that stopped answering
    ("owners_c1", "lift_waits_on_every_replica", I5),
    # a lift drops before its own given-up ADD is logged
    ("owners_c1", "lift_ignores_own_add", C1_LIFT_LEFT),
    # an abort waits for a replica that stopped answering
    ("owners_c1", "abort_waits_on_every_replica", I5),
    # run 2 lifts while run 1's ADD can still be logged after its DROP
    ("owners_c1", "lift_before_takeover_waits", C1_LIFT_LEFT),
)
# Timing bounds the models take as given, each needed: the start guard on the mover's
# statements after their owner read, and the per-run ClickHouse user at C1.
ASSUMPTIONS = (
    ("owners_clickhouse", "unbounded_send_gap", I7_ABORTED),
    ("owners_clickhouse", "unbounded_delete_gap", I7_FLIP),
    ("owners_c1", "unbounded_c1_ddl_gap", C1_ABORT_LEFT),
)


@pytest.mark.parametrize("name", list(MODELS))
def test_the_design_keeps_every_guarantee(name: str) -> None:
    assert_holds(MODELS[name]())


@pytest.mark.parametrize(
    ("name", "variant", "violation"),
    BROKEN + ASSUMPTIONS,
    ids=[f"{b[0]}-{b[1]}" for b in BROKEN + ASSUMPTIONS],
)
def test_each_broken_variant_breaks_its_guarantee(name: str, variant: str, violation: str) -> None:
    assert_breaks(MODELS[name](variant), violation)
