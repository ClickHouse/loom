"""A mapped listing whose call sends its page size asks a failing page again smaller:
at the same offset or cursor, or, by page number, the whole page in smaller parts, at
the smaller size for the rest of the level's turn, through the turn's budget, and never
for a failure a smaller page does not answer, the verification of the mapping's tools
included. A replayed listing the conformance harness qualifies asks no page again. No
test sends a request over the network or waits out a pause."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from conformance_fakes import outcome, qualified
from loom_source_worker.conformance.fixtures import fixtures_digest
from loom_source_worker.mapping import Mapping, load
from loom_source_worker.page_step import NO_STEP, PageStep
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.readers.mapped import MappedReader
from loom_source_worker.readers.mcp_mapped import McpBinder
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync_types import (
    CallsPerStep,
    Page,
    ReaderError,
    SourceReader,
    StepSpent,
    ToolCaller,
    ToolResult,
)
from loom_source_worker.upstream_http import Spacing
from mapped_fakes import (
    HTTP_MAPPING,
    ORIGIN,
    Origin,
    binding,
    json_answer,
    page_of,
    profile,
    tool,
    tool_call,
)

_STEP = PageStep(floor=1, retries=3)
_IDS = list("abcdefghij")


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


def _item(one: str) -> dict[str, str]:
    return {"id": one, "rev": "r1", "updated_at": "2026-03-01T10:00:00Z"}


def _listing(style: str, *, size: int = 4, sized: bool = True) -> dict[str, Any]:
    """The pages API's mapping, its listing paged by `style` at `size` a page, its call
    sending the size as `per_page` unless not `sized`."""
    raw = copy.deepcopy(HTTP_MAPPING)
    listing = raw["list"]
    listing["changed_since"] = False
    query: dict[str, Any] = {}
    if style == "cursor":
        query["token"] = {"$value": "cursor"}
    else:
        del listing["next_cursor_path"]
    if style in ("offset", "page_number"):
        key = "offset" if style == "offset" else "page"
        query[key] = {"$value": key}
    if sized:
        query["per_page"] = {"$value": "page_size"}
    listing["http"] = {"path": ["v1", "pages"], "query": query}
    listing["pagination"] = {"style": style, "page_size": size}
    if style == "next_url":
        listing["pagination"]["next_url_path"] = "$.next"
    return raw


class _Api:
    """The pages API: it lists `_IDS` by token, offset or page number at the size each
    request asks (4 when it names none), and answers 500 to a request `failing` names."""

    def __init__(self) -> None:
        self.failing: Callable[[dict[str, str]], bool] = lambda params: False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if self.failing(params):
            return json_answer({"message": "busy"}, 500)
        size = int(params.get("per_page", 4))
        items = [_item(one) for one in _IDS]
        if "page" in params:
            start = (int(params["page"]) - 1) * size
            return json_answer({"data": items[start : start + size]})
        if "offset" in params:
            start = int(params["offset"])
            return json_answer({"data": items[start : start + size]})
        return json_answer(page_of(items, size, params.get("token")))


def _reader(site: Origin, raw: dict[str, Any], step: PageStep = _STEP) -> SourceReader:
    held = profile("http_mapped", raw)
    return HttpSite(held, **site.options()).reader(binding("http_mapped", page_step=step))


async def _pages(reader: SourceReader, checkpoint: str | None = None) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=True, deadline=_soon())]


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for page in pages for item in page.items]


def _cursors(pages: list[Page]) -> list[str | None]:
    return [json.loads(page.checkpoint)["cursor"] for page in pages]


def _paused(site: Origin) -> list[float]:
    """The pauses between tries: the origin's spacing waits no time between calls."""
    return [seconds for seconds in site.waits if seconds]


async def test_a_page_number_listing_reads_a_page_asked_smaller_in_parts() -> None:
    """Fails when a page asked again smaller skips or repeats an item, is not read whole
    before the listing goes on, asks the declared size again after the upstream answered
    a smaller one, or gives a position other than the next page at the declared size."""
    api = _Api()
    api.failing = lambda params: params["per_page"] == "4" and params["page"] != "1"
    site = Origin(api)
    pages = await _pages(_reader(site, _listing("page_number")))

    assert _ids(pages) == _IDS and pages[-1].complete
    assert site.targets() == [
        "/v1/pages?page=1&per_page=4",
        "/v1/pages?page=2&per_page=4",
        "/v1/pages?page=3&per_page=2",
        "/v1/pages?page=4&per_page=2",
        "/v1/pages?page=5&per_page=2",
        "/v1/pages?page=6&per_page=2",
    ]
    assert _cursors(pages) == ["2", "3", None]
    assert _paused(site) == [1]


@pytest.mark.parametrize("failure", ["too_large", "upstream_unavailable"])
async def test_each_turn_goes_past_a_page_read_in_parts(failure: str) -> None:
    """Fails when a page number page read smaller counts as more than one of the turn's
    pages, or a later turn, with a fresh reader at the checkpoint the last one gave,
    commits the same position again or misses an item: one page a turn, at the declared
    size too large to read or failing on the second page."""
    raw = _listing("page_number")
    raw["limits"]["max_pages_per_turn"] = 1
    api = _Api()
    if failure == "too_large":
        fits = len(json_answer({"data": [_item(one) for one in "abc"]}).content)
        raw["limits"]["max_result_bytes"] = fits
    else:
        api.failing = lambda params: params["per_page"] == "4" and params["page"] == "2"
    listed: list[str] = []
    cursors: list[str | None] = []
    checkpoint = None
    for _turn in _IDS:
        pages = await _pages(_reader(Origin(api), raw), checkpoint)
        assert len(pages) == 1
        listed += _ids(pages)
        cursors += _cursors(pages)
        checkpoint = pages[-1].checkpoint
        if not pages[-1].more:
            break
    assert listed == _IDS and cursors == ["2", "3", None]


async def test_an_offset_listing_keeps_its_offset_at_a_smaller_size() -> None:
    api = _Api()
    api.failing = lambda params: params["per_page"] == "4" and params["offset"] == "4"
    site = Origin(api)
    pages = await _pages(_reader(site, _listing("offset")))

    assert _ids(pages) == _IDS and pages[-1].complete
    assert site.targets() == [
        "/v1/pages?offset=0&per_page=4",
        "/v1/pages?offset=4&per_page=4",
        "/v1/pages?offset=4&per_page=2",
        "/v1/pages?offset=6&per_page=2",
        "/v1/pages?offset=8&per_page=2",
        "/v1/pages?offset=10&per_page=2",
    ]


async def test_a_cursor_listing_keeps_its_cursor_at_a_smaller_size() -> None:
    api = _Api()
    api.failing = lambda params: params["per_page"] == "4" and "token" in params
    site = Origin(api)
    pages = await _pages(_reader(site, _listing("cursor")))

    assert _ids(pages) == _IDS and pages[-1].complete
    assert site.targets()[:4] == [
        "/v1/pages?per_page=4",
        "/v1/pages?per_page=4&token=4",
        "/v1/pages?per_page=2&token=4",
        "/v1/pages?per_page=2&token=6",
    ]


async def test_a_page_too_large_to_read_is_asked_again_smaller() -> None:
    """Fails when an answer past the mapping's result bound ends the listing although a
    smaller page fits within it."""
    raw = _listing("offset")
    fits = len(json_answer({"data": [_item(one) for one in "abc"]}).content)
    raw["limits"]["max_result_bytes"] = fits
    site = Origin(_Api())
    pages = await _pages(_reader(site, raw))

    assert _ids(pages) == _IDS and pages[-1].complete
    assert site.targets()[:2] == ["/v1/pages?offset=0&per_page=4", "/v1/pages?offset=0&per_page=2"]


async def test_a_page_still_failing_ends_the_listing_with_its_error() -> None:
    api = _Api()
    api.failing = lambda params: params["page"] != "1"
    site = Origin(api)
    reader = _reader(site, _listing("page_number"))
    with pytest.raises(ReaderError, match="^upstream_unavailable$"):
        await _pages(reader)
    assert site.targets()[1:] == [
        "/v1/pages?page=2&per_page=4",
        "/v1/pages?page=3&per_page=2",
        "/v1/pages?page=5&per_page=1",
        "/v1/pages?page=5&per_page=1",
    ]
    assert _paused(site) == [1, 2, 4]


async def test_the_parts_of_a_page_share_its_retries() -> None:
    """Fails when each part of a page read smaller is asked again as often as the whole
    page may be, or waits its pauses from the first again: the three retries of page 1
    are spent before its first part answers, so its second part fails the listing."""
    api = _Api()
    asked: set[tuple[str, str]] = set()

    def first_time(params: dict[str, str]) -> bool:
        key = (params["page"], params["per_page"])
        new = key not in asked
        asked.add(key)
        return new

    api.failing = first_time
    site = Origin(api)
    with pytest.raises(ReaderError, match="^upstream_unavailable$"):
        await _pages(_reader(site, _listing("page_number")))
    assert site.targets() == [
        "/v1/pages?page=1&per_page=4",
        "/v1/pages?page=1&per_page=2",
        "/v1/pages?page=1&per_page=1",
        "/v1/pages?page=1&per_page=1",
        "/v1/pages?page=2&per_page=1",
    ]
    assert _paused(site) == [1, 2, 4]


async def test_a_try_the_pace_would_start_past_the_deadline_ends_the_page() -> None:
    """Fails when a retry the mapping's pace lets start only past the step's deadline is
    asked again, smaller or after another pause: it sent nothing, and the turn reads it
    as its time spent."""
    raw = _listing("offset")
    raw["pacing"] = {"requests_per_second": 0.01}
    api = _Api()
    api.failing = lambda params: True
    site = Origin(api)
    with pytest.raises(StepSpent):
        await _pages(_reader(site, raw))
    assert len(site.requests) == 1 and _paused(site) == [1]


@pytest.mark.parametrize(("status", "code"), [(429, "rate_limited"), (403, "denied")])
async def test_a_failure_a_smaller_page_does_not_answer_is_not_asked_again(
    status: int, code: str
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return json_answer({"message": "no"}, status)

    site = Origin(answer)
    with pytest.raises(ReaderError, match=f"^{code}$"):
        await _pages(_reader(site, _listing("page_number")))
    assert len(site.requests) == 1 and _paused(site) == []


@pytest.mark.parametrize(
    ("raw", "step"),
    [(_listing("page_number", sized=False), _STEP), (_listing("page_number"), NO_STEP)],
    ids=["no_page_size", "no_step"],
)
async def test_a_listing_without_a_size_or_a_step_asks_a_failing_page_once(
    raw: dict[str, Any], step: PageStep
) -> None:
    api = _Api()
    api.failing = lambda params: True
    site = Origin(api)
    with pytest.raises(ReaderError, match="^upstream_unavailable$"):
        await _pages(_reader(site, raw, step))
    assert len(site.requests) == 1


async def test_each_try_after_the_first_waits_for_the_share() -> None:
    """Fails when a page asked again, or a part of a page read smaller, is sent without
    waiting for the turn's share: the turn allowed one call for the page."""
    api = _Api()
    api.failing = lambda params: params["per_page"] == "4" and params["page"] == "2"
    site = Origin(api)
    reader = _reader(site, _listing("page_number"))
    waited: list[list[str]] = []

    async def before_call() -> None:
        waited.append(site.targets())

    assert isinstance(reader, CallsPerStep)
    reader.before_call = before_call
    assert _ids(await _pages(reader)) == _IDS
    # Page 2 is asked at 4, then read as pages 3 and 4 at 2; page 3 as pages 5 and 6.
    sent = site.targets()
    assert len(sent) == 6
    assert waited == [sent[:2], sent[:3], sent[:5]]


async def test_a_linked_page_is_asked_again_at_the_size_its_link_names() -> None:
    """Fails when the first page of a listing paged by a link is not asked again
    smaller, or a page its link names is asked anywhere but at that link."""
    items = [_item(one) for one in "abcd"]
    failed: set[str] = set()

    def answer(request: httpx.Request) -> httpx.Response:
        target = request.url.raw_path.decode()
        if target not in failed and target != "/v1/pages?per_page=2":
            failed.add(target)
            return json_answer({"message": "busy"}, 500)
        size = int(request.url.params["per_page"])
        start = int(request.url.params.get("after", 0))
        following = start + size
        link = f"{ORIGIN}/v1/pages?after={following}&per_page={size}"
        return json_answer(
            {**page_of(items, size, str(start)), "next": link if following < 4 else None}
        )

    site = Origin(answer)
    pages = await _pages(_reader(site, _listing("next_url")))
    assert _ids(pages) == list("abcd") and pages[-1].complete
    assert site.targets() == [
        "/v1/pages?per_page=4",
        "/v1/pages?per_page=2",
        "/v1/pages?after=2&per_page=2",
        "/v1/pages?after=2&per_page=2",
    ]


class _Levels:
    """A server of spaces, each listing its pages by cursor at the size a call asks.
    The first call of a space's pages at `fails_at` fails, and its tool listing fails
    with each code of `refusals` in turn before it answers."""

    def __init__(self, contents: dict[str, list[str]], fails_at: int) -> None:
        self.contents, self.fails_at = contents, fails_at
        self.calls: list[tuple[str, int]] = []
        self.failed = False
        self.refusals: list[str] = []

    async def list_tools(self, *, deadline: float) -> list[Any]:
        if self.refusals:
            raise ReaderError(self.refusals.pop(0))
        return [tool("spaces"), tool("list"), tool("get")]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        size = arguments["size"]
        self.calls.append((name, size))
        if name == "list" and size == self.fails_at and not self.failed:
            self.failed = True
            raise ReaderError("upstream_unavailable")
        listed = list(self.contents) if name == "spaces" else self.contents[arguments["space"]]
        value = page_of([{"id": one, "rev": "r1"} for one in listed], size, arguments.get("cursor"))
        return ToolResult(value, [json.dumps(value)], False)


def _spaces() -> dict[str, Any]:
    """A mapping of `_Levels`: spaces 3 a page, and each space's pages 4 a page."""
    sized = {"size": {"$value": "page_size"}, "cursor": {"$value": "cursor"}}
    return {
        "version": 2,
        "link_origins": [ORIGIN],
        "limits": {
            "max_result_bytes": 200_000,
            "max_text_bytes": 100_000,
            "max_pages_per_turn": 32,
        },
        "fetch": {
            **tool_call("get", id={"$value": "document_id"}),
            "result": "structured",
            "id_path": "$.id",
            "text_path": "$.body",
        },
        "list": {
            **tool_call("spaces", space={"$value": "scope"}, **sized),
            "result": "structured",
            "items_path": "$.data",
            "id_path": "$.id",
            "revision_path": "$.rev",
            "next_cursor_path": "$.next_token",
            "pagination": {"style": "cursor", "page_size": 3},
            "complete": True,
            "changed_since": False,
            "levels": [
                {
                    "call": tool_call("list", space={"$value": "parent"}, **sized),
                    "items_path": "$.data",
                    "id_path": "$.id",
                    "next_cursor_path": "$.next_token",
                    "pagination": {"style": "cursor", "page_size": 4},
                }
            ],
        },
        "removed": {"mode": "listing"},
    }


def _tool_reader(mapping: Mapping, server: ToolCaller, waits: list[float]) -> SourceReader:
    """A reader of `mapping` over the tool server `server` under `_STEP`, which adds each
    pause to `waits`."""

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    binder = McpBinder(mapping, server)
    return MappedReader(
        mapping, binder, items=[], scope="space", spacing=Spacing(sleep=sleep), step=_STEP
    )


def _spaces_reader(server: _Levels, waits: list[float]) -> SourceReader:
    """A reader of `_spaces()` over `server`, which adds each pause to `waits`."""
    return _tool_reader(load(json.dumps(_spaces()).encode()), server, waits)


async def test_a_level_keeps_its_smaller_size_and_the_others_keep_theirs() -> None:
    """Fails when the size a level's page answered at is not kept for that level's
    later pages, under every parent, or changes another level's size."""
    contents = {f"s{n}": [f"s{n}-{m}" for m in range(3)] for n in range(4)}
    server = _Levels(contents, fails_at=4)
    waits: list[float] = []
    pages = await _pages(_spaces_reader(server, waits))

    assert _ids(pages) == [one for listed in contents.values() for one in listed]
    assert {size for name, size in server.calls if name == "spaces"} == {3}
    listed = [size for name, size in server.calls if name == "list"]
    assert listed[:2] == [4, 2] and set(listed[2:]) == {2}
    assert waits == [1]


@pytest.mark.parametrize("code", ["timeout", "upstream_unavailable"])
async def test_a_failed_tool_listing_is_no_page_to_ask_again(code: str) -> None:
    """Fails when the tool listing that verifies the mapping before the first page fails
    and the page is asked again smaller: a smaller page does not answer that failure,
    and the level would keep the smaller size for the rest of the turn."""
    server = _Levels({"s0": ["s0-0"]}, fails_at=0)
    server.refusals = [code]
    waits: list[float] = []
    with pytest.raises(ReaderError, match=f"^{code}$"):
        await _pages(_spaces_reader(server, waits))
    assert server.calls == [] and waits == []


class _NumberedSpaces:
    """A server of `count` spaces, listed by page number at the size a call asks, each
    space listing one page; a spaces call above `fits` a page is too large."""

    def __init__(self, count: int, fits: int) -> None:
        self.spaces = [f"s{n}" for n in range(count)]
        self.fits = fits

    async def list_tools(self, *, deadline: float) -> list[Any]:
        return [tool("spaces"), tool("list"), tool("get")]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if name == "spaces":
            size = arguments["size"]
            if size > self.fits:
                raise ReaderError("too_large")
            start = (arguments["page"] - 1) * size
            value = {"data": [{"id": one} for one in self.spaces[start : start + size]]}
        else:
            value = {"data": [{"id": f"{arguments['space']}-page", "rev": "r1"}]}
        return ToolResult(value, [json.dumps(value)], False)


def _numbered_spaces() -> dict[str, Any]:
    """A mapping of `_NumberedSpaces`: spaces 4 a page by page number, each space's pages
    in one page, and 3 pages a call."""
    raw = _spaces()
    raw["limits"]["max_pages_per_turn"] = 3
    listing = raw["list"]
    del listing["next_cursor_path"]
    listing.update(
        tool_call(
            "spaces",
            space={"$value": "scope"},
            page={"$value": "page"},
            size={"$value": "page_size"},
        )
    )
    listing["pagination"] = {"style": "page_number", "page_size": 4}
    listing["levels"] = [
        {
            "call": tool_call("list", space={"$value": "parent"}),
            "items_path": "$.data",
            "id_path": "$.id",
        }
    ]
    return raw


@pytest.mark.parametrize("fresh", [False, True], ids=["same_reader", "fresh_reader"])
async def test_a_walk_resumes_within_a_level_read_in_parts(fresh: bool) -> None:
    """Fails when a walk that resumes inside a page number level read smaller, through
    the same reader or a fresh one, reads its frame anywhere but its whole page and so
    lists a space's pages twice or skips a space."""
    server = _NumberedSpaces(6, fits=2)
    mapping = load(json.dumps(_numbered_spaces()).encode())
    waits: list[float] = []

    def reader() -> SourceReader:
        return _tool_reader(mapping, server, waits)

    held = reader()
    listed: list[str] = []
    checkpoint = None
    for _call in range(len(server.spaces)):
        pages = await _pages(reader() if fresh else held, checkpoint)
        listed += _ids(pages)
        checkpoint = pages[-1].checkpoint
        if not pages[-1].more:
            break
    assert listed == [f"s{n}-page" for n in range(6)]
    assert not pages[-1].more


def _recording(directory: Path, size: int) -> None:
    """The pages API listing `_IDS` by offset at `size` a page, recorded as one epoch."""
    epoch = directory / "e0"
    epoch.mkdir(parents=True)
    items = [_item(one) for one in _IDS]
    for offset in range(0, len(items), size):
        exchange = {
            "request": {
                "method": "GET",
                "path": "/v1/pages",
                "query": {"offset": str(offset), "per_page": str(size)},
            },
            "response": {
                "status": 200,
                "headers": {"content-type": "application/json"},
                "body": json.dumps({"data": items[offset : offset + size]}),
            },
        }
        (epoch / f"list-{offset}.json").write_text(json.dumps(exchange))
    manifest = {"version": 1, "transport": "http", "epochs": ["e0"], "expect": {"ids": _IDS}}
    (directory / "manifest.json").write_text(json.dumps(manifest))


async def test_a_replayed_listing_asks_no_failing_page_again(tmp_path: Path) -> None:
    """Fails when a sized listing qualified over its recording asks a page the harness
    failed again smaller under the claim's step: the recording holds no smaller page,
    so the request is a fixture miss and fails the word."""
    fixtures = tmp_path / "fixtures"
    _recording(fixtures, size=4)
    document = {
        "reader": "http_mapped",
        "origin": ORIGIN,
        "mapping": _listing("offset"),
        "conformance": {
            "words": ["complete_enumeration"],
            "fixtures": str(fixtures),
            "fixtures_sha256": fixtures_digest(fixtures),
        },
    }
    held = parse_profile(json.dumps(document).encode())
    backend = ServiceBackend([held])
    try:
        source = binding("http_mapped", profile_digest=held.digest, page_step=PageStep(1, 6))
        plan = backend.qualification_plan(source)
        assert plan is not None
        result = await qualified(plan)
    finally:
        await backend.aclose()
    assert outcome(result, "complete_enumeration") == ("proven", "")
