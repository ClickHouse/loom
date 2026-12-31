"""An email thread read through a mapping's or a table profile's `thread` block: the
record each reader sends, what a block may name, and how a turn sends a thread only to a
server that composes one and only from a mailbox its claim names admitted."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker import email_thread, issue_thread, sync
from loom_source_worker._syntax import ProfileRefused
from loom_source_worker.mapping import definition_digest, load
from loom_source_worker.mapping_budget import MappingRefused
from loom_source_worker.readers.mapped import MappedReader
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.readers.table import TableSource
from loom_source_worker.service_backend import parse_profile
from loom_source_worker.sync_types import (
    ReaderError,
    ReadsMailboxes,
    ReadsThreads,
    ToolDefinition,
    ToolResult,
)
from table_fakes import START_MS, Row, Table, document, secret
from test_sync_engine import _NO_COUNTS, _ok, _Server, _turn, _Upstream
from test_table_reader import _pages, _refused, _soon

_TOOLS = {
    name: ToolDefinition(name, {"type": "object"}, {"type": "object"}, True)
    for name in ("list", "get", "messages")
}
_NOW = datetime(2026, 3, 5, 12, tzinfo=UTC)
HELP, SALES = "help@example.com", "sales@example.com"
_CONVERSATION = {"id": "conv-1", "box": "Help@Example.com"}
_MESSAGES = {
    "values": [
        {
            "id": "<m0@example.com>",
            "subject": "Launch plan",
            "from": {"name": "Ana Example", "address": "Ana@Example.com"},
            "to": [{"name": "Help desk", "address": HELP}],
            "at": "2026-03-01T10:00:00+01:00",
            "link": "https://mail.example.test/m/0",
            "text": "Shall we launch on Monday?",
            "headers": [
                {"name": "Received", "value": "from relay.example.test"},
                {"name": "Auto-Submitted", "value": "no"},
            ],
            "type": "text/plain",
            "files": [{"name": "plan.pdf", "size": 2048}],
        },
        {
            "id": "<m1@example.com>",
            "parent": "<m0@example.com>",
            "refs": ["<m0@example.com>"],
            "subject": "Re: Launch plan",
            "from": {"name": "Ben Example", "address": "ben@example.com"},
            "cc": [{"address": "ana@example.com"}],
            "at": "2026-03-01T10:05:00Z",
            "text": "Monday works.",
            "headers": {"Precedence": "list", "X-Mailer": "client"},
            "locked": True,
        },
    ]
}


class _Mail:
    """A scripted server: one listed conversation, its fetch, and its messages as a
    follow-up."""

    def __init__(self) -> None:
        self.answers = {"get": copy.deepcopy(_CONVERSATION), "messages": copy.deepcopy(_MESSAGES)}

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return list(_TOOLS.values())

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if name == "list":
            listed = {"id": "conv-1", "rev": "r1", "edited": "2026-03-02T12:00:00Z"}
            return ToolResult({"items": [listed]}, [], False)
        return ToolResult(copy.deepcopy(self.answers[name]), [], False)


def _call(tool: str) -> dict[str, Any]:
    return {
        "tool": tool,
        "definition_sha256": definition_digest(_TOOLS[tool]),
        "arguments": {"key": {"$value": "document_id"}},
    }


def _thread() -> dict[str, Any]:
    person = {"name_path": "$.name", "email_path": "$.address"}
    return {
        "shape": "email_thread",
        "mailbox_path": "$.box",
        "conversation_id_path": "$.id",
        "messages": {
            "items_path": "$.follow_ups.messages.values[*]",
            "message_id_path": "$.id",
            "in_reply_to_path": "$.parent",
            "references_path": "$.refs[*]",
            "subject_path": "$.subject",
            "sender": {"name_path": "$.from.name", "email_path": "$.from.address"},
            "to": {"items_path": "$.to[*]", **person},
            "cc": {"items_path": "$.cc[*]", **person},
            "sent_path": "$.at",
            "url_path": "$.link",
            "body_path": "$.text",
            "headers_path": "$.headers",
            "content_type_path": "$.type",
            "encrypted_path": "$.locked",
            "attachments": {
                "items_path": "$.files[*]",
                "name_path": "$.name",
                "bytes_path": "$.size",
            },
        },
    }


def _raw() -> dict[str, Any]:
    return {
        "version": 2,
        "link_origins": ["https://mail.example.test"],
        "limits": {"max_result_bytes": 100_000, "max_text_bytes": 10_000, "max_pages_per_turn": 8},
        "fetch": {
            **_call("get"),
            "result": "structured",
            "id_path": "$.id",
            "follow_ups": [{"name": "messages", "call": _call("messages")}],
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


def _reader(upstream: _Mail, raw: dict[str, Any]) -> MappedReader:
    return mcp_reader(
        load(json.dumps(raw).encode()), upstream, items=[], scope="", now=lambda: _NOW
    )


async def _fetched(upstream: _Mail, raw: dict[str, Any] | None = None) -> Any:
    deadline = asyncio.get_running_loop().time() + 30
    document = await _reader(upstream, raw or _raw()).fetch("conv-1", deadline=deadline)
    return json.loads(document.text), document


async def test_the_reader_sends_the_record_its_thread_paths_read() -> None:
    """Fails when the record misses a value its paths name, keeps a header that marks no
    automated mail, writes a time other than in UTC, names its mailbox other than
    lower-cased, or leaves the record's media type."""
    record, document = await _fetched(_Mail())

    assert document.mime_type == email_thread.MEDIA_TYPE and document.title == ""
    assert document.text == email_thread.text_of(record)
    assert document.mailbox == HELP
    assert record == {
        "mailbox": HELP,
        "conversation_id": "conv-1",
        "messages": [
            {
                "message_id": "<m0@example.com>",
                "in_reply_to": "",
                "references": [],
                "subject": "Launch plan",
                "sender": email_thread.person("Ana Example", "Ana@Example.com"),
                "to": [email_thread.person("Help desk", HELP)],
                "cc": [],
                "sent_at": "2026-03-01T09:00:00+00:00",
                "url": "https://mail.example.test/m/0",
                "body_text": "Shall we launch on Monday?",
                "headers": {"auto-submitted": "no"},
                "content_type": "text/plain",
                "encrypted": False,
                "attachments": [{"name": "plan.pdf", "bytes": 2048}],
            },
            {
                "message_id": "<m1@example.com>",
                "in_reply_to": "<m0@example.com>",
                "references": ["<m0@example.com>"],
                "subject": "Re: Launch plan",
                "sender": email_thread.person("Ben Example", "ben@example.com"),
                "to": [],
                "cc": [email_thread.person("", "ana@example.com")],
                "sent_at": "2026-03-01T10:05:00+00:00",
                "url": "",
                "body_text": "Monday works.",
                "headers": {"precedence": "list"},
                "content_type": "",
                "encrypted": True,
                "attachments": [],
            },
        ],
    }


async def test_a_named_mailbox_is_the_thread_s_mailbox() -> None:
    raw = _raw()
    thread = raw["fetch"]["thread"]
    del thread["mailbox_path"]
    thread["mailbox"] = SALES

    record, document = await _fetched(_Mail(), raw)

    assert (record["mailbox"], document.mailbox) == (SALES, SALES)


@pytest.mark.parametrize(
    ("where", "change"),
    [
        ("get", {"box": None}),
        ("messages", {"values": []}),
        ("message", {"id": None}),
        ("message", {"at": None}),
    ],
)
async def test_a_value_the_record_needs_that_is_missing_refuses_the_thread(
    where: str, change: dict[str, Any]
) -> None:
    """Fails when a thread with no mailbox or no message, or a message with no id or no
    time, is sent, or refused other than `shape_record_incomplete`."""
    upstream = _Mail()
    answer = (
        upstream.answers["messages"]["values"][0] if where == "message" else upstream.answers[where]
    )
    answer.update(change)

    with pytest.raises(ReaderError, match="^shape_record_incomplete$"):
        await _fetched(upstream)


async def test_an_attachment_size_that_is_no_whole_number_refuses_the_thread() -> None:
    upstream = _Mail()
    upstream.answers["messages"]["values"][0]["files"][0]["size"] = "2 KB"

    with pytest.raises(ReaderError, match="^protocol$"):
        await _fetched(upstream)


def _refusal(raw: dict[str, Any]) -> Exception:
    with pytest.raises(ValueError) as refused:
        load(json.dumps(raw).encode())
    return refused.value


@pytest.mark.parametrize(
    ("case", "named"),
    [
        ("no messages", "fetch.thread.email_thread.messages"),
        ("no sent path", "fetch.thread.email_thread.messages.sent_path"),
        ("both mailboxes", "names its mailbox or its mailbox path"),
        ("no mailbox", "names its mailbox or its mailbox path"),
        ("an upper-case mailbox", "written lower-cased"),
        ("an issue thread's key", "fetch.thread.email_thread.title_path"),
    ],
)
def test_an_email_thread_block_out_of_its_format_is_refused(case: str, named: str) -> None:
    """Fails when a mapping loads with an email thread block that lacks its messages or a
    path a message needs, names its mailbox twice or not at all, or names a key of the
    other shape, or when the refusal does not name why."""
    raw = _raw()
    load(json.dumps(raw).encode())
    thread = raw["fetch"]["thread"]
    if case == "no messages":
        del thread["messages"]
    elif case == "no sent path":
        del thread["messages"]["sent_path"]
    elif case == "both mailboxes":
        thread["mailbox"] = HELP
    elif case == "no mailbox":
        del thread["mailbox_path"]
    elif case == "an upper-case mailbox":
        del thread["mailbox_path"]
        thread["mailbox"] = "Help@example.com"
    else:
        thread["title_path"] = "$.subject"

    refused = _refusal(raw)

    assert not isinstance(refused, MappingRefused) and named in str(refused)


@pytest.mark.parametrize(
    "where",
    ["mailbox_path", "messages.sent_path", "messages.sender.email_path", "messages.to.name_path"],
)
def test_only_an_email_thread_s_lists_read_through_a_star(where: str) -> None:
    """Fails when a path of one value in an email thread block reads through `[*]`,
    which its lists of messages, references, recipients and attachments do."""
    raw = _raw()
    owner = raw["fetch"]["thread"]
    *keys, last = where.split(".")
    for key in keys:
        owner = owner[key]
    owner[last] = "$.values[*].text"

    refused = _refusal(raw)

    assert isinstance(refused, MappingRefused) and refused.rule == "expressions"
    assert refused.where == f"fetch.thread.{where}"


# ---- a table profile ----

_MESSAGES_COLUMN = [
    {
        "message_id": "<m0@example.com>",
        "subject": "Launch plan",
        "sender": email_thread.person("Ana Example", "ana@example.com"),
        "sent_at": "2026-03-01T09:00:00+00:00",
        "body_text": "Shall we launch on Monday?",
        "headers": {"Received": "from relay.example.test", "X-Autoreply": "yes"},
    }
]


@pytest.fixture
def password(tmp_path: Path) -> Path:
    return secret(tmp_path / "password", "first-password")


def _threads(password: Path, **thread: Any) -> dict[str, Any]:
    """A profile of email threads: the body column holds each row's messages."""
    block = {"shape": "email_thread", "mailbox": "mailbox", "conversation_id": "conversation"}
    return document(password, thread={**block, **thread})


def _row(body: str | None = None, **thread: Any) -> Row:
    columns = {"mailbox": "Help@Example.com", "conversation_id": "conv-1"}
    return Row(
        "row-1",
        START_MS + 1000,
        body=json.dumps(_MESSAGES_COLUMN) if body is None else body,
        title="",
        thread={**columns, **thread},
    )


async def _table_fetch(table: Table, raw: dict[str, Any]) -> Any:
    reader = table.reader(parse_profile(json.dumps(raw).encode()))
    await _pages(reader)
    return await reader.fetch("row-1", deadline=_soon())


async def test_a_row_is_sent_as_the_record_its_columns_hold(password: Path) -> None:
    """Fails when a row of a profile of email threads is sent other than as the record of
    its mailbox, conversation and messages columns, under the record's media type, or
    with a header that marks no automated mail."""
    sent = await _table_fetch(Table([_row()]), _threads(password))

    assert (sent.mime_type, sent.title, sent.mailbox) == (email_thread.MEDIA_TYPE, "", HELP)
    record = json.loads(sent.text)
    assert sent.text == email_thread.text_of(record)
    assert record == {
        "mailbox": HELP,
        "conversation_id": "conv-1",
        "messages": [{**_MESSAGES_COLUMN[0], "headers": {"x-autoreply": "yes"}}],
    }


@pytest.mark.parametrize(
    ("body", "thread", "code"),
    [
        ("not json", {}, "shape_column_invalid"),
        ('{"message_id": "m0"}', {}, "shape_column_invalid"),
        ("[1]", {}, "shape_column_invalid"),
        ("[]", {}, "shape_record_incomplete"),
        (None, {"mailbox": " "}, "shape_record_incomplete"),
    ],
)
async def test_a_row_whose_columns_the_record_cannot_take_is_refused(
    password: Path, body: str | None, thread: dict[str, Any], code: str
) -> None:
    """Fails when a row whose messages are no JSON array of objects, or that names no
    message or no mailbox, is sent, or refused other than as that row's defect."""
    table = Table([_row(body, **thread)])
    reader = table.reader(parse_profile(json.dumps(_threads(password)).encode()))
    await _pages(reader)

    assert await _refused(reader.fetch("row-1", deadline=_soon())) == code


def test_a_profile_of_email_threads_names_its_mailbox_column(password: Path) -> None:
    """Fails when a profile of email threads loads without a mailbox or body column, or
    with a key of the other shape."""
    raw = _threads(password)
    TableSource(parse_profile(json.dumps(raw).encode()))
    TableSource(parse_profile(json.dumps(_threads(password, conversation_id=None)).encode()))
    columns = {name: column for name, column in raw["columns"].items() if name != "body"}
    with pytest.raises(ProfileRefused) as refused:
        TableSource(parse_profile(json.dumps({**raw, "columns": columns}).encode()))
    assert refused.value.code == "shape_columns_missing"
    block = raw["thread"]
    for wrong, named in (
        ({k: v for k, v in block.items() if k != "mailbox"}, "thread.email_thread.mailbox"),
        ({**block, "comments": "comments_json"}, "thread.email_thread.comments"),
    ):
        with pytest.raises(ValueError) as error:
            TableSource(parse_profile(json.dumps({**raw, "thread": wrong}).encode()))
        assert named in str(error.value), wrong


# ---- a turn ----


def _mail_turn(features: list[str] | None) -> tuple[_Server, _Upstream]:
    """A turn's server, which lists `features` and names `help` admitted and `sales`
    withheld, and a reader of a thread from each and one from a mailbox it names not."""
    record = json.dumps({"messages": []})
    upstream = _Upstream({"a": record, "b": record, "c": record})
    upstream.mime_type = email_thread.MEDIA_TYPE
    upstream.mailboxes = {"a": HELP, "b": SALES, "c": "other@example.com"}
    server = _Server()
    server.features = features
    server.mailboxes = [
        {"address": HELP, "withheld": ""},
        {"address": SALES, "withheld": "mailbox_refused:person_address"},
    ]
    return server, upstream


async def test_a_server_that_composes_no_email_thread_is_sent_none() -> None:
    """Fails when a thread is put to a server whose claim does not list
    `email_thread_put`, or counted other than `withheld_n1`."""
    server, upstream = _mail_turn(None)

    report = await _turn(server, upstream)

    assert server.uploaded() == []
    assert report.counts == {**_NO_COUNTS, "listed": 3, "withheld_n1": 3}


async def test_a_thread_is_sent_only_from_a_mailbox_the_claim_admits() -> None:
    """Fails when a thread from a mailbox the claim withholds or does not name is put, or
    counted other than `mailbox_refused`, or when a put the server refuses for its
    mailbox, as a claim that raced a refusal sends, is counted otherwise."""
    # A mail source's turn: it reads the mailboxes' evidence too.
    server, upstream = _mail_turn([email_thread.FEATURE, sync.MAIL_SOURCES])

    report = await _turn(server, upstream)

    assert [put["document_id"] for put in server.sent("put")] == ["a"]
    assert server.sent("put")[0]["mime_type"] == email_thread.MEDIA_TYPE
    assert report.counts == {**_NO_COUNTS, "listed": 3, "uploaded": 1, "mailbox_refused": 2}

    server, upstream = _mail_turn([email_thread.FEATURE])
    server.scripted["put"] = [_ok({"status": "mailbox_refused", "reason": "person_address"})]

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 3, "mailbox_refused": 3}


async def test_a_source_whose_claim_names_no_mailbox_sends_no_thread() -> None:
    """Fails when a thread is put for a source whose claim names no mailbox: the server
    refuses each, as the source names none."""
    server, upstream = _mail_turn([email_thread.FEATURE])
    server.mailboxes = None

    report = await _turn(server, upstream)

    assert server.sent("put") == []
    assert report.counts == {**_NO_COUNTS, "listed": 3, "mailbox_refused": 3}


async def test_a_batch_carries_at_most_its_bound_of_email_threads() -> None:
    """Fails when a batch carries more email threads than the server takes in a call,
    which it writes one by one, or one is left unsent."""
    many = sync.BATCH_THREADS + 1
    record = json.dumps({"messages": []})
    upstream = _Upstream({f"doc-{i:02d}": record for i in range(many)}, page_size=many)
    upstream.mime_type = email_thread.MEDIA_TYPE
    upstream.mailboxes = dict.fromkeys(upstream.documents, HELP)
    server = _Server()
    server.features = [sync.PUT_BATCH, email_thread.FEATURE]
    server.mailboxes = [{"address": HELP, "withheld": ""}]
    for key in upstream.documents:  # each upload replaces a copy, so none goes at once
        server.hold(key, "r-before", "text before")

    report = await _turn(server, upstream)

    sizes = [len(sent["entries"]) for sent in server.sent("put_batch")]
    assert sizes == [sync.BATCH_THREADS, 1]
    assert report.counts == {**_NO_COUNTS, "listed": many, "uploaded": many}


async def test_a_reader_with_no_directory_reports_each_mailbox_unreported(password: Path) -> None:
    """Fails when a turn of a table profile of email threads, which asks no directory about
    a mailbox, reports none of the mailboxes its claim names, so the guard would hold each
    pending for good, or states a type or a credential's reach for one; or when a server
    that does not read mail sources is sent the evidence."""
    table = Table([_row()]).reader(parse_profile(json.dumps(_threads(password)).encode()))
    assert isinstance(table, ReadsThreads) and table.thread_type == email_thread.MEDIA_TYPE
    assert not isinstance(table, ReadsMailboxes)
    server, upstream = _mail_turn([email_thread.FEATURE, sync.MAIL_SOURCES])

    await _turn(server, upstream)

    *earlier, last = server.sent("commit")
    assert last["mailbox_evidence"] == [{"address": HELP}, {"address": SALES}]
    assert not any("mailbox_evidence" in commit for commit in earlier)
    server, upstream = _mail_turn([email_thread.FEATURE])
    await _turn(server, upstream)
    assert "mailbox_evidence" not in server.sent("commit")[-1]


@pytest.mark.parametrize("code", ["shape_record_incomplete", "shape_column_invalid"])
async def test_a_thread_the_reader_could_not_build_is_withheld_by_its_own_shape(code: str) -> None:
    """Fails when an email thread the reader could not build is counted `failed` by a
    server that composes issue threads alone, which reads no reason of an email thread's
    record."""
    server, upstream = _mail_turn([issue_thread.FEATURE])
    upstream.fails["a"] = code

    report = await _turn(server, upstream)

    assert server.sent("put") == []
    assert report.counts == {**_NO_COUNTS, "listed": 3, "withheld_n1": 3}
    assert report.failed_reasons == {}
