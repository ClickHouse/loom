"""`loom.document_label_heads` on `clickhouse local`: its view writes each document's rows
as `loom.documents` takes them, so `FINAL` answers the newest, and `refresh` writes an
address's row again from the newest row `loom.documents` still holds after a delete there,
which no view sees, and none where it holds none."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.store import document_label_heads
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

REMOVED = "legal#0:r"
# Each row its own insert, so each version is its own part, as the writes left them.
_ROWS = (
    ("doc://a", 7, "NULL", []),
    ("doc://a", 9, "now()", [REMOVED]),
    ("doc://b", 7, "NULL", []),
    ("doc://c", 7, "NULL", [REMOVED]),
)
_HEADS = (
    "SELECT source_uri, version, superseded_at IS NOT NULL AS deleted, reach_removed"
    " FROM loom.document_label_heads FINAL ORDER BY source_uri"
)


def _client(path: Path) -> clickhouse_local.KeptCH:
    return clickhouse_local.KeptCH(
        path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_label_heads"),
        clickhouse_local.view("document_label_heads_mv"),
    )


async def _written(ch: clickhouse_local.KeptCH) -> None:
    for uri, version, gone, removed in _ROWS:
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, superseded_at,"
            f" reach_removed) VALUES ('acme', 'team', '{uri}', {version}, {gone}, {removed!r})"
        )


def test_the_view_writes_every_row_and_final_answers_the_newest(tmp_path: Path) -> None:
    async def scenario() -> list[dict[str, Any]]:
        ch = _client(tmp_path)
        await _written(ch)
        return await ch.query_all(_HEADS)

    assert asyncio.run(scenario()) == [
        {"source_uri": "doc://a", "version": 9, "deleted": 1, "reach_removed": [REMOVED]},
        {"source_uri": "doc://b", "version": 7, "deleted": 0, "reach_removed": []},
        {"source_uri": "doc://c", "version": 7, "deleted": 0, "reach_removed": [REMOVED]},
    ]


def test_a_refresh_writes_the_newest_row_left_and_none_where_none_is_left(
    tmp_path: Path,
) -> None:
    """Fails when a delete of `loom.documents` rows leaves their label heads: the newest
    row of `doc://a` and the one row of `doc://b` are deleted, and after the refresh of
    both and of an address that never held a row, `doc://a`'s head is its older row,
    `doc://b` has none, and `doc://c`, not refreshed, keeps its own."""

    async def scenario() -> tuple[list[dict[str, Any]], int]:
        ch = _client(tmp_path)
        await _written(ch)
        await ch.execute(
            "DELETE FROM loom.documents WHERE org = 'acme' AND namespace = 'team'"
            " AND ((source_uri = 'doc://a' AND version = 9) OR source_uri = 'doc://b')"
        )
        sent = await document_label_heads.refresh(
            "acme",
            "team",
            ["doc://b", "doc://a", "doc://z", "doc://a"],
            ch=ch,  # type: ignore[arg-type]
        )
        return await ch.query_all(_HEADS), sent

    heads, sent = asyncio.run(scenario())
    assert heads == [
        {"source_uri": "doc://a", "version": 7, "deleted": 0, "reach_removed": []},
        {"source_uri": "doc://c", "version": 7, "deleted": 0, "reach_removed": [REMOVED]},
    ]
    assert sent == 2


def test_a_refresh_of_no_address_sends_nothing() -> None:
    class _Refused:
        async def execute(self, *_: Any, **__: Any) -> int:
            raise AssertionError("no statement")

    assert asyncio.run(document_label_heads.refresh("acme", "team", [], ch=_Refused())) == 0  # type: ignore[arg-type]
