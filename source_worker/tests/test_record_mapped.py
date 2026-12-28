"""The recorder, run against a scripted server that speaks the example mapping but
holds ids, a cursor and names as a real workspace would."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import types
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import pytest
from conformance_fakes import outcome, qualified, subject
from loom_source_worker.conformance.fixtures import (
    FIXTURE_BYTES_MAX,
    FIXTURE_FILE_BYTES_MAX,
    FIXTURE_FILES_MAX,
    fixtures_digest,
    load_fixtures,
)
from loom_source_worker.mapping import load
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.sync_types import ReaderError, ToolDefinition, ToolResult
from mapped_fakes import HTTP_MAPPING
from record_mapped import (
    CALLS,
    NEUTRAL,
    Neutral,
    Refused,
    Replay,
    expected,
    main,
    neutralize,
    record,
    record_person,
    upstream_ids,
)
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


# `person_listing`: one person's own walk at a time, raw, then one neutral map over all.
_P0, _P1, _P3, _P4 = (_id(f"page-{n}") for n in (0, 1, 3, 4))
_SHARED = "Field note 2"  # an id that is no UUID, listed and opened by both persons
_OPENS = {"a": [_P0, _SHARED, _P3], "b": [_P1, _SHARED, _P4]}
_TRUTH = {
    "opens": _OPENS,
    "exposed": {"item": _P1, "by": "b", "denied": "a"},
    "revoked": {"person": "a", "item": _P3},
    "invariant": {"item": _SHARED, "persons": ["a", "b"]},
}


class _PersonView(_Workspace):
    """One person's connection to the collection: the pages it may open, listed two to a
    page by one cursor, and every other page refused."""

    link = staticmethod(_Titled.link)

    def __init__(self, opens: list[str]) -> None:
        self.pages = opens
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self.calls.append((name, arguments))
        return await super().call_tool(name, arguments, deadline=deadline)

    def _fetch(self, key: str) -> ToolResult:
        if key not in self.pages:
            return ToolResult(None, [f"Forbidden: the connection cannot read {key}."], True)
        text = (
            f'<page id="{key}">\n<title>Notes</title>\n<content>\n'
            f"Kept in {_WORKSPACE}.\n</content>\n</page>"
        )
        return ToolResult(None, [text], False)


def _truth_file(tmp_path: Path, truth: dict[str, Any] = _TRUTH) -> Path:
    path = tmp_path / "ground_truth.json"
    path.write_text(json.dumps(truth))
    return path


def _mapping_document(pages_per_call: int = 8) -> dict[str, Any]:
    """The example mapping, reading `pages_per_call` listing pages a call."""
    document: dict[str, Any] = json.loads((_EXAMPLE / "mapping.json").read_text())
    document["limits"]["max_pages_per_turn"] = pages_per_call
    return document


async def _record_people(tmp_path: Path, pages_per_call: int = 8) -> tuple[Path, Any]:
    """The raw tree of both persons' `e0` and the revoked person's `e1`, after the
    revoked page left that person's view."""
    mapping = load(json.dumps(_mapping_document(pages_per_call)).encode())
    raw, truth = tmp_path / "raw", _truth_file(tmp_path)
    views = {("a", "e0"): _OPENS["a"], ("b", "e0"): _OPENS["b"], ("a", "e1"): [_P0, _SHARED]}
    for (person, epoch), opens in views.items():
        await record_person(
            _PersonView(opens),
            mapping,
            raw,
            truth,
            person=person,
            epoch=epoch,
            scope=_Workspace.scope,
        )
    return raw, mapping


def _calls(folder: Path) -> list[tuple[str, Any]]:
    """Each recorded call of an epoch as its tool and arguments, in call order."""
    files = sorted(path for path in folder.glob("*.json") if path.name != "tools.json")
    return [
        (call["name"], call["arguments"]) for call in map(json.loads, map(Path.read_text, files))
    ]


async def test_a_persons_recording_holds_the_walk_and_only_the_opens_named_for_it(
    tmp_path: Path,
) -> None:
    """Fails when a person's epoch misses a listing page, opens an item the ground truth
    does not name for that person and epoch, or drops a refused open the revocation is
    judged on."""
    raw, _ = await _record_people(tmp_path)
    first = {"data": {"collection_id": _Workspace.scope, "page_size": 2}}
    second = {"data": {**first["data"], "start_cursor": _Workspace.cursor}}
    for person in ("a", "b"):
        assert _calls(raw / "persons" / person / "e0") == [
            ("query-collection", first),
            ("query-collection", second),
            ("fetch-page", {"id": _SHARED}),
        ]
    revoked = raw / "persons" / "a" / "e1"
    assert _calls(revoked) == [("query-collection", first), ("fetch-page", {"id": _P3})]
    assert json.loads((revoked / "0002.json").read_text())["result"]["isError"] is True
    assert Replay(revoked).tools == Replay(_EXAMPLE).tools
    assert json.loads((raw / "ground_truth.json").read_text()) == _TRUTH
    assert sorted(p.name for p in (raw / "persons").iterdir()) == ["a", "b"]


@pytest.mark.parametrize(
    ("person", "epoch", "truth", "says"),
    [
        ("c", "e0", _TRUTH, "not a person of the ground truth"),
        ("b", "e1", _TRUTH, "only the revoked person"),
        ("a", "e0", {**_TRUTH, "revoked": {"person": "a", "item": _P1}}, "rule revoked"),
        ("a", "e0", {**_TRUTH, "opens": {"a": _OPENS["a"]}}, "rule persons"),
        ("a", "e0", {**_TRUTH, "extra": 1}, "rule shape"),
    ],
)
async def test_a_persons_recording_is_refused_before_its_first_call(
    tmp_path: Path, person: str, epoch: str, truth: dict[str, Any], says: str
) -> None:
    mapping = load((_EXAMPLE / "mapping.json").read_bytes())
    view = _PersonView(_OPENS["a"])
    with pytest.raises(Refused, match=says):
        await record_person(
            view,
            mapping,
            tmp_path / "raw",
            _truth_file(tmp_path, truth),
            person=person,
            epoch=epoch,
            scope=_Workspace.scope,
        )
    assert view.calls == [] and not (tmp_path / "raw").exists()


def _main_exit(monkeypatch: pytest.MonkeyPatch, *argv: str) -> tuple[object, list[Any]]:
    """The exit status of the recorder's command line, with `person.view:factory` a
    caller that records each call; the calls it was sent."""
    view = _PersonView(_OPENS["a"])
    module = types.ModuleType("person_view")
    module.factory = lambda: view  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "person_view", module)
    with pytest.raises(SystemExit) as exited:
        main(list(argv))
    return exited.value.code, view.calls


@pytest.mark.parametrize(
    "flag", ["--denied", "--document", "--missing", "--truncated", "--empty-scope"]
)
def test_a_single_credential_flag_with_a_person_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    code, calls = _main_exit(
        monkeypatch,
        *("--caller", "person_view:factory", "--mapping", str(_EXAMPLE / "mapping.json")),
        *("--scope", _Workspace.scope, "--person", "a", "--epoch", "e0"),
        *("--ground-truth", str(_truth_file(tmp_path)), "--raw-out", str(tmp_path / "raw")),
        *(flag, _P0),
    )
    assert (code, calls) == (2, [])
    assert "does not go with this run" in capsys.readouterr().err


def test_a_raw_recording_inside_the_repository_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inside = Path(__file__).resolve().parent / "raw"
    code, calls = _main_exit(
        monkeypatch,
        *("--caller", "person_view:factory", "--mapping", str(_EXAMPLE / "mapping.json")),
        *("--scope", _Workspace.scope, "--person", "a", "--epoch", "e0"),
        *("--ground-truth", str(_truth_file(tmp_path)), "--raw-out", str(inside)),
    )
    assert (code, calls) == (2, [])
    assert "inside the repository" in capsys.readouterr().err and not inside.exists()


async def test_neutralizing_gives_one_value_to_an_id_and_a_cursor_across_persons(
    tmp_path: Path,
) -> None:
    """Fails when one upstream id or cursor gets a different neutral value in another
    person's recording or in the manifest's ground truth, or when an upstream id, cursor
    or name is written."""
    raw, mapping = await _record_people(tmp_path)
    out = tmp_path / "set"
    await neutralize(mapping, raw, out, scope=_Workspace.scope, names=[_PERSON, _WORKSPACE])
    texts = {p: p.read_text() for p in out.rglob("*.json")}
    for path, text in texts.items():
        assert upstream_ids(text) == [], path
        for value in (_SHARED, "Field_note_2", "Field%20note%202", _Workspace.cursor, _PERSON):
            assert value not in text, path
    manifest = json.loads((out / "manifest.json").read_text())
    truth = manifest["expect"]["person_listing"]
    shared = truth["invariant"]["item"]
    assert NEUTRAL.fullmatch(shared) and all(shared in ids for ids in truth["opens"].values())
    opened = {person: _calls(out / "persons" / person / "e0")[-1][1]["id"] for person in ("a", "b")}
    assert opened == {"a": shared, "b": shared}
    cursors = {
        person: _calls(out / "persons" / person / "e0")[1][1]["data"]["start_cursor"]
        for person in ("a", "b")
    }
    assert cursors["a"] == cursors["b"] and NEUTRAL.fullmatch(cursors["a"])
    assert truth["revoked"]["item"] == _calls(out / "persons" / "a" / "e1")[-1][1]["id"]
    # The written set loads, and each person's walk lists that person's ground truth.
    loaded = load_fixtures(out, sha256=fixtures_digest(out))
    deadline = asyncio.get_running_loop().time() + 30
    for person in ("a", "b"):
        caller = loaded.persons[person]["e0"].caller()
        reader = mcp_reader(mapping, caller, items=[], scope=manifest["scope"])
        pages = reader.list_since(None, full=True, deadline=deadline)
        assert sorted([item.id async for page in pages for item in page.items]) == sorted(
            truth["opens"][person]
        )


async def test_a_listing_past_the_pages_a_call_reads_is_recorded_whole(tmp_path: Path) -> None:
    """Fails when a person's recording stops at the pages one listing call reads, which
    the harness's walk goes on from: the neutralized set would then fail `fixture_miss`,
    and the cut page's cursor, which no call carries, would stay upstream. The proof is
    enumeration incomplete: a call that goes on from a checkpoint names only the rest of
    the listing, so no walk ends complete."""
    raw, mapping = await _record_people(tmp_path, pages_per_call=1)
    first = {"data": {"collection_id": _Workspace.scope, "page_size": 2}}
    second = {"data": {**first["data"], "start_cursor": _Workspace.cursor}}
    for person in ("a", "b"):
        assert _calls(raw / "persons" / person / "e0")[:2] == [
            ("query-collection", first),
            ("query-collection", second),
        ]
    out = tmp_path / "set"
    await neutralize(mapping, raw, out, scope=_Workspace.scope, names=[_WORKSPACE])
    pair = tmp_path / "pair"
    pair.mkdir()
    spec = {
        "mapping": _mapping_document(pages_per_call=1),
        "scope": json.loads((out / "manifest.json").read_text())["scope"],
        "words": ["person_listing"],
    }
    (pair / "spec.json").write_text(json.dumps(spec))
    result = await qualified(subject(pair, fixtures=out))
    assert outcome(result, "person_listing") == ("proven", "")
    (found,) = (r for r in result.results if r.word == "person_listing")
    assert found.enumeration_complete is False


def _filled(out: Path, sizes: list[int]) -> str:
    """Fixtures of no top-level epoch, with one file of each of `sizes` bytes beside the
    manifest, whose text it answers; a file's bytes are sparse, so a large one costs no
    disk."""
    (out / "notes").mkdir(parents=True)
    manifest = json.dumps({"version": 1, "transport": "mcp", "epochs": [], "expect": {}})
    (out / "manifest.json").write_text(manifest)
    for n, size in enumerate(sizes):
        with (out / "notes" / f"{n:04d}.txt").open("wb") as file:
            file.truncate(size)
    return manifest


def _room(raw: Path) -> int:
    """The other files fixtures hold at most beside the ones neutralizing `raw` writes:
    each person epoch's files and the manifest."""
    return FIXTURE_FILES_MAX - len(list((raw / "persons").rglob("*.json"))) - 1


@pytest.mark.parametrize(
    ("bound", "says"),
    [
        ("files", "files; fixtures hold"),
        ("file_bytes", "the most a fixture holds"),
        ("bytes", "bytes; fixtures hold"),
    ],
)
async def test_neutralizing_past_the_bounds_of_the_fixtures_writes_nothing(
    tmp_path: Path, bound: str, says: str
) -> None:
    """Fails when the person tree is written into fixtures it takes past the files or
    bytes the loader reads, counted with what they already hold: the loader would refuse
    the directory and fail every word the profile claims."""
    raw, mapping = await _record_people(tmp_path)
    sizes = {
        "files": [1] * (_room(raw) + 1),
        "file_bytes": [FIXTURE_FILE_BYTES_MAX + 1],
        "bytes": [FIXTURE_FILE_BYTES_MAX] * (FIXTURE_BYTES_MAX // FIXTURE_FILE_BYTES_MAX),
    }[bound]
    out = tmp_path / "set"
    manifest = _filled(out, sizes)
    before = sorted(out.rglob("*"))
    with pytest.raises(Refused, match=says):
        await neutralize(mapping, raw, out, scope=_Workspace.scope)
    assert sorted(out.rglob("*")) == before and (out / "manifest.json").read_text() == manifest


async def test_neutralizing_up_to_the_bounds_of_the_fixtures_writes_a_set_that_loads(
    tmp_path: Path,
) -> None:
    """Fails when the recorder counts the files of fixtures otherwise than the loader does,
    and refuses a set it would read."""
    raw, mapping = await _record_people(tmp_path)
    out = tmp_path / "set"
    _filled(out, [1] * _room(raw))
    await neutralize(mapping, raw, out, scope=_Workspace.scope)
    assert len([path for path in out.rglob("*") if path.is_file()]) == FIXTURE_FILES_MAX
    assert set(load_fixtures(out, sha256=fixtures_digest(out)).persons) == {"a", "b"}


def test_neutralizing_into_fixtures_of_another_transport_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the person tree is written beside a manifest of HTTP exchanges, which
    the loader would read it as and refuse, failing every word the profile claims."""
    raw, _ = asyncio.run(_record_people(tmp_path))
    out = tmp_path / "set"
    out.mkdir()
    manifest = {"version": 1, "transport": "http", "scope": "", "epochs": ["e0"]}
    (out / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(SystemExit) as exited:
        main(
            [
                *("--neutralize", str(raw), "--mapping", str(_EXAMPLE / "mapping.json")),
                *("--scope", _Workspace.scope, "--out", str(out)),
            ]
        )
    assert exited.value.code == 2 and "transport other than mcp" in capsys.readouterr().err
    assert [path.name for path in out.iterdir()] == ["manifest.json"]
    assert json.loads((out / "manifest.json").read_text()) == manifest


async def test_neutralizing_writes_nothing_while_an_id_the_map_does_not_reach_remains(
    tmp_path: Path,
) -> None:
    raw, mapping = await _record_people(tmp_path)
    opened = raw / "persons" / "b" / "e0" / "0003.json"
    call = json.loads(opened.read_text())
    call["arguments"]["id"] = "Field note 9"  # no listing and no ground truth names it
    opened.write_text(json.dumps(call))
    with pytest.raises(Refused, match="still holds an upstream id"):
        await neutralize(mapping, raw, tmp_path / "set", scope=_Workspace.scope)
    assert not (tmp_path / "set").exists()


async def test_neutralizing_keeps_a_person_name_that_holds_a_replaced_value(
    tmp_path: Path,
) -> None:
    """Fails when a person's name in the ground truth is rewritten as a value it holds,
    here a `--name` equal to it: the manifest's persons would no longer be the tree's
    directories or names a person may have, and the loader would refuse the set."""
    raw, mapping = await _record_people(tmp_path)
    (raw / "persons" / "b").rename(raw / "persons" / "acme")
    (raw / "ground_truth.json").write_text(json.dumps(_TRUTH).replace('"b"', '"acme"'))
    out = tmp_path / "set"
    await neutralize(mapping, raw, out, scope=_Workspace.scope, names=["acme"])
    loaded = load_fixtures(out, sha256=fixtures_digest(out))
    truth = loaded.manifest.expect.person_listing
    assert truth is not None and set(loaded.persons) == set(truth.opens) == {"a", "acme"}
    assert (truth.exposed.by, truth.invariant.persons) == ("acme", ("a", "acme"))


def _truth_breaking_revoked(raw: Path) -> None:
    broken = {**_TRUTH, "revoked": {"person": "a", "item": _P1}}
    (raw / "ground_truth.json").write_text(json.dumps(broken))


_UNREADABLE_RAW: dict[str, tuple[Callable[[Path], object], str]] = {
    "truth_not_json": (lambda raw: (raw / "ground_truth.json").write_text("{"), "rule shape"),
    "truth_breaks_a_rule": (_truth_breaking_revoked, "rule revoked"),
    "epoch_without_tools": (
        lambda raw: (raw / "persons" / "b" / "e0" / "tools.json").unlink(),
        "holds no tools.json",
    ),
    "person_not_in_truth": (
        lambda raw: (raw / "persons" / "b").rename(raw / "persons" / "c"),
        "are not those of the ground truth",
    ),
    "call_not_json": (
        lambda raw: (raw / "persons" / "b" / "e0" / "0001.json").write_text("{"),
        "does not replay its listing",
    ),
}


@pytest.mark.parametrize("case", sorted(_UNREADABLE_RAW))
async def test_neutralizing_refuses_a_raw_tree_it_cannot_read(tmp_path: Path, case: str) -> None:
    """Fails when an edited ground truth or an incomplete raw tree ends in a traceback, or
    a ground truth that breaks a rule, or names other persons than the tree, is written
    for the fixtures loader to refuse later."""
    raw, mapping = await _record_people(tmp_path)
    broken, says = _UNREADABLE_RAW[case]
    broken(raw)
    with pytest.raises(Refused, match=says):
        await neutralize(mapping, raw, tmp_path / "set", scope=_Workspace.scope)
    assert not (tmp_path / "set").exists()
