"""The mapped reader over HTTP: the requests a mapping pins and nothing else, the class
each answer keeps, its pages, its access lists, the share every follow-up waits for,
and the deadline of every call. No test sends a request over the network."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from conformance_fakes import outcome, qualified
from loom_source_worker import budget, sync
from loom_source_worker.budget import FEATURE
from loom_source_worker.conformance import criteria, harness
from loom_source_worker.conformance.fake_upstream import Faults, HttpAnswer, Recorded, http_key
from loom_source_worker.conformance.fixtures import Expect, FixtureSet, Manifest, fixtures_digest
from loom_source_worker.conformance.spec import Conformance
from loom_source_worker.loom_client import ToolCallerLoom
from loom_source_worker.mapping import HttpCall, LiveOp, ToolCall, load
from loom_source_worker.readers.http_mapped import HttpBinder, HttpSite
from loom_source_worker.readers.mapped import MappedOperation
from loom_source_worker.readers.mcp_mapped import McpSite
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync_types import (
    CallsPerStep,
    Page,
    ReaderError,
    SourceReader,
    SyncAccess,
    ToolResult,
)
from loom_source_worker.upstream_http import PinnedOrigin, Spacing
from mapped_fakes import (
    HTTP_MAPPING,
    ORIGIN,
    PIN,
    TOKEN,
    Clock,
    Origin,
    PagesApi,
    bound_to,
    json_answer,
    page_of,
    profile,
    token_file,
    tool_call,
)
from test_sync_engine import _Backend, _ok, _Server, _turn


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


def _mapping(**changed: Any) -> dict[str, Any]:
    raw = copy.deepcopy(HTTP_MAPPING)
    for key, value in changed.items():
        raw[key] = value
    return raw


def _reader(site: Origin, raw: dict[str, Any] | None = None, **options: Any) -> SourceReader:
    raw = raw or _mapping()
    held = profile("http_mapped", raw, **options.pop("keys", {}))
    return HttpSite(held, **site.options(**options)).reader(bound_to("http_mapped", raw))


async def _pages(reader: SourceReader, checkpoint: str | None = None) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=True, deadline=_soon())]


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for page in pages for item in page.items]


async def test_a_turn_sends_the_requests_the_mapping_pins(tmp_path: Path) -> None:
    """Fails when a listing page or a fetch goes anywhere but the pinned path at the one
    address the origin's name resolved to, when a placeholder is not one encoded path
    segment or query value, when a query key with no value is sent, or when a request
    carries no bearer token."""
    api = PagesApi(["guides/one", "two", "three"])
    site = Origin(api)
    reader = _reader(site, keys={"credential_file": str(token_file(tmp_path))})

    pages = await _pages(reader)
    document = await reader.fetch("guides/one", deadline=_soon())

    assert _ids(pages) == ["guides/one", "two", "three"] and pages[-1].complete
    assert site.targets() == ["/v1/pages", "/v1/pages?token=2", "/v1/pages/guides%2Fone"]
    assert (document.title, document.text) == ("Page guides/one", "The text of guides/one.")
    for request in site.requests:
        assert request.url.host == str(PIN) and request.headers["host"] == "pages.example.com"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["accept"] == "application/json"


async def test_a_mapping_header_replaces_the_default_accept_in_any_spelling() -> None:
    raw = _mapping()
    raw["fetch"]["http"]["headers"] = {"Accept": "application/vnd.acme+json"}
    site = Origin(PagesApi(["one"]))
    await _reader(site, raw).fetch("one", deadline=_soon())
    (request,) = site.requests
    assert request.headers.get_list("accept") == ["application/vnd.acme+json"]


async def test_a_profile_without_a_credential_file_sends_no_token() -> None:
    site = Origin(PagesApi(["one"]))
    await _pages(_reader(site))
    assert [request.headers.get("authorization") for request in site.requests] == [None]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "reconnect_required"),
        (403, "denied"),
        (404, "not_found"),
        (410, "not_found"),
        (429, "rate_limited"),
        (500, "upstream_unavailable"),
        (302, "protocol"),
    ],
)
async def test_each_answer_of_a_fetch_keeps_its_class(status: int, code: str) -> None:
    api = PagesApi(["one"])
    api.refusals["/v1/pages/one"] = json_answer({"message": "no"}, status)
    with pytest.raises(ReaderError) as refused:
        await _reader(Origin(api)).fetch("one", deadline=_soon())
    assert refused.value.code == code


async def test_a_fetch_the_mapping_reads_as_removed_is_not_found() -> None:
    raw = _mapping()
    raw["fetch"]["tombstone"] = {"path": "$.state", "equals": ["archived"]}
    api = PagesApi(["one"])
    api.pages["one"]["state"] = "archived"
    with pytest.raises(ReaderError, match="^not_found$"):
        await _reader(Origin(api), raw).fetch("one", deadline=_soon())


def _linked(style: str) -> dict[str, Any]:
    """The mapping, its listing paged by the `Link` header or a next URL in the body."""
    raw = _mapping()
    listing = raw["list"]
    listing["http"] = {"path": ["v1", "pages"]}
    listing["changed_since"] = False
    del listing["next_cursor_path"]
    listing["pagination"] = {"style": style}
    if style == "next_url":
        listing["pagination"]["next_url_path"] = "$.next"
    return raw


@pytest.mark.parametrize("style", ["link_header", "next_url"])
async def test_a_listing_follows_the_next_page_the_upstream_names(style: str) -> None:
    """Fails when a listing paged by a link does not follow it, or follows one to
    another origin instead of refusing it."""
    items = [{"id": one, "rev": "r1", "updated_at": "2026-03-01T10:00:00Z"} for one in "abc"]
    following = {"0": f"{ORIGIN}/v1/pages?after=2", "2": ""}

    def answer(request: httpx.Request) -> httpx.Response:
        start = request.url.params.get("after", "0")
        body = page_of(items, 2, start)
        link = following[start]
        if style == "next_url":
            return json_answer({**body, "next": link or None})
        headers = {"link": f'<{link}>; rel="next"'} if link else {}
        return json_answer(body, **headers)

    site = Origin(answer)
    pages = await _pages(_reader(site, _linked(style)))
    assert _ids(pages) == ["a", "b", "c"] and pages[-1].complete
    assert site.targets() == ["/v1/pages", "/v1/pages?after=2"]

    following["0"] = "https://elsewhere.example.net/v1/pages?after=2"
    site = Origin(answer)
    with pytest.raises(ReaderError, match="^protocol$"):
        await _pages(_reader(site, _linked(style)))
    assert site.targets() == ["/v1/pages"]


@pytest.mark.parametrize("style", ["link_header", "next_url"])
async def test_a_relative_next_page_resolves_against_the_page_that_named_it(style: str) -> None:
    """Fails when a relative next page is read against the listing's own path rather
    than the page that named it, as RFC 3986 resolves it: the third page, which the page
    at `/v1/pages/2` names `3`, would be asked at `/v1/3`."""
    items = [{"id": one, "rev": "r1", "updated_at": "2026-03-01T10:00:00Z"} for one in "abcde"]
    named = {
        "/v1/pages": (items[:2], "pages/2"),
        "/v1/pages/2": (items[2:4], "3"),
        "/v1/pages/3": (items[4:], ""),
    }

    def answer(request: httpx.Request) -> httpx.Response:
        listed, link = named[request.url.path]
        if style == "next_url":
            return json_answer({"data": listed, "next": link or None})
        headers = {"link": f'<{link}>; rel="next"'} if link else {}
        return json_answer({"data": listed}, **headers)

    site = Origin(answer)
    pages = await _pages(_reader(site, _linked(style)))
    assert _ids(pages) == list("abcde") and pages[-1].complete
    assert site.targets() == ["/v1/pages", "/v1/pages/2", "/v1/pages/3"]


async def test_a_follow_up_request_waits_for_the_share_and_fills_the_document() -> None:
    """Fails when a follow-up's answer is not read into the document, or when the
    follow-up is sent without waiting for the share: the turn's own step allowed only
    the fetch."""
    raw = _mapping()
    raw["fetch"]["follow_ups"] = [
        {"name": "labels", "call": {"path": ["v1", "pages", {"$value": "document_id"}, "labels"]}}
    ]
    raw["fetch"]["tags_path"] = "$.follow_ups.labels.data[*].name"
    api = PagesApi(["one"])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/pages/one/labels":
            return json_answer({"data": [{"name": "ops"}, {"name": "deploy"}]})
        return api(request)

    site = Origin(answer)
    reader = _reader(site, raw)
    waited: list[list[str]] = []

    async def before_call() -> None:
        waited.append(site.targets())

    assert isinstance(reader, CallsPerStep)
    reader.before_call = before_call
    document = await reader.fetch("one", deadline=_soon())
    assert document.tags == ("ops", "deploy")
    assert site.targets() == ["/v1/pages/one", "/v1/pages/one/labels"]
    assert waited == [["/v1/pages/one"]]


async def test_the_access_paths_give_a_fetched_document_its_access_list() -> None:
    """Fails when the access paths of an HTTP fetch do not give the document its list
    read at the fetch, or when a document whose list does not read is read without it."""
    raw = _mapping()
    raw["fetch"]["access_emails_path"] = "$.sharing.people"
    raw["fetch"]["access_anyone_path"] = "$.sharing.public"
    api = PagesApi(["one", "two"])
    api.pages["one"]["sharing"] = {"people": ["ana@example.com"], "public": False}
    api.pages["two"]["sharing"] = {"public": True}
    reader = _reader(Origin(api), raw)
    document = await reader.fetch("one", deadline=_soon())
    assert document.access is not None and document.access.checked_at
    assert document.access == SyncAccess(
        emails=("ana@example.com",), checked_at=document.access.checked_at
    )
    with pytest.raises(ReaderError, match="^protocol$"):
        await reader.fetch("two", deadline=_soon())


def _text_fetch(**changed: Any) -> dict[str, Any]:
    """A mapping whose fetch reads a page's text."""
    raw = _mapping(**changed)
    raw["fetch"] = {
        "http": {"path": ["p", {"$value": "document_id"}], "result": "text"},
        "result": "text",
        "media_type": "text/plain",
    }
    return raw


@pytest.mark.parametrize(
    ("declared", "body", "text"),
    [
        (
            "text/plain; charset=iso-8859-1",
            "Caf\u00e9 notes.".encode("latin-1"),
            "Caf\u00e9 notes.",
        ),
        ('text/plain; charset="windows-1252"', b"\x93Quoted\x94", "\u201cQuoted\u201d"),
        ("text/plain", "Caf\u00e9 notes.".encode(), "Caf\u00e9 notes."),
    ],
)
async def test_a_text_result_is_read_in_the_character_set_it_declares(
    declared: str, body: bytes, text: str
) -> None:
    """Fails when a text answer is read as UTF-8 whatever character set it declares: a
    page served as ISO-8859-1 or windows-1252 would be stored with replacement
    characters and no error."""
    headers = {"content-type": declared}
    site = Origin(lambda request: httpx.Response(200, content=body, headers=headers))
    document = await _reader(site, _text_fetch()).fetch("one", deadline=_soon())
    assert document.text == text


_LATIN_NOTES = "Caf\u00e9 notes."


def _latin_answer(request: httpx.Request) -> httpx.Response:
    """A text answer in a character set other than UTF-8, which a request that reads
    JSON decodes with a replacement character."""
    declared = {"content-type": "text/plain; charset=iso-8859-1"}
    return httpx.Response(200, content=_LATIN_NOTES.encode("latin-1"), headers=declared)


async def test_a_request_reads_its_call_s_result_and_one_that_names_another_is_refused() -> None:
    """Fails when a profile whose text fetch names no request `result` is refused at
    load, or when that request asks for JSON and reads its page as UTF-8 whatever
    character set it declares; or when a request whose `result` contradicts its call
    loads: a text fetch's that reads JSON, or a structured listing's or listing level's
    that reads text, whose answer would hold no JSON to read; or when a JSON text call is
    refused for either."""
    unnamed = _text_fetch()
    del unnamed["fetch"]["http"]["result"]
    site = Origin(_latin_answer)
    document = await _reader(site, unnamed).fetch("one", deadline=_soon())
    assert (document.text, site.requests[-1].headers["accept"]) == (_LATIN_NOTES, "text/*")
    text = _text_fetch()
    text["fetch"]["http"]["result"] = "json"
    listing = _mapping()
    listing["list"]["http"]["result"] = "text"
    level = _mapping()
    children = ["v1", "pages", {"$value": "parent"}, "children"]
    level["list"]["levels"] = [
        {"call": {"path": children, "result": "text"}, "items_path": "$.data", "id_path": "$.id"}
    ]
    for wrong in (text, listing, level):
        with pytest.raises(ValueError, match="an HTTP request's result is text for a text call"):
            load(json.dumps(wrong).encode())
    for result in ("json", "text"):
        either = _mapping()
        either["fetch"]["result"] = "json_text"
        either["fetch"]["http"]["result"] = result
        load(json.dumps(either).encode())


async def test_a_text_follow_up_whose_request_names_no_result_reads_text() -> None:
    """Fails when a text follow-up whose request names no `result` asks for JSON and
    reads its answer as UTF-8 whatever character set it declares, where a text fetch's
    request reads text."""
    raw = _mapping()
    notes = ["v1", "pages", {"$value": "document_id"}, "notes"]
    raw["fetch"]["follow_ups"] = [{"name": "notes", "call": {"path": notes}, "result": "text"}]
    raw["fetch"]["text_path"] = "$.follow_ups.notes"
    api = PagesApi(["one"])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/pages/one/notes":
            return _latin_answer(request)
        return api(request)

    site = Origin(answer)
    document = await _reader(site, raw).fetch("one", deadline=_soon())
    assert (document.text, site.requests[-1].headers["accept"]) == (_LATIN_NOTES, "text/*")


async def test_a_text_live_operation_whose_request_names_no_result_reads_text() -> None:
    """Fails when a text live operation whose request names no `result` asks for JSON
    and reads its answer as UTF-8 whatever character set it declares, where a text
    fetch's request reads text."""
    site = Origin(_latin_answer)
    notes = {
        "name": "notes",
        "description": "A space's notes.",
        "call": {"path": ["v1", "notes"], "query": {"space": {"$param": "space"}}},
        "parameters": _PAGE_COUNT["parameters"],
        "result": "text",
        "golden": {"space": "docs"},
    }
    mapping = load(json.dumps(_mapping(live_ops=[notes])).encode())
    origin = PinnedOrigin(ORIGIN, site, site.resolve, site.sleep)
    operation = MappedOperation(
        mapping.live_ops[0],
        mapping,
        lambda upstream: HttpBinder(mapping, origin, token=None),
        spacing=Spacing(),
    )
    value = await operation.run({"space": "docs"}, upstream=None, deadline=_soon())
    assert (value, site.requests[-1].headers["accept"]) == (_LATIN_NOTES, "text/*")


async def test_a_text_result_in_a_character_set_the_reader_does_not_decode_is_protocol() -> None:
    """Fails when a text answer that declares a character set the reader does not
    decode is read as UTF-8 rather than refused, or is refused before the mapping's
    error states are matched against it read as UTF-8."""
    disabled = {
        "matcher": {"is_error": False, "text_prefix": "API disabled"},
        "state": "upstream_disabled",
        "action": "An admin turns API access on.",
    }
    raw = _text_fetch(error_states=[disabled])
    headers = {"content-type": "text/plain; charset=utf-7"}
    for body, code in ((b"Some text.", "protocol"), (b"API disabled.", "upstream_disabled")):
        site = Origin(lambda request, body=body: httpx.Response(200, content=body, headers=headers))
        with pytest.raises(ReaderError) as refused:
            await _reader(site, raw).fetch("one", deadline=_soon())
        assert refused.value.code == code


async def test_an_html_page_is_read_as_markdown() -> None:
    raw = _mapping()
    raw["fetch"] = {
        "http": {"path": ["p", {"$value": "document_id"}], "result": "text"},
        "result": "text",
        "media_type": "text/html",
    }
    html = (
        "<html><head><title>Runbook</title></head>"
        "<body><h1>Deploy</h1><p>Roll.</p><img src='/diagram.png'></body>"
    )
    site = Origin(lambda request: httpx.Response(200, text=html))
    document = await _reader(site, raw).fetch("one", deadline=_soon())
    assert document.mime_type == "text/markdown" and document.title == "Runbook"
    assert document.text == "# Deploy\n\nRoll." and document.dropped == (("img", 1),)
    assert site.requests[0].headers["accept"] == "text/*"


def _gaps(times: list[float]) -> list[float]:
    return [later - earlier for earlier, later in zip(times, times[1:], strict=False)]


async def test_the_mapping_pacing_spaces_every_call_of_every_reader() -> None:
    """Fails when two calls reach the origin closer than the mapping's pacing allows, or
    when each reader of the profile starts the pace again: a turn's live checks build
    readers one after another, and each one's first call would reach the origin with no
    wait after the last one's."""
    clock = Clock()
    site = Origin(PagesApi(["a", "b", "c", "d", "e"]))
    site.clock = clock
    raw = _mapping(pacing={"requests_per_second": 20})
    held = HttpSite(profile("http_mapped", raw), **site.options(clock=clock, sleep=clock.sleep))

    await _pages(held.reader(bound_to("http_mapped", raw)))
    await held.reader(bound_to("http_mapped", raw)).fetch("a", deadline=clock.t + 30)

    assert site.targets() == ["/v1/pages", "/v1/pages?token=2", "/v1/pages?token=4", "/v1/pages/a"]
    assert _gaps(site.times) == pytest.approx([0.05] * 3)


async def test_a_pace_that_lets_a_turn_read_no_document_ends_it_timeout_at_once() -> None:
    """Fails when a turn whose next call the mapping's pacing allows only past its
    deadline waits for the deadline, holding the worker idle, or does not report its
    profile with the time that call may start, so the worker would claim the profile's
    sources before it; or when such a turn ends `partial` with no error although its
    first call started at once and it stored nothing: every turn would end there, and
    the source would list a page at each interval of the pace and never read it."""
    clock = Clock()
    started = clock.t
    site = Origin(PagesApi(["a", "b"]))
    # One request every 1,000 s, longer than the turn: the listing alone fits.
    raw = _mapping(pacing={"requests_per_second": 0.001})
    held = HttpSite(profile("http_mapped", raw), **site.options(clock=clock, sleep=clock.sleep))

    reader = held.reader(bound_to("http_mapped", raw))
    report = await _turn(_Server(), _Backend(reader), clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "timeout")
    assert report.retry_after_s == 0
    assert report.paced_until == ("d" * 64, pytest.approx(started + 1000.0))
    assert site.targets() == ["/v1/pages"] and clock.t == started


def _paced_reader(clock: Clock, site: Origin, requests_per_second: float) -> SourceReader:
    """A reader of a profile paced at `requests_per_second`, each request ended 0.5 s
    after it starts, on `clock`."""
    raw = _mapping(pacing={"requests_per_second": requests_per_second})
    options = site.options(clock=clock, sleep=clock.sleep, call_timeout_s=0.5)
    return HttpSite(profile("http_mapped", raw), **options).reader(bound_to("http_mapped", raw))


async def test_a_pace_wait_that_leaves_the_next_turn_its_request_leaves_no_profile_out() -> None:
    """Fails when a turn that its pace ended with a wait that leaves a turn claimed then
    the request's whole timeout reports its profile to be left out of the claims: the
    next turn waits for that pace within its own time and sends the request, and a
    host's run that leaves every profile out ends with the sources still due."""
    clock = Clock()
    started = clock.t
    site = Origin(PagesApi(["a", "b"]))
    # One request every 1.25 s in a turn that reads for 2 s: the listing is sent at 0
    # and the fetch of `a` at 1.25, and that of `b` may start at 2.5, 1.25 s on, which
    # leaves a turn claimed then 0.75 s, more than the request's 0.5 s.
    reader = _paced_reader(clock, site, 0.8)
    server = _Server()
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 2

    report = await _turn(server, _Backend(reader), clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert report.paced_until is None
    assert site.targets() == ["/v1/pages", "/v1/pages/a"]
    assert clock.t == pytest.approx(started + 1.25)


async def test_a_pace_wait_just_under_a_turn_leaves_the_profile_out() -> None:
    """Fails when a turn that its pace ended with a wait a few milliseconds under a
    turn's length leaves its profile in the claims: the next turn, claimed at once,
    would wait nearly all its time for that pace and leave the request those few
    milliseconds of its timeout, and with nothing committed yet the request cut short
    would end that turn `timeout` and back the source off."""
    clock = Clock()
    started = clock.t
    site = Origin(PagesApi(["a", "b"]))
    # One request every 1.992 s in a turn that reads for 2 s: the listing is sent at 0
    # and the fetch of `a` at 1.992, and that of `b` may start 1.992 s on, which leaves
    # a turn claimed then 8 ms of the request's 0.5 s.
    reader = _paced_reader(clock, site, 0.502)
    server = _Server()
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 2

    report = await _turn(server, _Backend(reader), clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert report.paced_until == ("d" * 64, pytest.approx(started + 2 / 0.502))
    assert site.targets() == ["/v1/pages", "/v1/pages/a"]


async def test_the_turns_of_a_paced_profile_read_on_past_the_request_the_pace_cut() -> None:
    """Fails when a turn that its pace cut before it committed a page or stored a
    document leaves its profile in the claims: the next turn, claimed at once, waits
    for the pace out of its own time, lists the page again and is cut at the same
    request, every turn after it too, so `b` is never read. Fails too when such a turn,
    whose first request the pace held, ends `timeout`: a turn claimed once the pace
    allows a request reads on."""
    clock = Clock()
    started = clock.t
    site = Origin(PagesApi(["a", "b"]))
    # One request every 1.25 s in a turn that reads for 2 s. The first turn lists at 0,
    # fetches `a` at 1.25 and is cut at `b`. The second, claimed at once at 1.25, lists
    # at 2.5 and is cut at `b` again, having moved nothing on. The third, claimed at
    # 3.75 when the pace allows a request, lists then and fetches `b` at 5.
    raw = _mapping(pacing={"requests_per_second": 0.8})
    options = site.options(clock=clock, sleep=clock.sleep, call_timeout_s=0.5)
    held = HttpSite(profile("http_mapped", raw), **options)
    server = _Server()
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 2

    reports: list[sync.TurnReport] = []
    for _ in range(3):
        if reports and (paced := reports[-1].paced_until) is not None:
            clock.t = paced[1]  # a worker leaves the profile out of its claims until then
        reader = held.reader(bound_to("http_mapped", raw))
        reports.append(await _turn(server, _Backend(reader), clock=clock))

    assert [(report.listing, report.error) for report in reports] == [
        ("partial", ""),
        ("partial", ""),
        ("complete", ""),
    ]
    assert [report.paced_until for report in reports] == [
        None,
        ("d" * 64, pytest.approx(started + 3.75)),
        None,
    ]
    assert site.targets() == [
        "/v1/pages",
        "/v1/pages/a",
        "/v1/pages",
        "/v1/pages",
        "/v1/pages/b",
    ]
    assert sorted(server.copies) == ["a", "b"]


@pytest.mark.parametrize("batches", [False, True])
async def test_a_paced_turn_whose_refreshes_loom_stored_reads_on(batches: bool) -> None:
    """Fails when a turn that its pace cut before its first page commit, after Loom
    wrote the list of a copy it held, ends `timeout` or leaves its profile out of the
    claims: the next turn fetches only what is still due. A put writes the list to the
    copy alone and answers `unchanged`; a batch writes the copy whole and answers
    `stored`, once the turn sends the batch of the page that was cut, after the cut. A
    mirrored source reads each list again once it is past half its bound, and a page
    whose lists are all due would end each turn of that refresh `timeout` and back the
    source off. The second turn, claimed at once, lists at 2.5 when the pace allows,
    skips `a` and is cut at `b`; the third, claimed when the pace allows a request,
    fetches `b`."""
    clock = Clock()
    started = clock.t
    api = PagesApi(["a", "b"])
    for page in api.pages.values():
        page["sharing"] = {"people": ["ana@example.com"], "public": False}
    raw = _mapping(pacing={"requests_per_second": 0.8})
    raw["fetch"]["access_emails_path"] = "$.sharing.people"
    raw["fetch"]["access_anyone_path"] = "$.sharing.public"
    site = Origin(api)
    options = site.options(clock=clock, sleep=clock.sleep, call_timeout_s=0.5)
    held = HttpSite(profile("http_mapped", raw), **options)
    server = _Server()
    # A turn that sends batches keeps half its reading time for its last batch: each
    # turn reads for 2 s.
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + (4 if batches else 2)
    server.features = [sync.ACCESS_LISTS, *([sync.PUT_BATCH] if batches else [])]
    server.access, server.lag_bound_s = "mirrored", 3600
    for key in "ab":
        # The copy holds the page at its revision, with a list that was never read.
        server.hold(key, "r1", f"The text of {key}.")

    reports: list[sync.TurnReport] = []
    for _ in range(3):
        if reports and (paced := reports[-1].paced_until) is not None:
            clock.t = paced[1]
        reader = held.reader(bound_to("http_mapped", raw))
        reports.append(await _turn(server, _Backend(reader), clock=clock))

    assert [(report.listing, report.error) for report in reports] == [
        ("partial", ""),
        ("partial", ""),
        ("complete", ""),
    ]
    assert [report.paced_until for report in reports] == [
        None,
        ("d" * 64, pytest.approx(started + 3.75)),
        None,
    ]
    assert site.targets() == ["/v1/pages", "/v1/pages/a", "/v1/pages", "/v1/pages", "/v1/pages/b"]
    assert server.uploaded() == ["a", "b"]
    assert len(server.sent("put_batch")) == (2 if batches else 0)
    assert sum(report.counts["uploaded"] for report in reports) == (2 if batches else 0)


async def test_a_paced_turn_whose_put_loom_keeps_out_moved_nothing_on() -> None:
    """Fails when a turn that its pace cut after Loom answered `unchanged` for a document
    with no copy counts as having moved its source on: Loom stored nothing, as for a
    document it keeps out, so every turn would fetch that document again and be cut at
    the same request, never reading further and never showing an error. The turn
    leaves its profile out of the claims until the pace allows that request, and ends
    `timeout`, as its listing started at its claim."""
    clock = Clock()
    started = clock.t
    site = Origin(PagesApi(["a", "b"]))
    server = _Server()
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 2
    # Loom keeps `a` out, and the claim does not name it.
    server.excluded, server.sends_excluded = ["a"], False

    report = await _turn(server, _Backend(_paced_reader(clock, site, 0.8)), clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "timeout")
    assert report.paced_until == ("d" * 64, pytest.approx(started + 2.5))
    assert site.targets() == ["/v1/pages", "/v1/pages/a"]
    assert [put["document_id"] for put in server.sent("put")] == ["a"]
    assert report.counts["unchanged"] == 1 and not server.copies


class _ClaimWith(_Server):
    """`_Server` whose claim answer also carries the share `budget` and asks the turn to
    `qualify`, each when given."""

    def __init__(
        self, *, budget: dict[str, Any] | None = None, qualify: dict[str, Any] | None = None
    ) -> None:
        super().__init__()
        self.budget, self.qualify = budget, qualify

    def _claim(self, arguments: dict[str, Any]) -> ToolResult:
        answer = super()._claim(arguments)
        if self.budget is not None:
            answer.structured["budget"] = self.budget
        if self.qualify is not None:
            answer.structured["source"]["qualify"] = self.qualify
        return answer


@pytest.mark.parametrize("spent_by", ["qualification", "paused share", "zero share"])
async def test_a_turn_whose_listing_started_late_is_not_stalled(
    spent_by: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn that its pace cut before it moved on ends `timeout` although
    its qualification, a pause of its share or a share of no steps until its renewal
    spent 1.5 s of its 2 s before the listing: the pace let the listing start at once,
    but the listing had a quarter of the turn, and a turn claimed when the pace allows a
    request reads on."""
    clock = Clock()
    started = clock.t
    site = Origin(PagesApi(["a", "b"]))
    backend = _Backend(_paced_reader(clock, site, 0.8))
    if spent_by == "qualification":
        server = _ClaimWith(qualify={"stage": "live", "reason": "first"})
        server.features = [sync.CONTRACT_V2]

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            raise AssertionError("the qualification is scripted")

        subject = harness.Subject(
            spec_digest="d" * 64,
            conformance=Conformance(words=("listing",)),
            make_reader=make_reader,
            credential_mode="service",
        )

        async def qualify(
            subject: harness.Subject, *, stage: Any, deadline: float, now: Any, steps: Any
        ) -> harness.CapabilityResult:
            await clock.sleep(1.5)
            return harness.failed(subject, "harness_error", stage=stage, now=now)

        monkeypatch.setattr(backend, "qualification_plan", lambda binding: subject)
        monkeypatch.setattr(harness, "qualify", qualify)
    elif spent_by == "paused share":
        server = _ClaimWith(budget={"rps": 1000.0, "ends_in_s": 60.0, "paused_for_s": 1.5})
        server.features = [FEATURE]
    else:
        # A share of 0 a second, as a budget store that does not answer grants, is
        # renewed at 75% of its 2 s, and the renewal answers a share that holds no step.
        server = _ClaimWith(budget={"rps": 0.0, "ends_in_s": 2.0})
        server.features = [FEATURE]
        monkeypatch.setattr(budget, "RENEW_LOW", 0.75)
        monkeypatch.setattr(budget, "RENEW_HIGH", 0.75)
        renewed = {"source_id": "source-1", "budget": {"rps": 1000.0, "ends_in_s": 60.0}}
        server.scripted["renew"] = [_ok(renewed)]
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 2

    report = await sync.run_turn(
        ToolCallerLoom(server.call_tool, org="acme", sleep=server.sleep),
        backend,
        readers=["mcp_mapped"],
        digests=["d" * 64],
        limits=sync.SyncLimits(),
        now=clock,
        sleep=clock.sleep,
    )

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert report.paced_until == ("d" * 64, pytest.approx(started + 1.5 + 1.25))
    assert site.targets() == ["/v1/pages"]
    assert ("qualification" in server.commits[-1]) == (spent_by == "qualification")
    assert len(server.sent("renew")) == (1 if spent_by == "zero share" else 0)


@pytest.mark.parametrize("in_a_turn", [True, False])
async def test_a_live_check_the_pace_leaves_no_time_fails_by_its_deadline(in_a_turn: bool) -> None:
    """Fails when a live check whose next request the mapping's pacing allows only past
    the check's deadline fails `reader:timeout`, which reads as an upstream that timed
    out, in a turn or in the qualify command: the upstream was not asked, and the check
    ran out of time."""
    clock = Clock()
    site = Origin(PagesApi(["a", "b", "c"]))
    raw = _mapping(pacing={"requests_per_second": 0.001})
    held = HttpSite(profile("http_mapped", raw), **site.options(clock=clock, sleep=clock.sleep))

    async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        return held.reader(bound_to("http_mapped", raw))

    async def step() -> None:
        pass

    subject = harness.Subject(
        spec_digest="a" * 64,
        conformance=Conformance(words=("listing",)),
        make_reader=make_reader,
        credential_mode="service",
    )
    if in_a_turn:
        subject = sync._Live(step).subject(subject)
    fixtures = FixtureSet("pages", Manifest(version=1, transport="http", expect=Expect()), ())
    bench = criteria.Bench(subject, fixtures, clock.t + 30)

    assert await harness._checked(criteria.CRITERIA["listing"].live, bench) == "deadline"
    assert site.targets() == ["/v1/pages"]


def _dated_recording(directory: Path) -> Path:
    """A recording of the pages API made at noon of 5 March, in two epochs: the first
    lists `d` with a modified time a day past that clock, and the second the changes
    since the first, `b` edited."""

    def exchange(query: dict[str, str], *items: tuple[str, str, str]) -> str:
        listed = [{"id": one, "rev": rev, "updated_at": at} for one, rev, at in items]
        next_token = "2" if not query and len(items) == 2 else None
        body = json.dumps({"data": listed, "next_token": next_token})
        request = {"method": "GET", "path": "/v1/pages", "query": query}
        return json.dumps({"request": request, "response": {"status": 200, "body": body}})

    future = ("d", "r1", "2026-03-06T12:00:00Z")
    files = {
        "e0/list-1.json": exchange(
            {}, ("a", "r1", "2026-03-02T10:00:00Z"), ("b", "r1", "2026-03-02T11:00:00Z")
        ),
        "e0/list-2.json": exchange({"token": "2"}, ("c", "r1", "2026-03-02T12:00:00Z"), future),
        # The changes since the recording's clock, less the listing's lag.
        "e1/list-1.json": exchange(
            {"updated_since": "2026-03-05T11:59:00Z"}, ("b", "r2", "2026-03-05T12:00:00Z"), future
        ),
    }
    expect = {"ids": ["a", "b", "c", "d"], "edited": "b", "unchanged": ["a"], "future_item": "d"}
    manifest = {"version": 1, "transport": "http", "scope": "space", "expect": expect}
    files["manifest.json"] = json.dumps({**manifest, "clock": "2026-03-05T12:00:00+00:00"})
    for name, text in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(text)
    return directory


async def test_a_service_reads_an_http_recording_at_its_clock(tmp_path: Path) -> None:
    """Fails when a service replays an `http_mapped` profile's recording on the wall
    clock rather than the recording's: an item modified past the recording's clock
    would move the changed-since listing's time past it, so `list_changes` would fail
    for a profile whose recording proves it."""
    fixtures = _dated_recording(tmp_path / "fixtures")
    block = {
        "words": ["list_changes"],
        "fixtures": str(fixtures),
        "fixtures_sha256": fixtures_digest(fixtures),
    }
    held = profile("http_mapped", HTTP_MAPPING, conformance=block)
    site = Origin(lambda request: httpx.Response(500))
    backend = ServiceBackend([held], {"http_mapped": partial(HttpSite, **site.options())})
    binding = dataclasses.replace(bound_to("http_mapped", HTTP_MAPPING), profile_digest=held.digest)
    plan = backend.qualification_plan(binding)
    assert plan is not None
    try:
        result = await qualified(plan)
    finally:
        await plan.aclose()
        await backend.aclose()
    assert outcome(result, "list_changes") == ("proven", "")
    assert site.targets() == []


async def test_a_recording_is_replayed_with_no_wait_for_the_pace() -> None:
    """Fails when a service qualifies a paced profile on its recording at the
    upstream's pace: the recording answers each request at once, and at one request
    every 1,000 s each request after the first would be refused as the step's time
    spent long before the qualification's bound."""
    api = PagesApi(["a", "b", "c"])
    exchanges = {}
    for target in ("/v1/pages", "/v1/pages?token=2", "/v1/pages/a"):
        url = httpx.URL(ORIGIN + target)
        answer = api(httpx.Request("GET", url))
        key = http_key("GET", url.path, tuple(sorted(url.params.multi_items())), b"")
        exchanges[key] = HttpAnswer(200, tuple(answer.headers.multi_items()), answer.content)
    raw = _mapping(pacing={"requests_per_second": 0.001})
    held = profile("http_mapped", raw, conformance={"words": ["listing"]})
    backend = ServiceBackend([held])
    binding = dataclasses.replace(bound_to("http_mapped", raw), profile_digest=held.digest)
    plan = backend.qualification_plan(binding)
    assert plan is not None
    try:
        reader = await plan.make_reader(Recorded(scope="space", http=exchanges), Faults())
        pages = await _pages(reader)
        document = await reader.fetch("a", deadline=_soon())
    finally:
        await plan.aclose()
        await backend.aclose()
    assert _ids(pages) == ["a", "b", "c"] and document.title == "Page a"


# A live operation over HTTP: how many pages a space holds.
_PAGE_COUNT = {
    "name": "page_count",
    "description": "How many pages a space holds.",
    "call": {"path": ["v1", "count"], "query": {"space": {"$param": "space"}}},
    "parameters": {
        "type": "object",
        "properties": {"space": {"type": "string", "maxLength": 64}},
        "required": ["space"],
        "additionalProperties": False,
    },
    "result_path": "$.pages",
    "result_schema": {"type": "integer", "minimum": 0},
    "golden": {"space": "docs"},
}


def _live_bench(subject: harness.Subject, *epochs: Recorded) -> criteria.Bench:
    expect = Expect(live_ops=(subject.live_ops[0].name,))
    manifest = Manifest(version=1, transport="http", epochs=("e0",)[: len(epochs)], expect=expect)
    return criteria.Bench(subject, FixtureSet("ops", manifest, epochs), _soon())


async def test_a_service_runs_an_http_live_operation_on_its_recording_and_at_the_pace() -> None:
    """Fails when a service's qualification of an `http_mapped` profile holds none of its
    mapping's live operations, which would fail `live_ops` as `binding:page_count` while
    the same operation over tools qualifies beside a host; when one runs on its recording
    at the mapping's pace, or reaches the upstream itself; or when its run on the
    upstream itself does not wait for the pace of the profile's readers."""
    clock = Clock()
    site = Origin(lambda request: json_answer({"pages": 4}))
    # One request every 1,000 s: a recording answers at once, and the upstream itself
    # takes one request.
    raw = _mapping(pacing={"requests_per_second": 0.001}, live_ops=[_PAGE_COUNT])
    held = profile("http_mapped", raw, conformance={"words": ["live_ops"]})
    sites = {"http_mapped": partial(HttpSite, **site.options(clock=clock, sleep=clock.sleep))}
    backend = ServiceBackend([held], sites)
    binding = dataclasses.replace(bound_to("http_mapped", raw), profile_digest=held.digest)
    url = httpx.URL(ORIGIN + "/v1/count?space=docs")
    key = http_key("GET", url.path, tuple(sorted(url.params.multi_items())), b"")
    recorded = Recorded(http={key: HttpAnswer(200, (), json.dumps({"pages": 4}).encode())})
    plan = backend.qualification_plan(binding)
    assert plan is not None
    check = criteria.CRITERIA["live_ops"]
    assert check.live is not None
    try:
        (operation,) = plan.live_ops
        assert (operation.name, operation.binding_read_only()) == ("page_count", True)
        for _ in range(2):
            assert await harness._checked(check.offline, _live_bench(plan, recorded)) == ""
        assert site.targets() == []
        assert await harness._checked(check.live, _live_bench(plan)) == ""
        # The next request may start 1,000 s after the first, past the check's deadline.
        assert await harness._checked(check.live, _live_bench(plan)) == "deadline:page_count"
    finally:
        await plan.aclose()
        await backend.aclose()
    assert site.targets() == ["/v1/count?space=docs"] and recorded.misses == 0


@pytest.mark.parametrize("read_post", [True, False])
async def test_a_live_operation_posts_only_where_the_mapping_marks_a_read(read_post: bool) -> None:
    """Fails when a live operation whose binding is a POST the mapping does not mark a
    read passes as read-only, or sends its request: a mapping that holds one is refused
    when it loads, the operation's model refuses it, and the operation refuses one built
    past the model again."""
    site = Origin(lambda request: json_answer({"pages": 4}))
    mapping = load(json.dumps(HTTP_MAPPING).encode())
    call = {
        "method": "POST",
        "path": ["v1", "count"],
        "body": {"space": {"$param": "space"}},
        "read_post": read_post,
    }
    op = LiveOp.model_validate_json(
        json.dumps({**_PAGE_COUNT, "call": {**call, "read_post": True}})
    )
    if not read_post:
        with pytest.raises(ValueError, match="POST is marked a read"):
            LiveOp.model_validate_json(json.dumps({**_PAGE_COUNT, "call": call}))
        # Built past the model's check, which the operation does not rely on.
        op = op.model_copy(update={"call": op.call.model_copy(update={"read_post": False})})
    origin = PinnedOrigin(ORIGIN, site, site.resolve, site.sleep)

    def binder_of(upstream: Recorded | None) -> HttpBinder:
        return HttpBinder(mapping, origin, token=None)

    async def no_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        raise AssertionError("the live operations read through no reader")

    subject = harness.Subject(
        spec_digest="a" * 64,
        conformance=Conformance(words=("live_ops",)),
        make_reader=no_reader,
        credential_mode="service",
        live_ops=(MappedOperation(op, mapping, binder_of, spacing=Spacing()),),
    )
    live = criteria.CRITERIA["live_ops"].live
    assert live is not None
    reason = await harness._checked(live, _live_bench(subject))
    assert (reason, site.targets()) == (
        ("", ["/v1/count"]) if read_post else ("binding:page_count", [])
    )


async def test_a_stalled_call_ends_inside_the_call_timeout() -> None:
    """Fails when an origin that never answers holds a call past its own deadline, which
    comes long before the step's."""
    site = Origin(PagesApi(["one"]))
    site.hangs = True
    reader = _reader(site, call_timeout_s=0.2)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(ReaderError, match="^timeout$"):
        await reader.fetch("one", deadline=_soon())
    assert loop.time() - started < 1.2


async def test_a_post_that_is_no_read_or_a_tool_call_is_refused_before_any_request() -> None:
    """Fails when the binder sends a POST the mapping does not mark a read, or a tool
    call, instead of refusing it before any request. The walk names only the mapping's
    requests, which is what holds a GET to them."""
    site = Origin(lambda request: json_answer({}))
    mapping = load(json.dumps(HTTP_MAPPING).encode())
    origin = PinnedOrigin(ORIGIN, site, site.resolve, site.sleep)
    binder = HttpBinder(mapping, origin, token=None)
    post = HttpCall(method="POST", path=("v1", "search"), body={"query": "runbook"})
    for call in (post, ToolCall.model_validate(tool_call("get"))):
        with pytest.raises(ReaderError, match="^tool_not_allowed$"):
            await binder.call(call, {}, _soon())
    assert site.requests == []


@pytest.mark.parametrize(
    ("reader", "document", "rule"),
    [
        ("http_mapped", {"origin": "http://127.0.0.1:8080"}, "https origin"),
        ("http_mapped", {"max_pages": 10}, "no other key"),
        ("http_mapped", {"mapping": None}, "no other key"),
        ("http_mapped", {"mapping": "tool"}, "is an HTTP request"),
        ("http_mapped", {"mapping": "claiming"}, r"at \$\.conformance"),
        ("mcp_mapped", {"path": "/mcp"}, "calls a tool"),
        ("mcp_mapped", {"mapping": "tool"}, "server's path"),
        ("mcp_mapped", {"mapping": "tool", "path": "/mcp?a=1"}, "server's path"),
    ],
)
def test_a_mapped_profile_holds_its_mapping_and_its_own_keys_alone(
    reader: str, document: dict[str, Any], rule: str
) -> None:
    """Fails when a mapped profile is admitted over plain HTTP, with a key its reader
    does not take, with no mapping, with a mapping of the other transport, with a
    mapping that claims words a service would not qualify, or for a protocol server
    with no plain path."""
    tool_mapping = _mapping()
    tool_mapping["fetch"] = {
        **{key: value for key, value in tool_mapping["fetch"].items() if key != "http"},
        **tool_call("get", id={"$value": "document_id"}),
    }
    del tool_mapping["list"]
    tool_mapping["removed"] = {"mode": "none"}
    keys = {"reader": reader, "origin": ORIGIN, "mapping": copy.deepcopy(HTTP_MAPPING), **document}
    if keys["mapping"] == "tool":
        keys["mapping"] = tool_mapping
    if keys["mapping"] == "claiming":
        keys["mapping"] = {**HTTP_MAPPING, "conformance": {"words": ["listing"]}}
    if keys["mapping"] is None:
        del keys["mapping"]
    site = Origin(lambda request: json_answer({}))
    held = parse_profile(json.dumps(keys).encode())
    built = HttpSite if reader == "http_mapped" else McpSite
    with pytest.raises(ValueError, match=rule):
        built(held, **site.options())
