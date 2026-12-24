"""The batches of the store copy: a table that its limit cut bounds the batch, so the marker
never passes a row the table has not yet returned."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from server.code.app.index import store_fill


def _repo(tables: dict[str, dict[str, int]]) -> Any:
    """A repo whose tables hold {path: newest version}, and whose `query_all` answers the
    statement `_next_batch` sends: the files past the marker, oldest first, `size` of them and
    those of the last one's version."""

    async def query_all(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        table = next(t for t in tables if f"FROM {t} " in sql)
        rows = sorted(
            ((p, v) for p, v in tables[table].items() if v > params["marker"]),
            key=lambda pv: (pv[1], pv[0]),
        )
        if len(rows) > params["size"]:
            last = rows[params["size"] - 1][1]
            rows = [pv for pv in rows if pv[1] <= last]
        return [{"path": p, "v": v} for p, v in rows]

    return SimpleNamespace(_ch=SimpleNamespace(query_all=query_all))


async def _all_batches(repo: Any, tables: list[str], size: int) -> list[list[tuple[str, int]]]:
    marker, out = 0, []
    while batch := await store_fill._next_batch(repo, "o", "n", tables, marker, size):
        out.append(batch)
        marker = max(v for _p, v in batch)
    return out


async def test_a_file_a_cut_table_has_not_returned_is_not_passed_by_the_marker() -> None:
    """Batch size two; table A holds x=1, y=2, z=3 and table B holds x=10, y=11 (the same two
    files): each query returns x and y, and a marker at 11 would leave z out for good."""
    repo = _repo({"a": {"x": 1, "y": 2, "z": 3}, "b": {"x": 10, "y": 11}})

    batches = await _all_batches(repo, ["a", "b"], 2)

    assert [[p for p, _v in b] for b in batches] == [["x", "y"], ["z", "x"], ["y"]]
    assert [max(v for _p, v in b) for b in batches] == [2, 10, 11], "the marker never leaps"


async def test_tables_none_of_which_is_cut_give_one_batch() -> None:
    repo = _repo({"a": {"x": 1}, "b": {"bx": 10}})

    assert await _all_batches(repo, ["a", "b"], 5) == [[("x", 1), ("bx", 10)]]
