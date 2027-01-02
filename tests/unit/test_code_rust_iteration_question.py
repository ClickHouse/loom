"""Rust iterator questions need the code that chooses the next value."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, estimate_unit_tokens
from tests.unit.test_code_related_methods import _order, _state
from tests.unit.test_code_rust_iterator import _SOURCE, _line, _rows

_CONFIGURED = (
    "In Rust I use `let opts = Rules { keep_empty: true, ..Rules::new() };`. "
    'Which paths do I get by iterating over `read_with("sample", opts).unwrap()`?'
)
_DEFAULT = 'What paths does `read("sample").unwrap()` yield?'


def _hits(*, default: bool = False) -> list[CodeUnit]:
    rows = _rows()
    if default:
        rows[0], rows[2] = rows[2], rows[0]
    for i, unit in enumerate(rows, 1):
        unit.vector_rank = i
        unit.score = 1 / i
    return rows


def _named(unit: CodeUnit) -> _SearchState:
    st = _state()
    st.definition_rows = [
        {"chunk_id": unit.unit_id, "kind": unit.kind, "symbol_ids": [unit.symbol]}
    ]
    st.work["named_definitions"] = 1
    return st


@pytest.mark.parametrize(
    ("query", "default"),
    [
        (_CONFIGURED, False),
        (_CONFIGURED.replace("true", "false").replace("over", "through"), False),
        (_DEFAULT, True),
        ("I have a directory with files `a` and `b`. " + _DEFAULT, True),
        ("With paths containing spaces, " + _DEFAULT, True),
        ("I use this to list files. " + _DEFAULT, True),
        ("My directory contains no source files. " + _DEFAULT, True),
        (_DEFAULT.replace("What paths", "Which absolute paths"), True),
    ],
)
async def test_the_factory_and_its_iterator_keep_one_cursor_order(
    query: str, default: bool
) -> None:
    rows = _hits(default=default)
    original = [u.model_copy(deep=True) for u in rows]
    entry, rules, other, owner, block, method, helper = rows
    if default:
        expected = [entry, method, other, rules, owner, block, helper]
        group = (entry, method, other)
    else:
        expected = [entry, rules, helper, method, other, owner, block]
        group = (entry, helper, method)
    for k in (1, 2, 4, 5, len(rows)):
        st = _named(entry if default else rules)
        order = await _order(st, rows, query, k=k)
        assert st.result.pool == order
        assert st.body_group == tuple(u.unit_id for u in group)
        assert st.direct_sources is not None
        before, direct = st.direct_sources
        assert direct == ({entry.unit_id} if default else {entry.unit_id, rules.unit_id})
        assert order == [
            unit.model_copy(update={"score": slot.score})
            for unit, slot in zip(expected, before, strict=True)
        ]
    assert rows == original


def _window(unit: CodeUnit, start: int, end: int) -> CodeUnit:
    return unit.model_copy(
        update={
            "start_line": start,
            "end_line": end,
            "body": "".join(_SOURCE.splitlines(keepends=True)[start - 1 : end]),
            "granularity": "window",
            "signature": "",
            "description": "",
        }
    )


@pytest.mark.parametrize(("default", "k"), [(True, 3), (False, 4), (False, 3)])
async def test_a_tight_page_keeps_the_physical_source_lines(default: bool, k: int) -> None:
    rows, st = _hits(default=default), _state()
    query = _DEFAULT if default else _CONFIGURED
    if not default and k == 3:
        rows[1], rows[4] = rows[4], rows[1]
    order = await _order(st, rows, query, k=k)
    if default:
        wrapper, method, builder = order[:k]
        expected = [
            _window(wrapper, wrapper.start_line, wrapper.end_line),
            method,
            _window(builder, _line("    let pending = bytes(text);"), builder.end_line),
        ]
    else:
        builder, helper, method = order[0], order[k - 2], order[k - 1]
        field = _line("    pub keep_empty: bool,")
        expected = [
            _window(builder, _line("    Ok(Rows {"), builder.end_line),
            helper,
            _window(
                method,
                _line("        if self.pending.is_empty() {"),
                _line("            return Some(Ok(item));") + 1,
            ),
        ]
        if k == 4:
            expected.insert(1, _window(order[1], field, field))
    cap = sum(map(estimate_unit_tokens, expected))
    assert cap < sum(map(estimate_unit_tokens, order[:k]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=k,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.tokens_returned <= cap
    assert st.result.units == expected
    assert st.result.pool == order


@pytest.mark.parametrize(
    "query",
    [
        _CONFIGURED.replace("true", "1"),
        _CONFIGURED.replace('"sample"', "42"),
        _CONFIGURED.replace("true", "true, keep_empty: false"),
        _CONFIGURED.replace("keep_empty", "reverse"),
        _CONFIGURED.replace("Rules::new", "Other::new"),
        _CONFIGURED.replace("opts).unwrap", "other).unwrap"),
        _CONFIGURED.replace("Which paths", "I change `opts`. Which paths"),
        _CONFIGURED.replace("Which paths", "Which source paths"),
        _CONFIGURED.replace("unwrap()", "unwrap().count()"),
        _CONFIGURED.replace("unwrap()`", "unwrap()"),
        _CONFIGURED.partition(". ")[2],
        _CONFIGURED + " " + _DEFAULT,
        _CONFIGURED + " I also need the source paths.",
        _CONFIGURED.replace("?", " and where is it defined?"),
        _CONFIGURED + " Where are the call sites?",
        _CONFIGURED + " Show the tests.",
    ],
)
async def test_only_an_unambiguous_iterator_request_can_move_results(query: str) -> None:
    rows, st = _hits(), _state()
    assert await _order(st, rows, query) == await _order(_state(), rows, query, plain=False)
    assert not st.body_group and not st.group_question
    assert not st.result_windows and st.direct_sources is None


@pytest.mark.parametrize("case", ["other definition", "duplicate", "prefix", "expired", "partial"])
async def test_incomplete_or_reserved_results_keep_their_order(case: str) -> None:
    rows, st = _hits(), _state()
    match case:
        case "other definition":
            rows[1], rows[3] = rows[3], rows[1]
            rows[1].score, rows[3].score = rows[3].score, rows[1].score
            st = _named(rows[1])
        case "duplicate":
            rows.append(rows[-1].model_copy(update={"unit_id": "another"}))
        case "prefix":
            st.result.path_prefix = "src/"
        case "expired":
            st.result.budget = Budget(0)
        case "partial":
            st.result.legs_timed_out.append("lexical")
    ordinary = await _order(_state(), rows, _CONFIGURED, plain=False)
    assert await _order(st, rows, _CONFIGURED) == ordinary
    assert not st.body_group and not st.result_windows
    assert st.direct_sources is None


@pytest.mark.parametrize(
    "query",
    [
        'With file paths and line numbers, what paths does `read("sample").unwrap()` yield?',
        _DEFAULT + " I would also like the source paths.",
        "With line numbers, " + _DEFAULT,
        _DEFAULT + " The file paths would help.",
        _DEFAULT + " The file names would help.",
        "With file names, " + _DEFAULT,
        "With file:line links, " + _DEFAULT,
        "With `file:line` links, " + _DEFAULT,
        "With a link to the source, " + _DEFAULT,
        "Without showing code, " + _DEFAULT,
        "With file and line, " + _DEFAULT,
        "With source links, " + _DEFAULT,
        "Including line numbers, " + _DEFAULT,
        "With source file names, " + _DEFAULT,
        "Line numbers only. " + _DEFAULT,
        "If possible, cite line numbers. " + _DEFAULT,
        "In Rust, cite line numbers, " + _DEFAULT,
        "In Rust, list all callers. " + _DEFAULT,
        "In Rust, with the source file and line numbers, " + _DEFAULT,
        "In Rust, with source links, " + _DEFAULT,
        "In your answer, only paths and line numbers. " + _DEFAULT,
        "In your answer, no code blocks. " + _DEFAULT,
        "In your answer, just the file paths. " + _DEFAULT,
        "I use Rust and need the source file too. " + _DEFAULT,
        "I use Rust and want no code. " + _DEFAULT,
        "The output should contain no code. " + _DEFAULT,
        "In Rust, just the file paths. " + _DEFAULT,
        "In Rust return the source file. " + _DEFAULT,
        "In your answer please include file paths and line numbers. " + _DEFAULT,
        "I would like to see line numbers. " + _DEFAULT,
        "I need no code. " + _DEFAULT,
        _DEFAULT.replace("?", " and can you link to the source?"),
        _DEFAULT + " No code.",
        _DEFAULT + " Please skip all code.",
        _DEFAULT + " Please don’t show code.",
        _DEFAULT + " Tell me the file.",
        _DEFAULT + " Please omit the source.",
        "With line numbers, " + _DEFAULT.replace("What paths", "what values"),
    ],
)
async def test_a_source_location_request_keeps_the_original_order(query: str) -> None:
    rows, st = _hits(default=True), _state()
    assert await _order(st, rows, query) == await _order(_state(), rows, query, plain=False)
    assert not st.body_group and not st.result_windows


@pytest.mark.parametrize(
    "hint, local", [("", "pending"), (": Vec<u8>", "pending"), ("", "initial")]
)
async def test_the_initializer_that_selects_the_result_fits_before_the_shorter_return(
    hint: str,
    local: str,
) -> None:
    source = _SOURCE.replace(
        "let pending = bytes(text);",
        f"let {local}{hint}" + ' = if text == "sample" { vec![42] } else { bytes(text) };',
    )
    if local != "pending":
        source = source.replace("        pending,", f"        pending: {local},")
    rows, st = _rows(source), _state()
    order = await _order(st, rows, _CONFIGURED, k=4)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=4,
        bodies="auto",
        token_budget=435,
        track_path="",
        embedder=None,
        question=_CONFIGURED,
    )
    assert st.result.tokens_returned <= 435
    assert len(st.result.units) == 4
    assert all(u.body and not u.elided for u in st.result.units)
    assert "vec![42]" in st.result.units[0].body
    assert st.result.units[0].start_line == _line("    let pending = bytes(text);")


@pytest.mark.parametrize(("k", "cap"), [(3, 420), (4, 480), (4, 560)])
async def test_a_later_yield_in_a_sibling_branch_keeps_its_source(k: int, cap: int) -> None:
    source = _SOURCE.replace("A leading comment can include a fake return Some(Ok(item)).", "Read.")
    source = source.replace(
        source[
            source.index("        if self.pending") : source.index(
                "\n    }\n}", source.index("fn next")
            )
        ],
        """        loop {
            if self.pending.last() == Some(&0) {
                self.pending.pop();
                refill(&mut self.pending, self.rules);
            }
            let item = self.pending.pop()?;
            if item == 0 { return Some(Ok(0)); }
            if item.is_ascii_whitespace() { continue; }
            return Some(Ok(item.to_ascii_uppercase()));
        }""",
    ).replace(
        "    if policy.keep_empty",
        "    // Check the final element first.\n"
        "    if policy.reverse { items.reverse(); }\n"
        "    if items.last() == Some(&0) { items.pop(); }\n"
        "    if policy.keep_empty",
    )
    rows = _rows(source)
    rows[2], rows[5] = rows[5], rows[2]
    for i, unit in enumerate(rows, 1):
        unit.vector_rank = i
        unit.score = 1 / i
    query = _CONFIGURED.replace("paths", "values")
    for plain in (False, True):
        st = _state()
        order = await _order(st, rows, query, k=k, plain=plain)
        await _serve_page(
            cast(Any, Mock(spec_set=[])),
            "o",
            "ns",
            st,
            order,
            top_k=k,
            bodies="auto",
            token_budget=cap,
            track_path="",
            embedder=None,
            question=query,
        )
        assert st.result.tokens_returned <= cap
        method = next(u for u in st.result.units if u.symbol.endswith("::next"))
        assert "return Some(Ok(0))" in method.body
        assert "item.is_ascii_whitespace()" in method.body
        assert "return Some(Ok(item.to_ascii_uppercase()))" in method.body


async def test_the_option_and_its_reader_fit_before_the_iterator_on_a_short_page() -> None:
    rows, st = _hits(), _state()
    order = await _order(st, rows, _CONFIGURED, k=3)
    builder, fields, helper = order[:3]
    assert helper.symbol.endswith("::refill")
    field = _line("    pub keep_empty: bool,")
    expected = [
        _window(builder, _line("    Ok(Rows {"), builder.end_line),
        _window(fields, field, field),
        helper,
    ]
    cap = sum(map(estimate_unit_tokens, expected))
    assert cap < sum(map(estimate_unit_tokens, order[:3]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=3,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_CONFIGURED,
    )
    assert st.result.tokens_returned <= cap
    assert st.result.units == expected
    assert st.result.pool == order and order[3].symbol.endswith("::next")


async def test_a_second_yield_in_the_same_branch_keeps_its_source() -> None:
    source = _SOURCE.replace(
        "return Some(Ok(item));",
        "if item != 0 { return Some(Ok(item)); }\n            return Some(Ok(42));",
    ).replace(
        "    if policy.keep_empty",
        "    // Check the final element first.\n"
        "    if policy.reverse { items.reverse(); }\n"
        "    if items.last() == Some(&0) { items.pop(); }\n"
        "    if policy.keep_empty",
    )
    rows = _rows(source)
    rows[2], rows[5] = rows[5], rows[2]
    for i, unit in enumerate(rows, 1):
        unit.vector_rank = i
        unit.score = 1 / i
    for plain in (False, True):
        st = _state()
        order = await _order(st, rows, _CONFIGURED, k=4, plain=plain)
        await _serve_page(
            cast(Any, Mock(spec_set=[])),
            "o",
            "ns",
            st,
            order,
            top_k=4,
            bodies="auto",
            token_budget=470,
            track_path="",
            embedder=None,
            question=_CONFIGURED,
        )
        assert st.result.tokens_returned <= 470
        method = next(u for u in st.result.units if u.symbol.endswith("::next"))
        assert "if item != 0" in method.body
        assert "return Some(Ok(42))" in method.body


@pytest.mark.parametrize(
    "guard",
    [
        'if text == "sample" { return Err(Fault); }',
        'if text == "sample" { return Ok(Rows { pending: Vec::new(), rules, }); }',
        "validate(text)?;",
    ],
)
async def test_an_early_builder_outcome_stays_on_a_tight_page(guard: str) -> None:
    source = _SOURCE.replace("    let pending", f"    {guard}\n    let pending")
    rows = _rows(source)
    for plain in (False, True):
        st = _state()
        order = await _order(st, rows, _CONFIGURED, k=4, plain=plain)
        await _serve_page(
            cast(Any, Mock(spec_set=[])),
            "o",
            "ns",
            st,
            order,
            top_k=4,
            bodies="auto",
            token_budget=400,
            track_path="",
            embedder=None,
            question=_CONFIGURED,
        )
        assert st.result.tokens_returned <= 400
        assert guard in st.result.units[0].body


async def test_a_numbered_preview_keeps_each_guard_and_the_complete_option_reader() -> None:
    source = _SOURCE.replace(
        "    let pending",
        """    validate(text)?;
    let _ = "unrelated return or ?";
    if text.len() < 10 {
        if text.is_empty() {
            return Err(Fault);
        }
        return Ok(Rows { pending: Vec::new(), rules, });
    }
    let pending""",
    ).replace(
        "    if policy.keep_empty",
        "    // A lengthy explanation of the policy.\n" * 14
        + '    let _ = "first\n// part of a string\nlast";\n    if policy.keep_empty',
    )
    rows, st = _rows(source), _state()
    order = await _order(st, rows, _CONFIGURED, k=4)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=4,
        bodies="auto",
        token_budget=490,
        track_path="",
        embedder=None,
        question=_CONFIGURED,
    )
    assert st.result.tokens_returned <= 490
    builder, _, helper, method = st.result.units
    assert builder.granularity == helper.granularity == "preview"
    lines = source.splitlines(keepends=True)
    for unit in (builder, helper):
        assert all(
            line == lines[int(number) - 1]
            for number, line in (
                entry.split("\t", 1) for entry in unit.body.splitlines(keepends=True)
            )
        )
    assert "validate(text)?;" in builder.body and "unrelated" not in builder.body
    assert "if text.len() < 10" in builder.body and "if text.is_empty()" in builder.body
    assert "return Err(Fault);" in builder.body and "return Ok(Rows" in builder.body
    assert "let pending = bytes(text);" in builder.body
    assert "// part of a string" in helper.body
    assert "if policy.keep_empty" in helper.body and "items.push(0);" in helper.body
    assert "refill(&mut self.pending, self.rules);" in method.body
