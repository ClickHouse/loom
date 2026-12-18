"""Whether a search's literal filter reads `loom.chunks`' text indexes
(`server.knowledge.app.literal_path`): `index` only when the table's merges keep both
indexes and the probe finds no active part without either, `scan` otherwise and on any
failed read, held for `schema_status_ttl_s`; a request's literal reads the index only
through a text-index term. The store's two reads (`server.knowledge.store.text_indexes`)
parse what ClickHouse answers."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.knowledge.app import literal_path
from server.knowledge.domain.docset import DocSetFilter
from server.knowledge.store import text_indexes
from server.settings import settings


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch):
    """The table's state as the store reads it: its exclusion and the parts lacking each
    index; each read counted."""

    def set_state(exclusion: str | None, lacking: dict[str, int] | None = None) -> AsyncMock:
        read = AsyncMock(return_value=exclusion)
        monkeypatch.setattr(text_indexes, "merge_exclusion", read)
        found = lacking if lacking is not None else {"content_text": 0, "context_text": 0}
        monkeypatch.setattr(text_indexes, "parts_lacking", AsyncMock(return_value=found))
        return read

    return set_state


async def test_index_only_when_merges_keep_both_and_no_part_lacks_either(table) -> None:
    table("")
    assert await literal_path.table_path(object()) == "index"


@pytest.mark.parametrize(
    ("exclusion", "lacking"),
    [
        ("content_text,context_text", None),
        (None, None),  # no table
        ("", {"content_text": 0, "context_text": 2}),
        ("", {"content_text": 1, "context_text": 0}),
    ],
)
async def test_scan_otherwise(table, exclusion: str | None, lacking: dict[str, int] | None) -> None:
    table(exclusion, lacking)
    assert await literal_path.table_path(object()) == "scan"


async def test_a_failed_read_names_the_scan(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(text_indexes, "merge_exclusion", AsyncMock(return_value=""))
    monkeypatch.setattr(text_indexes, "parts_lacking", AsyncMock(side_effect=OSError("refused")))
    assert await literal_path.table_path(object()) == "scan"
    assert "the text index state was not read: OSError: refused" in caplog.text


async def test_the_path_is_read_once_per_schema_status_ttl(
    table, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr("server.core.ttl_cache.time.monotonic", lambda: clock[0])
    read = table("")
    assert await literal_path.table_path(object()) == "index"
    table("content_text,context_text")
    clock[0] += settings.schema_status_ttl_s - 1
    assert await literal_path.table_path(object()) == "index"
    clock[0] += 2
    assert await literal_path.table_path(object()) == "scan"
    assert read.await_count == 1  # the first state's read, once


@pytest.mark.parametrize(
    ("docset", "every_token", "path"),
    [
        (DocSetFilter(), [], None),
        (DocSetFilter(contains="ab-12"), [], "scan"),  # no whole inner token
        (DocSetFilter(contains="see x-ab-12 now"), [], "index"),
        (DocSetFilter(), ["deploy", "window"], "index"),
        (DocSetFilter(contains="x-ab-12"), ["deploy"], "index"),
    ],
)
async def test_a_request_reads_the_index_only_through_a_text_index_term(
    table, docset: DocSetFilter, every_token: list[str], path: str | None
) -> None:
    table("")
    assert await literal_path.for_search(docset, every_token, object()) == path


async def test_a_request_with_an_index_term_names_the_tables_scan(table) -> None:
    table("content_text,context_text")
    assert await literal_path.for_search(DocSetFilter(), ["deploy"], object()) == "scan"


class _Reader:
    """ClickHouse's answers to the store's two reads."""

    def __init__(self, engine_full: str | None, selected: dict[str, int]) -> None:
        self.engine_full, self.selected = engine_full, selected
        self.sql: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sql.append(sql)
        assert params == {"db": "loom"}
        return None if self.engine_full is None else {"engine_full": self.engine_full}

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sql.append(sql)
        name = "content_text" if "hasAnyTokens(content_lc," in sql else "context_text"
        skip = {"Type": "Skip", "Name": name, "Selected Parts": self.selected[name]}
        plan = [{"Plan": {"Indexes": [{"Type": "PrimaryKey", "Selected Parts": 3}, skip]}}]
        return [{"explain": json.dumps(plan)}]


async def test_the_store_reads_the_exclusion_and_the_parts_lacking_each_index() -> None:
    engine = "MergeTree ORDER BY x SETTINGS exclude_materialize_skip_indexes_on_merge = ''"
    ch = _Reader(engine, {"content_text": 0, "context_text": 2})
    assert await text_indexes.merge_exclusion(ch) == ""
    assert await text_indexes.parts_lacking(ch) == {"content_text": 0, "context_text": 2}
    assert all("EXPLAIN json = 1, indexes = 1" in sql for sql in ch.sql[1:])
    assert await text_indexes.merge_exclusion(_Reader(None, {})) is None
