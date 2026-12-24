"""The saga steps and the recovery pass that tell the owner of each table or push source an
erasure reached (`server/erasure/domain/owner_notices.py`).

`source_owner.capture` records the notices in the ledger row's `detail` before a step
removes what they are read from: a namespace erasure's runs before its sources retire and
counts each source's live copies across the erased namespaces, their shadows and mirrors;
a person erasure's counts the documents its run recorded, by the source each copy address
names. A run again keeps what the first run recorded. `source_owner.notify` sends each
pending notice once the deletes are done, the outbox's among them, so no step of the saga
deletes the event it enqueues. A notice that cannot be stored fails the step, which runs
again; one with no way to reach its owner is recorded failed and the saga goes on. A
webhook notice waits, pending, until every live process delivers it as a notice
(`OWNER_NOTICE_MIGRATION`).

The recovery pass settles each enqueued webhook notice of a completed erasure by its
delivery's end, and sends the notices a completed erasure left pending: one held for the
rollout, or one a build without the notify step completed past.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.auth import machines
from server.core.ch import query_tag
from server.core.datetimes import naive_utc_now
from server.erasure.domain.owner_notices import (
    MAX_NOTICES,
    OWNER_NOTICE_MIGRATION,
    NoticeRecord,
    captured,
    channel_for,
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
# The completed erasures one recovery pass reads, at most.
SETTLE_BATCH = 200  # not a setting: the rest wait for the next pass
# The speaker items whose addresses are the documents a person erasure reached.
_REACHED_KINDS = ("document", "deleted")
# How a ledger row's `detail` holds a notice the recovery pass has work for: one waiting
# for its delivery's end, or one not sent yet.
_OPEN = ('"state":"enqueued"', '"state":"pending"')
# (completed_at, id) of the last row the previous pass read when it read a full batch:
# the next one reads on from it, so rows whose deliveries are still under way do not keep
# a later erasure out. A process that leads anew starts from the first.
_settle_after: tuple[datetime, str] | None = None

_Keep = Callable[[list[NoticeRecord]], Awaitable[None]]


def _parsed(text: object) -> dict[str, Any]:
    try:
        detail = json.loads(str(text or "") or "{}")
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def _dumps(detail: Mapping[str, Any]) -> str:
    """`detail` as the ledger stores it, as a speaker run saves its own."""
    return json.dumps(detail, sort_keys=True, separators=(",", ":"))


def _logged(
    erasure_id: str, was: Sequence[NoticeRecord] | None, now: Sequence[NoticeRecord]
) -> None:
    """One line for each notice of `now` whose state moved from `was`'s, or from pending
    for a notice just recorded (`was` None). The callers log once they wrote `now`."""
    for i, after in enumerate(now):
        if after.state != ("pending" if was is None else was[i].state):
            log.info(
                "erasure %s: owner notice source_id=%s channel=%s state=%s reason=%s",
                erasure_id,
                after.source_id,
                after.channel,
                after.state,
                after.reason or "-",
            )


@dataclass
class _Reach:
    """What a step reads once for all its notices: each namespace's webhooks that take the
    notice, and the address of each account that assigned a source."""

    org: str
    hooks: dict[str, frozenset[str]] = field(default_factory=dict)
    mailboxes: dict[str, str] = field(default_factory=dict)

    async def takes(self, namespace: str, webhook_id: str) -> bool:
        if namespace not in self.hooks:
            self.hooks[namespace] = await webhooks.taking(self.org, namespace, ERASURE_NOTICE)
        return webhook_id in self.hooks[namespace]

    async def mailbox(self, subject: str) -> str:
        if subject not in self.mailboxes:
            self.mailboxes[subject] = await admin_mail.owner_mailbox(self.org, subject)
        return self.mailboxes[subject]


async def _record(
    org: str, erasure_id: str, reached: Sequence[tuple[OwnerSource, int]]
) -> tuple[list[NoticeRecord], dict[str, int]]:
    """A notice for each source of `reached` whose copies the erasure reached, with the
    channel that tells its owner, MAX_NOTICES at most, and the sources past them by
    namespace."""
    reached = [(src, n) for src, n in reached if n > 0]
    cut = dict(Counter(src.namespace for src, _n in reached[MAX_NOTICES:]))
    if cut:
        log.warning(
            "erasure %s: owner notices cut to %d of %d sources",
            erasure_id,
            MAX_NOTICES,
            len(reached),
        )
    reach, mail_on = _Reach(org), mail.can_send()
    out: list[NoticeRecord] = []
    for src, documents in reached[:MAX_NOTICES]:
        hook = src.owner_webhook
        if hook and not await reach.takes(src.namespace, hook):
            hook = ""
        mailbox = bool(not hook and mail_on and await reach.mailbox(src.registrant))
        notice = NoticeRecord(
            source_id=src.source_id,
            namespace=src.namespace,
            source=src.name,
            documents=documents,
            channel=channel_for(hook, mailbox),
            webhook_id=hook,
        )
        out.append(captured(notice))
    return out, cut


async def _send(
    reach: _Reach, erasure_id: str, notice: NoticeRecord, *, ready: bool, registrant: str
) -> NoticeRecord:
    """A pending notice sent on its channel; any other is returned as it is. A webhook
    notice is enqueued once every process delivers it (`ready`), or fails when the
    webhook no longer takes it; an email to the address of `registrant`, the account that
    assigned the source, is delivered once the mail server takes it."""
    if notice.state != "pending":
        return notice
    if notice.channel == "webhook":
        if not ready:
            return notice
        if not await reach.takes(notice.namespace, notice.webhook_id):
            return failed(notice, "webhook_missing")
        event_id = await webhooks.announce_notice(
            reach.org,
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
    to = await reach.mailbox(registrant)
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


async def _send_all(org: str, erasure_id: str, notices: Sequence[NoticeRecord], keep: _Keep) -> int:
    """Send each pending notice in turn, `keep` given the notices as they stand at the
    end, a failure's and a cancellation's included, so a run again sends none twice;
    returns how many went out. The rollout and the registrants are read once."""
    pending = [n for n in notices if n.state == "pending"]
    ready = any(n.channel == "webhook" for n in pending) and await machines.fleet_at_cached(
        OWNER_NOTICE_MIGRATION
    )
    mailed = [n.source_id for n in pending if n.channel == "mail"]
    registrants = await owner_sources.registrants(org, mailed) if mailed and mail.can_send() else {}
    reach, sent = _Reach(org), list(notices)
    try:
        for i, notice in enumerate(sent):
            registrant = registrants.get(notice.source_id, "")
            sent[i] = await _send(reach, erasure_id, notice, ready=ready, registrant=registrant)
    finally:
        await keep(sent)
    return sum(n.state in ("enqueued", "delivered") for n in sent)


# ---------------------------------------------------------------- a namespace erasure


async def capture_namespace(org: str, scope: str | Sequence[str], row: RequestRow) -> int:
    """`source_owner.capture` of a namespace erasure over `scope` (its namespaces, their
    shadows and mirrors): a notice for each active table or push source of the scope that
    owns a live copy there, in the row's `detail`; returns how many it holds."""
    detail = _parsed(row.get("detail"))
    if (kept := notices_of(detail)) is not None:
        return len(kept)
    namespaces = erasure_mutations.namespaces_of(scope)
    found = await owner_sources.active_in(org, namespaces)
    counts = await owner_sources.copies_in(org, namespaces, [s.source_id for s in found])
    erasure_id = str(row["id"])
    notices, cut = await _record(org, erasure_id, [(s, counts[s.source_id]) for s in found])
    row["detail"] = _dumps(with_notices(detail, notices, cut=cut))
    _logged(erasure_id, None, notices)
    return len(notices)


async def notify_namespace(org: str, row: RequestRow, save: Callable[[], Awaitable[None]]) -> int:
    """`source_owner.notify` of a namespace erasure: each pending notice its row holds,
    what was sent written by `save`, the running checkpoint, before the step ends however
    it ends."""
    detail = _parsed(row.get("detail"))
    notices = notices_of(detail) or []
    erasure_id = str(row["id"])

    async def keep(sent: list[NoticeRecord]) -> None:
        row["detail"] = _dumps(with_notices(detail, sent))
        await save()
        _logged(erasure_id, notices, sent)

    return await _send_all(org, erasure_id, notices, keep) if notices else 0


# ---------------------------------------------------------------- a person erasure


async def capture_speaker(run: SpeakerRun) -> int:
    """`source_owner.capture` of a person erasure: a notice for each table or push source
    whose copies the run recorded rewriting or removing, in the run's `detail`; returns
    how many it holds."""
    if (kept := notices_of(run.detail)) is not None:
        return len(kept)
    counts: Counter[str] = Counter()
    for kind in _REACHED_KINDS:
        async for rows in run.recorded(kind, None):
            counts.update(sid for _k, _ns, uri, _v in rows if (sid := copy_source_id(uri)))
    found = await owner_sources.by_ids(run.org, counts) if counts else []
    reached = [(s, counts[s.source_id]) for s in found]
    notices, cut = await _record(run.org, run.erasure_id, reached)
    run.detail.update(with_notices({}, notices, cut=cut))
    await run.save()
    _logged(run.erasure_id, None, notices)
    return len(notices)


async def notify_speaker(run: SpeakerRun) -> int:
    """`source_owner.notify` of a person erasure: each pending notice its run holds."""
    notices = notices_of(run.detail) or []

    async def keep(sent: list[NoticeRecord]) -> None:
        run.detail.update(with_notices({}, sent))
        await run.save()
        _logged(run.erasure_id, notices, sent)

    return await _send_all(run.org, run.erasure_id, notices, keep) if notices else 0


# ---------------------------------------------------------------- the recovery pass


async def settle(*, limit: int = SETTLE_BATCH) -> int:
    """`limit` completed erasures at most whose notices are open, read on from the last
    pass's (`_settle_after`): each enqueued notice settled by its delivery (`settled`),
    each pending one sent, every delete having run. Returns how many rows it rewrote, or
    tried to: a row is written only while its `detail` reads as it did, so a run of the
    saga that wrote since keeps its own."""
    global _settle_after
    with query_tag("erasure.owner_notices.settle"):
        rows = await erasure_ledger.completed_detail_with(_OPEN, after=_settle_after, limit=limit)
        last = rows[-1] if len(rows) == limit else None
        _settle_after = None if last is None else (last["completed_at"], str(last["id"]))
        held: list[tuple[dict[str, Any], dict[str, Any], list[NoticeRecord]]] = []
        for r in rows:
            detail = _parsed(r["detail"])
            held.append((r, detail, notices_of(detail) or []))
        outcomes = await webhooks.notice_outcomes(
            [(str(r["org"]), eid) for r, _d, notices in held for eid in waiting(notices)]
        )
        now = naive_utc_now()
        written = 0
        for r, detail, notices in held:
            completed = r.get("completed_at")
            expired = completed is not None and completed + webhooks.EVENTS_KEPT <= now
            ended = [settled(n, outcomes.get(n.event_id), expired=expired) for n in notices]
            if ended != notices or any(n.state == "pending" for n in notices):
                written += await _settle_row(r, detail, notices, ended)
    return written


async def _settle_row(
    row: Mapping[str, Any],
    detail: dict[str, Any],
    notices: list[NoticeRecord],
    ended: list[NoticeRecord],
) -> bool:
    """A completed erasure's `notices` as `ended` settled them, each pending one sent,
    written over the row while its `detail` reads as it did; whether it asked for the
    write."""
    erasure_id, was = str(row["id"]), str(row["detail"])
    wrote = False

    async def keep(sent: list[NoticeRecord]) -> None:
        nonlocal wrote
        if sent == notices:
            return
        rewritten = _dumps(with_notices(detail, sent))
        await erasure_ledger.rewrite_detail(erasure_id, was=was, detail=rewritten)
        wrote = True
        _logged(erasure_id, notices, sent)

    await _send_all(str(row["org"]), erasure_id, ended, keep)
    return wrote
