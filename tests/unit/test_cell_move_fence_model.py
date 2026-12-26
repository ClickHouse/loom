"""State models of an org move's ClickHouse fence (tests/unit/_cell_move_model.py has the
protocol).

Actors: the mover from step 4 (`loom_out_<m>` reaching C1's two replicas, the settle, the
delta, the final check, the seal and its acknowledgement, step 8a's synced re-check, step
8b) and stale-cache C1 process S, which sends one kind of write a scenario: sync inserts
and waited async inserts (`fence_inserts`), a `ch.mutate_org` call, retried, resent by the
driver and answered late (`fence_mutation`), a row for a table with no constraint
(`fence_unfenced`), or X's rows in a fire-and-forget buffer it shares with other orgs
(`fence_fire_and_forget`).
Guarantee: I1.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    ADMITS_WRITES,
    I1_ACK,
    I1_FENCE,
    SERVES_READS,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

BEFORE_VERIFY = ("add_a", "add_b", "verify")
BEFORE_ACK = (*BEFORE_VERIFY, "settle", "delta", "check", "seal", "ack")
SEALED = ("ack", "8a", "8a_check", "8b", "flip", "done")
IN_FLIGHT_INSERT = ("a", "b")  # passed its start on replica A or B, not yet ended
IN_FLIGHT_CALL = ("checked", "sent", "resend")  # an attempt between its check and its answer
CALL_ENDED = ("", "reg_early", "reg_late", "done", "gone")  # no call of S in progress
ROW_ENDED = ("", "dropped", "queued", "late", "flushed")  # no row of S's read on its way
MUTATIONS = {"alter": "ALTER UPDATE", "patch": "lightweight UPDATE"}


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
    # (the driver resends after a remote close), "retry" (an attempt died and ch.py retries
    # it), "unchecked" (a retry sent without a check), then "reg_early" or "reg_late"
    # (registered before or after step 6 started), "done", "gone"
    mut: str = ""
    kind: str = ""  # its statement: "alter" or "patch"
    # a read S admitted, whose row for an `unfenced` table it sends when the read ends:
    # "admitted", "checked" (the guard passed it and counts it in flight), "sent", "resend",
    # "queued" or "late" (in the async queue before or after the acknowledgement),
    # "flushed", "dropped"
    req: str = ""
    off: str = ""  # X's rows in a fire-and-forget buffer: "queued", "flushed"
    stopped: bool = False  # S is recorded retired, so its `cell_readers` row counts as gone
    flipped: bool = False


def _after_flip(s: Fence) -> None:
    if s.flipped:
        raise Violation(I1_ACK)


def _c1(s: Fence) -> tuple[frozenset[str], bool, bool]:
    """X at C1 as a read of replica A finds it: a FINAL read applies patch parts."""
    return (s.c1_a, s.mutated, s.patched)


def _mover(s: Fence, v: str, out: Steps[Fence]) -> None:
    pc = s.pc
    if pc == "add_a":
        out.go("apply 4: the constraint reaches replica A", s._replace(con_a=True, pc="add_b"))
    elif pc == "add_b":
        out.go("apply 4: the constraint reaches replica B", s._replace(con_b=True, pc="verify"))
    elif pc == "verify":
        out.go(
            "apply 4: the constraint is verified on every replica (t_verified)",
            s._replace(pc="settle"),
        )
    elif pc == "settle":
        # The settle waits for every async entry present at t_verified, queued or flushing.
        if v == "no_settle" or (
            s.ins not in IN_FLIGHT_INSERT and s.asy not in ("q_pre", *IN_FLIGHT_INSERT)
        ):
            out.go("apply 4: the settle returns", s._replace(pc="delta"))
    elif pc == "delta":
        out.go(
            "apply 5: the delta copies replica A; step 6 starts",
            s._replace(c2=_c1(s), six=True, pc="check"),
        )
    elif pc == "check":
        if s.c2 != _c1(s):
            out.go("apply 6: the final check finds a difference; re-copied", s._replace(c2=_c1(s)))
        elif s.mut != "reg_early" or v == "final_check_ignores_mutations":
            out.go("apply 6: the final check passes", s._replace(pc="seal", rec6=_c1(s)))
    elif pc == "seal":
        out.go("apply 7: C1 moving -> sealed", s._replace(pc="ack"))
    elif pc == "ack":
        _ack(s, v, out)
    elif pc == "8a":
        if v == "no_post_ack_check":
            out.go("apply 8a skipped", s._replace(pc="8b"))
        elif v == "post_ack_check_unsynced":
            out.go("apply 8a: reads replica A unsynced", s._replace(pc="8a_check"))
        else:
            out.go(
                "apply 8a: SYSTEM SYNC REPLICA LIGHTWEIGHT on every replica",
                s._replace(
                    c1_a=s.c1_a | s.c1_b,
                    c1_b=frozenset(),
                    patched=s.patched or s.patch_b,
                    patch_b=False,
                    pc="8a_check",
                ),
            )
    elif pc == "8a_check":
        if s.mut != "reg_late":
            # A patch part's partition is named after the one it patches.
            patched = s.rec6[2] if v == "patch_part_unmapped" else s.patched
            if (s.c1_a, s.mutated, patched) != s.rec6:
                label = "apply 8a: mutations since step 6 done; what changed since then re-copied"
                out.go(label, s._replace(c2=_c1(s), pc="8b"))
            else:
                out.go(
                    "apply 8a: mutations since step 6 done; nothing changed since then",
                    s._replace(pc="8b"),
                )
    elif pc == "8b":
        if v == "no_unfenced_flush_wait" or "queued" not in (s.req, s.off):
            label = "apply 8b: entries present at the acknowledgement flushed; unfenced copied"
            out.go(label, s._replace(unf2=s.unf1, pc="flip"))
    elif pc == "flip":
        if s.c2 != (s.c1_a | s.c1_b, s.mutated, s.patched or s.patch_b) or s.unf2 != s.unf1:
            raise Violation(I1_FENCE)
        out.go("apply 9c: the flip", s._replace(flipped=True, pc="done"))


def _ack(s: Fence, v: str, out: Steps[Fence]) -> None:
    if s.s_acked:
        out.go("apply 7: S has acknowledged the seal", s._replace(pc="8a"))
    if s.stopped:
        out.go("apply 7: S is recorded retired; its row counts as gone", s._replace(pc="8a"))
    if v == "cli_not_participant":
        out.go("apply 7: the CLI never wrote a cell_readers row", s._replace(pc="8a"))
    # A gated participant counts once T has passed since its last read. T covers an attempt
    # S checked before it was gated: it starts within its client deadline of
    # `write_limit_s()` after its check and runs at most `write_limit_s()`.
    guarded = v != "unconstrained_insert_unguarded"
    mut_start = ("checked", "resend") if v != "attempt_without_client_deadline" else ()
    req_start = ("checked", "resend") if v != "guarded_insert_without_client_deadline" else ()
    in_flight = s.mut == "sent" and v != "ack_without_write_limit"
    in_flight = in_flight or s.mut in mut_start
    in_flight = in_flight or (guarded and s.req in req_start)
    sent = guarded and s.req == "sent" and v != "guarded_insert_without_write_limit"
    if s.s_gated and not (in_flight or sent):
        out.go("apply 7: S's last read is older than T", s._replace(pc="8a"))


def _stale_process(s: Fence, v: str, scenario: str, out: Steps[Fence]) -> None:
    # An insert into a table with no constraint is guarded and counted in flight as a
    # `ch.mutate_org` call is.
    guarded = v != "unconstrained_insert_unguarded"
    # S acknowledges at most the seq before the change that sealed X while a call of X it
    # sent is unanswered.
    holds = s.mut in IN_FLIGHT_CALL and v != "ack_past_seal_while_mutating"
    holds = holds or (guarded and s.req in IN_FLIGHT_CALL)
    if scenario in ("mutation", "unfenced") and not s.stopped:
        # A process is recorded retired only once no admitted call or tracked sender runs.
        ended = s.mut in CALL_ENDED if scenario == "mutation" else s.req in ROW_ENDED
        if ended or v == "row_deleted_in_flight":
            out.go(
                "S stops and is recorded retired", s._replace(stopped=True, s_gated=True, s_read="")
            )
    # A CLI that is not a participant checks X once at connect and reads no cell state.
    reads = v != "cli_not_participant"
    if reads and s.s_read:
        acked = s.s_acked or (s.s_read == "sealed" and not holds)
        then = "; then acknowledges the seal" if acked and not s.s_acked else ""
        out.go(
            f"S applies C1 {s.s_read}{then}", s._replace(s_cache=s.s_read, s_read="", s_acked=acked)
        )
    elif reads and not s.s_gated:
        cache = "sealed" if s.pc in SEALED else "moving"
        if s.s_cache != cache or (cache == "sealed" and not s.s_acked):
            # A coroutine can pass the check between the snapshot and the apply.
            early = v == "ack_before_apply" and cache == "sealed" and not holds
            then = "; acknowledges the seal" if early and not s.s_acked else ""
            label = f"S's state read takes its snapshot: C1 {cache}{then}"
            out.go(label, s._replace(s_read=cache, s_acked=s.s_acked or early))
        out.go("S loses Postgres; gated at its stale bound", s._replace(s_gated=True))
    writes = not s.s_gated and s.s_cache in ADMITS_WRITES
    if scenario == "inserts":
        _inserts(s, writes, out)
    if scenario == "mutation":
        _mutation(s, v, writes, out)
    if scenario == "unfenced":
        _unfenced(s, guarded, out)
    if scenario == "fire_and_forget":
        _fire_and_forget(s, writes, out)


def _inserts(s: Fence, writes: bool, out: Steps[Fence]) -> None:
    for r, con in (("a", s.con_a), ("b", s.con_b)):
        if s.ins == "" and writes:
            out.go(
                f"S's sync insert starts on replica {r.upper()}",
                s._replace(ins="refused" if con else r),
            )
        if s.asy in ("q_pre", "q_post"):
            out.go(
                f"the async entry flushes on replica {r.upper()}",
                s._replace(asy="refused" if con else r),
            )
    if s.asy == "" and writes:
        out.go(
            "S queues a waited async insert",
            s._replace(asy="q_pre" if s.pc in BEFORE_VERIFY else "q_post"),
        )
    if s.ins in IN_FLIGHT_INSERT:
        _after_flip(s)
        label = f"S's sync insert lands on replica {s.ins.upper()}, acknowledged"
        if s.ins == "a":
            out.go(label, s._replace(ins="landed", c1_a=s.c1_a | {"i"}))
        else:
            out.go(label, s._replace(ins="landed", c1_b=s.c1_b | {"i"}))
    if s.asy in IN_FLIGHT_INSERT:
        _after_flip(s)
        label = f"the async entry lands on replica {s.asy.upper()}, acknowledged"
        if s.asy == "a":
            out.go(label, s._replace(asy="landed", c1_a=s.c1_a | {"j"}))
        else:
            out.go(label, s._replace(asy="landed", c1_b=s.c1_b | {"j"}))
    if s.c1_b:
        out.go("replica A fetches B's part", s._replace(c1_a=s.c1_a | s.c1_b, c1_b=frozenset()))


def _mutation(s: Fence, v: str, writes: bool, out: Steps[Fence]) -> None:
    # A lightweight UPDATE writes a patch part and leaves no `system.mutations` entry.
    if s.mut == "":
        for kind, what in MUTATIONS.items():
            if writes:
                out.go(
                    f"S's {what} of X passes ch.mutate_org's check",
                    s._replace(mut="checked", kind=kind),
                )
            elif v == "mutate_org_unguarded" or (
                kind == "patch" and v == "lightweight_update_unguarded"
            ):
                out.go(
                    f"S sends its {what} of X outside ch.mutate_org",
                    s._replace(mut="checked", kind=kind),
                )
    if s.mut == "checked":
        out.go("the attempt is sent", s._replace(mut="sent"))
    if s.mut == "resend":
        out.go("the driver resends the attempt", s._replace(mut="sent"))
    if s.mut in ("sent", "unchecked"):
        _after_flip(s)
        if s.kind == "patch":
            label = "the lightweight UPDATE writes its patch part on replica"
            out.go(f"{label} A; answered", s._replace(mut="done", patched=True))
            out.go(f"{label} B; answered", s._replace(mut="done", patch_b=True))
        else:
            reg = "reg_late" if s.six else "reg_early"
            out.go("the mutation is registered and answered", s._replace(mut=reg))
        out.go("the attempt is abandoned unregistered", s._replace(mut="gone"))
        out.go("the attempt dies; ch.py retries the call", s._replace(mut="retry"))
    if s.mut == "sent":
        out.go(
            "the connection closes remotely; the driver will resend the attempt",
            s._replace(mut="resend"),
        )
    if s.patch_b:
        out.go("replica A fetches B's patch part", s._replace(patched=True, patch_b=False))
    if s.mut == "retry":
        if v == "check_once_per_call":
            out.go("the retry is sent without a check", s._replace(mut="unchecked"))
        elif writes:
            out.go("the retry's check passes", s._replace(mut="checked"))
        else:
            out.go(
                "the retry's check refuses: S lists X sealed or is gated", s._replace(mut="gone")
            )
    if s.mut in ("reg_early", "reg_late"):
        _after_flip(s)
        out.go("the mutation is done at C1", s._replace(mut="done", mutated=True))


def _unfenced(s: Fence, guarded: bool, out: Steps[Fence]) -> None:
    reads = not s.s_gated and s.s_cache in SERVES_READS
    if s.req == "" and reads:
        out.go("S admits a read of X", s._replace(req="admitted"))
    if s.req == "admitted":
        if not guarded:
            out.go("the read sends its fire-and-forget row", s._replace(req="sent"))
        elif s.s_gated or s.s_cache not in SERVES_READS:
            out.go(
                "the guard drops the read's row: S lists X sealed or is gated",
                s._replace(req="dropped"),
            )
        else:
            out.go(
                "the guard passes the read's row and counts it in flight", s._replace(req="checked")
            )
    if s.req == "checked":
        out.go("the read sends its fire-and-forget row", s._replace(req="sent"))
    if s.req == "resend":
        out.go("the driver resends the row", s._replace(req="sent"))
    if s.req == "sent":
        out.go(
            "the connection closes remotely; the driver will resend the row",
            s._replace(req="resend"),
        )
        queued = "queued" if s.pc in BEFORE_ACK else "late"
        out.go("ClickHouse answers: the row is in its async queue", s._replace(req=queued))
    if s.req in ("queued", "late"):
        _after_flip(s)
        out.go("the unfenced row flushes at C1", s._replace(req="flushed", unf1=s.unf1 | {"t"}))


def _fire_and_forget(s: Fence, writes: bool, out: Steps[Fence]) -> None:
    if s.off == "" and writes:
        out.go(
            "an X row and another org's row enter a fire-and-forget buffer, both answered",
            s._replace(off="queued"),
        )
    if s.off == "queued":
        # A `wait_for_async_insert = 0` table carries no constraint: a refused flush would
        # drop the other orgs' rows with X's and tell no caller. So the buffer flushes
        # whole, and step 8b waits for it.
        _after_flip(s)
        out.go("the buffer flushes", s._replace(off="flushed", unf1=s.unf1 | {"f"}))


def _fence_model(scenario: str, variant: str) -> Outcome:
    def steps(s: Fence) -> Steps[Fence]:
        out = Steps[Fence]()
        _mover(s, variant, out)
        _stale_process(s, variant, scenario, out)
        return out

    return explore(Fence(), steps, lambda s: None, lambda s: s.pc == "done")


def fence_inserts_model(variant: str = "") -> Outcome:
    return _fence_model("inserts", variant)


def fence_mutation_model(variant: str = "") -> Outcome:
    return _fence_model("mutation", variant)


def fence_unfenced_model(variant: str = "") -> Outcome:
    return _fence_model("unfenced", variant)


def fence_fire_and_forget_model(variant: str = "") -> Outcome:
    return _fence_model("fire_and_forget", variant)


MODELS = {
    "fence_inserts": fence_inserts_model,
    "fence_mutation": fence_mutation_model,
    "fence_unfenced": fence_unfenced_model,
    "fence_fire_and_forget": fence_fire_and_forget_model,
}

BROKEN = (
    # an async entry queued before t_verified flushes after the delta
    ("fence_inserts", "no_settle", I1_ACK),
    # a mutation registered before step 6 is done after it
    ("fence_mutation", "final_check_ignores_mutations", I1_ACK),
    # a mutation registered after step 6 changes C1 after the final check
    ("fence_mutation", "no_post_ack_check", I1_FENCE),
    # S acknowledges the seal while its mutation of X is unanswered
    ("fence_mutation", "ack_past_seal_while_mutating", I1_ACK),
    # a sent attempt outlasts T
    ("fence_mutation", "ack_without_write_limit", I1_ACK),
    # S's mutation bypasses ch.mutate_org's check
    ("fence_mutation", "mutate_org_unguarded", I1_ACK),
    # a lightweight UPDATE bypasses ch.mutate_org's check
    ("fence_mutation", "lightweight_update_unguarded", I1_ACK),
    # a patch part's partition reads as unchanged at step 8a
    ("fence_mutation", "patch_part_unmapped", I1_FENCE),
    # step 8a reads replica A before B's patch part reaches it
    ("fence_mutation", "post_ack_check_unsynced", I1_FENCE),
    # a retry is sent with no check after S was gated
    ("fence_mutation", "check_once_per_call", I1_ACK),
    # S acknowledges the seal before it applies it
    ("fence_mutation", "ack_before_apply", I1_ACK),
    # a resend starts after T has passed
    ("fence_mutation", "attempt_without_client_deadline", I1_ACK),
    # a CLI writes no cell_readers row for the acknowledgement to wait on
    ("fence_mutation", "cli_not_participant", I1_ACK),
    # S is recorded retired while its call can still send an attempt
    ("fence_mutation", "row_deleted_in_flight", I1_ACK),
    # a row queued before the acknowledgement flushes after step 8b's copy
    ("fence_unfenced", "no_unfenced_flush_wait", I1_ACK),
    # a read admitted before the seal sends its row after the acknowledgement
    ("fence_unfenced", "unconstrained_insert_unguarded", I1_ACK),
    # a sent row outlasts T
    ("fence_unfenced", "guarded_insert_without_write_limit", I1_ACK),
    # S acknowledges the seal before it applies it
    ("fence_unfenced", "ack_before_apply", I1_ACK),
    # a resent row starts after T has passed
    ("fence_unfenced", "guarded_insert_without_client_deadline", I1_ACK),
    # a CLI writes no cell_readers row for the acknowledgement to wait on
    ("fence_unfenced", "cli_not_participant", I1_ACK),
    # S is recorded retired while its read can still send its row
    ("fence_unfenced", "row_deleted_in_flight", I1_ACK),
    # the buffer of X's rows flushes after step 8b's copy
    ("fence_fire_and_forget", "no_unfenced_flush_wait", I1_ACK),
)


@pytest.mark.parametrize("name", list(MODELS))
def test_the_design_keeps_every_guarantee(name: str) -> None:
    assert_holds(MODELS[name]())


@pytest.mark.parametrize(
    ("name", "variant", "violation"), BROKEN, ids=[f"{b[0]}-{b[1]}" for b in BROKEN]
)
def test_each_broken_variant_breaks_its_guarantee(name: str, variant: str, violation: str) -> None:
    assert_breaks(MODELS[name](variant), violation)
