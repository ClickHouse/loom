"""The record of a document source's last probe, kept as `probe` in its sync state, and
the rule that says when the next scheduled probe is due.

A probe ends `ok`; `failed`, when the upstream refused it, did not answer or did not know
a person the source reads; `timeout`, when it ran past its bound; `unconfigured`, when the
source's kind has no probe; or `skipped`, when the upstream budget refused it or its store
did not answer, so no call went out, or the upstream throttled it. `failures` counts the
probes in a row that ended `failed` or `timeout`: `ok` resets it, as does a turn that
ended ok since the last probe (`standing`, which the source's sync answer shows too), and
a skipped or unconfigured probe, which says nothing of whether the upstream works, leaves
it. The reason is a fixed code, never the upstream's text, which can name private items.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, cast, get_args

from server.core.datetimes import parse_iso_aware

ProbeStatus = Literal["ok", "failed", "timeout", "unconfigured", "skipped"]
STATUSES: Final = frozenset(get_args(ProbeStatus))
# The sync statuses whose sources the scheduled probes visit: a failed turn, and an
# upstream API its admin turned off.
PROBED_STATUSES: Final = frozenset({"failed", "upstream_disabled"})
REASONS: Final = frozenset(
    {
        "",
        "budget_unavailable",
        "credential_invalid",
        "credential_refused",
        "kind_unsupported",
        "rate_limited",
        "timeout",
        "unknown_user",
        "unreachable",
        "upstream_disabled",
    }
)
# A probe is due once its record is this share of the probe interval old, so a pass that
# starts a little early still probes.
DUE_SHARE: Final = 0.9
_COUNTED: Final = frozenset({"failed", "timeout"})


@dataclass(frozen=True, slots=True)
class ProbeRecord:
    status: ProbeStatus
    # When the probe ended: ISO UTC, to the second.
    at: str
    # The probes in a row that ended failed or timeout.
    failures: int
    reason: str = ""


def record_of(value: object) -> ProbeRecord | None:
    """The record a stored `probe` holds; None when there is none or it is malformed: a
    status outside `STATUSES`, an `at` that is not an ISO time with its offset, or a
    `failures` that is not an int of 0 or more (a bool is refused). A reason outside
    `REASONS`, a code a later build writes, reads as '' with the status kept."""
    if not isinstance(value, dict):
        return None
    status, at, failures, reason = (value.get(k) for k in ("status", "at", "failures", "reason"))
    if not isinstance(status, str) or status not in STATUSES:
        return None
    if not isinstance(at, str) or parse_iso_aware(at) is None:
        return None
    if type(failures) is not int or failures < 0:
        return None
    code = reason if isinstance(reason, str) and reason in REASONS else ""
    return ProbeRecord(cast(ProbeStatus, status), at, failures, code)


def recorded_at(last: ProbeRecord | None) -> datetime | None:
    """When `last` was recorded; None for no record or an unreadable time."""
    return None if last is None else parse_iso_aware(last.at)


def is_due(at: datetime | None, now: datetime, interval_s: float) -> bool:
    """Whether something last done at `at` (a probe recorded, the candidates read) is done
    again at `now`: when never done, or `DUE_SHARE` of `interval_s` ago or earlier."""
    return at is None or now - at >= timedelta(seconds=DUE_SHARE * interval_s)


def standing(last: ProbeRecord | None, last_ok_at: object) -> ProbeRecord | None:
    """`last` as it stands: `last_ok_at`, the sync state's stamp of the last turn that
    ended ok, ends the run of failures `last` counts when it is the later, so a source that
    recovered after its last probe counts none."""
    if last is None or last.failures == 0:
        return last
    probed_at, ok_at = recorded_at(last), parse_iso_aware(last_ok_at)
    if probed_at is None or ok_at is None or ok_at <= probed_at:
        return last
    return replace(last, failures=0)


def next_record(
    last: ProbeRecord | None,
    status: ProbeStatus,
    reason: str,
    now: datetime,
    last_ok_at: object = None,
) -> ProbeRecord:
    """The record after a probe that ended `status` at `now`, counting from `last` as it
    stands (`standing`): a failure after a recovery counts from one."""
    held = standing(last, last_ok_at)
    failures = 0 if held is None else held.failures
    if status in _COUNTED:
        failures += 1
    elif status == "ok":
        failures = 0
    at = now.astimezone(UTC).replace(microsecond=0).isoformat()
    return ProbeRecord(status, at, failures, reason)


def as_detail(record: ProbeRecord) -> dict[str, Any]:
    """`record` as the sync state stores it."""
    return {
        "status": record.status,
        "at": record.at,
        "failures": record.failures,
        "reason": record.reason,
    }
