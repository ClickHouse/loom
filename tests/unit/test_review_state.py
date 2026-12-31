"""The folds of a decision's review records (`server.memory.domain.review_state`): the
confirmation every read serves, the attestation `loom.memory.verified_by` projects, a
repeat, an attestation no record explains, a standing mark, and the review actions a
caller may take."""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime, timedelta
from typing import get_args

import pytest

from server.erasure.domain.scopes import ERASED
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import DecisionReviewInput
from server.memory.api.models_trust import RevisionField
from server.memory.domain.lineage import LineageEdge
from server.memory.domain.review_copy import PARTICIPANT_COPY, REFUSAL_COPY
from server.memory.domain.review_state import (
    ADMIN_REQUIRED,
    AS_ADMIN,
    AS_AGENT,
    BASE_ACTIONS,
    CORRECTABLE_FIELDS,
    MINED_ORIGINS,
    NO_PARTICIPANT_EMAILS,
    NO_REVIEWER,
    NOT_PARTICIPANT,
    PERSON_REQUIRED,
    PROPOSED_REVISION_STALE,
    REDERIVING,
    REVIEW_ACTIONS,
    WRITER_REQUIRED,
    Projection,
    ReviewRecord,
    RowFacts,
    adopted,
    allowed_actions,
    attestation_agrees,
    derive_confirmation,
    edge_moves,
    expected_status,
    kept_by_another,
    next_at,
    next_second,
    own_reject,
    projection,
    reject_reason_text,
    repeat_of,
    standing_reject,
    stands_at,
    upgrade_review_id,
)

MID = "6b47c9b7-0000-4000-8000-0000000000d1"
S, S2 = "a" * 64, "b" * 64
A, B, C = "human:a@x", "human:b@x", "human:c@x"
R = "human:r@x"
P = "process:ci-bot"
EXTRACTOR = "process:cli:decisions"
T0 = datetime(2026, 11, 3, 12, 0, 0, tzinfo=UTC)

_n = 0


def rec(action: str, actor: str, sec: float, *, sha: str = S, **over: object) -> ReviewRecord:
    global _n
    _n += 1
    base: dict[str, object] = dict(
        review_id=f"r{_n:04d}",
        memory_id=MID,
        action=action,
        via="decision.review",
        actor=actor,
        at=T0 + timedelta(seconds=sec),
        participant=False,
        sha256_before=S if action == "correct" else sha,
        sha256_after=sha,
        fields=(),
    )
    base.update(over)
    return ReviewRecord(**base)  # type: ignore[arg-type]


def withdraw(of: ReviewRecord, actor: str, sec: float, *, admin: bool = False) -> ReviewRecord:
    return rec("withdraw", actor, sec, withdraws=of.review_id, fields=(AS_ADMIN,) if admin else ())


def facts(**over: object) -> RowFacts:
    base: dict[str, object] = dict(
        memory_id=MID,
        memory_type="decision",
        status="active",
        pinned=False,
        head_actor=EXTRACTOR,
        current_sha256=S,
        extractor_row=True,
    )
    base.update(over)
    return RowFacts(**base)  # type: ignore[arg-type]


def by(records: list[ReviewRecord], *, sha: str = S, head: str = EXTRACTOR) -> list[str]:
    c = derive_confirmation(records, current_sha256=sha, head_actor=head)
    return [b.actor for b in c.by]


def state(records: list[ReviewRecord], *, sha: str = S, head: str = EXTRACTOR) -> str:
    return derive_confirmation(records, current_sha256=sha, head_actor=head).state


# derive_confirmation


def test_confirmations_fold_newest_first_and_withdraws_undo_their_own() -> None:
    assert state([]) == "unconfirmed" and by([]) == []
    a = rec("confirm", A, 1)
    assert by([a]) == [A] and state([a]) == "confirmed"
    b = rec("confirm", B, 2)
    assert by([a, b]) == [B, A]
    assert by([a, b, withdraw(b, B, 3)]) == [A]
    assert state([a, withdraw(a, A, 3)]) == "unconfirmed"
    # Another person's withdraw undoes nothing.
    assert by([a, b, withdraw(a, B, 3)]) == [B, A]


def test_a_persons_withdraw_undoes_what_agents_confirmed_for_them() -> None:
    """One withdraw is enough where the person confirmed what an agent had confirmed with
    their token: they stand behind that content no more."""
    agents = rec("confirm", A, 1, fields=(AS_AGENT,))
    own = rec("confirm", A, 2)
    records = [agents, own, withdraw(own, A, 3)]
    assert state(records) == "unconfirmed" and proj(records) == Projection("", None)
    assert "withdraw" not in offered(can_write=True, records=records)[0]
    # Another person's, one of other content and a later one stand.
    others = rec("confirm", B, 1, fields=(AS_AGENT,))
    assert by([others, *records]) == [B]
    assert by([rec("confirm", A, 1, sha=S2, fields=(AS_AGENT,)), *records], sha=S2) == [A]
    assert by([*records, rec("confirm", A, 4, fields=(AS_AGENT,))]) == [A]


def test_a_confirmation_of_earlier_content_is_a_stale_review() -> None:
    c = derive_confirmation([rec("confirm", A, 1)], current_sha256=S2, head_actor=EXTRACTOR)
    assert (c.state, c.stale_review) == ("unconfirmed", True)


def test_cleared_ends_every_confirmation_of_its_content() -> None:
    records = [rec("confirm", A, 1), rec("confirm", B, 2), rec("cleared", B, 3)]
    assert state(records) == "unconfirmed"
    assert not stands_at(records, S)


def test_a_request_for_evidence_stands_until_a_person_confirms_after_it() -> None:
    a = rec("confirm", A, 1)
    ask = rec("needs_evidence", C, 2)
    assert derive_confirmation([a, ask], current_sha256=S, head_actor=EXTRACTOR).needs_evidence
    again = rec("confirm", B, 3)
    after = derive_confirmation([a, ask, again], current_sha256=S, head_actor=EXTRACTOR)
    assert not after.needs_evidence


def test_a_correction_by_the_head_writer_reads_corrected() -> None:
    fix = rec("correct", R, 1, sha=S2, fields=("outcome",))
    assert state([fix], sha=S2, head=R) == "corrected"
    c = rec("confirm", C, 2, sha=S2)
    assert (state([fix, c], sha=S2, head=R), by([fix, c], sha=S2, head=R)) == ("corrected", [C, R])
    out = [fix, c, withdraw(fix, R, 3)]
    assert (by(out, sha=S2, head=R), state(out, sha=S2, head=R)) == ([C], "confirmed")


def test_a_process_check_is_no_confirmation() -> None:
    c = derive_confirmation([rec("process_checked", P, 1)], current_sha256=S, head_actor=EXTRACTOR)
    assert (c.state, c.process_checked) == ("unconfirmed", True)


def test_an_admin_withdraw_undoes_a_reject_and_no_confirmation() -> None:
    no = rec("reject", A, 1)
    assert standing_reject([no]) == no
    assert standing_reject([no, withdraw(no, A, 2)]) is None
    assert standing_reject([no, withdraw(no, B, 2, admin=True)]) is None
    assert standing_reject([no, withdraw(no, B, 2)]) == no
    yes = rec("confirm", A, 1)
    assert by([yes, withdraw(yes, B, 2, admin=True)]) == [A]
    mark = derive_confirmation([no], current_sha256=S, head_actor=EXTRACTOR).marked_wrong
    assert mark is not None and (mark.actor, mark.at) == (A, no.at)
    assert derive_confirmation([yes], current_sha256=S, head_actor=EXTRACTOR).marked_wrong is None


# projection


def proj(records: list[ReviewRecord], *, head: str = EXTRACTOR, sha: str = S) -> Projection:
    return projection(records, current_sha256=sha, head_actor=head)


def test_the_projection_names_the_earliest_person_and_the_newest_time() -> None:
    a, b = rec("confirm", A, 1), rec("confirm", B, 2)
    assert proj([a, b]) == Projection(A, b.at)
    assert proj([a, b, withdraw(b, B, 3)]) == Projection(A, a.at)
    assert proj([a, b, withdraw(a, A, 3)]) == Projection(B, b.at)
    again = rec("confirm", A, 4)
    assert proj([a, b, again]).actor == A and proj([a, b, again]).at == again.at


def test_the_writer_is_projected_last() -> None:
    a = rec("confirm", A, 1)
    assert proj([a], head=A) == Projection(A, a.at)
    b = rec("confirm", B, 2)
    assert proj([a, b], head=A) == Projection(B, b.at)
    assert proj([a, b, withdraw(b, B, 3)], head=A) == Projection(A, a.at)
    fix = rec("correct", R, 1, sha=S2, fields=("outcome",))
    assert proj([fix], head=R, sha=S2).actor == R
    assert proj([fix, rec("confirm", C, 2, sha=S2)], head=R, sha=S2).actor == C


def test_a_person_is_projected_before_a_process() -> None:
    check, a = rec("process_checked", P, 1), rec("confirm", A, 2)
    assert proj([check, a]) == Projection(A, a.at)
    assert proj([rec("confirm", A, 1), rec("process_checked", P, 2)]).actor == A
    assert proj([check]) == Projection(P, check.at)
    assert proj([]) == Projection("", None)
    assert proj([rec("confirm", ERASED, 1)]).actor == f"human:{ERASED}"


def test_the_projection_prefers_a_persons_own_record() -> None:
    """A confirmation an agent made with a person's token projects an agent's attestation,
    which protects nothing, unless a person confirmed the content themselves."""
    agents = rec("confirm", A, 1, fields=(AS_AGENT,))
    assert proj([agents]) == Projection(A, agents.at, "agent")
    own = rec("confirm", B, 2)
    later = rec("confirm", C, 3, fields=(AS_AGENT,))
    assert proj([agents, own, later]) == Projection(B, own.at)
    assert proj([agents, own, later]).persons_own and not proj([agents]).persons_own
    # The writer's own confirmation stands before another person's that an agent made.
    assert proj([agents, own], head=B) == Projection(B, own.at)
    assert proj([own, withdraw(own, B, 4), agents]) == Projection(A, agents.at, "agent")


def test_the_columns_disagree_where_only_the_mark_differs() -> None:
    agents = rec("confirm", A, 1, fields=(AS_AGENT,))
    stored: dict[str, object] = {"verified_by": A, "verified_sha256": S, "verified_at": agents.at}
    marked, unmarked = facts(**stored, verified_via="agent"), facts(**stored)
    assert attestation_agrees(marked, [agents], proj([agents]))
    assert not attestation_agrees(unmarked, [agents], proj([agents]))
    # The record a stored attestation is adopted as says who made it.
    for row, fields in ((marked, (AS_AGENT,)), (unmarked, ())):
        (adopted_as,) = adopted([], row)
        assert adopted_as.fields == fields


# repeat_of, attestation_agrees


def test_a_repeat_is_the_actors_standing_record_of_its_kind() -> None:
    a = rec("confirm", A, 1)
    assert repeat_of([a], actor=A, current_sha256=S, mark="") == a
    assert repeat_of([a], actor=A, current_sha256=S2, mark="") is None
    assert repeat_of([a], actor=B, current_sha256=S, mark="") is None
    assert repeat_of([a, withdraw(a, A, 2)], actor=A, current_sha256=S, mark="") is None
    check = rec("process_checked", P, 1)
    assert repeat_of([check], actor=P, current_sha256=S, mark="") == check
    assert repeat_of([check], actor=A, current_sha256=S, mark="") is None


def test_an_own_confirm_over_a_marked_one_is_no_repeat() -> None:
    """The person's own confirmation protects the decision, so it is recorded beside the
    one an agent made with their token; the agent's next one repeats either."""
    agents = rec("confirm", A, 1, fields=(AS_AGENT,))
    assert repeat_of([agents], actor=A, current_sha256=S, mark="") is None
    assert repeat_of([agents], actor=A, current_sha256=S, mark="agent") == agents
    own = rec("confirm", A, 2)
    for mark in ("", "agent"):
        assert repeat_of([agents, own], actor=A, current_sha256=S, mark=mark) == own
    assert "confirm" in offered(can_write=True, records=[agents])[0]
    assert "confirm" not in offered(can_write=True, records=[agents, own])[0]


def test_the_columns_agree_at_the_projections_second_or_after_every_record() -> None:
    a = rec("confirm", A, 1.4)
    p = proj([a])
    at = a.at.replace(microsecond=0)
    attested = facts(verified_by=A, verified_sha256=S, verified_at=at)
    assert attestation_agrees(attested, [a], p)
    older = facts(verified_by=A, verified_sha256=S, verified_at=at - timedelta(seconds=1))
    assert not attestation_agrees(older, [a], p)
    newer = facts(verified_by=A, verified_sha256=S, verified_at=at + timedelta(seconds=5))
    assert attestation_agrees(newer, [a], p)
    assert not attestation_agrees(facts(verified_by=B, verified_sha256=S, verified_at=at), [a], p)
    # A stale attestation and nothing standing agree.
    stale = facts(verified_by=A, verified_sha256=S2, verified_at=at)
    assert attestation_agrees(stale, [], proj([]))


def test_columns_behind_a_withdraw_disagree() -> None:
    a, b = rec("confirm", A, 1), rec("confirm", B, 2)
    w = withdraw(b, B, 3)
    p = proj([a, b, w])
    stale = facts(verified_by=A, verified_sha256=S, verified_at=b.at.replace(microsecond=0))
    assert not attestation_agrees(stale, [a, b, w], p)
    same_second = facts(verified_by=A, verified_sha256=S, verified_at=w.at.replace(microsecond=0))
    assert not attestation_agrees(same_second, [a, b, w], p)
    # B's repeat moved the time and left A's name: it goes with B's withdraw.
    repeated = facts(verified_by=A, verified_sha256=S, verified_at=T0 + timedelta(seconds=5))
    assert attestation_agrees(repeated, [a, b], proj([a, b]))
    late = [a, b, withdraw(b, B, 6)]
    assert not attestation_agrees(repeated, late, proj(late))


def test_a_withdraw_of_another_texts_confirmation_keeps_the_time_of_a_repeat() -> None:
    """Only who confirmed the current text can have repeated its attestation."""
    earlier, own = rec("confirm", B, 1, sha=S2), rec("confirm", A, 2)
    repeated = facts(verified_by=A, verified_sha256=S, verified_at=T0 + timedelta(seconds=5))
    records = [earlier, own, withdraw(earlier, B, 6)]
    assert attestation_agrees(repeated, records, proj(records))


def test_no_agents_record_takes_back_the_time_of_a_persons_repeat() -> None:
    own = rec("confirm", A, 1)
    repeated = facts(verified_by=A, verified_sha256=S, verified_at=T0 + timedelta(seconds=5))
    for later in (rec("process_checked", P, 6), rec("confirm", B, 6, fields=(AS_AGENT,))):
        assert attestation_agrees(repeated, [own, later], proj([own, later]))
    others = rec("confirm", B, 6)
    assert not attestation_agrees(repeated, [own, others], proj([own, others]))
    # An attestation only an agent gave keeps no time against a later record.
    agents = rec("confirm", A, 1, fields=(AS_AGENT,))
    check = rec("process_checked", P, 6)
    marked = facts(
        verified_by=A,
        verified_sha256=S,
        verified_at=T0 + timedelta(seconds=5),
        verified_via="agent",
    )
    assert not attestation_agrees(marked, [agents, check], proj([agents, check]))


# adopted


def test_an_attestation_without_records_is_adopted_as_an_upgrade_record() -> None:
    at = T0 + timedelta(seconds=5)
    row = facts(verified_by="human:Ana@x", verified_sha256=S, verified_at=at)
    (up,) = adopted([], row)
    assert (up.action, up.actor, up.via, up.at, up.fields) == (
        "confirm",
        "human:ana@x",
        "upgrade",
        at,
        (),
    )
    assert up.review_id == upgrade_review_id(MID, S, "human:ana@x", at)
    assert state([up]) == "confirmed"
    (check,) = adopted([], facts(verified_by=P, verified_sha256=S, verified_at=at))
    assert check.action == "process_checked"
    assert adopted([], facts(verified_by=A, verified_sha256=S2, verified_at=at)) == []
    a = rec("confirm", A, 1)
    assert adopted([a], facts(verified_by=A, verified_sha256=S, verified_at=a.at)) == [a]


def test_an_attestation_newer_than_every_record_is_adopted_once() -> None:
    a = rec("confirm", A, 0.4)
    later = facts(verified_by=B, verified_sha256=S, verified_at=T0 + timedelta(seconds=2))
    got = adopted([a], later)
    assert len(got) == 2 and got[-1].actor == B and by(got) == [B, A]
    same_second = facts(verified_by=B, verified_sha256=S, verified_at=T0)
    assert adopted([a], same_second) == [a]
    b = rec("confirm", B, 1)
    assert adopted([a, b], later) == [a, b]
    check = facts(verified_by=P, verified_sha256=S, verified_at=T0 + timedelta(seconds=2))
    assert [r.action for r in adopted([a], check)] == ["confirm", "process_checked"]
    revoked = facts(verified_by="", verified_sha256="", verified_at=None)
    assert by(adopted([a], revoked)) == [A]


def test_an_erased_projected_confirmer_is_the_records_erased_actor() -> None:
    """The projection names an erased confirmer `human:<erased>` while the records hold
    `<erased>`: another person's repeat, which moves `verified_at` past every record,
    adopts no confirmer that does not exist."""
    erased = rec("confirm", ERASED, 1)
    b = rec("confirm", B, 2)
    proj = projection([erased, b], current_sha256=S, head_actor=EXTRACTOR)
    assert proj.actor == "human:" + ERASED
    repeated = facts(
        verified_by=proj.actor, verified_sha256=S, verified_at=T0 + timedelta(seconds=3)
    )
    folded = adopted([erased, b], repeated)
    assert folded == [erased, b] and by(folded) == [B, ERASED]
    assert attestation_agrees(repeated, folded, proj)
    # An erased process check keeps its kind: a person's record by `<erased>` explains none.
    check = rec("process_checked", ERASED, 1)
    later = T0 + timedelta(seconds=3)
    checked = facts(verified_by="process:" + ERASED, verified_sha256=S, verified_at=later)
    assert adopted([check], checked) == [check]
    (person,) = adopted(
        [], facts(verified_by="human:" + ERASED, verified_sha256=S, verified_at=later)
    )
    assert (person.action, person.actor) == ("confirm", ERASED)
    unexplained = adopted([erased], checked)
    assert [(r.action, r.actor) for r in unexplained] == [
        ("confirm", ERASED),
        ("process_checked", ERASED),
    ]


def test_a_repeat_by_a_person_since_erased_reads_beside_their_erased_record() -> None:
    """A user erasure scrubs records, not `verified_by` (a known gap): A's repeat moved
    `verified_at` past A's record before the scrub, and the fold cannot tell it from B's
    attestation by a rollback build after A's erasure, which it must adopt. Scrubbing
    `verified_by` with the records ends the double count."""
    scrubbed = rec("confirm", ERASED, 0.4)
    later = T0 + timedelta(minutes=5)
    repeated = facts(verified_by=A, verified_sha256=S, verified_at=later)
    assert by(adopted([scrubbed], repeated)) == [A, ERASED]
    rollback = facts(verified_by=B, verified_sha256=S, verified_at=later)
    assert by(adopted([scrubbed], rollback)) == [B, ERASED]
    # Scrubbed with the records, the attestation names the records' `<erased>`.
    scrubbed_too = facts(verified_by="human:" + ERASED, verified_sha256=S, verified_at=later)
    assert by(adopted([scrubbed], scrubbed_too)) == [ERASED]


def test_upgrade_ids_differ_by_attestation_time() -> None:
    one = upgrade_review_id(MID, S, A, T0)
    assert one != upgrade_review_id(MID, S, A, T0 + timedelta(seconds=1))
    assert one == upgrade_review_id(MID, S, A, T0)


@pytest.mark.parametrize("newest_ms", [0, 5])
def test_next_at_is_after_the_newest_record(newest_ms: int) -> None:
    now = T0 + timedelta(microseconds=1500)
    newest = T0 + timedelta(milliseconds=newest_ms)
    got = next_at(now, newest)
    assert got > newest
    assert got == (
        now.replace(microsecond=1000) if newest_ms == 0 else newest + timedelta(milliseconds=1)
    )


def test_next_second_is_a_whole_second_after_the_newest_record() -> None:
    newest = T0 + timedelta(milliseconds=227)
    # Within the newest record's second: the next whole second.
    assert next_second(T0 + timedelta(milliseconds=500), newest) == T0 + timedelta(seconds=1)
    # A later second: that second.
    later = T0 + timedelta(seconds=4, milliseconds=10)
    assert next_second(later, newest) == T0 + timedelta(seconds=4)


# Which review actions a caller may take (decision.review)


def offered(
    *,
    caller: str = A,
    can_write: bool = False,
    is_admin: bool = False,
    participant: bool = False,
    emails: bool = True,
    origin: str = "meeting",
    records: list[ReviewRecord] | None = None,
    proposed: bool = False,
    stale: bool = False,
    **row: object,
) -> tuple[list[str], dict[str, str]]:
    return allowed_actions(
        can_write=can_write,
        is_admin=is_admin,
        caller=caller,
        caller_participant=participant,
        item_has_participants=emails,
        origin=origin,
        row=facts(**row),
        records=records or [],
        proposed=proposed,
        stale=stale,
    )


def test_a_writer_confirms_corrects_and_marks_wrong_and_withdraws_once_confirmed() -> None:
    assert offered(can_write=True) == (["confirm", "correct", "reject"], {})
    mine = rec("confirm", A, 1)
    assert offered(can_write=True, records=[mine]) == (["correct", "reject", "withdraw"], {})
    # Confirmed at an earlier content: confirm again at this one, or withdraw.
    assert offered(can_write=True, records=[mine], current_sha256=S2) == (
        ["confirm", "correct", "reject", "withdraw"],
        {},
    )


def test_a_viewer_who_took_part_confirms_a_mined_decision_and_no_more() -> None:
    refused = {"correct": WRITER_REQUIRED, "reject": WRITER_REQUIRED}
    for origin in MINED_ORIGINS:
        assert offered(participant=True, origin=origin) == (["confirm"], refused), origin


def test_a_viewer_is_told_why_they_may_not_review() -> None:
    edits = {"correct": WRITER_REQUIRED, "reject": WRITER_REQUIRED}
    assert offered() == ([], {"confirm": NOT_PARTICIPANT, **edits})
    assert offered(emails=False) == ([], {"confirm": NO_PARTICIPANT_EMAILS, **edits})
    # A participant flag a read never sets for a recorded decision changes nothing.
    assert offered(origin="recorded", participant=True) == (
        [],
        {"confirm": WRITER_REQUIRED, **edits},
    )


def test_every_action_waits_while_the_remaining_sources_state_the_decision_again() -> None:
    """A version being stated again from its remaining sources holds no text to review:
    no caller, writer, admin or participant, may take any action on it until it ends."""
    for caller, proposed in itertools.product((A, P, ""), (False, True)):
        shown = REVIEW_ACTIONS if proposed else BASE_ACTIONS
        assert offered(
            caller=caller,
            can_write=True,
            is_admin=True,
            participant=True,
            proposed=proposed,
            rederiving=True,
        ) == ([], dict.fromkeys(shown, REDERIVING))


def test_every_action_is_refused_on_a_decision_no_one_its_item_admits_may_review() -> None:
    """A per-item decision no person its item's list admits may review takes no action
    from anyone, and each refusal names that reason, whatever the caller's grants."""
    for caller, proposed in itertools.product((A, P, ""), (False, True)):
        shown = REVIEW_ACTIONS if proposed else BASE_ACTIONS
        assert offered(
            caller=caller,
            can_write=True,
            is_admin=True,
            participant=True,
            proposed=proposed,
            no_reviewer=True,
        ) == ([], dict.fromkeys(shown, NO_REVIEWER))


def test_a_writer_accepts_or_declines_a_pending_revision_and_a_stale_one_only_declines() -> None:
    assert offered(can_write=True, proposed=True) == (
        ["confirm", "correct", "reject", "accept", "decline"],
        {},
    )
    assert offered(can_write=True, proposed=True, stale=True) == (
        ["confirm", "correct", "reject", "decline"],
        {"accept": PROPOSED_REVISION_STALE},
    )
    refused = dict.fromkeys(("correct", "reject", "accept", "decline"), WRITER_REQUIRED)
    assert offered(participant=True, proposed=True) == (["confirm"], refused)
    # A decision marked wrong takes neither, and below writer the refusal still says so.
    assert offered(can_write=True, proposed=True, status="rejected") == ([], {})
    decide = dict.fromkeys(("accept", "decline"), WRITER_REQUIRED)
    assert offered(participant=True, proposed=True, stale=True, status="rejected") == ([], decide)
    assert offered(caller=P, can_write=True, proposed=True, status="rejected") == (
        [],
        dict.fromkeys(("withdraw", "accept", "decline"), PERSON_REQUIRED),
    )
    # No revision: neither is shown.
    assert "accept" not in str(offered(can_write=True))


def test_a_process_checks_as_a_writer_and_never_edits_marks_or_withdraws() -> None:
    person_only = dict.fromkeys(("correct", "reject", "withdraw"), PERSON_REQUIRED)
    assert offered(caller=P, can_write=True) == (["confirm"], person_only)
    assert offered(caller=P, participant=True) == ([], {"confirm": WRITER_REQUIRED, **person_only})
    checked = rec("process_checked", P, 1)
    # A process's repeat takes the repeat path; its check is no person's confirmation.
    assert offered(caller=P, can_write=True, records=[checked]) == (["confirm"], person_only)


def test_marking_wrong_what_another_person_stands_behind_needs_an_admin() -> None:
    confirmed_by_b = [rec("confirm", B, 1)]
    refused = (["confirm", "correct"], {"reject": ADMIN_REQUIRED})
    assert offered(can_write=True, records=confirmed_by_b) == refused
    assert offered(can_write=True, is_admin=True, records=confirmed_by_b)[0] == [
        "confirm",
        "correct",
        "reject",
    ]
    assert offered(can_write=True, pinned=True) == refused
    assert offered(can_write=True, head_actor=B, extractor_row=False) == refused
    # The caller's own edit, and a confirmation of earlier content, keep no one else behind it.
    assert offered(can_write=True, head_actor=A, extractor_row=False)[1] == {}
    assert offered(can_write=True, records=[rec("confirm", B, 1, sha=S2)])[1] == {}


def test_a_rejected_decision_is_reopened_by_its_rejecter_or_an_admin_alone() -> None:
    mark = rec("reject", A, 1)
    assert offered(can_write=True, status="rejected", records=[mark]) == (["withdraw"], {})
    assert offered(caller=B, can_write=True, status="rejected", records=[mark]) == ([], {})
    assert offered(caller=B, is_admin=True, status="rejected", records=[mark]) == (["withdraw"], {})
    # No record says who rejected it (memory.reject before decision reviews): admins only.
    assert offered(can_write=True, status="rejected") == ([], {})
    assert offered(is_admin=True, status="rejected") == (["withdraw"], {})
    erased = rec("reject", ERASED, 1)
    assert offered(is_admin=True, status="rejected", records=[erased]) == (["withdraw"], {})
    assert offered(caller=P, can_write=True, status="rejected") == (
        [],
        {"withdraw": PERSON_REQUIRED},
    )


def test_a_call_with_no_actor_is_refused_every_action() -> None:
    every = dict.fromkeys(("confirm", "correct", "reject", "withdraw"), PERSON_REQUIRED)
    assert offered(caller="", can_write=True) == ([], every)


def test_another_persons_confirmation_is_not_the_callers_to_withdraw() -> None:
    assert offered(can_write=True, is_admin=True, records=[rec("confirm", B, 1)]) == (
        ["confirm", "correct", "reject"],
        {},
    )


def test_a_mark_standing_on_an_active_decision_is_its_maker_s_to_withdraw() -> None:
    """A person's edit after a mark sets a namespace's own decision active and leaves the
    mark standing (`expected_status`): its maker is offered the withdraw that takes it
    back, and another writer is not. Fails when a mark's withdraw is offered on a rejected
    decision alone."""
    mark = rec("reject", A, 1)
    edited = {"head_actor": B, "extractor_row": False, "updated_at": T0 + timedelta(minutes=5)}
    assert "withdraw" in offered(can_write=True, records=[mark], **edited)[0]
    assert "withdraw" not in offered(caller=C, can_write=True, records=[mark], **edited)[0]


def test_no_actions_on_a_row_that_is_no_decision() -> None:
    assert offered(can_write=True, memory_type="semantic") == ([], {})


def _every_offer() -> list[tuple[list[str], dict[str, str]]]:
    """allowed_actions over every caller kind, role, participant flag, item, origin, status,
    record set, proposed revision, re-derivation and no-reviewer state a read meets."""
    out = []
    for (
        can_write,
        is_admin,
        caller,
        participant,
        emails,
        origin,
        status,
        records,
        (proposed, stale),
        rederiving,
        no_reviewer,
    ) in itertools.product(
        (False, True),
        (False, True),
        (A, P, ""),
        (False, True),
        (False, True),
        ("meeting", "chat", "email", "document", "recorded"),
        ("active", "rejected"),
        (
            [],
            [rec("confirm", A, 1)],
            [rec("confirm", B, 1)],
            [rec("process_checked", P, 1)],
            [rec("reject", B, 1)],
        ),
        ((False, False), (True, False), (True, True)),
        (False, True),
        (False, True),
    ):
        out.append(
            offered(
                caller=caller,
                can_write=can_write,
                is_admin=is_admin,
                participant=participant,
                emails=emails,
                origin=origin,
                records=records,
                status=status,
                proposed=proposed,
                stale=stale,
                rederiving=rederiving,
                no_reviewer=no_reviewer,
            )
        )
    return out


def test_only_actions_the_op_takes_are_offered_and_every_refusal_has_its_sentence() -> None:
    """Fails when allowed_actions offers or refuses an action decision.review refuses at
    request validation, when a pair it returns has no sentence, or when REFUSAL_COPY keeps
    a sentence for a pair nothing returns (other than a refusal of a call with no person
    behind it, which the op makes for each action)."""
    takes = set(get_args(DecisionReviewInput.model_fields["action"].annotation))
    assert takes == {"confirm", "correct", "reject", "withdraw", "accept", "decline"}
    pairs = set()
    for actions, refusals in _every_offer():
        assert set(actions) | set(refusals) <= takes
        assert not set(actions) & set(refusals)
        pairs |= set(refusals.items())
    assert set(REFUSAL_COPY) == pairs | {(a, PERSON_REQUIRED) for a in takes}
    assert set(PARTICIPANT_COPY) <= set(REFUSAL_COPY)


# The mark: own_reject, expected_status, kept_by_another, edge_moves


def test_own_reject_is_the_standing_mark_when_the_caller_made_it() -> None:
    mark = rec("reject", A, 1)
    assert own_reject([mark], A) == mark
    assert own_reject([mark], B) is None
    assert own_reject([mark, withdraw(mark, A, 2)], A) is None
    assert own_reject([mark, withdraw(mark, B, 2, admin=True)], A) is None


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def test_a_standing_mark_asks_rejected_only_of_an_older_head_at_its_content() -> None:
    mark = rec("reject", A, 1.4)
    recorded = {"extractor_row": False, "head_actor": B}
    assert expected_status([mark], facts(updated_at=at(0), **recorded)) == "rejected"
    # A write in the mark's second, or after it, wins.
    assert expected_status([mark], facts(updated_at=at(1), **recorded)) is None
    assert expected_status([mark], facts(updated_at=at(2), **recorded)) is None
    # A mark of other content than the head holds asks nothing.
    other = rec("reject", A, 1.4, sha=S2)
    assert expected_status([other], facts(updated_at=at(0), **recorded)) is None
    assert expected_status([], facts(updated_at=at(0), **recorded)) is None


def test_a_withdrawn_mark_or_an_admin_reopen_asks_active_of_an_older_head() -> None:
    mark = rec("reject", A, 1)
    rejected = {"status": "rejected", "updated_at": at(0)}
    assert expected_status([mark, withdraw(mark, A, 3)], facts(**rejected)) == "active"
    reopen = rec("withdraw", B, 3, withdraws="", fields=(AS_ADMIN,))
    assert expected_status([reopen], facts(**rejected)) == "active"
    # Another person's withdraw without the admin flag undoes nothing.
    assert expected_status([rec("withdraw", B, 3, withdraws="")], facts(**rejected)) is None
    assert (
        expected_status([mark, withdraw(mark, A, 3)], facts(status="rejected", updated_at=at(5)))
        is None
    )


def test_a_withdraw_in_its_marks_second_asks_active_of_that_marks_own_rejection() -> None:
    mark = rec("reject", A, 1.2)
    undo = withdraw(mark, A, 1.9)
    own = {"status": "rejected", "updated_at": at(1.4)}
    marked = facts(rejection_reason=reject_reason_text(mark.review_id), **own)
    assert expected_status([mark, undo], marked) == "active"
    # Another rejection in that second, or the mark's text written after it, wins.
    assert expected_status([mark, undo], facts(rejection_reason="duplicate", **own)) is None
    later = facts(status="rejected", updated_at=at(2), rejection_reason=marked.rejection_reason)
    assert expected_status([mark, undo], later) is None
    # An admin's reopen of a rejection no record explains names no mark.
    reopen = rec("withdraw", B, 1.9, withdraws="", fields=(AS_ADMIN,))
    assert expected_status([reopen], facts(rejection_reason=reject_reason_text(""), **own)) is None


def test_a_standing_mark_beats_a_later_re_mine_of_an_extractor_row() -> None:
    mark = rec("reject", A, 1)
    remined = {"updated_at": at(300), "current_sha256": S2}
    for head in ("worker:knowledge-source-sync", EXTRACTOR):
        assert expected_status([mark], facts(head_actor=head, **remined)) == "rejected", head
    # A person's Revise wins; so does any write over a recorded decision.
    assert expected_status([mark], facts(head_actor=B, **remined)) is None
    assert expected_status([mark], facts(extractor_row=False, **remined)) is None
    assert expected_status([mark, withdraw(mark, A, 2)], facts(**remined)) is None


def test_kept_by_another_is_another_persons_confirmation_edit_or_a_pin() -> None:
    assert kept_by_another(facts(), [rec("confirm", B, 1)], A)
    assert kept_by_another(facts(), [rec("correct", B, 1)], A)
    assert not kept_by_another(facts(), [rec("confirm", A, 1)], A)
    assert not kept_by_another(facts(), [rec("process_checked", P, 1)], A)
    assert kept_by_another(facts(pinned=True), [], A)
    assert kept_by_another(facts(head_actor=B), [], A)
    assert not kept_by_another(facts(head_actor=A), [], A)


def edge(state: str, cause: str = "", memory_id: str = MID) -> LineageEdge:
    return LineageEdge(
        org="o",
        key=("ns", "loom-decisions", "-", "-", "decision:redis"),
        doc_namespace="ns",
        source_uri=f"zoom://{state}-{cause}-{memory_id[-2:]}",
        memory_id=memory_id,
        section="",
        doc_revision=1,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause=cause,
        kept_by="",
        pass_id="p",
    )


def test_a_mark_refuses_live_and_kept_edges_and_never_one_with_a_privacy_cause() -> None:
    clean, kept = edge("live"), edge("kept", "deleted")
    others = [edge("retired"), edge("live", "erasure"), edge("kept", "retention")]
    earlier = edge("live", memory_id="6b47c9b7-0000-4000-8000-0000000000e2")
    mark = rec("reject", A, 1)
    assert edge_moves(facts(status="rejected"), mark, [clean, kept, *others, earlier]) == (
        "refused",
        [clean, kept],
    )
    refused, erased = edge("refused"), edge("refused", "erasure")
    assert edge_moves(facts(), None, [refused, erased]) == ("live", [refused])
    assert edge_moves(facts(), mark, [clean, refused]) == ("", [])
    assert edge_moves(facts(status="rejected"), None, [clean, refused]) == ("", [])
    for cause in PRIVACY_CAUSES:
        assert edge_moves(facts(status="rejected"), mark, [edge("live", cause)]) == ("", [])
        assert edge_moves(facts(), None, [edge("refused", cause)]) == ("", [])


def test_unconfirmed_kind_names_a_discussion_decision_no_person_stands_behind() -> None:
    from server.memory.domain.review_state import unconfirmed_kind

    for origin in MINED_ORIGINS:
        assert unconfirmed_kind(origin, "unconfirmed") == origin
    for origin, state in (
        ("meeting", "confirmed"),
        ("chat", "corrected"),
        ("email", "confirmed"),
        ("recorded", "unconfirmed"),
        ("", ""),
    ):
        assert unconfirmed_kind(origin, state) == "", (origin, state)


def test_a_decision_names_its_review_kinds_in_their_order() -> None:
    from server.memory.domain.review_state import REVIEW_KINDS, row_kinds

    every = dict(unconfirmed=True, lead=True, proposed=True)
    assert (
        row_kinds(**every, owner_inactive=True, owner_unadmitted=True, returned=True)
        == REVIEW_KINDS
    )
    assert REVIEW_KINDS[-1] == "owner_unadmitted"
    assert row_kinds(
        unconfirmed=True, lead=False, proposed=False, owner_inactive=False, owner_unadmitted=False
    ) == ("unconfirmed",)
    assert row_kinds(
        unconfirmed=False, lead=True, proposed=False, owner_inactive=True, owner_unadmitted=False
    ) == ("people_lead", "owner_inactive")
    assert row_kinds(
        unconfirmed=False, lead=False, proposed=False, owner_inactive=False, owner_unadmitted=True
    ) == ("owner_unadmitted",)
    assert (
        row_kinds(
            unconfirmed=False,
            lead=False,
            proposed=False,
            owner_inactive=False,
            owner_unadmitted=False,
        )
        == ()
    )


def test_an_owner_or_decision_maker_no_person_confirmed_is_a_lead() -> None:
    from server.memory.domain.decision_people import People, PersonRef
    from server.memory.domain.review_state import people_lead

    ann = PersonRef("Ann")
    assert people_lead(People(owner=ann, owner_basis="field"))
    assert people_lead(People(decision_maker=ann, decision_maker_basis="asserted"))
    for basis in ("reviewed", "stated"):
        assert not people_lead(People(owner=ann, owner_basis=basis))  # type: ignore[arg-type]
    # A due date alone names no person to check.
    assert not people_lead(People(due=date(2027, 1, 1), due_basis="field"))
    assert not people_lead(None)


def test_a_revision_names_the_fields_it_changes_as_display_text() -> None:
    from server.memory.domain.review_state import revision_changes

    current = {
        "outcome": "Ship on Monday",
        "reasoning": "Ready",
        "alternatives": ["Wait"],
        "owner": "Ann",
        "decision_maker": "w",
    }
    proposed = {
        "outcome": "Ship on Friday",
        "reasoning": "Ready",
        "alternatives": ["Wait", "Cancel"],
        "owner": "Ben",
        "due": "2027-01-15",
        "decision_maker": "w",
    }
    assert revision_changes(current, proposed, writer_agent="w") == [
        ("outcome", "Ship on Monday", "Ship on Friday"),
        ("alternatives", "Wait", "Wait; Cancel"),
        ("owner", "Ann", "Ben"),
        ("due", "", "2027-01-15"),
    ]
    assert revision_changes(current, current, writer_agent="w") == []


def test_a_revision_reads_stored_alternatives_as_the_list_it_proposes() -> None:
    """Fails when the stored record's alternatives, one per line, read as none against a
    proposal's list: an unchanged list would be served as a change, and one the proposal
    drops as none."""
    from server.memory.domain.review_state import revision_changes

    current = {"outcome": "Ship on Monday", "alternatives": "Wait\nCancel"}

    def changes(alternatives: list[str]) -> list[tuple[str, str, str]]:
        proposed = {"outcome": "Ship on Monday", "alternatives": alternatives}
        return revision_changes(current, proposed, writer_agent="w")

    assert changes(["Wait", "Cancel"]) == []
    assert changes(["Wait"]) == [("alternatives", "Wait; Cancel", "Wait")]
    assert changes([]) == [("alternatives", "Wait; Cancel", "")]


def test_a_revision_names_the_fields_a_correction_changes() -> None:
    """Fails when the wire's field names and the fields a revision is compared over drift
    apart as a correctable field is added."""
    assert get_args(RevisionField) == CORRECTABLE_FIELDS
