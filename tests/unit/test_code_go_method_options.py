"""Keep the call and its option handling beside the setup in a long private method."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_go_method_path import _pin, _unit
from tests.unit.test_code_related_methods import _state

_QUERY = (
    'I have a field Name string tagged `csv:"name,trim"`. '
    "I call csv.NewReader().Read(&row, values). What does the field contain?"
)
_SETUP = """func (r *Reader) read(target any) {
    if !target.Valid() {
        target.Init()
    }
"""
_PUBLIC = """func (r *Reader) Read(target interface{}, data []string) {
    for _, field := range data {
        r.read(target)
    }
    r.trimSpaces(target)
}
"""
_OPTION = """func (r *Reader) trimSpaces(target any) {
    if target.trim {
        target.Text = strip(target.Text)
    }
}
"""


def _page() -> list[CodeUnit]:
    helper = (
        _SETUP
        + "    t := target.Type()\n"
        + "    if t.Kind() == reflect.Slice {\n"
        + "        items := reflect.MakeSlice(t, 0, 1)\n"
        + "        items = reflect.Append(items, next())\n" * 50
        + "        target.Set(items)\n    }\n}\n"
    )
    return [
        _unit("Reader::read", helper, 10),
        _unit("NewReader", "func NewReader() *Reader { return &Reader{} }\n", 150),
        _unit("Reader::Read", _PUBLIC, 170),
        _unit("Reader::trimSpaces", _OPTION, 190),
        _unit("Ignored", "func Ignored() {}\n", 210),
    ]


def _budget(page: list[CodeUnit]) -> int:
    units, _ = budget_units(page, 0, bodies="none")
    return (
        estimate_unit_tokens(page[0])
        + max(estimate_unit_tokens(page[1]), estimate_unit_tokens(units[1]))
        + sum(map(estimate_unit_tokens, units[2:]))
    )


async def _reply(
    page: list[CodeUnit],
    budget: int,
    query: str = _QUERY,
    *,
    bodies: str = "auto",
    st: _SearchState | None = None,
    defer: bool = False,
) -> list[CodeUnit]:
    st = st or _state()
    _pin(st, page[1])
    st.result.pool = page.copy()
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        page,
        top_k=5,
        bodies=bodies,
        token_budget=budget,
        question=query,
        track_path="",
        embedder=None,
        defer_body=defer,
    )
    assert st.result.pool == page
    assert not budget or st.result.tokens_returned <= budget
    return st.result.units


async def test_option_handling_fits_with_a_complete_setup_range() -> None:
    page = _page()
    budget = _budget(page)
    original, _ = budget_units(page, budget)
    assert original[0].body and original[2].elided and original[3].elided
    got = await _reply(page, budget)
    assert got[1:] == page[1:]
    assert got[0].body == (
        "10\tfunc (r *Reader) read(target any) {\n"
        "11\t    if !target.Valid() {\n"
        "12\t        target.Init()\n"
        "13\t    }\n"
        "14\t    t := target.Type()\n"
        "15\t    if t.Kind() == reflect.Slice {\n"
        "16\t        items := reflect.MakeSlice(t, 0, 1)\n"
        "67\t        target.Set(items)\n"
        "68\t    }\n"
        "69\t}\n"
    )
    assert got[0].unit_id == page[0].unit_id
    assert got[0].granularity == "preview"
    assert got[0].next == "code.symbol name=/.pack::Reader::read"
    assert (got[0].start_line, got[0].end_line) == (10, 69)
    assert got[0].signature == got[0].description == ""


@pytest.mark.parametrize(
    ("i", "token", "replacement"),
    [
        (0, "next()", "next(target.trim)"),
        (0, "target.Valid()", "shouldRun("),
        (0, "func (r *Reader)", "func (r *Writer)"),
        (2, "r.read(target)", "other.read(target)"),
        (2, "r.read(target)", "r := other; r.read(target)"),
        (2, "r.read(target)", "go r.read(target)"),
        (2, "r.read(target)", "return r.read(target)"),
        (2, "r.trimSpaces(target)", "defer r.trimSpaces(target)"),
        (2, "r.trimSpaces(target)", "sink := r.trimSpaces; sink(target)"),
        (2, "r.trimSpaces(target)", "r.trimSpaces(target); r.read(target)"),
        (3, "target.trim", "target.upper"),
        (3, "target.trim", "valid(target) /* target.trim */"),
    ],
)
async def test_uncertain_method_path_keeps_the_whole_implementation(
    i: int, token: str, replacement: str
) -> None:
    page = _page()
    assert token in page[i].body
    page[i].body = page[i].body.replace(token, replacement)
    budget = _budget(page)
    assert await _reply(page, budget) == budget_units(page, budget)[0]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("string", "[]string"),
        _QUERY.replace("string", "map[string]string"),
        _QUERY.replace("string", "custom.string"),
        _QUERY.replace("string", "Meta"),
        _QUERY.replace("Name string", "Count int and Name Meta"),
        _QUERY.replace("Name string", 'Other string tagged `csv:"other,trim"` and Name Meta'),
        _QUERY.replace("trim", "upper"),
        _QUERY.replace("Read", "read"),
        _QUERY.replace(".Read(", ".read("),
        _QUERY.replace("What does the field contain?", "Where is Read defined?"),
        _QUERY + " Where is trimSpaces defined?",
    ],
)
async def test_other_questions_keep_the_original_evidence(query: str) -> None:
    page = _page()
    budget = _budget(page)
    assert await _reply(page, budget, query) == budget_units(page, budget)[0]


@pytest.mark.parametrize(
    "expression",
    [
        "r.read(r.trimSpaces(target))",
        "if use { r.read(target) } else { r.trimSpaces(target) }",
        "if use { r.read(target) }; if !use { r.trimSpaces(target) }",
        "return r.read(target); r.trimSpaces(target)",
    ],
)
async def test_nested_or_alternative_calls_do_not_establish_execution_order(
    expression: str,
) -> None:
    page = _page()
    page[2] = _unit("Reader::Read", "func (r *Reader) Read(target any) { " + expression + " }", 170)
    budget = _budget(page)
    assert await _reply(page, budget) == budget_units(page, budget)[0]


@pytest.mark.parametrize("reason", ["write", "another option", "short circuit", "return value"])
async def test_the_end_of_the_private_method_can_determine_the_answer(reason: str) -> None:
    page = _page()
    query = _QUERY
    source = page[0].body
    if reason == "write":
        source = source.rsplit("}", 1)[0] + '    target.Name = "after"\n}\n'
    elif reason == "another option":
        query = query.replace(",trim", ",trim,upper")
        source = source.replace("next()", "next(target.upper)", 1)
    elif reason == "short circuit":
        source = source.replace(
            "t.Kind() == reflect.Slice", "t.Kind() == reflect.Slice || target.trim"
        )
    else:
        source = source.rsplit("}", 1)[0] + "    return process(target)\n}\n"
    page[0] = _unit("Reader::read", source, 10)
    budget = _budget(page)
    assert await _reply(page, budget, query) == budget_units(page, budget)[0]


@pytest.mark.parametrize(
    "condition",
    [
        "target.IsList()",
        "target.IsString()",
        "t.Kind() == reflect.String",
        "t.Kind() == reflect.Slice || flag",
        "!(t.Kind() == reflect.Slice)",
    ],
)
async def test_an_unverified_branch_does_not_hide_the_scalar_write(condition: str) -> None:
    page = _page()
    source = page[0].body.replace("t.Kind() == reflect.Slice", condition)
    source = source.replace(
        "    }\n}\n", '    } else {\n        target.Name = "default"\n    }\n}\n'
    )
    page[0] = _unit("Reader::read", source, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert 'target.Name = "default"' in got[0].body
    assert got == budget_units(page, budget)[0]


async def test_a_later_callback_does_not_check_the_option_now() -> None:
    page = _page()
    body = _OPTION.replace("if target.trim {", "r.later = func() { if target.trim {").replace(
        "    }\n}", "    } }\n}"
    )
    page[3] = _unit("Reader::trimSpaces", body, 190)
    budget = _budget(page)
    assert await _reply(page, budget) == budget_units(page, budget)[0]


async def test_a_slice_condition_preserves_the_scalar_alternative_and_line_numbers() -> None:
    page = _page()
    source = page[0].body.replace(
        "    }\n}\n", '    } else {\n        target.Name = "default"\n    }\n}\n'
    )
    page[0] = _unit("Reader::read", source, 10)
    got = await _reply(page, _budget(page))
    assert got[0].granularity == "preview"
    assert '69\t        target.Name = "default"\n' in got[0].body
    assert "next()" not in got[0].body
    for line in got[0].body.splitlines(keepends=True):
        n, _, text = line.partition("\t")
        assert text == source.splitlines(keepends=True)[int(n) - page[0].start_line]


async def test_two_previews_keep_pointer_and_scalar_writes_and_exact_line_numbers() -> None:
    page = _page()
    handler = (
        "func (r *Reader) trimSpaces(target any) {\n"
        "    t := target.Type()\n"
        "    if target.trim {\n"
        "        if t.Kind() == reflect.Struct {\n"
        '            name.SetString("trimmed")\n'
        "        } else if t.Kind() == reflect.Slice {\n"
        "            items := reflect.MakeSlice(t, 0, 1)\n"
        + "            items = reflect.Append(items, next())\n"
        * 65
        + "            target.Set(items)\n"
        "        } else if t.Kind() == reflect.Ptr {\n"
        "            *target.Text = strip(*target.Text)\n"
        "        } else {\n"
        "            // check the scalar\n"
        "            target.Text = strip(target.Text)\n"
        "            record(`line one\n"
        "// inside the string\n"
        "line three`)\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    page[2].body = "// " + "Details. " * 400 + "\n" + _PUBLIC
    page[3] = _unit("Reader::trimSpaces", handler, 190)
    page[4] = _unit("Ignored", "func Ignored() {}\n", 400)
    got = await _reply(page, _budget(page), _QUERY.replace("string", "*string"))
    assert got[0].granularity == got[3].granularity == "preview"
    assert got[2].granularity == "window" and got[2].body == _PUBLIC
    assert got[3].next == "code.symbol name=/.pack::Reader::trimSpaces"
    assert 'name.SetString("trimmed")' in got[3].body
    assert "*target.Text = strip(*target.Text)" in got[3].body
    assert "target.Text = strip(target.Text)" in got[3].body
    assert "// inside the string" in got[3].body
    assert "check the scalar" not in got[3].body
    assert "next()" not in got[3].body
    for line in got[3].body.splitlines(keepends=True):
        n, _, text = line.partition("\t")
        assert text == handler.splitlines(keepends=True)[int(n) - page[3].start_line]


@pytest.mark.parametrize(
    "write",
    [
        'row.Name = strings.Join(parts, ",")',
        "name.SetString(text)",
        "r.store(row, parts)",
    ],
)
async def test_a_slice_input_can_still_write_a_scalar_destination(write: str) -> None:
    page = _page()
    source = page[0].body.replace("t.Kind()", "src.Kind()")
    source = source.replace("items = reflect.Append(items, next())", write, 1)
    page[0] = _unit("Reader::read", source, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert write in got[0].body


@pytest.mark.parametrize("binding", ["r.setName", "func(src reflect.Value) { r.setName(src) }"])
async def test_a_single_input_can_reach_the_record_through_a_bound_call(binding: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(src reflect.Value) {\n"
        f"    setName := {binding}\n"
        "    if src.Kind() == reflect.Slice {\n" + "        setName(src)\n" * 90 + "    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert "setName(src)" in got[0].body


async def test_a_conversion_closure_can_change_the_record_before_the_option_runs() -> None:
    page = _page()
    source = page[0].body.replace(
        "t := target.Type()",
        "next := func() reflect.Value { r.row.Count++; return reflect.ValueOf(raw) }\n"
        "    t := target.Type()",
    )
    page[0] = _unit("Reader::read", source, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert "reflect.Append(items, next())" in got[0].body


@pytest.mark.parametrize(
    "change",
    [
        "",
        "row.Name = raw",
        "name.SetString(raw)",
        'name := row.FieldByName("Name"); name.SetString(raw)',
        'name := row.FieldByName("Name"); name.Elem().Set(item)',
        "row.Count++",
        "row.Count--",
        "if _, err := fmt.Sscan(raw, &row.Name); err != nil { return }",
        "alias := &row.Name; ignored := scan(raw, alias)",
        "r.store(row, items)",
        "r.fill(target, items)",
        "alias := target; fill(alias)",
        "items = reflect.Append(other, item)",
        "items = other",
        "for _, row.Name = range values {}",
        "if ready { count := 1; items = reflect.Append(items, reflect.ValueOf(count)) }; count++",
    ],
)
async def test_only_the_tested_slice_can_replace_the_destination(change: str) -> None:
    page = _page()
    data = (
        _SETUP
        + "    t := target.Type()\n"
        + "    if t.Kind() == reflect.Slice {\n"
        + "        items := reflect.MakeSlice(t, 0, 1)\n"
        + "        ptr := reflect.New(t.Elem())\n        ptr.Elem().Set(item)\n"
        + "        items = reflect.Append(items, next())\n" * 90
        + "        target.Set(items)\n    } else {\n"
        + "        target.SetString(raw)\n    }\n}\n"
    )
    if change:
        data = data.replace("target.Set(items)", change + "\n        target.Set(items)")
    page[0] = _unit("Reader::read", data, 10)
    # Force a gap even though the caller and option check are small.
    budget = _budget(page)
    got = await _reply(page, budget)
    if change:
        assert got == budget_units(page, budget)[0]
    else:
        assert got[0].granularity == "preview"
        assert "reflect.MakeSlice(t, 0, 1)" in got[0].body
        assert "target.Set(items)" in got[0].body
        assert "target.SetString(raw)" in got[0].body
        assert "reflect.Append" not in got[0].body
        assert got[2:] == page[2:]


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("MakeSlice(t,", "MakeSlice(other,"),
        ("target.Set(items)", "other.Set(items)"),
        ("t := target.Type()", "t := src.Type()"),
        ("read(target any) {", "read(row reflect.Value) {\n    target := row.FieldByName(name)"),
        ("t = t.Elem()", "t = src.Type()"),
        ("target = target.Elem()", "target = other"),
        ("target = target.Elem()", ""),
        ("items := reflect", "t := src.Type()\n        items := reflect"),
        ("", ""),
    ],
)
async def test_a_slice_type_stays_with_its_dereferenced_value(
    original: str, replacement: str
) -> None:
    page = _page()
    data = (
        _SETUP
        + "    t := target.Type()\n"
        + "    if t.Kind() == reflect.Ptr {\n"
        + "        t = t.Elem()\n        target = target.Elem()\n    }\n"
        + "    if t.Kind() == reflect.Slice {\n"
        + "        items := reflect.MakeSlice(t, 0, 1)\n"
        + "        items = reflect.Append(items, next())\n" * 50
        + "        target.Set(items)\n    }\n}\n"
    )
    assert original in data
    page[0] = _unit("Reader::read", data.replace(original, replacement), 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    if original:
        assert got == budget_units(page, budget)[0]
    else:
        assert got[0].granularity == "preview"
        assert "target = target.Elem()" in got[0].body
        assert "target.Set(items)" in got[0].body


@pytest.mark.parametrize(
    "value",
    [
        "row",
        "(row)",
        "row.Item",
        "alias",
        "previous",
        "grouped",
        "local",
        "second",
        "r.row",
        "record.(*Record)",
        "asserted",
        "records[0]",
        "nested",
    ],
)
async def test_an_initializer_can_write_a_field_through_a_pointer(value: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(target reflect.Value, row *Record, record any, records []*Record) {\n"
        "    alias := row\n"
        "    var previous *Record = r.current\n"
        "    var (\n        grouped *Record = r.current\n    )\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        "        local := row\n"
        "        var second = local\n"
        "        asserted := record.(*Record)\n"
        "        nested := records[0]\n"
        f"        if err := json.Unmarshal(nextRaw(), {value}); err != nil {{ return }}\n"
        + "        items = reflect.Append(items, next())\n" * 50
        + "        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert "json.Unmarshal" in got[0].body


@pytest.mark.parametrize("ref", ["row", "targets[key]", "holders[0].owner"])
async def test_a_container_can_carry_a_pointer_to_the_record(ref: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(target reflect.Value, row *Record, values []string) {\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        + ('        targets := map[string]any{"owner": row}\n' if ref == "targets[key]" else "")
        + ("        holders := []Holder{{owner: row}}\n" if ref.startswith("holders") else "")
        + "        for _, raw := range values {\n"
        f"            if err := json.Unmarshal([]byte(raw), {ref}); err != nil {{ return }}\n"
        + "            items = reflect.Append(items, next())\n" * 50
        + "        }\n        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert "json.Unmarshal" in got[0].body


@pytest.mark.parametrize(
    "call",
    [
        "if err := r.row.UnmarshalJSON(nextRaw()); err != nil { return }",
        "if err := r.rows[0].read(); err != nil { return }",
        "item := r.row.load()",
        "convert := r.row.converter(); item := convert(raw)",
        "convert := r.row.converter()\n        item := convert(raw)",
    ],
)
async def test_a_nested_receiver_can_change_the_record(call: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(target reflect.Value) {\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        f"        {call}\n"
        + "        items = reflect.Append(items, item)\n" * 60
        + "        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert all(line.strip() in got[0].body for line in call.splitlines())
    if call.startswith("convert"):
        assert got[0].granularity == "preview"
    else:
        # A load can itself return a reference to the record.
        assert got == budget_units(page, budget)[0]


@pytest.mark.parametrize(
    "loop",
    [
        "for _, row := range rows {",
        "for _, row := range r.records() {",
        "if row := r.current(); row != nil {",
        "row := r.current(); if row != nil {",
        "switch row := any(rows[0]).(type) { case *Record:",
        "select { case row := <-r.records:",
        "if row := <-r.records; row != nil {",
    ],
)
async def test_a_record_from_a_collection_or_method_can_be_the_destination(loop: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(target reflect.Value, rows []*Record) {\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        f"        {loop}\n"
        "            if err := json.Unmarshal(nextRaw(), row); err != nil { return }\n"
        + "            items = reflect.Append(items, reflect.ValueOf(row.Name))\n" * 50
        + "        }\n        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert "json.Unmarshal" in got[0].body


@pytest.mark.parametrize(
    ("binding", "invoke"),
    [
        ("decode := row.UnmarshalJSON", "decode"),
        ("decode := row.UnmarshalJSON", "(decode)"),
        ("var decode = (row.UnmarshalJSON)", "decode"),
        ("decode := row.UnmarshalJSON; update := decode", "update"),
    ],
)
async def test_a_local_callable_can_carry_its_receiver(binding: str, invoke: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(target reflect.Value, row *Record) {\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        f"        {binding}\n"
        f"        if err := {invoke}([]byte(raw)); err != nil {{ return }}\n"
        + "        items = reflect.Append(items, next())\n" * 50
        + "        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert binding in got[0].body


@pytest.mark.parametrize(
    "setup",
    ["for _, decode := range decoders {", "if decode := decoders[0]; decode != nil {"],
)
async def test_a_callback_from_a_collection_can_update_the_record(setup: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(target reflect.Value, decoders []DecodeFunc) {\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        f"        {setup}\n"
        "            if err := decode([]byte(raw)); err != nil { return }\n"
        + "            items = reflect.Append(items, next())\n" * 50
        + "        }\n        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert "decode([]byte(raw))" in got[0].body


@pytest.mark.parametrize("index", ["i", "0"])
async def test_an_indexed_call_can_look_like_a_type_conversion(index: str) -> None:
    page = _page()
    data = (
        "func (r *Reader) read(target reflect.Value, decoders []DecodeFunc, values []string) {\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        "        for i, raw := range values {\n"
        f"            if err := decoders[{index}](raw); err != nil {{ return }}\n"
        + "            items = reflect.Append(items, next())\n" * 50
        + "        }\n        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert f"decoders[{index}](raw)" in got[0].body


@pytest.mark.parametrize("kind", ["DecodeFunc", "func([]byte) error"])
async def test_a_callback_parameter_can_update_the_requested_record(kind: str) -> None:
    page = _page()
    data = (
        f"func (r *Reader) read(target reflect.Value, data []string, decode {kind}) {{\n"
        "    t := target.Type()\n"
        "    if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        "        for _, raw := range data {\n"
        "            if err := decode([]byte(raw)); err != nil { return }\n"
        + "            items = reflect.Append(items, next())\n" * 50
        + "        }\n        target.Set(items)\n    }\n}\n"
    )
    page[0] = _unit("Reader::read", data, 10)
    page[2].body = _PUBLIC.replace("r.read(target)", "r.read(target, data, row.UnmarshalText)")
    budget = _budget(page)
    got = await _reply(page, budget)
    assert got == budget_units(page, budget)[0]
    assert "decode([]byte(raw))" in got[0].body


@pytest.mark.parametrize("local", [True, False])
async def test_a_returned_error_collection_is_distinct_from_a_row_alias(local: bool) -> None:
    page = _page()
    result = "Problems{}" if local else "row.Problems"
    data = (
        "func (r *Reader) trimSpaces(target reflect.Value, row *Record) Problems {\n"
        f"    issues := {result}\n"
        "    t := target.Type()\n"
        "    if row.trim {\n"
        "    if t.Kind() == reflect.Struct {\n"
        "        r.trimStruct(target)\n"
        "    } else if t.Kind() == reflect.Slice {\n"
        "        items := reflect.MakeSlice(t, 0, 1)\n"
        '        if bad { issues.add(Problems{"item": err}) }\n'
        + "        items = reflect.Append(items, next())\n" * 70
        + "        target.Set(items)\n    }\n    }\n    return issues\n}\n"
    )
    page[3] = _unit("Reader::trimSpaces", data, 190)
    page[4] = _unit("Ignored", "func Ignored() {}\n", 400)
    budget = _budget(page)
    got = await _reply(page, budget)
    if local:
        assert got[3].granularity == "preview"
        assert "target.Set(items)" in got[3].body
    else:
        assert got == budget_units(page, budget)[0]


async def test_counting_input_values_can_prevent_a_scalar_default() -> None:
    page = _page()
    query = (
        'I have a field Count int tagged `csv:"count,default:1"`. '
        "I call csv.NewReader().Read(&row, values). What value does Count contain?"
    )
    body = """func (r *Reader) read(row *Record, values any) {
    src := reflect.ValueOf(values)
    t := src.Type()
    if t.Kind() == reflect.Slice {
        items := reflect.MakeSlice(t, 0, src.Len())
        for i := 0; i < src.Len(); i++ {
            raw := src.Index(i)
            if !raw.IsZero() {
                row.Count++
                items = reflect.Append(items, raw)
            }
        }
        reflect.ValueOf(&row.Values).Elem().Set(items)
    }
}
"""
    public = """func (r *Reader) Read(row *Record, values any) {
    r.read(row, values)
    r.applyDefaults(row)
}
"""
    handler = """func (r *Reader) applyDefaults(row *Record) {
    if r.opts.defaultValue && row.Count == 0 {
        row.Count = 1
    }
}
"""
    page[0] = _unit("Reader::read", body, 10)
    page[2] = _unit("Reader::Read", public, 170)
    page[3] = _unit("Reader::applyDefaults", handler, 190)
    got = await _reply(page, _budget(page), query)
    assert "row.Count++" in got[0].body


@pytest.mark.parametrize("owner", ["f", "other"])
async def test_the_option_and_slice_type_must_describe_the_same_field(owner: str) -> None:
    page = _page()
    handler = (
        "func (r *Reader) trimSpaces(row reflect.Value) {\n"
        "    for _, f := range r.fields {\n"
        "        dst := row.FieldByName(f.name)\n"
        "        if f.trim {\n"
        f"            if {owner}.typ.Kind() == reflect.Struct {{\n"
        "                r.trimStruct(dst)\n"
        f"            }} else if {owner}.typ.Kind() == reflect.Slice {{\n"
        f"                items := reflect.MakeSlice({owner}.typ, 0, 1)\n"
        + "                items = reflect.Append(items, next())\n"
        * 85
        + "                dst.Set(items)\n"
        "            } else {\n"
        "                dst.SetString(strip(dst.String()))\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    page[3] = _unit("Reader::trimSpaces", handler, 190)
    page[4] = _unit("Ignored", "func Ignored() {}\n", 400)
    budget = _budget(page)
    got = await _reply(page, budget)
    if owner == "f":
        assert got[3].granularity == "preview"
        assert "dst.Set(items)" in got[3].body
        assert "dst.SetString(strip(dst.String()))" in got[3].body
        assert "reflect.Append" not in got[3].body
    else:
        assert got == budget_units(page, budget)[0]


@pytest.mark.parametrize("case", ["fits", "short", "partial", "replaced"])
async def test_the_annotation_reserve_can_fund_only_a_complete_selection(case: str) -> None:
    from server.code.app.search.handler import _charge_annotations

    page, st = _page(), _state()
    # This source needs a little more than remains after reserving the
    # full cost of annotations. The initial page must still fit.
    helper = _OPTION.replace("strip(target.Text)", "strip(target.Text) // " + "detail " * 365)
    page[3] = _unit("Reader::trimSpaces", helper, 190)
    budget = _budget(page)
    before = await _reply(page, budget, st=st, defer=True)
    pending = st.result.deferred_source
    assert before == budget_units(page, budget)[0]
    assert pending and 0 < pending.extra_tokens < 300
    before[0].amp = 3
    if case == "partial":
        st.result.legs_timed_out.append("lexical")
    if case == "replaced":
        before[3] = before[3].model_copy()
    ceiling = budget + 340
    spent = 340 if case == "short" else 12
    _charge_annotations(st.result, spent=spent, reserve=340, token_budget=ceiling)
    assert st.result.tokens_returned <= ceiling
    after = st.result.units
    assert after[0].amp == 3
    if case == "fits":
        assert after[0].granularity == "preview"
        assert after[2].body == _PUBLIC and after[3].body == helper
        assert st.result.tokens_returned >= sum(map(estimate_unit_tokens, after))
    else:
        assert after == before


@pytest.mark.parametrize("mode", ["auto", "none"])
@pytest.mark.parametrize("limit", [0, 220, 6000])
async def test_ordinary_budgets_and_explicit_cards_are_unchanged(mode: str, limit: int) -> None:
    page = _page()
    expected, _ = budget_units(page, limit, bodies=mode)
    assert await _reply(page, limit, bodies=mode) == expected


@pytest.mark.parametrize("other", ["file", "overlap", "test", "duplicate", "partial", "group"])
async def test_ambiguous_or_already_selected_sources_stay_put(other: str) -> None:
    page, st = _page(), _state()
    if other == "file":
        page[2].path = "other.go"
    elif other == "overlap":
        shift = page[2].start_line - page[0].end_line
        page[2].start_line -= shift
        page[2].end_line -= shift
    elif other == "test":
        for unit in page:
            unit.path = "part_test.go"
    elif other == "duplicate":
        st.repeated_units = [page[2].model_copy(update={"unit_id": "next"})]
    elif other == "partial":
        st.result.legs_timed_out.append("lexical")
    else:
        st.body_group = (page[0].unit_id, page[1].unit_id)
    budget = _budget(page)
    expected, _ = budget_units(page, budget, body_group=(0, 1) if st.body_group else ())
    assert await _reply(page, budget, st=st) == expected
