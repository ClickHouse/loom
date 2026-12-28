"""A table profile's `thread` block over the scripted ClickHouse: the issue thread's record
a row is sent as, the columns a profile of threads must map and may not, and a row whose
thread columns the record cannot take. No test sends a request."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker import issue_thread
from loom_source_worker._syntax import ProfileRefused
from loom_source_worker.readers.table import MAX_TEXT_BYTES, TableSource
from loom_source_worker.service_backend import parse_profile
from loom_source_worker.sync_types import SyncDocument
from table_fakes import START_MS, Row, Table, described, document, secret
from test_table_reader import _pages, _refused, _soon

_THREAD = {
    "shape": "issue_thread",
    "number": "issue_key",
    "state": "status",
    "labels": "issue_labels",
    "author_email": "reporter_email",
    "comments": "comments_json",
    "events": "changes_json",
}
_COMMENTS = [
    {
        "author": issue_thread.person("Ben Example", "ben@example.com", False),
        "created_at": "2026-01-05T01:00:00+00:00",
        "url": "",
        "body": "Reproduced with twelve thousand rows.",
        "hidden": False,
    }
]
_EVENTS = [
    {
        "field": "status",
        "from": "Open",
        "to": "Done",
        "actor": issue_thread.person("Ben Example", "", False),
        "at": "2026-01-05T02:00:00+00:00",
        "url": "",
        "id": "e1",
    },
    {
        "field": "rank",
        "from": "1",
        "to": "2",
        "actor": issue_thread.person("triage", "", True),
        "at": "2026-01-05T02:01:00+00:00",
        "url": "",
        "id": "e2",
    },
]


@pytest.fixture
def password(tmp_path: Path) -> Path:
    return secret(tmp_path / "password", "first-password")


def _threads(password: Path, **thread: Any) -> dict[str, Any]:
    """A profile of issue threads: the document's columns with its author and creation
    time, and the thread block with `thread` over it."""
    return document(password, "author", "created_at", thread={**_THREAD, **thread})


def _row(**thread: Any) -> Row:
    columns = {
        "number": "ENG-7",
        "state": "Done",
        "labels": ["export"],
        "author_email": "ana@example.com",
        "comments": json.dumps(_COMMENTS),
        "events": json.dumps(_EVENTS),
    }
    return Row(
        "row-1",
        START_MS + 1000,
        body="The export stops at ten thousand rows.",
        title="Export fails",
        author="Ana Example",
        created_at=START_MS,
        thread={**columns, **thread},
    )


async def _fetch(table: Table, raw: dict[str, Any]) -> SyncDocument:
    reader = table.reader(parse_profile(json.dumps(raw).encode()))
    await _pages(reader)
    return await reader.fetch("row-1", deadline=_soon())


async def test_a_row_is_sent_as_the_record_its_columns_hold(password: Path) -> None:
    """Fails when a row of a profile of threads is sent other than as the record of its
    document and thread columns, under the record's media type and without a title of
    its own, or with a change to a field the profile does not name."""
    table = Table([_row()])

    sent = await _fetch(table, _threads(password))

    assert (sent.mime_type, sent.title) == (issue_thread.MEDIA_TYPE, "")
    record = json.loads(sent.text)
    assert sent.text == issue_thread.text_of(record)
    assert record == {
        "number": "ENG-7",
        "title": "Export fails",
        "state": "Done",
        "labels": ["export"],
        "author": issue_thread.person("Ana Example", "ana@example.com", False),
        "opened_at": "2026-01-05T00:00:00+00:00",
        "url": "",
        "body": "The export stops at ten thousand rows.",
        "comments": _COMMENTS,
        "events": _EVENTS[:1],
    }
    (statement,) = table.statements("body")
    column = "`feed`.`documents`.`{}`".format
    bound = " + ".join(
        f"length(ifNull({column(name)}, ''))" for name in ("body", "comments_json", "changes_json")
    )
    assert f"SELECT {bound} > {{text_bytes:UInt64}} AS too_large" in statement


async def test_a_comment_s_or_change_s_link_a_copy_may_not_store_is_sent_empty(
    password: Path,
) -> None:
    """Fails when a comment's or a change's link that is not https, names a user or is
    past the put's bound is sent, which the server's format refuses with the whole issue,
    or when a link a copy may store is not sent as it is."""
    kept = "https://tracker.example.com/ENG-7#c1"
    links = [kept, "http://tracker.example.com/c", "https://ana:token@tracker.example.com/c"]
    links.append("https://tracker.example.com/" + "a" * 2048)
    comments = [{**_COMMENTS[0], "url": link} for link in links]
    events = [{**_EVENTS[0], "url": "https://ana@tracker.example.com/e"}]

    sent = await _fetch(
        Table([_row(comments=json.dumps(comments), events=json.dumps(events))]),
        _threads(password),
    )

    record = json.loads(sent.text)
    assert [c["url"] for c in record["comments"]] == [kept, "", "", ""]
    assert [e["url"] for e in record["events"]] == [""]


async def test_the_profile_names_the_fields_whose_changes_leave(password: Path) -> None:
    """Fails when `event_fields` does not replace the default fields."""
    sent = await _fetch(Table([_row()]), _threads(password, event_fields=["rank"]))

    assert json.loads(sent.text)["events"] == _EVENTS[1:]


async def test_a_row_without_its_optional_thread_columns_is_a_record_without_them(
    password: Path,
) -> None:
    """Fails when a NULL or empty comments or changes column, or a profile that maps no
    thread column but the shape, is refused."""
    sent = await _fetch(Table([_row(comments="", events=None)]), _threads(password))
    assert (json.loads(sent.text)["comments"], json.loads(sent.text)["events"]) == ([], [])

    bare = document(password, thread={"shape": "issue_thread"})
    record = json.loads((await _fetch(Table([_row()]), bare)).text)
    assert (record["number"], record["labels"], record["comments"]) == ("", [], [])


@pytest.mark.parametrize(
    ("thread", "code"),
    [
        ({"comments": "not json"}, "shape_column_invalid"),
        ({"comments": '{"body": "one"}'}, "shape_column_invalid"),
        ({"events": "[1, 2]"}, "shape_column_invalid"),
        ({"labels": [1]}, "protocol"),
    ],
)
async def test_a_row_whose_thread_columns_the_record_cannot_take_is_refused(
    password: Path, thread: dict[str, Any], code: str
) -> None:
    """Fails when a row whose comments or changes are no JSON array of objects, or whose
    labels are no strings, is sent, or refused other than as that row's defect."""
    table = Table([_row(**thread)])
    reader = table.reader(parse_profile(json.dumps(_threads(password)).encode()))
    await _pages(reader)

    assert await _refused(reader.fetch("row-1", deadline=_soon())) == code


async def test_a_thread_past_the_text_bound_is_too_large(password: Path) -> None:
    """Fails when a row whose body, comments and changes together pass the bound is read
    or refused other than `too_large`."""
    half = "x" * (MAX_TEXT_BYTES // 2)
    table = Table([_row(comments=half, events=half)])
    reader = table.reader(parse_profile(json.dumps(_threads(password)).encode()))
    await _pages(reader)

    assert await _refused(reader.fetch("row-1", deadline=_soon())) == "too_large"


async def test_a_null_body_still_bounds_the_comments_and_changes(password: Path) -> None:
    """Fails when a row with a NULL body reads its comments and changes past the bound
    whole, rather than refusing them `too_large`, or when a NULL body within the bound is
    refused other than as the row's defect."""
    over = _row(comments="x" * (MAX_TEXT_BYTES + 1))
    within = _row()
    over.body = within.body = None
    for row, code in ((over, "too_large"), (within, "protocol")):
        reader = Table([row]).reader(parse_profile(json.dumps(_threads(password)).encode()))
        await _pages(reader)

        assert await _refused(reader.fetch("row-1", deadline=_soon())) == code


async def test_a_table_without_a_thread_column_the_profile_maps_ends_the_turn(
    password: Path,
) -> None:
    """Fails when a profile of threads reads a table that lacks one of its thread
    columns."""
    held = parse_profile(json.dumps(_threads(password)).encode())
    table = Table([_row()])
    table.described = {
        name: kind for name, kind in described(held).items() if name != "changes_json"
    }

    assert await _refused(_pages(table.reader(held))) == "mapping_changed"


def test_a_profile_of_threads_maps_a_body_and_reads_it_as_it_is(password: Path) -> None:
    """Fails when a profile of threads loads without a body column, or with a body
    format, a body format column, a field profile, another shape or an unknown thread
    key, or when a missing body is refused by another rule."""
    raw = _threads(password)
    TableSource(parse_profile(json.dumps(raw).encode()))
    columns = {name: column for name, column in raw["columns"].items() if name != "body"}
    with pytest.raises(ProfileRefused) as refused:
        TableSource(parse_profile(json.dumps({**raw, "columns": columns}).encode()))
    assert refused.value.code == "shape_columns_missing"
    as_it_is = "a thread reads the body as it is"
    for wrong, named in (
        ({**raw, "body_format": "markdown"}, as_it_is),
        ({**raw, "columns": {**raw["columns"], "body_format": "body_format"}}, as_it_is),
        ({**raw, "fields": {"keep": ["item_id", "body"]}}, as_it_is),
        ({**raw, "thread": {**_THREAD, "shape": "issue"}}, "Input tag 'issue'"),
        ({**raw, "thread": {**_THREAD, "comments_path": "$.c"}}, "thread.comments_path"),
        (
            {**raw, "thread": {**_THREAD, "event_fields": [f"f{n}" for n in range(33)]}},
            "thread.event_fields",
        ),
    ):
        with pytest.raises(ValueError) as error:
            TableSource(parse_profile(json.dumps(wrong).encode()))
        assert not isinstance(error.value, ProfileRefused), wrong
        assert named in str(error.value), wrong
