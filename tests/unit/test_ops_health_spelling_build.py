"""ops.health names the spelling word columns among memory_embeddings' required
columns, and warns, naming the build command, while a part lacks a word
column or its text index."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.insights.api.models_ops import OpsHealthInput
from server.insights.app import ops as ops_mod


def _plan(index: str, kept: int) -> str:
    skip = {"Type": "Skip", "Name": index, "Selected Parts": kept}
    return json.dumps([{"Plan": {"Node Type": "ReadFromMergeTree", "Indexes": [skip]}}])


class _CH:
    """Three active parts; `stored` maps each word column to the parts storing
    it, `indexed` each index to the parts that have it."""

    def __init__(self, stored: dict[str, int], indexed: dict[str, int]) -> None:
        self.stored, self.indexed = stored, indexed

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        if sql.startswith("EXPLAIN"):
            name = next(i for i in self.indexed if f"hasAnyTokens({i[:-5]}," in sql)
            return [{"explain": _plan(name, 3 - self.indexed[name])}]
        if "FROM system.parts_columns" in sql:
            return [
                {"partition_id": "202601", "column": c, "parts": n} for c, n in self.stored.items()
            ]
        if "FROM system.parts\n" in sql and params and params.get("table") == "memory_embeddings":
            return [{"partition_id": "202601", "parts": 3}]
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        return None


def _checks(monkeypatch: pytest.MonkeyPatch, ch: _CH) -> dict[str, Any]:
    import server.core.ch as _ch

    monkeypatch.setattr(_ch, "get_client", lambda: ch)
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))
    return {c.name: c for c in out.checks}


ALL = {"content_excerpt_cased": 3, "content_excerpt_plain": 3}
ALL_INDEXED = {"content_excerpt_cased_text": 3, "content_excerpt_plain_text": 3}


def test_every_part_built_is_ok(monkeypatch):
    check = _checks(monkeypatch, _CH(ALL, ALL_INDEXED))["memory_spelling_build"]
    assert check.status == "ok" and check.repair == ""


def test_a_part_without_the_column_warns_with_the_build_command(monkeypatch):
    stored = {**ALL, "content_excerpt_cased": 2}
    check = _checks(monkeypatch, _CH(stored, ALL_INDEXED))["memory_spelling_build"]
    assert check.status == "warn"
    assert check.data["parts_lacking"]["content_excerpt_cased"] == 1
    assert "scripts.ops.materialize_partitions" in check.repair


def test_a_column_built_without_its_index_warns(monkeypatch):
    # The documented Cloud case: the column was materialized, the index build
    # wrote nothing.
    indexed = {**ALL_INDEXED, "content_excerpt_plain_text": 0}
    check = _checks(monkeypatch, _CH(ALL, indexed))["memory_spelling_build"]
    assert check.status == "warn"
    assert check.data["parts_lacking"]["content_excerpt_plain_text"] == 3
    assert "content_excerpt_plain_text (3)" in check.detail


def test_the_required_columns_name_the_word_columns(monkeypatch):
    required = ops_mod.REQUIRED_SCHEMA_COLUMNS["memory_embeddings"]
    assert {"content_excerpt_cased", "content_excerpt_plain"} <= set(required)
    schema = ops_mod._read_schema_sql().replace("`content_excerpt_cased`", "`gone`")
    monkeypatch.setattr(ops_mod, "_read_schema_sql", lambda: schema)
    check = _checks(monkeypatch, _CH(ALL, ALL_INDEXED))["schema_contracts"]
    assert check.status == "fail"
    assert check.data["missing_by_table"]["memory_embeddings"] == ["content_excerpt_cased"]
