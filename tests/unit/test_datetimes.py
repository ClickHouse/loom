"""Unit tests for the shared ISO-8601 parser (server.core.datetimes.parse_iso_dt).

It is the one parser on the write + read paths, so its
behaviour is load-bearing: entity-edge/triple validity intervals, the
bulk-set temporal anchor, and the memory.search chronological re-sort all
depend on it. Pure function — no env / CH / API key needed.
"""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta, timezone

from server.core import datetimes
from server.core.datetimes import as_aware_utc, iso_seconds, parse_iso_aware, parse_iso_dt


def test_date_only_becomes_midnight() -> None:
    assert parse_iso_dt("2024-03-01") == datetime(2024, 3, 1, 0, 0, 0)


def test_full_datetime_t_separator() -> None:
    assert parse_iso_dt("2024-03-01T12:30:45") == datetime(2024, 3, 1, 12, 30, 45)


def test_space_separator_sql_form() -> None:
    # ClickHouse toString(DateTime) emits a space separator, not "T".
    assert parse_iso_dt("2024-03-01 12:30:45") == datetime(2024, 3, 1, 12, 30, 45)


def test_trailing_z_and_offset_are_dropped_not_converted() -> None:
    # The contract is naive wall-clock time: the offset is dropped, NOT
    # UTC-converted.
    assert parse_iso_dt("2024-03-01T12:30:45Z") == datetime(2024, 3, 1, 12, 30, 45)
    assert parse_iso_dt("2024-03-01T12:30:45+05:00") == datetime(2024, 3, 1, 12, 30, 45)


def test_result_is_always_naive() -> None:
    assert parse_iso_dt("2024-03-01T12:30:45Z").tzinfo is None


def test_datetime_passthrough_strips_tzinfo() -> None:
    aware = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
    out = parse_iso_dt(aware)
    assert out == datetime(2024, 3, 1, 12, 0)
    assert out.tzinfo is None


def test_none_empty_and_garbage_return_none() -> None:
    assert parse_iso_dt(None) is None
    assert parse_iso_dt("") is None
    assert parse_iso_dt("   ") is None
    assert parse_iso_dt("not-a-date") is None


def test_out_of_datetime_range_returns_none() -> None:
    # ClickHouse DateTime is 32-bit [1970, 2106]: a date outside that window
    # would overflow the column's epoch-seconds encoding and crash the whole
    # batch insert. parse_iso_dt clamps such dates to None (undated), matching
    # the fail-open contract, for extractor output anchored to historical,
    # far-future or malformed years.
    assert parse_iso_dt("1850-01-01") is None  # pre-epoch historical reference
    assert parse_iso_dt("1969-12-31") is None  # just before the lower bound
    assert parse_iso_dt("2200-01-01") is None  # beyond the 2106 upper bound
    assert parse_iso_dt("0901-01-01") is None  # malformed / hallucinated year
    assert parse_iso_dt(datetime(1850, 6, 1)) is None  # datetime passthrough too
    # In-range boundaries still parse.
    assert parse_iso_dt("1970-01-01") == datetime(1970, 1, 1)
    assert parse_iso_dt("2105-12-31") == datetime(2105, 12, 31)


def test_chronological_ordering_is_not_lexical() -> None:
    # memory.search's chronological re-sort: a lexical string sort would
    # misorder mixed-precision values. As datetimes the
    # comparative order is correct.
    a = parse_iso_dt("2024-03-01")  # date-only
    b = parse_iso_dt("2024-03-01 09:00:00")  # same day, with time
    c = parse_iso_dt("2024-12-31T23:59:59Z")  # later
    assert a is not None and b is not None and c is not None
    assert a < b < c


def test_an_aware_parse_converts_the_offset_and_refuses_a_naive_time() -> None:
    assert parse_iso_aware("2024-03-01T12:30:45+02:00") == datetime(
        2024, 3, 1, 10, 30, 45, tzinfo=UTC
    )
    assert parse_iso_aware("2024-03-01T12:30:45") is None
    assert parse_iso_aware(None) is None and parse_iso_aware("soon") is None


def test_as_aware_utc_takes_a_naive_time_as_utc_and_converts_an_aware_one() -> None:
    naive = datetime(2024, 3, 1, 12, 30)
    assert as_aware_utc(naive) == naive.replace(tzinfo=UTC)
    offset = datetime(2024, 3, 1, 17, 30, tzinfo=timezone(timedelta(hours=5)))
    converted = as_aware_utc(offset)
    assert converted == offset and converted.tzinfo is UTC
    assert converted.hour == 12
    assert as_aware_utc("2024-03-01") is None


def test_elapsed_time_is_read_from_a_clock_that_counts_a_suspend() -> None:
    """Linux's CLOCK_BOOTTIME and macOS's CLOCK_MONOTONIC count the time the host was
    suspended, which `time.monotonic` counts on neither."""
    if sys.platform.startswith("linux"):
        assert datetimes._ELAPSED_CLOCK == time.CLOCK_BOOTTIME
    elif sys.platform == "darwin":
        assert datetimes._ELAPSED_CLOCK == time.CLOCK_MONOTONIC


def test_iso_seconds_reads_a_naive_time_as_utc_and_anything_else_as_empty() -> None:
    assert iso_seconds(datetime(2026, 3, 1, 9, 30, 15, 999)) == "2026-03-01T09:30:15+00:00"
    assert iso_seconds(datetime(2026, 3, 1, 9, 30, tzinfo=UTC)) == "2026-03-01T09:30:00+00:00"
    assert iso_seconds(None) == iso_seconds("2026-03-01") == ""
