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
from loom_source_worker import sync
from loom_source_worker.conformance import criteria, harness
from loom_source_worker.conformance.fake_upstream import Faults, HttpAnswer, Recorded, http_key
from loom_source_worker.conformance.fixtures import Expect, FixtureSet, Manifest
from loom_source_worker.conformance.spec import Conformance
from loom_source_worker.mapping import HttpCall, LiveOp, ToolCall, load
from loom_source_worker.readers.http_mapped import HttpBinder, HttpSite
from loom_source_worker.readers.mapped import MappedOperation
from loom_source_worker.readers.mcp_mapped import McpSite
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync_types import CallsPerStep, Page, ReaderError, SourceReader, SyncAccess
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
from test_sync_engine import _Backend, _Server, _turn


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


async def test_an_html_page_is_read_as_markdown() -> None:
    raw = _mapping()
    raw["fetch"] = {
        "http": {"path": ["p", {"$value": "document_id"}], "result": "text"},
        "result": "text",
        "media_type": "text/html",
    }
    html = "<html><head><title>Runbook</title></head><body><h1>Deploy</h1><p>Roll.</p></body>"
    site = Origin(lambda request: httpx.Response(200, text=html))
    document = await _reader(site, raw).fetch("one", deadline=_soon())
    assert document.mime_type == "text/markdown" and document.title == "Runbook"
    assert "Deploy" in document.text and "<h1>" not in document.text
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


async def test_a_call_the_pace_puts_past_the_deadline_ends_the_turn_at_once() -> None:
    """Fails when a turn whose next call the mapping's pacing allows only past its
    deadline waits for the deadline, holding the worker idle, ends with `timeout`
    though no request was in flight, or does not report its profile with the wait until
    that call may start, so the worker would claim the profile's sources before it."""
    clock = Clock()
    started = clock.t
    site = Origin(PagesApi(["a", "b"]))
    # One request every 1,000 s, longer than the turn.
    raw = _mapping(pacing={"requests_per_second": 0.001})
    held = HttpSite(profile("http_mapped", raw), **site.options(clock=clock, sleep=clock.sleep))

    reader = held.reader(bound_to("http_mapped", raw))
    report = await _turn(_Server(), _Backend(reader), clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert (report.retry_after_s, report.pace_wait) == (0, ("d" * 64, pytest.approx(1000.0)))
    assert site.targets() == ["/v1/pages"] and clock.t == started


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
    when it loads, and the operation refuses it again."""
    site = Origin(lambda request: json_answer({"pages": 4}))
    mapping = load(json.dumps(HTTP_MAPPING).encode())
    call = {
        "method": "POST",
        "path": ["v1", "count"],
        "body": {"space": {"$param": "space"}},
        "read_post": read_post,
    }
    op = LiveOp.model_validate_json(json.dumps({**_PAGE_COUNT, "call": call}))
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


async def test_a_request_the_mapping_does_not_hold_is_never_sent() -> None:
    """Fails when the binder sends a POST the mapping does not mark a read, or a tool
    call, instead of refusing it before any request."""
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
