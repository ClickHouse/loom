"""Keep a Go update with the reads that reveal its effects."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_go_method_path import _fill, _pin, _unit
from tests.unit.test_code_related_methods import _order, _state

_LOAD = (
    "I created dst with pack.OpenLog(12) and defined my own format. "
    'After dst.Load([]string{"red", "green"}), what does dst.Names() return '
    "and what does dst.Count() report?"
)
_VISIT = (
    "I define two queues on a fresh pack.EventLog. I set out.Sorted = false, "
    'then call out.Record("red") and out.Record("blue"). '
    "What sequence of names will my callback see with out.Pending and out.All?"
)


def _load() -> list[CodeUnit]:
    return [
        _unit(
            "EventLog::Load",
            """func (j *EventLog) Load(items []string) error {
    j.names = nil
    j.count = 0
    accept := func(s string) bool { return j.valid(s) }
    err := j.collect(items, accept)
    return err
}""",
            1,
        ),
        _unit("OpenLog", "func OpenLog(n int) *EventLog { return &EventLog{limit: n} }", 10),
        _unit("display", "func display() {}", 11, "display_test.go"),
        _unit("EventLog::Count", "func (j *EventLog) Count() int { return j.count }", 12),
        *_fill(),
        _unit(
            "EventLog::collect",
            """func (j *EventLog) collect(items []string, accept test) error {
    for _, item := range items {
        if accept(item) {
            j.names = append(j.names, item)
            j.count = len(j.names)
        }
    }
    return nil
}""",
            40,
        ),
        _unit("EventLog::Names", "func (j *EventLog) Names() []string { return j.names }", 60),
    ]


def _visitors() -> list[CodeUnit]:
    def visitor(name: str, field: str, line: int) -> CodeUnit:
        return _unit(
            f"EventLog::{name}",
            f"""func (j *EventLog) {name}(fn func(*Entry)) {{
    var items []*Entry
    if j.Sorted {{
        items = j.sorted{field}
    }} else {{
        items = j.{field}
    }}
    for _, item := range items {{
        fn(item)
    }}
}}""",
            line,
        )

    return [
        visitor("All", "entries", 1),
        _unit(
            "EventLog",
            "type EventLog struct {\n" + "".join(f"    extra{i} int\n" for i in range(40)) + "}",
            100,
        ),
        visitor("Pending", "pending", 15),
        _unit("All", "func All(fn func(*Entry)) { standard.All(fn) }", 26),
        *_fill(),
        _unit(
            "EventLog::Record",
            "func (j *EventLog) Record(name string) { j.pending = append(j.pending, find(name)) }",
            40,
        ),
        _unit(
            "EventLog::Register",
            "func (j *EventLog) Register(e *Entry) { j.entries = append(j.entries, e) }",
            50,
        ),
    ]


@pytest.mark.parametrize("k", [1, 3, 5, 10])
async def test_the_private_update_that_feeds_two_accessors_survives_a_cursor_retry(k: int) -> None:
    rows = _load()
    state = _state()
    _pin(state, rows[1])
    order = await _order(state, rows, _LOAD, k=k)
    assert [u.unit_id for u in order[:5]] == [
        "EventLog::Load",
        "OpenLog",
        "EventLog::collect",
        "EventLog::Count",
        "EventLog::Names",
    ]
    assert state.result.pool == order
    assert [u.score for u in order] == [u.score for u in rows]
    assert {u.unit_id: u.lexical_rank for u in rows} == {u.unit_id: u.lexical_rank for u in order}


async def test_each_visitor_gets_the_append_that_explains_its_iteration_order() -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    order = await _order(state, rows, _VISIT)
    assert order[:3] == rows[:3]
    assert [u.unit_id for u in order[3:5]] == ["EventLog::Record", "EventLog::Register"]
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [order[0], cards[1], *order[2:5]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_VISIT,
    )
    assert [u.elided for u in state.result.units] == [False, True, False, False, False]
    assert state.result.tokens_returned <= cap


async def test_visitors_can_iterate_the_field_directly() -> None:
    rows, state = _visitors(), _state()
    for i, name, field in ((0, "All", "entries"), (2, "Pending", "pending")):
        rows[i] = _unit(
            f"EventLog::{name}",
            f"func (q *EventLog) {name}(visit func(*Entry)) {{ "
            f"for _, e := range q.{field} {{ visit(e) }} }}",
            rows[i].start_line,
        )
    query = _VISIT.replace("I set out.Sorted = false, then", "I")
    order = await place_related(state, rows, query, [])
    assert [u.unit_id for u in order[3:5]] == ["EventLog::Record", "EventLog::Register"]


@pytest.mark.parametrize(
    "query",
    [
        _LOAD.replace("pack.OpenLog", "alt.OpenLog"),
        _LOAD.replace("dst.Count", "other.Count"),
        _LOAD.replace("dst.Load", "other.Load"),
        _LOAD.replace("After", "Before"),
        _LOAD.replace("After", "I reassign dst = other. After"),
        _LOAD.replace("After", "I call dst.Clear(). After"),
        _LOAD.replace("After", "I call pack.Clear(dst). After"),
        _LOAD.replace("After", "I call Clear(dst). After"),
        _LOAD.replace("After", "I call old.dst.Load(items). After"),
        _LOAD + " Where is it defined?",
        "List its callers. " + _LOAD,
    ],
)
async def test_other_calls_and_source_requests_do_not_move_the_page(query: str) -> None:
    rows = _load()
    assert await place_related(_state(), rows, query, []) is rows


@pytest.mark.parametrize(
    ("i", "old", "new"),
    [
        (0, "j.collect", "other.collect"),
        (0, "j.collect", "other.j.collect"),
        (0, "err :=", "j = other; err :="),
        (0, "err := j.collect(items, accept)", "later := func() { j.collect(items, accept) }"),
        (0, "err := j.collect", "go j.collect"),
        (0, "return err", "j.names = nil; return err"),
        (1, "*EventLog", "*Archive"),
        (-2, "*EventLog", "EventLog"),
        (-2, "j.count =", "other.count ="),
        (-2, "j.names =", "// j.names ="),
        (-2, "j.count = len(j.names)", "write := func() { j.count = len(j.names) }"),
        (-2, "for _,", "j := other; for _,"),
        (-1, "j.names", "j.archive"),
    ],
)
async def test_only_the_same_receiver_can_explain_both_reads(i: int, old: str, new: str) -> None:
    rows = _load()
    rows[i].body = rows[i].body.replace(old, new)
    assert await place_related(_state(), rows, _LOAD, []) is rows


@pytest.mark.parametrize("index", [0, 1, 3, -1, -2])
async def test_a_hidden_duplicate_or_missing_body_cannot_supply_the_path(index: int) -> None:
    rows = _load()
    hidden = rows[index].model_copy(update={"unit_id": "duplicate"})
    assert await place_related(_state(), rows, _LOAD, [hidden]) is rows
    rows[index].elided = True
    assert await place_related(_state(), rows, _LOAD, []) is rows


@pytest.mark.parametrize(
    ("i", "old", "new"),
    [
        (0, "fn(item)", "audit(item)"),
        (0, "items = j.entries", "items = other.entries"),
        (0, "range items", "range other"),
        (0, "for _,", "items = alternate; for _,"),
        (0, "if j.Sorted", "fn = other; if j.Sorted"),
        (1, "type EventLog", "type Other"),
        (-1, "j.entries = append(j.entries", "j.pending = append(j.pending"),
        (-1, "append(j.entries", "append(other.entries"),
        (-1, "*EventLog", "EventLog"),
    ],
)
async def test_the_two_callbacks_must_iterate_distinct_receiver_fields(
    i: int, old: str, new: str
) -> None:
    rows = _visitors()
    rows[i].body = rows[i].body.replace(old, new)
    assert await place_related(_state(), rows, _VISIT, []) is rows


async def test_an_ambiguous_appender_or_another_package_keeps_the_ranking() -> None:
    rows = _visitors()
    rows.append(
        _unit(
            "EventLog::More",
            "func (j *EventLog) More(e *Entry) { j.entries = append(j.entries, e) }",
            80,
        )
    )
    assert await place_related(_state(), rows, _VISIT, []) is rows
    rows.pop()
    rival = rows[1].model_copy(
        update={"symbol": "elsewhere.pack::EventLog", "path": "elsewhere/j.go", "unit_id": "alt"}
    )
    assert await place_related(_state(), rows, _VISIT, [rival]) is rows


@pytest.mark.parametrize("set_up", ["partial", "reranked", "other_pin", "hidden_namespace"])
async def test_only_an_unconstrained_first_page_can_change(set_up: str) -> None:
    state, rows = _state(), _load()
    hidden = []
    if set_up == "partial":
        state.result.legs_timed_out = ["lexical"]
    elif set_up == "reranked":
        state.reranked = frozenset({rows[0].unit_id})
    elif set_up == "other_pin":
        _pin(state, rows[2])
    else:
        hidden.append(rows[3].model_copy(update={"namespace": "other"}))
    assert await place_related(state, rows, _LOAD, hidden) is rows
    assert not state.body_group
