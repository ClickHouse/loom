"""What a golden-parameter probe's call says of its operation: an answer reads ok, a
failed or refused call reads failing with a fixed reason, and an outcome that says nothing
of the operation reads None; the count of failures in a row grows on failing, holds at
the column's ceiling and resets on ok."""

from __future__ import annotations

from typing import Any

import pytest

from server.live.domain import probes
from server.live.domain.model import LegResult
from server.live.domain.probes import FAILURES_MAX, ProbeOutcome


def _result(state: Any, reason: str | None, **detail: str) -> LegResult:
    return LegResult(
        id="svc:errors",
        namespace="team",
        registration_id="src-1",
        source_name="events",
        engine="clickhouse",
        operation_id="errors",
        credential_mode="service",
        state=state,
        reason=reason,
        rows=0,
        bytes=0,
        locators=(),
        detail=detail,
    )


@pytest.mark.parametrize(
    ("state", "reason", "detail", "expected"),
    [
        ("searched", None, {}, ProbeOutcome("ok")),
        ("partial", "hits", {}, ProbeOutcome("ok")),
        ("cut_off", "bytes", {}, ProbeOutcome("ok")),
        ("cut_off", "deadline", {}, ProbeOutcome("failing", "deadline")),
        (
            "refused",
            "estimate_over_budget",
            {},
            ProbeOutcome("failing", "estimate_over_budget"),
        ),
        ("refused", "param_invalid", {}, ProbeOutcome("failing", "param_invalid")),
        ("refused", "required_filter_missing", {}, ProbeOutcome("failing", "param_invalid")),
        (
            "unavailable",
            "upstream_error",
            {"class": "unknown_identifier"},
            ProbeOutcome("failing", "upstream_error:unknown_identifier"),
        ),
        (
            "unavailable",
            "upstream_error",
            {"class": "columns_mismatch"},
            ProbeOutcome("failing", "upstream_error:columns_mismatch"),
        ),
        # A dropped connection names no class.
        ("unavailable", "upstream_error", {}, ProbeOutcome("failing", "upstream_error:other")),
        ("rate_limited", None, {}, None),
        ("skipped", "identity", {}, None),
        ("skipped", "budget", {}, None),
        ("unavailable", "breaker_open", {}, None),
        ("unavailable", "registration_refused", {}, None),
        ("unavailable", None, {}, None),
        ("not_found", None, {}, None),
        ("refused", "registration_refused", {}, None),
    ],
)
def test_each_outcome_of_a_probe_call(
    state: str, reason: str | None, detail: dict[str, str], expected: ProbeOutcome | None
) -> None:
    assert probes.probe_outcome(_result(state, reason, **detail)) == expected


def test_failures_in_a_row_grow_hold_at_the_ceiling_and_reset() -> None:
    failing, ok = ProbeOutcome("failing", "deadline"), ProbeOutcome("ok")
    assert probes.next_failures(0, failing) == 1
    assert probes.next_failures(2, failing) == 3
    assert probes.next_failures(FAILURES_MAX, failing) == FAILURES_MAX
    assert probes.next_failures(7, ok) == 0
    assert FAILURES_MAX == 2**16 - 1  # the UInt16 column's ceiling
