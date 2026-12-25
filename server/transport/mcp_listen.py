"""MCP transport — `subscriptions/listen`, the stateless revision's list-changed stream.

A 2026-07-28 client has no session to receive notices on, so it holds one stream open
and is told when a list it agreed to watch changes: one notice per change of the
connection's `tools/list`, `prompts/list` or `resources/list` answer, which a change of
`mcp_toolset` makes. A notice names the list and the subscription only, never a listing
or anything of the caller's: the client lists again with its own token.

The stream holds one of the process's held slots and one of its org's until its last
frame, and of the process's body pool only its request's bytes, at most
`LISTEN_BODY_MAX`. It ends after `LISTEN_MAX_S` or when its token expires or is revoked,
and writes no ledger row. Leaf: it never imports `server.transport.mcp`.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.responses import StreamingResponse

from server.auth.jwt import no_longer_holds
from server.core import admission, tenant_slots
from server.core.errors import LoomServerError
from server.core.hashing import sha256_value
from server.core.ratelimit import caller_org
from server.core.ttl_cache import TtlCache
from server.operations.toolsets import resolve_toolset
from server.tasks.app.watch_routes import SSE_HEADERS
from server.transport.mcp_config import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    META_SUBSCRIPTION_ID,
    SERVER_ERROR,
    _err,
)
from server.transport.mcp_modern import modern_result
from server.transport.mcp_schemas import resolve_schema_profile
from server.transport.mcp_tools import private_listing

# The notices a client may ask for, each with the list it watches.
_WATCHED = {
    "toolsListChanged": "tools/list",
    "promptsListChanged": "prompts/list",
    "resourcesListChanged": "resources/list",
}
SUPPORTED = tuple(_WATCHED)
LISTEN_MAX_S = 600  # not a setting: under the proxy's read timeout, as task.watch's bound
KEEPALIVE_S = 15  # not a setting: the keep-alive comment's interval
# Not a setting: a listen request names its notices and its `_meta`, a few hundred bytes,
# and the request keeps its body, counted in the process's body pool, while it streams.
LISTEN_BODY_MAX = 16 * 1024

Lists = Callable[[str, str | None, str | None], Coroutine[Any, Any, dict[str, Any]]]


async def open_stream(
    req: dict[str, Any],
    *,
    auth: Any,
    listing: dict[str, str | None],
    request: Request,
    lists: Lists,
) -> Response:
    """The stream answering a `subscriptions/listen` request, or its refusal: 413 for a
    body over `LISTEN_BODY_MAX`, 400 for `params.notifications` that is not an object, 429
    when the process's or the org's held slots are all in use. ``lists`` answers a list
    method under the connection's ``listing`` selectors; its digests are taken in the
    context the request opened with, so a connection whose listing follows a request
    header keeps that header's."""
    req_id = req["id"]
    size = len(await request.body())  # read once already: the request keeps it
    if size > LISTEN_BODY_MAX:
        message = f"A subscriptions/listen body holds at most {LISTEN_BODY_MAX} bytes"
        refused = _err(req_id, INVALID_REQUEST, message, {"limit_bytes": LISTEN_BODY_MAX})
        return JSONResponse(refused, status_code=413)
    params = req.get("params")
    asked = params.get("notifications") if isinstance(params, dict) else None
    if not isinstance(asked, dict):
        message = "subscriptions/listen 'params.notifications' must be an object"
        return JSONResponse(_err(req_id, INVALID_PARAMS, message), status_code=400)
    try:
        _hold_slots(auth, size)
    except LoomServerError as e:
        wait = int(e.extra.get("retry_after_s") or 1)
        refused = _err(
            req_id, SERVER_ERROR, "Too many open streams; retry later", {"retry_after_s": wait}
        )
        return JSONResponse(refused, status_code=429, headers={"Retry-After": str(wait)})
    # Unknown keys, and the resource subscriptions Loom does not serve, are not agreed.
    agreed = {name: True for name in SUPPORTED if asked.get(name) is True}
    opened = contextvars.copy_context()
    frames = listen_frames(
        req_id,
        agreed,
        digest=lambda name: listing_digest(_WATCHED[name], listing, lists, opened),
        ended=lambda: token_ended(auth),
        disconnected=request.is_disconnected,
    )
    return StreamingResponse(frames, media_type="text/event-stream", headers=dict(SSE_HEADERS))


def _hold_slots(auth: Any, size: int) -> None:
    """One of the process's held slots and one of the org's, both given back once the
    answer has been sent (the admission's release in `body_limit`), however the stream
    ends. Raises the pool's refusal when either is full. Of the body's reservation it keeps
    the body's ``size`` bytes, which the request holds until the answer has been sent, and
    gives back the parsed size, which the stream never needs: less would not stay given
    back, since the guard reserves a declared length again each time the stream reads
    whether the client left."""
    running = admission.current()
    if running is None or running.nested:
        return
    running.take(admission.HELD)
    tenant_slots.hold_until_answered(caller_org(auth))
    running.settle(size)


def _tick_s() -> float:
    """The settings refresh interval, between 1 s and `KEEPALIVE_S`, as the boot's refresh
    loop bounds it below: a stream never loops without waiting."""
    from server.settings import settings

    return float(min(max(1.0, settings.runtime_overrides_refresh_seconds), KEEPALIVE_S))


# The digest of each listing that is alike for every caller (`cacheScope` public), by its
# list method and the toolset and profile its URL resolves to, kept one tick: the streams
# that watch one listing build it once a tick between them, not once each.
_PUBLIC_DIGESTS: TtlCache[tuple[str, str, str], str] = TtlCache(
    _tick_s, name="transport.mcp_listen_digests"
)


async def listing_digest(
    method: str, listing: dict[str, str | None], lists: Lists, opened: contextvars.Context
) -> str:
    """The digest of ``method``'s answer under the connection's ``listing`` selectors, built
    in a copy of ``opened``, the context the request opened with. A public listing's is
    shared for a tick (`_PUBLIC_DIGESTS`), under the toolset and profile the selectors
    resolve to, so `?toolset=CORE` and no toolset under the default `core` share one. A
    private one follows the request's headers (`private_listing`), so each stream builds
    its own and reads no shared one."""
    toolset, profile = listing["toolset"], listing["schema_profile"]
    key = _public_key(method, toolset, profile)
    if key is not None and (shared := _PUBLIC_DIGESTS.get(key)) is not None:
        return shared
    started = time.monotonic()
    listed: dict[str, Any] = await asyncio.create_task(
        lists(method, toolset, profile), context=opened.copy()
    )
    taken = sha256_value(listed[method.removesuffix("/list")])
    # A settings change during the read may have made the answer private, or moved the
    # toolset or profile it lists away from the key: then it is not shared under that key.
    if (
        key is not None
        and listed.get("cacheScope") == "public"
        and key == _public_key(method, toolset, profile)
    ):
        _PUBLIC_DIGESTS.put(key, taken, started=started)
    return taken


def _public_key(
    method: str, toolset: str | None, profile: str | None
) -> tuple[str, str, str] | None:
    """The key a public listing's digest is shared under: its list method and the toolset
    and profile the selectors resolve to now. None for a private listing."""
    from server.settings import settings

    if private_listing(method, toolset, profile):
        return None
    return (
        method,
        resolve_toolset(toolset, settings.mcp_toolset),
        resolve_schema_profile(profile, settings.mcp_schema_profile),
    )


def token_ended(auth: Any) -> bool:
    """Whether the stream's token would be refused now (`jwt.no_longer_holds`): expired,
    revoked, or unjudgeable because the revocation list is not loaded or is stale (fail
    closed). A request with no token has none to end."""
    return auth is not None and no_longer_holds(auth)


def _frame(message: dict[str, Any]) -> str:
    return f"data: {json.dumps(message, separators=(',', ':'))}\n\n"


async def listen_frames(
    req_id: Any,
    agreed: dict[str, bool],
    *,
    digest: Callable[[str], Awaitable[str]],
    ended: Callable[[], bool],
    disconnected: Callable[[], Awaitable[bool]],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> AsyncIterator[str]:
    """The stream's frames: the acknowledgement naming the agreed notices, then, each tick
    (the settings refresh interval, at most `KEEPALIVE_S`), a notice for each agreed list
    whose digest moved and a keep-alive comment after `KEEPALIVE_S` without a frame. It
    stops when the client disconnects, and ends with the final result after `LISTEN_MAX_S`
    or once ``ended`` says the token no longer holds."""
    tag = {META_SUBSCRIPTION_ID: req_id}
    watched = list(agreed)
    digests = {name: await digest(name) for name in watched}
    yield _frame(
        {
            "jsonrpc": "2.0",
            "method": "notifications/subscriptions/acknowledged",
            "params": {"notifications": agreed, "_meta": tag},
        }
    )
    started = last_frame = clock()
    while True:
        await sleep(_tick_s())
        if await disconnected():
            return
        now = clock()
        if now - started >= LISTEN_MAX_S or ended():
            yield _frame({"jsonrpc": "2.0", "id": req_id, "result": modern_result({"_meta": tag})})
            return
        for name in watched:
            moved = await digest(name)
            if moved != digests[name]:
                digests[name] = moved
                method = f"notifications/{_WATCHED[name].removesuffix('/list')}/list_changed"
                yield _frame({"jsonrpc": "2.0", "method": method, "params": {"_meta": tag}})
                last_frame = now
        if now - last_frame >= KEEPALIVE_S:
            yield ": keepalive\n\n"
            last_frame = now
