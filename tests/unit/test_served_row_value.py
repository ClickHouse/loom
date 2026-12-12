"""`served_row_value` reads the value a row serves as `SERVED_VALUE` reads it in SQL.

A row read from `loom.memory` carries its stored text beside its JSON column. The column of
a row stored with date inference on renders a string that reads as a date in another
spelling, and a read serves the string as the text holds it. Every other difference
between the text and the column (a null member, an empty object, a whole float, the
writer's spacing) is served as the column renders it, so the hash of a version written
without a new value is the hash its head serves.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.core.hashing import served_row_value, sha256_value
from server.memory.domain.proposal_review import served_sha256
from server.memory.store import refusals, shared, sql
from server.memory.store.rows import _hydrate, build_memory_version_row
from server.memory.store.sql import SERVED_VALUE
from tests.unit.test_served_value_strings import ROWS, _run, needs_clickhouse

WRITTEN = {"day": "2024-1-1"}
# The row a read of `loom.memory` returns for `WRITTEN` stored with date inference on.
STORED = {"value": '{"day": "2024-1-1"}', "value_json": '{"day":"2024-01-01"}'}

# (the stored text, the value a read serves, the JSON column's rendering)
SHAPES: dict[str, tuple[str, str, str]] = {
    "a date stored with inference on": (
        STORED["value"],
        '{"day":"2024-1-1"}',
        '{"day":"2024-01-01"}',
    ),
    "a whole float": ('{"score": 1.0}', '{"score":1}', '{"score":1}'),
    "a null member": ('{"note": null, "a": 1}', '{"a":1}', '{"a":1}'),
    "an empty object": ('{"meta": {}, "a": 1}', '{"a":1}', '{"a":1}'),
}


def _canonical(value: Any) -> str:
    """The form `sha256_value` hashes: `1` and `1.0` differ in it."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _parsed(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _head(text: str, served: str, column: str) -> Any:
    """The head the FINAL projection returns for a row, hydrated."""
    return _hydrate(
        {
            "memory_id": "00000000-0000-0000-0000-000000000001",
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "k",
            "memory_type": "semantic",
            "value": served,
            "value_text": text,
            "value_json": column,
            "confidence": 1.0,
            "version": 7,
            "pinned": 0,
            "created_at": datetime(2030, 1, 1),
        }
    )


def test_an_object_is_read_with_its_strings_as_the_stored_text_spells_them() -> None:
    """Fails when the value of a row is its JSON column alone: the column of a row stored
    with date inference on spells `2024-1-1` as `2024-01-01`."""
    assert served_row_value(STORED) == WRITTEN
    assert served_sha256(STORED) == sha256_value(WRITTEN)


@pytest.mark.parametrize("shape", SHAPES)
def test_a_version_written_without_a_new_value_serves_the_hash_its_head_serves(shape: str) -> None:
    """Fails when a carried version reads another value than its head serves: the column
    alone differs for a date stored with inference on, and the text alone differs for a
    whole float, a null member and an empty object, which a read serves as the JSON type
    renders them. A commit check would then judge a pin, a lock or a new expiry as new
    content."""
    head = _head(*SHAPES[shape])
    carried = build_memory_version_row(head, pinned=1)
    assert (carried["value"], carried["value_json"]) == (SHAPES[shape][0], SHAPES[shape][2])
    assert _canonical(served_row_value(carried)) == _canonical(head.value)
    assert served_sha256(carried) == served_sha256(head)


@pytest.mark.parametrize(
    ("text", "column", "served"),
    [
        # The JSON type names a path by its keys joined with dots.
        ('{"a.b": "2024-1-1"}', '{"a":{"b":"2024-01-01"}}', {"a": {"b": "2024-1-1"}}),
        (
            '{"days": ["2024-1-1", null], "rows": [{"day": "2024-2-2", "none": null}, {}]}',
            '{"days":["2024-01-01",null],"rows":[{"day":"2024-02-02"},{}]}',
            {"days": ["2024-1-1", None], "rows": [{"day": "2024-2-2"}, {}]},
        ),
        # A text the JSON type does not parse to an object serves the column as it is.
        ('{"day": "x", "day": "2024-1-1"}', '{"day":"2024-01-01"}', {"day": "2024-01-01"}),
        ('"2024-1-1"', '{"text":"2024-01-01"}', {"text": "2024-01-01"}),
        ("{not json", '{"day":"2024-01-01"}', {"day": "2024-01-01"}),
    ],
    ids=["a dotted key", "arrays", "a repeated key", "a string", "unparsed text"],
)
def test_a_string_is_found_by_its_path_and_a_text_that_is_no_object_changes_nothing(
    text: str, column: str, served: Any
) -> None:
    """Fails when a string under a key that holds a dot or inside an array keeps the
    column's spelling, or when a text `SERVED_VALUE` serves the column for (a repeated
    key, a string, unparsed text) changes what the column holds."""
    assert _canonical(served_row_value({"value": text, "value_json": column})) == _canonical(served)


def test_a_row_built_for_a_new_value_reads_as_the_value_its_writer_sent() -> None:
    """Fails when the row a write builds, whose column is the text of its value, loses a
    null member, an empty object or a whole float: the refusal check and the review rule
    would read another value than the writer's."""
    sent = {"note": None, "meta": {}, "score": 1.0, "day": "2024-1-1"}
    text = json.dumps(sent)
    assert _canonical(served_row_value({"value": text, "value_json": text})) == _canonical(sent)


async def test_a_shared_copy_is_hashed_from_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the permit of a promotion or the hash of a shared hit reads a shared copy
    from anything but its text. `loom.shared` holds no JSON column: the copy's text is the
    value its source served, with its strings as written."""
    copy = {"org": "o", "namespace": "n", "memory_key": "k", "value": json.dumps(WRITTEN)}
    permit = refusals._shared_permit.set(("o", "n", "k", sha256_value(WRITTEN)))
    try:
        refusals.assert_shared_publication(copy)
        with pytest.raises(ValidationError):
            refusals.assert_shared_publication({**copy, "value": STORED["value_json"]})
    finally:
        refusals._shared_permit.reset(permit)

    async def rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"namespace": "n", "memory_key": "k", "value": copy["value"], "version": 1}]

    monkeypatch.setattr(shared, "query_all_sliced", rows)
    monkeypatch.setattr(shared, "_default_client", lambda: None)
    hit = (await shared.guidance_heads("o", [("n", "k")]))[("n", "k")]
    assert hit["content_sha256"] == sha256_value(WRITTEN)


@needs_clickhouse
def test_the_python_reading_serves_what_the_statement_serves() -> None:
    """Fails when `served_row_value` over a row a statement returns differs from what
    `SERVED_VALUE` serves for it, for any row of `ROWS`: the row with its stored text, the
    row with the served projection as its `value`, and the version row built from the
    head the FINAL projection returns. No row is excepted."""
    read = _run(
        f"SELECT memory_key, {SERVED_VALUE} AS served, memory.value AS text, "
        "toString(value_json) AS column FROM loom.memory ORDER BY memory_key"
    )
    heads = _run(f"SELECT * FROM ({sql._MEMORY_FINAL_PROJECTION}) ORDER BY memory_key")
    assert set(read) == set(heads) == set(ROWS)
    for key, row in read.items():
        served = _canonical(_parsed(row["served"]))
        for value in (row["text"], row["served"]):
            got = served_row_value({"value": value, "value_json": row["column"]})
            assert _canonical(got) == served, key
        head = _hydrate(heads[key])
        assert _canonical(head.value) == served, key
        assert _canonical(served_row_value(build_memory_version_row(head))) == served, key
