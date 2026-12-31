"""The transport of an org's embedding route (`server.llm.embedding_route`). The org
admin's URL is tenant input, so each call goes to an address vetted against the org's
admission (`hosts.vet_host_addresses`) and pinned, with no redirect, no compressed answer
and a capped reply, and the org's own key as its only credential. Anything but the vectors
asked for raises `RouteFailure` in Loom's own words, never the endpoint's text
(docs/architecture/embedding-routes.md).

A process sends a route at most the route's concurrency at once, and runs at most
`calls_at_once` route calls at once, each holding a reply buffer of up to `reply_cap`
bytes. A call that cannot start within its timeout for want of either, or that spent most
of its timeout waiting to start, is busy, not the route's failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import math
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit

import httpx

from server.core import hosts, webhooks
from server.core.hosts import Admission
from server.core.tenant_pool import TenantPool
from server.settings import settings

# not a setting: how long a vetted address is kept before its host is looked up again
_VET_S = 60.0
# not a setting: the most route clients a process keeps open; the least recently used close
_MAX_CLIENTS = 256
# not a setting: the share of a reply that is not the vectors (the JSON around them)
_REPLY_SLACK = 64 * 1024
# not a setting: the bytes one vector number takes at most in a JSON answer
_NUMBER_BYTES = 32
# not a setting: the reply size one request's vectors are kept within
_REPLY_TARGET = 3 * 1024 * 1024
# not a setting: the most inputs one request carries, whatever the width
_MAX_INPUTS = 256
# Why a call this process had no room to send in time is busy.
_NO_ROOM = "had no free call in this process in time"


class RouteFailure(Exception):
    """The route did not serve a call: `why` is Loom's own wording. `busy` is an answer
    asking to wait (429, or 503 with Retry-After) for `retry_after_s`, or a call this
    process had no room to send in time: back-pressure, not an endpoint that changed.
    `timed_out`: the endpoint did not answer within the call's timeout."""

    def __init__(
        self,
        why: str,
        *,
        busy: bool = False,
        retry_after_s: float = 0.0,
        timed_out: bool = False,
    ) -> None:
        super().__init__(why)
        self.why = why
        self.busy = busy
        self.retry_after_s = retry_after_s
        self.timed_out = timed_out


def route_inputs(dim: int) -> int:
    """The most inputs one request to a route carries at width `dim`: as many as a 3 MiB
    reply holds at `_NUMBER_BYTES` a number, at most `_MAX_INPUTS`."""
    return max(1, min(_MAX_INPUTS, _REPLY_TARGET // (max(1, dim) * _NUMBER_BYTES)))


def reply_cap(inputs: int, dim: int) -> int:
    """The most bytes a reply of `inputs` vectors of width `dim` may take."""
    return inputs * dim * _NUMBER_BYTES + _REPLY_SLACK


def endpoint_url(base_url: str) -> str:
    """The embeddings URL of an API root."""
    parts = urlsplit(base_url.strip())
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/embeddings", "", ""))


@dataclass
class _Held:
    client: httpx.AsyncClient
    loop: asyncio.AbstractEventLoop
    # Requests on the client that have not ended: a retired client closes after the last.
    calls: int = 0
    retired: bool = False


class _Gate:
    """The calls a process has in flight to one route, admitted in arrival order.
    A call waits while its own route's `concurrency` are in flight, so after a change the
    calls that started before it and those after it never run more than the larger number
    at once."""

    def __init__(self) -> None:
        self.busy = 0
        # Held by the call let in next: a send's next batch waits behind a call that came
        # first, so a long send cannot keep its slot from the route's other calls.
        self.turn = asyncio.Lock()
        self.freed = asyncio.Event()

    @contextlib.asynccontextmanager
    async def slot(self, concurrency: int) -> AsyncIterator[None]:
        async with self.turn:
            while self.busy >= concurrency:
                self.freed.clear()
                await self.freed.wait()
            self.busy += 1
        try:
            yield
        finally:
            self.busy -= 1
            self.freed.set()


# (org, role, host) -> (address, vetted until, admission): the address each route's host
# was pinned to and the admission it was vetted against. A pin serves only that admission,
# so one route's pin never vouches for another's, nor for a changed admission.
_vetted: dict[tuple[str, str, str], tuple[str, float, Admission]] = {}
# (org, role, host, address) -> its client, least recently used first.
_clients: OrderedDict[tuple[str, str, str, str], _Held] = OrderedDict()
# (org, role, loop) -> the calls a process has in flight to the route.
_gates: dict[tuple[str, str, int], _Gate] = {}
# (width, loop) -> the route calls a process runs at once, every route's.
_buffers: dict[tuple[int, int], TenantPool] = {}


def calls_at_once() -> int:
    """The most route calls a process runs at once: as many reply buffers of the widest
    reply (`_REPLY_TARGET` plus its slack) as `embedding_route_reply_buffer_mb` holds."""
    buffer = settings.embedding_route_reply_buffer_mb * 1024 * 1024
    return max(1, int(buffer // (_REPLY_TARGET + _REPLY_SLACK)))


def _new_client() -> httpx.AsyncClient:
    # Room for any route's calls at once: the route's own bound is its gate's, so a
    # concurrency change keeps the client.
    connections = settings.embedding_route_max_concurrency
    return hosts.egress_client(
        follow_redirects=False,
        verify=webhooks.tls(),
        limits=httpx.Limits(max_connections=connections, max_keepalive_connections=connections),
    )


def _client(org: str, role: str, host: str, address: str) -> _Held:
    loop = asyncio.get_running_loop()
    # A client per route: its gate lets in no more calls than the client has connections.
    key = (org, role, host, address)
    held = _clients.get(key)
    if held is not None and held.loop is loop:
        _clients.move_to_end(key)
        return held
    held = _clients[key] = _Held(_new_client(), loop)
    # The route's client at another address: its host moved.
    for old in [k for k in _clients if k[:3] == (org, role, host) and k != key]:
        _retire(_clients.pop(old))
    while len(_clients) > _MAX_CLIENTS:
        _retire(_clients.popitem(last=False)[1])
    return held


def _retire(held: _Held) -> None:
    """Close `held` once no request is on it: closing a client cuts off its requests."""
    held.retired = True
    if not held.calls:
        _close(held)


def _close(held: _Held) -> None:
    if held.loop is asyncio.get_running_loop():
        from server.core.background import detached_task

        detached_task(held.client.aclose(), name="embedding-route-client-close")


def _gate(org: str, role: str) -> _Gate:
    key = (org, role, id(asyncio.get_running_loop()))
    gate = _gates.get(key)
    if gate is None:
        gate = _gates[key] = _Gate()
    return gate


def _buffer() -> TenantPool:
    key = (calls_at_once(), id(asyncio.get_running_loop()))
    found = _buffers.get(key)
    if found is None:
        _buffers.clear()
        found = _buffers[key] = TenantPool(lambda: key[0])
    return found


@dataclass(frozen=True)
class Call:
    """One request to an org's route: the endpoint, its key and admission, and what the
    deployment's embedder sends for the texts."""

    org: str
    base_url: str
    key: str
    # The calls at once this process sends the route.
    concurrency: int
    admitted: Admission
    model: str
    dimensions: int | None
    dim: int
    timeout_s: float
    role: str = "served"
    # False for a verification's call: a client of its own, closed after, and no gate, so
    # the live route's pool and bound are left as they are.
    pooled: bool = True


def _bracketed(host: str) -> str:
    """`host` as a URL or a Host header spells it: an IPv6 literal in brackets."""
    return f"[{host}]" if ":" in host else host


def _plain_http_refusal(scheme: str, host: str, address: str, admitted: Admission) -> str:
    """Why a call may not go to `address` with `scheme`; '' when it may: https, or plain
    http to a loopback address of a private host admitted for the org with loopback
    (`embedding_route_allow_loopback_http`)."""
    if scheme == "https":
        return ""
    loopback = ipaddress.ip_address(address).is_loopback
    if (
        scheme == "http"
        and loopback
        and admitted.loopback
        and admitted.private
        and host == admitted.host
    ):
        return ""
    return "the endpoint is not https"


class _Target(NamedTuple):
    """Where a call's requests go: `url` on the vetted `address`, the endpoint's `host` in
    the Host header (`host_header`) and as the name TLS checks (`extensions`)."""

    url: str
    host: str
    address: str
    host_header: str
    extensions: dict[str, str]


async def _target(call: Call) -> _Target:
    """The call's endpoint at an address vetted against the org's admission
    (`hosts.vet_host_addresses`), looked up again at most every `_VET_S`, and at once when
    the call's admission is not the pin's: a revoked or narrowed admission holds from the
    next call. A host that still resolves to its pinned address keeps it: round-robin DNS
    answers in a new order, and a new address would move the route to a new client."""
    parts = urlsplit(endpoint_url(call.base_url))
    host = (parts.hostname or "").lower()
    key = (call.org, call.role, host)
    pinned = _vetted.get(key)
    if pinned is not None and pinned[1] > time.monotonic() and pinned[2] == call.admitted:
        address = pinned[0]
    else:
        refusal, addresses = await hosts.vet_host_addresses(
            host, name_address=False, admission=call.admitted
        )
        if refusal:
            _vetted.pop(key, None)
            raise RouteFailure(refusal)
        address = pinned[0] if pinned is not None and pinned[0] in addresses else addresses[0]
        _vetted[key] = (address, time.monotonic() + _VET_S, call.admitted)
    if why := _plain_http_refusal(parts.scheme, host, address, call.admitted):
        raise RouteFailure(why)
    port = f":{parts.port}" if parts.port else ""
    url = urlunsplit((parts.scheme, _bracketed(address) + port, parts.path, "", ""))
    # The name TLS checks; it also tells the egress hook the address was vetted.
    return _Target(url, host, address, _bracketed(host) + port, {"sni_hostname": host})


async def post(call: Call, texts: list[str]) -> tuple[list[list[float]], int]:
    """The vectors of `texts`, in order, and the tokens the answer says it counted (0 for
    none). Raises RouteFailure."""
    target = await _target(call)
    payload: dict[str, Any] = {"model": call.model, "input": texts, "encoding_format": "float"}
    if call.dimensions:
        payload["dimensions"] = call.dimensions
    headers = {
        "Host": target.host_header,
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
    }
    if call.key:
        headers["Authorization"] = f"Bearer {call.key}"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + call.timeout_s
    count = len(texts)
    async with _started(call, deadline):
        # A request left less than half the timeout by its wait to start is not the
        # route's failure when it runs out.
        waited = deadline - loop.time() < call.timeout_s / 2
        if not call.pooled:
            async with _new_client() as client:
                body = await _timed(client, target, payload, headers, call, count, deadline, waited)
            return _vectors(body, call, count)
        held = _client(call.org, call.role, target.host, target.address)
        held.calls += 1
        try:
            body = await _timed(
                held.client, target, payload, headers, call, count, deadline, waited
            )
        finally:
            held.calls -= 1
            if held.retired and not held.calls:
                _close(held)
    return _vectors(body, call, count)


async def _timed(
    client: httpx.AsyncClient,
    target: _Target,
    payload: dict[str, Any],
    headers: dict[str, str],
    call: Call,
    count: int,
    deadline: float,
    waited: bool,
) -> bytes:
    """`_send` by `deadline` (the loop's time), a transport error a RouteFailure. Running
    out of time is busy when the call `waited` most of it to start."""
    try:
        async with asyncio.timeout_at(deadline):
            return await _send(client, target, payload, headers, call, count)
    except TimeoutError:
        if waited:
            raise RouteFailure(_NO_ROOM, busy=True, retry_after_s=1.0) from None
        raise RouteFailure(f"no answer within {call.timeout_s:g} s", timed_out=True) from None
    except httpx.TransportError as e:
        raise RouteFailure(f"no answer ({type(e).__name__})") from None


@contextlib.asynccontextmanager
async def _started(call: Call, deadline: float) -> AsyncIterator[None]:
    """Hold a place in the route's gate in this process (a pooled call's: a verification's
    takes none) and one of the process's reply buffers, waiting at most until `deadline`
    (the loop's time), which the call's answer shares. A call that waits that long is
    busy: the route answered nothing wrong, this process has the route's calls in
    flight."""
    async with contextlib.AsyncExitStack() as held:
        try:
            async with asyncio.timeout_at(deadline):
                if call.pooled:
                    # A route saved under a higher embedding_route_max_concurrency keeps its
                    # number: no more calls go in than the client has connections, so none
                    # times out waiting for one.
                    concurrency = min(call.concurrency, settings.embedding_route_max_concurrency)
                    await held.enter_async_context(_gate(call.org, call.role).slot(concurrency))
                buffers = _buffer()
                await buffers.enter(None, call.org)
                held.callback(buffers.give, call.org)
        except TimeoutError:
            raise RouteFailure(_NO_ROOM, busy=True, retry_after_s=1.0) from None
        yield


async def _send(
    client: httpx.AsyncClient,
    target: _Target,
    payload: dict[str, Any],
    headers: dict[str, str],
    call: Call,
    count: int,
) -> bytes:
    timeout = httpx.Timeout(call.timeout_s, connect=settings.embedding_route_connect_timeout_s)
    async with client.stream(
        "POST",
        target.url,
        content=json.dumps(payload).encode(),
        headers=headers,
        timeout=timeout,
        extensions=target.extensions,
    ) as resp:
        status = resp.status_code
        if status in (429, 503) and (wait := _retry_after(resp)) is not None:
            raise RouteFailure(f"asked to wait (HTTP {status})", busy=True, retry_after_s=wait)
        if 300 <= status < 400:
            raise RouteFailure(f"answered a redirect (HTTP {status}), which is not followed")
        if status >= 400:
            raise RouteFailure(f"answered HTTP {status}")
        if resp.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise RouteFailure("answered compressed, which is refused")
        cap = reply_cap(count, call.dim)
        answer = bytearray()
        async for chunk in resp.aiter_bytes():  # identity: the bytes as sent
            answer += chunk
            if len(answer) > cap:
                raise RouteFailure(f"answered more than {cap} bytes")
    return bytes(answer)


def _retry_after(resp: httpx.Response) -> float | None:
    """The answer's Retry-After (whole seconds or an HTTP date) in seconds, from 1 to a
    minute; None without one, except 1 for a 429."""
    value = (resp.headers.get("retry-after") or "").strip()
    if value.isascii() and value.isdigit():
        return float(min(60, max(1, int(value))))
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return 1.0 if resp.status_code == 429 else None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return min(60.0, max(1.0, (when - datetime.now(UTC)).total_seconds()))


def _vectors(body: bytes, call: Call, count: int) -> tuple[list[list[float]], int]:
    try:
        data = json.loads(body)
    except ValueError:
        raise RouteFailure("answered something that is not JSON") from None
    entries = data.get("data") if isinstance(data, dict) else None
    if not isinstance(entries, list) or len(entries) != count:
        raise RouteFailure("answered another number of vectors than it was sent texts")
    if data.get("model") != call.model:
        # Never the answer's own name: it is the endpoint's text.
        raise RouteFailure(f"answered as another model than {call.model}")
    out: dict[int, list[float]] = {}
    for entry in entries:
        slot = entry.get("index") if isinstance(entry, dict) else None
        values = entry.get("embedding") if isinstance(entry, dict) else None
        if type(slot) is not int or not 0 <= slot < count or slot in out:
            raise RouteFailure("answered vectors whose indices are not each input's once")
        if not isinstance(values, list) or len(values) != call.dim:
            width = len(values) if isinstance(values, list) else 0
            raise RouteFailure(f"answered {width} dimensions where {call.dim} were expected")
        try:
            vec = [float(x) for x in values]
        except (TypeError, ValueError):
            raise RouteFailure("answered a vector that is not numbers") from None
        if not all(math.isfinite(x) for x in vec) or not any(vec):
            raise RouteFailure("answered a zero or non-finite vector")
        out[slot] = vec
    usage = data.get("usage")
    tokens = 0
    if isinstance(usage, dict):
        counted = usage.get("total_tokens") or usage.get("prompt_tokens")
        tokens = counted if type(counted) is int and counted > 0 else 0
    return [out[i] for i in range(count)], tokens
