"""A source's state notices: one `source.state_changed` per move into or out of a failing
state. Pure: no I/O.

A source's notice state is its shown status (`sync_of_state`, so a governance block reads
`blocked`) when that status is failing (`sync_health.FAILING`), and `ok` otherwise. A
status this build does not know, which a newer build wrote, is neither: it sends nothing
and leaves the record to the next status this build knows. The sync detail keeps the
state the last notice was sent for, `notified: {state, at, sent}`, written with the status
it describes, so each write compares with it and not with the previous status: a write
that changed a status without a notice is caught up by the next write that sends one. A
transition sent within the spacing is not sent again, which holds a flapping source to
one notice each way per spacing; its state is left as it was, so the first write after
the spacing catches up. A move into a state that starts no turn until a person acts is
sent within the spacing too: no write follows it to catch it up, and only the person's
act can end it, so it cannot flap.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.knowledge.domain.source_worker_schedule import rate_limited
from server.knowledge.domain.sources import sync_of_state
from server.knowledge.domain.sync_health import FAILING, KNOWN

OK: Final = "ok"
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
    """The shown status when it is failing, else "ok": a never-run, ok, importing,
    rate-limited or budget-unavailable status reads "ok", and so does a worker source's
    rate-limited turn, which waits out the limit (`source_worker_schedule.rate_limited`).
    None for a status this build does not know (`sync_health.KNOWN`)."""
    status: str = sync_of_state(detail).get("status", "")
    if status not in KNOWN:
        return None
    if status not in FAILING or rate_limited(status, detail.get("reason")):
        return OK
    return status


def noted(
    after: dict[str, Any], now: datetime, interval_s: int, *, waits_for_person: bool = False
) -> Notice | None:
    """The notice the write of `after` sends, recorded in `after`: its notice state
    against the one `after["notified"]` holds ("ok" with none, so a source starts ok).
    None, the record left as it was, when the state is one this build does not know,
    when they match, or when the same transition was sent within `interval_s` of `now`
    and `after` does not wait for a person (`waits_for_person`: no turn starts until a
    person acts). The record's `sent` keeps only the transitions sent within
    `interval_s`, on every call with a known state."""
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
