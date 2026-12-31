"""When a source's re-derivation starts a lap, what a cancel and a resume do to it, which
items are behind, and how far its failure and retry lists grow. A defect these fail on:
a lap started by the profile version alone (so a build applying a new class derives
nothing, or an empty class starts a lap), a class another build applies compared, a
later build's lap walked or ended by a build that does not apply all its classes, a
cancel of an older lap applied, a resume that never tries again what the lap gave up
on, a state that grows without bound, a failed pass kept once a write moved its item or
no derive of it waits, an item counted unprocessed twice, an idle source's past its
bounds included, or an org's alias row that reads a flag as a time or holds an item's
address; a check for items a build that derives from the stored text derived that runs
before the gate or more than once an hour, or that reads again what a lap's end or its
last read covered, or nothing a state that build wrote leaves."""

from __future__ import annotations

from typing import NamedTuple

from server.knowledge.domain.item_derive import (
    BUSY,
    FAILURES_KEPT,
    MAX_ATTEMPTS,
    REPAIR_EVERY_S,
    RETRY_KEPT,
    TEXT_CHECK_MARGIN_S,
    AliasOrgRow,
    Control,
    DeriveState,
    Phase,
    behind,
    due,
    repair_due,
    text_check_due,
    text_check_from,
    wire_state,
)
from server.knowledge.domain.source_profile import (
    FACETS_CLASS,
    SERVED_TEXT,
    TEXT_CLASS,
    SourceProfile,
    class_digests,
    digest_text,
)

NOW = 1_800_000_000.0
LINKS = {"links": "a1"}
SID = "src-1"


class _Rec(NamedTuple):
    state: str
    revision: int
    profile_digest: str


def _idle(version: int = 1, wanted: dict[str, str] | None = None) -> DeriveState:
    return DeriveState(SID, profile_version=version, target_digest=digest_text(wanted or LINKS))


def test_apply_starts_a_backfill_lap() -> None:
    state = _idle()
    state.cursor, state.done, state.unprocessed = "kb://b", 7, {"too_large": 1}
    st, work, started = due(state, None, 2, LINKS, NOW)
    assert (st.phase, work, started) == (Phase.BACKFILL, True, True)
    assert (st.cursor, st.done, st.unprocessed) == ("", 0, {})
    assert (st.profile_version, st.target_digest, st.started_at) == (2, "links=a1", NOW)
    assert state.phase is Phase.IDLE and state.cursor == "kb://b"  # the input is not changed


def test_new_class_starts_a_catch_up() -> None:
    wanted = {**LINKS, "facets": "f1"}
    st, work, started = due(_idle(), None, 1, wanted, NOW)
    assert (st.phase, work, started) == (Phase.CATCH_UP, True, True)
    assert st.target_digest == "facets=f1;links=a1"


def test_a_state_never_written_starts_a_catch_up() -> None:
    st, work, _ = due(DeriveState.of({}, SID), None, 0, LINKS, NOW)
    assert (st.phase, work) == (Phase.CATCH_UP, True)


def test_class_without_rules_starts_no_lap() -> None:
    wanted = {**LINKS, "facets": ""}
    st, work, started = due(_idle(), None, 1, wanted, NOW)
    assert (st.phase, work, started) == (Phase.IDLE, False, False)
    assert not behind(_Rec("current", 3, "links=a1"), 3, wanted)
    # A record still holding a part of a class with no rule is behind.
    assert behind(_Rec("current", 3, "facets=f0;links=a1"), 3, wanted)


def test_a_profile_without_facets_starts_no_lap_and_one_facet_rule_does() -> None:
    """A build without facets wrote the records and the lap's target; this build applies
    the `facets` class too."""
    before = ("links", "extractors", "keys")
    now = (*before, FACETS_CLASS)
    links = {"links": [{"id": "f", "field": "f", "relation": "r"}]}
    plain = SourceProfile.model_validate(links)
    was = class_digests(plain, before)
    rec = _Rec("current", 3, digest_text(was))
    st, work, started = due(_idle(wanted=was), None, 1, class_digests(plain, now), NOW)
    assert (st.phase, work, started) == (Phase.IDLE, False, False)
    assert not behind(rec, 3, class_digests(plain, now))
    rule = {"id": "t", "field": "team", "type": "keyword", "rule": {"kind": "field", "path": "t"}}
    faceted = class_digests(SourceProfile.model_validate({**links, "facets": [rule]}), now)
    st, work, started = due(_idle(wanted=was), None, 1, faceted, NOW)
    assert (st.phase, work, started) == (Phase.CATCH_UP, True, True)
    assert behind(rec, 3, faceted)


def test_older_build_ignores_unknown_classes() -> None:
    assert not behind(_Rec("current", 3, "keys=k1;links=a1"), 3, LINKS)


def test_a_later_builds_lap_is_neither_walked_nor_ended_by_an_earlier_build() -> None:
    """A lap a build that applies a `later` class started targets a `later` part: a build
    without it gives it no page work and changes nothing of it, so it never passes over
    the items behind on `later` alone nor ends the lap at that target. A later apply
    starts a lap of this build's own, so a lap left by a rollback never stays."""
    later = {**LINKS, "later": "f1"}
    caught_up = due(_idle(), None, 1, later, NOW).state
    backfill = due(_idle(), None, 2, later, NOW).state
    for lap in (caught_up, backfill):
        st, work, started = due(lap, None, lap.profile_version, LINKS, NOW + 1)
        assert (st, work, started) == (lap, False, False)
    st, work, started = due(backfill, None, 3, LINKS, NOW + 2)
    assert (st.phase, st.target_digest, work, started) == (Phase.BACKFILL, "links=a1", True, True)


def test_a_record_behind_by_state_revision_or_digest() -> None:
    assert behind(None, 1, LINKS)
    assert behind(_Rec("pending", 1, "links=a1"), 1, LINKS)
    assert behind(_Rec("retracted", 1, "links=a1"), 1, LINKS)
    assert behind(_Rec("current", 1, "links=a1"), 2, LINKS)
    assert behind(_Rec("current", 1, "links=a0"), 1, LINKS)


def test_cancel_then_resume_restores_the_phase() -> None:
    st = due(_idle(), None, 2, LINKS, NOW).state
    cancelled, work, _ = due(st, Control(SID, "cancel", 2, "user:ada", NOW + 1), 2, LINKS, NOW + 2)
    assert (cancelled.phase, cancelled.cancelled_phase, work) == (
        Phase.CANCELLED,
        Phase.BACKFILL,
        False,
    )
    assert wire_state(cancelled.phase) == "cancelled"
    # The same control row read again changes nothing.
    assert due(
        cancelled, Control(SID, "cancel", 2, "user:ada", NOW + 1), 2, LINKS, NOW + 3
    ).state == (cancelled)
    resumed, work, _ = due(
        cancelled, Control(SID, "resume", 2, "user:ada", NOW + 4), 2, LINKS, NOW + 5
    )
    assert (resumed.phase, work) == (Phase.BACKFILL, True)


def test_a_resume_tries_again_the_items_the_lap_gave_up_on() -> None:
    """A cancel keeps what the lap gave up on; a resume clears it with its counts, and
    the lap's end check reads from the first address again, so each item still behind
    is tried and counts once more at most. The walk goes on from its cursor."""
    st = due(_idle(), None, 2, LINKS, NOW).state
    for _ in range(MAX_ATTEMPTS):
        st.retry.clear()
        st.note_failure("kb://a", 1, "too_large")
    st.cursor, st.walked, st.swept, st.swept_to = "kb://z", True, True, "kb://a"
    st = due(st, Control(SID, "cancel", 2, "user:ada", NOW + 1), 2, LINKS, NOW + 2).state
    assert st.given_up("kb://a", 1) and st.unprocessed == {"too_large": 1}
    resumed = due(st, Control(SID, "resume", 2, "user:ada", NOW + 3), 2, LINKS, NOW + 4).state
    assert not resumed.given_up("kb://a", 1)
    assert (resumed.failures, resumed.unprocessed, resumed.swept, resumed.swept_to) == (
        {},
        {},
        False,
        "",
    )
    assert (resumed.phase, resumed.cursor, resumed.walked) == (Phase.BACKFILL, "kb://z", True)


def test_cancel_of_an_older_version_is_ignored() -> None:
    st = due(_idle(), None, 3, LINKS, NOW).state
    after, work, _ = due(st, Control(SID, "cancel", 2, "user:ada", NOW + 1), 3, LINKS, NOW + 2)
    assert (after.phase, work, after.control_at) == (Phase.BACKFILL, True, NOW + 1)


def test_cancel_of_a_lap_no_page_started_yet_stops_it() -> None:
    # The listing answered the lap of version 2 before any page wrote it.
    control = Control(SID, "cancel", 2, "user:ada", NOW + 1)
    st, work, started = due(_idle(), control, 2, LINKS, NOW + 2)
    assert (st.phase, work, started) == (Phase.CANCELLED, False, True)


def test_apply_after_cancel_starts_a_new_lap() -> None:
    st = due(_idle(), None, 2, LINKS, NOW).state
    st = due(st, Control(SID, "cancel", 2, "user:ada", NOW + 1), 2, LINKS, NOW + 2).state
    after, work, started = due(
        st, Control(SID, "cancel", 2, "user:ada", NOW + 1), 3, LINKS, NOW + 3
    )
    assert (after.phase, after.profile_version, work, started) == (Phase.BACKFILL, 3, True, True)


def test_a_cancelled_lap_starts_no_catch_up() -> None:
    st = due(_idle(), None, 2, LINKS, NOW).state
    st = due(st, Control(SID, "cancel", 2, "user:ada", NOW + 1), 2, LINKS, NOW + 2).state
    after, work, started = due(st, None, 2, {**LINKS, "facets": "f1"}, NOW + 3)
    assert (after.phase, work, started) == (Phase.CANCELLED, False, False)


def test_failures_and_retry_stay_bounded() -> None:
    """Past their bounds, failures and deferrals are left to the lap's end check while
    the lap walks, and counted once that check started, which finds no item twice."""
    st = due(_idle(), None, 2, LINKS, NOW).state
    for i in range(1_500):
        st.note_failure(f"kb://{i:05d}", 1, "too_large")
        st.defer(f"kb://busy-{i:05d}", BUSY)
    assert (len(st.failures), len(st.retry), st.unprocessed) == (FAILURES_KEPT, RETRY_KEPT, {})
    st.swept_to = "kb://busy-01499"  # the end check's first read found them again
    for i in range(1_000, 1_500):
        st.note_failure(f"kb://{i:05d}", 1, "too_large")
        st.defer(f"kb://busy-{i:05d}", BUSY)
    assert (len(st.failures), len(st.retry)) == (FAILURES_KEPT, RETRY_KEPT)
    assert st.unprocessed == {"too_large": 500, BUSY: 500}


def test_an_item_a_full_retry_list_cannot_hold_counts_once() -> None:
    """An item the full retry list cannot hold while the lap walks is found again by the
    lap's end check: it counts once, at its last failed attempt, and a busy one the end
    check then derives counts none."""
    st = due(_idle(), None, 2, LINKS, NOW).state
    st.retry = [f"kb://held-{i:04d}" for i in range(RETRY_KEPT)]
    st.note_failure("kb://a", 1, "too_large")
    st.defer("kb://b", BUSY)
    assert st.unprocessed == {} and not {"kb://a", "kb://b"} & set(st.retry)
    st.retry, st.swept_to = ["kb://a", "kb://b"], "kb://b"  # the end check found both
    for _ in range(MAX_ATTEMPTS - 1):
        st.retry.remove("kb://a")
        st.note_failure("kb://a", 1, "too_large")
    assert st.unprocessed == {"too_large": 1} and st.given_up("kb://a", 1)


def test_an_idle_source_counts_no_item_past_its_bounds() -> None:
    """While no lap runs, an item past the full failure entries or retry list counts
    none: the repair finds its pending record again, so counting it would count it at
    every repair."""
    st = _idle()
    st.failures = {f"kb://old-{i:04d}@1": MAX_ATTEMPTS for i in range(FAILURES_KEPT)}
    st.retry = [f"kb://held-{i:04d}" for i in range(RETRY_KEPT)]
    for _ in range(MAX_ATTEMPTS + 1):
        st.note_failure("kb://a", 1, "too_large")
        st.defer("kb://b", BUSY)
    assert st.unprocessed == {} and not st.has_failed("kb://a", 1)
    assert not {"kb://a", "kb://b"} & set(st.retry)


def test_an_item_failing_max_attempts_passes_counts_once() -> None:
    """Counted at its last attempt, and not again however often it fails later."""
    st = DeriveState(SID)
    for _ in range(MAX_ATTEMPTS + 1):
        st.retry.clear()
        st.note_failure("kb://a", 4, "too_large")
    assert st.given_up("kb://a", 4) and not st.given_up("kb://a", 5)
    assert st.has_failed("kb://a", 4) and not st.has_failed("kb://a", 5)
    assert (st.unprocessed, st.retry) == ({"too_large": 1}, [])


def test_a_failed_pass_is_forgotten_once_moot() -> None:
    """A write that moved an address drops its failed passes at other revisions, an
    address that may hold '@' included, and a read of the pending records drops those of
    the addresses it spans and did not find, and no other."""
    st = DeriveState(SID)
    st.failures = {"mailto:ada@example.com@2": 3, "kb://a@1": 1, "kb://b@1": 3, "kb://c@1": 2}
    st.forget_moved({"mailto:ada@example.com": 3, "kb://a": 1})
    assert st.failures == {"kb://a@1": 1, "kb://b@1": 3, "kb://c@1": 2}
    st.forget_unpending({"kb://b"}, after="kb://a", upto="kb://b")
    assert st.failures == {"kb://a@1": 1, "kb://b@1": 3, "kb://c@1": 2}
    st.forget_unpending(set(), after="kb://a", upto=None)
    assert st.failures == {"kb://a@1": 1}


def test_state_round_trips_and_reads_another_source_as_new() -> None:
    st = due(_idle(), None, 2, LINKS, NOW).state
    st.note_failure("kb://a", 1, "too_large")
    st.swept_to, st.repaired_to = "kb://z", "kb://y"
    assert DeriveState.of(st.stored(), SID) == st
    assert DeriveState.of(st.stored(), "src-2") == DeriveState("src-2")
    assert DeriveState.of({"source_id": SID, "phase": "later", "done": -3}, SID).phase is Phase.IDLE


def test_a_control_row_of_another_source_of_the_name_is_none() -> None:
    """A cancel a removed source left under the name never stops the lap of the next
    source of that name, whose profile versions start again."""
    row = Control(SID, "cancel", 1, "user:ada", NOW).stored()
    assert Control.of(row, SID) == Control(SID, "cancel", 1, "user:ada", NOW)
    assert Control.of(row, "src-2") is None
    st = due(DeriveState("src-2"), Control.of(row, "src-2"), 1, LINKS, NOW + 1).state
    assert st.phase is Phase.BACKFILL


def test_repair_is_due_once_an_hour_for_an_idle_source() -> None:
    st = _idle()
    assert repair_due(st, NOW)
    st.checked_at = NOW
    assert not repair_due(st, NOW + REPAIR_EVERY_S - 1)
    assert repair_due(st, NOW + REPAIR_EVERY_S)
    st.retry = ["kb://a"]
    assert not repair_due(st, NOW + 2 * REPAIR_EVERY_S)


def test_the_served_text_check_reads_past_its_position_or_the_last_lap_start() -> None:
    """Once the gate opens, at most once an hour after a check that ended or failed, and
    at the next pass after a full page with no item behind; it reads past the later of
    where its last page left it and the last lap's start less its margin, and from the
    lap's start once a build that does not know its fields wrote the state."""
    st = _idle()
    served = {**LINKS, TEXT_CLASS: SERVED_TEXT}
    assert not text_check_due(st, LINKS, NOW)
    assert text_check_due(st, served, NOW)
    ns, margin = 1_000_000_000, TEXT_CHECK_MARGIN_S * 1_000_000_000
    assert text_check_from(DeriveState(SID)) == (0, "")
    st.started_at, st.finished_at = NOW - 7_200, NOW - 10
    assert text_check_from(st) == (int((NOW - 7_200) * ns) - margin, "")
    st.text_checked(NOW, (int(NOW * ns), "kb://b"))  # a full page with none behind
    assert text_check_due(st, served, NOW)
    assert text_check_from(st) == (int(NOW * ns), "kb://b")
    st.text_checked(NOW, None)  # the check ended
    assert not text_check_due(st, served, NOW + REPAIR_EVERY_S - 1)
    assert text_check_due(st, served, NOW + REPAIR_EVERY_S)
    assert text_check_from(st) == (int(NOW * ns) - margin, "")
    st.started_at = NOW + 60  # a lap started since
    assert text_check_from(st) == (int((NOW + 60) * ns) - margin, "")
    earlier = {k: v for k, v in st.stored().items() if not k.startswith("text_checked")}
    assert text_check_from(DeriveState.of(earlier, SID)) == text_check_from(st)
    assert DeriveState.of(st.stored(), SID) == st


def test_an_org_alias_row_round_trips_and_holds_no_address() -> None:
    """The org's alias row decodes what it stored, reads a flag or a negative number as
    no time, and holds a namespace, never an item's address."""
    row = AliasOrgRow(done=True, checked_at=NOW, repair_from="ns3")
    assert row.stored() == {"done": True, "checked_at": NOW, "repair_from": "ns3"}
    assert AliasOrgRow.of(row.stored()) == row
    assert AliasOrgRow.of({"done": 1, "checked_at": True, "repair_from": None}) == AliasOrgRow()
    assert AliasOrgRow.of({"checked_at": -5.0}).checked_at == 0.0
    assert not row.repair_due(NOW + REPAIR_EVERY_S - 1)
    assert row.repair_due(NOW + REPAIR_EVERY_S)
