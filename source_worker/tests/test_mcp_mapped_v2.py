"""The mapped reader over a protocol server's tools: the session the service opens at an
origin, the pinned tools, the walk of a version 2 listing (levels, pages, an expired
cursor, tombstones), follow-ups, and the share every call of a step waits for, in a turn
and in its live checks."""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker import sync
from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.conformance.harness import Subject
from loom_source_worker.conformance.spec import Conformance
from loom_source_worker.host import load_mappings
from loom_source_worker.loom_client import ToolCallerLoom
from loom_source_worker.mapping import load
from loom_source_worker.readers.mapped import MappedReader, spacing_of
from loom_source_worker.readers.mcp_mapped import McpSite, mcp_reader
from loom_source_worker.sync import SyncLimits, run_turn
from loom_source_worker.sync_types import (
    CallsPerStep,
    Page,
    ReaderError,
    SourceReader,
    ToolDefinition,
    ToolResult,
)
from mapped_fakes import (
    ORIGIN,
    PATH,
    TOKEN,
    Clock,
    ToolServer,
    bound_to,
    errored,
    page_of,
    profile,
    structured,
    token_file,
    tool,
    tool_call,
)
from test_sync_budget import _Shares
from test_sync_engine import _Backend, _Clock, _Server, _turn

_LIMITS = {"max_result_bytes": 200_000, "max_text_bytes": 100_000, "max_pages_per_turn": 8}
_TOOLS = [tool(name) for name in ("list", "spaces", "folders", "get", "comments", "labels")]


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


def _mapping(**changed: Any) -> dict[str, Any]:
    """A version 2 mapping of a pages server: a listing by cursor and a fetch."""
    raw: dict[str, Any] = {
        "version": 2,
        "link_origins": [ORIGIN],
        "limits": dict(_LIMITS),
        "fetch": {
            **tool_call("get", id={"$value": "document_id"}),
            "result": "structured",
            "id_path": "$.id",
            "title_path": "$.title",
            "text_path": "$.body",
        },
        "list": {
            **tool_call("list", space={"$value": "scope"}, cursor={"$value": "cursor"}),
            "result": "structured",
            "items_path": "$.data",
            "id_path": "$.id",
            "revision_path": "$.rev",
            "next_cursor_path": "$.next_token",
            "complete": True,
            "changed_since": False,
        },
        "removed": {"mode": "listing"},
    }
    raw.update(changed)
    return raw


def _record(page_id: str) -> dict[str, Any]:
    return {"id": page_id, "rev": "r1", "title": f"Page {page_id}", "body": f"Text {page_id}."}


class _Pages:
    """The pages server's tools: `list` lists `ids` two a page by cursor, `get` answers
    one, `comments` and `labels` a value for one."""

    def __init__(self, ids: list[str]) -> None:
        self.ids = ids
        # A tool's answer in place of its own, by tool name.
        self.answers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name in self.answers:
            return self.answers[name](arguments)
        if name == "list":
            listed = [{"id": one, "rev": "r1"} for one in self.ids]
            return structured(page_of(listed, 2, arguments.get("cursor")))
        if name == "get":
            return structured(_record(arguments["id"]))
        return structured({"data": [f"{name} of {arguments['id']}"]})


class _Tools:
    """`ToolCaller` over `answer`: it advertises `tools`, and logs each call's tool and
    arguments in `calls`."""

    def __init__(
        self,
        answer: Callable[[str, dict[str, Any]], dict[str, Any]],
        tools: list[ToolDefinition] | None = None,
    ) -> None:
        self.answer, self.tools = answer, list(_TOOLS if tools is None else tools)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return list(self.tools)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self.calls.append((name, arguments))
        result = self.answer(name, arguments)
        texts = [block["text"] for block in result["content"]]
        return ToolResult(result.get("structuredContent"), texts, result.get("isError") is True)

    def tools_called(self) -> list[str]:
        return [name for name, _ in self.calls]


def _reader(caller: _Tools, raw: dict[str, Any]) -> MappedReader:
    return mcp_reader(load(json.dumps(raw).encode()), caller, items=[], scope="space")


async def _pages(reader: SourceReader, checkpoint: str | None = None) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=True, deadline=_soon())]


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for page in pages for item in page.items]


@pytest.mark.parametrize("stream", [False, True])
async def test_a_session_opens_lists_the_tools_once_and_calls_them(
    tmp_path: Path, stream: bool
) -> None:
    """Fails when the service's session does not open before its first request, lists
    the tools more than once a turn, drops the session id or the protocol version from
    a later request, sends no bearer token, or cannot read an event stream."""
    server = ToolServer(list(_TOOLS), _Pages(["one", "two", "three"]))
    server.stream = stream
    raw = _mapping()
    held = profile("mcp_mapped", raw, path=PATH, credential_file=str(token_file(tmp_path)))
    reader = McpSite(held, **server.options()).reader(bound_to("mcp_mapped", raw))

    pages = await _pages(reader)
    document = await reader.fetch("two", deadline=_soon())

    assert _ids(pages) == ["one", "two", "three"] and pages[-1].complete
    assert (document.title, document.text) == ("Page two", "Text two.")
    assert server.methods == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
        "tools/call",
        "tools/call",
    ]
    for request in server.requests:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
    for request in server.requests[1:]:
        assert request.headers["mcp-session-id"] == "session-1"
        assert request.headers["mcp-protocol-version"] == "2025-06-18"


@pytest.mark.parametrize("stream", [False, True])
async def test_an_answer_that_arrives_a_byte_at_a_time_is_read_whole(stream: bool) -> None:
    """Fails when an answer whose pieces split a line end, or the blank line that ends an
    event, is not read as the one answer it is, or when an event that answers no request
    is taken for the answer."""
    server = ToolServer(list(_TOOLS), _Pages(["one"]))
    server.stream, server.piece = stream, 1
    raw = _mapping()
    reader = McpSite(profile("mcp_mapped", raw, path=PATH), **server.options()).reader(
        bound_to("mcp_mapped", raw)
    )
    document = await reader.fetch("one", deadline=_soon())
    assert (document.title, document.text) == ("Page one", "Text one.")


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "reconnect_required"),
        (403, "upstream_unavailable"),
        (404, "upstream_unavailable"),
        (429, "rate_limited"),
        (502, "upstream_unavailable"),
    ],
)
async def test_an_endpoint_that_refuses_ends_the_turn(status: int, code: str) -> None:
    """Fails when the server's own refusal of the session costs one document instead of
    ending the turn, or loses its class."""
    server = ToolServer(list(_TOOLS), _Pages(["one"]))
    server.answer = lambda request: httpx.Response(status, json={"error": "no"})
    raw = _mapping()
    reader = McpSite(profile("mcp_mapped", raw, path=PATH), **server.options()).reader(
        bound_to("mcp_mapped", raw)
    )
    with pytest.raises(ReaderError) as refused:
        await reader.fetch("one", deadline=_soon())
    assert refused.value.code == code and len(server.requests) == 1


async def test_a_stalled_session_ends_inside_the_call_timeout() -> None:
    server = ToolServer(list(_TOOLS), _Pages(["one"]))
    server.hangs = True
    raw = _mapping()
    site = McpSite(profile("mcp_mapped", raw, path=PATH), **server.options(call_timeout_s=0.2))
    reader = site.reader(bound_to("mcp_mapped", raw))
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(ReaderError, match="^timeout$"):
        await reader.fetch("one", deadline=_soon())
    assert loop.time() - started < 1.2


async def test_the_mapping_pacing_spaces_every_request_of_every_session() -> None:
    """Fails when the requests that open the session and list its tools reach the server
    back to back inside the turn's first call, which a server that holds a strict rate
    would refuse; when the reader ends a call through the session by a call timeout that
    started before the session's waits: at a pace slower than three requests a call
    timeout, the first call of every turn would end `timeout`; or when the profile's
    next reader, such as a live check's, opens its session with no wait after the last
    reader's tool call."""
    clock = Clock()
    server = ToolServer(list(_TOOLS), _Pages(["one"]))
    server.clock = clock
    raw = _mapping(pacing={"requests_per_second": 10})
    options = server.options(clock=clock, sleep=clock.sleep, call_timeout_s=0.2)
    site = McpSite(profile("mcp_mapped", raw, path=PATH), **options)

    reader = site.reader(bound_to("mcp_mapped", raw))
    await _pages(reader)
    await reader.fetch("one", deadline=clock.t + 30)
    await site.reader(bound_to("mcp_mapped", raw)).fetch("one", deadline=clock.t + 30)

    opening = ["initialize", "notifications/initialized", "tools/list"]
    assert server.methods == [*opening, "tools/call", "tools/call", *opening, "tools/call"]
    gaps = [later - earlier for earlier, later in zip(server.times, server.times[1:], strict=False)]
    assert gaps == pytest.approx([0.1] * 8)


async def test_a_replay_of_a_paced_profile_waits_for_no_pace() -> None:
    """Fails when a reader class built to replay a recording spaces its session's
    requests by the mapping's pacing: the recording answers each request at once, and
    at one request every 1,000 s every request after the first would be refused as the
    step's time spent."""
    server = ToolServer(list(_TOOLS), _Pages(["a", "b", "c"]))
    raw = _mapping(pacing={"requests_per_second": 0.001})
    site = McpSite(profile("mcp_mapped", raw, path=PATH), paced=False, **server.options())
    reader = site.reader(bound_to("mcp_mapped", raw))

    for document_id in _ids(await _pages(reader)):
        await reader.fetch(document_id, deadline=_soon())

    assert server.methods.count("tools/call") == 5 and not any(server.waits)


async def test_a_turn_cut_between_two_requests_of_the_session_ends_at_once() -> None:
    """Fails when a request of the session that may start only past the turn's deadline
    ends the turn with `timeout` as its error instead of as its time spent, or holds the
    worker idle until the deadline."""
    clock = _Clock()
    # The session's requests end on the turn's clock, which starts at the running loop's
    # time: a request's own timeout runs on the loop.
    started = clock.t = asyncio.get_running_loop().time()

    async def sleep(seconds: float) -> None:
        clock.t += seconds

    tools = ToolServer(list(_TOOLS), _Pages(["one", "two", "three"]))
    # One request every 1.25 s: the session opens and lists its tools at 0, 1.25 and
    # 2.5, lists the first page at 3.75 and fetches at 5 and 6.25. The second page may
    # start at 7.5, past the deadline at 7.
    raw = _mapping(pacing={"requests_per_second": 0.8})
    site = McpSite(profile("mcp_mapped", raw, path=PATH), **tools.options(clock=clock, sleep=sleep))
    server = _Server()
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 7

    report = await _turn(server, _Backend(site.reader(bound_to("mcp_mapped", raw))), clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert report.counts["uploaded"] == 2 and tools.methods.count("tools/call") == 3
    # The turn ends at the last request it sent: it waits for no start it cannot use.
    assert clock.t == pytest.approx(started + 6.25)


async def test_a_tool_listing_the_pace_puts_past_the_deadline_ends_the_turn_at_once() -> None:
    """Fails when a request that opens the session or lists its tools is spaced against
    no deadline: it would be sent past the step's deadline, or wait for it and end the
    turn with `timeout` as its error and a back-off, instead of ending it `partial` at
    once and asking the worker to wait for that request's start before its next claim."""
    clock = _Clock()
    started = clock.t = asyncio.get_running_loop().time()

    async def sleep(seconds: float) -> None:
        clock.t += seconds

    tools = ToolServer(list(_TOOLS), _Pages(["one"]))
    # One request every 1.25 s: the session opens at 0 and 1.25, and may list its tools
    # only at 2.5, past the deadline at 2.
    raw = _mapping(pacing={"requests_per_second": 0.8})
    site = McpSite(profile("mcp_mapped", raw, path=PATH), **tools.options(clock=clock, sleep=sleep))
    server = _Server()
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 2

    report = await _turn(server, _Backend(site.reader(bound_to("mcp_mapped", raw))), clock=clock)

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert tools.methods == ["initialize", "notifications/initialized"]
    assert clock.t == pytest.approx(started + 1.25)
    # The listing may start 1.25 s later: without the wait, the next claim would end at
    # the same request, with nothing sent.
    assert report.retry_after_s == 2


def _followed() -> dict[str, Any]:
    """The mapping with two follow-ups, one reading a value of the fetch."""
    raw = _mapping()
    raw["fetch"]["follow_ups"] = [
        {"name": "comments", "call": tool_call("comments", id={"$value": "document_id"})},
        {
            "name": "labels",
            "call": tool_call("labels", id={"$from": {"call": "fetch", "path": "$.title"}}),
        },
    ]
    raw["fetch"]["tags_path"] = "$.follow_ups.labels.data[*]"
    return raw


@pytest.mark.parametrize(
    "advertised",
    [
        [one for one in _TOOLS if one.name != "labels"],
        [*(one for one in _TOOLS if one.name != "labels"), tool("labels", read_only=False)],
        [
            *(one for one in _TOOLS if one.name != "labels"),
            ToolDefinition("labels", {"type": "object", "required": ["id"]}, None, True),
        ],
    ],
    ids=["missing", "not-read-only", "changed"],
)
async def test_a_follow_up_tool_advertised_otherwise_refuses_before_any_call(
    advertised: list[ToolDefinition],
) -> None:
    caller = _Tools(_Pages(["one"]), advertised)
    with pytest.raises(ReaderError, match="^mapping_changed$"):
        await _reader(caller, _followed()).fetch("one", deadline=_soon())
    assert caller.calls == []


async def test_each_call_of_a_step_after_its_first_waits_for_the_share() -> None:
    """Fails when a follow-up is sent without the share allowing it, or when the fetch
    the turn's own step allowed waits for a second one."""
    caller = _Tools(_Pages(["one"]))
    reader = _reader(caller, _followed())
    waited: list[list[str]] = []

    async def before_call() -> None:
        waited.append(caller.tools_called())

    assert isinstance(reader, CallsPerStep)
    reader.before_call = before_call
    document = await reader.fetch("one", deadline=_soon())

    assert caller.tools_called() == ["get", "comments", "labels"]
    assert waited == [["get"], ["get", "comments"]]
    assert dict(caller.calls)["labels"] == {"id": "Page one"}
    assert document.tags == ("labels of Page one",)


def _levels(max_pages: int = 8) -> dict[str, Any]:
    """The mapping, listing the scope's spaces and then each space's pages."""
    raw = _mapping(limits={**_LIMITS, "max_pages_per_turn": max_pages})
    listing = raw["list"]
    listing.update(tool_call("spaces", space={"$value": "scope"}))
    del listing["next_cursor_path"]
    listing["levels"] = [
        {
            "call": tool_call("list", space={"$value": "parent"}, cursor={"$value": "cursor"}),
            "items_path": "$.data",
            "id_path": "$.id",
            "next_cursor_path": "$.next_token",
        }
    ]
    return raw


def _spaces(contents: dict[str, list[str]]) -> _Pages:
    pages = _Pages([])

    def listed(arguments: dict[str, Any]) -> dict[str, Any]:
        items = [{"id": one, "rev": "r1"} for one in contents[arguments["space"]]]
        return structured(page_of(items, 2, arguments.get("cursor")))

    pages.answers["spaces"] = lambda arguments: structured({"data": [{"id": s} for s in contents]})
    pages.answers["list"] = listed
    return pages


async def test_a_listing_with_levels_lists_each_parent_in_turn() -> None:
    caller = _Tools(_spaces({"s1": ["a", "b", "c"], "s2": [], "s3": ["d"]}))
    reader = _reader(caller, _levels())
    waited: list[int] = []

    async def before_call() -> None:
        waited.append(len(caller.calls))

    reader.before_call = before_call
    pages = await _pages(reader)

    assert _ids(pages) == ["a", "b", "c", "d"] and pages[-1].complete
    sent = [
        (name, arguments.get("space"), arguments.get("cursor")) for name, arguments in caller.calls
    ]
    assert sent == [
        ("spaces", "space", None),
        ("list", "s1", None),
        ("list", "s1", "2"),
        ("list", "s2", None),
        ("list", "s3", None),
    ]
    # Each page the turn asks for is a step: the calls past each page's first wait.
    assert waited == [1]


async def test_a_listing_with_levels_resumes_where_its_calls_ran_out() -> None:
    """Fails when a walk cut by the calls one turn may make loses its place: the next
    turn reads the level above again, uncounted, and goes on with the next parent."""
    contents = {"s1": ["a", "b"], "s2": ["c"]}
    caller = _Tools(_spaces(contents))
    first = await _pages(_reader(caller, _levels(max_pages=2)))
    assert _ids(first) == ["a", "b"] and first[-1].more and not first[-1].complete

    caller.calls.clear()
    rest = await _pages(_reader(caller, _levels(max_pages=2)), first[-1].checkpoint)
    assert _ids(rest) == ["c"] and not rest[-1].more and not rest[-1].complete
    assert [(name, arguments.get("space")) for name, arguments in caller.calls] == [
        ("spaces", "space"),
        ("list", "s2"),
    ]


async def test_a_turn_waits_for_its_share_before_every_upstream_call() -> None:
    """Fails when the turn does not have a mapped reader wait for a step of its share
    before each call of a step after the first: the page of a listing level after the
    listing's own, or a follow-up of a fetch, would reach the upstream sooner than the
    share allows."""
    clock = _Clock()
    # The reader ends each call on the turn's clock, which starts at the running loop's
    # time: a call's own timeout runs on the loop.
    clock.t = asyncio.get_running_loop().time()
    tools = _spaces({"s1": ["a", "b", "c"], "s2": [], "s3": ["d"]})
    sent: list[tuple[str, float]] = []

    def answer(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        sent.append((name, clock.t))
        return tools(name, arguments)

    raw = _levels()
    raw["fetch"] = _followed()["fetch"]
    mapping = load(json.dumps(raw).encode())
    reader = mcp_reader(
        mapping, _Tools(answer), items=[], scope="space", spacing=spacing_of(mapping, clock=clock)
    )

    async def sleep(seconds: float) -> None:
        clock.t += seconds

    report = await run_turn(
        ToolCallerLoom(_Shares(clock, rps=2.0).call_tool, org="acme", sleep=sleep),
        _Backend(reader),
        readers=["mcp_mapped"],
        digests=["d" * 64],
        limits=SyncLimits(),
        now=clock,
        sleep=sleep,
        rand=random.Random(3),
    )

    assert (report.outcome, report.error, report.counts["uploaded"]) == ("done", "", 4)
    names = [name for name, _ in sent]
    assert names[:2] == ["spaces", "list"]
    assert [names.count(name) for name in ("get", "comments", "labels")] == [4, 4, 4]
    # Each call is one step of a share of two a second.
    times = [at for _, at in sent]
    gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
    assert min(gaps) >= 0.5 - 1e-9


async def test_a_live_check_waits_for_its_share_before_every_upstream_call() -> None:
    """Fails when a turn's live checks do not have a mapped reader wait for a step of the
    share before each call of a step after the first: a follow-up of a live fetch would
    reach the upstream with no step of its own."""
    events: list[str] = []
    pages = _Pages(["one"])

    def answer(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        events.append(name)
        return pages(name, arguments)

    async def step() -> None:
        events.append("step")

    async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        return _reader(_Tools(answer), _followed())

    subject = Subject(
        spec_digest="a" * 64,
        conformance=Conformance(words=("listing",)),
        make_reader=make_reader,
        credential_mode="connected",
    )
    live = await sync._Live(step).subject(subject).make_reader(None, Faults())
    await live.fetch("one", deadline=_soon())
    assert events == ["step", "get", "step", "comments", "step", "labels"]


def _two_levels(max_pages: int) -> dict[str, Any]:
    """The mapping, listing the scope's spaces, each space's folders, then each folder's
    pages."""
    raw = _levels(max_pages)
    folders = {
        "call": tool_call("folders", space={"$value": "parent"}),
        "items_path": "$.data",
        "id_path": "$.id",
    }
    raw["list"]["levels"].insert(0, folders)
    return raw


def _tree(spaces: dict[str, dict[str, list[str]]]) -> _Pages:
    """The pages server over `spaces`, read as it stands at each call: the scope's
    spaces, each space's folders, and each folder's pages two a page."""
    pages = _Pages([])

    def listed(arguments: dict[str, Any]) -> dict[str, Any]:
        folders = {name: ids for held in spaces.values() for name, ids in held.items()}
        items = [{"id": one, "rev": "r1"} for one in folders[arguments["space"]]]
        return structured(page_of(items, 2, arguments.get("cursor")))

    pages.answers["spaces"] = lambda arguments: structured({"data": [{"id": s} for s in spaces]})
    pages.answers["folders"] = lambda arguments: structured(
        {"data": [{"id": folder} for folder in spaces[arguments["space"]]]}
    )
    pages.answers["list"] = listed
    return pages


async def test_a_walk_resumes_past_a_parent_its_upstream_no_longer_lists() -> None:
    """Fails when a listing with two levels, cut on the last space of the top page,
    resumes after that space was removed upstream by reading past the page: it would
    raise outside the reader's codes and stop the worker on every turn."""
    spaces = {"s1": {"f1": ["a"]}, "s2": {"f2": ["b", "c", "d"]}}
    caller = _Tools(_tree(spaces))
    first = await _pages(_reader(caller, _two_levels(max_pages=5)))
    assert _ids(first) == ["a", "b", "c"] and first[-1].more

    del spaces["s2"]
    caller.calls.clear()
    rest = await _pages(_reader(caller, _two_levels(max_pages=5)), first[-1].checkpoint)
    assert _ids(rest) == [] and not rest[-1].more and not rest[-1].complete
    assert caller.tools_called() == ["spaces"]


async def test_a_walk_moved_past_a_lost_parent_keeps_a_position_it_reads() -> None:
    """Fails when a walk that resumes on a folder its upstream removed, and spends its
    calls on empty spaces after it, stores the removed folder's next page with a
    position of fewer levels: the next turn would refuse it, and the source would end
    every turn `protocol`."""
    spaces: dict[str, dict[str, list[str]]] = {
        "s1": {"f1": [], "f2": ["a", "b", "c"]},
        "s2": {},
        "s3": {},
        "s4": {"f4": ["d"]},
    }
    caller = _Tools(_tree(spaces))
    first = await _pages(_reader(caller, _two_levels(max_pages=4)))
    assert _ids(first) == ["a", "b"] and first[-1].more

    del spaces["s1"]["f2"]
    cut = await _pages(_reader(caller, _two_levels(max_pages=2)), first[-1].checkpoint)
    assert _ids(cut) == [] and cut[-1].more

    caller.calls.clear()
    rest = await _pages(_reader(caller, _two_levels(max_pages=8)), cut[-1].checkpoint)
    assert _ids(rest) == ["d"] and not rest[-1].more
    assert caller.tools_called() == ["spaces", "folders", "list"]


@pytest.mark.parametrize("change", ["removed-before", "listed-first"])
async def test_a_walk_resumes_its_parent_where_the_upstream_lists_it_now(change: str) -> None:
    """Fails when a walk cut inside a space resumes by the space's old index after an
    earlier space was removed or a new one was listed first: it would send the cut
    space's next page with another space, which an upstream may refuse on every turn,
    and skip the rest of the cut space."""
    contents = {"s1": ["a"], "s2": ["b", "c", "d"], "s3": ["e"]}
    caller = _Tools(_spaces(contents))
    first = await _pages(_reader(caller, _levels(max_pages=3)))
    assert _ids(first) == ["a", "b", "c"] and first[-1].more

    if change == "removed-before":
        del contents["s1"]
    else:
        listed = {"s0": ["z"], **contents}
        contents.clear()
        contents.update(listed)
    caller.calls.clear()
    rest = await _pages(_reader(caller, _levels()), first[-1].checkpoint)

    assert _ids(rest) == ["d", "e"] and not rest[-1].more
    sent = [
        (name, arguments.get("space"), arguments.get("cursor")) for name, arguments in caller.calls
    ]
    assert sent == [("spaces", "space", None), ("list", "s2", "2"), ("list", "s3", None)]


@pytest.mark.parametrize("style", ["link_header", "next_url"])
async def test_a_tool_listing_paged_by_a_link_is_refused_before_any_claim(
    tmp_path: Path, style: str
) -> None:
    """Fails when a listing or a level that calls a tool and pages by a link the
    upstream names loads: a tool's answer has no header and names no request, so the
    reader would refuse it only on a claim, and stop the worker on every turn."""
    pagination = {"style": style}
    if style == "next_url":
        pagination["next_url_path"] = "$.next"
    listing = _mapping()
    del listing["list"]["next_cursor_path"]
    listing["list"]["arguments"] = {"space": {"$value": "scope"}}
    listing["list"]["pagination"] = pagination
    level = _levels()
    level["list"]["levels"][0]["call"] = tool_call("list", space={"$value": "parent"})
    del level["list"]["levels"][0]["next_cursor_path"]
    level["list"]["levels"][0]["pagination"] = pagination
    rule = "a listing that calls a tool pages by cursor, offset or page number"
    for raw in (listing, level):
        with pytest.raises(ValueError, match=rule):
            McpSite(profile("mcp_mapped", raw, path=PATH))
        directory = tmp_path / style
        directory.mkdir(exist_ok=True)
        (directory / "docs.json").write_text(json.dumps(raw))
        with pytest.raises(ValueError, match=f"(?s)mapping docs.json is refused: .*{rule}"):
            load_mappings(directory)


@pytest.mark.parametrize(
    ("style", "key", "sent"),
    [("offset", "offset", [0, 2, 4]), ("page_number", "page", [1, 2, 3])],
)
async def test_a_numbered_listing_ends_at_a_short_page(
    style: str, key: str, sent: list[int]
) -> None:
    raw = _mapping()
    listing = raw["list"]
    listing.update(
        tool_call(
            "list", space={"$value": "scope"}, at={"$value": key}, size={"$value": "page_size"}
        )
    )
    del listing["next_cursor_path"]
    listing["pagination"] = {"style": style, "page_size": 2}
    ids = ["a", "b", "c", "d", "e"]

    def numbered(arguments: dict[str, Any]) -> dict[str, Any]:
        start = arguments["at"] if style == "offset" else (arguments["at"] - 1) * 2
        return structured({"data": [{"id": one, "rev": "r1"} for one in ids[start : start + 2]]})

    pages = _Pages(ids)
    pages.answers["list"] = numbered
    caller = _Tools(pages)
    listed = await _pages(_reader(caller, raw))
    assert _ids(listed) == ids and listed[-1].complete
    assert [arguments["at"] for _, arguments in caller.calls] == sent
    assert {arguments["size"] for _, arguments in caller.calls} == {2}


async def test_an_expired_cursor_starts_the_listing_over_once() -> None:
    """Fails when a listing whose cursor expired fails the turn instead of starting over,
    or starts over a second time in one call."""
    raw = _mapping(limits={**_LIMITS, "max_pages_per_turn": 1})
    raw["list"]["expired_cursor"] = {"is_error": True, "text_prefix": "Cursor expired"}
    plain = _Pages(["a", "b", "c"])
    pages = _Pages(["a", "b", "c"])
    caller = _Tools(pages)
    (cut,) = await _pages(_reader(caller, raw))
    assert cut.more

    # The cursors that answer as expired, each once.
    expiring = {"2"}

    def listed(arguments: dict[str, Any]) -> dict[str, Any]:
        cursor = arguments.get("cursor")
        if cursor in expiring:
            expiring.discard(cursor)
            return errored("Cursor expired: start again")
        return plain("list", arguments)

    pages.answers["list"] = listed
    raw["limits"]["max_pages_per_turn"] = 8
    caller.calls.clear()
    again = await _pages(_reader(caller, raw), cut.checkpoint)
    assert _ids(again) == ["a", "b", "c"] and not again[-1].more
    assert [arguments.get("cursor") for _, arguments in caller.calls] == ["2", None, "2"]

    pages.answers["list"] = lambda arguments: (
        errored("Cursor expired") if arguments.get("cursor") else plain("list", arguments)
    )
    with pytest.raises(ReaderError, match="^protocol$"):
        await _pages(_reader(caller, raw), cut.checkpoint)


async def test_a_tombstoned_item_is_neither_put_nor_proof_of_a_removal() -> None:
    """Fails when an item the listing marks removed is fetched or put, or when a version
    2 mapping's complete listing retires a copy it does not name: such a mapping proves
    no removal."""
    raw = _mapping()
    raw["list"]["tombstone"] = {"path": "$.state", "equals": ["deleted"]}
    pages = _Pages([])
    listed = [{"id": "d1", "rev": "r1"}, {"id": "d2", "rev": "r2", "state": "deleted"}]
    pages.answers["list"] = lambda arguments: structured({"data": listed, "next_token": None})
    caller = _Tools(pages)
    reader = _reader(caller, raw)
    assert reader.removal_needs_proof

    server = _Server()
    server.hold("d2", "r1", "Text d2.")
    server.hold("old", "r1", "Text old.")
    report = await _turn(server, _Backend(reader))

    assert report.listing == "complete" and report.counts["uploaded"] == 1
    assert "get" not in [name for name, arguments in caller.calls if arguments.get("id") == "d2"]
    assert server.observed() == [] and {"d1", "d2", "old"} <= set(server.copies)


async def test_a_held_document_whose_fetch_fails_asks_no_removal_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the turn spends a step of its share on a removal check after a fetch
    of a version 2 mapping fails `protocol`: that reader answers no `gone`, so the step
    would buy no call."""
    pages = _Pages(["one"])
    pages.answers["get"] = lambda arguments: errored("no such page")
    reader = _reader(_Tools(pages), _mapping())
    asked: list[str] = []

    async def removed(document_id: str, *, deadline: float) -> str:
        asked.append(document_id)
        return "unknown"

    monkeypatch.setattr(reader, "removed", removed)
    server = _Server()
    server.hold("one", "r0", "Text one.")
    report = await _turn(server, _Backend(reader))

    assert report.counts["failed"] == 1 and asked == []


async def test_a_version_1_listing_still_retires_what_it_no_longer_names() -> None:
    raw = _mapping(version=1)
    for key in ("items_path", "id_path", "revision_path", "next_cursor_path"):
        raw["list"][key] = [raw["list"][key].removeprefix("$.")]
    raw["fetch"] = {**tool_call("get", id={"$value": "document_id"}), "result": "text"}
    pages = _Pages(["one"])
    pages.answers["get"] = lambda arguments: {"content": [{"type": "text", "text": "Text one."}]}
    reader = _reader(_Tools(pages), raw)
    assert not reader.removal_needs_proof
    server = _Server()
    server.hold("old", "r1", "Text old.")
    await _turn(server, _Backend(reader))
    assert server.observed() == [("old", "absent")]
