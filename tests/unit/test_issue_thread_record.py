"""An issue thread's record (server/knowledge/domain/issue_thread.py): the format a worker,
a mapped or table reader or a push sends one issue in, its bounds, and the composer's
record of it: people by name and email, never by an upstream id."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.knowledge.domain import issue_thread
from server.knowledge.domain.issue_thread import compose, parse, record_of
from server.knowledge.domain.thread_records import RecordInvalid

OPENED = "2026-02-01T09:00:00+01:00"


def _record(**fields: Any) -> str:
    return json.dumps({"title": "Export fails", "opened_at": OPENED, **fields})


def _comment(name: str, email: str, at: str, body: str = "Seen it too.") -> dict[str, Any]:
    return {"author": {"name": name, "email": email}, "created_at": at, "body": body}


@pytest.mark.parametrize(
    ("fields", "where"),
    [
        ({"container_label": "Board"}, "container_label"),
        ({"url": "javascript:alert(1)"}, "url"),
        ({"url": "http://tracker.example.com/ENG-7"}, "url"),
        ({"url": "https://tracker.example.com/" + "a" * 2048}, "url"),
        ({"title": 7}, "title"),
        ({"author": {"name": "Ana", "id": "u-1"}}, "author.id"),
        ({"comments": [{"created_at": "2026-02-01T10:00:00"}]}, "comments.0.created_at"),
        (
            {
                "comments": [
                    {"created_at": OPENED, "url": "https://ana:secret@tracker.example.com/c/1"}
                ]
            },
            "comments.0.url",
        ),
        ({"events": [{"field": "", "at": OPENED}]}, "events.0.field"),
        (
            {"events": [{"field": "status", "at": OPENED, "url": "http://tracker.example.com"}]},
            "events.0.url",
        ),
        (
            {"events": [{"field": "status", "at": OPENED, "from_value": "Todo"}]},
            "events.0.from_value",
        ),
        ({"store_id": "u-1"}, "store_id"),
    ],
)
def test_a_record_the_sender_got_wrong_is_refused_by_its_path(
    fields: dict[str, Any], where: str
) -> None:
    """Fails when the format takes a link a copy may not store (not https, with a user
    name, or too long), a value of another type, a missing or naive time, a key it does
    not name (an upstream id above all), or refuses one without naming the path of the
    field, or names a value."""
    with pytest.raises(RecordInvalid) as refused:
        parse(_record(**fields))
    assert refused.value.location == where
    assert not any(word in str(refused.value) for word in ("javascript", "secret", "aaaa"))


_FIRST_HOUR = "0001-01-01T00:00:00+01:00"
_LAST_HOUR = "9999-12-31T23:59:59-01:00"


@pytest.mark.parametrize("at", [_FIRST_HOUR, _LAST_HOUR])
@pytest.mark.parametrize(
    ("fields", "where"),
    [
        (lambda at: {"opened_at": at}, "opened_at"),
        (lambda at: {"comments": [{"created_at": at}]}, "comments.0.created_at"),
        (lambda at: {"events": [{"field": "status", "at": at}]}, "events.0.at"),
    ],
)
def test_a_time_past_the_utc_range_is_refused_by_its_path(
    fields: Callable[[str], dict[str, Any]], where: str, at: str
) -> None:
    """Fails when a time whose offset takes it past the years a UTC time holds passes
    the format and overflows once composed, which would answer the put 500, or is
    refused without naming its field."""
    with pytest.raises(RecordInvalid) as refused:
        compose(_record(**fields(at)), events_max=500)
    assert refused.value.location == where


def test_a_time_is_read_in_utc() -> None:
    model = parse(_record(opened_at="0001-01-01T00:00:00-01:00"))
    assert model.opened_at == datetime(1, 1, 1, 1, 0, tzinfo=UTC)
    assert model.opened_at.utcoffset() == timedelta(0)


def test_a_refusal_names_each_key_of_its_path_cut() -> None:
    """Fails when a refusal names an unknown key at the length the sender wrote it: the
    reason is answered and kept with the batch's replayed answer."""
    with pytest.raises(RecordInvalid) as refused:
        parse(_record(author={"k" * 5000: 1}))
    assert refused.value.location == "author." + "k" * 64


@pytest.mark.parametrize(
    ("fields", "where"),
    [
        ({"comments": [{}] * 100_000}, "comments.0.created_at"),
        ({"events": [{"field": "status"}] * 100_000}, "events.0.at"),
        ({"labels": [1] * 100_000}, "labels.0"),
        ({"author": {f"k{n}": 1 for n in range(100_000)}}, "author"),
    ],
)
def test_a_record_of_many_refused_items_or_keys_builds_a_few_errors(
    fields: dict[str, Any], where: str
) -> None:
    """Fails when a record of many refused comments, changes, labels or unknown keys
    builds an error for each: only the first is read, and a few KB gzip-inflated to the
    live bound would build a million on every put."""
    text = _record(**fields)
    with pytest.raises(pydantic.ValidationError) as built:
        issue_thread.IssueThreadRecord.model_validate_json(text)
    assert built.value.error_count() <= 2
    with pytest.raises(RecordInvalid) as refused:
        parse(text)
    assert refused.value.location == where


def test_a_value_the_upstream_holds_past_a_bound_is_cut_never_refused() -> None:
    """Fails when an issue whose upstream values pass a bound is refused, or when they
    are not cut to it, an email that is no address is kept, or a change's long value is
    shown whole."""
    model = parse(
        _record(
            title="t" * 1001,
            number="1" * 65,
            labels=["l" * 257] + ["l"] * 100,
            author={"name": "n" * 257, "email": "ana"},
            comments=[_comment("Ana", "", "2026-02-01T10:00:00Z")] * 5001,
            events=[{"field": "f" * 65, "at": OPENED, "to": "v" * 1001, "id": "i" * 129}],
        )
    )
    assert (len(model.title), len(model.number), len(model.author.name)) == (1000, 64, 256)
    assert len(model.labels) == 100 and len(model.labels[0]) == 256
    assert model.author.email == "" and len(model.comments) == 5001
    [event] = model.events
    assert (len(event.field), len(event.id), len(event.to_value)) == (64, 128, 1001)
    thread = compose(
        _record(events=[{"field": "status", "at": OPENED, "to": "v" * 1001}]), events_max=500
    )
    assert "v" * 1000 + "…" in thread.composed.text and "v" * 1001 not in thread.composed.text


@pytest.mark.parametrize("text", ["", "[]", "{", '{"opened_at": "2026-02-01T09:00:00Z"}'])
def test_text_that_is_no_record_is_refused(text: str) -> None:
    with pytest.raises(RecordInvalid) as refused:
        parse(text)
    assert refused.value.location in ("record", "title")


def test_the_composer_s_record_names_people_by_name_and_lower_cased_email_alone() -> None:
    """Fails when a record's person gets an upstream id, which would key a `uid:` speaker
    no kind names, or keeps the email's case, which the person erasure does not match."""
    model = parse(
        _record(
            author={"name": "Ana Ruiz", "email": "Ana.Ruiz@Example.com"},
            url="https://tracker.example.com/ENG-7",
            comments=[_comment("Ben Ode", "BEN@example.com", "2026-02-01T10:00:00Z")],
            events=[{"field": "status", "from": "Todo", "to": "Done", "at": OPENED}],
        )
    )
    record = record_of(model)
    assert (record.author_id, record.author_email) == ("", "ana.ruiz@example.com")
    assert record.opened_at == datetime(2026, 2, 1, 8, 0, tzinfo=UTC)
    [comment] = record.comments
    assert (comment.author_id, comment.author_email) == ("", "ben@example.com")
    [event] = record.events
    # A change with no link of its own cites the issue's.
    assert (event.actor_id, event.url) == ("", "https://tracker.example.com/ENG-7")


def test_two_people_of_one_name_and_two_emails_are_two_participants() -> None:
    """Fails when the composer keys a record's participants by name where the record
    names their emails, so the words of one would be erased with the other's."""
    thread = compose(
        _record(
            author={"name": "Sam Lee", "email": "sam@example.com"},
            body="The export stops.",
            comments=[
                _comment("Sam Lee", "sam.lee@example.com", "2026-02-01T10:00:00Z"),
                _comment("Sam Lee", "SAM@example.com", "2026-02-01T11:00:00Z"),
            ],
        ),
        events_max=500,
    )
    people = thread.composed.participants
    assert [(p.email, p.store_id) for p in people] == [
        ("sam@example.com", ""),
        ("sam.lee@example.com", ""),
    ]
    assert [t.speaker_ref for t in thread.composed.turns] == [0, 1, 0]


def test_a_thread_is_titled_by_its_number_and_dated_by_its_last_activity() -> None:
    """Fails when a thread's copy is titled or timed other than a native issue's."""
    thread = compose(
        _record(
            number="ENG-7",
            comments=[_comment("Ana", "", "2026-02-03T10:00:00Z")],
            events=[{"field": "status", "at": "2026-02-02T10:00:00Z"}],
        ),
        events_max=500,
    )
    assert (thread.title, thread.topic) == ("ENG-7 Export fails", "Export fails")
    assert thread.updated_at == datetime(2026, 2, 3, 10, 0, tzinfo=UTC)
    assert compose(_record(), events_max=500).title == "Export fails"


def test_a_record_that_leaves_out_its_head_values_writes_no_empty_head_line() -> None:
    """Fails when a record with no number, container or state composes a head line with
    no value, or a title line that starts with a space."""
    assert compose(_record(), events_max=500).composed.text == (
        "Export fails\nAuthor: unknown\nOpened: 2026-02-01"
    )
    labelled = compose(_record(number="ENG-7", labels=["export"]), events_max=500)
    assert labelled.composed.text.startswith("ENG-7 Export fails\nLabels: export\nAuthor:")


def test_the_changes_past_the_bound_fold_into_one_line() -> None:
    """Fails when a record's changes past `events_max` are written one by one, or the fold
    is not counted."""
    events = [
        {"field": "status", "to": f"s{n}", "at": f"2026-02-0{1 + n // 10}T0{n % 10}:00:00Z"}
        for n in range(30)
    ]
    thread = compose(_record(events=events), events_max=10)
    assert thread.composed.events_folded == 20
    assert sum(t.turn_kind == "event" for t in thread.composed.turns) == 10


def test_the_gate_s_migration_is_on_disk() -> None:
    migration = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [gate] = migration.glob(f"{issue_thread.ISSUE_THREAD_SHAPE_MIGRATION}_*.sql")
    assert "ISSUE_THREAD_SHAPE_MIGRATION" in gate.read_text()
