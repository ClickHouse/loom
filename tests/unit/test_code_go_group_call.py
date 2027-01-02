"""A helper can decide whether the getter sees the first update or the last."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest

from server.code.app.search.go_effect import place_go_effect
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.observability import degradations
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


def _case() -> tuple[_Packets, _SearchState, list[CodeUnit]]:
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
    assert st.supporting_ids == (order[2].unit_id,)
    assert repo.reads == [rows[1].symbol]
    assert [u.score for u in order] == sorted((u.score for u in order), reverse=True)


async def test_cursor_and_body_budget_keep_the_public_pair_first() -> None:
    repo, st, rows = _case()
    order = await _order(repo, st, rows, _QUERY, 4)
    repeat, retry, fresh = _case()
    later = await _order(repeat, retry, fresh, _QUERY.replace(" ", "\n"), 8)
    assert order[:4] + later[4:] == order == later
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*order[:3], *cards[3:]]))
    await _serve_page(
        cast(Any, repo),
        "acme",
        "code-packets",
        st,
        order,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert sum(map(estimate_unit_tokens, st.result.units)) <= cap
    assert [u.body for u in st.result.units[:3]] == [rows[0].body, _PUSH, _STORE]


@pytest.mark.parametrize(
    "reason",
    [
        "other",
        "field",
        "missing",
        "many",
        "partial",
        "reserved",
        "hidden",
        "group",
        "shadow",
        "comment",
        "value",
        "prior",
        "other_path",
    ],
)
async def test_unrelated_pairs_do_not_read_edges(reason: str) -> None:
    repo, st, rows = _case()
    st.body_group = tuple(u.unit_id for u in rows[:2])
    duplicates = []
    caller = rows[1]
    query = _QUERY
    match reason:
        case "other":
            query = _QUERY.replace("queue.First", "other.First")
        case "field":
            caller.body = _PUSH.replace("q.store", "q.sub.store")
        case "missing":
            del st.ranked_symbols[rows[0].unit_id]
        case "many":
            st.ranked_symbols[caller.unit_id].append("other")
        case "partial":
            caller.elided = True
        case "reserved":
            st.supporting_ids = (rows[-1].unit_id,)
        case "hidden":
            duplicates = [caller.model_copy(update={"symbol": _PREFIX + "store"})]
        case "group":
            st.body_group = ()
        case "shadow":
            caller.body = _PUSH.replace("return q.store(i)", "q := other; return q.store(i)")
        case "comment":
            caller.body = _PUSH.replace("return q.store(i)", "return q // return q.store(i)")
        case "value":
            caller.body = _PUSH.replace("*Queue)", "Queue)")
        case "prior":
            st.work["called_helpers_ms"] = 1
        case "other_path":
            caller.path = "other.go"
    order = await place_go_effect(
        cast(Any, repo), "acme", "code-packets", st, rows, query, duplicates
    )
    assert order is rows and not repo.reads


@pytest.mark.parametrize(
    "reason",
    [
        "reader",
        "caller",
        "field",
        "comment",
        "shadow",
        "value",
        "other_file",
        "other_type",
        "line",
        "duplicate",
        "absent",
    ],
)
async def test_require_a_live_write_to_the_same_field(reason: str) -> None:
    repo, st, rows = _case()
    helper = repo.defs[-1]
    match reason:
        case "reader":
            repo.defs[0]["content"] = repo.defs[0]["content"].replace("items", "pending")
        case "caller":
            repo.defs[1]["content"] = _PUSH.replace("i < 0", "i < 1")
        case "field":
            helper["content"] = _STORE.replace("q.items", "q.saved")
        case "comment":
            helper["content"] = _STORE.replace("q.items =", "// q.items =")
        case "shadow":
            helper["content"] = _STORE.replace("q.items =", "q := other; q.items =")
        case "value":
            helper["content"] = _STORE.replace("*Queue)", "Queue)")
        case "other_file":
            helper["path"] = "elsewhere/client.go"
        case "other_type":
            helper["scope"] = "/.jobs::Tree::store"
        case "line":
            repo.calls = [(1, 2, 8)]
        case "duplicate":
            repo.calls *= 2
        case "absent":
            repo.calls = []
    with degradations.scoped():
        order = await _order(repo, st, rows, _QUERY, 5)
        if reason in {"reader", "caller"}:
            assert not degradations.keepable()
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.supporting_ids and "called_helpers" not in st.work


async def test_deadline_preserves_the_pair_and_keeps_it_out_of_the_cache() -> None:
    repo, st, rows = _case()
    st.body_group = tuple(u.unit_id for u in rows[:2])
    st.result.budget = Mock(spec=Budget)
    st.result.budget.left_ms.return_value = 0
    with degradations.scoped():
        out = await place_go_effect(cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, [])
        assert not degradations.keepable()
    assert out is rows and not repo.reads and st.work["called_helpers_deadline"] == 1


async def test_a_read_refusal_reaches_the_caller() -> None:
    repo, st, rows = _case()
    with (
        patch.object(repo, "edges_for_symbols", AsyncMock(side_effect=PermissionError)),
        pytest.raises(PermissionError),
    ):
        await _order(repo, st, rows, _QUERY, 5)


async def test_a_named_result_keeps_its_slot_when_the_helper_enters_the_page() -> None:
    repo, st, rows = _case()
    query = "With Spare1, " + _QUERY
    # File saturation already discounts the slots before the graph read.
    plain, state, original = _case()
    plain.calls = []
    baseline = await _order(plain, state, original, query, 4)
    order = await _order(repo, st, rows, query, 4)
    assert order[2].body == _STORE
    assert order[3].unit_id == rows[3].unit_id
    assert order[4].unit_id == rows[2].unit_id
    assert [u.score for u in order] == [u.score for u in baseline] + [baseline[-1].score]


@pytest.mark.parametrize(
    "body",
    [
        "q.items, q.next = nil, 0; return 7",
        "q.next, q.items = 0, nil; return 7",
        "q.items = nil; return 7",
        "return holder.\n    q.items[0]",
        "return holder. /* outer */ q.items[0]",
    ],
)
async def test_writing_a_field_or_reading_a_different_receiver_is_insufficient(body: str) -> None:
    repo, st, rows = _case()
    code = rows[0].body.replace("return q.items[0]", body)
    rows[0].body = repo.defs[0]["content"] = code
    rows[0].end_line = repo.defs[0]["end_line"] = rows[0].start_line + len(code.splitlines()) - 1
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not repo.reads


@pytest.mark.parametrize("joiner", ["\n    ", " /* nested */ "])
async def test_a_selector_can_continue_after_a_dot(joiner: str) -> None:
    repo, st, rows = _case()
    code = _STORE.replace("q.items =", f"holder.{joiner}q.items =")
    repo.defs[2]["content"] = code
    repo.defs[2]["end_line"] = 17 + len(code.splitlines()) - 1
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]


@pytest.mark.parametrize(
    "rebind",
    [
        "q, slots[0] = &Queue{}, q",
        "q, holder.queue = holder.queue, q",
        "(q) = new(Queue)",
        "replace(&q)",
    ],
)
async def test_a_rebound_receiver_can_store_a_value_on_a_different_queue(rebind: str) -> None:
    repo, st, rows = _case()
    repo.defs[2]["content"] = _STORE.replace("q.items =", f"{rebind}; q.items =")
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.supporting_ids and "called_helpers" not in st.work


@pytest.mark.parametrize(
    ("index", "text"),
    [
        (0, "func (q *Queue) First() func() int { return func() int { return q.items[0] } }\n"),
        (
            1,
            "func (q *Queue) Push(i int) func() *Queue {\n"
            "    return func() *Queue { return q.store(i) }\n"
            "}\n",
        ),
        (
            2,
            "func (q *Queue) store(i int) *Queue {\n"
            "    later := func () { q.items = append(q.items, i) }\n"
            "    schedule(later)\n"
            "    return q\n"
            "}\n",
        ),
    ],
)
async def test_an_inner_function_can_run_after_the_observation(index: int, text: str) -> None:
    repo, st, rows = _case()
    method = repo.defs[index]
    end = method["start_line"] + len(text.splitlines()) - 1
    method.update(content=text, end_line=end)
    if index < 2:
        rows[index].body = text
        rows[index].end_line = end
    if index == 1:
        repo.calls = [(1, 2, 7)]
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.supporting_ids and "called_helpers" not in st.work
