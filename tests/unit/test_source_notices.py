"""A source's state notices, as the pure rule decides them: a notice state per status, one
notice per move into or out of a failing state, a transition sent within the spacing not
sent again, and the record of sent transitions pruned to the spacing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import source_revocation
from server.knowledge.domain.source_notices import NOTIFIED, Notice, noted, notice_state
from server.knowledge.domain.sync_health import FAILING

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SPACING_S = 300


@pytest.mark.parametrize("status", sorted(FAILING))
def test_a_failing_status_is_its_own_notice_state(status: str) -> None:
    assert notice_state({"status": status}) == status


@pytest.mark.parametrize(
    "status", ["ok", "", "importing", "rate_limited", "upstream_budget_unavailable"]
)
def test_a_status_that_is_not_failing_reads_ok(status: str) -> None:
    assert notice_state({"status": status}) == "ok"


def test_a_source_that_never_ran_reads_ok() -> None:
    assert notice_state({}) == "ok"


def test_a_governance_block_reads_blocked_whatever_the_turn_left() -> None:
    assert notice_state({"status": "ok", "blocked": ["governance_unread"]}) == "blocked"


def test_a_worker_sources_rate_limited_turn_reads_ok() -> None:
    """A worker source's turn its upstream rate-limited ends `failed` with the reason; it
    waits out the limit as a native `rate_limited` turn does. Another reason fails."""
    assert notice_state({"status": "failed", "reason": "rate_limited"}) == "ok"
    assert notice_state({"status": "failed", "reason": "upstream_unavailable"}) == "failed"


def test_a_status_this_build_does_not_know_sends_nothing_and_keeps_the_record() -> None:
    """A newer build's status during a rolling upgrade is neither failing nor ok here:
    reading it as ok would send a false recovery, and the newer build's next write the
    failure again."""
    assert notice_state({"status": "later_word"}) is None
    detail: dict[str, Any] = {}
    _write(detail, "failed", T0)
    kept = dict(detail[NOTIFIED])
    assert _write(detail, "later_word", T0 + timedelta(seconds=SPACING_S + 1)) is None
    assert detail[NOTIFIED] == kept
    back = _write(detail, "ok", T0 + timedelta(seconds=SPACING_S + 2))
    assert back is not None and (back.previous, back.state) == ("failed", "ok")


def _write(detail: dict[str, Any], status: str, at: datetime) -> Notice | None:
    """The state write of `status` at `at`, as its writer records its notice."""
    detail["status"] = status
    return noted(detail, at, SPACING_S)


def test_the_first_failure_is_noticed_once_and_its_recovery_once() -> None:
    detail: dict[str, Any] = {}
    assert _write(detail, "ok", T0) is None and NOTIFIED not in detail
    first = _write(detail, "failed", T0 + timedelta(seconds=1))
    assert first == Notice("ok", "failed", "2026-12-01T12:00:01.000Z")
    assert detail[NOTIFIED]["state"] == "failed" and detail[NOTIFIED]["at"] == first.at
    assert _write(detail, "failed", T0 + timedelta(seconds=2)) is None
    back = _write(detail, "ok", T0 + timedelta(seconds=3))
    assert back == Notice("failed", "ok", "2026-12-01T12:00:03.000Z")


def test_a_move_between_two_failing_states_is_noticed() -> None:
    detail: dict[str, Any] = {}
    _write(detail, "failed", T0)
    assert _write(detail, "needs_reconnect", T0 + timedelta(seconds=1)) == Notice(
        "failed", "needs_reconnect", "2026-12-01T12:00:01.000Z"
    )


def test_a_refused_token_that_turns_revoked_after_a_day_stays_failing() -> None:
    """A token refused as revoked reads `credential_invalid`, then the revoked status once
    its clock ran a day: a move between two failing states, never a recovery."""
    detail: dict[str, Any] = {}
    keys = source_revocation.note_turn(detail, refused_code="token_revoked", now=T0)
    refused = source_revocation.status_of(keys, T0)
    assert _write(detail, refused, T0) == Notice("ok", refused, "2026-12-01T12:00:00.000Z")
    later = T0 + source_revocation.REVOKED_AFTER
    revoked = source_revocation.status_of(keys, later)
    assert (refused, revoked) == ("credential_invalid", source_revocation.STATUS)
    notice = _write(detail, revoked, later)
    assert notice is not None and (notice.previous, notice.state) == (refused, revoked)


def test_a_flapping_source_is_noticed_once_each_way_per_spacing() -> None:
    """ok, failed, ok, failed, ok within four minutes: two notices; the third failure,
    301 seconds after the first, is noticed again."""
    detail: dict[str, Any] = {}
    notices = [
        _write(detail, status, T0 + timedelta(seconds=60 * n))
        for n, status in enumerate(["ok", "failed", "ok", "failed", "ok"])
    ]
    assert [(n.previous, n.state) for n in notices if n] == [("ok", "failed"), ("failed", "ok")]
    late = _write(detail, "failed", T0 + timedelta(seconds=60 + SPACING_S + 1))
    assert late is not None and (late.previous, late.state) == ("ok", "failed")


def test_a_held_back_transition_is_caught_up_by_the_first_write_after_the_spacing() -> None:
    detail: dict[str, Any] = {}
    _write(detail, "failed", T0)
    _write(detail, "ok", T0 + timedelta(seconds=10))
    assert _write(detail, "failed", T0 + timedelta(seconds=20)) is None
    # Still failing, the spacing passed: the write sends the notice it held back.
    caught = _write(detail, "failed", T0 + timedelta(seconds=SPACING_S + 1))
    assert caught is not None and (caught.previous, caught.state) == ("ok", "failed")


def test_a_move_into_a_state_that_waits_for_a_person_is_sent_within_the_spacing() -> None:
    """A state that starts no turn until a person acts has no later write to catch up a
    notice the spacing held back: its move is sent again, and the record notes it."""
    detail: dict[str, Any] = {}
    _write(detail, "needs_reconnect", T0)
    _write(detail, "ok", T0 + timedelta(seconds=90))
    again = T0 + timedelta(seconds=120)
    assert _write(detail, "needs_reconnect", again) is None
    notice = noted(detail, again, SPACING_S, waits_for_person=True)
    assert notice == Notice("ok", "needs_reconnect", "2026-12-01T12:02:00.000Z")
    assert detail[NOTIFIED]["state"] == "needs_reconnect"
    assert detail[NOTIFIED]["sent"]["ok>needs_reconnect"] == notice.at


def test_the_record_keeps_only_the_transitions_sent_within_the_spacing() -> None:
    detail: dict[str, Any] = {}
    _write(detail, "failed", T0)
    _write(detail, "ok", T0 + timedelta(seconds=SPACING_S - 10))
    assert set(detail[NOTIFIED]["sent"]) == {"ok>failed", "failed>ok"}
    read = dict(detail)
    # A write that sends nothing still prunes what the spacing left behind.
    assert _write(detail, "ok", T0 + timedelta(seconds=SPACING_S + 1)) is None
    assert set(detail[NOTIFIED]["sent"]) == {"failed>ok"}
    assert detail[NOTIFIED]["state"] == "ok"
    # The pruned record is a new one: the detail the write copied keeps the record it read.
    assert set(read[NOTIFIED]["sent"]) == {"ok>failed", "failed>ok"}


@pytest.mark.parametrize(
    "record",
    [
        "failed",
        {"state": 3, "sent": []},
        {"state": "", "sent": {"ok>failed": "not a time", "x": 7}},
    ],
)
def test_an_unreadable_record_reads_as_a_source_that_starts_ok(record: Any) -> None:
    detail: dict[str, Any] = {NOTIFIED: record}
    notice = _write(detail, "failed", T0)
    assert notice is not None and (notice.previous, notice.state) == ("ok", "failed")
    assert detail[NOTIFIED]["sent"] == {"ok>failed": notice.at}
