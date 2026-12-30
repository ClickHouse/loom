"""The transport of an org's embedding route (`server.llm.embedding_route`): an org
admin's URL is tenant input, so each call goes to an address vetted here and pinned.

- A public host is reached only at a public address, and under `outbound_hosts_mode`
  enforce only when the allowlist or a platform admin's admission for the org lists it.
- A private host is reached only when a platform admin admitted it for the org with the
  address ranges it approved, and only at an address inside them; never loopback (but
  under `embedding_route_allow_loopback_http`, for development), link-local or an
  instance-metadata address.
- The address is looked up on the event loop and kept `_VET_S`; a lookup that moves it
  builds a new client. Clients are pooled per (org, host, address), each with at most the
  route's concurrency in connections, and a process sends at most that many calls to a
  route at once.
- No redirect, no compressed answer, an answer at most `reply_cap` bytes. The only
  credential sent is the org's own key: never the deployment's key, the gateway's
  bearer, the customer or identity headers.

A call the route does not answer, or answers with a refusal or with anything but the
vectors asked for, raises `RouteFailure` in Loom's own words: never the endpoint's text.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from server.core import hosts, webhooks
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


class RouteFailure(Exception):
    """The route did not serve a call: `why` is Loom's own wording. `busy` is an answer
    asking to wait (429, or 503 with Retry-After) for `retry_after_s`: back-pressure of
    the org's own compute, not an endpoint that changed."""

    def __init__(self, why: str, *, busy: bool = False, retry_after_s: float = 0.0) -> None:
        super().__init__(why)
        self.why = why
        self.busy = busy
        self.retry_after_s = retry_after_s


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


@dataclass(frozen=True)
class Admission:
    """What a platform admin admitted for an org's route: the host, and for a private host
    the address ranges approved for it."""

    host: str = ""
    private: bool = False
    ranges: tuple[str, ...] = ()


def address_refusal(address: str, host: str, admitted: Admission) -> str:
    """Why `address`, which `host` resolved to, is not one the route may reach; '' when
    it is. A private admission's ranges are the only private addresses it reaches."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return f"{host} did not resolve to an IP address"
    if hosts.never_reached(address):
        return f"{host} resolves to a link-local or metadata address"
    if admitted.private and host == admitted.host:
        for spelled in admitted.ranges:
            net = ipaddress.ip_network(spelled, strict=False)
            if ip.version == net.version and ip in net:
                if ip.is_loopback and not settings.embedding_route_allow_loopback_http:
                    return f"{host} resolves to a loopback address"
                return ""
        return f"{host} resolves outside the address ranges admitted for it"
    if not hosts.is_public_address(address):
        return f"{host} resolves to a private or local address no admission for this org names"
    return ""


async def vet(host: str, admitted: Admission) -> tuple[str, str]:
    """(refusal, address): the first address `host` resolves to, every one of which the
    route may reach (`address_refusal`), and for a host the outbound allowlist refuses,
    one the org's admission names. A refusal names no address."""
    if hosts.egress_check(host) and host != admitted.host:
        return f"{host} is not on the outbound host allowlist and not admitted for this org", ""
    try:
        addresses = await hosts.resolve_addresses(host)
    except Exception as e:  # noqa: BLE001 — a name that does not resolve
        return f"{host} does not resolve ({type(e).__name__})", ""
    if not addresses:
        return f"{host} does not resolve", ""
    for address in addresses:
        if refusal := address_refusal(address, host, admitted):
            return refusal, ""
    return "", addresses[0]


@dataclass
class _Held:
    client: httpx.AsyncClient
    loop: asyncio.AbstractEventLoop


# (org, host) -> (address, vetted until): the address each route host was pinned to.
_vetted: dict[tuple[str, str], tuple[str, float]] = {}
# (org, host, address, connections) -> its client, least recently used first.
_clients: OrderedDict[tuple[str, str, str, int], _Held] = OrderedDict()
# (org, generation, loop) -> the calls a process sends the route at once.
_slots: dict[tuple[str, int, int], asyncio.Semaphore] = {}


async def _address(org: str, host: str, admitted: Admission) -> str:
    key = (org, host)
    found = _vetted.get(key)
    if found is not None and found[1] > time.monotonic():
        return found[0]
    refusal, address = await vet(host, admitted)
    if refusal:
        _vetted.pop(key, None)
        raise RouteFailure(refusal)
    _vetted[key] = (address, time.monotonic() + _VET_S)
    return address


def _client(org: str, host: str, address: str, connections: int) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    key = (org, host, address, connections)
    held = _clients.get(key)
    if held is not None and held.loop is loop:
        _clients.move_to_end(key)
        return held.client
    client = hosts.egress_client(
        follow_redirects=False,
        verify=webhooks.tls(),
        limits=httpx.Limits(max_connections=connections, max_keepalive_connections=connections),
    )
    _clients[key] = _Held(client, loop)
    # The org's clients at another address or width: its host moved, or its route changed.
    for old in [k for k in _clients if k[:2] == (org, host) and k != key]:
        _close(_clients.pop(old))
    while len(_clients) > _MAX_CLIENTS:
        _close(_clients.popitem(last=False)[1])
    return client


def _close(held: _Held) -> None:
    if held.loop is asyncio.get_running_loop():
        from server.core.background import detached_task

        detached_task(held.client.aclose(), name="embedding-route-client-close")


def _slot(org: str, generation: int, concurrency: int) -> asyncio.Semaphore:
    key = (org, generation, id(asyncio.get_running_loop()))
    slot = _slots.get(key)
    if slot is None:
        for old in [k for k in _slots if k[0] == org and k[1] != generation]:
            del _slots[old]
        slot = _slots[key] = asyncio.Semaphore(concurrency)
    return slot


@dataclass(frozen=True)
class Call:
    """One request to an org's route: the endpoint, its key and admission, and what the
    deployment's embedder sends for the texts."""

    org: str
    generation: int
    base_url: str
    key: str
    concurrency: int
    admitted: Admission
    model: str
    dimensions: int | None
    dim: int
    timeout_s: float


async def post(call: Call, texts: list[str]) -> tuple[list[list[float]], int]:
    """The vectors of `texts`, in order, and the tokens the answer says it counted (0 for
    none). Raises RouteFailure."""
    url = endpoint_url(call.base_url)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" and not (
        parts.scheme == "http"
        and settings.embedding_route_allow_loopback_http
        and call.admitted.private
        and host == call.admitted.host
    ):
        raise RouteFailure("the endpoint is not https")
    address = await _address(call.org, host, call.admitted)
    port = f":{parts.port}" if parts.port else ""
    literal = f"[{address}]" if ":" in address else address
    pinned = urlunsplit((parts.scheme, literal + port, parts.path, "", ""))
    payload: dict[str, Any] = {"model": call.model, "input": texts, "encoding_format": "float"}
    if call.dimensions:
        payload["dimensions"] = call.dimensions
    headers = {
        "Host": host + port,
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
    }
    if call.key:
        headers["Authorization"] = f"Bearer {call.key}"
    client = _client(call.org, host, address, call.concurrency)
    async with _slot(call.org, call.generation, call.concurrency):
        try:
            async with asyncio.timeout(call.timeout_s):
                body = await _send(client, pinned, payload, headers, host, call, texts)
        except TimeoutError:
            raise RouteFailure(f"no answer within {call.timeout_s:g} s") from None
        except httpx.TransportError as e:
            raise RouteFailure(f"no answer ({type(e).__name__})") from None
    return _vectors(body, call, len(texts))


async def _send(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    host: str,
    call: Call,
    texts: list[str],
) -> bytes:
    # The name TLS checks; it also tells the egress hook the address was vetted (`vet`).
    extensions = {"sni_hostname": host}
    timeout = httpx.Timeout(call.timeout_s, connect=settings.embedding_route_connect_timeout_s)
    async with client.stream(
        "POST",
        url,
        content=json.dumps(payload).encode(),
        headers=headers,
        timeout=timeout,
        extensions=extensions,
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
        cap = reply_cap(len(texts), call.dim)
        answer = bytearray()
        async for chunk in resp.aiter_bytes():  # identity: the bytes as sent
            answer += chunk
            if len(answer) > cap:
                raise RouteFailure(f"answered more than {cap} bytes")
    return bytes(answer)


def _retry_after(resp: httpx.Response) -> float | None:
    """The answer's Retry-After in whole seconds, at most a minute; None without one."""
    value = (resp.headers.get("retry-after") or "").strip()
    if not value.isascii() or not value.isdigit():
        return 1.0 if resp.status_code == 429 else None
    return float(min(60, max(1, int(value))))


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
