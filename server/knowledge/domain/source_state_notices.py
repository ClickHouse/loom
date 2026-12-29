"""A source's state notices: one `source.state_changed` per move into or out of a failing
state. Pure: no I/O. The rules: `docs/architecture/document-sources.md`, "State notices".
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
    """The shown status of `detail` when it is failing, else "ok"; None for a status that
    tells neither (a turn stopped before its upstream answered, a newer build's status),
    which leaves the record as it is."""
    status = shown_status(detail)
    if status == CREDENTIAL_REVOKED:
        # The refusal gone on for a day: the same failure, whatever sync health reads.
        return "credential_invalid"
    if status not in KNOWN:
        # A newer build's status: an older replica must not read it as a recovery.
        return None
    if status in _LIMITED:
        # A recovery only once the upstream answered the turn before it stopped.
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
    """The notice the write of `after` sends, recorded in `after["notified"]`. None, the
    recorded state kept, when `after` has no notice state, matches the record, or makes a
    transition sent within `interval_s` and does not wait for a person."""
    state = notice_state(after)
    if state is None:
        return None
    stored = after.get(NOTIFIED)
    stored = stored if isinstance(stored, dict) else {}
    previous = stored.get("state")
    # A source with no record starts ok.
    previous = previous if isinstance(previous, str) and previous else OK
    # Every write with a notice state drops the transitions sent before the window.
    sent = _recent(stored.get("sent"), now - timedelta(seconds=interval_s))
    if stored:
        # A new record, never the stored one: `after` may be a shallow copy that shares it.
        after[NOTIFIED] = {**stored, "sent": sent}
    transition = f"{previous}>{state}"
    # A move that waits for a person has no later write to catch it up, and cannot flap.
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
