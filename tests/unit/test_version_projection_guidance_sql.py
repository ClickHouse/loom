"""Coverage for the two Bugbot findings fixed on PR #2224.

Finding 1: the past-time version projection served `loom.memory.value` from a
query against `loom.memory_versions`; the qualifier is now versioned with the
FROM clause. Finding 2: the procedure classifier read only the stored `value`
column, losing imported objects that live in `value_json` beside a scalar
value; `_PROCEDURE_BODY` now reads the served-value expression, fallback
included. Both assertions are CH-free: they pin the generated SQL.
"""

from __future__ import annotations

from server.memory.store import past_time
from server.memory.store.sql import _PROCEDURE_BODY, PROCEDURE_GUIDANCE_FIELDS, SERVED_VALUE


def test_no_version_statement_reads_the_live_value_column() -> None:
    # A bare `loom.memory.value` reference against `loom.memory_versions`
    # (UNKNOWN_IDENTIFIER in ClickHouse) made versions_at / version_rows /
    # versions_naming fail; no generated statement may keep it.
    for sql in (
        past_time._VERSION_PROJECTION,
        past_time._VERSIONS_SQL,
        past_time._VERSIONS_NO_TEXT_SQL,
        past_time._VERSIONS_NAMED_TEXT_SQL,
    ):
        assert "loom.memory." not in sql
    # The full and named variants still serve the versioned stored bytes.
    assert "memory_versions." in past_time._VERSION_PROJECTION
    assert "memory_versions." in past_time._VERSIONS_SQL
    assert "memory_versions." in past_time._VERSIONS_NAMED_TEXT_SQL


def test_version_text_columns_keep_the_served_value_expression() -> None:
    assert past_time._TEXT_COLUMNS in past_time._VERSIONS_SQL
    named = past_time._VERSIONS_NAMED_TEXT_SQL
    assert "accurateCastOrNull(memory_versions.value, 'JSON')" in named
    assert "AS projected_value" in named
    assert "AS projected_value" not in past_time._VERSIONS_NO_TEXT_SQL
    assert "memory_versions.value" in past_time._TEXT_COLUMNS


def test_procedure_guidance_reads_the_served_value_with_json_fallback() -> None:
    # The classifier must see the same value a reader is served: for an import
    # whose object lives in value_json beside a scalar value, the fallback keeps
    # template, quarantine, run-stats and tag classification working.
    # The served bytes are read through their qualified `memory.value` reference:
    # an earlier `AS value` alias in the same projection would otherwise shadow
    # the column, binding the object check to the alias and losing the stored
    # value. The check is the JSON cast — `isValidJSON` alone would accept a text
    # with a repeated key, which the cast refuses.
    assert "accurateCastOrNull(memory.value, 'JSON') IS NOT NULL" in _PROCEDURE_BODY
    assert "startsWith(trimLeft(memory.value), '{')" in _PROCEDURE_BODY
    assert "toString(value_json)" in PROCEDURE_GUIDANCE_FIELDS
    assert _PROCEDURE_BODY != SERVED_VALUE
