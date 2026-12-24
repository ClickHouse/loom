"""The worker's one HTTP call to an upstream origin, which every reader that asks an
origin itself builds on: the sitemap reader, the mapped reader's HTTP transport and the
minimal protocol session over it (`upstream_mcp`).

The rules hold for every request and nothing relaxes one:

- The origin's name is resolved once, before the first request, and every request goes
  to that one address under the origin's name, so the certificate is verified for the
  name and a later answer of the name server changes nothing. The address must be
  public.
- No redirect is followed, no proxy setting is read, no request is retried, and an
  answer is read uncompressed, so its bound counts the bytes that are parsed.
- A call ends by its deadline: the connection, the headers and every piece of the body.
- A credential is a bearer token sent to the origin alone. An origin that answers 401
  is asked once more only when the token's source holds another token than the one it
  refused: a minted token it dropped, or a token file rotated since. That one retry is
  part of the call that got the 401: it takes no step of the turn's budget share of its
  own, and waits only the delay between requests.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol
from urllib.parse import unquote, urlencode

import httpx

from . import budget
from ._mcp_transport import AddressResolutionError, _is_public
from ._syntax import MAX_METADATA_BYTES, visible_ascii
from .sync_types import ReaderError

# The worker's name in `User-Agent`.
AGENT: Final = "loom-source-worker"
# How long a call waits for a connection, and for the next bytes of an answer, at most:
# the default of a call's own deadline.
REQUEST_TIMEOUT_S: Final = 30.0
Method = Literal["GET", "HEAD", "POST"]
_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], Awaitable[_Address | None]]


class Token(Protocol):
    """The bearer token for a call that ends by `deadline`. `refused` is a token the
    origin just answered 401 to: a source that keeps tokens drops it and answers
    another, or the same one when it holds no other."""

    async def __call__(self, deadline: float, refused: str = "", /) -> str: ...


# What a status that is no success says of the one call that got it. A rate limit and an
# outage are read first (`Answer.refuse`).
_STATUS_CODES: Final[Mapping[int, Literal["reconnect_required", "denied", "not_found"]]] = {
    401: "reconnect_required",
    403: "denied",
    404: "not_found",
    410: "not_found",
}


def is_path(value: str) -> bool:
    """Whether `value` is a request path at an origin: one `/`, then visible ASCII
    with no backslash, no fragment and, once decoded, no `.` or `..` segment."""
    if not visible_ascii(value, MAX_METADATA_BYTES) or not value.startswith("/"):
        return False
    if value.startswith("//") or "\\" in value or "#" in value:
        return False
    decoded = unquote(value.split("?", 1)[0])
    return "\\" not in decoded and not {".", ".."} & set(decoded.split("/"))


def media_type(headers: httpx.Headers) -> str:
    declared: str = headers.get("content-type", "")
    return declared.split(";", 1)[0].strip().lower()


@dataclass(frozen=True, repr=False)
class Answer:
    """One answer: its status and headers, and the bytes read of its body. `cut` says
    that the body is longer than the bound it was read to."""

    status: int
    headers: httpx.Headers
    body: bytes = b""
    cut: bool = False

    def pace(self) -> None:
        """Raise for an answer that asks for a wait, which ends the turn."""
        if self.status == 429 or (self.status == 503 and "retry-after" in self.headers):
            raise ReaderError(
                "rate_limited", observation=budget.observation(self.status, self.headers)
            )

    def refuse(self) -> None:
        """Raise for an answer that ends the turn: the origin asks for a wait, or fails."""
        self.pace()
        if self.status >= 500:
            raise ReaderError("upstream_unavailable")


def classify(answer: Answer) -> ReaderError | None:
    """The reader's code for an answer that holds no value, None for a success with its
    whole body. A rate limit carries the answer's status and rate-limit headers alone; a
    redirect is never followed, and like any other status the table does not name it is
    `protocol`."""
    try:
        answer.refuse()
    except ReaderError as e:
        return e
    if answer.status >= 300:
        return ReaderError(_STATUS_CODES.get(answer.status, "protocol"))
    if answer.cut:
        return ReaderError("too_large")
    return None


class PinnedOrigin:
    """The requests of one turn to one origin, one at a time, `delay_s` apart. The
    origin's name is resolved before the first, and each request goes to that address
    under the origin's name. A failure raises `ReaderError`."""

    def __init__(
        self,
        origin: str,
        transport: httpx.AsyncBaseTransport,
        resolve: Resolver,
        sleep: Callable[[float], Awaitable[None]],
        delay_s: float = 0.0,
    ) -> None:
        self.origin = origin
        self._url = httpx.URL(origin)
        self._transport, self._resolve, self._sleep = transport, resolve, sleep
        self._delay_s = delay_s
        self._pinned: httpx.URL | None = None
        self._asked = False
        self._one = asyncio.Lock()

    def path_of(self, link: str) -> str | None:
        """The path and query of `link` when it is a page of this origin, else None."""
        link = link.strip()
        if not visible_ascii(link, MAX_METADATA_BYTES) or "\\" in link:
            return None
        try:
            url = httpx.URL(link)
        except httpx.InvalidURL:
            return None
        if (url.scheme, url.host, url.port, url.userinfo) != (
            "https",
            self._url.host,
            self._url.port,
            b"",
        ):
            return None
        path = url.raw_path.decode("ascii")
        return path if is_path(path) else None

    def foreign(self, link: str) -> bool:
        """Whether `link` is an http or https link to another origin: another scheme,
        host or port than this origin's."""
        try:
            url = httpx.URL(link.strip())
        except httpx.InvalidURL:
            return False
        own = self._url
        return url.scheme in ("http", "https") and (url.scheme, url.host, url.port) != (
            own.scheme,
            own.host,
            own.port,
        )

    async def request(
        self,
        method: Method,
        path: str,
        *,
        limit: int,
        deadline: float,
        headers: Mapping[str, str] | None = None,
        json_body: object | None = None,
        form: Mapping[str, str] | None = None,
        token: Token | None = None,
        media_types: frozenset[str] = frozenset(),
        every_status: bool = False,
        feed: Callable[[bytes], bool] | None = None,
    ) -> Answer:
        """The answer to `method` at `path`, a path and query of the origin, with
        `headers` and, for a POST, `json_body` or the fields of `form`. A body is read
        up to `limit` bytes: a 200's, or with `every_status` every answer's; into the
        answer, or into `feed` until it answers False. With `media_types`, a body of
        another type is not read. `token` answers the bearer token sent with the
        request, and once more after a 401 (`Token`). `deadline` is on the running
        loop's clock and bounds the whole call."""
        if not is_path(path):
            raise ReaderError("protocol")
        sent = dict(headers or {})
        body = b""
        if json_body is not None:
            body = json.dumps(json_body).encode()
            sent["content-type"] = "application/json"
        elif form is not None:
            body = urlencode(form).encode()
            sent["content-type"] = "application/x-www-form-urlencoded"
        try:
            async with asyncio.timeout_at(deadline), self._one:
                if self._asked:
                    await self._sleep(self._delay_s)
                self._asked = True
                bearer = ""
                if token is not None:
                    bearer = await token(deadline)
                    sent["authorization"] = f"Bearer {bearer}"
                answer = await self._send(
                    method, path, sent, body, limit, deadline, media_types, every_status, feed
                )
                if token is None or answer.status != 401:
                    return answer
                fresh = await token(deadline, bearer)
                if fresh == bearer:
                    return answer
                await self._sleep(self._delay_s)
                sent["authorization"] = f"Bearer {fresh}"
                return await self._send(
                    method, path, sent, body, limit, deadline, media_types, every_status, feed
                )
        except (TimeoutError, httpx.TimeoutException):
            raise ReaderError("timeout") from None
        except AddressResolutionError as error:
            code: Literal["timeout", "upstream_unavailable"] = (
                "timeout" if error.code == "timeout" else "upstream_unavailable"
            )
            raise ReaderError(code) from None
        except (httpx.HTTPError, OSError):
            raise ReaderError("upstream_unavailable") from None

    async def _pin(self) -> httpx.URL:
        """The origin at the one address this turn asks."""
        if self._pinned is None:
            address = await self._resolve(self._url.host)
            # A name with no address and a name with an address inside a private
            # network are both no origin to ask.
            if address is None or not _is_public(address):
                raise ReaderError("upstream_unavailable")
            self._pinned = self._url.copy_with(host=str(address))
        return self._pinned

    async def _send(
        self,
        method: Method,
        path: str,
        headers: dict[str, str],
        body: bytes,
        limit: int,
        deadline: float,
        media_types: frozenset[str],
        every_status: bool,
        feed: Callable[[bytes], bool] | None,
    ) -> Answer:
        # Each wait of the transport ends by the call's deadline too.
        left = max(deadline - asyncio.get_running_loop().time(), 0.001)
        request = httpx.Request(
            method,
            (await self._pin()).copy_with(raw_path=path.encode("ascii")),
            headers={
                **headers,
                "host": self._url.netloc.decode("ascii"),
                "user-agent": AGENT,
                "accept-encoding": "identity",
            },
            content=body or None,
            extensions={
                "timeout": dict.fromkeys(
                    ("connect", "read", "write", "pool"), min(REQUEST_TIMEOUT_S, left)
                ),
                "sni_hostname": self._url.host,
            },
        )
        response = await self._transport.handle_async_request(request)
        try:
            status, headers_read = response.status_code, response.headers
            if (
                (status != 200 and not every_status)
                or method == "HEAD"
                or (media_types and media_type(headers_read) not in media_types)
            ):
                return Answer(status, headers_read)
            if headers_read.get("content-encoding", "identity").strip().lower() != "identity":
                raise ReaderError("protocol")
            if not isinstance(response.stream, httpx.AsyncByteStream):
                raise ReaderError("protocol")
            declared = headers_read.get("content-length", "")
            if feed is None and declared.isdecimal() and int(declared) > limit:
                return Answer(status, headers_read, cut=True)
            read_body, read = bytearray(), 0
            async for chunk in response.stream:
                within = chunk[: limit - read]
                read += len(chunk)
                if feed is None:
                    read_body += within
                elif within and not feed(within):
                    break
                if read > limit:
                    return Answer(status, headers_read, bytes(read_body), cut=True)
            return Answer(status, headers_read, bytes(read_body))
        finally:
            await response.aclose()
