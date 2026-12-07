"""The date range `knowledge.search` and `knowledge.list` filter by: `since` and `until`,
both inclusive, compared with a document's `dated_at` (its source date, or its write
time when it has none). Pure: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from server.core.datetimes import to_naive_utc, to_naive_utc_second
from server.core.errors import DateRangeEmptyError

# The first and last second a DateTime column holds. A bound outside them is moved to
# the nearer one: it then keeps every row, or none, as the bound it stands for does.
_FIRST = datetime(1970, 1, 1)
_LAST = datetime(2106, 2, 7, 6, 28, 15)


@dataclass(frozen=True)
class DateRange:
    """The bounds as a statement binds them: naive UTC to the second, each inclusive,
    None for an open side."""

    since: datetime | None = None
    until: datetime | None = None

    def holds(self, dated_at: datetime) -> bool:
        """Whether `dated_at` (aware, or naive UTC) is inside the range, as the
        statement's `dated_at >= since AND dated_at <= until` decides it."""
        at = to_naive_utc_second(dated_at)
        return (self.since is None or at >= self.since) and (self.until is None or at <= self.until)


def _bound(at: datetime, *, up: bool) -> datetime:
    """`at` as naive UTC on a whole second of the column: a lower bound rounds up and
    an upper bound down, so a fraction of a second never admits a row outside it."""
    try:
        naive = to_naive_utc(at)
    except OverflowError:  # an offset that carries the time past `datetime`'s own range
        return _LAST if at.year > 1 else _FIRST
    if naive < _FIRST:
        return _FIRST
    if naive >= _LAST:
        return _LAST
    whole = naive.replace(microsecond=0)
    return whole + timedelta(seconds=1) if up and whole != naive else whole


def date_range(since: datetime | None, until: datetime | None) -> DateRange | None:
    """The range a request's `since` and `until` name; None when it names neither.
    `DateRangeEmptyError` when `until` is earlier than `since`."""
    if since is None and until is None:
        return None
    if since is not None and until is not None and until < since:
        raise DateRangeEmptyError(
            "until is earlier than since, so no document is inside the range: swap them"
        )
    return DateRange(
        None if since is None else _bound(since, up=True),
        None if until is None else _bound(until, up=False),
    )


__all__ = ["DateRange", "date_range"]
