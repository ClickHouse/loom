"""A source's state notices: one `source.state_changed` per move into or out of a failing
state. Pure: no I/O.

A source's notice state is its shown status (`shown_status`, so a governance block reads
`blocked`) when that status is failing (`sync_health.FAILING`), and `ok` when the source
synced or its failure was cleared. A token refused as revoked for a day
(`credential_revoked`) reads `credential_invalid`, the refusal it goes on from, so the day
sends nothing. A turn stopped by a rate limit, or by a budget store that did not answer,
is `ok` when it listed or wrote a document first: the upstream answered it. One that
listed and wrote nothing has none, so a failing source whose first call meets a rate
limit is no recovery; nor has a turn held because its upstream did not answer the
fetches, until it wrote a document, so a listing that answers while every fetch fails is
no recovery either; nor has a status this build does not know (`sync_health.KNOWN`),
which a newer build wrote. These send nothing and leave the record to the next status
that has one. The sync detail keeps the state the last notice was sent for,
`notified: {state, at, sent}`, written with the status it describes, so each write
compares with it and not with the previous status: a write that changed a status without
a notice is caught up by the next write that sends one. A transition sent within the
spacing is not sent again, which holds a flapping source to one notice each way per
spacing; its state is left as it was, so the first write after the spacing catches up. A
move into a state that starts no turn until a person acts is sent within the spacing
too: no write follows it to catch it up, and only the person's act can end it, so it
cannot flap.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.knowledge.domain.source_worker_schedule import rate_limited
from server.knowledge.domain.sources import (
    BUDGET_UNAVAILABLE,
    CREDENTIAL_REVOKED,
    dependency_hold_of,
    shown_status,
)
from server.knowledge.domain.sync_health import FAILING, KNOWN

OK: Final = "ok"
# The statuses of a native turn stopped by a rate limit, or by a budget store that did
# not answer: it sent nothing more, and may have listed and written documents first.
_LIMITED: Final = frozenset({"rate_limited", BUDGET_UNAVAILABLE})
# The status of a turn a dependency confirmed down held (`dependency_hold_of`): it charged
# no item, and may have listed and written documents first.
_HELD: Final = "dependency_hold"
# The sync detail key of the last notice: {state, at, sent}, `sent` mapping each
# "<previous>><state>" transition to the time it was last sent.
NOTIFIED: Final = "notified"


@dataclass(frozen=True, slots=True)
class Notice:
    previous: str
    state: str
    # The transition's time, ISO 8601 UTC to the millisecond: the event id is made from it.
    at: str


def notice_state(detail: dict[str, Any]) -> str | None:
    """The shown status when it is failing, else "ok": a never-run or cleared, ok,
    importing or provider-removed status, a rate-limited or budget-unavailable turn that
    listed or wrote a document (a worker source's rate-limited turn,
    `source_worker_schedule.rate_limited`, by the `counts` of its last commit), and a
    turn a dependency held that wrote one or whose hold is not its upstream's. None,
    which leaves the record as it is, for such a limited turn that listed and wrote
    nothing, for a worker commit partway through the turn after one, for a turn its
    upstream's hold stopped before it wrote a document, and for a status this build does
    not know (`sync_health.KNOWN`). `credential_revoked` reads `credential_invalid`."""
    status = shown_status(detail)
    if status == CREDENTIAL_REVOKED:
        # The refusal gone on for a day: the same failure, whatever sync health reads.
        return "credential_invalid"
    if status not in KNOWN:
        return None
    if status in _LIMITED:
        return OK if _counted(detail, "documents_seen", "changed") else None
    if status == _HELD and (dependency_hold_of(detail) or {}).get("dependency") == "upstream":
        # Its upstream was asked and did not answer: a listing alone is no recovery.
        return OK if _counted(detail, "changed") else None
    if rate_limited(status, detail.get("reason")):
        # A commit writes the running turn's counts, but its status only on the turn's last
        # commit (`turn_done`): before that, the counts are of a later turn than the status.
        counts = detail.get("counts")
        if detail.get("turn_done") is not True or not isinstance(counts, dict):
            return None
        return OK if _counted(counts, "listed", "uploaded") else None
    return status if status in FAILING else OK


def _counted(values: dict[str, Any], *keys: str) -> bool:
    """Whether any of `keys` in `values`, a sync detail or a commit's counts, counts a
    document."""
    return any(isinstance(n := values.get(k), int) and n > 0 for k in keys)


def noted(
    after: dict[str, Any], now: datetime, interval_s: int, *, waits_for_person: bool = False
) -> Notice | None:
    """The notice the write of `after` sends, recorded in `after`: its notice state
    against the one `after["notified"]` holds ("ok" with none, so a source starts ok).
    None, the record left as it was, when `after` has no notice state (`notice_state`),
    when they match, or when the same transition was sent within `interval_s` of `now`
    and `after` does not wait for a person (`waits_for_person`: no turn starts until a
    person acts). The record's `sent` keeps only the transitions sent within
    `interval_s`, on every call whose status has a notice state."""
    state = notice_state(after)
    if state is None:
        return None
    record = after.get(NOTIFIED)
    record = record if isinstance(record, dict) else {}
    previous = record.get("state")
    previous = previous if isinstance(previous, str) and previous else OK
    sent = _recent(record.get("sent"), now - timedelta(seconds=interval_s))
    if record:
        # A new record, never the stored one: `after` may be a shallow copy that shares it.
        after[NOTIFIED] = {**record, "sent": sent}
    transition = f"{previous}>{state}"
    if state == previous or (transition in sent and not waits_for_person):
        return None
    at = iso_utc_ms(now)
    after[NOTIFIED] = {"state": state, "at": at, "sent": {**sent, transition: at}}
    return Notice(previous, state, at)


def _recent(sent: object, since: datetime) -> dict[str, str]:
    """The entries of a record's `sent` map sent after `since`; an entry that is not a
    readable time is dropped."""
    if not isinstance(sent, dict):
        return {}
    return {
        k: v
        for k, v in sent.items()
        if isinstance(k, str) and (at := parse_iso_aware(v)) is not None and at > since
    }
