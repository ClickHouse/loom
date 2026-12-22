"""Before any request, a PromQL call's step, range, points per series and query ranges are
checked against the live source's caps, in a fixed order, and a refusal says what fits."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server.live.domain import outcomes
from server.live.domain.model import Limits
from server.live.domain.promql import Ranges, inject, points, precheck

END = datetime(2026, 12, 1, tzinfo=UTC)
THIRTY_DAYS = END - timedelta(days=30)
# A range cap wide enough for the points check to be the one that refuses.
WIDE = Limits(max_range_s=31 * 86_400)


def _ranges(query: str) -> Ranges:
    return inject(query, ()).ranges


def test_thirty_days_at_fifteen_seconds_passes_the_points_cap() -> None:
    found = precheck(THIRTY_DAYS, END, 15, (), WIDE)
    assert found.reason == "estimate_over_budget" and found.field == "step"
    assert found.points == 172_801 == points(THIRTY_DAYS, END, 15)
    assert (found.min_step_s, found.max_range_s) == (236, 164_985)
    text = outcomes.points_text(
        found.span_s, 15, found.points, WIDE.max_points_per_series, 236, 164_985
    )
    assert text == (
        "30 d at 15 s is 172,801 points per series; the cap is 11,000. Use a step of at "
        "least 236 s, or a range of at most 45 h."
    )


def test_either_fix_the_points_refusal_offers_fits_every_cap() -> None:
    found = precheck(THIRTY_DAYS, END, 15, (), WIDE)
    assert precheck(THIRTY_DAYS, END, found.min_step_s, (), WIDE).reason is None
    narrowed = END - timedelta(hours=45)
    assert precheck(narrowed, END, 15, (), WIDE).reason is None


def test_a_large_step_reads_as_a_whole_count() -> None:
    """A step of a million seconds or more is never printed in exponent form, which keeps
    six significant digits and can round it down; the smallest step is rounded up."""
    text = outcomes.points_text(5_000_000, 1, 5_000_001, 4, 1_234_561, 3)
    assert "Use a step of at least 1,234,561 s," in text
    asked = outcomes.points_text(30_000_000, 1_209_601, 25, 4, 7_500_000, 3_628_803)
    assert " at 1,209,601 s is 25 points per series;" in asked
    finer = outcomes.resolution_text(0.5, 1_209_601)
    assert "steps every 0.5 s," in finer and "finest step of 1,209,601 s." in finer


def test_a_resolution_under_a_millisecond_reads_in_full() -> None:
    found = precheck(None, None, None, _ranges("x[5m:0.0004]"), Limits())
    assert (found.reason, found.span_s) == ("param_invalid", 0.0004)
    assert "steps every 0.0004 s," in outcomes.resolution_text(found.span_s, 15)
    assert outcomes.seconds_text(4e-07) == "0.0000004"


def test_a_range_past_both_caps_is_refused_for_its_range_first() -> None:
    month = precheck(THIRTY_DAYS, END, 15, (), Limits())
    assert (month.reason, month.field) == ("required_filter_missing", "start")
    week = END - timedelta(days=7)
    found = precheck(week, END, 15, (), Limits())
    assert found.reason == "estimate_over_budget" and found.min_step_s == 55
    assert precheck(week, END, found.min_step_s, (), Limits()).reason is None


def test_a_step_below_the_finest_is_refused_first() -> None:
    found = precheck(THIRTY_DAYS, END, 10, (), WIDE)
    assert (found.reason, found.field) == ("param_invalid", "step")


def test_a_range_wider_than_the_cap_is_refused_when_its_points_fit() -> None:
    eight_days = END - timedelta(days=8)
    found = precheck(eight_days, END, 300, (), Limits())
    assert (found.reason, found.field) == ("required_filter_missing", "start")
    assert found.span_s == 8 * 86_400


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("rate(x[30d])", "required_filter_missing"),
        ("x[30d:1m]", "required_filter_missing"),
        ("x[1h:5s]", "param_invalid"),
    ],
)
def test_a_range_written_in_the_query_is_checked_too(query: str, reason: str) -> None:
    found = precheck(END - timedelta(hours=1), END, 60, _ranges(query), Limits())
    assert (found.reason, found.field) == (reason, "")
    instant = precheck(None, None, None, _ranges(query), Limits())
    assert instant.reason == reason and instant.points == 1


def test_a_call_within_every_cap_passes_with_its_points() -> None:
    found = precheck(END - timedelta(hours=1), END, 60, _ranges("rate(x[5m])"), Limits())
    assert (found.reason, found.points) == (None, 61)
    assert precheck(None, None, None, _ranges("x[1h:1m]"), Limits()).points == 1
