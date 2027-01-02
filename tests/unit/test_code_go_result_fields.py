"""A package helper can fill two fields read through the same Go result."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit
from server.settings import settings
from tests.unit.test_code_go_method_path import _fill, _pin, _unit
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    'I use t := pack.Load(data, "a") and v := t.Filter("b"). '
    "What is in v.Text? What positions does v.Items() report?"
)
_METHODS = ("Sheet::Filter", "Sheet::Items", "Sheet::items")
_HEADER = "func collect(b *builder, mode string) {"
_BRANCH = """    if enabled(mode) {
        var words []string
        var starts []int
        for i, word := range b.input {
            if keep(word) {
                words = append(words, word)
                starts = append(starts, i)
            }
        }
        b.sheet.Text = join(words)
        b.sheet.Starts = starts
        return
    }
"""
_SOURCE = """    b := &builder{input: split(data)}
    if enabled(mode) {
        collect(b, mode)
    }
    return b.sheet
}
"""


def _rows(*, split: bool = False) -> list[CodeUnit]:
    head = _unit("Sheet::Summary", "func (s Sheet) Summary() string { return s.Text }", 1)
    source = _unit(
        "Load",
        "func Load(data, mode string) Sheet {\n" + "    check(data)\n" * 180 + _SOURCE,
        50,
    )
    first = _unit(
        "Sheet::Filter",
        """func (s Sheet) Filter(mode string) Sheet {
    r := Load(s.Text, mode)
    for i := range r.Starts {
        r.Starts[i] += s.Offset
    }
    return r
}""",
        300,
    )
    second = _unit("Sheet::Items", "func (s Sheet) Items() []Item { return s.items() }", 320)
    helper = _unit(
        "Sheet::items",
        """func (s Sheet) items() []Item {
    list := unpack(s.Text)
    for i := range list {
        list[i].Start = s.Starts[i]
    }
    return list
}""",
        330,
    )
    context = _unit("builder", "type builder struct {\n    input []string\n    sheet Sheet\n}", 350)
    rows = [head, *_fill()[:3], source, first, second, helper, context]
    body = "    check(mode)\n" * 280 + _BRANCH + "}\n"
    if split:
        prefix = continuation_prefix("//") + _HEADER + "\n"
        rows.append(
            _unit("collect", prefix + body, 401).model_copy(
                update={"end_line": 681 + _BRANCH.count("\n")}
            )
        )
        rows.extend(_unit(f"other{i}", f"func other{i}() {{}}", 800 + i) for i in range(_POOL_KEEP))
        rows.append(_unit("collect", _HEADER + "\n", 400).model_copy(update={"unit_id": "head"}))
    else:
        rows.append(_unit("collect", _HEADER + "\n" + body, 400))
    return rows


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        'With t := pack.Load(data, "a") and v := t.Filter("b"), what is in v.Text and what positions does v.Items() report?',
    ],
)
@pytest.mark.parametrize("split", [False, True])
async def test_the_answer_shows_both_writes_without_losing_the_readers(
    query: str, split: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows, st = _rows(split=split), _state()
    _pin(st, rows[4])
    order = await _order(st, rows, query)
    assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]
    assert order[4] == rows[4]
    assert st.result.pool == order[:_POOL_KEEP]
    assert [u.score for u in order] == [u.score for u in rows[: len(order)]]
    assert sorted(u.unit_id for u in order) == sorted(
        u.unit_id for u in rows if u.unit_id != "head"
    )
    for k in (1, 3, 8):
        retry = _state()
        _pin(retry, rows[4])
        assert await _order(retry, rows, query, k=k) == order
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=2400,
        question=query,
        track_path="",
        embedder=None,
    )
    page = st.result.units
    assert page[:3] == order[:3]
    assert page[3].granularity == "window"
    assert page[3].body == _BRANCH
    assert (page[3].start_line, page[3].end_line) == (681, 680 + _BRANCH.count("\n"))
    assert "collect(b, mode)" in page[4].body
    assert st.result.tokens_returned <= 2400
    assert st.result.pool[3].body == rows[9].body


@pytest.mark.parametrize(
    ("i", "old", "new"),
    [
        (0, "Sheet", "Line"),
        (4, "b := &builder", "b := &store"),
        (4, "check(data)", "collect := log"),
        (4, "collect(b, mode)", "collect(other, mode)"),
        (4, "collect(b, mode)", "go collect(b, mode)"),
        (4, "if enabled(mode)", "b = backup; if enabled(mode)"),
        (4, "return b.sheet", "return b.last"),
        (4, "return b.sheet", "b.sheet = trustedSheet(data); return b.sheet"),
        (4, "return b.sheet", "_, b.sheet = checked(data); return b.sheet"),
        (4, "return b.sheet", "*b = replacement; return b.sheet"),
        (4, "return b.sheet", "b.sheet.Starts, _ = trusted(data); return b.sheet"),
        (4, "collect(b, mode)", "var first, b *builder = pair(mode); collect(b, mode)"),
        (4, "collect(b, mode)", "temp := b; collect(b, mode); reset(temp)"),
        (4, "return b.sheet", "overwrite(&b.sheet); return b.sheet"),
        (4, "return b.sheet", "b.sheet.Reset(); return b.sheet"),
        (4, "return b.sheet", "b.Reset(); return b.sheet"),
        (5, "Load(s.Text", "Load(s.Title"),
        (5, "return r", "r.Starts, _ = other(); return r"),
        (5, "return r", "report := r.Summary; report(); return r"),
        (5, "for i := range r.Starts", "r.Starts = nil; for i := range r.Starts"),
        (7, "s.Starts[i]", "s.Positions[i]"),
        (8, "sheet Sheet", "sheet Page"),
        (9, "*builder", "builder"),
        (9, "b.sheet.Text", "other.sheet.Text"),
        (9, "b.sheet.Starts = starts", 'print("b.sheet.Starts = starts")'),
        (9, "starts = append(starts, i)", "log(i) // starts = append(starts, i)"),
        (9, "join(words)", "join(labels)"),
        (9, "b.sheet.Text = join(words)", "starts = nil; b.sheet.Text = join(words)"),
        (9, "b.sheet.Starts = starts", "b.sheet.Starts = nil"),
        (9, "return", "b.sheet.Summary(); return"),
        (9, "return", "report := b.sheet.Summary; report(); return"),
        (9, "var words", "var first, b *builder = selectPair(mode); var words"),
        (9, "var words", "_, b := selectPair(mode); var words"),
        (9, "var words", "var (first, b = selectPair(mode)); var words"),
        (9, "b.sheet.Text = join(words)", "words, starts = nil, nil; b.sheet.Text = join(words)"),
        (9, "b.sheet.Text = join(words)", "_, starts = replacement(); b.sheet.Text = join(words)"),
        (9, "b.sheet.Text = join(words)", "starts = append(other, i); b.sheet.Text = join(words)"),
        (9, "if keep(word)", "if _, starts := replacement(); keep(word)"),
        (9, "if keep(word)", "if keep(word) { var words []string; _ = words }; if keep(word)"),
        (9, "if keep(word)", "if keep(word) { words, starts = nil, nil }; if keep(word)"),
        (9, "return", "b.sheet = backup; return"),
        (9, "b.sheet.Text = join(words)", "clear(words); b.sheet.Text = join(words)"),
    ],
)
async def test_a_broken_field_path_keeps_the_leading_hit(i: int, old: str, new: str) -> None:
    rows, st = _rows(), _state()
    assert old in rows[i].body
    rows[i] = rows[i].model_copy(update={"body": rows[i].body.replace(old, new)})
    _pin(st, rows[4])
    order = await place_related(st, rows, _QUERY, [])
    assert order[0] == rows[0] and order[4] == rows[4]
    assert st.body_group == _METHODS
    assert not st.go_result_windows


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("v.Text", "v.Label"),
        _QUERY.replace("v.Text", "other.Text"),
        _QUERY.replace("v.Text", '"v.Text"'),
        _QUERY.replace("v.Text", "v.Text and v.Label"),
        _QUERY.replace("I use", "After checking Summary, I use"),
    ],
)
async def test_both_observations_must_identify_the_same_result(query: str) -> None:
    rows, st = _rows(), _state()
    _pin(st, rows[4])
    order = await place_related(st, rows, query, [])
    assert order[0] == rows[0]
    assert not st.go_result_windows


@pytest.mark.parametrize(
    "change", ["gap", "namespace", "file", "id", "extra", "missing", "mismatch", "truncated"]
)
async def test_a_continuation_needs_one_adjacent_header(change: str) -> None:
    rows, st = _rows(split=True), _state()
    _pin(st, rows[4])
    header = rows.pop()
    hidden = {
        "gap": [header.model_copy(update={"start_line": 399, "end_line": 399})],
        "namespace": [header.model_copy(update={"namespace": "other"})],
        "file": [header.model_copy(update={"path": "other.go"})],
        "id": [header.model_copy(update={"unit_id": rows[9].unit_id})],
        "extra": [header, header],
        "missing": [],
        "mismatch": [header.model_copy(update={"body": _HEADER.replace("mode", "key") + "\n"})],
        "truncated": [header.model_copy(update={"body": _HEADER})],
    }
    order = await place_related(st, rows, _QUERY, hidden[change])
    assert order[0] == rows[0] and not st.go_result_windows


@pytest.mark.parametrize(
    ("body", "ambiguous"),
    [
        (_BRANCH, True),
        ("    b.sheet.Text = mode\n", True),
        ("    b.sheet.Offset = len(mode)\n", False),
    ],
)
async def test_another_branch_below_the_cursor_limit_still_counts(
    body: str, ambiguous: bool
) -> None:
    rows, st = _rows(split=True), _state()
    head = rows.pop()
    source = rows[4]
    rows[4] = source.model_copy(
        update={
            "body": source.body.replace(
                "collect(b, mode)", "collect(b, mode)\n        emit(b, mode)"
            ),
            "end_line": source.end_line + 1,
        }
    )
    rows.append(_unit("emit", "func emit(b *builder, mode string) {\n" + body + "}", 1000))
    _pin(st, rows[4])
    order = await place_related(st, rows, _QUERY, [head])
    if ambiguous:
        assert order[0] == rows[0] and not st.go_result_windows
    else:
        assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]


async def test_a_tight_budget_keeps_the_direct_methods_whole() -> None:
    from server.code.domain.units import budget_units, estimate_unit_tokens

    rows, st = _rows(), _state()
    _pin(st, rows[4])
    order = await place_related(st, rows, _QUERY, [])
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*order[:3], *cards[3:]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        question=_QUERY,
        track_path="",
        embedder=None,
    )
    assert st.result.units == [*order[:3], *cards[3:]]
    assert st.result.tokens_returned <= cap


async def test_a_short_pool_keeps_the_same_order_when_it_refills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows = _rows(split=True)
    del rows[10:-1]
    first, later = _state(), _state()
    _pin(first, rows[4])
    _pin(later, rows[4])
    short = await _order(first, rows, _QUERY, k=5)
    wide = await _order(later, rows, _QUERY, k=len(rows))
    assert short[0] == rows[0] and short[4] == rows[4]
    assert short == wide[:-1] and wide[-1] == rows[-1]
    assert first.body_group == later.body_group == _METHODS
    assert not first.go_result_windows and not later.go_result_windows


@pytest.mark.parametrize(
    "call",
    [
        "if err := emit(b, mode); err != nil { panic(err) }",
        "err := emit(b, mode)",
        "log(emit(b, mode))",
        "ok = emit(b, mode) == nil",
        "emit(mode, b)",
        "if enabled(mode) { emit(b, mode) }",
    ],
)
async def test_every_call_passing_the_context_counts(call: str) -> None:
    rows, st = _rows(), _state()
    source = rows[4]
    rows[4] = source.model_copy(
        update={"body": source.body.replace("return b.sheet", call + "; return b.sheet")}
    )
    params = "mode string, b *builder" if call == "emit(mode, b)" else "b *builder, mode string"
    body = _BRANCH.replace("return", "return nil")
    rows.append(_unit("emit", f"func emit({params}) error {{\n" + body + "    return nil\n}", 1000))
    _pin(st, rows[4])
    order = await place_related(st, rows, _QUERY, [])
    assert order[0] == rows[0] and not st.go_result_windows


async def test_the_writer_header_can_call_the_leading_method() -> None:
    rows, st = _rows(split=True), _state()
    head = rows.pop()
    head = head.model_copy(
        update={"start_line": 399, "body": head.body + "    b.sheet.Summary()\n"}
    )
    _pin(st, rows[4])
    order = await place_related(st, rows, _QUERY, [head])
    assert order[0] == rows[0] and not st.go_result_windows


@pytest.mark.parametrize(
    ("slot", "before", "after"),
    [
        (5, "return r", "p := &r.Starts; *p = nil; return r"),
        (5, "return r", "clear(r.Starts); return r"),
        (5, "return r", "p := &(r.Starts); *p = nil; return r"),
        (5, "return r", "r.Reset(); return r"),
        (6, "return s.items()", "s.Text, s.Starts = replacement(); return s.items()"),
        (6, "return s.items()", "p := &s.Text; *p = empty; return s.items()"),
        (6, "return s.items()", "s = replacement(); return s.items()"),
        (6, "return s.items()", "s.Reset(); return s.items()"),
        (6, "return s.items()", "if reset(&s.Starts) { return nil }; return s.items()"),
        (7, "list := unpack", "s.Text, s.Starts = replacement(); list := unpack"),
        (7, "list := unpack", "p := &s.Starts; *p = nil; list := unpack"),
        (7, "list := unpack", "s = replacement(); list := unpack"),
        (9, "return\n    }", "log(mode)\n    }\n    b.sheet = fallback"),
        (9, "var words", "defer clearSheet(b)\n        var words"),
    ],
)
async def test_the_observed_fields_reach_the_final_return(
    slot: int, before: str, after: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows()
    unit = rows[slot]
    assert before in unit.body
    rows[slot] = _unit(unit.unit_id, unit.body.replace(before, after), unit.start_line)
    await _keeps_lead(rows, monkeypatch)


@pytest.mark.parametrize(
    "other",
    [
        "    if b == nil { return }\n" + _BRANCH,
        "    if nil == b { return }\n" + _BRANCH,
        "    alias := b\n" + _BRANCH.replace("b.", "alias."),
        "    b.sheet.Summary()\n",
        "    report := b.sheet.Summary\n    report()\n",
        "    b.sheet = replacement()\n",
        "    reset(b)\n",
        "    b.Reset()\n",
        "    b.sheet.Reset()\n",
        "    f := func() { b.sheet = replacement() }; f()\n",
        "    b.sheet.Text, b.sheet.Starts = replacement()\n",
    ],
)
async def test_a_second_helper_can_hide_the_observed_result(
    other: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows()
    producer = rows[4]
    body = producer.body.replace("collect(b, mode)", "collect(b, mode); emit(b, mode)")
    rows[4] = _unit("Load", body, producer.start_line)
    rows.append(_unit("emit", "func emit(b *builder, mode string) {\n" + other + "}", 1000))
    await _keeps_lead(rows, monkeypatch)


async def _keeps_lead(
    rows: list[CodeUnit],
    monkeypatch: pytest.MonkeyPatch | None = None,
    *,
    budget: int = 2400,
    query: str = _QUERY,
) -> None:
    if monkeypatch:
        monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    st, baseline = _state(), _state()
    _pin(st, rows[4])
    _pin(baseline, rows[4])
    ranked = rows if monkeypatch else await _order(_state(), rows, query, plain=False)
    # Rebinding the receiver can also invalidate the reader's private delegate.
    expected = await place_related(baseline, ranked, query, [], allow_callback=False)
    order = await _order(st, rows, query)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=budget,
        question=query,
        track_path="",
        embedder=None,
    )
    assert order == expected
    assert order[0] == ranked[0] and order[4] == ranked[4]
    assert [u.unit_id for u in st.result.units] == [u.unit_id for u in expected[:5]]
    assert not st.go_result_windows
    assert st.result.tokens_returned <= budget


async def test_a_nil_guard_and_an_adjustment_to_another_field_keep_the_writer() -> None:
    rows, st = _rows(), _state()
    writer = rows[9].body.replace(_HEADER, _HEADER + "\n    if b == nil { return }")
    rows[9] = _unit("collect", writer, rows[9].start_line)
    body = rows[5].body.replace("return r", "r.Offset += s.Offset; return r")
    rows[5] = _unit("Sheet::Filter", body, rows[5].start_line)
    _pin(st, rows[4])
    order = await place_related(st, rows, _QUERY, [])
    assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]


@pytest.mark.parametrize(
    "prefix",
    [
        'if mode == "a" || mode == "b" { b.sheet.Text, b.sheet.Starts = special(mode); return }',
        'if mode == "b" { b.sheet = alternate(mode); return }',
        'if mode == "b" { b.sheet.Text = mode; b.sheet.Starts = nil; return }',
        'if mode == "b" { return }',
        'switch mode { case "b": b.sheet = alternate(mode); return }',
        'if mode == "b" { b.sheet.Text, b.sheet.Starts = special(mode) }',
        'if mode == "b" { mode = "c" }',
        "rewrite(&mode)",
        "rewrite(&(mode))",
        "if enabled { (mode) = missing }",
        "f := func() { b.sheet = alternate(mode) }; f()",
        "func() { b.sheet = alternate(mode) }()",
    ],
)
async def test_an_earlier_path_can_bypass_the_loop(
    prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows()
    writer = rows[9]
    body = writer.body.replace(_BRANCH, "    " + prefix + "\n" + _BRANCH)
    rows[9] = _unit("collect", body, writer.start_line)
    await _keeps_lead(rows, monkeypatch)


@pytest.mark.parametrize(
    "prefix",
    [
        'if mode == "b" { return special(data) }',
        'if mode == "a" { return special(data) }',
        "if mode[0] == 'b' { return special(data) }",
        'switch mode { case "b": return special(data) }',
        'if mode != "" { if alternate(mode) { return special(data) } }',
        'if mode == "b" { mode = "d" }',
        'if mode == "b" { defer record(mode) }',
        "if enabled { return(fallback) }",
        "if enabled { var mode string; if len(mode) == 0 { return special(data) } }",
        "if mode[0] == 'a' { return special(data) }",
        "if (mode[0] == 'x' && enabled) || mode[0] == 'b' { return special(data) }",
    ],
)
async def test_a_producer_window_cannot_skip_another_path(
    prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows()
    producer = rows[4]
    body = producer.body.replace(_SOURCE, "    " + prefix + "\n" + _SOURCE)
    rows[4] = _unit("Load", body, producer.start_line)
    await _keeps_lead(rows, monkeypatch, budget=700)


@pytest.mark.parametrize(
    "alternatives",
    [
        'case "b": b.sheet = alternate(mode); return\ndefault:\n' + _BRANCH,
        'case "x":\n' + _BRANCH + "default: b.sheet.Text, b.sheet.Starts = special(mode)",
    ],
)
async def test_a_second_case_can_populate_the_pair(
    alternatives: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows()
    writer = rows[9]
    body = writer.body.replace(_BRANCH, "switch mode {\n" + alternatives + "\n}\n")
    rows[9] = _unit("collect", body, writer.start_line)
    await _keeps_lead(rows, monkeypatch)


_SCAN_LOOP = """    i := 0
    for i < len(b.input) {
        key := b.input[i]
%s        i++
    }
"""
_SCAN_SWITCH = """        switch key {
        case "x": reset(); return
%s        }
"""
_SCAN_RESET = "    reset := func() { b.sheet = alternate(mode) }\n" + _SCAN_LOOP
_SCAN = _SCAN_RESET % _SCAN_SWITCH


@pytest.mark.parametrize("dispatch", ["    switch mode {\n%s    }\n", _SCAN])
async def test_both_inputs_exclude_a_guard_and_the_writer_keeps_its_case(
    dispatch: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows, st = _rows(), _state()
    prefix = """    if len(mode) > 0 {
        if (mode[0] == 'x' && enabled) || mode[0] == 'y' {
            return special(data)
        }
    }
"""
    source = rows[4].body.replace(_SOURCE, prefix + _SOURCE)
    rows[4] = _unit("Load", source, rows[4].start_line)
    case = '    case "a", "b":\n' + _BRANCH + "        b.sheet = fallback\n"
    writer = rows[9].body.replace(_BRANCH, dispatch % case)
    rows[9] = _unit("collect", writer, rows[9].start_line)
    _pin(st, rows[4])
    order = await _order(st, rows, _QUERY)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=700,
        question=_QUERY,
        track_path="",
        embedder=None,
    )
    assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]
    assert st.result.units[3].body == (case if dispatch == _SCAN else dispatch % case)
    assert st.result.units[4].body == _SOURCE
    assert st.result.tokens_returned <= 700


@pytest.mark.parametrize(
    "wrapper",
    [
        'switch { case mode == "b": return; default:\n%s}',
        'switch mode { default:\n%s case "a", "b": return }',
        "switch key := mode; key { default:\n%s}",
        "select { default:\n%s}",
        _SCAN_LOOP % 'switch key { case "x": b.sheet = replacement(); return; default:\n%s}',
        _SCAN_LOOP % 'switch key { case "x": fallthrough; default:\n%s}',
        'switch mode { case "a", "b": return; default:\n%s}',
        'switch mode { case "a", "b": return; case "x":\n%s}',
        'switch { case mode == "x":\n%s}',
        'alias := mode; switch alias { case "a", "b": return; case "x":\n%s}',
        'for i < len(b.input) { alias := mode; switch alias { case "a", "b": return; case "x":\n%s} }',
        'for mode == "x" {\n%s}',
        "for i := 0; i < 0; i++ {\n%s}",
        "for _, entry := range empty {\n%s}",
        "select { case <-gate:\n%s}",
    ],
)
async def test_the_window_cannot_hide_a_dispatch_condition(wrapper: str) -> None:
    rows = _rows()
    writer = rows[9]
    body = writer.body.replace(_BRANCH, wrapper % _BRANCH + "\n")
    rows[9] = _unit("collect", body, writer.start_line)
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    ("prefix", "effect"),
    [
        ("reset := func() { b.sheet = replacement() }", "reset()"),
        ("reset := func() { b.sheet.Text = mode }", "invoke(reset)"),
        ("reset := func() { b.sheet = replacement() }", "run := reset; run()"),
        ("reset := func() { b.sheet = replacement() }; run := reset", "run()"),
        ("reset := b.sheet.Reset", "reset()"),
        ("p := &b.sheet.Starts", "*p = nil"),
    ],
)
async def test_a_hidden_binding_cannot_overwrite_the_result(prefix: str, effect: str) -> None:
    rows = _rows()
    writer = rows[9]
    branch = _BRANCH.replace("return", effect + "; return")
    body = writer.body.replace(_BRANCH, "    " + prefix + "\n" + branch)
    rows[9] = _unit("collect", body, writer.start_line)
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    "change",
    [
        'v.Text = "other" and v.Starts = []int{9}',
        'v.Text = "other"',
        "v.Starts = nil",
        "v.Starts[0] = 9",
        "v.Starts[0]++",
        "v = other",
        "v.Text, v.Starts = other()",
        "p := &v.Text",
        "clear(v.Starts)",
        "v.Reset()",
    ],
)
async def test_the_question_must_only_read_the_bound_result(change: str) -> None:
    query = _QUERY.replace("What is", f"I then set {change}. What is")
    await _keeps_lead(_rows(), budget=700, query=query)


@pytest.mark.parametrize("label", ['case "a"', "default"])
@pytest.mark.parametrize("effect", ["reset()", "apply(reset)", "alias := reset; alias()"])
async def test_a_closure_from_another_case_cannot_run_in_the_window(
    label: str, effect: str
) -> None:
    rows = _rows()
    writer = rows[9]
    case = f"        {label}:\n" + _BRANCH.replace("return", effect + "; return")
    rows[9] = _unit("collect", writer.body.replace(_BRANCH, _SCAN % case), writer.start_line)
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    "effect",
    [
        "clearSheet := b.sheet.Reset; clearSheet()",
        "var clearSheet = b.sheet.Reset; clearSheet()",
        "clearSheet := (b.sheet.Reset); clearSheet()",
        "call(b.sheet.Reset)",
        "if b.sheet.Reset() == false { return }",
        "if b.sheet.Reset() && enabled(mode) { return }",
        "p := &b.sheet.Text; *p = mode",
        "p := &(b.sheet.Starts); *p = nil",
        "clear(b.sheet.Starts)",
        "p := (*string)(unsafe.Pointer(&b.sheet.Text)); *p = mode",
        "*(*string)(unsafe.Pointer(&b.sheet.Text)) = mode",
    ],
)
async def test_an_omitted_helper_cannot_bind_the_result(effect: str) -> None:
    rows = _rows()
    producer = rows[4]
    body = producer.body.replace("collect(b, mode)", "collect(b, mode); emit(b, mode)")
    rows[4] = _unit("Load", body, producer.start_line)
    rows.append(_unit("emit", "func emit(b *builder, mode string) { " + effect + " }", 1000))
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    "guard",
    [
        'if mode == "b" { break }',
        "if i > len(mode) { break }",
        'if i > len(b.input) || mode == "b" { break }',
        'if i > len(b.input) { break } else if mode == "b" { break }',
    ],
)
async def test_an_earlier_break_can_skip_the_dispatch(guard: str) -> None:
    rows = _rows()
    writer = rows[9]
    case = '        case "a":\n' + _BRANCH
    dispatch = _SCAN.replace("switch key", guard + "\n        switch key") % case
    rows[9] = _unit("collect", writer.body.replace(_BRANCH, dispatch), writer.start_line)
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    "guard",
    [
        "s.Reset()",
        "!s.Reset()",
        "s.Text != empty && s.Reset()",
        "reset(s.Starts)",
        "reset(s.Starts[:])",
        "reset(s)",
        "check(s.Reset)",
        "func() bool { s.Starts = nil; return false }()",
    ],
)
async def test_a_reader_guard_can_change_the_delegated_result(guard: str) -> None:
    rows = _rows()
    reader = rows[6]
    body = reader.body.replace(
        "return s.items()", "if " + guard + " { return nil }; return s.items()"
    )
    rows[6] = _unit(reader.unit_id, body, reader.start_line)
    await _keeps_lead(rows, budget=700)


def _guarded_reader(predicate: str) -> list[CodeUnit]:
    rows = _rows()
    reader = rows[6]
    body = reader.body.replace("return s.items()", "if !s.Ready() { return nil }; return s.items()")
    rows[6] = _unit(reader.unit_id, body, reader.start_line)
    rows.append(_unit("Sheet::Ready", "func (s Sheet) Ready() bool { " + predicate + " }", 1000))
    return rows


@pytest.mark.parametrize(
    "predicate",
    [
        "s.Starts[0] = 0; return false",
        "return reset(s.Starts)",
        "return len(rewrite(s.Starts)) > 0",
        "return s.Reset()",
        "return func() bool { clear(s.Starts); return false }()",
    ],
)
async def test_a_retained_predicate_must_only_inspect_the_receiver(predicate: str) -> None:
    await _keeps_lead(_guarded_reader(predicate), budget=700)


async def test_simple_inspections_and_an_end_of_input_break_keep_the_writer() -> None:
    rows, st = _guarded_reader("return len(s.Text) > 0 && s.Text[0] == 'x'"), _state()
    writer = rows[9]
    dispatch = _SCAN.replace("switch key", "if i > len(b.input) { break }\n        switch key")
    case = '        case "a":\n' + _BRANCH
    rows[9] = _unit("collect", writer.body.replace(_BRANCH, dispatch % case), writer.start_line)
    producer = rows[4]
    body = producer.body.replace("collect(b, mode)", "collect(b, mode); measure(b)")
    rows[4] = _unit("Load", body, producer.start_line)
    rows.append(
        _unit(
            "measure",
            """func measure(b *builder) {
        if len(b.sheet.Text) > 0 {
            info := *(*header)(unsafe.Pointer(&(b.sheet.Text)))
            b.sheet.Offset = int(info.size)
        }
    }""",
            1010,
        )
    )
    _pin(st, rows[4])
    order = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]


@pytest.mark.parametrize(
    ("outer", "dispatch"),
    [
        ("%s", "    switch mode {\n%s    }\n"),
        ("%s", "    switch {\n%s    }\n"),
        (_SCAN_LOOP, "        switch key {\n%s        }\n"),
        (_SCAN_RESET, _SCAN_SWITCH),
        (_SCAN_LOOP, '        switch key {\n%s        case "z": return\n        }\n'),
    ],
)
async def test_a_default_writer_shows_the_entire_dispatch(outer: str, dispatch: str) -> None:
    rows, st = _rows(), _state()
    writer = rows[9]
    switch = dispatch % ("        default:\n" + _BRANCH)
    rows[9] = _unit("collect", writer.body.replace(_BRANCH, outer % switch), writer.start_line)
    _pin(st, rows[4])
    order = await _order(st, rows, _QUERY)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=700,
        question=_QUERY,
        track_path="",
        embedder=None,
    )
    assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]
    assert st.result.units[3].body == switch
    assert st.result.tokens_returned <= 700


def _forwarded_callback(parameter: str, body: str, result: str = "") -> list[CodeUnit]:
    rows = _rows()
    source = rows[4]
    caller = source.body.replace("collect(b, mode)", "collect(b, mode); emit(b, mode, replace)")
    rows[4] = _unit("Load", caller, source.start_line)
    header = f"func emit(b *builder, mode string, {parameter} func(*builder, string))"
    rows.append(_unit("emit", f"{header}{result} {{ {body} }}", 1000))
    replacement = """func replace(b *builder, mode string) {
    b.sheet.Text = b.sheet.Summary()
    b.sheet.Starts = nil
}"""
    rows.append(_unit("replace", replacement, 1010))
    return rows


@pytest.mark.parametrize(
    ("parameter", "body"),
    [
        ("collect", "collect(b, mode)"),
        ("fn", "fn(b, mode)"),
        ("fn", "collect := fn; collect(b, mode)"),
        ("fn", "var collect = fn; collect(b, mode)"),
        ("fn", "var _, collect = mode, fn; collect(b, mode)"),
        ("fn", "_, collect := mode, fn; collect(b, mode)"),
        ("fn", "if collect := fn; enabled(mode) { collect(b, mode) }"),
        ("fn", "for _, collect := range []func(*builder, string){fn} { collect(b, mode) }"),
        (
            "fn",
            "switch collect := any(fn).(type) { case func(*builder, string): collect(b, mode) }",
        ),
        ("emit", "emit(b, mode)"),
    ],
)
async def test_a_local_callback_can_shadow_the_package_helper(parameter: str, body: str) -> None:
    await _keeps_lead(_forwarded_callback(parameter, body), budget=700)


async def test_a_named_result_can_shadow_the_package_helper() -> None:
    rows = _forwarded_callback(
        "fn", "collect = fn; collect(b, mode); return", " (collect func(*builder, string))"
    )
    await _keeps_lead(rows, budget=700)


async def test_a_forwarder_can_repeat_the_writer() -> None:
    rows = _forwarded_callback("fn", 'if mode == "" { emit(b, "next", fn) }; collect(b, mode)')
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    ("callback", "forward", "accepted"),
    [
        ("fn", "collect(b, mode)", True),
        ("collect", "collect(b, mode)", False),
        ("fn", 'collect(b, mode); collect(b, "finish")', False),
        ("fn", "collect(b, mode); b.sheet.Text = alternate()", False),
        ("fn", "for more() { collect(b, mode) }; b.sheet.Text = alternate()", False),
    ],
)
async def test_only_an_unshadowed_alternative_can_forward_to_the_writer(
    callback: str, forward: str, accepted: bool
) -> None:
    rows = _forwarded_callback(callback, forward)
    source = rows[4]
    body = source.body.replace("collect(b, mode); emit", "collect(b, mode) } else { emit")
    rows[4] = _unit("Load", body, source.start_line)
    if not accepted:
        await _keeps_lead(rows, budget=700)
        return
    st = _state()
    _pin(st, rows[4])
    order = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]


@pytest.mark.parametrize(
    "calls",
    [
        "setText(b); setStarts(b)",
        "setStarts(b); setText(b)",
        "setText(b)",
        "setStarts(b)",
        "if enabled(mode) { setText(b) }; setStarts(b)",
    ],
)
async def test_later_helpers_can_replace_the_collected_fields(calls: str) -> None:
    rows = _rows()
    source = rows[4]
    body = source.body.replace("collect(b, mode)", "collect(b, mode); " + calls)
    rows[4] = _unit("Load", body, source.start_line)
    rows.append(_unit("setText", "func setText(b *builder) { b.sheet.Text = alternate() }", 1000))
    rows.append(_unit("setStarts", "func setStarts(b *builder) { b.sheet.Starts = nil }", 1010))
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize("site", ["producer", "writer", "other"])
@pytest.mark.parametrize(
    "effect",
    [
        "reset := b.Reset; reset()",
        "run(b.Reset)",
        "var reset func() = b.Reset; reset()",
        "var _, reset = mode, b.Reset; reset()",
        "run((b.Reset))",
        "reset := b.sheet.Reset; reset()",
        "run(b.sheet.Reset)",
    ],
)
async def test_method_values_on_the_context_can_reset_the_result(site: str, effect: str) -> None:
    rows = _rows()
    source = rows[4]
    if site == "writer":
        writer = rows[9]
        body = writer.body.replace("return", effect + "; return")
        rows[9] = _unit("collect", body, writer.start_line)
    else:
        if site == "other":
            rows.append(
                _unit("emit", "func emit(b *builder, mode string) { " + effect + " }", 1000)
            )
            effect = "emit(b, mode)"
        body = source.body.replace("collect(b, mode)", "collect(b, mode); " + effect)
        rows[4] = _unit("Load", body, source.start_line)
    rows.append(
        _unit("builder::Reset", "func (b *builder) Reset() { b.sheet = alternate() }", 1010)
    )
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    ("dispatch", "exclusive"),
    [
        ("if enabled(mode) { collect(b, mode) } else { setText(b) }", True),
        ("if enabled(mode) { collect(b, mode) }; if raw(mode) { setText(b) }", False),
        ("for more() { if raw(mode) { setText(b); break }; collect(b, mode); break }", True),
        ("for more() { if raw(mode) { setText(b) }; collect(b, mode); break }", False),
        ("collect(b, mode); for more() { setText(b); break }", False),
    ],
)
async def test_a_sibling_writer_must_run_on_an_exclusive_path(
    dispatch: str, exclusive: bool
) -> None:
    rows, st = _rows(), _state()
    source = rows[4]
    block = "if enabled(mode) {\n        collect(b, mode)\n    }"
    body = source.body.replace(block, "check(b.input)\n    " + dispatch)
    assert body != source.body
    rows[4] = _unit("Load", body, source.start_line)
    rows.append(_unit("setText", "func setText(b *builder) { b.sheet.Text = alternate() }", 1000))
    if not exclusive:
        await _keeps_lead(rows, budget=700)
        return
    _pin(st, rows[4])
    order = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in order[:5]] == [*_METHODS, "collect", "Load"]


async def test_the_writer_cannot_call_an_alternate_setter_before_returning() -> None:
    rows = _rows()
    producer, writer = rows[4], rows[9]
    source = producer.body.replace(
        "}\n    return b.sheet", "} else { setText(b) }\n    return b.sheet"
    )
    rows[4] = _unit("Load", source, producer.start_line)
    rows[9] = _unit(
        "collect", writer.body.replace("return", "setText(b); return"), writer.start_line
    )
    rows.append(_unit("setText", "func setText(b *builder) { b.sheet.Text = alternate() }", 1000))
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    "dispatch",
    [
        'collect(b, mode); collect(b, "finish")',
        'if enabled(mode) { collect(b, mode) }; collect(b, "finish")',
        'for _, step := range []string{mode, "finish"} { collect(b, step) }',
        "for more() { collect(b, mode) }",
    ],
)
async def test_a_second_call_can_run_a_different_branch_of_the_same_writer(dispatch: str) -> None:
    rows = _rows()
    source, writer = rows[4], rows[9]
    body = source.body.replace("collect(b, mode)", dispatch)
    rows[4] = _unit("Load", body, source.start_line)
    branch = _BRANCH.replace("if enabled(mode)", 'if mode != "finish"')
    body = writer.body.replace(_BRANCH, branch + "    b.sheet.Text = alternate()\n")
    rows[9] = _unit("collect", body, writer.start_line)
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize("forward", ["setText(b)", "if raw() { setText(b) }", "collect(b, mode)"])
async def test_an_indirect_write_can_follow_both_dispatch_arms(forward: str) -> None:
    rows = _rows()
    source = rows[4]
    body = source.body.replace(
        "}\n    return b.sheet", "} else { setText(b) }; finish(b, mode)\n    return b.sheet"
    )
    rows[4] = _unit("Load", body, source.start_line)
    rows.append(_unit("setText", "func setText(b *builder) { b.sheet.Text = alternate() }", 1000))
    rows.append(_unit("finish", "func finish(b *builder, mode string) { " + forward + " }", 1010))
    await _keeps_lead(rows, budget=700)


@pytest.mark.parametrize(
    "effect",
    [
        "v.Text, err = readInput()",
        "v.Text, _ = readInput()",
        "replace(&v.Text)",
        "replace(&(v.Text))",
        "p := &v.Text",
        "v.Text += suffix",
        "v.Text[0] = other",
        "a setter to overwrite v.Text and continue",
    ],
)
async def test_a_write_or_escape_is_not_an_observation(effect: str) -> None:
    query = _QUERY.replace("What is in v.Text?", "I then use " + effect + ".")
    await _keeps_lead(_rows(), budget=700, query=query)
