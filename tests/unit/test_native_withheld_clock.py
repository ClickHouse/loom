"""`modes.native_withheld`: whether a native source set to withhold leaves its documents out
of reads now, decided at each read from its newest clocks row.

A defect these fail on: a source with no clocks row, or no deletion time, served; a row
within its bound withheld because a refresh ran late; a row past its bound served because
it was not refreshed; a row too old to say anything of the clock served; a body this build
cannot read served; and the state the row was written with trusted over its time and
bound.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain.modes import CLOCKS_KNOWN_MIN_S, native_withheld

WRITTEN = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
BOUND = 7_200


def _body(at: datetime | None, bound_s: Any = BOUND, state: str = "current") -> str:
    """A clocks row's body whose deletion clock has time `at` and bound `bound_s`."""
    deletion = {"at": at.isoformat() if at else None, "bound_s": bound_s, "state": state}
    return json.dumps({"clocks": {"deletion": deletion}})


def test_no_row_and_no_deletion_time_are_withheld() -> None:
    assert native_withheld(None, None, WRITTEN)
    assert native_withheld(_body(WRITTEN), None, WRITTEN)
    assert native_withheld(_body(None), WRITTEN, WRITTEN)


def test_a_row_within_its_bound_is_served_until_the_bound_passes() -> None:
    """A row 1,900 s old whose time is within its 7,200 s bound serves the source; the
    same row withholds it once the time passes the bound, though no refresh wrote a new
    row since."""
    at = WRITTEN - timedelta(seconds=100)
    body = _body(at)
    assert not native_withheld(body, WRITTEN, WRITTEN + timedelta(seconds=1_900))
    assert not native_withheld(body, WRITTEN, at + timedelta(seconds=BOUND))
    assert native_withheld(body, WRITTEN, at + timedelta(seconds=BOUND + 1))


def test_a_row_older_than_the_floor_and_its_bound_says_the_clock_is_unknown() -> None:
    """The deletion time is within its bound, but the row is older than max(3,600 s, the
    bound): the clock is unknown, so the source is withheld."""
    at = WRITTEN + timedelta(seconds=200)
    body = _body(at)
    assert not native_withheld(body, WRITTEN, WRITTEN + timedelta(seconds=BOUND))
    assert native_withheld(body, WRITTEN, WRITTEN + timedelta(seconds=BOUND + 1))

    short = _body(WRITTEN, bound_s=600)
    assert native_withheld(short, WRITTEN, WRITTEN + timedelta(seconds=CLOCKS_KNOWN_MIN_S + 1))


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "",
        "[]",
        json.dumps({"clocks": {}}),
        json.dumps({"clocks": {"deletion": {"at": WRITTEN.isoformat()}}}),
        _body(WRITTEN, bound_s="7200"),
        _body(WRITTEN, bound_s=7_200.5),
    ],
)
def test_a_body_this_build_cannot_read_is_no_row(body: str) -> None:
    assert native_withheld(body, WRITTEN, WRITTEN)


def test_the_stored_state_is_never_read() -> None:
    at = WRITTEN - timedelta(seconds=100)
    assert not native_withheld(_body(at, state="withheld"), WRITTEN, WRITTEN)
    late = WRITTEN + timedelta(seconds=BOUND)
    assert native_withheld(_body(at, state="current"), WRITTEN, late)
