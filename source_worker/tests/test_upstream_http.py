"""The pinned HTTP call to an upstream origin: the class an answer keeps, what a
request carries, the headers it sets over a caller's, its credential headers among them,
the deadline that bounds the whole call, and when each request of a mapped reader starts
and ends (`Spacing`)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from loom_source_worker.budget import observation
from loom_source_worker.sync_types import ReaderError, StepSpent
from loom_source_worker.upstream_http import AGENT, Answer, PinnedOrigin, Spacing, classify
from mapped_fakes import ORIGIN, PIN, TOKEN, Origin, json_answer


def _origin(site: Origin) -> PinnedOrigin:
    return PinnedOrigin(ORIGIN, site, site.resolve, site.sleep)


def _soon(seconds: float = 30) -> float:
    return asyncio.get_running_loop().time() + seconds


async def _token(deadline: float, refused: str = "", /) -> str:
    return TOKEN


@pytest.mark.parametrize(
    ("status", "headers", "code"),
    [
        (401, {}, "reconnect_required"),
        (403, {}, "denied"),
        (404, {}, "not_found"),
        (410, {}, "not_found"),
        (429, {}, "rate_limited"),
        (503, {"retry-after": "5"}, "rate_limited"),
        (500, {}, "upstream_unavailable"),
        (503, {}, "upstream_unavailable"),
        (302, {"location": "https://elsewhere.example.net/"}, "protocol"),
        (418, {}, "protocol"),
    ],
)
def test_an_answer_keeps_its_class(status: int, headers: dict[str, str], code: str) -> None:
    """Fails when a status is read as another class: a credential the origin no longer
    takes, a denial, a missing document, a wait, an outage and anything else."""
    refused = classify(Answer(status, httpx.Headers(headers), b"text of the origin"))
    assert refused is not None and refused.code == code
    assert str(refused) == code


def test_a_success_is_no_refusal_unless_cut_short() -> None:
    assert classify(Answer(200, httpx.Headers(), b"{}")) is None
    cut = classify(Answer(200, httpx.Headers(), b"{", cut=True))
    assert cut is not None and cut.code == "too_large"


def test_a_rate_limit_carries_its_status_and_rate_limit_headers_alone() -> None:
    headers = httpx.Headers({"retry-after": "7", "x-request-id": "req-acme-1", "set-cookie": "a"})
    refused = classify(Answer(429, headers, b"slow down"))
    assert refused is not None and refused.observation == observation(429, headers)
    assert refused.observation.headers == (("retry-after", "7"),)


async def test_a_request_carries_its_body_and_token_to_the_pinned_address() -> None:
    """Fails when a request goes anywhere but the address the origin's name resolved to,
    loses the origin's name, carries no bearer token or JSON body, or follows a
    redirect."""
    site = Origin(lambda request: httpx.Response(302, headers={"location": "/elsewhere"}))
    answer = await _origin(site).request(
        "POST",
        "/v1/query",
        limit=1000,
        deadline=_soon(),
        headers={"accept": "application/json"},
        json_body={"query": "runbook"},
        token=_token,
        every_status=True,
    )
    assert answer.status == 302
    (request,) = site.requests
    assert request.url.host == str(PIN) and request.headers["host"] == "pages.example.com"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["accept-encoding"] == "identity"
    assert json.loads(request.content) == {"query": "runbook"}


async def test_a_header_the_call_sets_replaces_a_callers_in_any_spelling() -> None:
    """Fails when a caller's header of a name the call sets itself, written in another
    case, is sent beside the call's own: a second `Host` could route the token to
    another name behind the pinned address, and an encoding could compress the body
    past its bound."""
    site = Origin(lambda request: json_answer({}))
    await _origin(site).request(
        "POST",
        "/v1/query",
        limit=1000,
        deadline=_soon(),
        headers={
            "Host": "other.example.net",
            "User-Agent": "acme-agent",
            "Accept-Encoding": "gzip",
            "Authorization": "Basic YWNtZQ==",
            "Content-Type": "text/plain",
            "X-Acme-Tenant": "docs",
        },
        json_body={"query": "runbook"},
        token=_token,
    )
    (request,) = site.requests
    sent = [(name.lower(), value) for name, value in request.headers.multi_items()]
    assert ("host", "pages.example.com") in sent and ("user-agent", AGENT) in sent
    assert ("accept-encoding", "identity") in sent and ("x-acme-tenant", "docs") in sent
    assert ("authorization", f"Bearer {TOKEN}") in sent
    assert ("content-type", "application/json") in sent
    assert len(sent) == len({name for name, _ in sent})


async def test_credential_headers_replace_a_callers_and_are_not_sent_again() -> None:
    """Fails when a credential header is sent beside a caller's header of its name in
    another spelling, a bearer token goes with them, or a 401 to them is asked again."""
    site = Origin(lambda request: json_answer({}, 401))
    answer = await _origin(site).request(
        "GET",
        "/v1/pages",
        limit=100,
        deadline=_soon(),
        headers={"x-api-key": "acme-fixed", "accept": "application/json"},
        credential_headers={"X-Api-Key": TOKEN},
    )
    assert answer.status == 401
    (request,) = site.requests
    assert request.headers.get_list("x-api-key") == [TOKEN]
    assert request.headers["accept"] == "application/json"
    assert "authorization" not in request.headers


async def test_each_wait_of_a_call_ends_by_its_bound_or_the_deadline() -> None:
    """Fails when a caller that allows each wait longer than the default is still cut at
    the default, or when a wait outlives the call's deadline."""
    site = Origin(lambda request: json_answer({}))
    slow = PinnedOrigin(ORIGIN, site, site.resolve, site.sleep, wait_s=90)
    await slow.request("GET", "/v1/pages", limit=100, deadline=_soon(120))
    await _origin(site).request("GET", "/v1/pages", limit=100, deadline=_soon(120))
    await slow.request("GET", "/v1/pages", limit=100, deadline=_soon(10))
    waits = [request.extensions["timeout"]["read"] for request in site.requests]
    assert waits[:2] == [90, 30] and 9 < waits[2] <= 10


async def test_a_token_that_cannot_be_read_sends_nothing() -> None:
    async def unreadable(deadline: float, refused: str = "", /) -> str:
        raise ReaderError("reconnect_required")

    site = Origin(lambda request: json_answer({}))
    with pytest.raises(ReaderError, match="^reconnect_required$"):
        await _origin(site).request(
            "GET", "/v1/pages", limit=100, deadline=_soon(), token=unreadable
        )
    assert site.requests == []


async def test_only_every_status_reads_the_body_of_a_refusal() -> None:
    site = Origin(lambda request: json_answer({"message": "Forbidden: archived"}, 403))
    origin = _origin(site)
    plain = await origin.request("GET", "/v1/pages/one", limit=1000, deadline=_soon())
    assert (plain.status, plain.body) == (403, b"")
    read = await origin.request(
        "GET", "/v1/pages/one", limit=1000, deadline=_soon(), every_status=True
    )
    assert json.loads(read.body) == {"message": "Forbidden: archived"}


async def test_the_deadline_bounds_a_body_that_trickles() -> None:
    """Fails when an origin that sends its answer a byte at a time holds the call past
    its deadline: the deadline covers the body, not only each read."""

    async def trickle() -> AsyncIterator[bytes]:
        while True:
            yield b" "
            await asyncio.sleep(0.02)

    site = Origin(lambda request: httpx.Response(200, content=trickle()))
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(ReaderError, match="^timeout$"):
        await _origin(site).request("GET", "/v1/pages", limit=10**6, deadline=_soon(0.3))
    assert loop.time() - started < 1.3


async def test_a_path_that_leaves_the_origin_is_never_asked() -> None:
    site = Origin(lambda request: json_answer({}))
    for path in ("//elsewhere.example.net/a", "/a/../b", "a", "/a#b"):
        with pytest.raises(ReaderError, match="^protocol$"):
            await _origin(site).request("GET", path, limit=100, deadline=_soon())
    assert site.requests == []


class _Clock:
    """A clock its sleep moves, or with `moves` off one no sleep moves, as a replay's.
    With `yields`, each sleep first lets every other task run, as a wait does."""

    def __init__(self, *, moves: bool = True, yields: bool = False) -> None:
        self.t, self.moves, self.yields = 100.0, moves, yields
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        if self.yields:
            await asyncio.sleep(0)
        if self.moves:
            self.t += seconds


async def _ends(spacing: Spacing, deadline: float) -> float:
    """When the request a slot of `spacing` lets start ends; the slot is left at once."""
    async with spacing.slot(deadline) as ends:
        return ends


async def test_a_request_ends_its_own_timeout_after_its_wait() -> None:
    """Fails when a request's deadline starts before its wait for its start: at a pace
    slower than a timeout's worth of requests, the wait would spend the request's own
    time."""
    clock = _Clock()
    spacing = Spacing(2.0, timeout_s=3.0, clock=clock, sleep=clock.sleep)
    assert [await _ends(spacing, 1000.0) for _ in range(3)] == [103.0, 105.0, 107.0]
    assert clock.waits == [2.0, 2.0]


async def test_a_start_at_or_past_the_deadline_spends_the_step_at_once() -> None:
    """Fails when a request that may start only at or past the deadline is waited for,
    holding the worker idle until the deadline, or ends as anything but `StepSpent`,
    which the turn reads as its time spent and every other caller as a `timeout`, or
    when it does not say how long until that request may start and how long it may
    take from then."""
    clock = _Clock()
    spacing = Spacing(2.0, timeout_s=3.0, clock=clock, sleep=clock.sleep)
    assert await _ends(spacing, 101.0) == 101.0
    for deadline in (101.0, 102.0):
        with pytest.raises(StepSpent) as spent:
            await _ends(spacing, deadline)
        assert (spent.value.code, spent.value.wait_s, spent.value.timeout_s) == (
            "timeout",
            2.0,
            3.0,
        )
    assert clock.t == 100.0 and clock.waits == []


async def test_the_pace_counts_one_interval_for_each_request_it_let_start() -> None:
    """Fails when `paced_s` does not grow by one interval for each request let start, or
    grows for one refused: a turn reads it to tell whether its pace alone, from its
    listing's first request, cut the turn at a request no turn reaches in time."""
    clock = _Clock()
    spacing = Spacing(2.0, clock=clock, sleep=clock.sleep)
    assert spacing.paced_s() == 0.0
    await _ends(spacing, 1000.0)
    clock.t += 5.0  # a slow answer: the next request starts at once
    await _ends(spacing, 1000.0)
    assert spacing.paced_s() == 4.0
    with pytest.raises(StepSpent):
        await _ends(spacing, clock.t + 1.0)
    assert spacing.paced_s() == 4.0


async def test_a_share_keeps_the_pace_and_counts_its_own_starts() -> None:
    """Fails when a share of a spacing starts its requests on a pace of its own, so two
    turns of one profile would each send at the full rate, or when its `paced_s` counts
    the requests of the spacing it was shared from: a turn would read another turn's
    requests as its own pace and end `timeout` for them."""
    clock = _Clock()
    spacing = Spacing(2.0, clock=clock, sleep=clock.sleep)
    shared = spacing.share()
    await _ends(spacing, 1000.0)
    await _ends(shared, 1000.0)
    await _ends(shared, 1000.0)
    assert clock.waits == [2.0, 2.0]
    assert (spacing.paced_s(), shared.paced_s()) == (2.0, 4.0)


async def test_requests_asked_at_once_reserve_their_starts_one_interval_apart() -> None:
    """Fails when two requests that wait for the pace at once both read the same next
    start: the turns a service runs at once would send to the upstream at one instant,
    faster than its pacing allows."""
    clock = _Clock(moves=False, yields=True)
    spacing = Spacing(2.0, clock=clock, sleep=clock.sleep)
    await _ends(spacing, 1000.0)
    await asyncio.gather(_ends(spacing, 1000.0), _ends(spacing, 1000.0))
    assert clock.waits == [2.0, 4.0]


class _LateClock:
    """A clock each sleep moves to the time it was asked to wake at, `late` seconds past
    it for each value of `late` in turn, once every other task ran: as a loaded loop
    wakes the sleepers that wait at once."""

    def __init__(self, *late: float) -> None:
        self.t, self.late = 100.0, list(late)

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        wake = self.t + seconds + (self.late.pop(0) if self.late else 0.0)
        await asyncio.sleep(0)
        self.t = max(self.t, wake)


async def test_a_request_after_one_that_woke_late_starts_an_interval_after_it() -> None:
    """Fails when a request reserved behind one whose wait ended late starts at the time
    it reserved, less than the interval after that one started: two turns of one profile
    would send to the upstream faster than its pacing allows."""
    clock = _LateClock(1.5)
    spacing = Spacing(2.0, clock=clock, sleep=clock.sleep)
    starts: list[float] = []

    async def request() -> None:
        async with spacing.slot(1000.0):
            starts.append(clock())

    await request()
    await asyncio.gather(request(), request())
    assert starts == [100.0, 103.5, 105.5]


async def test_a_request_behind_one_that_woke_late_waits_past_no_deadline() -> None:
    """Fails when a request reserved behind one that woke late waits out the rest of the
    interval past its own deadline, rather than raising `StepSpent` with that wait at
    once, or keeps the start it reserved from the request after it."""
    clock = _LateClock(1.5)
    spacing = Spacing(2.0, clock=clock, sleep=clock.sleep)
    starts: list[float] = []

    async def request(deadline: float = 1000.0) -> None:
        async with spacing.slot(deadline):
            starts.append(clock())

    await request()
    late, spent = await asyncio.gather(request(), request(105.0), return_exceptions=True)
    assert late is None and isinstance(spent, StepSpent)
    assert (spent.wait_s, spent.timeout_s) == (1.5, spacing.timeout_s)
    assert starts == [100.0, 103.5] and clock() == 104.0
    await request()
    assert starts == [100.0, 103.5, 105.5]


async def test_no_more_requests_than_the_concurrency_are_in_flight_at_once() -> None:
    """Fails when a request starts while the concurrency's worth of others are in
    flight, as two turns of one profile would on an upstream that serves one request at
    a time, or when the wait for one of them to end outlasts the deadline."""
    spacing = Spacing(concurrency=1)
    held, order = asyncio.Event(), []

    async def first() -> None:
        async with spacing.slot(_soon()):
            order.append("first")
            await held.wait()
        order.append("first ended")

    async def second() -> None:
        async with spacing.slot(_soon()):
            order.append("second")

    running = asyncio.create_task(first())
    await asyncio.sleep(0)
    with pytest.raises(TimeoutError):
        await _ends(spacing, _soon(0.05))
    waiting = asyncio.create_task(second())
    await asyncio.sleep(0)
    held.set()
    await asyncio.gather(running, waiting)
    assert order == ["first", "first ended", "second"]


async def test_a_start_is_read_on_the_clock_after_its_wait() -> None:
    """Fails when a start is counted from the one before it instead of read on the clock
    after its wait: with a sleep that moves no clock, as a test's, the next start would
    run one interval further ahead with each request until none fits before the
    deadline."""
    clock = _Clock(moves=False)
    spacing = Spacing(5.0, clock=clock, sleep=clock.sleep)
    assert [await _ends(spacing, 130.0) for _ in range(20)] == [130.0] * 20
    assert clock.waits == [5.0] * 19
