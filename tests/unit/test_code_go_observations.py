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
    "setup",
    [
        "I use pack.EventLog as input. My output out is a pack.Archive.",
        "I use pack.EventLog as input and pack.Archive as output.",
        "I use pack.EventLog as input. My output out is an Archive.",
    ],
)
async def test_an_input_type_does_not_bind_the_output_receiver(setup: str) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    for i, name in enumerate(("All", "Pending"), 3):
        rows[i] = _unit(
            f"Archive::{name}",
            f"func (a *Archive) {name}(fn func(*Entry)) {{ for _, e := range a.list {{ fn(e) }} }}",
            i + 60,
        )
    query = _VISIT.replace("I define two queues on a fresh pack.EventLog.", setup)
    assert await _order(state, rows, query) == rows
    assert not state.body_group


@pytest.mark.parametrize("setting", ["false", "false, then out.Sorted = true", "unknown"])
async def test_an_appender_to_another_branch_cannot_displace_the_selected_writer(
    setting: str,
) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    rows[-1].body = rows[-1].body.replace("j.entries", "j.sortedentries")
    rows[3] = _unit("EventLog::Set", "func (j *EventLog) Set(e []*Entry) { j.entries = e }", 65)
    assert await _order(state, rows, _VISIT.replace("false", setting)) == rows
    assert not state.body_group


@pytest.mark.parametrize(
    ("condition", "value", "selected"),
    [("j.Sorted", "true", True), ("!j.Sorted", "false", True), ("!j.Sorted", "true", False)],
)
async def test_only_the_configured_visitor_branch_contributes_a_writer(
    condition: str, value: str, selected: bool
) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    for i in (0, 2):
        rows[i].body = rows[i].body.replace("j.Sorted", condition)
    for i, field in ((-2, "pending"), (-1, "entries")):
        rows[i].body = rows[i].body.replace(f"j.{field}", f"j.sorted{field}")
    order = await _order(state, rows, _VISIT.replace("false", value))
    assert (order[4].unit_id == "EventLog::Register") is selected


@pytest.mark.parametrize(
    ("index", "old", "new"),
    [
        (0, "if j.Sorted", "j.Sorted = true; if j.Sorted"),
        (-2, "j.pending =", "j.Sorted = true; j.pending ="),
        (0, "if j.Sorted", "j.ready, j.Sorted = true, true; if j.Sorted"),
        (-2, "j.pending =", "j.Sorted, j.ready = true, true; j.pending ="),
        (-2, "j.pending =", "j.ready, j.Sorted = true, true; j.pending ="),
    ],
)
async def test_a_changed_option_cannot_select_the_writer(index: int, old: str, new: str) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    rows[index].body = rows[index].body.replace(old, new)
    assert await _order(state, rows, _VISIT) == rows


@pytest.mark.parametrize(
    "change",
    [
        "j.Sorted = true",
        "j.ready, j.Sorted = true, true",
        "j.Sorted, j.ready = true, true",
        "*j = EventLog{Sorted: true}",
        "(*j) = replacement",
        "err, *j = nil, replacement",
        "*j, err = replacement, nil",
    ],
)
async def test_a_helper_writing_only_the_option_can_change_both_visitors(change: str) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    rows[-2].body = rows[-2].body.replace("j.pending =", "j.enableSort(); j.pending =")
    rows[3] = _unit("EventLog::enableSort", f"func (j *EventLog) enableSort() {{ {change} }}", 26)
    assert await _order(state, rows, _VISIT) == rows
    assert not state.body_group


async def test_a_helper_can_read_an_option_without_changing_it() -> None:
    rows = _visitors()
    rows[3] = _unit(
        "EventLog::enabled", "func (j *EventLog) enabled() bool { return j.Sorted }", 26
    )
    order = await place_related(_state(), rows, _VISIT, [])
    assert [u.unit_id for u in order[3:5]] == ["EventLog::Record", "EventLog::Register"]


async def test_a_boolean_expression_is_not_a_known_option() -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    query = _VISIT.replace("false", "false || enabled")
    assert await _order(state, rows, query) == rows


@pytest.mark.parametrize("source", ["branch", "local", "direct"])
async def test_a_visitor_rebuilding_its_input_keeps_the_snapshot(source: str) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    write = "j.entries = j.snapshot(); "
    if source == "branch":
        rows[0].body = rows[0].body.replace("var items", write + "var items")
    else:
        setup = "var items []*Entry; items = j.entries\n" if source == "local" else ""
        sequence = "items" if setup else "j.entries"
        rows[0] = _unit(
            "EventLog::All",
            f"func (j *EventLog) All(fn func(*Entry)) {{ {write}{setup}"
            f"for _, item := range {sequence} {{ fn(item) }} }}",
            1,
        )
    rows[3] = _unit(
        "EventLog::snapshot",
        "func (j *EventLog) snapshot() []*Entry { return slices.Clone(j.pending) }",
        26,
    )
    assert await _order(state, rows, _VISIT) == rows
    assert not state.body_group


@pytest.mark.parametrize(
    "write",
    [
        "j.entries = append(j.entries, e)",
        "j.entries=append(j.entries,e)",
        "j.entries = []*Entry{e}",
    ],
)
async def test_a_fluent_writer_competes_even_if_it_cannot_join_the_group(write: str) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    rows[-2].body = rows[-2].body.replace("j.pending =", "j.publish(find(name)); j.pending =")
    rows[3] = _unit(
        "EventLog::publish",
        f"func (j *EventLog) publish(e *Entry) *EventLog {{ {write}; return j }}",
        26,
    )
    assert await _order(state, rows, _VISIT) == rows
    assert not state.body_group


@pytest.mark.parametrize(
    "write",
    [
        "j.sortedentries, j.entries = nil, j.pending",
        "j.entries, j.sortedentries = j.pending, nil",
        "j.sortedentries, j.entries, j.ready = nil, j.pending, true",
        "j.entries, dst[0] = j.pending, nil",
        "j.entries, *dst = j.pending, nil",
        "(j.entries), dst[0] = j.pending, nil",
        "j.ready, (j.entries) = true, j.pending",
    ],
)
async def test_every_destination_can_replace_the_iterated_list(write: str) -> None:
    rows, state = _visitors(), _state()
    _pin(state, rows[1])
    rows[-2].body = rows[-2].body.replace("j.pending =", "j.publish(); j.pending =")
    rows[3] = _unit("EventLog::publish", f"func (j *EventLog) publish() {{ {write} }}", 26)
    assert await _order(state, rows, _VISIT) == rows
    assert not state.body_group


async def test_a_writer_hidden_by_deduplication_can_still_compete() -> None:
    rows = _visitors()
    candidate = _unit(
        "EventLog::publish",
        "func (j *EventLog) publish(e *Entry) { j.entries = append(j.entries, e) }",
        52,
    )
    rows.insert(3, candidate)
    duplicate = candidate.model_copy(update={"unit_id": "part"})
    assert await place_related(_state(), rows, _VISIT, [duplicate]) is rows


async def test_a_comment_or_an_inactive_cache_write_is_not_a_competing_writer() -> None:
    rows = _visitors()
    rows[0].body = rows[0].body.replace("var items", "j.sortedentries = nil; var items")
    rows.insert(
        3,
        _unit(
            "EventLog::publish",
            "func (j *EventLog) publish() *EventLog { "
            "/* j.entries = append(j.entries, e) */ return j }",
            52,
        ),
    )
    order = await place_related(_state(), rows, _VISIT, [])
    assert [u.unit_id for u in order[3:5]] == ["EventLog::Record", "EventLog::Register"]


@pytest.mark.parametrize("step", ["j.Reset()", "clear := j.Reset; clear()", "j.Replace()"])
async def test_a_later_receiver_call_can_overwrite_the_update(step: str) -> None:
    rows, state = _load(), _state()
    _pin(state, rows[1])
    rows[0].body = rows[0].body.replace("return err", f"{step}; return err")
    rows[2] = _unit(
        "EventLog::Reset", "func (j *EventLog) Reset() { j.names = nil; j.count = 0 }", 11
    )
    assert await _order(state, rows, _LOAD) == rows
    assert not state.body_group


@pytest.mark.parametrize(
    "statements",
    [
        "err := j.finish(j.collect(items, accept))",
        "err := checks[j.collect(items, accept)]()",
        "finish := j.finish; err := j.collect(items, accept); err = finish(err)",
        "finish := (j.finish); err := j.collect(items, accept); err = finish(err)",
        "finish, _ := j.finish, true; err := j.collect(items, accept); err = finish(err)",
        "reset := func() { j.finish(nil) }; err := j.collect(items, accept); reset()",
        "var reset = func() { j.finish(nil) }; err := j.collect(items, accept); reset()",
        "err := j.collect(items, accept); accept(items[0])",
        "later := accept; err := j.collect(items, accept); later(items[0])",
    ],
)
async def test_a_saved_or_outer_call_can_run_after_the_delegated_update(statements: str) -> None:
    rows, state = _load(), _state()
    _pin(state, rows[1])
    rows[0].body = rows[0].body.replace("err := j.collect(items, accept)", statements)
    rows[2] = _unit(
        "EventLog::finish",
        "func (j *EventLog) finish(err error) error { "
        "j.names = j.validated; j.count = len(j.names); return err }",
        11,
    )
    assert await _order(state, rows, _LOAD) == rows
    assert not state.body_group


async def test_a_saved_closure_can_clear_the_fields_after_the_update() -> None:
    rows, state = _load(), _state()
    _pin(state, rows[1])
    rows[0].body = rows[0].body.replace(
        "err := j.collect(items, accept)",
        "reset := func() { j.Reset() }; err := j.collect(items, accept); reset()",
    )
    rows[2] = _unit(
        "EventLog::Reset", "func (j *EventLog) Reset() { j.names = nil; j.count = 0 }", 11
    )
    assert await _order(state, rows, _LOAD) == rows
    assert not state.body_group


async def test_reporting_an_error_through_a_read_only_getter_keeps_the_update() -> None:
    rows, state = _load(), _state()
    _pin(state, rows[1])
    rows[0].body = rows[0].body.replace(
        "return err", "if err != nil { report(j.Stream(), err) }; return err"
    )
    rows.append(
        _unit(
            "EventLog::Stream",
            "func (j *EventLog) Stream() io.Writer { "
            "if j.stream == nil { return os.Stderr }; return j.stream }",
            61,
        )
    )
    order = await _order(state, rows, _LOAD)
    assert order[2].unit_id == "EventLog::collect"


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
        (0, "err := j.collect", "defer j.Reset(); err := j.collect"),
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
