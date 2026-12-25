"""A source's state notices: one `source.state_changed` per move into or out of a failing
state. Pure: no I/O.

A source's notice state is its shown status (`sync_of_state`, so a governance block reads
`blocked`) when that status is failing (`sync_health.FAILING`), and `ok` otherwise. The
sync detail keeps the state the last notice was sent for, `notified: {state, at, sent}`,
written with the status it describes, so each write compares with it and not with the
previous status: a write that changed a status without a notice is caught up by the next
write that sends one. A transition sent within the spacing is not sent again, which holds
a flapping source to one notice each way per spacing; its state is left as it was, so the
first write after the spacing catches up.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from server.core.datetimes import iso_utc_ms, parse_iso_aware
from server.knowledge.domain.sources import sync_of_state
from server.knowledge.domain.sync_health import FAILING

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


def notice_state(detail: dict[str, Any]) -> str:
    """The shown status when it is failing, else "ok": a never-run, ok, importing,
    rate-limited or budget-unavailable status reads "ok"."""
    status = sync_of_state(detail).get("status", "")
    return status if status in FAILING else OK


def noted(after: dict[str, Any], now: datetime, interval_s: int) -> Notice | None:
    """The notice the write of `after` sends, recorded in `after`: its notice state
    against the one `after["notified"]` holds ("ok" with none, so a source starts ok).
    None, the record left as it was, when they match or the same transition was sent
    within `interval_s` of `now`. The record's `sent` keeps only the transitions sent
    within `interval_s`, on every call."""
    record = after.get(NOTIFIED)
    record = record if isinstance(record, dict) else {}
    previous = record.get("state")
    previous = previous if isinstance(previous, str) and previous else OK
    sent = _recent(record.get("sent"), now - timedelta(seconds=interval_s))
    if record:
        record["sent"] = sent
    state = notice_state(after)
    transition = f"{previous}>{state}"
    if state == previous or transition in sent:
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
