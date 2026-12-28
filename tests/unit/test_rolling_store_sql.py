"""The read behind a rolling source's removal (`server.knowledge.store.rolling`): the
addresses of one source holding a chunk older than a time, of any version and model, in
keyset pages, run on clickhouse-local against the real `loom.chunks`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.store import rolling
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _chunk(uri: str, age_days: int, *, tag: str = "source:drive", model: str = "m1") -> str:
    at = (NOW - timedelta(days=age_days)).strftime("%Y-%m-%d %H:%M:%S")
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx,"
        " content, tags, created_at, embedding_dim, embedding) VALUES ('acme', 'docs',"
        f" '{model}', '{uri}', 0, 'x', ['{tag}'], '{at}', 3072, arrayWithConstant(3072, 0.5))"
    )


def test_the_statement_binds_every_value_and_tests_the_age_in_where() -> None:
    sql = rolling._STALE
    where = sql.split(" WHERE ", 1)[1].split(" GROUP BY ", 1)[0]
    assert "created_at < {stale_before:DateTime}" in where
    assert "source_uri > {after:String}" in where
    assert "FINAL" not in sql and "HAVING" not in sql
    assert sql.endswith("ORDER BY source_uri LIMIT {limit:UInt64}")
    assert "'" not in sql  # no literal: every value is a parameter


@pytest.mark.asyncio
async def test_the_stale_addresses_come_in_pages_past_the_last() -> None:
    ch = LocalCH(
        EMBEDDINGS[0],
        ddl("chunks"),
        _chunk("https://example.com/a", 27),
        _chunk("https://example.com/a", 1),
        # A version under another model is the same address.
        _chunk("https://example.com/b", 40, model="m2"),
        _chunk("https://example.com/c", 2),  # fresh: not stale
        _chunk("https://example.com/d", 30, tag="source:other"),  # another source's
        _chunk("https://example.com/e", 28),
    )
    before = NOW - timedelta(days=27)

    async def page(after: str, limit: int) -> list[str]:
        return await rolling.stale_addresses(
            "acme", "docs", "source:drive", stale_before=before, after=after, limit=limit, ch=ch
        )

    assert await page("", 10) == ["https://example.com/b", "https://example.com/e"]
    assert await page("", 1) == ["https://example.com/b"]
    assert await page("https://example.com/b", 1) == ["https://example.com/e"]
    assert await page("https://example.com/e", 10) == []
