"""Every code-plane vector-ranked read ends with the same
`vector_search_settings()` fragment the memory plane uses, so a
`Quantized(...)` codec on the column turns the scan codes-first, and the read
sends the concurrent-read threshold while its setting is above 0."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index import CodeRepo


class _StubCH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, params or {}))
        return []


def _norm(sql: str) -> str:
    return " ".join(sql.split())


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [1024, 0])
async def test_chunk_vector_leg_ends_with_the_settings_fragment(
    settings_override, rows: int
) -> None:
    """The fragment, the concurrent-read threshold first while it is above 0."""
    from server.core.vectors import search_settings as search_sql

    settings_override(vector_search_quantized_codes=True, vector_scan_concurrent_read_min_rows=rows)
    ch = _StubCH()
    await CodeRepo(ch).vector_search_chunks("o", "n", "m", [0.1, 0.2], pool=200)  # type: ignore[arg-type]
    sql = _norm(ch.calls[0][0])
    assert sql.endswith(
        "ORDER BY distance ASC LIMIT {pool:UInt32} "
        + search_sql.vector_search_settings(limit=200, table="loom.code_chunks")
    )
    assert "vector_search_use_quantized_codes = 1" in sql
    assert (f"SETTINGS merge_tree_min_rows_for_concurrent_read = {rows}, " in sql) is (rows > 0)


@pytest.mark.asyncio
async def test_fragment_is_codec_free_while_the_codes_switch_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    ch = _StubCH()
    await CodeRepo(ch).vector_search_chunks("o", "n", "m", [0.1], pool=5)  # type: ignore[arg-type]
    sql = _norm(ch.calls[0][0])
    assert sql.endswith(
        "ORDER BY distance ASC LIMIT {pool:UInt32} SETTINGS "
        f"merge_tree_min_rows_for_concurrent_read = {settings.vector_scan_concurrent_read_min_rows}"
    )
    assert "vector_search_use_quantized_codes" not in sql


@pytest.mark.asyncio
async def test_answer_cache_lookup_carries_the_fragment(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import answers_cache
    from server.settings import settings

    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    assert await answers_cache._cache_lookup(repo, "o", "n", "m", [0.1]) == []
    sql = _norm(ch.calls[0][0])
    assert (
        "ORDER BY distance ASC LIMIT {k:UInt32} SETTINGS merge_tree_min_rows_for_concurrent_read"
        f" = {settings.vector_scan_concurrent_read_min_rows}, vector_search_index_fetch_multiplier"
        in sql
    )
    assert "vector_search_use_quantized_codes = 1" in sql
