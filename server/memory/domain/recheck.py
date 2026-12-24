"""A recheck time: when a fact is due for a fresh look, without expiring it.

`recheck_at` is when a row is due (NULL = never) and `recheck_after_seconds` the cadence a
confirmation moves it forward by (0 = none). A read derives the state against its clock
(`state`): a due row is still served, and its hit says `recheck_due`. Nothing sweeps a
row when the time passes.

What a version writes (`next_columns`):

- a write that names a recheck field sets it: a cadence is due at now + cadence, or at
  `recheck_at` when both are sent; `recheck_at` alone is one date with no cadence;
  `clear_recheck` drops both;
- a confirmation that names none (a restatement or a new value, an attestation) moves a
  cadence forward to now + cadence, or keeps its date when that is later (a first date
  the writer set), drops a one-off date that has passed and keeps one still ahead;
- every other version (a touch, a lock, a status change) carries both columns.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from server.core.datetimes import to_naive_utc, to_naive_utc_second
from server.memory.domain.temporal_sql import SERVED_STATUSES

RecheckState = Literal["due", "not_due", "not_set"]

# The migration that adds the two columns: tests/unit/test_memory_recheck.py ties it to the file.
MIGRATION = 377

# The longest cadence a writer may set: ten years.
# not a setting: the ops' input schemas, which clients read, carry it as the maximum
MAX_RECHECK_SECONDS = 10 * 365 * 86_400
# What a text line of a due row says beside its key.
RECHECK_NOTE = " (recheck due)"
# What memory.ask's window says beside a due row's type, and its token estimate counts.
WINDOW_LABEL = " (past the recheck time its writer set: it may be out of date)"
# The statuses of a row a read still serves as current: only such a row is due.
DUE_STATUSES = frozenset(SERVED_STATUSES)
# What `current` checks, as SQL over loom.memory's live rows (the worklist's `recheck_due`
# kind, which reads no deleted row).
CURRENT_SQL = (
    f"status IN ({', '.join(repr(s) for s in SERVED_STATUSES)}) AND redacted_at IS NULL"
    " AND (expires_at IS NULL OR expires_at > now())"
    " AND (valid_to IS NULL OR valid_to > now())"
)


def state(recheck_at: Any, now: datetime) -> RecheckState:
    """`due` once `recheck_at` is at or before `now` (naive UTC), `not_due` before it,
    `not_set` for a row with none."""
    if not isinstance(recheck_at, datetime):
        return "not_set"
    return "due" if to_naive_utc(recheck_at) <= now else "not_due"


def _field(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def current(row: Any, now: datetime) -> bool:
    """Whether `row` (a row or a mapping of its columns) is still served as a current fact,
    the only kind that falls due: active or conflicted, not deleted, not redacted (a
    redacted head, an anonymized shell or the restore of a redacted key, holds no text to
    check), not past its expiry or its `valid_to`. A column the read did not select counts
    as unset."""

    def passed(column: str) -> bool:
        at = _field(row, column)
        return isinstance(at, datetime) and to_naive_utc(at) <= now

    status = _field(row, "status") or _field(row, "status_text") or "active"
    return (
        str(status) in DUE_STATUSES
        and _field(row, "tombstoned_at") is None
        and _field(row, "redacted_at") is None
        and not passed("expires_at")
        and not passed("valid_to")
    )


def read_fields(row: Any, now: datetime) -> dict[str, Any]:
    """What a read of `row` serves about its recheck time: the two columns and whether
    the time has passed on a current row (`recheck_due`)."""
    columns = held(row)
    return {
        **columns,
        "recheck_due": state(columns["recheck_at"], now) == "due" and current(row, now),
    }


def passage_fields(heads: Sequence[Any], now: datetime) -> dict[str, Any]:
    """What a read of a passage of a key's memory.set chunks serves about its recheck time,
    from the live heads of that key (`reads.key_recheck_heads`): the writers of the key
    share the chunks, so it is due when one of them is, at the earliest time a current one
    holds. A head past its expiry or `valid_to` is never due, and its time is not the
    passage's."""
    served = [head for head in heads if current(head, now)]
    times = [at for head in served if (at := held(head)["recheck_at"]) is not None]
    return {
        "recheck_at": min(times, default=None),
        "recheck_due": any(state(head_at, now) == "due" for head_at in times),
    }


def names_recheck(request: Any) -> bool:
    """Whether a write request sets or clears the recheck time itself."""
    return (
        bool(getattr(request, "clear_recheck", False))
        or getattr(request, "recheck_at", None) is not None
        or getattr(request, "recheck_after_seconds", None) is not None
    )


def changes(row: Any, request: Any, now: datetime, *, confirmed: bool) -> bool:
    """Whether the request's recheck fields change what the write stores: `next_columns`
    with them differs from `next_columns` without them and from the row's own columns (a
    move onto a row that holds the same time keeps it as it is)."""
    if not names_recheck(request):
        return False
    sent = next_columns(row, request, confirmed=confirmed, now=now)
    return sent not in (next_columns(row, confirmed=confirmed, now=now), held(row))


def held(row: Any) -> dict[str, Any]:
    """The `recheck_at` and `recheck_after_seconds` that `row` (a row, a mapping of its
    columns, or None for no row) holds; a column the read did not select counts as unset."""
    return _columns(_field(row, "recheck_at"), int(_field(row, "recheck_after_seconds") or 0))


def next_columns(
    row: Any, request: Any = None, *, confirmed: bool, now: datetime
) -> dict[str, Any]:
    """The `recheck_at` and `recheck_after_seconds` of a version written over `row` (None
    for a first write) for `request` (the write's input; None names no field). `confirmed`:
    the version restates or replaces the value, or attests it."""
    now = to_naive_utc_second(now)
    if getattr(request, "clear_recheck", False):
        return _columns(None, 0)
    cadence = getattr(request, "recheck_after_seconds", None)
    first = getattr(request, "recheck_at", None)
    if cadence is not None:
        due = now + timedelta(seconds=cadence) if first is None else first
        return _columns(to_naive_utc_second(due), cadence)
    if first is not None:
        return _columns(to_naive_utc_second(first), 0)
    held_at = _field(row, "recheck_at")
    every = int(_field(row, "recheck_after_seconds") or 0)
    if not confirmed:
        return _columns(held_at, every)
    if every > 0:
        due = now + timedelta(seconds=every)
        # A first date the writer set beyond one cadence stays: confirming early never
        # brings the check forward.
        if isinstance(held_at, datetime) and to_naive_utc(held_at) > due:
            due = to_naive_utc(held_at)
        return _columns(due, every)
    if state(held_at, now) == "due":
        return _columns(None, 0)
    return _columns(held_at, 0)


def _columns(recheck_at: datetime | None, recheck_after_seconds: int) -> dict[str, Any]:
    return {"recheck_at": recheck_at, "recheck_after_seconds": recheck_after_seconds}
