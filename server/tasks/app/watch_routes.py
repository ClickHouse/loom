"""``GET /v1/task/watch`` — server-sent events over the task inbox plane
(wake-up layer).

A wake-up hint, never the delivery: the stream replays ``loom.task_events``
rows after a cursor and then waits on the in-process wake-ups
(:mod:`server.tasks.app.wakeups`) between re-reads, so a receiver
learns within a re-read window that its inbox moved and pulls with
``task.pull`` (the claim is the pull); a sender learns that a task it
posted moved and reads ``task.updates``. The tables stay the source of
truth: a client that missed frames reconnects with ``Last-Event-ID`` and
gets everything after it.

GET-shaped like ``/v1/knowledge.download`` (bearer, ``verify_token``, the
handlers' ``_in_scope`` rule): the owner side (``inbox=``) needs writer on
the inbox's owner namespace; the poster side (``posted_by_me=1``) streams
the events of tasks the caller's subject posted. The stream is bounded
(``max_seconds``, ≤ 600) so the proxy's read timeout never cuts it mid
frame, and it writes no ledger row and records no read (it is not a registered
operation; the pulls it wakes are), so an event whose line carries items is
framed without the line's texts (`per_item.events_streamed`). A watch draws
the ``task.updates`` rate buckets once per stream and holds one of its org's
held slots until its last frame. An admitted watch of an inbox in a
restricted namespace leaves a ``namespace.restricted_access`` audit row for
the inbox's owner namespace, as the op gate does for the namespace a request
names.
"""

from __future__ import annotations

import functools
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse

from server.auth import agents, namespace_labels
from server.core import per_item_scope, ratelimit, request_work, tenant_slots
from server.core.listed_names import quoted_name
from server.core.naming import sent_name_refusal
from server.observability import budget
from server.settings import settings
from server.tasks.api.models_task import SEQ_MAX
from server.tasks.app import per_item
from server.tasks.app import wakeups as task_wakeups
from server.tasks.app.common import _err, _role_refused, _warning_read_filters
from server.tasks.domain import cursors as task_cursors
from server.tasks.store.rows import EventPage, TaskEventRow

log = logging.getLogger(__name__)

watch_router = APIRouter()

RETRY_MS = 3000
DEFAULT_HEARTBEAT_SECONDS = 15
MAX_HEARTBEAT_SECONDS = 60
DEFAULT_MAX_SECONDS = 300
MAX_MAX_SECONDS = 600
READ_LIMIT = 200

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    # nginx: do not buffer the stream; the proxy has proxy_buffering off too.
    "X-Accel-Buffering": "no",
    # GZipMiddleware leaves a response alone once Content-Encoding is set, so
    # frames leave the process as they are written instead of after 1 KiB.
    "Content-Encoding": "identity",
}

Reader = Callable[[int], Awaitable[EventPage]]
Waiter = Callable[[str, float], Awaitable[float]]


def frame_event(row: TaskEventRow) -> str:
    """One SSE frame for a ``task_events`` row: ``id`` is the row's ``seq``
    (the cursor a reconnect sends back as ``Last-Event-ID``)."""
    from server.tasks.app.common import _event_payload

    payload = _event_payload(row).model_dump(mode="json")
    return f"id: {int(row['seq'])}\ndata: {json.dumps(payload, default=str)}\n\n"


async def event_stream(
    *,
    key: str,
    since_seq: int,
    heartbeat_seconds: float,
    max_seconds: float,
    read: Reader,
    wait: Waiter = task_wakeups.wait,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[str]:
    """The frames: ``retry`` once, then every event after the cursor, a heartbeat when
    nothing happened for ``heartbeat_seconds``, and an end after ``max_seconds`` so the
    client reconnects with the last id. The heartbeat is an ``id`` frame with no data at
    the bound the reads read to when that is past the client's last id, else a
    ``: keepalive`` comment, and the end sends that ``id`` too: a reconnect resumes past
    the events the reader is not served, and no frame tells of one. ``read(since_seq)``
    is the cursor read; ``wait(key, s)`` blocks until a wake-up on ``key`` or ``s``
    seconds (the helper caps it at its re-read window, so a write on another process is
    caught by the next read)."""
    yield f"retry: {RETRY_MS}\n\n"
    started = clock()
    deadline = started + max_seconds
    last_frame = started
    # Where the next read goes on from, what the stream may show the client, and the
    # client's Last-Event-ID.
    cursor = shown = sent = int(since_seq)
    while True:
        page = await read(cursor)
        for row in page.events:
            sent = int(row["seq"])
            yield frame_event(row)
        cursor, shown = max(cursor, page.read_to), max(shown, page.shown, sent)
        now = clock()
        if now >= deadline:
            if shown > sent:
                yield f"id: {shown}\n\n"
            return  # a busy inbox ends at max_seconds too; the client resumes from its cursor
        if page.events:
            last_frame = now
            continue
        beat_in = heartbeat_seconds - (now - last_frame)
        if beat_in <= 0:
            # An `id` alone sets the client's Last-Event-ID and dispatches no event.
            yield f"id: {shown}\n\n" if shown > sent else ": keepalive\n\n"
            sent, last_frame = shown, now
        # A read that stopped at its pages past events the reader is not served reads on
        # at once: served events may be ahead.
        if page.more or beat_in <= 0:
            continue
        await wait(key, min(beat_in, deadline - now))


async def _bearer_auth(request: Request) -> Any:
    """The verified principal — the HTTP transport's rule: a bearer that is
    present is verified whether or not the deployment requires one (a CI
    server runs with LOOM_AUTH_REQUIRED=false and its tests still mint
    tokens for strangers); a missing bearer is a 401 only when auth is on,
    and None (no principal, every scope check answers yes) otherwise. The stream
    serves task content and takes no audience, so a bot that requires one is
    refused 403 `audience_unsupported`."""
    from server.auth.bearer import missing_bearer, verify_request_bearer

    auth = await verify_request_bearer(request, serves_delegation=True, serves_content=True)
    if auth is None and settings.auth_actually_required():
        raise missing_bearer()
    return auth


# The digits of `SEQ_MAX`, the largest seq a store holds.
_SEQ_DIGITS = len(str(SEQ_MAX))


def _cursor_from(request: Request, since_seq: int) -> int:
    """``Last-Event-ID`` (what the browser or a reconnecting client sends)
    wins over the query parameter; a header that is not ASCII digits is ignored.
    A cursor past `SEQ_MAX` reads as it, from either source: no store holds a
    seq past it, so no event is after either."""
    header = request.headers.get("Last-Event-ID", "").strip()
    if header.isascii() and header.isdigit():
        # Longer than `SEQ_MAX` is past it, and is not converted: `int` refuses a long run.
        digits = header.lstrip("0")
        since_seq = SEQ_MAX if len(digits) > _SEQ_DIGITS else int(digits or "0")
    return _clamp(since_seq, low=0, high=SEQ_MAX)


def _clamp(value: int, *, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


async def _resolve_key(
    org: str, inbox: str, posted_by_me: bool, from_subject: str, auth: Any
) -> tuple[str, str | None, str | None]:
    """(wake-up key, inbox filter, from_subject filter) for the side asked for,
    after the handlers' authorization rule; an inbox watch then draws the owner
    namespace's task.updates bucket, and once admitted leaves the restricted-access row
    for it. A poster watch names no namespace: a wildcard-org token draws the org's
    bucket here, which its early charge could not. An org name past the bound a call may
    send is a 422 for every caller, before any check, slot, bucket or read holds it."""
    from server.auth import tenancy
    from server.identity.app.restricted_access import (
        note_platform_access,
        note_restricted_access,
    )
    from server.tasks.app.common import _in_scope, _poster_cursor_subject
    from server.tasks.store import repo as repo

    if reason := sent_name_refusal("org", org):
        raise _err(422, "VALIDATION_FAILED", f"`org`: {reason}", field="org")
    # The poster side reads no namespace, so this is its only check.
    try:
        await tenancy.acted_for_and_held(org, auth)
    except PermissionError as e:
        message = f"cannot watch org {quoted_name(org)}: {tenancy.refused_because(e, auth)}"
        raise _err(403, "AUTH_INSUFFICIENT", message) from e
    token_org = ratelimit.caller_org(auth)
    if not token_org:
        tenant_slots.hold_until_answered(org)  # a wildcard-org token's, once authorized
    traffic_class = str(getattr(auth, "traffic_class", "") or "")
    person_read = partial(agents.person_read, "task.updates", auth, traffic_class)
    if inbox:
        request_work.ensure()  # where the gate keeps a platform grant's admission
        row = await repo.fetch_inbox_row(org, inbox)
        # Someone who cannot even read the owner namespace gets the unknown-
        # inbox 404 (as task.updates does), so the refusal names no inbox; a
        # reader short of writer already sees the inbox and gets the 403.
        if row is None or not await _in_scope(org, row["owner_namespace"], write=False):
            raise _err(404, "RESOURCE_NOT_FOUND", "inbox not found")
        if not await _in_scope(org, row["owner_namespace"], write=True):
            message = "not a writer on the inbox's owner namespace"
            raise _role_refused(message)
        ratelimit.admit_route(
            "task.updates",
            row["owner_namespace"],
            org=token_org or org,
            actor=ratelimit.bucket_actor(auth, org),
            label="task.watch",
            traffic_class=traffic_class,
            org_tier=not ratelimit.org_charged(),
            person_read=person_read,
        )
        await budget.admit_bot_of(auth, token_org or org)  # its daily cost, as an op's
        await note_restricted_access(
            auth, op="task.watch", org=org, namespace=row["owner_namespace"], transport="http"
        )
        await note_platform_access(auth, op="task.watch", transport="http")
        return task_wakeups.inbox_key(org, inbox), inbox, None
    if not posted_by_me:
        raise _err(422, "VALIDATION_FAILED", "name inbox= or posted_by_me=1")
    ratelimit.admit_route_org(
        "task.updates",
        auth,
        org,
        label="task.watch",
        traffic_class=traffic_class,
        person_read=person_read,
    )
    await budget.admit_bot_of(auth, token_org or org)
    subject = _poster_cursor_subject(org, from_subject)
    return task_wakeups.poster_key(org, subject), None, subject


@watch_router.get("/v1/task/watch")
async def task_watch(
    request: Request,
    org: str,
    inbox: str = "",
    posted_by_me: int = 0,
    since_seq: int = 0,
    heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS,
    max_seconds: int = DEFAULT_MAX_SECONDS,
    from_subject: str = "",
) -> StreamingResponse:
    """Server-sent events: ``task_events`` rows after a cursor for one inbox
    the caller owns, or for the tasks the caller posted. The principal and
    the scope check are resolved here, before the response exists, so a
    refusal is a plain 403 (an unknown inbox, or one whose owner namespace
    the caller cannot read, a 404) with a JSON detail; the
    generator assumes authorization is done."""
    from server.auth.context import set_current_auth
    from server.core.ch import set_query_tag
    from server.identity.app.per_item_facts import request_facts
    from server.tasks.store import repo as repo

    # Not a registry op, so no transport tags this route's reads; the stream's
    # iteration inherits the tag.
    set_query_tag("task.watch")
    auth = await _bearer_auth(request)
    set_current_auth(auth)
    # task.updates' org and credential buckets, once per stream, before anything is read;
    # the org's held slot until the stream ends.
    cls = str(getattr(auth, "traffic_class", "") or "") if auth is not None else ""
    charge = ratelimit.charge_route(
        "task.updates",
        auth,
        traffic_class=cls,
        bot=agents.bot_of(auth),
        person_read=partial(agents.person_read, "task.updates", auth, cls),
    )
    with ratelimit.charged(charge):
        tenant_slots.hold_until_answered(ratelimit.caller_org(auth))
        key, inbox_filter, subject = await _resolve_key(
            org, inbox, bool(posted_by_me), from_subject, auth
        )
        ratelimit.keep_charge()
    warning_scope = _warning_read_filters()
    # The per-item scope of a `task.updates` call, from the facts the op endpoint resolves
    # it from: the check of a labelled line's items admits the readers their lists name.
    facts = request_facts(
        "task.updates",
        auth,
        transport="http",
        sdk=request.headers.get("X-Loom-SDK"),
        read=request.headers.get("X-Loom-Read"),
    )
    scope = per_item_scope.resolve(per_item_scope.CensusClass.READ, None, facts)

    async def read(cursor: int) -> EventPage:
        # The stream lasts up to `MAX_MAX_SECONDS`: each read checks the items' lists anew,
        # under the scope and in a request's work of its own, which that check marks.
        with per_item_scope.bound(scope), request_work.bind(request_work.RequestWork()):
            namespace_labels.renew_items_memo()
            return await repo.events_since(
                org,
                since_seq=cursor,
                lag_s=task_cursors.LAG_SECONDS,
                inbox=inbox_filter,
                from_subject=subject,
                warning_scope=warning_scope,
                limit=READ_LIMIT,
                keep=functools.partial(per_item.events_streamed, org),
            )

    frames = event_stream(
        key=key,
        since_seq=_cursor_from(request, since_seq),
        heartbeat_seconds=_clamp(heartbeat_seconds, low=1, high=MAX_HEARTBEAT_SECONDS),
        max_seconds=_clamp(max_seconds, low=1, high=MAX_MAX_SECONDS),
        read=read,
    )
    return StreamingResponse(frames, media_type="text/event-stream", headers=dict(SSE_HEADERS))


def attach(app: Any) -> None:
    app.include_router(watch_router)
