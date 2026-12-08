"""The embedding path's keyed reads of long keys: a bound list travels as one form field,
which ClickHouse refuses past `http_max_field_value_size` ("Field value too long"), so
each read sends a field of keys a statement and answers for every key."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.ch_params import FIELD_BYTES, format_bind_value
from server.memory import store as memory_repo
from server.memory.store import bm25_stats, embeddings, sweeps
from server.memory.store.rows import IDENTITY_COLUMNS

# 500 identity keys of about 410 bytes: about 210 KB as one list.
KEYS = [("o", "n", "a", "-", "-", "project/" + "x" * 400 + f"/{i}") for i in range(500)]


def _fits(parts: list[list[Any]]) -> bool:
    return len(parts) > 1 and all(len(format_bind_value(p).encode()) <= FIELD_BYTES for p in parts)


def _row(key: tuple[str, ...], **kw: Any) -> dict[str, Any]:
    return dict(zip(IDENTITY_COLUMNS, key, strict=True)) | kw


class _ByKey:
    """Answers each keyed read with one row per key it names; records the key lists."""

    def __init__(self) -> None:
        self.sent: list[list[Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sent.append(params["keys"])
        return [
            _row(k) if isinstance(k, tuple) else _row(KEYS[0][:5] + (k,)) for k in params["keys"]
        ]


@pytest.mark.asyncio
async def test_the_queue_read_answers_every_long_key_a_form_field_at_a_time() -> None:
    ch = _ByKey()
    rows = await sweeps.memory_mirror_rows_for_keys(KEYS, ch=ch)  # type: ignore[arg-type]
    assert _fits(ch.sent) and [k for part in ch.sent for k in part] == KEYS
    assert [r["memory_key"] for r in rows] == [k[5] for k in KEYS]


@pytest.mark.asyncio
async def test_the_dedup_mirror_read_answers_every_long_key_a_form_field_at_a_time() -> None:
    ch = _ByKey()
    names = [k[5] for k in KEYS]
    rows = await embeddings.embedding_mirror_for_keys("o", "n", names, ch=ch)  # type: ignore[arg-type]
    assert _fits(ch.sent) and [k for part in ch.sent for k in part] == sorted(names)
    assert sorted(r["memory_key"] for r in rows) == sorted(names)


@pytest.mark.asyncio
async def test_the_orphan_scan_keeps_the_oldest_heads_across_its_slices() -> None:
    """Phase 1 finds 200 orphans of long keys, the newest first; phase 2 reads their
    heads a field at a time, each slice its own oldest `lim`, and the scan keeps the
    oldest `lim` of them all, oldest first."""
    born = {k: datetime(2026, 1, 1) + timedelta(seconds=200 - i) for i, k in enumerate(KEYS[:200])}

    class _TwoPhase:
        def __init__(self) -> None:
            self.sent: list[list[Any]] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "LEFT ANTI JOIN" in sql:
                return [_row(k) for k in born]
            self.sent.append(params["keys"])
            heads = sorted(
                (_row(k, created_at=born[k], version=1) for k in params["keys"]),
                key=lambda r: r["created_at"],
            )
            return heads[: params["lim"]]

    ch = _TwoPhase()
    out = await memory_repo.find_memories_without_embedding_rows(
        batch_size=100,
        embedding_model="m",
        ch=ch,  # type: ignore[arg-type]
    )
    assert _fits(ch.sent)
    oldest = sorted(born, key=born.__getitem__)[:100]
    assert [tuple(r[c] for c in IDENTITY_COLUMNS) for r in out] == oldest


@pytest.mark.asyncio
async def test_late_rows_of_long_keys_are_folded_a_form_field_at_a_time() -> None:
    sent: dict[str, list[list[Any]]] = {}

    class _CH:
        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            table = "memory_doc_stats" if "memory_doc_stats" in sql else "memory_term_freq"
            sent.setdefault(table, []).append(params["keys"])

    late = [_row(k, version=1, embedding_dim=3, tombstoned_at=None) for k in KEYS]
    assert await bm25_stats.index_late_rows(late, ch=_CH()) == 500  # type: ignore[arg-type]
    assert set(sent) == {"memory_doc_stats", "memory_term_freq"}
    for parts in sent.values():
        assert _fits(parts) and sorted(k for part in parts for k in part) == sorted(KEYS)


@pytest.mark.asyncio
async def test_the_entity_refresh_of_long_keys_reads_a_form_field_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import ch as ch_module
    from server.memory.workers import embedding as w

    sent: list[list[str]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(params["keys"])
            return [_row(KEYS[0][:5] + (k,), entities=["fresh"]) for k in params["keys"]]

    monkeypatch.setattr(ch_module, "get_client", _CH)
    rows = [_row(k, entities=["stale"]) for k in KEYS]
    await w._refresh_entities(rows)
    assert _fits(sent) and sorted(k for part in sent for k in part) == sorted(k[5] for k in KEYS)
    assert all(r["entities"] == ["fresh"] for r in rows)
