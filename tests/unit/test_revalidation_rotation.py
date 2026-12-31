"""The revalidation rotation's pure rules (`server/knowledge/domain/revalidation.py`): the
upper bound on when the previous rotation re-read a copy, which copies are due, when a
rotation rests, how its marks stay bounded, how many copies the next pass hands, how a
stored entry is read back and what a source's status shows of it."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.domain.revalidation import (
    MARKS_MAX,
    TAKE_MIN,
    Rotation,
    Stop,
    advance,
    checked_by,
    due,
    iso,
    mark,
    next_take,
    resting,
    rotation_of,
    shown,
    taken,
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
AGE = timedelta(days=7)
SLACK = 600


def _ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _previous(*marks: tuple[str, float], ended_days: float = 8.0) -> Rotation:
    """A finished previous rotation with `marks` (address, days ago), ended `ended_days`
    ago."""
    return Rotation(
        previous_rotation_started_at=iso(_ago(20)),
        previous_rotation_ended_at=iso(_ago(ended_days)),
        previous_marks=[[uri, iso(_ago(days))] for uri, days in marks],
    )


def test_checked_by_takes_the_first_mark_at_or_past_the_address_plus_the_slack() -> None:
    r = _previous(("doc://b", 12), ("doc://d", 10), ended_days=9)
    slack = timedelta(seconds=SLACK)
    assert checked_by(r, "doc://a", slack_s=SLACK) == _ago(12) + slack
    assert checked_by(r, "doc://b", slack_s=SLACK) == _ago(12) + slack
    assert checked_by(r, "doc://c", slack_s=SLACK) == _ago(10) + slack
    # Past the last kept mark: the rotation's end.
    assert checked_by(r, "doc://e", slack_s=SLACK) == _ago(9) + slack


def test_checked_by_is_none_without_a_previous_rotation() -> None:
    in_progress = Rotation(after="doc://b", rotation_started_at=iso(_ago(1)))
    assert checked_by(in_progress, "doc://a", slack_s=SLACK) is None


def test_mark_halving_keeps_the_last_mark_and_at_most_the_bound() -> None:
    marks: list[list[str]] = []
    for i in range(200):
        mark(marks, f"doc://{i:04d}", iso(NOW + timedelta(minutes=i)))
        assert len(marks) <= MARKS_MAX
        assert marks[-1][0] == f"doc://{i:04d}"
    cursors = [m[0] for m in marks]
    assert cursors == sorted(cursors)


def test_mark_adds_nothing_for_a_pass_that_did_not_move() -> None:
    marks = [["doc://b", iso(_ago(2))]]
    mark(marks, "doc://b", iso(_ago(1)))
    mark(marks, "", iso(_ago(1)))
    assert marks == [["doc://b", iso(_ago(2))]]


def test_a_copy_the_previous_rotation_checked_within_the_age_stops_the_pass() -> None:
    r = _previous(("doc://b", 3))
    assert due(r, "doc://a", _ago(30), now=NOW, age=AGE, slack_s=SLACK) == "young_check"


def test_a_copy_written_within_the_age_is_skipped() -> None:
    r = _previous(("doc://b", 12))
    assert due(r, "doc://a", _ago(2), now=NOW, age=AGE, slack_s=SLACK) == "young_write"
    assert due(Rotation(), "doc://a", _ago(2), now=NOW, age=AGE, slack_s=SLACK) == "young_write"


def test_a_copy_checked_and_written_long_ago_is_due() -> None:
    r = _previous(("doc://b", 12))
    assert due(r, "doc://a", _ago(30), now=NOW, age=AGE, slack_s=SLACK) == "due"
    assert due(Rotation(), "doc://a", _ago(30), now=NOW, age=AGE, slack_s=SLACK) == "due"


def test_a_copy_exactly_the_age_old_is_due() -> None:
    slack = timedelta(seconds=SLACK)
    r = Rotation(
        previous_rotation_started_at=iso(_ago(20)),
        previous_rotation_ended_at=iso(NOW - AGE - slack),
        previous_marks=[],
    )
    assert due(r, "doc://a", NOW - AGE, now=NOW, age=AGE, slack_s=SLACK) == "due"
    assert due(r, "doc://a", NOW - AGE + timedelta(seconds=1), now=NOW, age=AGE, slack_s=SLACK) == (
        "young_write"
    )


def test_a_rotation_rests_within_the_age_of_the_previous_start_only() -> None:
    finished = Rotation(
        previous_rotation_started_at=iso(_ago(3)), previous_rotation_ended_at=iso(_ago(1))
    )
    assert resting(finished, now=NOW, age=AGE)
    assert not resting(Rotation(previous_rotation_started_at=iso(_ago(8))), now=NOW, age=AGE)
    in_progress = Rotation(
        rotation_started_at=iso(_ago(1)),
        previous_rotation_started_at=iso(_ago(3)),
        previous_rotation_ended_at=iso(_ago(2)),
    )
    assert not resting(in_progress, now=NOW, age=AGE)
    assert not resting(Rotation(), now=NOW, age=AGE)


def test_advance_moves_the_cursor_and_an_ended_rotation_becomes_the_previous_one() -> None:
    started = Rotation(rotation_started_at=iso(_ago(1)), take=120)
    mid = advance(started, "doc://c", ended=False, now=_ago(0.5))
    assert (mid.after, mid.marks) == ("doc://c", [["doc://c", iso(_ago(0.5))]])
    assert started.marks == []  # the rotation it came from is left as it was
    done = advance(mid, "doc://f", ended=True, now=NOW)
    # The take outlives the rotation: it says how many copies fit in a pass.
    assert done == Rotation(
        previous_rotation_started_at=iso(_ago(1)),
        previous_rotation_ended_at=iso(NOW),
        previous_marks=[["doc://c", iso(_ago(0.5))], ["doc://f", iso(NOW)]],
        take=120,
    )


@pytest.mark.parametrize(
    ("take", "stopped", "reached", "done", "after"),
    [
        (1000, "", 1000, 1000, 0),  # complete at the setting's count: stays there
        (120, "", 120, 120, 240),  # complete: doubles
        (600, "", 600, 600, 0),  # twice is past the setting: its count again
        (10, "", 10, 10, TAKE_MIN),  # doubled to the least at the least
        (1000, "deadline", 120, 120, 120),  # cut: what it reached
        (1000, "deadline", 3, 3, TAKE_MIN),  # cut early: the least
        (1000, "deadline", 0, 0, TAKE_MIN),  # cut before the first copy: at most the least
        (5, "deadline", 0, 0, 5),  # a take below the least stays
        (1000, "rate_limited", 120, 40, 120),  # a stop of either kind: what it reached
        (120, "rate_limited", 30, 30, TAKE_MIN),
        (1000, "rate_limited", 0, 0, TAKE_MIN),
        # Stopped behind a copy it reported first, which the next pass starts on: exactly
        # what it reached after the rate or budget, which a retirement draws nothing from,
        # and half of it after the turn's bounds, whose time a retirement spends too.
        (1000, "rate_limited", 10, 0, 10),
        (1000, "rate_limited", 120, 0, 120),
        (1000, "deadline", 120, 0, 60),
        (1000, "deadline", 3, 0, 1),
        (1000, "deadline", 1, 0, 1),
        # The turn's bounds stopped its alias writes or retirements: the copies before the
        # first it did not apply, the least at the least, or half of what it read when that
        # is none.
        (1000, "cut", 120, 80, 80),
        (1000, "cut", 120, 10, TAKE_MIN),
        (1000, "cut", 10, 0, 5),
        # A move's alias write failed: it says nothing of how many copies fit.
        (120, "aliasing", 120, 30, 120),
        (120, "aliasing", 120, 0, 120),
        (1000, "aliasing", 1000, 0, 0),
    ],
)
def test_the_next_take_shrinks_after_a_stop_and_grows_back_after_a_complete_pass(
    take: int, stopped: Stop, reached: int, done: int, after: int
) -> None:
    assert next_take(take, 1000, stopped=stopped, reached=reached, done=done) == after


def test_a_pass_takes_the_rotations_take_within_the_setting() -> None:
    assert taken(Rotation(), 1000) == 1000
    assert taken(Rotation(take=120), 1000) == 120
    assert taken(Rotation(take=120), 80) == 80  # a lowered setting applies at once


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "not an object",
        ["doc://a"],
        {"after": 7},
        {"rotation_started_at": "yesterday"},
        {"marks": "doc://a"},
        {"marks": [["doc://a"]]},
        {"previous_marks": [["doc://a", "not a time"]]},
        {"previous_marks": [[1, iso(NOW)]]},
        {"take": -1},
        {"take": "120"},
        {"take": True},
    ],
)
def test_a_malformed_entry_reads_as_a_new_rotation(stored: object) -> None:
    assert rotation_of(stored) == Rotation()


def test_a_stored_entry_reads_back_and_ignores_keys_it_does_not_know() -> None:
    r = Rotation(
        after="doc://c",
        rotation_started_at=iso(_ago(1)),
        marks=[["doc://c", iso(_ago(1))]],
        previous_rotation_started_at=iso(_ago(9)),
        previous_rotation_ended_at=iso(_ago(8)),
        previous_marks=[["doc://z", iso(_ago(8))]],
        take=120,
    )
    stored = {**asdict(r), "last": {"pass": "complete"}, "later": 1}
    assert rotation_of(stored) == r


def test_the_status_shows_the_rotation_and_the_last_passs_counts() -> None:
    """Fails when the copies shown as answered for count the ones the revalidator
    skipped."""
    r = Rotation(after="doc://c", rotation_started_at=iso(_ago(1)))
    last = {
        "pass": "partial",
        "checked": 30,
        "changed": 2,
        "skipped": 4,
        "gone": 3,
        "moved": 3,
        "retired": 0,
        "relocated": 0,
        "held": 2,
    }
    assert shown({**asdict(r), "last": last}) == {
        "rotation_started_at": iso(_ago(1)),
        "previous_rotation_ended_at": "",
        "last_pass": "partial",
        "last_checked": 36,
        "last_retired": 0,
        "last_moved": 0,
        "last_held": 2,
    }


@pytest.mark.parametrize(
    "last",
    [
        None,
        "complete",
        {"pass": "resting", "checked": -3, "retired": "2", "relocated": 1.5, "held": True},
    ],
)
def test_the_status_reads_a_malformed_last_pass_as_none(last: object) -> None:
    out = shown({"last": last})
    assert out is not None
    counts = ("last_checked", "last_retired", "last_moved", "last_held")
    assert out["last_pass"] == "" and [out[k] for k in counts] == [0, 0, 0, 0]


def test_a_state_without_the_entry_shows_no_status() -> None:
    assert shown(None) is None
    assert shown(["doc://a"]) is None
