"""A helper can decide whether the getter sees the first update or the last."""

from __future__ import annotations

import pytest

from server.code.domain.units import CodeUnit
from tests.unit.test_code_ranked_calls import _order
from tests.unit.test_code_related_methods import _state
from tests.unit.test_code_search_called_helpers import _Packets, _row

_QUERY = "I call queue.Push(1) and queue.Push(2). What does queue.First() return?"
_PREFIX = "/.jobs::Queue::"
_FILE = "jobs/queue.go"
_STORE = """func (q *Queue) store(i int) *Queue {
    q.items = append(q.items, i)
    return q
}
"""
_PUSH = """func (q *Queue) Push(i int) *Queue {
    if i < 0 {
        return q
    }
    return q.store(i)
}
"""


def _case():
    repo = _Packets()
    repo.defs = [
        _row(_PREFIX + "First", 3, "func (q *Queue) First() int { return q.items[0] }\n", _FILE),
        _row(_PREFIX + "Push", 6, _PUSH, _FILE),
        _row(_PREFIX + "store", 17, _STORE, _FILE),
    ]
    repo.root = repo.defs[1]
    repo.calls = [(1, 2, 10)]
    st = _state()
    st.model = "fake-embed"
    rows = [
        *repo.defs[:2],
        *[
            _row(f"/.jobs::Spare{i}", 24 + i, f"func Spare{i}() int {{ return 0 }}\n", _FILE)
            for i in range(6)
        ],
    ]
    units = [
        CodeUnit(
            unit_id=str(row["chunk_id"]),
            path=row["path"],
            kind="function",
            start_line=row["start_line"],
            end_line=row["end_line"],
            symbol=row["scope"],
            body=row["content"],
            score=1 / rank,
            vector_rank=rank,
            lexical_rank=rank + 1,
            via="both",
        )
        for rank, row in enumerate(rows, 1)
    ]
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in units}
    return repo, st, units


@pytest.mark.parametrize("depth", [5, 8])
async def test_pair_keeps_the_method_that_changes_the_value(depth: int) -> None:
    repo, st, rows = _case()
    order = await _order(repo, st, rows, _QUERY, depth)
    assert st.body_group == tuple(u.unit_id for u in rows[:2])
    assert [u.unit_id for u in order[:2]] == [u.unit_id for u in rows[:2]]
    assert [u.body for u in order[:2]] == [u.body for u in rows[:2]]
    assert order[2].body == _STORE and order[2].via == "connectivity"
    assert [u.unit_id for u in order[3:]] == [u.unit_id for u in rows[2:]]
    assert st.work["called_helpers"] == 1
