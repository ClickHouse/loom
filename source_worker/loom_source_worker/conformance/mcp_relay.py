"""A loopback relay in front of a source's MCP endpoint, which the MCP conformance suite
runs its read-only scenarios through: the suite never holds the credential, and no
request that could write reaches the upstream.

The relay listens on a loopback address alone, for the run's life, at a random path that
only the URL it yields names, and answers 404 on any other, so a process on the host
that cannot read the suite's command line, which carries that URL, cannot send a request
the credential is added to. It answers 403 to a request whose `Host` is not its own
address and port, as one from a browser page that rebinds its name to the loopback
address is, and to one that carries an `Origin`, which a browser adds and the suite does
not. Each POST body is read as one JSON-RPC message. A request whose method is outside
RELAYED is answered `-32601` and never sent, and a notification or a response outside it
is dropped: the suite's tool scenarios call tools by test names, and a real upstream may
hold a tool of such a name that writes.
What is sent on is the message the relay read, written again, with an `Mcp-Method`
header that names its method, so an upstream that parses a body another way (one with a
repeated key, say) or routes on the header reads the method the relay checked.
Requests go to the upstream, the session's GET and DELETE included, by the rules of the
worker's outbound MCP client: the endpoint's name is resolved to a public address at
each request and the request is sent to that address, no redirect is followed, no proxy
setting is read, and the credential is added as a bearer token. Only the protocol's own
headers pass either way. An answer, an event stream included, is passed back as it
arrives; a redirect, or an upstream that cannot be reached, is answered 502.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import secrets
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any, Final

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .._mcp_transport import PROTOCOL_HEADERS, AddressResolutionError, resolve_public_address

# The methods sent on to the upstream: the handshake, a liveness probe and the tool list.
RELAYED: Final = frozenset({"initialize", "notifications/initialized", "ping", "tools/list"})
NOT_RELAYED: Final = -32601  # JSON-RPC's "method not found"
MAX_BODY_BYTES: Final = 32_768  # not a setting: the worker's MCP client's bound on a request
REQUEST_TIMEOUT_S: Final = 30.0  # not a setting: a connection, a write, a pool wait
# The request headers sent on as the suite sent them: the protocol's, but for the two that
# mirror the body. The relay sets `Mcp-Method` from the message it checked and sends no
# `Mcp-Name`: no relayed method names a tool, a resource or a prompt.
_SENT_HEADERS: Final = PROTOCOL_HEADERS - {"mcp-method", "mcp-name"}
_ANSWERED_HEADERS: Final = frozenset({"content-type", "mcp-session-id", "mcp-protocol-version"})
_STARTUP_S: Final = 10.0  # not a setting: how long the relay waits for its listener to start

Resolver = Callable[[str], Awaitable[ipaddress.IPv4Address | ipaddress.IPv6Address | None]]


class _Unreachable(Exception):
    """The upstream cannot be asked: its name resolves to no public address."""


class _Upstream:
    """The relay's outbound leg to one endpoint, over `client`."""

    def __init__(self, url: str, token: str, client: httpx.AsyncClient, resolve: Resolver) -> None:
        self._url = httpx.URL(url)
        self._token = token
        self._client = client
        self._resolve = resolve

    async def send(
        self, method: str, headers: dict[str, str], body: bytes, checked: str | None
    ) -> httpx.Response:
        """The upstream's answer, streaming, from the address its name resolves to now.
        `checked` is the method of the message `body` holds, None for a GET or a DELETE."""
        host = self._url.raw_host.decode("ascii")
        address = await self._resolve(host)
        if address is None:
            raise _Unreachable
        sent = {name: value for name, value in headers.items() if name in _SENT_HEADERS}
        sent.update({"host": self._url.netloc.decode("ascii"), "accept-encoding": "identity"})
        if checked is not None:
            sent["mcp-method"] = checked
        if self._token:
            sent["authorization"] = f"Bearer {self._token}"
        request = self._client.build_request(
            method,
            self._url.copy_with(host=str(address)),
            headers=sent,
            content=body,
            extensions={"sni_hostname": host},
        )
        return await self._client.send(request, stream=True)


def _refused(message: Any) -> Response | None:
    """The relay's own answer to a message it does not send on; None for one it does."""
    if not isinstance(message, dict):
        return Response(status_code=400)
    method = message.get("method")
    if isinstance(method, str) and method in RELAYED:
        return None
    if isinstance(method, str) and "id" in message:
        error = {"code": NOT_RELAYED, "message": "not relayed"}
        return JSONResponse({"jsonrpc": "2.0", "id": message["id"], "error": error})
    return Response(status_code=202)


def _app(upstream: _Upstream, netloc: str, path: str) -> Starlette:
    """The relay's app at `path`, served at `netloc`, its address and port as a `Host`
    names them."""

    async def mcp(request: Request) -> Response:
        if request.headers.get("host", "").lower() != netloc or "origin" in request.headers:
            return Response(status_code=403)
        body = b""
        checked: str | None = None  # the method of the message sent on
        if request.method == "POST":
            read = b""
            async for chunk in request.stream():
                read += chunk
                if len(read) > MAX_BODY_BYTES:
                    return Response(status_code=413)
            try:
                message = json.loads(read)
                # The upstream gets the message checked below, written again, not the bytes.
                body = json.dumps(message, separators=(",", ":")).encode()
            except (ValueError, RecursionError):
                return Response(status_code=400)
            if (refused := _refused(message)) is not None:
                return refused
            checked = message["method"]
        try:
            answer = await upstream.send(request.method, dict(request.headers), body, checked)
        except (_Unreachable, AddressResolutionError, httpx.HTTPError, OSError):
            return Response(status_code=502)
        if 300 <= answer.status_code < 400:
            await answer.aclose()
            return Response(status_code=502)
        headers = {
            name: value for name, value in answer.headers.items() if name in _ANSWERED_HEADERS
        }
        return StreamingResponse(
            answer.aiter_bytes(),
            status_code=answer.status_code,
            headers=headers,
            background=BackgroundTask(answer.aclose),
        )

    return Starlette(routes=[Route(path, mcp, methods=["GET", "POST", "DELETE"])])


class _Server(uvicorn.Server):
    """A server that leaves the process's signal handlers alone: the run it serves is
    one step of a command, which keeps its own."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@contextlib.asynccontextmanager
async def relay(
    url: str,
    token: str = "",
    *,
    host: str = "127.0.0.1",
    transport: httpx.AsyncBaseTransport | None = None,
    resolve: Resolver = resolve_public_address,
) -> AsyncIterator[str]:
    """Serve the relay to the MCP endpoint at `url` at `http://<host>:<ephemeral
    port>/mcp/<random>` while the context is open, and yield that URL. `token` is the
    bearer token the relay adds, '' for none. `host` is a loopback address, or
    ValueError; `transport` and `resolve` are what the upstream's requests are sent with
    and its name resolved with, the worker's own unless a test passes others."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("the relay binds a loopback address") from None
    if not address.is_loopback:
        raise ValueError("the relay binds a loopback address")
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.bind((host, 0))
        port = listener.getsockname()[1]
        netloc = f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"
        path = f"/mcp/{secrets.token_urlsafe(16)}"
        client = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(retries=0, trust_env=False),
            trust_env=False,
            follow_redirects=False,
            # An event stream may stay idle as long as the run lasts.
            timeout=httpx.Timeout(REQUEST_TIMEOUT_S, read=None),
        )
        async with client:
            config = uvicorn.Config(
                _app(_Upstream(url, token, client, resolve), netloc, path),
                lifespan="off",
                log_config=None,
                access_log=False,
                proxy_headers=False,
                server_header=False,
                http="h11",
                timeout_graceful_shutdown=1,
            )
            server = _Server(config)
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(_STARTUP_S):
                    while not server.started:
                        if serving.done():
                            serving.result()
                            raise OSError("the relay stopped before it listened")
                        await asyncio.sleep(0.01)
                yield f"http://{netloc}{path}"
            finally:
                server.should_exit = True
                await serving
