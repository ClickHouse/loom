"""An issue thread read through a mapping's `thread` block: the record the mapped reader
sends, what a mapping with one may name, and how a turn counts a record against a server
that does or does not compose one."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from loom_source_worker import issue_thread
from loom_source_worker.mapping import definition_digest, load
from loom_source_worker.mapping_budget import MappingRefused
from loom_source_worker.readers.mapped import MappedReader
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.sync_types import ReaderError, ToolDefinition, ToolResult
from test_sync_engine import _NO_COUNTS, _ok, _Server, _turn, _Upstream

_TOOLS = {
    name: ToolDefinition(name, {"type": "object"}, {"type": "object"}, True)
    for name in ("list", "get", "comments", "history")
}
_NOW = datetime(2026, 3, 5, 12, tzinfo=UTC)
_ISSUE = {
    "key": "ENG-7",
    "url": "https://issues.example.test/ENG-7",
    "fields": {
        "summary": "Export fails on large tables",
        "description": "The export stops at ten thousand rows.",
        "status": "In Progress",
        "project": "Data",
        "labels": ["export", "bug"],
        "created": "2026-03-01T10:00:00+01:00",
        "reporter": {"name": "Ana Example", "email": "Ana@Example.com"},
    },
}
_COMMENTS = {
    "values": [
        {
            "who": {"name": "Ben Example", "email": "ben@example.com"},
            "created": "2026-03-02T10:00:00Z",
            "body": "Reproduced with twelve thousand rows.",
            "url": "https://issues.example.test/ENG-7#c1",
        }
    ]
}
_HISTORY = {
    "values": [
        {
            "id": "h1",
            "field": "status",
            "from": "Open",
            "to": "In Progress",
            "who": {"name": "Ben Example", "bot": False},
            "at": "2026-03-02T11:00:00Z",
        },
        # A field the spec does not name: it never leaves the worker.
        {"id": "h2", "field": "rank", "from": 1, "to": 2, "at": "2026-03-02T11:01:00Z"},
        {
            "id": "h3",
            "field": "assignee",
            "to": "Cy Example",
            "who": {"name": "triage", "bot": True},
            "at": "2026-03-02T12:00:00+02:00",
        },
    ]
}


class _Issues:
    """A scripted server: one listed issue, its fetch, and its comments and history as
    two follow-ups. `calls` holds the tool of each call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answers = {
            "get": copy.deepcopy(_ISSUE),
            "comments": copy.deepcopy(_COMMENTS),
            "history": copy.deepcopy(_HISTORY),
        }

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return list(_TOOLS.values())

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self.calls.append(name)
        if name == "list":
            listed = {"id": "ENG-7", "rev": "r1", "edited": "2026-03-02T12:00:00Z"}
            return ToolResult({"items": [listed]}, [], False)
        return ToolResult(copy.deepcopy(self.answers[name]), [], False)


def _call(tool: str) -> dict[str, Any]:
    return {
        "tool": tool,
        "definition_sha256": definition_digest(_TOOLS[tool]),
        "arguments": {"key": {"$value": "document_id"}},
    }


def _thread() -> dict[str, Any]:
    return {
        "shape": "issue_thread",
        "number_path": "$.key",
        "title_path": "$.fields.summary",
        "body_path": "$.fields.description",
        "state_path": "$.fields.status",
        "labels_path": "$.fields.labels[*]",
        "container_path": "$.fields.project",
        "author": {"name_path": "$.fields.reporter.name", "email_path": "$.fields.reporter.email"},
        "opened_path": "$.fields.created",
        "url_path": "$.url",
        "comments": {
            "items_path": "$.follow_ups.comments.values[*]",
            "author": {"name_path": "$.who.name", "email_path": "$.who.email"},
            "created_path": "$.created",
            "body_path": "$.body",
            "url_path": "$.url",
        },
        "events": {
            "items_path": "$.follow_ups.history.values[*]",
            "field_path": "$.field",
            "from_path": "$.from",
            "to_path": "$.to",
            "actor": {"name_path": "$.who.name", "non_human_path": "$.who.bot"},
            "at_path": "$.at",
            "id_path": "$.id",
        },
    }


def _raw() -> dict[str, Any]:
    return {
        "version": 2,
        "link_origins": ["https://issues.example.test"],
        "limits": {"max_result_bytes": 100_000, "max_text_bytes": 10_000, "max_pages_per_turn": 8},
        "fetch": {
            **_call("get"),
            "result": "structured",
            "id_path": "$.key",
            "follow_ups": [
                {"name": "comments", "call": _call("comments")},
                {"name": "history", "call": _call("history")},
            ],
            "thread": _thread(),
        },
        "list": {
            "tool": "list",
            "definition_sha256": definition_digest(_TOOLS["list"]),
            "arguments": {},
            "result": "structured",
            "items_path": "$.items",
            "id_path": "$.id",
            "revision_path": "$.rev",
            "modified_path": "$.edited",
            "complete": True,
            "changed_since": False,
        },
        "removed": {"mode": "none"},
    }


def _reader(upstream: _Issues, raw: dict[str, Any]) -> MappedReader:
    return mcp_reader(
        load(json.dumps(raw).encode()), upstream, items=[], scope="", now=lambda: _NOW
    )


async def _fetched(
    upstream: _Issues, raw: dict[str, Any] | None = None, *, listed: bool = False
) -> Any:
    """The record the reader sends for the issue, and its document: after a listing
    with `listed`."""
    deadline = asyncio.get_running_loop().time() + 30
    reader = _reader(upstream, raw or _raw())
    if listed:
        _ = [page async for page in reader.list_since(None, full=True, deadline=deadline)]
    document = await reader.fetch("ENG-7", deadline=deadline)
    return json.loads(document.text), document


async def test_the_reader_sends_the_record_its_thread_paths_read() -> None:
    """Fails when the record misses a value its paths name, reads a follow-up's result
    other than at `follow_ups.<name>`, sends a change to a field the spec does not name,
    writes a time other than in UTC, or leaves the record's media type."""
    upstream = _Issues()

    record, document = await _fetched(upstream)

    assert upstream.calls == ["get", "comments", "history"]
    assert document.mime_type == issue_thread.MEDIA_TYPE and document.title == ""
    assert document.text == issue_thread.text_of(record)
    assert record == {
        "number": "ENG-7",
        "title": "Export fails on large tables",
        "container": "Data",
        "state": "In Progress",
        "labels": ["export", "bug"],
        "author": issue_thread.person("Ana Example", "Ana@Example.com", False),
        "opened_at": "2026-03-01T09:00:00+00:00",
        "url": "https://issues.example.test/ENG-7",
        "body": "The export stops at ten thousand rows.",
        "comments": [
            {
                "author": issue_thread.person("Ben Example", "ben@example.com", False),
                "created_at": "2026-03-02T10:00:00+00:00",
                "url": "https://issues.example.test/ENG-7#c1",
                "body": "Reproduced with twelve thousand rows.",
                "hidden": False,
            }
        ],
        "events": [
            {
                "field": "status",
                "from": "Open",
                "to": "In Progress",
                "actor": issue_thread.person("Ben Example", "", False),
                "at": "2026-03-02T11:00:00+00:00",
                "url": "",
                "id": "h1",
            },
            {
                "field": "assignee",
                "from": "",
                "to": "Cy Example",
                "actor": issue_thread.person("triage", "", True),
                "at": "2026-03-02T10:00:00+00:00",
                "url": "",
                "id": "h3",
            },
        ],
    }


async def test_the_spec_names_the_fields_whose_changes_leave() -> None:
    """Fails when `event_fields` does not replace the default fields, or when a change to
    a field it leaves out is read further, so a malformed one refuses the issue."""
    raw = _raw()
    raw["fetch"]["thread"]["event_fields"] = ["rank"]
    upstream = _Issues()
    upstream.answers["history"]["values"][0]["at"] = "not a time"

    record, _ = await _fetched(upstream, raw)

    assert [(e["field"], e["from"], e["to"]) for e in record["events"]] == [("rank", "1", "2")]


@pytest.mark.parametrize(
    ("where", "key"),
    [
        ("get", "summary"),
        ("get", "created"),
        ("comments", "created"),
        ("history", "at"),
        ("history", "field"),
    ],
)
async def test_a_value_the_record_needs_that_is_missing_refuses_the_issue(
    where: str, key: str
) -> None:
    """Fails when an issue without its title, opening, a comment's time or a change's
    field or time is sent, or refused other than `shape_record_incomplete`."""
    upstream = _Issues()
    answer = upstream.answers[where]
    del (answer["fields"] if where == "get" else answer["values"][0])[key]

    with pytest.raises(ReaderError, match="^shape_record_incomplete$"):
        await _fetched(upstream)


async def test_an_issue_without_an_opening_path_opens_when_it_was_listed_as_changed() -> None:
    """Fails when a record whose spec names no opening path is refused while the document
    has a time of its own."""
    raw = _raw()
    del raw["fetch"]["thread"]["opened_path"]

    record, _ = await _fetched(_Issues(), raw, listed=True)

    assert record["opened_at"] == "2026-03-02T12:00:00+00:00"


@pytest.mark.parametrize(
    "url", ["https://elsewhere.example.com/c1", "https://issues.example.test/ENG-7\\c1"]
)
async def test_a_link_off_the_mapping_s_origins_or_the_put_s_rule_is_not_sent(url: str) -> None:
    """Fails when the record carries a link the mapping may not send, or one on its
    origins the put's link rule refuses, such as one with a backslash, for which the
    server's format would refuse the whole issue."""
    upstream = _Issues()
    upstream.answers["comments"]["values"][0]["url"] = url

    record, _ = await _fetched(upstream)

    assert record["comments"][0]["url"] == ""
    assert record["url"] == "https://issues.example.test/ENG-7"


async def test_a_number_or_a_boolean_where_text_is_read_is_sent_as_its_json() -> None:
    """Fails when a kept change whose value is a number or a boolean refuses its issue,
    or is sent other than as the text JSON writes it."""
    raw = _raw()
    raw["fetch"]["thread"]["event_fields"] = ["estimate", "flagged"]
    upstream = _Issues()
    upstream.answers["history"]["values"] = [
        {"id": 7, "field": "estimate", "from": 2, "to": 3.5, "at": "2026-03-02T11:00:00Z"},
        {"id": "h2", "field": "flagged", "from": False, "to": True, "at": "2026-03-02T11:01:00Z"},
    ]

    record, _ = await _fetched(upstream, raw)

    assert [(e["id"], e["from"], e["to"]) for e in record["events"]] == [
        ("7", "2", "3.5"),
        ("h2", "false", "true"),
    ]


def _refusal(raw: dict[str, Any]) -> Exception:
    with pytest.raises(ValueError) as refused:
        load(json.dumps(raw).encode())
    return refused.value


@pytest.mark.parametrize(
    ("case", "named"),
    [
        ("no title path", "fetch.thread.issue_thread.title_path"),
        ("no shape", "discriminator 'shape'"),
        ("another shape", "Input tag 'issue'"),
        ("a text path", "reads its text through its thread block"),
        ("a field profile", "reads no field profile"),
        ("an unknown key", "fetch.thread.issue_thread.comments.follow_up"),
        ("33 event fields", "fetch.thread.issue_thread.event_fields"),
        ("an empty event field", "fetch.thread.issue_thread.event_fields.0"),
        ("a text result", "a text result has no paths"),
    ],
)
def test_a_thread_block_out_of_its_format_is_refused(case: str, named: str) -> None:
    """Fails when a mapping loads with a thread block that lacks a path the record
    needs, names another shape or an unknown key, or with a fetch that also names a text
    path, a field profile or a text result, or when the refusal does not name why."""
    raw = _raw()
    load(json.dumps(raw).encode())
    fetch, thread = raw["fetch"], raw["fetch"]["thread"]
    if case == "no title path":
        del thread["title_path"]
    elif case == "no shape":
        del thread["shape"]
    elif case == "another shape":
        thread["shape"] = "issue"
    elif case == "a text path":
        fetch["text_path"] = "$.fields.description"
    elif case == "a field profile":
        raw["fields"] = {"keep": ["key", "fields.summary"]}
    elif case == "an unknown key":
        thread["comments"]["follow_up"] = "comments"
    elif case == "33 event fields":
        thread["event_fields"] = [f"f{n}" for n in range(33)]
    elif case == "an empty event field":
        thread["event_fields"] = [""]
    else:
        fetch["result"] = "text"
        del fetch["id_path"]

    refused = _refusal(raw)

    assert not isinstance(refused, MappingRefused) and named in str(refused)


@pytest.mark.parametrize(
    "where",
    ["title_path", "body_path", "author.email_path", "comments.body_path", "events.at_path"],
)
def test_only_a_thread_s_lists_read_through_a_star(where: str) -> None:
    """Fails when a path of one value in a thread block reads through `[*]`, which the
    labels and the lists of comments and changes do."""
    raw = _raw()
    owner = raw["fetch"]["thread"]
    *keys, last = where.split(".")
    for key in keys:
        owner = owner[key]
    owner[last] = "$.values[*].text"

    refused = _refusal(raw)

    assert isinstance(refused, MappingRefused) and refused.rule == "expressions"
    assert refused.where == f"fetch.thread.{where}"


def test_a_thread_reads_at_most_the_follow_ups_a_fetch_may_make() -> None:
    """Fails when a fetch of an issue thread may make more follow-ups than any fetch."""
    raw = _raw()
    raw["fetch"]["follow_ups"] = [{"name": f"f{n}", "call": _call("comments")} for n in range(17)]

    refused = _refusal(raw)

    assert isinstance(refused, MappingRefused) and refused.where == "fetch.follow_ups"


def _thread_turn(features: list[str] | None) -> tuple[_Server, _Upstream]:
    """A turn's server, which lists `features`, and a reader of two issue threads."""
    record = json.dumps({"title": "Export fails", "opened_at": "2026-03-01T09:00:00+00:00"})
    upstream = _Upstream({"a": record, "b": record})
    upstream.mime_type = issue_thread.MEDIA_TYPE
    server = _Server()
    server.features = features
    return server, upstream


async def test_a_server_that_composes_no_record_is_sent_none() -> None:
    """Fails when a record is put to a server whose claim does not list
    `issue_thread_put`, or counted other than `withheld_n1`."""
    server, upstream = _thread_turn(None)

    report = await _turn(server, upstream)

    assert server.uploaded() == []
    assert report.counts == {**_NO_COUNTS, "listed": 2, "withheld_n1": 2}


async def test_a_server_that_composes_a_record_is_sent_it_under_its_media_type() -> None:
    """Fails when a record is not put under its media type to a server that lists
    `issue_thread_put`, or a refusal of its format is counted other than one failed
    document under `invalid_format`."""
    server, upstream = _thread_turn([issue_thread.FEATURE])
    server.scripted["put"] = [_ok({"status": "invalid_format", "reason": "title"})]

    report = await _turn(server, upstream)

    assert [put["mime_type"] for put in server.sent("put")] == [issue_thread.MEDIA_TYPE] * 2
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 1, "failed": 1}
    assert report.failed_reasons == {issue_thread.INVALID_FORMAT: 1}


@pytest.mark.parametrize("code", ["shape_record_incomplete", "shape_column_invalid"])
@pytest.mark.parametrize("composes", [True, False])
async def test_a_record_the_reader_could_not_build_fails_only_where_it_is_read(
    code: str, composes: bool
) -> None:
    """Fails when a record the reader could not build is counted `failed` by a server
    that composes no record and so reads no such reason, or anything else by one that
    composes them."""
    server, upstream = _thread_turn([issue_thread.FEATURE] if composes else None)
    upstream.fails["a"] = code

    report = await _turn(server, upstream)

    if composes:
        assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 1, "failed": 1}
        assert report.failed_reasons == {code: 1}
    else:
        assert report.counts == {**_NO_COUNTS, "listed": 2, "withheld_n1": 2}
        assert report.failed_reasons == {}
