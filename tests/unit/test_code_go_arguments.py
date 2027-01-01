"""A Go dispatcher can choose which value reaches an output callback."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_go_method_path import _pin, _unit
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    "I use a pack.Catalog. I call c.Mute(42). "
    'After c.Run([]string{"@!New"}), what message does it print? Which items appear in c.List()?'
)
_SETUP = _unit(
    "Catalog::Mute",
    """Mute excludes the record from lists and enables its alert.
func (c *Catalog) Mute(id int) {
    rec := c.get(id)
    rec.Alert = id
    rec.Muted = true
}""",
    10,
).model_copy(update={"start_line": 11})
_TYPE = _unit("Catalog", "type Catalog struct { items []*Record }", 20)
_INIT = _unit("Catalog::Load", "func (c *Catalog) Load() {}", 21)
_OUTPUT = _unit(
    "Catalog::alert",
    """func (c *Catalog) alert(item *Record, key string) error {
    if item.Alert != 0 { log.Print(key, item.Alert) }
    return nil
}""",
    30,
)
_WRAPPER = _unit(
    "Catalog::List",
    """func (c *Catalog) List() string {
    return c.render(1)
}""",
    40,
)
_RENDER = _unit(
    "Catalog::render",
    """func (c *Catalog) render(width int) string {
    var str string
    c.each(func(item *Record) {
        if item.Muted { return }
        str += item.Key
    })
    return str
}""",
    50,
)
_ENTRY = _unit(
    "Catalog::Run",
    """func (c *Catalog) Run(rows []string) error {
    publish := func(label string, record *Record) error {
        return c.alert(record, label)
    }
    return c.walk(rows, publish)
}""",
    60,
)
_ROUTE = _unit(
    "Catalog::walk",
    """func (a *Catalog) walk(batch []string, send Action) error {
    for len(batch) > 0 {
        part := batch[0]
        batch = batch[1:]
        if len(part) == 0 || part[0] != '@' || len(part) == 1 { continue }
        if part[1] == '!' {
            if len(part) == 2 { break }
            return a.raw(part, send)
        } else {
            return a.canonical(part, send)
        }
    }
    return nil
}""",
    70,
)
_RAW = _unit(
    "Catalog::raw",
    """func (w *Catalog) raw(s string, emit Action) error {
    key := s[2:]
    rec := w.find(key)
    return emit(key, rec)
}""",
    90,
)
_CANONICAL = _unit(
    "Catalog::canonical",
    """func (w *Catalog) canonical(s string, emit Action) error {
    rec := w.find(s[1:])
    return emit(rec.Key, rec)
}""",
    100,
)
_POOL = [_SETUP, _INIT, _TYPE, _OUTPUT, _WRAPPER, _RENDER, _ENTRY, _CANONICAL, _RAW, _ROUTE]


@pytest.mark.parametrize(("text", "chosen"), [("@!New", _RAW), ("@New", _CANONICAL)])
@pytest.mark.parametrize(
    "question", ["Which items appear in c.List()?", "Will c.List() include the muted item?"]
)
async def test_literal_selects_the_callback_call_site_without_moving_pins(
    text: str, chosen: CodeUnit, question: str
) -> None:
    st = _state()
    _pin(st, _INIT, _TYPE)
    query = _QUERY.replace("@!New", text).replace("Which items appear in c.List()?", question)
    placed = await place_related(st, _POOL, query, [])
    assert placed[:4] == _POOL[:4]
    assert placed[4].unit_id == chosen.unit_id
    assert placed[4].lexical_rank == chosen.lexical_rank
    assert placed[5].unit_id == _WRAPPER.unit_id
    assert placed[6].unit_id == _ENTRY.unit_id
    assert [u.score for u in placed] == [u.score for u in _POOL]
    assert st.body_group == (_SETUP.unit_id, _OUTPUT.unit_id, chosen.unit_id)


async def test_a_free_slot_does_not_require_a_second_operation() -> None:
    rows = [_ENTRY, _TYPE, _INIT, _OUTPUT, _WRAPPER, _CANONICAL, _ROUTE, _RAW]
    query = 'With a pack.Catalog, what message is printed after c.Run([]string{"@!New"})?'
    st = _state()
    _pin(st, _TYPE, _INIT)
    placed = await place_related(st, rows, query, [])
    assert placed[4].unit_id == _RAW.unit_id
    assert st.body_group == (_ENTRY.unit_id, _OUTPUT.unit_id, _RAW.unit_id)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("@!New", "@!"),
        _QUERY.replace("@!New", "x!New"),
        _QUERY.replace("@!New", '@!New", "@Other'),
        _QUERY.replace("c.Run", "other.Run"),
        _QUERY.replace("pack.Catalog", "pack.Catalog and a pack.Library"),
        _QUERY.replace(
            'c.Run([]string{"@!New"})', """'c.Run([]string{"@!New"})' I call c.Run(rows)"""
        ),
        _QUERY.replace("c.List", "other.List"),
        _QUERY.replace("what message does it print? Which", "which"),
        _QUERY.replace("c.Run", "pack.Run"),
        _QUERY.replace("c.Mute(42)", "c.Mute(42); c = other"),
        _QUERY + " Which file defines c.Run?",
        _QUERY + " Where is c.List defined?",
        _QUERY + " Which method calls c.List()?",
        _QUERY + " See bundle.go?",
    ],
)
async def test_unresolved_questions_keep_their_original_order(query: str) -> None:
    st = _state()
    _pin(st, _INIT, _TYPE)
    assert await place_related(st, _POOL, query, []) is _POOL
    assert not st.body_group


@pytest.mark.parametrize(
    ("unit", "before", "after"),
    [
        (_ENTRY, "publish :=", "resizeToLen(rows)\n    publish :="),
        (_ENTRY, "publish :=", "c.len(rows)\n    publish :="),
        (_ENTRY, "publish :=", "rows[0] = other\n    publish :="),
        (_ENTRY, "publish :=", "rows = other\n    publish :="),
        (_ENTRY, "c.alert(record, label)", "c.alert(record, record.Key)"),
        (_ENTRY, "c.walk(rows, publish)", "c.walk(other, publish)"),
        (_ENTRY, "return c.walk", "publish = other\n    return c.walk"),
        (_ROUTE, "a.raw(part, send)", "other.raw(part, send)"),
        (_ROUTE, "a.raw(part, send)", "a.raw(part, other)"),
        (_ROUTE, "part[1] == '!'", "ready(part)"),
        (_RAW, "emit(key, rec)", "other(key, rec)"),
        (_RAW, "return emit", "emit = other\n    return emit"),
        (_RAW, "emit(key, rec)", "emit(key)"),
        (_RAW, "emit Action", "emit OtherAction"),
        (_OUTPUT, "key string", "key int"),
        (_OUTPUT, "item.Alert", "item.Pending"),
        (_RENDER, "item.Muted", "item.Pending"),
        (_WRAPPER, "return c.render(1)", "return c.render(1) + extra"),
    ],
)
async def test_unproven_edges_and_active_wrappers_keep_the_named_method(
    unit: CodeUnit, before: str, after: str
) -> None:
    rows = _POOL.copy()
    rows[rows.index(unit)] = _unit(unit.unit_id, unit.body.replace(before, after), unit.start_line)
    st = _state()
    _pin(st, _INIT, _TYPE)
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group


async def test_refill_pins_and_competing_declarations_keep_the_boundary() -> None:
    st = _state()
    _pin(st, _INIT, _TYPE)
    assert await place_related(st, _POOL, _QUERY, [], allow_callback=False) is _POOL
    assert await place_related(st, _POOL, _QUERY, [_ROUTE]) is _POOL
    _pin(st, _INIT, _TYPE, _WRAPPER)
    assert await place_related(st, _POOL, _QUERY, []) is _POOL
    assert not st.body_group


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("lists", "exports"),
        ("rec.Muted = true", "rec.Muted = true; rec.Muted = false"),
        ("rec.Muted = true", "if enabled { rec.Muted = true }"),
    ],
)
async def test_the_other_observation_needs_both_documentation_and_the_update(
    before: str,
    after: str,
) -> None:
    rows = _POOL.copy()
    rows[0] = _SETUP.model_copy(update={"body": _SETUP.body.replace(before, after)})
    st = _state()
    _pin(st, _INIT, _TYPE)
    assert await place_related(st, rows, _QUERY, []) is rows


async def test_a_range_can_pass_the_input_and_callback_to_the_same_method() -> None:
    rows = _POOL.copy()
    rows[-1] = _unit(
        "Catalog::walk",
        """func (w *Catalog) walk(files []string, publish Action) error {
    for _, path := range files {
        if path[0] == '#' {
            return w.raw(path, publish)
        }
    }
    return nil
}""",
        70,
    )
    st = _state()
    _pin(st, _INIT, _TYPE)
    placed = await place_related(st, rows, _QUERY.replace("@!New", "#xNew"), [])
    assert placed[4].unit_id == _RAW.unit_id


@pytest.mark.parametrize("size", [2, 5, 10])
async def test_the_retained_pool_includes_the_argument_source_at_any_page_size(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    st = _state()
    _pin(st, _INIT, _TYPE)
    order = await _order(st, _POOL, _QUERY, k=size)
    assert order[:4] == _POOL[:4]
    assert order[4].unit_id == _RAW.unit_id
    assert st.result.pool == order
    assert sorted(u.unit_id for u in order) == sorted(u.unit_id for u in _POOL)


async def test_the_body_budget_retains_both_observations_and_the_argument_source() -> None:
    st = _state()
    _pin(st, _INIT, _TYPE)
    order = await _order(st, _POOL, _QUERY)
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [order[0], *cards[1:3], *order[3:5]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert {u.unit_id for u in st.result.units if not u.elided} >= {
        _SETUP.unit_id,
        _OUTPUT.unit_id,
        _RAW.unit_id,
    }
    assert st.result.tokens_returned <= cap


async def test_an_expired_parser_budget_leaves_the_page_intact() -> None:
    st = _state()
    _pin(st, _INIT, _TYPE)
    st.result.budget = Budget(0)
    assert await place_related(st, _POOL, _QUERY, []) is _POOL
    assert not st.body_group
    assert st.result.budget.cut == ["Go callback"]


@pytest.mark.parametrize("method", [_RENDER, _RAW])
async def test_inconsistent_source_spans_do_not_form_a_path(method: CodeUnit) -> None:
    rows = _POOL.copy()
    rows[rows.index(method)] = _unit(method.unit_id, method.body, _OUTPUT.start_line)
    st = _state()
    _pin(st, _INIT, _TYPE)
    assert await place_related(st, rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "question",
    [
        "What width does c.List() use?",
        "Will c.List() include archived items?",
        "Which items appear in c.List() before I call c.Mute(42)?",
        "Which items appear in c.List() without the update?",
        "Will c.List() include the muted item? What width does c.List() use?",
    ],
)
async def test_the_setup_only_covers_a_later_membership_question(question: str) -> None:
    st = _state()
    _pin(st, _INIT, _TYPE)
    query = _QUERY.replace("Which items appear in c.List()?", question)
    assert await place_related(st, _POOL, query, []) is _POOL
    assert not st.body_group


@pytest.mark.parametrize(
    ("branch", "conditional_visit"),
    [
        ("if !includeMuted { if item.Muted { return } }", False),
        ("if other.Muted { return }", False),
        ("str += item.Key; if item.Muted { return }", False),
        ("if item.Muted { return }", True),
    ],
)
async def test_a_reader_needs_a_direct_guard_on_the_visited_item(
    branch: str, conditional_visit: bool
) -> None:
    rows = _POOL.copy()
    rows[4] = _WRAPPER.model_copy(
        update={"body": _WRAPPER.body.replace("render(1)", "render(true)")}
    )
    body = _RENDER.body.replace("width int", "includeMuted bool")
    if conditional_visit:
        body = body.replace("c.each(", "if !includeMuted { c.each(").replace("})", "}) }")
    rows[5] = _RENDER.model_copy(update={"body": body.replace("if item.Muted { return }", branch)})
    st = _state()
    _pin(st, _INIT, _TYPE)
    query = _QUERY.replace(
        "Which items appear in c.List()?", "Will c.List() include the muted item?"
    )
    assert await place_related(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("selection", "question"),
    [
        (
            "if !includeArchived && item.Archived { return }; str += item.Key",
            "Will c.List() include archived items?",
        ),
        (
            "if !includeArchived && item.Archived { return }; str += item.Key",
            "Which items appear in c.List()?",
        ),
        (
            "if includeArchived || !item.Archived { str += item.Key }",
            "Which items appear in c.List()?",
        ),
        ("if item.Archived { return }; str += item.Key", "Which items appear in c.List()?"),
    ],
)
async def test_a_second_filter_needs_the_readers_own_arguments(
    selection: str, question: str
) -> None:
    rows = _POOL.copy()
    rows[4] = _WRAPPER.model_copy(
        update={"body": _WRAPPER.body.replace("render(1)", "render(false)")}
    )
    body = _RENDER.body.replace("width int", "includeArchived bool")
    rows[5] = _RENDER.model_copy(update={"body": body.replace("str += item.Key", selection)})
    st = _state()
    _pin(st, _INIT, _TYPE)
    query = _QUERY.replace("Which items appear in c.List()?", question)
    assert await place_related(st, rows, query, []) is rows
    assert not st.body_group


def _list_reader(tail: str) -> list[CodeUnit]:
    rows = _POOL.copy()
    buffer = "out := new(bytes.Buffer)" if "out.String()" in tail else ""
    rows[5] = _unit(
        "Catalog::render",
        f"""func (c *Catalog) render(limit int) string {{
    var keys []string
    {buffer}
    c.each(func(item *Record) {{
        if item.Muted {{ return }}
        keys = append(keys, item.Key)
    }})
    {tail}
}}""",
        45,
    )
    return rows


@pytest.mark.parametrize(
    "tail",
    [
        'if len(keys) > limit { keys = keys[:limit] }; return strings.Join(keys, ",")',
        'return strings.Join(keys[:limit], ",")',
        'keys = keys[1:]; return strings.Join(keys, ",")',
        'keys = append(keys, "extra"); return strings.Join(keys, ",")',
        'c.each(func(item *Record) { keys = append(keys, item.Key) }); return strings.Join(keys, ",")',
        "for i, key := range keys { if i < limit { fmt.Fprintln(out, key) } }; return out.String()",
        "for _, key := range keys { fmt.Fprintln(out, key[:limit]) }; return out.String()",
        "for _, key := range keys { fmt.Fprintln(out, trim(key, limit)) }; return out.String()",
        "for _, key := range keys { fmt.Fprintln(out, key, keys[:limit]) }; return out.String()",
        "for _, key := range keys { fmt.Fprintln(out, key, reset(out, limit)) }; return out.String()",
    ],
)
async def test_postprocessing_can_change_the_collection_selected_by_a_reader(tail: str) -> None:
    rows = _list_reader(tail)
    st = _state()
    _pin(st, _INIT, _TYPE)
    assert await place_related(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "tail",
    [
        'return strings.Join(keys, ",")',
        """for _, key := range keys {
        cut := strings.Index(key, "=")
        fmt.Fprintln(out, key[:cut], format(limit, key[cut+1:]))
    }
    return out.String()""",
    ],
)
async def test_formatting_can_emit_every_collected_item(tail: str) -> None:
    rows = _list_reader(tail)
    st = _state()
    _pin(st, _INIT, _TYPE)
    placed = await place_related(st, rows, _QUERY, [])
    assert placed[4].unit_id == _RAW.unit_id
    assert st.body_group == (_SETUP.unit_id, _OUTPUT.unit_id, _RAW.unit_id)
