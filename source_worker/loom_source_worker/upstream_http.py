"""The pinned HTTP call to an upstream origin that the sitemap reader, the mapped
reader's HTTP transport and the minimal protocol session over it (`upstream_mcp`) build
on.

The rules hold for every request and nothing relaxes one, a header a caller names
included:

- The origin's name is resolved once, before the first request, and every request goes
  to that one address under the origin's name, so the certificate is verified for the
  name and a later answer of the name server changes nothing. The address must be
  public.
- No redirect is followed, no proxy setting is read, no request is retried, and an
  answer is read uncompressed, so its bound counts the bytes that are parsed.
- A call ends by its deadline: the connection, the headers and every piece of the body.
  Each wait for a connection or for the next bytes ends by `wait_s` as well.
- A credential is a bearer token, or the headers a caller names in its place, sent to
  the origin alone. An origin that answers 401 is asked once more only when the token's
  source holds another token than the one it refused: a minted token it dropped, or a
  token file rotated since. That one retry is part of the call that got the 401: it
  takes no step of the turn's budget share of its own, and waits only the delay between
  requests. A call sent with credential headers is not asked again.

`Spacing` says when each request of a mapped reader may start and by when it ends, and
`SiteTransport` is the transport a reader class sends every request through.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol
from urllib.parse import unquote, urlencode

import httpx

from . import budget
from ._mcp_transport import AddressResolutionError, _is_public
from ._syntax import MAX_METADATA_BYTES, visible_ascii
from .sync_types import ReaderError, StepSpent

# The worker's name in `User-Agent`.
AGENT: Final = "loom-source-worker"
# How long a call waits for a connection, and for the next bytes of an answer, at most
# by default; and the default of a mapped reader's call deadline.
REQUEST_TIMEOUT_S: Final = 30.0
Method = Literal["GET", "HEAD", "POST"]
Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], Awaitable[Address | None]]
# The character sets an answer may declare, by name; any other is not decoded.
_CHARSETS: Final = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "us-ascii": "ascii",
    "iso-8859-1": "iso-8859-1",
    "latin1": "iso-8859-1",
    "windows-1252": "cp1252",
}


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


def loop_time() -> float:
    """The running loop's clock, which a deadline is measured on."""
    return asyncio.get_running_loop().time()


@contextlib.contextmanager
def reader_errors() -> Iterator[None]:
    """Raise the failure of a call to an upstream as the `ReaderError` the turn reads:
    `timeout` for a deadline or a wait that passed, or a name that did not resolve in
    time, and `upstream_unavailable` for any other failure of the name or the
    connection."""
    try:
        yield
    except (TimeoutError, httpx.TimeoutException):
        raise ReaderError("timeout") from None
    except AddressResolutionError as error:
        code: Literal["timeout", "upstream_unavailable"] = (
            "timeout" if error.code == "timeout" else "upstream_unavailable"
        )
        raise ReaderError(code) from None
    except (httpx.HTTPError, OSError):
        raise ReaderError("upstream_unavailable") from None


@dataclass(slots=True)
class _Schedule:
    """The starts of the requests to one upstream, which every spacing shared from one
    keeps: the interval between two starts, the requests that may be in flight at once
    (None for no bound), when the next may start, how many starts were reserved, and
    when the last request started."""

    interval_s: float
    flights: asyncio.Semaphore | None
    next: float = -math.inf
    reserved: int = 0
    started: float = -math.inf


class Spacing:
    """When each request to one upstream may start and by when it ends: `interval_s`
    after the one before it started at the soonest, at most `concurrency` of them in
    flight at once (None for no bound), and `timeout_s` after it starts at the latest.
    A request reserves its start before it waits, so the turns a service runs at once
    keep the one pace. The start of the request reserved last is read on `clock` once
    its wait is over, so the next one is counted from the start it had, never further
    ahead of `clock` than `interval_s`; a request whose wait ended less than `interval_s`
    after the last start, as after one that woke late, waits out the rest. `share`
    answers a spacing on the same schedule that counts its own starts alone (`paced_s`).
    A replay of a recording, which answers each request at once, is spaced with no
    interval and no bound."""

    def __init__(
        self,
        interval_s: float = 0.0,
        *,
        concurrency: int | None = None,
        timeout_s: float = REQUEST_TIMEOUT_S,
        clock: Callable[[], float] = loop_time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        flights = None if concurrency is None else asyncio.Semaphore(concurrency)
        self._schedule = _Schedule(interval_s, flights)
        self.timeout_s = timeout_s
        # The clock its deadlines are read on and the wait it waits with, which a reader
        # pausing on the same deadlines uses too.
        self.clock, self.sleep = clock, sleep
        # The requests this spacing let start.
        self._started = 0

    def share(self) -> Spacing:
        """A spacing on this one's schedule that counts the starts it lets alone: one
        turn's, beside the other turns of one reader class."""
        shared = Spacing(timeout_s=self.timeout_s, clock=self.clock, sleep=self.sleep)
        shared._schedule = self._schedule
        return shared

    def paced_s(self) -> float:
        """`interval_s` for each request it let start: over a run of requests, how long
        after the first of them the pace alone lets the next start at the soonest."""
        return self._started * self._schedule.interval_s

    @contextlib.asynccontextmanager
    async def slot(self, deadline: float) -> AsyncIterator[float]:
        """Hold one request in flight from its start, and answer when it ends:
        `timeout_s` after it starts, never past `deadline`. A wait for another request
        in flight to end raises TimeoutError at `deadline`. A request whose start would
        come at or past `deadline` raises `StepSpent` with its wait and `timeout_s` at
        once, and does not wait."""
        flights = self._schedule.flights
        if flights is None:
            yield await self._start(deadline)
            return
        async with asyncio.timeout_at(deadline):
            await flights.acquire()
        try:
            yield await self._start(deadline)
        finally:
            flights.release()

    async def _start(self, deadline: float) -> float:
        """Reserve the next start, wait for it, and answer when the request ends."""
        schedule = self._schedule
        now = self.clock()
        start = max(now, schedule.next)
        if start > now and start >= deadline:
            raise StepSpent(start - now, self.timeout_s)
        schedule.next = start + schedule.interval_s
        schedule.reserved += 1
        reserved = schedule.reserved
        if start > now:
            await self.sleep(start - now)
            now = self.clock()
        # A clock that moved past the start reserved can read the last start too close:
        # the request before this one woke late.
        while now >= start and (rest := schedule.started + schedule.interval_s - now) > 0:
            if now + rest >= deadline:
                if schedule.reserved == reserved:
                    # The start this request reserved goes back to the schedule.
                    schedule.next = schedule.started + schedule.interval_s
                raise StepSpent(rest, self.timeout_s)
            await self.sleep(rest)
            now = self.clock()
        if schedule.reserved == reserved:
            # No request reserved a later start meanwhile.
            schedule.next = now + schedule.interval_s
        schedule.started = now
        self._started += 1
        return min(deadline, now + self.timeout_s)


class SiteTransport:
    """The transport of a reader class's requests: the one it was given, or one built on
    the first request that reads no proxy setting and retries no request, so `--check`,
    which builds every class and sends nothing, opens nothing. `aclose` closes the one
    it built; one it was given stays open."""

    def __init__(self, given: httpx.AsyncBaseTransport | None) -> None:
        self._transport = given
        self._owned = given is None

    def get(self) -> httpx.AsyncBaseTransport:
        if self._transport is None:
            self._transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        return self._transport

    async def aclose(self) -> None:
        if self._owned and self._transport is not None:
            transport, self._transport = self._transport, None
            await transport.aclose()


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


def charset(headers: httpx.Headers) -> str:
    """The codec of the character set an answer declares, UTF-8 when it declares none.
    A character set outside `_CHARSETS` is not decoded: `protocol`."""
    for parameter in headers.get("content-type", "").split(";")[1:]:
        name, _, value = parameter.partition("=")
        if name.strip().lower() == "charset":
            codec = _CHARSETS.get(value.strip().strip("\"'").lower())
            if codec is None:
                raise ReaderError("protocol")
            return codec
    return "utf-8"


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
        """Raise `rate_limited` for an answer that asks for a wait (`pace`), and
        `upstream_unavailable` for a 5xx."""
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
    under the origin's name. Each wait for a connection or for the next bytes of an
    answer ends after `wait_s`. A failure raises `ReaderError`."""

    def __init__(
        self,
        origin: str,
        transport: httpx.AsyncBaseTransport,
        resolve: Resolver,
        sleep: Callable[[float], Awaitable[None]],
        delay_s: float = 0.0,
        *,
        wait_s: float = REQUEST_TIMEOUT_S,
    ) -> None:
        self.origin = origin
        self._url = httpx.URL(origin)
        self._transport, self._resolve, self._sleep = transport, resolve, sleep
        self._delay_s, self._wait_s = delay_s, wait_s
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
        credential_headers: Mapping[str, str] | None = None,
        media_types: frozenset[str] = frozenset(),
        every_status: bool = False,
        feed: Callable[[bytes], bool] | None = None,
    ) -> Answer:
        """The answer to `method` at `path`, a path and query of the origin, with
        `headers` and, for a POST, `json_body` or the fields of `form`. A body is read
        up to `limit` bytes: a 200's, or with `every_status` every answer's; into the
        answer, or into `feed` until it answers False. With `media_types`, a body of
        another type is not read. `token` answers the bearer token sent with the
        request, and once more after a 401 (`Token`); `credential_headers` are sent in
        place of one. `deadline` is on the running loop's clock and bounds the whole
        call. A header the call sets itself, the credential and the body's type among
        them, replaces one of `headers` in any spelling."""
        if not is_path(path):
            raise ReaderError("protocol")
        sent = httpx.Headers(headers)
        if credential_headers is not None:
            sent.update(credential_headers)
        body = b""
        if json_body is not None:
            body = json.dumps(json_body).encode()
            sent["content-type"] = "application/json"
        elif form is not None:
            body = urlencode(form).encode()
            sent["content-type"] = "application/x-www-form-urlencoded"
        with reader_errors():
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
        headers: httpx.Headers,
        body: bytes,
        limit: int,
        deadline: float,
        media_types: frozenset[str],
        every_status: bool,
        feed: Callable[[bytes], bool] | None,
    ) -> Answer:
        # Each wait of the transport ends by the call's deadline too.
        left = max(deadline - loop_time(), 0.001)
        # Assigned, each replaces a caller's header of that name in any spelling.
        headers["host"] = self._url.netloc.decode("ascii")
        headers["user-agent"] = AGENT
        headers["accept-encoding"] = "identity"
        request = httpx.Request(
            method,
            (await self._pin()).copy_with(raw_path=path.encode("ascii")),
            headers=headers,
            content=body or None,
            extensions={
                "timeout": dict.fromkeys(
                    ("connect", "read", "write", "pool"), min(self._wait_s, left)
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
