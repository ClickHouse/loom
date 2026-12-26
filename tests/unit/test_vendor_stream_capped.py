"""A streamed download off a store (`_vendor.stream_capped`), over a mock transport: it
follows redirects itself, each hop on the store's own hosts, sends the bearer to the first
origin alone, cuts the body at the caller's bound and maps failures to the shared errors.
It draws once from the scope's upstream budget before its first request and none for a
redirect hop, reports the first answer's headers, sends nothing past a refused draw, and
checks a connected checkout again once the body ended."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

import httpx
import pytest

from server.clients import _vendor, upstream_draw
from server.clients._checked_access import CheckedAccess, Credential
from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey
from tests.unit.upstream_budget_fake import FakeBudgets

pytestmark = pytest.mark.usefixtures("draw_scope")

URL = "https://files.example.com/download/1"
TOKEN = "tok-secret"


def _store_host(url: str) -> bool:
    parts = httpx.URL(url)
    return parts.scheme == "https" and parts.host.endswith("example.com")


def _read(
    handler: Callable[[httpx.Request], httpx.Response], *, max_bytes: int = 100
) -> tuple[int | None, bytes]:
    async def go() -> tuple[int | None, bytes]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with client:
            async with _vendor.stream_capped(
                client, URL, TOKEN, "media", max_bytes=max_bytes, allowed=_store_host
            ) as stream:
                return stream.size, b"".join([c async for c in stream.chunks()])

    return asyncio.run(go())


def test_the_body_streams_with_the_bearer_and_no_compression() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"abc", headers={"content-type": "audio/mp4"})

    assert _read(handler) == (3, b"abc")
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert seen[0].headers["accept-encoding"] == "identity"


def test_a_redirect_on_another_store_host_is_followed_without_the_bearer() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "files.example.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.com/x"})
        return httpx.Response(200, content=b"media")

    assert _read(handler) == (5, b"media")
    assert [r.url.host for r in seen] == ["files.example.com", "cdn.example.com"]
    assert "authorization" not in seen[1].headers


def test_a_redirect_off_the_store_hosts_sends_nothing_there() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://elsewhere.test/x"})

    with pytest.raises(_vendor.VendorError, match="off the store's hosts"):
        _read(handler)
    assert seen == ["files.example.com"]


def test_a_redirect_loop_stops_at_the_hop_bound() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": URL})

    with pytest.raises(_vendor.VendorError, match="redirects"):
        _read(handler)


def test_a_declared_size_past_the_bound_reads_no_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 200)

    with pytest.raises(_vendor.TooLarge):
        _read(handler)


def test_an_undeclared_body_is_cut_at_the_bound() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b"x" * 60

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=chunks())

    with pytest.raises(_vendor.TooLarge):
        _read(handler)


@pytest.mark.parametrize(
    ("status", "raised"),
    [
        (429, _vendor.RateLimited),
        (401, _vendor.CredentialRefused),
        (404, _vendor.NotFound),
        (500, _vendor.VendorError),
    ],
)
def test_an_error_answer_raises_its_error(status: int, raised: type) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "a title from the body"})

    with pytest.raises(raised) as e:
        _read(handler)
    assert "a title from the body" not in str(e.value)


def test_no_answer_is_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(_vendor.Unreachable):
        _read(handler)


# ---- the upstream budget and a connected checkout -----------------------------------------

DRIVE_FILE = "https://www.googleapis.com/drive/v3/files/f1"
KEY = BudgetKey("acme", "source:test", "test", "default")


def _google_host(url: str) -> bool:
    parts = httpx.URL(url)
    return parts.scheme == "https" and parts.host.endswith(("googleapis.com", "example.com"))


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Each draw from the budget, each answer reported to it (whether it was a throttle,
    and the wait it named), each request sent and each check of a checkout, in order."""
    seen: list[tuple[Any, ...]] = []
    acquire, report = upstream_budget.acquire, upstream_budget.report

    async def drawn(key: Any, n: int, cls: Any, **kw: Any) -> Any:
        seen.append(("draw", key.method_class))
        return await acquire(key, n, cls, principal=kw["principal"], declared=kw.get("declared"))

    async def reported(key: Any, obs: Any, **kw: Any) -> Any:
        seen.append(("report", obs.throttled, obs.retry_after_s))
        return await report(key, obs, **kw)

    monkeypatch.setattr(upstream_budget, "acquire", drawn)
    monkeypatch.setattr(upstream_budget, "report", reported)
    return seen


def _streamed(
    events: list[tuple[Any, ...]],
    answer: Callable[[httpx.Request], httpx.Response],
    token: Credential = TOKEN,
    url: str = URL,
) -> bytes:
    def handler(request: httpx.Request) -> httpx.Response:
        events.append(("send", request.url.host))
        return answer(request)

    async def go() -> bytes:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with _vendor.stream_capped(
                client, url, token, "media", max_bytes=100, allowed=_google_host
            ) as stream:
                read = b""
                async for chunk in stream.chunks():
                    events.append(("chunk", len(chunk)))
                    read += chunk
                return read

    return asyncio.run(go())


def _kinds(events: list[tuple[Any, ...]]) -> list[str]:
    return [e[0] for e in events]


def test_one_draw_precedes_the_first_request_and_none_a_redirect_hop(
    events: list[tuple[Any, ...]],
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.example.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.com/x"})
        return httpx.Response(200, content=b"media")

    assert _streamed(events, answer) == b"media"
    assert events[:3] == [
        ("draw", "default"),
        ("send", "files.example.com"),
        ("send", "cdn.example.com"),
    ]
    assert _kinds(events).count("draw") == 1


def test_the_first_answers_headers_reach_the_budget(
    events: list[tuple[Any, ...]], draw_scope: upstream_draw.DrawScope
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "7"})

    with pytest.raises(_vendor.RateLimited):
        _streamed(events, answer)
    assert _kinds(events) == ["draw", "send", "report"]
    assert events[-1][1:] == (True, 7.0)
    assert draw_scope.paused_until is not None


def test_a_refused_draw_is_a_rate_limit_and_sends_nothing(
    events: list[tuple[Any, ...]],
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    draw_scope.max_wait_s = 1.0
    upstream_budgets.rows[KEY] = replace(gcra.EMPTY, paused_until=upstream_budgets.now + 120)
    with pytest.raises(_vendor.RateLimited) as e:
        _streamed(events, lambda _r: httpx.Response(200, content=b"media"))
    assert isinstance(e.value.__cause__, upstream_draw.BudgetDenied)
    assert "send" not in _kinds(events)


def test_a_connected_checkout_is_checked_again_after_the_last_chunk(
    events: list[tuple[Any, ...]],
) -> None:
    """The checkout authorizes the request and is asked again once the body ended, so a
    revoked account is found before its media is taken as read."""

    async def validate() -> None:
        events.append(("check",))

    access = CheckedAccess(
        "secret-checked-token", kind="gdrive", deadline=time.monotonic() + 60, validate=validate
    )
    body = _streamed(
        events, lambda _r: httpx.Response(200, content=b"abc"), token=access, url=DRIVE_FILE
    )
    assert body == b"abc"
    assert _kinds(events) == ["draw", "check", "send", "chunk", "check"]
