"""The recorder, run against a scripted server that speaks the example mapping but
holds ids, a cursor and names as a real workspace would."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import pytest
from loom_source_worker.mapping import load
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.sync_types import ReaderError, ToolDefinition, ToolResult
from mapped_fakes import HTTP_MAPPING
from record_mapped import CALLS, NEUTRAL, Neutral, Replay, expected, record, upstream_ids
from test_host_backend import _COUNT_INPUT, _PAGE_COUNT

_EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example"
_WORKSPACE, _PERSON = "Northwind Field Notes", "Robin Vale"


def _id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, "https://workspace.example.test/" + name))


class _Workspace:
    """Four pages in one collection, listed two at a time, and an empty collection."""

    scope, empty, cursor = _id("collection"), _id("empty"), "b64:" + _id("cursor")[:18]
    pages = [_id(f"page-{n}") for n in range(4)]
    missing, denied = _id("deleted"), _id("private")
    # When page `n` was edited: a day apart, so one page changed since the newest.
    edited = "2026-02-0{n}T08:00:00.000Z"

    @staticmethod
    def link(key: str) -> str:
        # The link spells the id without its dashes.
        return "https://docs.example.test/" + key.replace("-", "")

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return Replay(_EXAMPLE).tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if name == "fetch-page":
            return self._fetch(arguments["id"])
        data = arguments["data"]
        rows = [
            {
                "id": key,
                "title": f"Notes {n} by {_PERSON}",
                "url": self.link(key),
                "last_edited_time": self.edited.format(n=n + 1),
            }
            for n, key in enumerate(self.pages)
            if data["collection_id"] == self.scope
        ]
        if "edited_on_or_after" in data:
            since = datetime.fromisoformat(data["edited_on_or_after"])
            rows = [row for row in rows if datetime.fromisoformat(row["last_edited_time"]) >= since]
        start = 2 if data.get("start_cursor") == self.cursor else 0
        more = start + 2 < len(rows)
        value = {"results": rows[start : start + 2], "next_cursor": self.cursor if more else None}
        return ToolResult(None, [json.dumps(value)], False)

    def _fetch(self, key: str) -> ToolResult:
        if key == self.denied:
            return ToolResult(None, [f"Forbidden: the connection cannot read {key}."], True)
        if key not in self.pages:
            return ToolResult(None, [f"Not found: no page has the id {key}."], True)
        cut = ' truncated="true"' if key == self.pages[2] else ""
        text = (
            f'<page id="{key}"{cut}>\n<title>Notes by {_PERSON}</title>\n<content>\n'
            f"Kept in {_WORKSPACE}. See also {self.pages[1].replace('-', '').upper()} "
            f"and the block {_id('block')}.\n</content>\n</page>"
        )
        return ToolResult(None, [text], False)


class _Titled(_Workspace):
    """The same workspace on a server whose ids are titles."""

    scope, empty = "Field desk", "Night desk"
    pages = ["Field note 1", "Field note (new) 2", "Field note (old) 3", "Field note (cut) 4"]
    missing, denied = "Field note 8", "Field note 9"

    @staticmethod
    def link(key: str) -> str:
        # The three ways a link spells a title: `_` for a space with the punctuation kept
        # (page 3, and page 1, which has none), percent-encoded as written (page 2), and
        # `_` for a space with the punctuation percent-encoded (page 4).
        underscored = key.replace(" ", "_")
        spelled = {"2": quote(key), "4": quote(underscored)}.get(key[-1], underscored)
        return "https://docs.example.test/" + spelled


def _files(directory: Path) -> dict[str, str]:
    return {path.name: path.read_text() for path in directory.iterdir()}


async def test_the_recorder_writes_a_recording_without_upstream_ids_or_names(
    tmp_path: Path,
) -> None:
    mapping = load((_EXAMPLE / "mapping.json").read_bytes())
    upstream = _Workspace()
    await record(
        upstream,
        mapping,
        tmp_path,
        scope=upstream.scope,
        empty_scope=upstream.empty,
        document=upstream.pages[0],
        missing=upstream.missing,
        truncated=upstream.pages[2],
        denied=upstream.denied,
        names=[_WORKSPACE, _PERSON],
    )

    # The layout of the example recording, with nothing of the workspace left in it.
    written = _files(tmp_path)
    assert sorted(written) == sorted(f"{name}.json" for name in (*CALLS, "tools", "expected"))
    for name, text in written.items():
        assert upstream_ids(text) == [], name
        for value in (_WORKSPACE, _PERSON, upstream.cursor):
            assert value not in text, name
    # The definitions are the advertised ones, less their descriptions.
    assert "description" not in json.loads(written["tools.json"])[0]
    assert Replay(tmp_path).tools == Replay(_EXAMPLE).tools

    # The reader replays it: the second page by the first page's cursor, the changed
    # listing, the document, and each refusal.
    replay = Replay(tmp_path)
    reader = mcp_reader(mapping, replay, items=[], scope="scope-0001")
    deadline = asyncio.get_running_loop().time() + 30
    pages = [page async for page in reader.list_since(None, full=True, deadline=deadline)]
    ids = [item.id for page in pages for item in page.items]
    assert ids == ["doc-0001", "doc-0002", "doc-0003", "doc-0004"]
    assert [item.link for item in pages[0].items] == [
        "https://docs.example.test/doc-0001",
        "https://docs.example.test/doc-0002",
    ]
    changed = [
        page
        async for page in reader.list_since(pages[-1].checkpoint, full=False, deadline=deadline)
    ]
    assert [item.id for page in changed for item in page.items] == ["doc-0004"]

    expected = json.loads((tmp_path / "expected.json").read_text())["documents"]
    assert [document["id"] for document in expected] == ids
    document = await reader.fetch("doc-0001", deadline=deadline)
    assert document.title == expected[0]["title"] == "Notes by name-0002"
    assert hashlib.sha256(document.text.encode()).hexdigest() == expected[0]["text_sha256"]
    # One id keeps one neutral value in every spelling, and an unlisted id gets its own.
    assert document.text == "Kept in name-0001. See also doc-0002 and the block id-0001."
    assert await reader.removed("doc-0005", deadline=deadline) == "gone"
    for missing, code in (("doc-0003", "too_large"), ("doc-0006", "denied")):
        with pytest.raises(ReaderError) as refused:
            await reader.fetch(missing, deadline=deadline)
        assert refused.value.code == code
    assert all(NEUTRAL.fullmatch(key) for key in ids)


async def test_one_document_keeps_its_value_in_every_epoch_of_a_run(tmp_path: Path) -> None:
    """Fails when a document deleted before the second epoch shifts the neutral value of
    every document listed after it, so the epochs name one document differently."""
    mapping = load((_EXAMPLE / "mapping.json").read_bytes())
    before, after = _Workspace(), _Workspace()
    after.pages = before.pages[1:]
    neutral = Neutral()
    for epoch, upstream in (("e0", before), ("e1", after)):
        await record(
            upstream,
            mapping,
            tmp_path / epoch,
            scope=upstream.scope,
            empty_scope=upstream.empty,
            document=before.pages[1],
            missing=upstream.missing,
            truncated=upstream.pages[2],
            denied=upstream.denied,
            neutral=neutral,
        )
    deadline = asyncio.get_running_loop().time() + 30
    listed = {}
    for epoch in ("e0", "e1"):
        reader = mcp_reader(mapping, Replay(tmp_path / epoch), items=[], scope="scope-0001")
        pages = reader.list_since(None, full=True, deadline=deadline)
        listed[epoch] = [item.id async for page in pages for item in page.items]
    assert listed == {
        "e0": ["doc-0001", "doc-0002", "doc-0003", "doc-0004"],
        "e1": ["doc-0002", "doc-0003", "doc-0004"],
    }


async def test_the_recorder_replaces_an_id_as_a_link_spells_it(tmp_path: Path) -> None:
    mapping = load((_EXAMPLE / "mapping.json").read_bytes())
    upstream = _Titled()
    await record(
        upstream,
        mapping,
        tmp_path,
        scope=upstream.scope,
        empty_scope=upstream.empty,
        document=upstream.pages[0],
        missing=upstream.missing,
        truncated=upstream.pages[2],
        denied=upstream.denied,
    )
    for name, text in _files(tmp_path).items():
        for spelling in ("Field note", "Field_note", "Field%20note"):
            assert spelling not in text, name

    reader = mcp_reader(mapping, Replay(tmp_path), items=[], scope="scope-0001")
    deadline = asyncio.get_running_loop().time() + 30
    pages = [page async for page in reader.list_since(None, full=True, deadline=deadline)]
    assert [item.link for page in pages for item in page.items] == [
        f"https://docs.example.test/doc-000{n}" for n in range(1, 5)
    ]


class _Counting(_Workspace):
    """The workspace, advertising a read-only `count-pages` and a `delete-page` beside
    the example's tools."""

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        counting = ToolDefinition("count-pages", _COUNT_INPUT, None, True)
        deleting = ToolDefinition("delete-page", _COUNT_INPUT, None, False)
        return [*await super().list_tools(deadline=deadline), counting, deleting]


async def test_the_recorder_keeps_every_tool_its_mapping_names(tmp_path: Path) -> None:
    """Fails when `tools.json` holds only the fetch's and the listing's tools: the reader
    pins every tool its mapping names, so the recording of a mapping whose live
    operation calls a tool of its own would read as `mapping_changed`."""
    raw = json.loads((_EXAMPLE / "mapping.json").read_text())
    mapping = load(json.dumps({**raw, "version": 2, "live_ops": [_PAGE_COUNT]}).encode())
    upstream = _Counting()
    await record(
        upstream,
        mapping,
        tmp_path,
        scope=upstream.scope,
        empty_scope=upstream.empty,
        document=upstream.pages[0],
        missing=upstream.missing,
        truncated=upstream.pages[2],
    )

    # A tool the mapping does not name is left out, and the reader reads the recording.
    tools = [tool.name for tool in Replay(tmp_path).tools]
    assert tools == ["query-collection", "fetch-page", "count-pages"]
    made = await expected(mapping, tmp_path, "scope-0001", "doc-0001")
    assert made == json.loads((tmp_path / "expected.json").read_text())
    assert [one["id"] for one in made["documents"]] == [f"doc-000{n}" for n in range(1, 5)]


@pytest.mark.parametrize("added", ["follow-up", "level"])
async def test_the_recorder_refuses_a_mapping_with_calls_a_recording_holds_no_file_for(
    tmp_path: Path, added: str
) -> None:
    """Fails when the recorder records a mapping with a follow-up or a listing level:
    the recording keeps one file a named call, none for theirs, so it would write files
    that never read back."""
    raw = {**json.loads((_EXAMPLE / "mapping.json").read_text()), "version": 2}
    call = {key: _PAGE_COUNT["call"][key] for key in ("tool", "definition_sha256")}
    if added == "follow-up":
        raw["fetch"]["follow_ups"] = [
            {"name": "count", "call": {**call, "arguments": {"collection_id": {"$value": "scope"}}}}
        ]
    else:
        raw["list"]["levels"] = [
            {
                "call": {**call, "arguments": {"collection_id": {"$value": "parent"}}},
                "items_path": "$.results",
                "id_path": "$.id",
            }
        ]
    upstream = _Counting()
    with pytest.raises(SystemExit, match="no listing level or follow-up"):
        await record(
            upstream,
            load(json.dumps(raw).encode()),
            tmp_path / "out",
            scope=upstream.scope,
            empty_scope=upstream.empty,
            document=upstream.pages[0],
            missing=upstream.missing,
            truncated=upstream.pages[2],
        )
    assert not (tmp_path / "out").exists()


class _Unreached:
    """An upstream the recorder must not reach."""

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        raise AssertionError("the recorder listed the tools")

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        raise AssertionError("the recorder called a tool")


async def test_the_recorder_refuses_a_mapping_of_http_requests_before_any_call(
    tmp_path: Path,
) -> None:
    """Fails when the recorder asks the upstream anything for a mapping whose calls are
    HTTP requests, which a recording of tool calls cannot hold, before it refuses it."""
    with pytest.raises(SystemExit, match="records tool calls"):
        await record(
            _Unreached(),
            load(json.dumps(HTTP_MAPPING).encode()),
            tmp_path / "out",
            scope="scope",
            empty_scope="empty",
            document="one",
            missing="gone",
            truncated="cut",
        )
    assert not (tmp_path / "out").exists()


async def test_the_reading_of_a_recording_waits_for_no_pace() -> None:
    """Fails when the reader that writes `expected.json` keeps the mapping's pace: the
    recording answers each call at once, and at one call every 1,000 s each call after
    the first would be refused as the step's time spent."""
    raw = json.loads((_EXAMPLE / "mapping.json").read_text())
    pacing = {"requests_per_second": 0.001}
    paced = load(json.dumps({**raw, "version": 2, "pacing": pacing}).encode())
    async with asyncio.timeout(5):
        made = await expected(paced, _EXAMPLE, "scope-0001", "doc-0001")
    recorded = json.loads((_EXAMPLE / "expected.json").read_text())["documents"]
    assert [one["id"] for one in made["documents"]] == [one["id"] for one in recorded]


async def test_the_recorder_refuses_a_scope_that_is_not_two_pages(tmp_path: Path) -> None:
    mapping = load((_EXAMPLE / "mapping.json").read_bytes())
    upstream = _Workspace()
    with pytest.raises(SystemExit):
        await record(
            upstream,
            mapping,
            tmp_path / "out",
            scope=upstream.empty,
            empty_scope=upstream.empty,
            document=upstream.pages[0],
            missing=upstream.missing,
            truncated=upstream.pages[2],
        )
    assert not (tmp_path / "out").exists()


async def test_the_recorder_refuses_a_changed_listing_that_pages(tmp_path: Path) -> None:
    mapping = load((_EXAMPLE / "mapping.json").read_bytes())
    upstream = _Workspace()
    # Every page edited within the minute before the newest: the changed listing names all four.
    upstream.edited = "2026-02-01T08:00:0{n}.000Z"
    with pytest.raises(SystemExit):
        await record(
            upstream,
            mapping,
            tmp_path / "out",
            scope=upstream.scope,
            empty_scope=upstream.empty,
            document=upstream.pages[0],
            missing=upstream.missing,
            truncated=upstream.pages[2],
        )
    assert not (tmp_path / "out").exists()
