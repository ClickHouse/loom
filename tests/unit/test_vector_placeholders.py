"""Empty vectors become fixed-length zero placeholders on
insert when the setting is on; the key axis trusts the dim column."""

from __future__ import annotations

from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core.vectors import codes_state
from server.core.vectors import placeholders as vp
from server.settings import settings


def test_pad_rows_replaces_only_empty_vectors_of_memory_embeddings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "embedding_dim", 4)
    rows = [
        {
            "embedding": [],
            "embedding_dim": 0,
            "memory_key_embedding": [],
            "memory_key_embedding_dim": 0,
        },
        {
            "embedding": [0.1, 0.2, 0.3, 0.4],
            "embedding_dim": 4,
            "memory_key_embedding": [],
            "memory_key_embedding_dim": 0,
        },
        {
            "embedding": [0.1, 0.2, 0.3, 0.4],
            "embedding_dim": 4,
            "memory_key_embedding": [0.5] * 4,
            "memory_key_embedding_dim": 4,
        },
    ]
    assert len(vp.pad_rows("loom.memory_embeddings", rows)) == 3
    assert (
        rows[0]["embedding"] == [0.0] * 4 and rows[0]["embedding_dim"] == 0
    )  # dim stays the writer's truth
    assert rows[0]["memory_key_embedding"] == [0.0] * 4
    assert rows[1]["memory_key_embedding"] == [0.0] * 4 and rows[1]["embedding"] == [
        0.1,
        0.2,
        0.3,
        0.4,
    ]
    assert rows[2]["memory_key_embedding"] == [0.5] * 4
    # other tables are untouched
    other = [{"embedding": []}]
    assert len(vp.pad_rows("loom.agent_events", other)) == 0 and other[0]["embedding"] == []


@pytest.mark.asyncio
async def test_ch_insert_pads_memory_embeddings_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import rmt_carry

    monkeypatch.setattr(settings, "embedding_dim", 3)
    monkeypatch.setattr(rmt_carry, "carries", lambda _table: False)  # its own tests
    captured: list[Any] = []

    class _Inner:
        async def insert(self, table: str, data: Any, **kw: Any) -> None:
            captured.append(data)

    c = ch_mod.CHClient()
    c._client = _Inner()  # type: ignore[assignment]

    async def _no_types(self: Any, table: str, columns: list[str]) -> None:
        return None

    monkeypatch.setattr(ch_mod.CHClient, "_column_type_names", _no_types)
    await c.insert(
        "loom.memory_embeddings",
        [{"memory_key": "k", "embedding": [], "memory_key_embedding": [1.0, 1.0, 1.0]}],
    )
    assert captured[-1][0] == ["k", [0.0, 0.0, 0.0], [1.0, 1.0, 1.0]]


def test_key_axis_guard_trusts_the_dim_column() -> None:
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2]
        / "server"
        / "memory"
        / "app"
        / "retrieval"
        / "fact_sql.py"
    ).read_text()
    assert "e.memory_key_embedding_dim = length(query_vector)" in src
    # the length check stays as a second guard
    assert "length(e.memory_key_embedding)" in src


def test_every_vector_table_has_a_placeholder_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """The coded layout reaches every vector table."""
    monkeypatch.setattr(settings, "embedding_dim", 3)
    for table, cols in vp.PLACEHOLDER_COLUMNS.items():
        if table in vp.PAD_WHEN_CODED:
            for c in cols:
                monkeypatch.setitem(codes_state._state.widths, f"{table}.{c}", 3)
        rows = [{c: [] for c in cols}]
        assert len(vp.pad_rows(table, rows)) == len(cols), table
        assert all(rows[0][c] == [0.0, 0.0, 0.0] for c in cols)
    assert (
        "loom.code_chunks" in vp.PLACEHOLDER_COLUMNS
        and "loom.entity_vectors" in vp.PLACEHOLDER_COLUMNS
    )
    # the file cards fill it
    assert vp.PLACEHOLDER_COLUMNS["loom.code_summaries"] == ("embedding",)
    # the last two plain columns follow the rule too
    assert vp.PLACEHOLDER_COLUMNS["loom.code_answers"] == ("question_embedding",)
    assert vp.PLACEHOLDER_COLUMNS["loom.categories"] == ("embedding",)


def test_pad_rows_matches_mapped_width_across_renamed_database_spellings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a renamed CH database, a mapped table's configured width applies whether a
    caller addresses it through the schema alias or the physical database name."""
    import json

    from server.core.vectors import code_tables as vector_code_tables

    monkeypatch.setattr(settings, "ch_database", "warehouse")
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({"alt": {"table": "warehouse.alt_chunks", "dim": 256}}),
    )
    vector_code_tables.reset()
    try:
        for spelling in ("loom.alt_chunks", "warehouse.alt_chunks"):
            rows = [{"embedding": []}]
            assert len(vp.pad_rows(spelling, rows)) == 1
            assert len(rows[0]["embedding"]) == 256
    finally:
        vector_code_tables.reset()


def test_an_empty_chunk_vector_is_padded_only_where_the_column_is_read_coded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain `chunks` column stores an empty vector as it is; a coded one, as an older
    install may still hold, takes a placeholder at the width it was coded at."""
    monkeypatch.setattr(settings, "embedding_dim", 3)
    rows: list[dict[str, Any]] = [{"embedding": []}]
    assert vp.pad_rows("loom.chunks", rows) == []
    assert rows[0]["embedding"] == []
    monkeypatch.setitem(codes_state._state.widths, "loom.chunks.embedding", 8)
    assert vp.pad_rows("loom.chunks", rows) == [(0, "embedding")]
    assert rows[0]["embedding"] == [0.0] * 8


@pytest.mark.asyncio
async def test_a_coded_chunks_column_refusing_an_empty_vector_takes_it_padded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no reading of a coded `chunks` column, an empty vector goes unpadded and is
    refused (code 190); the refusal's probe reads the width and the retry sends it padded."""
    from server.core import rmt_carry

    monkeypatch.setattr(rmt_carry, "carries", lambda _table: False)
    sent: list[Any] = []

    class _Inner:
        async def insert(self, table: str, data: Any, **kw: Any) -> None:
            sent.append(data[0][0])
            if not data[0][0]:
                raise RuntimeError("Code: 190. DB::Exception: width mismatch")

    async def _probed(table: str, rows: Any, since: float) -> None:
        codes_state._state.widths["loom.chunks.embedding"] = 8

    async def _no_types(self: Any, table: str, columns: list[str]) -> None:
        return None

    monkeypatch.setattr(codes_state._state, "widths", {})
    monkeypatch.setattr(codes_state, "refuse_on_fresh_widths", _probed)
    monkeypatch.setattr(ch_mod.CHClient, "_column_type_names", _no_types)
    c = ch_mod.CHClient()
    c._client = _Inner()  # type: ignore[assignment]
    await c.insert("loom.chunks", [{"embedding": []}])
    assert sent == [[], [0.0] * 8]
