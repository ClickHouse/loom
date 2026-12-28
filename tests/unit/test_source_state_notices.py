"""A source's state notices, as the pure rule decides them: a notice state per status, one
notice per move into or out of a failing state, none for a turn a limit stopped before it
listed or wrote a document or its upstream's hold stopped before it wrote one, a
transition sent within the spacing not sent again, and the record of sent transitions
pruned to the spacing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import source_revocation
from server.knowledge.domain.source_state_notices import NOTIFIED, Notice, noted, notice_state
from server.knowledge.domain.sources import CREDENTIAL_REVOKED, shown_status, sync_of_state
from server.knowledge.domain.sync_health import FAILING

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SPACING_S = 300


def _limited(*, done: bool = True, **counts: int) -> dict[str, Any]:
    """A worker source's detail after a commit, its last turn rate-limited: `failed` with
    the reason, and the counts of the commit, the turn's last one (the one that wrote
    the status) when `done`."""
    return {"status": "failed", "reason": "rate_limited", "turn_done": done, "counts": counts}


@pytest.mark.parametrize("status", sorted(FAILING))
def test_a_failing_status_is_its_own_notice_state(status: str) -> None:
    assert notice_state({"status": status}) == status


@pytest.mark.parametrize("status", ["ok", "", "importing", "provider_removed"])
def test_a_status_that_synced_or_cleared_a_failure_reads_ok(status: str) -> None:
    assert notice_state({"status": status}) == "ok"


def test_a_source_that_never_ran_reads_ok() -> None:
    assert notice_state({}) == "ok"


def test_a_governance_block_reads_blocked_whatever_the_turn_left() -> None:
    assert notice_state({"status": "ok", "blocked": ["governance_unread"]}) == "blocked"


@pytest.mark.parametrize(
    "detail",
    [
        {},
        {"status": "failed"},
        {"status": 3},
        {"status": "ok", "blocked": ["governance_unread"]},
        {"status": "ok", "blocked": [7, "governance_unread"]},
        {"status": "ok", "blocked": [7]},
        {"status": "ok", "blocked": []},
        {"status": "ok", "blocked": "governance_unread"},
    ],
)
def test_the_status_read_alone_is_the_one_the_sync_state_shows(detail: Any) -> None:
    assert shown_status(detail) == sync_of_state(detail).get("status", "")


@pytest.mark.parametrize(
    "detail",
    [
        {"status": "rate_limited"},
        {"status": "upstream_budget_unavailable", "documents_seen": 0, "changed": 0},
        # A worker source's turn its upstream rate-limited ends `failed` with the reason;
        # it waits out the limit as a native `rate_limited` turn does.
        _limited(),
        _limited(listed=0, uploaded=0),
        # A commit partway through the next turn: its counts are not of the limited turn.
        _limited(done=False, listed=20),
    ],
)
def test_a_turn_a_limit_stopped_before_it_listed_or_wrote_has_no_notice_state(
    detail: Any,
) -> None:
    assert notice_state(detail) is None


@pytest.mark.parametrize(
    "detail",
    [
        {"status": "rate_limited", "documents_seen": 20, "changed": 0},
        {"status": "rate_limited", "documents_seen": 0, "changed": 5},
        {"status": "upstream_budget_unavailable", "documents_seen": 20, "changed": 3},
        _limited(listed=20),
        _limited(uploaded=5),
    ],
)
def test_a_turn_a_limit_stopped_after_it_listed_or_wrote_reads_ok(detail: Any) -> None:
    """The upstream answered the turn before the limit stopped it: it synced, partly."""
    assert notice_state(detail) == "ok"


def test_a_failing_sources_turn_that_wrote_before_a_limit_sends_its_recovery() -> None:
    detail: dict[str, Any] = {}
    _write(detail, "failed", T0)
    detail["changed"] = 5
    back = _write(detail, "rate_limited", T0 + timedelta(seconds=SPACING_S + 1))
    assert back is not None and (back.previous, back.state) == ("failed", "ok")


def _held(dependency: str, **counts: int) -> dict[str, Any]:
    """A native turn's detail once a dependency confirmed down held it, with its counts."""
    hold = {"dependency": dependency, "since": T0.isoformat(), "until": T0.isoformat()}
    return {"status": "dependency_hold", "dependency_hold": hold, **counts}


@pytest.mark.parametrize("counts", [{}, {"documents_seen": 20, "changed": 0}])
def test_a_turn_its_upstream_held_before_it_wrote_has_no_notice_state(counts: Any) -> None:
    """The listing answered and every fetch failed: the upstream is down all the same."""
    assert notice_state(_held("upstream", **counts)) is None


@pytest.mark.parametrize(
    "detail",
    [_held("upstream", documents_seen=20, changed=3), _held("embedder", documents_seen=20)],
)
def test_a_held_turn_that_wrote_or_whose_hold_is_not_its_upstreams_reads_ok(
    detail: Any,
) -> None:
    """The upstream answered a fetch, or every fetch: the hold is of a dependency the
    deployment shares, which sync health does not read as the source failing either."""
    assert notice_state(detail) == "ok"


def test_a_failing_source_whose_fetches_its_upstream_held_sends_no_recovery() -> None:
    detail: dict[str, Any] = {}
    _write(detail, "failed", T0)
    detail.update(_held("upstream", documents_seen=20, changed=0))
    assert _write(detail, "dependency_hold", T0 + timedelta(seconds=SPACING_S + 1)) is None
    assert detail[NOTIFIED]["state"] == "failed"
    detail["changed"] = 20
    back = _write(detail, "ok", T0 + timedelta(seconds=SPACING_S + 2))
    assert back is not None and (back.previous, back.state) == ("failed", "ok")


def test_a_worker_sources_turn_that_failed_for_another_reason_is_failing() -> None:
    assert notice_state({"status": "failed", "reason": "upstream_unavailable"}) == "failed"


def test_an_upstream_that_alternates_failures_and_limits_sends_one_notice() -> None:
    """A rate-limited or budget-unavailable turn that listed nothing between two failed
    ones is no recovery, across spacings too: the record stays `failed` until a turn
    syncs."""
    detail: dict[str, Any] = {}
    statuses = ["failed", "rate_limited", "failed", "upstream_budget_unavailable", "failed"]
    notices = [
        _write(detail, status, T0 + timedelta(seconds=(SPACING_S + 1) * n))
        for n, status in enumerate(statuses)
    ]
    assert [(n.previous, n.state) for n in notices if n] == [("ok", "failed")]
    assert detail[NOTIFIED]["state"] == "failed"
    back = _write(detail, "ok", T0 + timedelta(seconds=(SPACING_S + 1) * len(statuses)))
    assert back is not None and (back.previous, back.state) == ("failed", "ok")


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
    its clock ran a day: the same refusal, so the day sends nothing, never a recovery, and
    the new token's first sync recovers."""
    detail: dict[str, Any] = {}
    keys = source_revocation.note_turn(detail, refused_code="token_revoked", now=T0)
    refused = source_revocation.status_of(keys, T0)
    assert _write(detail, refused, T0) == Notice("ok", refused, "2026-12-01T12:00:00.000Z")
    later = T0 + source_revocation.REVOKED_AFTER
    revoked = source_revocation.status_of(keys, later)
    assert (refused, revoked) == ("credential_invalid", CREDENTIAL_REVOKED)
    assert _write(detail, revoked, later) is None
    assert detail[NOTIFIED]["state"] == refused
    back = _write(detail, "ok", later + timedelta(seconds=1))
    assert back is not None and (back.previous, back.state) == (refused, "ok")


def test_a_revoked_token_whose_refusal_sent_no_notice_sends_the_refusal() -> None:
    """A source whose record missed the refusal (an older build wrote it) is failing all
    the same: the revoked status sends the refusal's notice."""
    detail: dict[str, Any] = {}
    notice = _write(detail, CREDENTIAL_REVOKED, T0)
    assert notice == Notice("ok", "credential_invalid", "2026-12-01T12:00:00.000Z")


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
