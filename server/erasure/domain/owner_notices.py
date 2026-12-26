"""The notice an erasure sends the owner of each table or push source whose copies it
reached, and the receipt's record of it.

A table or push source holds copies of rows its owner keeps in its own system: an erasure
removes or rewrites Loom's copies and leaves the owner's raw records, which only the owner
can erase. Before a step removes what it is read from, the saga records one notice a
source: the source, how many of its copies the erasure reached, and the channel. The
channel is the source's owner webhook when its card names one that takes
`source.erasure_notice`, else an email to the verified address of the account that
assigned the source, else none. After Loom's own deletes, the saga sends each notice, and
the recovery worker later settles a webhook's notice by the delivery's end. The record
names no person: the address is read again when the email is sent. One erasure records
MAX_NOTICES notices at most, and counts the sources past them by namespace.

Pure and I/O-free.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any, Final, Literal, get_args

from server.memory.domain.webhook_events import NoticeOutcome

Channel = Literal["webhook", "mail", "none"]
NoticeState = Literal["pending", "enqueued", "delivered", "failed"]
# Why a notice failed: no channel reached the owner, the owner webhook was removed, gave
# up, or kept no outcome past the delivery records' life, or mail is off or was refused.
FailReason = Literal[
    "no_channel",
    "webhook_missing",
    "webhook_dead",
    "webhook_unknown",
    "mail_off",
    "mail_refused",
]
# The ledger row's `detail` keys the notices are kept under, and the count by namespace of
# the sources past MAX_NOTICES, whose owners are not told.
DETAIL_KEY: Final = "owner_notices"
CUT_KEY: Final = "owner_notices_cut"
# The notices one erasure records, at most: they live in its ledger row.
MAX_NOTICES: Final = 1000  # not a setting: bounds the ledger row's detail
# The build whose delivery worker sends a notice's outbox row as a notice: an older one
# reads it as a memory event, so a webhook notice waits until every live process runs it.
OWNER_NOTICE_MIGRATION: Final = 423

_CHANNELS: frozenset[str] = frozenset(get_args(Channel))
_STATES: frozenset[str] = frozenset(get_args(NoticeState))


@dataclass(frozen=True)
class NoticeRecord:
    """One source's notice: what it tells, how, and how far it got."""

    source_id: str
    # The source's own namespace, where its owner webhook is registered.
    namespace: str
    source: str
    # The source's copies the erasure reached.
    documents: int
    channel: Channel
    webhook_id: str = ""
    state: NoticeState = "pending"
    reason: str = ""
    # The webhook event's id and the time, ISO naive UTC, it was enqueued: its delivery
    # records are kept from then.
    event_id: str = ""
    enqueued_at: str = ""


def channel_for(webhook_id: str, mailbox: bool) -> Channel:
    """The channel of a source whose card names `webhook_id` ('' when it names none, or
    one that no longer takes the notice) and whose assigning account has a verified
    address (`mailbox`)."""
    if webhook_id:
        return "webhook"
    return "mail" if mailbox else "none"


def captured(notice: NoticeRecord) -> NoticeRecord:
    """`notice` as first recorded: a notice with no channel has failed already."""
    if notice.channel == "none":
        return replace(notice, state="failed", reason="no_channel")
    return notice


def failed(notice: NoticeRecord, reason: FailReason) -> NoticeRecord:
    return replace(notice, state="failed", reason=reason)


def enqueued(notice: NoticeRecord, event_id: str, at: datetime) -> NoticeRecord:
    """`notice` enqueued as the webhook event `event_id` at `at` (naive UTC)."""
    return replace(
        notice, state="enqueued", event_id=event_id, enqueued_at=at.isoformat(timespec="seconds")
    )


def settled(
    notice: NoticeRecord,
    outcome: NoticeOutcome | None,
    *,
    kept_from: datetime,
    completed_at: datetime | None,
) -> NoticeRecord:
    """An enqueued webhook notice once its delivery's `outcome` is known: delivered, or
    failed for a webhook removed or given up; one with no outcome fails as unknown once it
    was enqueued at or before `kept_from`, as old as the delivery records kept. A record
    with no enqueue time that parses is dated by its erasure's `completed_at`. Any other
    notice is returned as it is."""
    if notice.state != "enqueued":
        return notice
    if outcome == "delivered":
        return replace(notice, state="delivered")
    if outcome == "removed":
        return failed(notice, "webhook_missing")
    if outcome == "dead":
        return failed(notice, "webhook_dead")
    try:
        since: datetime | None = datetime.fromisoformat(notice.enqueued_at)
    except ValueError:
        since = completed_at
    expired = since is not None and since <= kept_from
    return failed(notice, "webhook_unknown") if expired else notice


def notices_of(detail: Mapping[str, Any]) -> list[NoticeRecord] | None:
    """The notices a ledger row's parsed `detail` holds; None when it holds none, which a
    capture has not run for. An entry that does not parse is left out."""
    raw = detail.get(DETAIL_KEY)
    if not isinstance(raw, list):
        return None
    out: list[NoticeRecord] = []
    for entry in raw:
        try:
            notice = NoticeRecord(
                source_id=str(entry["source_id"]),
                namespace=str(entry["namespace"]),
                source=str(entry["source"]),
                documents=int(entry["documents"]),
                channel=entry["channel"],
                webhook_id=str(entry.get("webhook_id") or ""),
                state=entry["state"],
                reason=str(entry.get("reason") or ""),
                event_id=str(entry.get("event_id") or ""),
                enqueued_at=str(entry.get("enqueued_at") or ""),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if notice.channel in _CHANNELS and notice.state in _STATES:
            out.append(notice)
    return out


def encoded(notices: Iterable[NoticeRecord]) -> list[dict[str, Any]]:
    """`notices` as a ledger row's `detail` keeps them under DETAIL_KEY, each with only its
    set fields."""
    return [{k: v for k, v in asdict(n).items() if v != ""} for n in notices]


def with_notices(
    detail: Mapping[str, Any],
    notices: Iterable[NoticeRecord],
    *,
    cut: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """`detail` with `notices` under DETAIL_KEY, and the sources `cut` past them by
    namespace under CUT_KEY when there are any; a `detail` that holds a cut keeps it."""
    out = {**detail, DETAIL_KEY: encoded(notices)}
    if cut:
        out[CUT_KEY] = dict(sorted(cut.items()))
    return out


def without_notices(detail: str) -> str:
    """A ledger row's `detail` without its notices and its cut count, as the Postgres
    ledger keeps it for a replay after a restore, which sends no notice again. '' when
    nothing else is left; a `detail` that holds neither, or does not decode, as it is."""
    try:
        parsed = json.loads(detail) if detail else None
    except ValueError:
        return detail
    if not isinstance(parsed, dict) or not (DETAIL_KEY in parsed or CUT_KEY in parsed):
        return detail
    kept = {k: v for k, v in parsed.items() if k not in (DETAIL_KEY, CUT_KEY)}
    return json.dumps(kept) if kept else ""


def cut_of(detail: Mapping[str, Any]) -> dict[str, int]:
    """The sources past MAX_NOTICES by namespace that a ledger row's parsed `detail`
    holds; {} for none. An entry that does not parse is left out."""
    raw = detail.get(CUT_KEY)
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for namespace, n in raw.items():
        try:
            out[str(namespace)] = int(n)
        except (TypeError, ValueError):
            continue
    return out


def waiting(notices: Iterable[NoticeRecord]) -> list[str]:
    """The event ids of the notices still waiting for their delivery's end."""
    return [n.event_id for n in notices if n.state == "enqueued" and n.event_id]
