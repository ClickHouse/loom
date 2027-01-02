"""A package function's return type can identify the method the caller uses."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_go_method_path import _fill, _pin, _unit
from tests.unit.test_code_related_methods import _order, _state

_DIRECT = 'I call pack.Open(path, "r").Size(). What does it return for an empty file?'
_LOCAL = "With v := pack.Open(path, flags), what does v.Size() return for an empty file?"


def _rows() -> list[CodeUnit]:
    return [
        _unit("Open", "func Open(path, mode string) *Page { return read(path, mode) }", 1),
        *_fill(),
        _unit("File::Size", "func (f *File) Size() int { return 12 }", 42),
        _unit("Page::Size", "func (p *Page) Size() int { return p.count(true) }", 51),
        _unit("Page::count", "func (p *Page) count(all bool) int { return len(p.items) }", 70),
    ]


@pytest.mark.parametrize(
    "query",
    [_DIRECT, _LOCAL, _DIRECT.replace("for an empty file", "on an invalid path")],
)
async def test_a_typed_result_reaches_only_its_own_method(query: str) -> None:
    st, rows = _state(), _rows()
    _pin(st, rows[0])
    order = await place_related(st, rows, query, [])
    assert [u.unit_id for u in order[:3]] == ["Open", "Page::Size", "Page::count"]
    assert st.body_group == ("Page::Size", "Page::count")
    assert [u.score for u in order] == [u.score for u in rows]
    assert sorted(u.unit_id for u in order) == sorted(u.unit_id for u in rows)
    assert order[6] == rows[6]


@pytest.mark.parametrize(
    "steps",
    [
        "pack.Open(doc, mode).Slice(1).Size()",
        "v := pack.Open(doc, mode).Slice(1); v.Size()",
        "p := pack.Open(doc, mode); v := p.Slice(1); v.Size()",
    ],
)
async def test_chaining_rechecks_the_type_after_each_call(steps: str) -> None:
    rows, st = _rows(), _state()
    rows.extend(
        [
            _unit(
                "Page::Slice", "func (p Page) Slice(start int) *View { return p.slice(start) }", 80
            ),
            _unit("Page::slice", "func (p Page) slice(i int) *View { return p.views[i] }", 83),
            _unit("View::Size", "func (v View) Size() int { return len(v.contents) }", 90),
        ]
    )
    _pin(st, rows[0])
    order = await place_related(st, rows, f"I run `{steps}`. What does it return?", [])
    assert [u.unit_id for u in order[:3]] == ["Open", "Page::Slice", "View::Size"]
    assert st.body_group == ("Page::Slice", "View::Size")


@pytest.mark.parametrize(
    "shadow",
    [
        "pack := alternate",
        "var pack Proxy",
        "var first, pack Proxy",
        "func check(pack *Client)",
        "func (pack *Client) validate()",
        "func check(first, pack *Client)",
        "type pack Worker",
        'import pack "foreign/source"',
        "pack = client",
        "pack, ok := clients[id]",
        "pack, ok = clients[id]",
        "_, pack, valid := lookup(id)",
    ],
)
async def test_a_shadowed_package_cannot_provide_the_type(shadow: str) -> None:
    rows, st = _rows(), _state()
    _pin(st, rows[0])
    assert await place_related(st, rows, f"I set {shadow}. {_DIRECT}", []) is rows


@pytest.mark.parametrize("index", [1, 2, 4])
async def test_a_leading_hit_and_the_named_producer_keep_their_positions(index: int) -> None:
    rows = _rows()
    function = rows.pop(0)
    rows.insert(index, function)
    st = _state()
    _pin(st, function)
    order = await place_related(st, rows, _DIRECT, [])
    assert order[0] == rows[0] and order[index] == function
    assert st.body_group == ("Page::Size", "Page::count")
    assert set(st.body_group).issubset(u.unit_id for u in order[:5])


@pytest.mark.parametrize(
    "q",
    [
        "Where is pack.Open(path, mode).Size() defined?",
        "Which tests cover pack.Open(path, mode).Size()?",
        "Who calls pack.Open(path, mode).Size()?",
        "Does remote.Open(path, mode).Size() return a count?",
        "I call pack.Open(path, mode). What does thing.Size() return?",
        'What does emit("pack.Open(path, mode).Size()") return?',
        "What does pack.Open(path, mode)[0].Size() return?",
        "I use v := pack.Open(path, mode).File(). What does v.Size() return?",
        "I use v := pack.Open(path, mode). Then v = load(). What does v.Size() return?",
        "I use v := pack.Open(path, mode), then pass &v. What does v.Size() return?",
        "With v := pack.Open(path, mode), what does other.v.Size() return?",
        "I set v, err := pack.Open(path, mode). What does v.Size() return?",
        "What does pack.Open(path, mode).Size() return and where is it defined?",
        "I run pack.Open(buf, mode).Size(). What other methods call it and why?",
        "I run pack.Open(test, mode).Size(). What other methods call it and why?",
        "Where is it defined? What does pack.Open(doc, mode).Size() return?",
        "Show the documentation. What does pack.Open(doc, mode).Size() return?",
        "List the callers. What does pack.Open(doc, mode).Size() return?",
        "What does pack.Open(path).Size() return?",
        "What does pack.Open(path, mode).Size(42) return?",
        "What does pack.Open(path, mode).Size() return? Which examples use it?",
        "I execute go(pack.Open(path, mode)).Size(). What does it return?",
        "What does pack.Open(path, mode).Size() return? Show the tests too?",
        "I set v := pack.Open(path, mode) + other. What does v.Size() return?",
        'I print this string: `fmt.Println("pack.Open(path, mode).Size()")`. What does it return?',
    ],
)
async def test_neither_a_name_nor_a_different_receiver_establishes_the_call(q: str) -> None:
    rows, st = _rows(), _state()
    _pin(st, rows[0])
    assert await place_related(st, rows, q, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "q",
    [
        "I run pack.Open(buf, mode).Size(). What other methods call it and why?",
        "When do other methods call pack.Open(buf, mode).Size()?",
        "Which functions call pack.Open(buf, mode).Size() and what do they do?",
        "What does the function wrapping pack.Open(buf, mode).Size() return?",
    ],
)
async def test_a_caller_request_keeps_the_method_that_makes_the_call(q: str) -> None:
    st, rows = _state(), _rows()
    rows[4] = _unit("Log", "func Log(p Page) { println(p.Size()) }", 27)
    _pin(st, rows[0])
    order = await _order(st, rows, q)
    assert rows[4].unit_id in [u.unit_id for u in order[:5]]
    assert not st.body_group


@pytest.mark.parametrize(
    "declaration",
    [
        "func Open(a, b string) (*Page, error) { return nil, nil }",
        "func Open(a, b string) []Page { return nil }",
        "func Open(a, b string) pkg.Page { return nil }",
        "func Open(a, b string) FileHandle { return nil }",
        "func Open(a, b string) *Page {",
        "func Other(a, b string) *Page { return nil }",
    ],
)
async def test_an_unresolved_type_cannot_supply_a_receiver(declaration: str) -> None:
    rows, st = _rows(), _state()
    rows[0] = rows[0].model_copy(update={"body": declaration})
    _pin(st, rows[0])
    assert await place_related(st, rows, _DIRECT, []) is rows


@pytest.mark.parametrize("index", [0, 7])
async def test_a_second_declaration_including_a_hidden_one_keeps_the_order(index: int) -> None:
    rows, st = _rows(), _state()
    _pin(st, rows[0])
    other = rows[index].model_copy(update={"unit_id": "other", "path": "other.go"})
    assert await place_related(st, [*rows, other], _DIRECT, []) == [*rows, other]
    assert await place_related(st, rows, _DIRECT, [other]) is rows


@pytest.mark.parametrize("k", [1, 2, 4, 5, 9])
async def test_a_short_page_uses_the_same_pool(k: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows, st = _rows(), _state()
    query = "I call pack.Open(doc, mode).Size(). What number do I get back?"
    _pin(st, rows[0])
    expected = await _order(st, rows, query, k=5)
    assert expected[1].unit_id == "Page::Size"
    assert st.body_group == ("Page::Size", "Page::count")
    st = _state()
    _pin(st, rows[0])
    assert await _order(st, rows, query, k=k) == expected
    assert st.result.pool == expected


async def test_the_receiver_and_the_field_delegate_share_a_small_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    st, rows = _state(), _rows()
    rows[0] = _unit(
        "Open",
        "func Open(a, b string) Page {\n" + "    validate(a)\n" * 130 + "    return Page{}\n}",
        100,
    )
    rows[7] = _unit(
        "Page::Size", "func (p Page) Size() int {\n out := p.count(true)\n return out.size\n}", 51
    )
    rows[8] = _unit(
        "Page::count", "func (p Page) count(all bool) stats { return summarize(p) }", 70
    )
    query = "With v := pack.Open(doc, mode), what is the exact number v.Size() returns?"
    _pin(st, rows[0])
    ordered = await _order(st, rows, query)
    assert st.body_group == ("Page::Size", "Page::count")
    cards, _ = budget_units(ordered[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [cards[0], *ordered[1:3], *cards[3:]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ordered,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.units[0].elided
    assert st.result.units[1:3] == ordered[1:3]
    assert st.result.tokens_returned <= cap
