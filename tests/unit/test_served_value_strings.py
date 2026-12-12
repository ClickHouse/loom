"""The value a read serves for a row of `loom.memory`, run on clickhouse-local over the
table's own definition with the settings the client sends (`JSON_STRINGS_AS_WRITTEN`).

The rows are stored with date inference on, as ClickHouse's default stores them: the JSON
column then holds a string that reads as a date as a Date and renders it in another
spelling. The served value is the stored text parsed as the column parses it, with its
strings kept."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.ch import JSON_STRINGS_AS_WRITTEN
from server.memory.store import sql
from server.memory.store.sql import SERVED_VALUE
from tests.unit import clickhouse_local as local

needs_clickhouse = pytest.mark.skipif(
    local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

DATES = {"day": "2024-1-1", "no_such_day": "2025-02-30", "padded": " 2024-01-01 ", "plain": "x"}
# (the stored text, the text the JSON column was parsed from)
ROWS: dict[str, tuple[str, str]] = {
    "dates": (json.dumps(DATES), json.dumps(DATES)),
    "shape": (
        json.dumps({"none": None, "empty": {}, "whole": 1.0, "items": [1, None]}),
        json.dumps({"none": None, "empty": {}, "whole": 1.0, "items": [1, None]}),
    ),
    "string beside an object": (json.dumps("a lesson"), json.dumps({"text": "a lesson"})),
    "unparsed text beside an object": ("{not json", json.dumps({"kept": 1})),
    "twice the same key": ('{"a": 1, "a": 2}', json.dumps({"a": 2})),
    "string": (json.dumps("2024-1-1"), "{}"),
    "raw text": ("{placeholder} is filled in later", "{}"),
    "object, empty column": (json.dumps(DATES), "{}"),
}


def _run(select: str) -> dict[str, dict[str, Any]]:
    """The rows `select` returns over `ROWS`, by key."""
    inserts = [
        "INSERT INTO loom.memory (org, namespace, agent, memory_key, value, value_json) "
        f"VALUES ('o', 'n', 'a', {{k{i}:String}}, {{v{i}:String}}, {{j{i}:String}})"
        for i in range(len(ROWS))
    ]
    params: dict[str, Any] = {}
    for i, (key, (value, column)) in enumerate(ROWS.items()):
        params |= {f"k{i}": key, f"v{i}": value, f"j{i}": column}
    as_written = ", ".join(f"{name} = {on}" for name, on in JSON_STRINGS_AS_WRITTEN.items())
    rows = local.run([local.ddl("memory"), *inserts, f"SET {as_written}"], select, params)
    return {r["memory_key"]: r for r in rows}


def _read() -> dict[str, dict[str, Any]]:
    return _run(
        f"SELECT memory_key, {SERVED_VALUE} AS served, toString(value_json) AS column, "
        "value AS text FROM loom.memory ORDER BY memory_key"
    )


@needs_clickhouse
def test_an_object_is_served_from_its_text_with_its_strings_as_written() -> None:
    """Fails when a read serves the JSON column of a row whose text is an object: the
    column renders `2024-1-1` as `2024-01-01` and `2025-02-30` as `2025-03-02`."""
    row = _read()["dates"]
    assert json.loads(row["column"]) != DATES, "the row is not stored with inference on"
    assert json.loads(row["served"]) == DATES


@needs_clickhouse
def test_what_the_json_type_drops_is_served_as_the_column_renders_it() -> None:
    """Fails when the read of an object's text changes more than its strings: a row with
    no date-like string is served byte for byte as its column renders it, so its served
    hash is the one a build that reads the column serves."""
    row = _read()["shape"]
    assert row["served"] == row["column"]
    assert json.loads(row["served"]) == {"whole": 1, "items": [1, None]}


@needs_clickhouse
def test_a_row_whose_text_is_no_object_is_served_as_before() -> None:
    """Fails when a text the JSON type refuses fails the read (a plain cast raises), when
    an object kept beside a string value is no longer served, or when a value that is no
    object is served as anything but its stored text."""
    rows = _read()
    for key in ("string beside an object", "unparsed text beside an object", "twice the same key"):
        assert rows[key]["served"] == rows[key]["column"], key
    for key in ("string", "raw text", "object, empty column"):
        assert rows[key]["served"] == rows[key]["text"], key


@needs_clickhouse
def test_the_text_a_carried_version_copies_keeps_the_strings_as_written() -> None:
    """Fails when the text the FINAL projection hands a version written without a new
    value (`value_text`) holds a string of a row stored with date inference on in
    ClickHouse's spelling: a lock or a delete would then store that spelling as the
    row's text."""
    row = _run(
        "SELECT memory_key, value, value_text, value_json "
        f"FROM ({sql._MEMORY_FINAL_PROJECTION}) ORDER BY memory_key"
    )["dates"]
    assert json.loads(row["value_json"]) != DATES, "the row is not stored with inference on"
    assert json.loads(row["value"]) == DATES
    assert json.loads(row["value_text"]) == DATES


def test_the_final_projection_serves_the_value_these_cases_read() -> None:
    """Fails when the FINAL projection serves another expression than the one above."""
    assert sql.SERVED_VALUE in sql._MEMORY_FINAL_PROJECTION
