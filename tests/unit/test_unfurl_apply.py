"""Unfurled links at an item write: which links are requested, what one GET answers and
the text read from it, the per-host breaker, a sync turn's budget and a put batch's
deadline. No request leaves the process: `_fetch` runs over a mock transport, and the
rest over a fake `_fetch`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from time import monotonic
from typing import Any

import httpx
import pytest

from server.clients import _http
from server.core import hosts, webhooks
from server.core.ttl_cache import TtlCache
from server.knowledge.app import anchoring, extractors
from server.knowledge.app import unfurl as app
from server.knowledge.domain.extract.artifact import Artifact, Block, Coverage
from server.knowledge.domain.unfurl import UnfurlConfig
from server.settings import settings
from tests.fixtures import unfurl_host
from tests.unit.clock_fake import ManualClock
from tests.unit.test_bulk_screening import CLOUD

WHERE = app.SourceKey("acme", "docs", "wiki", "src-1")
AT = datetime(2026, 1, 14, 9, 30, tzinfo=UTC)


def _cfg(**kw: Any) -> UnfurlConfig:
    base: dict[str, Any] = {
        "hosts": frozenset({"docs.example.com", "wiki.example.com"}),
        "per_item": 3,
        "timeout_s": 5,
        "max_chars": 1000,
    }
    return UnfurlConfig(**{**base, **kw})


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A breaker of its own per test, the allowlist off, and every fetch recorded."""
    failures: TtlCache[tuple[str, str, str], int] = TtlCache(
        app.BREAKER_OPEN_S, name="knowledge.unfurl_breakers"
    )
    monkeypatch.setattr(app, "BREAKERS", app.HostBreaker(failures))
    monkeypatch.setattr(settings, "outbound_hosts_mode", "off")
    monkeypatch.setattr(settings, "knowledge_unfurl_private_hosts", "")
    return []


def _text(page: str) -> app.Page:
    """A text page's answer, as `_fetch` reads it."""
    return app.Page(AT, page.encode(), "text", "utf-8")


def _fake_fetch(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[str], app.FetchOutcome]
) -> list[str]:
    asked: list[str] = []

    async def fetch(url: str, _cfg: UnfurlConfig, _timeout: float) -> app.FetchOutcome:
        asked.append(url)
        return answer(url)

    monkeypatch.setattr(app, "_fetch", fetch)
    return asked


def _apply(cfg: UnfurlConfig | None, text: str, **kw: Any) -> app.Unfurled:
    return asyncio.run(app.apply(cfg, text, item_sha256="item", where=WHERE, **kw))


def _picks(cfg: UnfurlConfig, text: str) -> app.Picks:
    chosen = asyncio.run(app.picks(cfg, text, where=WHERE))
    assert chosen is not None
    return chosen


def test_links_are_skipped_in_order_and_only_the_rest_are_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = " ".join(
        [
            "https://docs.example.com/a?token=x",  # capability_url
            "https://other.example.com/b",  # not_allowlisted
            "http://docs.example.com/c",  # not_allowlisted: http to a public host
            "https://docs.example.com/d",
            "https://wiki.example.com/e",
            "https://docs.example.com/f",  # over_limit
        ]
    )
    chosen = _picks(_cfg(per_item=2), text)
    assert chosen.urls == ["https://docs.example.com/d", "https://wiki.example.com/e"]
    assert dict(chosen.counts) == {"capability_url": 1, "not_allowlisted": 2, "over_limit": 1}


def test_a_link_the_secret_screen_would_edit_is_never_requested() -> None:
    """Fails when a link on a listed host whose path holds a key the screen reads is
    requested, named by a section with the key the stored text masks, or takes the room
    of a link the per-item limit admits."""
    keyed = f"https://docs.example.com/files/{CLOUD}/view"
    chosen = _picks(_cfg(per_item=1), f"{keyed} https://docs.example.com/plain")
    assert chosen.urls == ["https://docs.example.com/plain"]
    assert dict(chosen.counts) == {"capability_url": 1}


@pytest.mark.parametrize(
    "hidden",
    [
        "<!-- draft: https://docs.example.com/draft -->",
        "[//]: # (https://docs.example.com/draft)",
        '<span style="display:none">https://docs.example.com/draft</span>',
    ],
    ids=["html_comment", "markdown_comment", "hidden_element"],
)
def test_a_link_in_a_passage_the_screen_hides_is_never_requested(
    monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when a link inside a comment or an element the markup hides, which the
    write's screen leaves out of every read, is requested, counted, or makes an item
    whose served text links no listed host read as one that does."""
    asked = _fake_fetch(monkeypatch, lambda _u: _text("x"))
    text = f"Shipping notes.\n\n{hidden}\n\nSee https://docs.example.com/plain."
    u = _apply(_cfg(), text)
    assert asked == ["https://docs.example.com/plain"]
    assert dict(u.counts) == {"fetched": 1}
    assert not asyncio.run(app.linked_from(_cfg(), f"Shipping notes.\n\n{hidden}\n"))


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_a_long_items_links_are_read_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the link scan and the secret screen of a long item hold the event loop,
    as the item's own screen does not."""
    where: list[bool] = []
    screened_out = app._screened_out

    def spy(url: str) -> bool:
        where.append(_on_loop())
        return screened_out(url)

    monkeypatch.setattr(app, "_screened_out", spy)
    link = "https://docs.example.com/a"
    assert _picks(_cfg(), f"{link} {'x' * anchoring.PARSE_IN_THREAD_CHARS}").urls == [link]
    assert _picks(_cfg(), link).urls == [link]
    assert where == [False, True]


def test_http_is_requested_only_from_a_private_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_unfurl_private_hosts", "docs.example.com")
    assert _picks(_cfg(), "http://docs.example.com/c").urls == ["http://docs.example.com/c"]


def test_a_host_the_outbound_allowlist_refuses_is_never_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hosts, "egress_check", lambda host, **_: "refused" if "wiki" in host else ""
    )
    chosen = _picks(_cfg(), "https://wiki.example.com/a https://docs.example.com/b")
    assert chosen.urls == ["https://docs.example.com/b"]
    assert dict(chosen.counts) == {"not_allowlisted": 1}


def test_a_stored_key_pattern_that_no_longer_compiles_unfurls_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_fetch(monkeypatch, lambda _u: _text("x"))
    u = _apply(_cfg(key_patterns=("(",)), "https://docs.example.com/a")
    assert (u.content, u.sections, asked) == ("https://docs.example.com/a", None, [])


def test_fetched_pages_are_quoted_after_the_item_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = {"https://docs.example.com/a": "page a", "https://wiki.example.com/b": "page b"}
    _fake_fetch(monkeypatch, lambda u: _text(pages[u]))
    recorded: list[tuple[str, int]] = []
    monkeypatch.setattr(app.metrics, "record_unfurl_links", lambda o, n: recorded.append((o, n)))
    text = "see https://docs.example.com/a and https://wiki.example.com/b and https://x.example.com"
    u = _apply(_cfg(), text)
    assert u.content.startswith(text + "\n\n> Unfurled from https://docs.example.com/a at ")
    assert u.sections is not None
    assert [s.url for s in u.sections.sections] == list(pages)
    assert u.sections.item_text(u.content) == text
    assert u.sections.item_sha256 == "item"
    assert dict(u.counts) == {"fetched": 2, "not_allowlisted": 1}
    assert dict(u.sections.skipped) == {"not_allowlisted": 1}
    assert sorted(recorded) == [("fetched", 2), ("not_allowlisted", 1)]


def test_no_option_or_no_link_records_no_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _fake_fetch(monkeypatch, lambda _u: _text("x"))
    assert _apply(None, "https://docs.example.com/a") == app.Unfurled(
        "https://docs.example.com/a", None, {}
    )
    assert _apply(_cfg(), "no link here") == app.Unfurled("no link here", None, {})
    assert asked == []


def test_a_link_with_nothing_fetched_records_the_skips_and_no_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_fetch(monkeypatch, lambda _u: app.Unusable("status"))
    u = _apply(_cfg(), "https://docs.example.com/missing")
    assert u.content == "https://docs.example.com/missing"
    assert u.sections is not None and u.sections.sections == ()
    assert dict(u.sections.skipped) == {"failed": 1}


def test_two_unreachable_fetches_open_the_hosts_breaker_for_that_source_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_fetch(monkeypatch, lambda _u: app.Unreachable("error"))
    for _ in range(2):
        _apply(_cfg(), "https://docs.example.com/a")
    u = _apply(_cfg(), "https://docs.example.com/a")
    assert len(asked) == 2
    assert dict(u.counts) == {"failed": 1}
    other = app.SourceKey("acme", "docs", "wiki-2", "src-2")
    asyncio.run(app.apply(_cfg(), "https://docs.example.com/a", item_sha256="i", where=other))
    assert len(asked) == 3


def test_a_host_that_answers_closes_its_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([app.Unreachable("error"), app.Unusable("status"), app.Unreachable("error")])
    asked = _fake_fetch(monkeypatch, lambda _u: next(answers))
    for _ in range(3):
        _apply(_cfg(), "https://docs.example.com/a")
    assert len(asked) == 3
    assert not app.BREAKERS.open(("acme", "src-1", "docs.example.com"))


def test_each_link_not_quoted_logs_its_host_and_why_and_a_breaker_logs_its_opening(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a link requested and not quoted leaves no line naming its host and the
    reason, when a line names the URL's path or query, or when the fetch that opens a
    host's breaker is not logged, once, with the source it skips the host for."""
    answers: dict[str, app.FetchOutcome] = {
        "https://docs.example.com/gone?section=intro": app.Unusable("status 404"),
        "https://docs.example.com/blank": _text("   "),
        "https://wiki.example.com/private-path": app.Unreachable("error: ConnectError"),
        "https://docs.example.com/ok": _text("page"),
    }
    _fake_fetch(monkeypatch, lambda u: answers[u])
    caplog.set_level(logging.INFO, logger=app.__name__)
    for _ in range(app.BREAKER_FAILURES):
        _apply(_cfg(per_item=4), " ".join(answers))
    not_quoted = [
        "unfurl: docs.example.com unusable: status 404",
        "unfurl: docs.example.com unusable: empty",
        "unfurl: wiki.example.com unreachable: error: ConnectError",
    ]
    opened = (
        f"unfurl: wiki.example.com skipped for {app.BREAKER_OPEN_S} s for source "
        f"acme/docs/wiki: {app.BREAKER_FAILURES} unreachable fetches in a row"
    )
    assert [r.getMessage() for r in caplog.records] == not_quoted * (app.BREAKER_FAILURES - 1) + [
        opened,
        *not_quoted,
    ]


def test_a_page_the_keep_out_holds_is_left_out_and_counted_failed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a page a person erasure's keep-out holds is quoted, when the check reads
    anything but the text a section would quote, when the page counts other than failed
    or is logged with more than its host, or when the check is asked of a link that read
    no page."""
    pages: dict[str, app.FetchOutcome] = {
        "https://docs.example.com/a?ref=team": _text("Questions go to ana@acme.com\r\n"),
        "https://docs.example.com/b": _text("page b"),
        "https://wiki.example.com/c": app.Unusable("status 404"),
    }
    _fake_fetch(monkeypatch, lambda u: pages[u])
    read: list[list[str]] = []

    async def held(texts: Sequence[str]) -> list[bool]:
        read.append(list(texts))
        return ["ana@acme.com" in t for t in texts]

    caplog.set_level(logging.INFO, logger=app.__name__)
    u = _apply(_cfg(), " ".join(pages), held=held)
    assert read == [["Questions go to ana@acme.com", "page b"]]
    assert u.sections is not None
    assert [s.url for s in u.sections.sections] == ["https://docs.example.com/b"]
    assert "ana@acme.com" not in u.content
    assert dict(u.counts) == {"fetched": 1, "failed": 2}
    assert "unfurl: docs.example.com unusable: kept_out" in [r.getMessage() for r in caplog.records]
    _fake_fetch(monkeypatch, lambda _u: app.Unusable("status 404"))
    _apply(_cfg(), "https://docs.example.com/gone", held=held)
    assert len(read) == 1


def test_a_turn_budget_pays_for_unreachable_fetches_only(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = {"https://docs.example.com/up": _text("x")}
    _fake_fetch(monkeypatch, lambda u: answers.get(u, app.Unreachable("error")))
    budget = app.UnreachableBudget(left_s=12)
    _apply(_cfg(), "https://docs.example.com/up", budget=budget)
    assert budget.left_s == 12
    _apply(_cfg(), "https://wiki.example.com/down", budget=budget)
    assert budget.left_s < 12


def test_a_spent_turn_budget_requests_nothing_and_counts_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_fetch(monkeypatch, lambda _u: _text("x"))
    u = _apply(
        _cfg(timeout_s=5), "https://docs.example.com/a", budget=app.UnreachableBudget(left_s=4)
    )
    assert asked == []
    assert dict(u.counts) == {"failed": 1}


def test_a_turn_budget_is_reserved_before_the_fetches_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two items a turn writes side by side can both start fetches the budget
    left covers only once, or when a host that answered keeps the reservation."""
    asked: list[str] = []
    release = asyncio.Event()

    async def fetch(url: str, _cfg: UnfurlConfig, _timeout: float) -> app.FetchOutcome:
        asked.append(url)
        await release.wait()
        return _text("page")

    monkeypatch.setattr(app, "_fetch", fetch)

    async def side_by_side() -> tuple[app.Unfurled, app.Unfurled, float]:
        budget = app.UnreachableBudget(left_s=7)
        first = asyncio.create_task(
            app.apply(
                _cfg(), "https://docs.example.com/a", item_sha256="i", where=WHERE, budget=budget
            )
        )
        await asyncio.sleep(0)  # the first item reserves its timeout and starts its fetch
        second = await app.apply(
            _cfg(), "https://wiki.example.com/b", item_sha256="i", where=WHERE, budget=budget
        )
        release.set()
        return await first, second, budget.left_s

    first, second, left = asyncio.run(side_by_side())
    assert asked == ["https://docs.example.com/a"]
    assert dict(first.counts) == {"fetched": 1} and dict(second.counts) == {"failed": 1}
    assert left == 7  # the host answered: the reservation came back whole


def test_a_cancelled_write_cancels_its_fetches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the fetches of an item whose write is cancelled run on past it."""
    started, stopped = asyncio.Event(), asyncio.Event()

    async def hanging(_u: str, _c: UnfurlConfig, _t: float) -> app.FetchOutcome:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return _text("late")

    monkeypatch.setattr(app, "_fetch", hanging)

    async def cancelled() -> bool:
        write = asyncio.create_task(
            app.apply(_cfg(), "https://docs.example.com/a", item_sha256="i", where=WHERE)
        )
        await started.wait()
        write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await write
        return stopped.is_set()

    assert asyncio.run(cancelled())


def test_a_cancelled_write_gives_back_its_reservation_less_the_time_it_waited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write cancelled during its fetches keeps the whole timeout reserved
    from the turn's budget, or gives back the time it waited on a host that had not
    answered."""
    started = asyncio.Event()
    clock = ManualClock(t=1000.0)

    async def hanging(_u: str, _c: UnfurlConfig, _t: float) -> app.FetchOutcome:
        started.set()
        await asyncio.sleep(60)
        return _text("late")

    monkeypatch.setattr(app, "_fetch", hanging)
    monkeypatch.setattr(app, "monotonic", clock.monotonic)

    async def cancelled() -> float:
        budget = app.UnreachableBudget(left_s=12)
        write = asyncio.create_task(
            app.apply(
                _cfg(), "https://docs.example.com/a", item_sha256="i", where=WHERE, budget=budget
            )
        )
        await started.wait()
        clock.advance(0.5)
        write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await write
        return budget.left_s

    assert asyncio.run(cancelled()) == 11.5


def test_a_put_batch_entry_whose_timeout_passes_the_deadline_is_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry with a link to fetch starts its fetches with less than its
    timeout left before the batch's deadline, or when an entry with nothing to fetch takes
    the deadline: the batch's first fetch starts it."""
    asked = _fake_fetch(monkeypatch, lambda _u: _text("x"))
    with pytest.raises(app.UnfurlDeferred):
        _apply(_cfg(timeout_s=5), "https://docs.example.com/a", deadline=lambda: monotonic() + 2)
    taken: list[float] = []

    def deadline() -> float:
        taken.append(monotonic())
        return monotonic() + 2

    u = _apply(_cfg(timeout_s=5), "https://other.example.com/a", deadline=deadline)
    assert dict(u.counts) == {"not_allowlisted": 1}
    assert (asked, taken) == ([], [])


def test_a_fetch_not_done_by_the_timeout_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(_u: str, _c: UnfurlConfig, _t: float) -> app.FetchOutcome:
        await asyncio.sleep(5)
        return _text("late")

    monkeypatch.setattr(app, "_fetch", slow)
    cfg = UnfurlConfig(hosts=frozenset({"docs.example.com"}), per_item=1, timeout_s=1, max_chars=9)
    u = _apply(cfg, "https://docs.example.com/slow")
    assert u.content == "https://docs.example.com/slow"
    assert dict(u.counts) == {"failed": 1}


def test_a_page_whose_text_is_not_read_in_time_is_unusable_and_charges_no_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a slow extraction of a page a healthy host answered counts against the
    host's breaker or the turn's budget, or is waited on past the item's timeout."""
    asked = _fake_fetch(monkeypatch, lambda _u: app.Page(AT, b"<p>x</p>", "html", "utf-8"))

    async def slow(_data: bytes, **_kw: Any) -> Artifact:
        await asyncio.sleep(5)
        raise AssertionError("cut at the item's timeout")

    monkeypatch.setattr(extractors, "extract", slow)
    budget = app.UnreachableBudget(left_s=12)
    started = monotonic()
    u = _apply(_cfg(timeout_s=1), "https://docs.example.com/slow.html", budget=budget)
    assert monotonic() - started < 3
    assert dict(u.counts) == {"failed": 1} and u.content == "https://docs.example.com/slow.html"
    assert budget.left_s == 12
    for _ in range(app.BREAKER_FAILURES):
        _apply(_cfg(timeout_s=1), "https://docs.example.com/slow.html")
    assert not app.BREAKERS.open(("acme", "src-1", "docs.example.com"))
    assert len(asked) == 1 + app.BREAKER_FAILURES


# --- one GET -------------------------------------------------------------------------------


def _served(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    pin: tuple[str, str, str] | None = None,
) -> list[httpx.Request]:
    """The requests `handler` answers. `pin` is the vetted target of a host that resolves
    to a public address: the request URL at that address, the Host header and the TLS
    server name (`webhooks.pinned_target`); without it the host is reached by its name,
    as an allowlisted one is."""
    seen: list[httpx.Request] = []

    async def pinned(url: str, **_kw: Any) -> tuple[str, str, str, str]:
        return ("", *pin) if pin else ("", url, "", "")

    def recorded(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def client(**kw: Any) -> httpx.AsyncClient:
        assert kw["follow_redirects"] is False and kw["trust_env"] is False
        return httpx.AsyncClient(transport=httpx.MockTransport(recorded))

    monkeypatch.setattr(webhooks, "pinned_target", pinned)
    monkeypatch.setattr(_http, "new_client", client)
    return seen


class _Body(httpx.AsyncByteStream):
    """A body the client streams, as a host's answer is read."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data


def _page(body: bytes | str, content_type: str = "text/plain", **headers: str) -> httpx.Response:
    data = body.encode() if isinstance(body, str) else body
    return httpx.Response(
        200, stream=_Body(data), headers={"content-type": content_type, **headers}
    )


def _get(
    url: str = "https://docs.example.com/p#part", max_chars: int = 1000
) -> app.Fetched | app.Unusable | app.Unreachable:
    """One GET of `url` and, for a page, the text read from it, as `apply` runs them."""
    cfg = _cfg(max_chars=max_chars)

    async def got() -> app.Fetched | app.Unusable | app.Unreachable:
        answer = await app._fetch(url, cfg, 5)
        if isinstance(answer, app.Page):
            return await app._quoted(answer, cfg, monotonic() + 5)
        return answer

    return asyncio.run(got())


def test_a_text_page_is_fetched_without_its_fragment_cookie_or_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _served(
        monkeypatch,
        lambda _r: _page("Hello\r\n\r\n\r\nworld"),
    )
    got = _get()
    assert isinstance(got, app.Fetched) and got.text == "Hello\n\nworld"
    assert got.at.microsecond == 0
    (request,) = seen
    assert str(request.url) == "https://docs.example.com/p"
    assert "cookie" not in request.headers and "authorization" not in request.headers
    assert request.headers["user-agent"].startswith("Loom-unfurl/")


def test_the_get_goes_to_the_vetted_address_under_the_hosts_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the GET names the host again, which a second lookup may resolve to
    another address than the one vetted, or drops the Host header or the TLS server name
    the vetted target carries."""
    pin = ("https://203.0.113.7:8443/p", "docs.example.com:8443", "docs.example.com")
    seen = _served(monkeypatch, lambda _r: _page("Hello"), pin=pin)
    got = _get("https://docs.example.com:8443/p#part")
    assert isinstance(got, app.Fetched) and got.text == "Hello"
    (request,) = seen
    assert str(request.url) == "https://203.0.113.7:8443/p"
    assert request.headers["host"] == "docs.example.com:8443"
    assert request.extensions["sni_hostname"] == "docs.example.com"


def _moved(status: int = 301) -> httpx.Response:
    return httpx.Response(status, headers={"location": "https://docs.example.com/x"})


def _gone(status: int = 404) -> httpx.Response:
    return httpx.Response(status, text="gone", headers={"content-type": "text/plain"})


def _pdf() -> httpx.Response:
    return _page(b"%PDF", "application/pdf")


@pytest.mark.parametrize(
    ("response", "outcome"),
    [
        (_moved(302), app.Unusable),
        (_moved(301), app.Unusable),
        (_gone(404), app.Unusable),
        (_gone(410), app.Unusable),
        (_pdf(), app.Unusable),
        (_page(b"x", **{"content-encoding": "gzip"}), app.Unusable),
        (_page("   "), app.Unusable),
        (httpx.Response(500), app.Unreachable),
        (httpx.Response(503), app.Unreachable),
        (httpx.Response(429), app.Unreachable),
        (httpx.Response(408), app.Unreachable),
    ],
)
def test_what_a_host_answers_decides_the_outcome(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response, outcome: type
) -> None:
    _served(monkeypatch, lambda _r: response)
    assert isinstance(_get(), outcome)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
def test_a_failed_connection_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, error: type[httpx.TransportError]
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise error("refused", request=request)

    _served(monkeypatch, refuse)
    assert _get() == app.Unreachable(f"error: {error.__name__}")


def test_a_host_that_answers_with_nothing_to_quote_never_opens_its_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a 404, a PDF or a redirect, which a healthy host answers at once, counts
    toward its breaker or costs a sync turn's budget: a few dead or moved links would stop
    the host's other pages being quoted. Two answers that time out still open it."""

    def timed_out() -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    answers = iter(
        [_gone, _gone, _pdf, _pdf, _moved, _moved, lambda: _page("x")]
        + [timed_out] * app.BREAKER_FAILURES
    )
    seen = _served(monkeypatch, lambda _r: next(answers)())
    budget = app.UnreachableBudget(left_s=12)
    for _ in range(6):
        assert dict(_apply(_cfg(), "https://docs.example.com/a", budget=budget).counts) == {
            "failed": 1
        }
    assert not app.BREAKERS.open(("acme", "src-1", "docs.example.com"))
    assert budget.left_s == 12
    assert dict(_apply(_cfg(), "https://docs.example.com/a").counts) == {"fetched": 1}
    for _ in range(app.BREAKER_FAILURES):
        _apply(_cfg(), "https://docs.example.com/a")
    assert dict(_apply(_cfg(), "https://docs.example.com/a").counts) == {"failed": 1}
    assert len(seen) == 7 + app.BREAKER_FAILURES


def test_a_refused_target_is_never_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _served(monkeypatch, lambda _r: httpx.Response(200))

    async def refused(_url: str, **_kw: Any) -> tuple[str, str, str, str]:
        return "a private address", "", "", ""

    monkeypatch.setattr(webhooks, "pinned_target", refused)
    assert _get() == app.Unreachable("refused: a private address")
    assert seen == []


@pytest.mark.parametrize(
    ("content_type", "encoding"),
    [
        ("text/plain; charset=latin-1", "latin-1"),
        ('text/plain; charset="ISO-8859-1"', "latin-1"),
        ("text/plain; charset=no-such-charset", "utf-8"),
        ("text/plain", "utf-8"),
    ],
)
def test_a_page_is_read_to_its_character_bound_and_decoded_by_its_charset(
    monkeypatch: pytest.MonkeyPatch, content_type: str, encoding: str
) -> None:
    """A charset Python does not know, or none, reads as UTF-8."""
    body = "é" * 50
    _served(monkeypatch, lambda _r: _page(body.encode(encoding), content_type))
    got = _get(max_chars=10)
    assert isinstance(got, app.Fetched) and got.text == "é" * 10


def test_an_html_page_is_read_by_the_extractor_without_the_passages_it_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an HTML page is quoted as markup, or with a passage the page hides."""
    _served(monkeypatch, lambda _r: _page(unfurl_host.HTML, "text/html; charset=utf-8"))
    calls: list[dict[str, Any]] = []

    async def extract(data: bytes, **kw: Any) -> Artifact:
        calls.append({"data": data, **kw})
        return Artifact(
            format="html",
            parser="test",
            parser_version="1",
            blocks=(
                Block(id="b0", type="heading", text="Ferry notes", depth=1),
                Block(id="b1", type="paragraph", text="The dusk ferry waits for the lock keeper."),
                Block(
                    id="b2",
                    type="paragraph",
                    text=unfurl_host.HIDDEN,
                    attrs={"hidden_text": {"reason": "display_none", "place": "p"}},
                ),
                Block(id="b3", type="paragraph", text=f"Tracked as {unfurl_host.REFERENCE}."),
            ),
            coverage=Coverage(unit="chars", total=1, extracted=1),
        )

    monkeypatch.setattr(extractors, "extract", extract)
    got = _get("https://docs.example.com/notes.html")
    assert isinstance(got, app.Fetched)
    assert got.text.startswith("# Ferry notes\n\nThe dusk ferry waits for the lock keeper.")
    assert f"Tracked as {unfurl_host.REFERENCE}." in got.text
    assert unfurl_host.HIDDEN not in got.text and "<p" not in got.text
    (call,) = calls
    assert call["data"] == unfurl_host.HTML.encode()
    assert (call["name"], call["media_type"]) == ("page.html", "text/html")


def test_a_page_the_extractor_cannot_read_is_unusable(monkeypatch: pytest.MonkeyPatch) -> None:
    _served(monkeypatch, lambda _r: _page(unfurl_host.HTML, "text/html"))

    async def unavailable(_data: bytes, **_kw: Any) -> Artifact:
        raise extractors.FormatUnavailable("no extractor is configured for html")

    monkeypatch.setattr(extractors, "extract", unavailable)
    assert _get("https://docs.example.com/notes.html") == app.Unusable("extract: FormatUnavailable")
