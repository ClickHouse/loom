"""The saga steps and the recovery pass that tell the owner of each table or push source an
erasure reached (`server/erasure/domain/owner_notices.py`).

`source_owner.capture` records the notices in the ledger row's `detail` before a step
removes what they are read from: a namespace erasure's runs before its sources retire and
counts each source's live copies across the erased namespaces, their shadows and mirrors;
a person erasure's counts the documents its run recorded, by the source each copy address
names. A run again keeps what the first run recorded. `source_owner.notify` sends each
pending notice once the deletes are done, the outbox's among them, so no step of the saga
deletes the event it enqueues. A notice that cannot be stored fails the step, which runs
again; one with no way to reach its owner is recorded failed and the saga goes on.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from server.core.ch import query_tag
from server.core.datetimes import naive_utc_now
from server.erasure.domain.owner_notices import (
    DETAIL_KEY,
    MAX_NOTICES,
    OwnerNotice,
    captured,
    channel_for,
    encoded,
    failed,
    notices_of,
    settled,
    waiting,
    with_notices,
)
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store.rows import RequestRow
from server.identity.app import admin_mail, mail
from server.knowledge.app import owner_sources
from server.knowledge.app.owner_sources import OwnerSource
from server.knowledge.domain.assigned_source import copy_source_id
from server.memory.app import webhooks
from server.memory.domain.webhook_events import ERASURE_NOTICE

if TYPE_CHECKING:
    from server.erasure.app.speaker_saga import SpeakerRun

log = logging.getLogger(__name__)

# Step names are stored in steps_completed: renaming one reruns it.
CAPTURE_STEP = "source_owner.capture"
NOTIFY_STEP = "source_owner.notify"
# The completed erasures one recovery pass settles, at most.
SETTLE_BATCH = 200  # not a setting: the rest wait for the next pass
# The speaker items whose addresses are the documents a person erasure reached.
_REACHED_KINDS = ("document", "deleted")
# How a ledger row's `detail` holds a webhook notice still waiting for its delivery's end.
_WAITING = '"state":"enqueued"'


def _parsed(text: object) -> dict[str, Any]:
    try:
        detail = json.loads(str(text or "") or "{}")
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def _dumps(detail: Mapping[str, Any]) -> str:
    """`detail` as the ledger stores it, as a speaker run saves its own."""
    return json.dumps(detail, sort_keys=True, separators=(",", ":"))


async def _record(
    org: str, erasure_id: str, reached: Sequence[tuple[OwnerSource, int]]
) -> list[OwnerNotice]:
    """A notice for each source of `reached` whose copies the erasure reached, with the
    channel that tells its owner, MAX_NOTICES at most."""
    reached = [(src, n) for src, n in reached if n > 0]
    if len(reached) > MAX_NOTICES:
        log.warning(
            "erasure %s: owner notices cut to %d of %d sources",
            erasure_id,
            MAX_NOTICES,
            len(reached),
        )
    out: list[OwnerNotice] = []
    for src, documents in reached[:MAX_NOTICES]:
        hook = src.owner_webhook
        if hook and not await webhooks.takes(org, src.namespace, hook, ERASURE_NOTICE):
            hook = ""
        mailbox = bool(
            not hook and mail.can_send() and await admin_mail.owner_mailbox(org, src.registrant)
        )
        notice = OwnerNotice(
            source_id=src.source_id,
            namespace=src.namespace,
            source=src.name,
            documents=documents,
            channel=channel_for(hook, mailbox),
            webhook_id=hook,
        )
        out.append(_noted(erasure_id, notice, captured(notice)))
    return out


def _noted(erasure_id: str, was: OwnerNotice, now: OwnerNotice) -> OwnerNotice:
    """`now`, logged when its state moved from `was`'s."""
    if now.state != was.state:
        log.info(
            "erasure %s: owner notice source_id=%s channel=%s state=%s reason=%s",
            erasure_id,
            now.source_id,
            now.channel,
            now.state,
            now.reason or "-",
        )
    return now


async def _send(org: str, erasure_id: str, notice: OwnerNotice) -> OwnerNotice:
    """A pending notice sent on its channel; any other is returned as it is. A webhook
    notice is enqueued, or fails when the webhook no longer takes it; an email is
    delivered once the mail server takes it."""
    if notice.state != "pending":
        return notice
    if notice.channel == "webhook":
        if not await webhooks.takes(org, notice.namespace, notice.webhook_id, ERASURE_NOTICE):
            return failed(notice, "webhook_missing")
        event_id = await webhooks.announce_notice(
            org,
            notice.namespace,
            notice.webhook_id,
            source=notice.source,
            source_id=notice.source_id,
            documents=notice.documents,
            erasure_id=erasure_id,
        )
        return replace(notice, state="enqueued", event_id=event_id)
    if notice.channel != "mail":
        return notice
    if not mail.can_send():
        return failed(notice, "mail_off")
    # Read again here: the ledger keeps no address.
    registrant = await owner_sources.registrant_of(
        org, notice.namespace, notice.source, notice.source_id
    )
    to = await admin_mail.owner_mailbox(org, registrant)
    if not to:
        return failed(notice, "no_channel")
    sent = await mail.send_owner_notice(
        to,
        source=notice.source,
        namespace=notice.namespace,
        documents=notice.documents,
        erasure_id=erasure_id,
        url=mail.sources_panel_url(notice.namespace),
    )
    return replace(notice, state="delivered") if sent else failed(notice, "mail_refused")


async def _send_all(
    org: str,
    erasure_id: str,
    notices: list[OwnerNotice],
    keep: Callable[[list[OwnerNotice]], Awaitable[None]],
) -> int:
    """Send each pending notice in turn, `keep` given the notices as they stand at the end,
    a failure's included, so a run again sends none twice; returns how many went out."""
    try:
        for i, notice in enumerate(notices):
            notices[i] = _noted(erasure_id, notice, await _send(org, erasure_id, notice))
    finally:
        await keep(notices)
    return sum(n.state in ("enqueued", "delivered") for n in notices)


# ---------------------------------------------------------------- a namespace erasure


async def capture_namespace(org: str, scope: str | Sequence[str], row: RequestRow) -> int:
    """`source_owner.capture` of a namespace erasure over `scope` (its namespaces, their
    shadows and mirrors): a notice for each active table or push source of the scope that
    owns a live copy there, in the row's `detail`."""
    detail = _parsed(row.get("detail"))
    if notices_of(detail) is not None:
        return 0
    namespaces = erasure_mutations.namespaces_of(scope)
    found = await owner_sources.active_in(org, namespaces)
    counts = await owner_sources.copies_in(org, namespaces, [s.source_id for s in found])
    erasure_id = str(row["id"])
    notices = await _record(org, erasure_id, [(s, counts[s.source_id]) for s in found])
    row["detail"] = _dumps(with_notices(detail, notices))
    return 0


async def notify_namespace(org: str, row: RequestRow) -> int:
    """`source_owner.notify` of a namespace erasure: each pending notice its row holds."""
    detail = _parsed(row.get("detail"))
    notices = notices_of(detail) or []

    async def keep(sent: list[OwnerNotice]) -> None:
        row["detail"] = _dumps(with_notices(detail, sent))

    return await _send_all(org, str(row["id"]), notices, keep) if notices else 0


# ---------------------------------------------------------------- a person erasure


async def capture_speaker(run: SpeakerRun) -> int:
    """`source_owner.capture` of a person erasure: a notice for each table or push source
    whose copies the run recorded rewriting or removing, in the run's `detail`."""
    if notices_of(run.detail) is not None:
        return 0
    counts: Counter[str] = Counter()
    for kind in _REACHED_KINDS:
        async for rows in run.recorded(kind, None):
            counts.update(sid for _k, _ns, uri, _v in rows if (sid := copy_source_id(uri)))
    found = await owner_sources.by_ids(run.org, counts) if counts else []
    notices = await _record(run.org, run.erasure_id, [(s, counts[s.source_id]) for s in found])
    run.detail[DETAIL_KEY] = encoded(notices)
    await run.save()
    return 0


async def notify_speaker(run: SpeakerRun) -> int:
    """`source_owner.notify` of a person erasure: each pending notice its run holds."""
    notices = notices_of(run.detail) or []

    async def keep(sent: list[OwnerNotice]) -> None:
        run.detail[DETAIL_KEY] = encoded(sent)
        await run.save()

    return await _send_all(run.org, run.erasure_id, notices, keep) if notices else 0


# ---------------------------------------------------------------- the recovery pass


async def settle(*, limit: int = SETTLE_BATCH) -> int:
    """The completed erasures whose webhook notices wait for their delivery's end, `limit`
    at most, each notice settled by its delivery (`settled`); returns how many rows were
    written. A row's `detail` is written only while it reads as it did, so a run of the
    saga that wrote since keeps its own."""
    written = 0
    with query_tag("erasure.owner_notices.settle"):
        rows = await erasure_ledger.completed_detail_with(_WAITING, limit=limit)
        now = naive_utc_now()
        for r in rows:
            was = str(r["detail"])
            detail = _parsed(was)
            notices = notices_of(detail) or []
            outcomes = await webhooks.notice_outcomes(str(r["org"]), waiting(notices))
            completed = r.get("completed_at")
            expired = completed is not None and completed + webhooks.EVENTS_KEPT <= now
            ended = [settled(n, outcomes.get(n.event_id), expired=expired) for n in notices]
            if ended == notices:
                continue
            for before, after in zip(notices, ended, strict=True):
                _noted(str(r["id"]), before, after)
            await erasure_ledger.rewrite_detail(
                str(r["id"]), was=was, detail=_dumps(with_notices(detail, ended))
            )
            written += 1
    return written
