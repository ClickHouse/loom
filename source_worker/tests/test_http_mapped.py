"""The mapped reader over HTTP: the requests a mapping pins and nothing else, the class
each answer keeps, its pages, and the deadline of every call. No test sends a request
over the network."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker.mapping import HttpCall, ToolCall, load
from loom_source_worker.readers.http_mapped import HttpBinder, HttpSite
from loom_source_worker.readers.mcp_mapped import McpSite
from loom_source_worker.service_backend import parse_profile
from loom_source_worker.sync_types import Page, ReaderError, SourceReader
from loom_source_worker.upstream_http import PinnedOrigin
from mapped_fakes import (
    HTTP_MAPPING,
    ORIGIN,
    PIN,
    TOKEN,
    Origin,
    PagesApi,
    bound_to,
    json_answer,
    page_of,
    profile,
    token_file,
    tool_call,
)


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


async def test_a_follow_up_request_is_read_into_the_document() -> None:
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
    document = await _reader(site, raw).fetch("one", deadline=_soon())
    assert document.tags == ("ops", "deploy")
    assert site.targets() == ["/v1/pages/one", "/v1/pages/one/labels"]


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


async def test_the_mapping_pacing_spaces_every_call() -> None:
    site = Origin(PagesApi(["a", "b", "c", "d", "e"]))
    reader = _reader(site, _mapping(pacing={"requests_per_second": 20}), sleep=asyncio.sleep)
    await _pages(reader)
    assert len(site.times) == 3
    gaps = [later - earlier for earlier, later in zip(site.times, site.times[1:], strict=False)]
    assert all(gap >= 0.045 for gap in gaps)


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
        ("mcp_mapped", {"path": "/mcp"}, "calls a tool"),
        ("mcp_mapped", {"mapping": "tool"}, "server's path"),
        ("mcp_mapped", {"mapping": "tool", "path": "/mcp?a=1"}, "server's path"),
    ],
)
def test_a_mapped_profile_holds_its_mapping_and_its_own_keys_alone(
    reader: str, document: dict[str, Any], rule: str
) -> None:
    """Fails when a mapped profile is admitted over plain HTTP, with a key its reader
    does not take, with no mapping, with a mapping of the other transport, or for a
    protocol server with no plain path."""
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
    if keys["mapping"] is None:
        del keys["mapping"]
    site = Origin(lambda request: json_answer({}))
    held = parse_profile(json.dumps(keys).encode())
    built = HttpSite if reader == "http_mapped" else McpSite
    with pytest.raises(ValueError, match=rule):
        built(held, **site.options())
