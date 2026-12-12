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
