"""State model of revocations across an org move (tests/unit/_cell_move_model.py has the
protocol).

Actors: the mover from `moving` (the seal, its wait for older transactions, the seal
acknowledgement, the last pass's copy of the revocation tables, 9c); C1 process P, which
admits revocations of key k in `moving`; C2's admins and operators writing their own rows
of k. k is a subject's key of `revoked_tokens`, which both cells can hold, or one of three
org keys: X's `org_scim` key with a row left at C2 from an earlier stay, an `org_admin` key
under X's prefix that another org at C2 wrote, or an `org_scim` key under the prefix of an X
whose name holds `/`. Guarantees: a revocation C1 acknowledged is at C2 before 9c; no copy
leaves C2 accepting a token either cell's row of k refused, or refusing one no unexpired row
refused; no narrowing at C2 gives back a token a merged cutoff refused.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.unit._cell_move_model import (
    ORG_LIFT_LOST,
    REVOKED_AFTER_FLIP,
    REVOKED_FLOOR,
    REVOKED_LAPSED,
    REVOKED_MISSING,
    REVOKED_WEAKER,
    Outcome,
    Steps,
    Violation,
    assert_breaks,
    assert_holds,
    explore,
)

STRENGTH = {"": 0, "cut": 1, "out": 2}
LATER = 3  # how far past its write an operator's cutoff at a later time lies, in ticks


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
    # k's row, "" none, "cut" a cutoff or "out" outright, at C1 and at C2, each with its
    # `revoked_at` and a cutoff's `issued_before`, in ticks of real time (0 for none)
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
    # what k is: "pick" until chosen, "" a subject's key, "scim" X's `org_scim` key,
    # "admin" an `org_admin` key under X's prefix, "legacy" an `org_scim` key under the
    # prefix of an X whose name holds `/`
    org: str = "pick"
    lift_lost: bool = False  # a copy left C2's row of X's org key stronger than C1's


def _merge(s: Revoke, v: str) -> Revoke:
    """C2's row of a subject's key k once a pass copies C1's: the more restrictive of the
    unexpired rows, whose `revoked_at` keeps every token a losing cutoff refused."""
    if not (s.c1_rev and s.c1_kind):  # nothing of k to copy
        return s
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
        win, lose = sorted(rows, key=lambda r: (STRENGTH[r[0]], r[2]), reverse=True)
        kind, ib = win[0], win[2]  # outright, or the later `issued_before` of two cutoffs
        if v == "merged_keeps_winner_revoked_at":
            at = win[1]
        elif v == "merged_ignores_losing_cutoff":
            at = max(win[1], lose[1])
        else:
            at = max(win[1], lose[1], lose[2])
        if kind == "out":
            lost_ib = lose[2]
    top = max(STRENGTH[c1[0]], STRENGTH[live])
    return s._replace(
        c2_key=kind,
        c2_at=at,
        c2_ib=ib,
        lapsed=False,
        weak=s.weak or STRENGTH[kind] < top,
        strong=s.strong or STRENGTH[kind] > top,
        lost_ib=lost_ib,
    )


def _org_copy(s: Revoke, v: str) -> Revoke:
    """C2's row of org key k once a pass copies C1's: X's `org_scim` key as C1's row stands;
    an `org_admin` key merged as a subject's cutoff; another org's `org_scim` key under a
    legacy X's prefix left as C2 holds it."""
    c1 = (s.c1_kind, s.c1_at, s.c1_ib)
    c2 = (s.c2_key, s.c2_at, s.c2_ib)
    merged = max(c1, c2, key=lambda r: (STRENGTH[r[0]], r[2]))
    if s.org == "scim":
        kind, at, ib = merged if v == "org_rows_merged_from_earlier_stay" else c1
        lost = s.lift_lost or STRENGTH[kind] > STRENGTH[s.c1_kind]
        return s._replace(c2_key=kind, c2_at=at, c2_ib=ib, lift_lost=lost)
    if s.org == "admin":
        kind, at, ib = c1 if v == "org_admin_replaced_by_prefix" else merged
    else:
        kind, at, ib = c1 if v == "org_scim_replaced_for_legacy_name" else c2
    weak = (STRENGTH[kind], ib) < (STRENGTH[s.c2_key], s.c2_ib)
    return s._replace(c2_key=kind, c2_at=at, c2_ib=ib, weak=s.weak or weak)


def _pick(s: Revoke, out: Steps[Revoke]) -> None:
    out.go("k is a subject's key", s._replace(org=""))
    label = "k is X's org_scim key: C2 holds X's outright row of it from an earlier "
    label += "stay, and C1 lifted its own to a cutoff before the move"
    out.go(label, s._replace(org="scim", c2_key="out", c2_at=1, c1_kind="cut", c1_at=2, c1_ib=3))
    label = "k is an org_admin key under X's prefix: an org at C2 whose name extends "
    label += "X's by `/` removed its admin by a cutoff of k, and C1 holds no row of k"
    out.go(label, s._replace(org="admin", c2_key="cut", c2_at=1, c2_ib=2))
    label = "k is an org_scim key under the prefix of an X whose name holds `/`: a "
    label += "DNS-label org at C2 deactivated the subject k names, and C1 holds no row of k"
    out.go(label, s._replace(org="legacy", c2_key="out", c2_at=1))


def _mover(s: Revoke, v: str, out: Steps[Revoke]) -> None:
    pc = s.pc
    in_flight = s.old and s.rev in ("sent", "passed")
    if pc == "moving":
        out.go("apply 7: C1 moving -> sealed", s._replace(pc="wait"))
    elif pc == "wait" and (not in_flight or v == "seal_skips_wait"):
        out.go("apply 7: no C1 transaction older than the seal is open", s._replace(pc="ack"))
    elif pc == "ack" and (s.p_acked or s.p_gated):
        out.go("apply 7: the seal acknowledgement completes", s._replace(pc="last"))
    elif pc == "last" and v == "revocation_not_in_last_pass":
        out.go("apply 8b: the last pass leaves the revocation tables out", s._replace(pc="flip"))
    elif pc == "last":
        label = "apply 8b: the last pass copies the revocation tables"
        t = _org_copy(s, v) if s.org else _merge(s, v)
        out.go(label, t._replace(c2_rev=s.c1_rev, pc="flip"))
    elif pc == "flip":
        if s.c1_rev and not s.c2_rev:
            raise Violation(REVOKED_MISSING)
        out.go("apply 9c: the flip", s._replace(flipped=True, pc="done"))
    if not s.p_gated:
        cache = "moving" if pc == "moving" else "sealed"
        if (s.p_cache, s.p_acked) != (cache, cache == "sealed"):
            out.go(f"P reads C1 {cache}", s._replace(p_cache=cache, p_acked=cache == "sealed"))
        out.go("P loses Postgres; gated at its stale bound", s._replace(p_gated=True))


def _writers(s: Revoke, v: str, out: Steps[Revoke]) -> None:
    tick = 1 + max(s.c1_at, s.c2_at)  # a new write's `revoked_at`
    if s.c2_key == "" and not s.flipped and not s.org:
        out.go("a C2 admin revokes k for C2's orgs outright", s._replace(c2_key="out", c2_at=tick))
        label = "a C2 admin writes a cutoff on k from now on for C2's orgs"
        out.go(label, s._replace(c2_key="cut", c2_at=tick, c2_ib=tick + 1))
        label = "a C2 operator writes a cutoff on k at a later time, as --issued-before admits"
        out.go(label, s._replace(c2_key="cut", c2_at=tick, c2_ib=tick + LATER))
    if s.c2_key == "out" and not s.lapsed and s.pc not in ("flip", "done") and not s.org:
        out.go(
            "C2's outright row of k lapses at its expires_at, still stored", s._replace(lapsed=True)
        )
    if s.flipped and s.c2_key == "out" and not s.narrowed and not s.org:
        # A narrowing is refused below the row's floor, one tick past an outright row's
        # `revoked_at`.
        label = "a C2 operator narrows k to a cutoff at its floor"
        out.go(label, s._replace(c2_key="cut", c2_ib=s.c2_at + 1, narrowed=True))
    # A legacy k is another org's key, which C1 does not serve, so P admits no write of it.
    if s.rev == "" and not s.p_gated and s.p_cache == "moving" and s.org != "legacy":
        old = s.pc == "moving"
        label = "P admits an outright revocation of k (allowed in moving)"
        out.go(label, s._replace(rev="sent", old=old, c1_kind="out", c1_at=tick))
        label = "P admits a cutoff on k from now on (allowed in moving)"
        out.go(label, s._replace(rev="sent", old=old, c1_kind="cut", c1_at=tick, c1_ib=tick + 1))
    if s.rev == "sent":
        # The trigger passes a narrowing write whose snapshot reads `moving`.
        passes = s.old or v == "trigger_admits_sealed"
        label = "its UPDATE runs; the trigger reads C1's row in its snapshot"
        out.go(label, s._replace(rev="passed" if passes else "refused"))
    if s.rev == "passed":
        if s.flipped:
            raise Violation(REVOKED_AFTER_FLIP)
        out.go("it commits; acknowledged", s._replace(rev="landed", c1_rev=True))


def _check(s: Revoke) -> None:
    if s.weak:
        raise Violation(REVOKED_WEAKER)
    if s.strong:
        raise Violation(REVOKED_LAPSED)
    if s.narrowed and s.c2_ib < s.lost_ib:
        raise Violation(REVOKED_FLOOR)
    if s.lift_lost:
        raise Violation(ORG_LIFT_LOST)


def revocation_model(variant: str = "") -> Outcome:
    def steps(s: Revoke) -> Steps[Revoke]:
        out = Steps[Revoke]()
        if s.org == "pick":
            _pick(s, out)
            return out
        _mover(s, variant, out)
        _writers(s, variant, out)
        return out

    return explore(Revoke(), steps, _check, lambda s: s.pc == "done")


BROKEN = (
    # the last pass follows the seal while a revocation that read `moving` is still open
    ("seal_skips_wait", REVOKED_AFTER_FLIP),
    # the trigger passes a narrowing write in `sealed` too
    ("trigger_admits_sealed", REVOKED_AFTER_FLIP),
    # the last pass leaves the revocation tables out
    ("revocation_not_in_last_pass", REVOKED_MISSING),
    # a copy keeps the row written last, which can be the weaker one
    ("revoked_merge_by_version", REVOKED_WEAKER),
    # a copy merges with C2's lapsed outright row
    ("merge_counts_lapsed", REVOKED_LAPSED),
    # the merged row keeps the stronger row's `revoked_at`, below a later cutoff
    ("merged_keeps_winner_revoked_at", REVOKED_FLOOR),
    # the merged row takes the later `revoked_at` of the two, below a cutoff set ahead
    ("merged_ignores_losing_cutoff", REVOKED_FLOOR),
    # X's org_scim key is merged with C2's row from X's earlier stay
    ("org_rows_merged_from_earlier_stay", ORG_LIFT_LOST),
    # the pass deletes C2's org_admin rows under X's prefix
    ("org_admin_replaced_by_prefix", REVOKED_WEAKER),
    # the pass replaces org_scim keys under X's prefix whatever X's name
    ("org_scim_replaced_for_legacy_name", REVOKED_WEAKER),
)


def test_the_design_keeps_every_guarantee() -> None:
    assert_holds(revocation_model())


@pytest.mark.parametrize(("variant", "violation"), BROKEN, ids=[b[0] for b in BROKEN])
def test_each_broken_variant_breaks_its_guarantee(variant: str, violation: str) -> None:
    assert_breaks(revocation_model(variant), violation)
