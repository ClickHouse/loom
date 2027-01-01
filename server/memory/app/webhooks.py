"""Namespace webhooks: the admin ops, and the outbox rows the write paths leave.

A write path calls `announce` after its rows are in: a memory write, or a source's
state write that moved the source into or out of a failing state
(`server/knowledge/app/source_state_notices.py`). For every webhook of the row's
namespace that takes the event, it inserts one outbox row — ids and the identity tuple,
never content — and the memory_webhook_deliver worker POSTs it later
(server/memory/workers/webhook_deliver.py). No network call is made on the request
path. A namespace with no webhook pays no outbox insert; the only
cost is the registry read below, once per process per refresh interval, which
the first write after the interval waits for, 5 seconds at most.

Which namespaces have webhooks is a per-process copy of loom.memory_webhooks,
read again every `memory_webhook_refresh_seconds`: a webhook registered on
another process applies to this one's writes within that interval. A
register or remove here reads it again on the next write, even one made while
a read is under way. A failed read keeps the last copy. A write on a cold copy
waits for the first read; if that read fails, writes announce nothing (noted as
a degradation) until a read lands.

An event's id is derived from what it is (`event_id`), so a repeat of one
event to one webhook shares its id. An announcement never fails the write it
describes: the row is in, so an outbox insert that fails is logged and noted
as a degradation, and that event is not sent. An erasure sends
`source.erasure_notice` to one source's owner webhook (`announce_notice`), and a
notice that is not stored raises, so the erasure step that sends it runs again.

Under the Postgres authority each (event, webhook) is a job of kind `webhook` at
its event id (`server/memory/store/pg_webhook_jobs.py`), enqueued in one transaction
after the write as the outbox row is inserted, and webhook.deliveries reads the
jobs; neither outbox table is read or written. A run's announcement past its lease
enqueues nothing, as its ClickHouse inserts are refused then.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from server.auth import machines
from server.auth.context import current_auth
from server.core import ch, hosts, jobs, naming, pg, rmt_carry
from server.core import webhooks as signed
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import ValidationError
from server.core.logging_config import request_id_var
from server.core.polled_copy import PolledCopy
from server.core.webhook_secrets import webhook_secret_org_prefix, webhook_secret_ref_ok
from server.insights.domain import security_canary as canary
from server.knowledge.domain.assigned_source import OWNER_WEBHOOK_MIGRATION
from server.memory.api.models_webhook import (
    TaggedEvents,
    WebhookDeliveriesInput,
    WebhookDeliveriesOutput,
    WebhookDelivery,
    WebhookInfo,
    WebhookListInput,
    WebhookListOutput,
    WebhookRegisterInput,
    WebhookRegisterOutput,
    WebhookRemoveInput,
    WebhookRemoveOutput,
)
from server.memory.app import provenance
from server.memory.domain.decision_filters import names_people
from server.memory.domain.webhook_events import (
    ERASURE_NOTICE,
    NO_MEMORY,
    REMOVED_REASON,
    SOURCE_NOTICE_MIGRATION,
    STATE_CHANGED,
    EventType,
    NoticeOutcome,
)
from server.memory.store import pg_webhook_jobs
from server.memory.store import webhooks as store
from server.memory.store.rows import next_version
from server.observability import audit, degradations
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

TAG_FILTER_MIGRATION = 422


@dataclass(frozen=True, slots=True)
class Subscription:
    webhook_id: str
    events: frozenset[str]
    require_tag: str = ""

    def accepts(self, event: str, change: Mapping[str, Any]) -> bool:
        """Whether the subscription takes `change` as `event`. A `require_tag` takes a
        change that carries the tag. One that names a person
        (`decision_filters.names_people`) takes it only when the change states its version's
        sensitivity and that is not `high`: a list serves a `high` decision without its
        people tags, so no event selects it by one."""
        if event not in self.events:
            return False
        if not self.require_tag:
            return True
        tags = change.get("tags")
        if not (isinstance(tags, (list, tuple)) and self.require_tag in tags):
            return False
        if not names_people((self.require_tag,)):
            return True
        stated = change.get("sensitivity")
        return stated is not None and stated != "high"


def _subscription(row: Mapping[str, Any]) -> Subscription:
    # Older servers read only events. A filtered webhook subscribes to nothing there.
    tag = str(row["required_tag"])
    events = row["tagged_events"] if tag else row["events"]
    return Subscription(str(row["webhook_id"]), frozenset(events), tag)


Registry = dict[tuple[str, str], tuple[Subscription, ...]]


# ---------------------------------------------------------------- URL rules


def url_schemes() -> tuple[str, ...]:
    return ("http", "https") if settings.memory_webhook_allow_http else ("https",)


async def url_refusal(url: str) -> tuple[str, str]:
    """(why `url` may not receive memory webhooks, "" when it may; the refusal's `reason`,
    "" for none): no user name or password, a host the outbound host allowlist admits while
    `outbound_hosts_mode` is enforce (reason `egress_refused`), https only unless the
    deployment allows http, and a host that resolves to public addresses unless
    memory_webhook_private_hosts names it."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return "the URL is not valid", ""
    if parts.username is not None or parts.password is not None:
        return "the URL may not carry a user name or password", ""
    if settings.outbound_hosts_mode == "enforce" and (refused := hosts.egress_check(host)):
        return refused, hosts.EGRESS_REFUSED
    refusal, *_ = await signed.pinned_target(
        url, schemes=url_schemes(), private_hosts=settings.memory_webhook_private_host_set()
    )
    return refusal, ""


# ---------------------------------------------------------------- the registry copy


async def _read_registry() -> Registry:
    hooks: dict[tuple[str, str], list[Subscription]] = {}
    for r in await store.live_webhooks():
        key = (str(r["org"]), str(r["namespace"]))
        hooks.setdefault(key, []).append(_subscription(r))
    return {k: tuple(v) for k, v in hooks.items()}


# This process's copy of the registry. A failed read keeps the last copy for as
# long as reads fail; before the first read lands there is no copy, and writes
# announce nothing.
_registry: PolledCopy[Registry] = PolledCopy("memory webhooks", _read_registry, log)


def forget_registry() -> None:
    """Read the registry again on the next write, for a change made here."""
    _registry.note_change()


async def _fresh_hooks() -> Registry:
    """This process's copy of the registry, read again once its interval is up.
    A write on a cold copy waits for the first read; if that read fails, writes
    announce nothing (noted as a degradation) until a read lands."""
    hooks = await _registry.get(
        refresh_s=settings.memory_webhook_refresh_seconds, max_stale_s=float("inf")
    )
    if hooks is None:
        degradations.partial("memory.webhook", "registry_unread")
        return {}
    return hooks


async def subscribers(org: str, namespace: str, event: str) -> list[str]:
    """The ids of the namespace's webhooks that take `event`."""
    hooks = await _fresh_hooks()
    return [hook.webhook_id for hook in hooks.get((org, namespace), ()) if event in hook.events]


async def taking(org: str, namespace: str, event: str) -> frozenset[str]:
    """The ids of the namespace's live webhooks that take `event`, read from the registry
    itself, so a webhook registered on another process a moment ago counts."""
    rows = await store.namespace_webhooks(org, namespace)
    return frozenset(str(r["webhook_id"]) for r in rows if event in r["events"])


async def takes(org: str, namespace: str, webhook_id: str, event: str) -> bool:
    """Whether `webhook_id` is a live webhook of the namespace that takes `event`
    (`taking`)."""
    return webhook_id in await taking(org, namespace, event)


async def namespaces_with_hooks(org: str) -> list[str]:
    """The org's namespaces that have a webhook."""
    return sorted(ns for o, ns in await _fresh_hooks() if o == org)


# ---------------------------------------------------------------- announcing


def event_id(webhook_id: str, event: str, change: Mapping[str, Any]) -> str:
    """One id per (webhook, event, memory id, version), per (webhook, erasure) for
    `memory.erased`, per (webhook, erasure, source) for a notice, or per (webhook,
    source, previous state, state, transition time) for a source's state change: a write
    path that announces the same change again (a delete_version check that runs twice)
    repeats the id, and the receiver drops the repeat."""
    parts: tuple[str, ...]
    if event == ERASURE_NOTICE:
        parts = (str(change["erasure_id"]), str(change["memory_id"]))
    elif event == STATE_CHANGED:
        keys = ("source_id", "previous_state", "source_state", "at")
        parts = tuple(str(change[k]) for k in keys)
    else:
        what = change.get("erasure_id") or change.get("memory_id")
        parts = (str(what), str(change.get("version", 0)))
    seed = "|".join((webhook_id, event, *parts))
    return hashlib.sha256(seed.encode()).hexdigest()[:32]


def _outbox_row(
    event: str,
    webhook_id: str,
    change: Mapping[str, Any],
    *,
    actor: str,
    request_id: str,
    now: datetime,
) -> dict[str, Any]:
    return {
        "org": str(change["org"]),
        "namespace": str(change["namespace"]),
        "webhook_id": webhook_id,
        "event_id": event_id(webhook_id, event, change),
        "event_type": event,
        "agent": str(change["agent"]),
        "user_id": str(change["user_id"]),
        "session_id": str(change["session_id"]),
        "memory_key": str(change["memory_key"]),
        "memory_id": str(change["memory_id"]),
        "memory_version": int(change["version"]),
        "actor": actor,
        "request_id": request_id,
        "erasure_id": str(change.get("erasure_id", "")),
        "source_id": str(change.get("source_id", "")),
        "source_state": str(change.get("source_state", "")),
        "previous_state": str(change.get("previous_state", "")),
        "occurred_at": now,
    }


def _actor() -> str:
    """Who made the change: the request's principal, else `worker:<name>` for a
    background pass (the expiry sweep, the delete_version check)."""
    ctx = pass_context.current()
    return provenance.writer_actor() or (f"worker:{ctx.worker}" if ctx else "")


async def announce(
    changes: Sequence[tuple[EventType, Mapping[str, Any]]],
    *,
    actor: str | None = None,
    request_id: str | None = None,
) -> bool:
    """Leave one outbox row per (event, change) and webhook that takes the event,
    in one insert (under the Postgres authority one job each, in one transaction);
    True when a webhook took any change (outbox rows were built),
    whether or not their insert landed. A change is a mapping with the memory's org,
    namespace, agent, user_id, session_id, memory_key, memory_id and version (a memory
    version row is one). A write or revision carries the new version's tags, and its
    sensitivity, for the filter only. Without the tags it reaches unfiltered subscriptions
    alone, and without the sensitivity no subscription whose tag names a person.
    The event's actor and request id come from the call, never
    from the row: a version row's `actor` is its writer's, which a background pass or a
    restore carries forward. `actor` and `request_id` override them. A source's state
    change is a change with its source id, both states and the transition's time
    (`webhook_events.source_change`). A change in a derived shadow (`<namespace>~derived`)
    leaves no event: its row carries a label no receiver was checked against. Never
    raises."""
    changes = [(e, c) for e, c in changes if not naming.is_shadow(str(c.get("namespace", "")))]
    if not changes:
        return False
    rows: list[dict[str, Any]] = []
    try:
        now = naive_utc_now()
        if actor is None:
            actor = _actor()
        if request_id is None:
            request_id = request_id_var.get() or ""
        hooks = await _fresh_hooks()
        rows = [
            _outbox_row(event, hook.webhook_id, c, actor=actor, request_id=request_id, now=now)
            for event, c in changes
            for hook in hooks.get((str(c["org"]), str(c["namespace"])), ())
            if hook.accepts(event, c)
        ]
        if pg.enabled():
            # A run's events land within its lease, as its ClickHouse inserts do: an
            # erasure waits out the lease of a run it fenced, then counts what landed.
            end = rmt_carry.lease_end()
            if rows and end is not None and time.monotonic() >= end:
                raise RuntimeError("the run's lease has ended")
            await jobs.enqueue_many([pg_webhook_jobs.new_job(r) for r in rows])
        else:
            await store.insert_outbox(rows)
    except Exception as e:  # noqa: BLE001 — the write is in; its announcement must not fail it
        degradations.partial("memory.webhook", "not_announced", e)
        log.warning("memory webhooks: %d changes not announced: %s", len(changes), e)
    return bool(rows)


async def announce_erasure(org: str, namespaces: Sequence[str] | None, erasure_id: str) -> None:
    """`memory.erased` once a saga completed: to the webhooks of `namespaces`,
    or of every namespace of the org for a user's erasure (None). The event
    names the erasure, never the user, a key or who asked for it (its actor
    and request id are blank). A user's erasure reaches
    receivers whose namespaces never held the user, so `erasure.status` of a
    user_id saga answers only the org-wide view, never a receiver's token."""
    if namespaces is None:
        namespaces = await namespaces_with_hooks(org)
    await announce(
        [
            ("memory.erased", {"org": org, "namespace": ns, **NO_MEMORY, "erasure_id": erasure_id})
            for ns in namespaces
        ],
        actor="-",
        request_id="",
    )


async def announce_notice(
    org: str,
    namespace: str,
    webhook_id: str,
    *,
    source: str,
    source_id: str,
    documents: int,
    erasure_id: str,
) -> str:
    """`source.erasure_notice` to the one webhook `webhook_id` of `namespace`: the erasure
    reached `documents` copies of the source. Its actor and request id are blank, as
    `memory.erased`'s. Returns the event id; raises when the event is not stored, so the
    erasure step that sends it runs again, and a repeat shares its id."""
    change = {
        "org": org,
        "namespace": namespace,
        **NO_MEMORY,
        "memory_key": source,
        "memory_id": source_id,
        "version": documents,
        "erasure_id": erasure_id,
    }
    row = _outbox_row(
        ERASURE_NOTICE, webhook_id, change, actor="-", request_id="", now=naive_utc_now()
    )
    if pg.enabled():
        await jobs.enqueue_many([pg_webhook_jobs.new_job(row)])
    else:
        await store.insert_outbox([row])
    return str(row["event_id"])


# How long an event's delivery is on record: past it, an event with no end has none.
EVENTS_KEPT = timedelta(days=store.KEEP_DAYS)


async def notice_outcomes(events: Sequence[tuple[str, str]]) -> dict[str, NoticeOutcome]:
    """How the delivery of each of `events`, (org, event id), ended, by event id:
    `delivered`, `removed` (its webhook was removed) or `dead` (given up); an event still
    open, or past `EVENTS_KEPT`, is absent. One statement."""
    if not events:
        return {}
    if pg.enabled():
        ended = await pg_webhook_jobs.ended(events)
    else:
        since = naive_utc_now() - EVENTS_KEPT
        ended = await store.ended_events([eid for _org, eid in events], since=since)
    return {eid: _outcome(status, error) for eid, (status, error) in ended.items()}


def _outcome(status: str, error: str) -> NoticeOutcome:
    if status == "delivered":
        return "delivered"
    return "removed" if error == REMOVED_REASON else "dead"


# ---------------------------------------------------------------- the ops


def _new_webhook_id(org: str, namespace: str, url: str, created_at: datetime) -> str:
    """A registration's own id: the same URL registered again after a remove
    gets a new one, so the removed registration's events stay its own."""
    seed = "|".join((org, namespace, url, created_at.isoformat()))
    return hashlib.sha256(seed.encode()).hexdigest()[:16]


def _info(row: Mapping[str, Any]) -> WebhookInfo:
    ref = str(row["secret_ref"])
    return WebhookInfo(
        webhook_id=str(row["webhook_id"]),
        url=str(row["url"]),
        secret_ref=ref,
        events=list(row["tagged_events"] if row["required_tag"] else row["events"]),
        require_tag=row["required_tag"],
        created_at=row["created_at"],
        secret_present=signed.read_secret(str(row["org"]), ref) is not None,
    )


async def handle_webhook_register(input: WebhookRegisterInput) -> WebhookRegisterOutput:
    tag = ""
    if isinstance(input.events, TaggedEvents):
        # Earlier servers can replace a filtered subscription with a plain list.
        await machines.require_fleet(ch.get_client(), TAG_FILTER_MIGRATION)
        tag = input.events.require_tag
        events: list[EventType] = sorted(set(input.events.types))
    else:
        events = sorted(set(input.events))
    if ERASURE_NOTICE in events:
        # An older build's webhook.list could not read the event type back.
        await machines.require_fleet(ch.get_client(), OWNER_WEBHOOK_MIGRATION)
    if STATE_CHANGED in events:
        # An older build's delivery worker would send the event shaped as a memory event,
        # and its webhook.list could not read the type back: the registration waits until
        # every live replica runs the outbox's source columns.
        await machines.require_fleet(ch.get_client(), SOURCE_NOTICE_MIGRATION)
    if not webhook_secret_ref_ok(input.org, input.secret_ref):
        raise ValidationError(
            "secret_ref must be "
            f"{webhook_secret_org_prefix(input.org)}<letters and digits>, "
            "the name of an environment variable this org owns"
        )
    # The security canary's probes are refused as anyone's are; inside expected_refusals
    # they reach no refusal observer, so their hosts never land on the egress problem.
    expected = canary.is_canary(current_auth(), settings.security_canary_org)
    try:
        async with asyncio.timeout(settings.memory_webhook_ack_timeout_seconds):
            with hosts.expected_refusals() if expected else nullcontext():
                refusal, reason = await url_refusal(input.url)
    except TimeoutError:
        refusal, reason = "the host did not resolve in time", ""
    if reason:
        raise ValidationError(f"url refused: {refusal}", reason=reason)
    if refusal:
        raise ValidationError(f"url refused: {refusal}")
    existing = await store.namespace_webhooks(input.org, input.namespace)
    # Read, then written: two registrations of one new URL at once can both pass, and
    # make two webhooks (one more than the cap at most); webhook.remove takes either.
    # Deliveries already queued belong to the registration that accepted the write.
    # A different filter needs a new id so older events cannot reach it.
    matching = [r for r in existing if r["url"] == input.url]
    if any(r["required_tag"] != tag for r in matching):
        raise ValidationError(
            "This URL uses a different tag filter. Remove that webhook before changing the filter."
        )
    same_url = matching[0] if matching else None
    cap = settings.memory_webhook_max_per_namespace
    if same_url is None and len(existing) >= cap:
        raise ValidationError(f"a namespace holds at most {cap} webhooks; remove one first")
    now = naive_utc_now()
    # The URL registered again keeps its id and replaces its secret_ref and events.
    kept = same_url or {
        "webhook_id": _new_webhook_id(input.org, input.namespace, input.url, now),
        "created_at": now,
    }
    row = {
        "org": input.org,
        "namespace": input.namespace,
        "webhook_id": kept["webhook_id"],
        "url": input.url,
        "secret_ref": input.secret_ref,
        "events": [] if tag else events,
        "required_tag": tag,
        "tagged_events": events if tag else [],
        "created_at": kept["created_at"],
        "is_deleted": 0,
        "version": next_version(),
    }
    await store.insert_webhook(row)
    forget_registry()
    return WebhookRegisterOutput(webhook=_info(row))


async def handle_webhook_list(input: WebhookListInput) -> WebhookListOutput:
    rows = await store.namespace_webhooks(input.org, input.namespace)
    return WebhookListOutput(webhooks=[_info(r) for r in rows])


async def handle_webhook_remove(input: WebhookRemoveInput) -> WebhookRemoveOutput:
    rows = await store.namespace_webhooks(input.org, input.namespace)
    row = next((r for r in rows if r["webhook_id"] == input.webhook_id), None)
    if row is None:
        return WebhookRemoveOutput(removed=False)
    await store.insert_webhook({**row, "is_deleted": 1, "version": next_version()})
    forget_registry()
    return WebhookRemoveOutput(removed=True)


async def handle_webhook_deliveries(input: WebhookDeliveriesInput) -> WebhookDeliveriesOutput:
    if pg.enabled():
        return await _job_deliveries(input)
    rows = await store.namespace_deliveries(
        input.org,
        input.namespace,
        since=naive_utc_now() - timedelta(days=store.KEEP_DAYS),
        webhook_id=input.webhook_id,
        status=input.status or "",
        limit=input.limit,
    )
    return WebhookDeliveriesOutput(
        deliveries=[
            WebhookDelivery(
                event_id=str(r["event_id"]),
                webhook_id=str(r["webhook_id"]),
                event_type=str(r["event_type"]),
                memory_key=str(r["memory_key"]),
                memory_id=str(r["memory_id"]),
                version=int(r["memory_version"]),
                source_id=str(r["source_id"]),
                source_state=str(r["source_state"]),
                previous_state=str(r["previous_state"]),
                occurred_at=r["occurred_at"],
                status=r["status"],
                attempts=int(r["attempts"]),
                next_attempt_at=r["next_attempt_at"],
                last_status=int(r["last_status"]),
                last_error=str(r["last_error"]),
            )
            for r in rows
        ]
    )


async def _job_deliveries(input: WebhookDeliveriesInput) -> WebhookDeliveriesOutput:
    """webhook.deliveries under the Postgres authority: the namespace's webhook jobs,
    `memory.erased` included, kept as long as the outbox keeps its rows."""
    rows = await pg_webhook_jobs.deliveries(
        input.org,
        input.namespace,
        keep_s=timedelta(days=store.KEEP_DAYS).total_seconds(),
        webhook_id=input.webhook_id,
        status=input.status or "",
        limit=input.limit,
    )
    return WebhookDeliveriesOutput(
        deliveries=[
            WebhookDelivery(
                event_id=r["event_id"],
                webhook_id=r["webhook_id"],
                event_type=r["event_type"],
                memory_key=r["memory_key"],
                memory_id=r["memory_id"],
                version=r["memory_version"],
                source_id=r["source_id"],
                source_state=r["source_state"],
                previous_state=r["previous_state"],
                occurred_at=to_naive_utc(r["occurred_at"]),
                status=r["status"],
                attempts=r["attempts"],
                next_attempt_at=to_naive_utc(r["next_attempt_at"]),
                last_status=r["last_status"],
                last_error=r["last_error"],
            )
            for r in rows
        ]
    )


async def webhook_tally(org: str, namespace: str) -> tuple[int, datetime | None]:
    """How many live webhooks the namespace has registered, and the newest registration."""
    return await store.webhook_tally(org, namespace)


def register_audit_subject(inp: WebhookRegisterInput, _response: object) -> dict[str, object]:
    """`webhook.register`'s audit subject: where the namespace's events now go, as the
    URL's scheme, host and port, with the whole URL as its length (a hook URL often carries
    its token in the path or query) and the secret's variable name as sent."""
    parts = urlsplit(inp.url)
    return {
        **audit.input_subject(inp),
        "url_host": f"{parts.scheme}://{parts.netloc}",
        "secret_ref": inp.secret_ref,
        # Event names are fixed. A tag can contain private text.
        "events": inp.events.types if isinstance(inp.events, TaggedEvents) else inp.events,
        "tag_filtered": isinstance(inp.events, TaggedEvents),
    }
