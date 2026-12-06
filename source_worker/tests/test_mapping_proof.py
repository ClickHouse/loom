"""The mapped reader on a recording: one server's tool definitions and results,
replayed through a scripted tool channel that refuses every call it did not record."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.mapping import Mapping, definition_digest, fill, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync_types import Page, ReaderError, ToolDefinition, ToolResult
from record_mapped import CALLS, NEUTRAL, Replay, placed, upstream_ids

_DIR = Path(__file__).parent / "fixtures" / "mapped" / "example"
_SCOPE = "scope-0001"


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


def _mapping(change: Callable[[dict[str, Any]], Any] | None = None) -> Mapping:
    raw = json.loads((_DIR / "mapping.json").read_text())
    if change is not None:
        change(raw)
    return load(json.dumps(raw).encode())


def _expected() -> dict[str, dict[str, str]]:
    documents = json.loads((_DIR / "expected.json").read_text())["documents"]
    return {document["id"]: document for document in documents}


def _reader(mapping: Mapping, replay: Replay, scope: str = _SCOPE) -> MappedReader:
    return MappedReader(mapping, replay, items=[], scope=scope)


async def _pages(
    reader: MappedReader, checkpoint: str | None = None, *, full: bool = True
) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=full, deadline=_soon())]


async def _code(action: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        await action
    return refused.value.code


def _set_text(replay: Replay, call: str, text: str) -> None:
    replay.recorded[call]["result"]["content"][0]["text"] = text


def _listing_text(replay: Replay, call: str) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(replay.recorded[call]["result"]["content"][0]["text"])
    return value


@pytest.fixture
def mapping() -> Mapping:
    return _mapping()


@pytest.fixture
def replay() -> Replay:
    return Replay(_DIR)


async def test_the_recorded_definitions_match_the_mapping(mapping: Mapping, replay: Replay) -> None:
    assert mapping.listing is not None
    digests = {tool.name: definition_digest(tool) for tool in replay.tools}
    assert digests[mapping.fetch.tool] == mapping.fetch.definition_sha256
    assert digests[mapping.listing.tool] == mapping.listing.definition_sha256

    # A mapping that pins a tool without the read-only hint is still refused.
    replay.tools = [replace(tool, read_only=False) for tool in replay.tools]
    unhinted = {tool.name: definition_digest(tool) for tool in replay.tools}

    def repin(raw: dict[str, Any]) -> None:
        for part in ("fetch", "list"):
            raw[part]["definition_sha256"] = unhinted[raw[part]["tool"]]

    assert await _code(_pages(_reader(_mapping(repin), replay))) == "mapping_changed"
    assert replay.calls == []


async def test_a_full_listing_yields_every_recorded_id_across_pages(
    mapping: Mapping, replay: Replay
) -> None:
    assert mapping.listing is not None
    pages = await _pages(_reader(mapping, replay))
    expected = _expected()
    listed = [item for page in pages for item in page.items]
    assert [item.id for item in listed] == list(expected)
    for item in listed:
        want = expected[item.id]
        assert (item.revision, item.modified_at) == (want["revision"], want["modified_at"])
        assert (item.title, item.link) == (want["title"], want["link"])

    first, second = replay.recorded["list_first"], replay.recorded["list_second"]
    assert replay.calls == [
        (first["name"], first["arguments"]),
        (second["name"], second["arguments"]),
    ]
    cursor = _listing_text(replay, "list_first")["next_cursor"]
    assert placed(mapping.listing.arguments, replay.calls[1][1])["cursor"] == cursor
    assert [page.complete for page in pages] == [False, True]
    assert [page.more for page in pages] == [True, False]
    assert [page.gone for page in pages] == [[], []]

    # A turn that stops at its page bound says more is left. The next turn resumes it,
    # ends the listing and is not complete: it named only the rest.
    bounded = _mapping(lambda raw: raw["limits"].update(max_pages_per_turn=1))
    (only,) = await _pages(_reader(bounded, replay))
    assert only.more and not only.complete
    (rest,) = await _pages(_reader(bounded, replay), only.checkpoint)
    assert not rest.more and not rest.complete
    assert [item.id for item in only.items + rest.items] == list(expected)
    assert rest.checkpoint == pages[-1].checkpoint


async def test_the_checkpoint_the_cursor_and_the_scope_reach_a_call_only_at_their_placeholder(
    mapping: Mapping, replay: Replay
) -> None:
    assert mapping.listing is not None
    reader = _reader(mapping, replay)
    pages = await _pages(reader)
    changed = await _pages(reader, pages[-1].checkpoint, full=False)

    recorded = _listing_text(replay, "list_changed")["results"]
    assert [item.id for page in changed for item in page.items] == [row["id"] for row in recorded]
    # A listing filtered by time never names every document of the scope.
    assert not any(page.complete for page in changed)

    since = placed(mapping.listing.arguments, replay.recorded["list_changed"]["arguments"])["since"]
    cursor = _listing_text(replay, "list_first")["next_cursor"]
    assert [placed(mapping.listing.arguments, arguments) for _, arguments in replay.calls] == [
        {"scope": _SCOPE},
        {"scope": _SCOPE, "cursor": cursor},
        {"scope": _SCOPE, "since": since},
    ]
    for _, arguments in replay.calls:
        at = placed(mapping.listing.arguments, arguments)
        # The call is the template with those values and nothing else.
        assert fill(mapping.listing.arguments, at) == arguments
        for value in at.values():
            assert json.dumps(arguments).count(value) == 1


async def test_a_fetch_returns_the_recorded_document(mapping: Mapping, replay: Replay) -> None:
    reader = _reader(mapping, replay)
    await _pages(reader)
    document = await reader.fetch("doc-0001", deadline=_soon())
    want = _expected()["doc-0001"]
    assert document.id == "doc-0001"
    assert document.title == want["title"]
    assert hashlib.sha256(document.text.encode()).hexdigest() == want["text_sha256"]
    assert document.link == want["link"]
    assert document.revision == want["revision"]
    assert document.modified_at == want["modified_at"]

    # With no approved origin for it, a link is dropped: from the listing, and from the
    # template of a document fetched without its listing, whose revision is its text's hash.
    elsewhere = _mapping(lambda raw: raw.update(link_origins=["https://other.example.test"]))
    listed = await _pages(_reader(elsewhere, Replay(_DIR)))
    assert [item.link for page in listed for item in page.items] == ["", "", "", ""]
    alone = await _reader(elsewhere, Replay(_DIR)).fetch("doc-0001", deadline=_soon())
    assert (alone.link, alone.title) == ("", want["title"])
    assert (alone.revision, alone.modified_at) == (want["text_sha256"], "")


class _Stalled(Replay):
    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        await asyncio.sleep(3600)
        raise AssertionError("the reader waited past its deadline")


async def test_a_missing_id_is_gone_and_any_other_failure_is_unknown(
    mapping: Mapping, replay: Replay
) -> None:
    reader = _reader(mapping, replay)
    await _pages(reader)
    assert await reader.removed("doc-0005", deadline=_soon()) == "gone"
    assert await reader.removed("doc-0001", deadline=_soon()) == "present"
    # The recorded denial, and a document cut short.
    assert await reader.removed("doc-0006", deadline=_soon()) == "unknown"
    assert await reader.removed("doc-0003", deadline=_soon()) == "unknown"
    # Another error than the mapped not-found, and the same text without the error flag.
    _set_text(replay, "fetch_missing", "Internal error: try again later.")
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"
    replay = Replay(_DIR)
    replay.recorded["fetch_missing"]["result"]["isError"] = False
    reader = _reader(mapping, replay)
    await _pages(reader)
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"

    # A call that does not answer by the deadline.
    stalled = _reader(mapping, _Stalled(_DIR))
    assert (
        await stalled.removed("doc-0005", deadline=asyncio.get_running_loop().time()) == "unknown"
    )
    assert await _code(stalled.fetch("doc-0005", deadline=asyncio.get_running_loop().time())) == (
        "timeout"
    )

    # A mapping with no removal check asks nothing.
    unchecked, silent = _mapping(lambda raw: raw.update(removed={"mode": "none"})), Replay(_DIR)
    assert await _reader(unchecked, silent).removed("doc-0005", deadline=_soon()) == "unknown"
    assert silent.calls == []


_CHANGES: dict[str, Callable[[ToolDefinition], ToolDefinition]] = {
    "name": lambda tool: replace(tool, name=tool.name + "-v2"),
    "input schema": lambda tool: replace(tool, input_schema={**tool.input_schema, "required": []}),
    "output schema": lambda tool: replace(tool, output_schema={"type": "object"}),
    "read-only hint": lambda tool: replace(tool, read_only=False),
}


@pytest.mark.parametrize("changed", ["fetch-page", "query-collection"])
@pytest.mark.parametrize("change", sorted(_CHANGES))
async def test_a_changed_tool_definition_stops_the_reader_before_any_call(
    mapping: Mapping, replay: Replay, change: str, changed: str
) -> None:
    replay.tools = [
        _CHANGES[change](tool) if tool.name == changed else tool for tool in replay.tools
    ]
    reader = _reader(mapping, replay)
    assert await _code(_pages(reader)) == "mapping_changed"
    assert await _code(reader.fetch("doc-0001", deadline=_soon())) == "mapping_changed"
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"
    assert replay.calls == []


async def test_a_document_cut_short_is_refused(mapping: Mapping, replay: Replay) -> None:
    assert await _code(_reader(mapping, replay).fetch("doc-0003", deadline=_soon())) == "too_large"
    for limit in ({"max_text_bytes": 16}, {"max_result_bytes": 64}):
        small = _mapping(lambda raw, limit=limit: raw["limits"].update(limit))
        assert (
            await _code(_reader(small, replay).fetch("doc-0001", deadline=_soon())) == "too_large"
        )


def _second_block(result: dict[str, Any]) -> None:
    result["content"].append({"type": "text", "text": "One more block."})


def _listing(change: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], None]:
    def apply(result: dict[str, Any]) -> None:
        value = json.loads(result["content"][0]["text"])
        change(value)
        result["content"][0]["text"] = json.dumps(value)

    return apply


def _prose(result: dict[str, Any]) -> None:
    result["content"][0]["text"] = "Here are the pages of the collection."


def _one_page_at(time: str) -> Callable[[dict[str, Any]], None]:
    """A listing that ends on its first page, each item modified at one time."""

    def change(value: dict[str, Any]) -> None:
        value.update(next_cursor=None)
        for row in value["results"]:
            row.update(last_edited_time=time)

    return _listing(change)


_UNREADABLE: dict[str, tuple[str, Callable[[dict[str, Any]], Any]]] = {
    "a second block on a fetch": ("fetch", _second_block),
    "a fetch without its text frame": ("fetch", _prose),
    "a second block on a listing": ("list_first", _second_block),
    "prose where a listing is JSON": ("list_first", _prose),
    "items that are no list": ("list_first", _listing(lambda value: value.update(results={}))),
    "an id that is a number": (
        "list_first",
        _listing(lambda value: value["results"][0].update(id=7)),
    ),
    "an item without its id": ("list_first", _listing(lambda value: value["results"][1].pop("id"))),
    "a time that is no time": (
        "list_first",
        _listing(lambda value: value["results"][0].update(last_edited_time="yesterday")),
    ),
    "a cursor that is no string": (
        "list_first",
        _listing(lambda value: value.update(next_cursor=3)),
    ),
    # The zero time some servers send for a time that is not set.
    "times with no minute before them": ("list_first", _one_page_at("0001-01-01T00:00:00Z")),
    "times that are out of range in UTC": ("list_first", _one_page_at("0001-01-01T00:30:00+01:00")),
}


@pytest.mark.parametrize("case", sorted(_UNREADABLE))
async def test_a_result_the_mapping_cannot_read_is_refused(
    mapping: Mapping, replay: Replay, case: str
) -> None:
    call, change = _UNREADABLE[case]
    change(replay.recorded[call]["result"])
    reader = _reader(mapping, replay)
    if call == "fetch":
        assert await _code(reader.fetch("doc-0001", deadline=_soon())) == "protocol"
    else:
        assert await _code(_pages(reader)) == "protocol"


async def test_an_error_result_that_matches_no_matcher_is_protocol(
    mapping: Mapping, replay: Replay
) -> None:
    _set_text(replay, "fetch_missing", "Internal error: try again later.")
    reader = _reader(mapping, replay)
    await _pages(reader)
    # One document fails; the code is none that ends a turn, and the id is not reported gone.
    assert await _code(reader.fetch("doc-0005", deadline=_soon())) == "protocol"
    assert await reader.removed("doc-0005", deadline=_soon()) == "unknown"
    # The mapped denial keeps its own code.
    assert await _code(reader.fetch("doc-0006", deadline=_soon())) == "denied"


async def test_an_empty_listing_yields_one_empty_page(mapping: Mapping, replay: Replay) -> None:
    (page,) = await _pages(_reader(mapping, replay, scope="scope-0002"))
    assert (page.items, page.gone, page.complete) == ([], [], True)


async def test_no_fixture_holds_an_upstream_id_or_name(mapping: Mapping, replay: Replay) -> None:
    assert mapping.listing is not None
    for name in (*CALLS, "expected"):
        assert upstream_ids((_DIR / f"{name}.json").read_text()) == [], name
    assert upstream_ids(
        "the page 0b9f6a52-3c1d-4e7a-9f20-6d5c4b3a2e1f, also 0B9F6A523C1D4E7A9F206D5C4B3A2E1F"
    )

    ids = [item.id for page in await _pages(_reader(mapping, replay)) for item in page.items]
    assert ids == list(_expected())
    for call in replay.recorded.values():
        part = mapping.fetch if call["name"] == mapping.fetch.tool else mapping.listing
        at = placed(part.arguments, call["arguments"])
        ids += [at[name] for name in ("document_id", "scope", "cursor") if name in at]
    ids.append(_listing_text(replay, "list_first")["next_cursor"])
    assert all(NEUTRAL.fullmatch(value) for value in ids), ids
