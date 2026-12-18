"""Pure, ClickHouse-free temporal-visibility oracles shared by the
bi-temporal benches (`fama_forgetting.py`, `fact_consolidation.py`,
`mutation_sequence.py`, `temporal_adr_e2e.py`).

A bench decides locally whether a row should have surfaced at a given
world instant before it asserts what Loom returned, so the boundary
semantics are unit-testable without a server and every harness agrees on
what "visible as of T" means.

Both planes read a half-open interval `[valid_from, valid_to)`: a row is
visible at `valid_from` and gone at `valid_to`, so a decision that closes
at the instant its successor opens never overlaps it and leaves no gap.

  * The facts plane (`facts.list`, `facts.traverse`, `facts.path`) tests
    `valid_from <= as_of AND (valid_to IS NULL OR valid_to > as_of)`
    against each triple or edge. It takes `as_of` only: a `known_as_of`
    is refused with `PAST_TIME_UNSUPPORTED`.

  * The memory plane (`memory.get`, `memory.search`, `memory.list`) holds
    versions of a key. Each version carries `valid_at` / `valid_to` (world
    time) and a record stamp (when Loom committed it). `as_of` asks what
    held in the world; `known_as_of` asks what Loom had recorded by then.
    A read takes the newest version recorded at or before `known_as_of`
    (the newest version when it is absent) and serves it only when its
    interval holds `as_of`: `memory_version_as_of`.

Record time is the server's clock; a writer cannot set it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime


def _as_dt(value: datetime | str | None) -> datetime | None:
    """Coerce an ISO-8601 string (or datetime, or None) to a naive UTC
    datetime, matching how the server normalizes its DateTime params.
    Loom stores naive-UTC; a trailing 'Z' or offset is stripped to
    naive so comparisons never mix aware/naive (which would raise)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    text = str(value).strip()
    if not text:
        return None
    if "T" in text or " " in text:
        text = text.replace("Z", "+00:00").replace(" ", "T", 1)
        dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    # Date-only: anchor to start-of-day, matching the server's
    # date-only normalization for valid_from.
    return datetime.fromisoformat(text)


def triple_visible_as_of(
    valid_from: datetime | str | None,
    valid_to: datetime | str | None,
    as_of: datetime | str,
) -> bool:
    """The interval oracle: True iff `[valid_from, valid_to)` holds `as_of`.

    `valid_from` is inclusive and `valid_to` exclusive, as the facts plane
    reads them. NULL bounds mean open on that side."""
    vf = _as_dt(valid_from)
    vt = _as_dt(valid_to)
    at = _as_dt(as_of)
    assert at is not None, "as_of must be a concrete instant"
    if vf is not None and vf > at:
        return False
    if vt is not None and vt <= at:
        return False
    return True


@dataclass(frozen=True)
class MemoryVersion:
    """One recorded version of a memory key: its record stamp (the `version`
    the write answers with, epoch nanoseconds) and its world-time interval."""

    recorded_at: int
    valid_at: datetime | str | None = None
    valid_to: datetime | str | None = None


def memory_version_as_of[V: MemoryVersion](
    versions: Iterable[V],
    as_of: datetime | str,
    known_as_of: int | None = None,
) -> V | None:
    """The version a memory-plane read sees, or None.

    Takes the newest version recorded at or before `known_as_of` (an epoch-
    nanosecond stamp; all versions when None), then returns it only when its
    interval holds `as_of`. A key whose newest known version has ended is
    not answered by an older one."""
    counted = [v for v in versions if known_as_of is None or v.recorded_at <= known_as_of]
    if not counted:
        return None
    head = max(counted, key=lambda v: v.recorded_at)
    return head if triple_visible_as_of(head.valid_at, head.valid_to, as_of) else None


def forgetting_violation(
    *,
    valid_from: datetime | str | None,
    valid_to: datetime | str | None,
    as_of: datetime | str,
    surfaced: bool,
) -> bool:
    """FAMA core: a *violation* is surfacing a memory whose validity
    interval does NOT contain `as_of` — i.e. retrieval relied on an
    invalidated fact. Returns True when the harness saw the row but the
    oracle says the interval is closed at or before `as_of`; a fact that
    surfaces at its own close instant is a violation.

    The symmetric case (oracle says visible but the row was missing) is
    a recall miss, not a forgetting violation; callers score that
    separately so the FAMA metric stays a clean *staleness* signal."""
    expected = triple_visible_as_of(valid_from, valid_to, as_of)
    return surfaced and not expected


def step_field_ok(
    *,
    expected_value: object,
    expected_state: str,
    observed_value: object,
    observed_state: str,
) -> bool:
    """Decide whether one field matches its mutation-step expectation.

    A 'value' state must match the value (with light numeric/string
    coercion so 32 == 32.0 == "32"); any non-'value' state (unknown /
    rejected / absent — i.e. a *cleared* field) is matched on the state
    label alone, since cleared fields carry no comparable value."""
    if expected_state != observed_state:
        return False
    if expected_state != "value":
        return True
    return _values_equal(expected_value, observed_value)


def _values_equal(a: object, b: object) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    # Numeric coercion: 32, 32.0, "32" should all compare equal because
    # the typed-record store splits values across value_number /
    # value_string and re-stringifies through record_json.
    try:
        return float(a) == float(b)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()
