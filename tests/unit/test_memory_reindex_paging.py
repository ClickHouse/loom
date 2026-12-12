"""memory.reindex pages with a cursor, so `force` reaches every memory of a namespace
larger than a page, and a memory whose only vector row is a stub counts as missing."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.core.errors import ValidationError
from tests.unit.test_memory_reindex_mirror import _CH, _at, _memory_mirror_row, _run


def _order(r: dict[str, Any]) -> tuple[Any, ...]:
    return (int(_at(r).timestamp()), r["agent"], r["user_id"], r["session_id"], r["memory_key"])


class _PagingCH(_CH):
    """Answers the page read as ClickHouse would: newest first, below the cursor, a page."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "AS created_at_s" not in sql:
            return await super().query_all(sql, params)
        self.sql.append(sql)
        p = params or {}
        rows = sorted(self.rows, key=_order, reverse=True)
        if "at" in p:
            bound = (p["at"], p["agent"], p["user"], p["session"], p["key"])
            rows = [r for r in rows if _order(r) < bound]
        return [{**r, "created_at_s": _order(r)[0]} for r in rows[: p["lim"]]]


def _memories(n: int) -> list[dict[str, Any]]:
    base = _memory_mirror_row()
    return [
        {**base, "memory_key": f"k{i}", "created_at": base["created_at"] + timedelta(seconds=i)}
        for i in range(n)
    ]


def _keys(ch: _CH) -> list[str]:
    return [r["memory_key"] for _table, rows in ch.inserted for r in rows]


def test_a_forced_reindex_follows_its_cursor_to_the_oldest_memory(monkeypatch: Any) -> None:
    ch = _PagingCH(_memories(5))
    pages, cursor = [], None
    for _ in range(5):
        out = _run(monkeypatch, ch, force=True, limit=2, **({"cursor": cursor} if cursor else {}))
        pages.append(out.processed)
        cursor = out.next_cursor
        if cursor is None:
            break
    assert pages == [2, 2, 1]
    assert _keys(ch) == ["k4", "k3", "k2", "k1", "k0"]  # each once, newest first


def test_a_page_short_of_the_limit_ends_the_walk(monkeypatch: Any) -> None:
    out = _run(monkeypatch, _PagingCH(_memories(1)), force=True, limit=2)
    assert out.processed == 1 and out.next_cursor is None


def test_a_cursor_of_another_namespace_or_edited_is_refused(monkeypatch: Any) -> None:
    from server.memory.app.ops import _reindex_position

    cursor = _run(monkeypatch, _PagingCH(_memories(3)), force=True, limit=2).next_cursor
    assert cursor
    assert _reindex_position(cursor, ("memory.reindex", "o", "n")).key == "k1"
    with pytest.raises(ValidationError):
        _reindex_position(cursor, ("memory.reindex", "o", "other"))
    with pytest.raises(ValidationError):
        _run(monkeypatch, _PagingCH(_memories(3)), cursor=cursor[:-4] + "AAAA")


def _walk(monkeypatch: Any, ch: _CH, **inp: Any) -> list[int]:
    pages, cursor = [], None
    for _ in range(10):
        out = _run(monkeypatch, ch, **inp, **({"cursor": cursor} if cursor else {}))
        pages.append(out.processed)
        cursor = out.next_cursor
        if cursor is None:
            return pages
    raise AssertionError("the walk did not end")


def test_memories_of_one_second_split_by_a_page_are_each_read_once(monkeypatch: Any) -> None:
    base = _memory_mirror_row()
    tied = [{**base, "memory_key": f"k{i}"} for i in range(5)]  # one created_at
    ch = _PagingCH(tied)
    assert _walk(monkeypatch, ch, force=True, limit=2) == [2, 2, 1]
    assert _keys(ch) == ["k4", "k3", "k2", "k1", "k0"]  # the identity breaks the tie


def test_a_page_whose_inserts_are_withheld_still_goes_on(monkeypatch: Any) -> None:
    from server.memory import store as mr

    async def withheld(rows: list[dict[str, Any]], **_k: Any) -> list[dict[str, Any]]:
        return []

    async def index(_rows: list[dict[str, Any]], **_k: Any) -> None:
        return None

    monkeypatch.setattr(mr, "insert_embedding_rows", withheld)
    monkeypatch.setattr(mr, "index_late_rows", index)
    ch = _PagingCH(_memories(3))
    assert _walk(monkeypatch, ch, force=True, limit=2) == [0, 0]
    pages = [s for s in ch.sql if "AS created_at_s" in s]
    assert len(pages) == 2 and "< ({at:Int64}" in pages[1]  # the second read is below


class _RefusesOneText:
    """A provider that refuses one text: the batch holding it fails, each other text embeds."""

    model_name, dim = "fake-model", 3

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if any(t.startswith("refused") for t in texts):
            raise self.error or RuntimeError("input rejected")
        return [[0.1, 0.2, 0.3] for _ in texts]


def test_a_text_the_provider_refuses_leaves_only_its_row_out(monkeypatch: Any) -> None:
    from tests.unit.test_memory_reindex_mirror import _run_with

    rows = _memories(3)
    rows[1] = {**rows[1], "content_excerpt": "refused " + rows[1]["content_excerpt"]}
    ch = _PagingCH(rows)
    out = _run_with(monkeypatch, ch, _RefusesOneText(), force=True, limit=3)
    assert out.processed == 2 and out.left_out == 1 and sorted(_keys(ch)) == ["k0", "k2"]


@pytest.mark.parametrize("kind", ["refused key", "outage", "timeout", "asyncio timeout", "hold"])
def test_a_failure_of_every_row_fails_the_call(monkeypatch: Any, kind: str) -> None:
    """A refused key, a held call or a retryable failure fails the call, so the caller
    runs the same cursor again instead of walking past rows nothing embedded."""
    import httpx

    from server.llm import customer
    from tests.unit.test_code_embed_credentials import _status
    from tests.unit.test_memory_reindex_mirror import _run_with

    error = {
        "refused key": _status(401),
        "outage": _status(503),
        "timeout": httpx.ReadTimeout("slow"),
        "asyncio timeout": TimeoutError(),
        "hold": customer.ModelCallsDisabled("held"),
    }[kind]
    rows = _memories(2)
    rows[1] = {**rows[1], "content_excerpt": "refused " + rows[1]["content_excerpt"]}
    ch = _PagingCH(rows)
    with pytest.raises(type(error)):
        _run_with(monkeypatch, ch, _RefusesOneText(error), force=True)
    assert _keys(ch) == []
