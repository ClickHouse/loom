"""Trait adapters can pass a value to methods from other impl blocks."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_rust import parse_rust
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from tests.unit.test_code_related_methods import _order, _state
from tests.unit.test_code_rust_evidence import _other

_PULSE = (
    "pub trait Pulse {\n"
    + "    /// A clock advances one step per tick.\n" * 20
    + """    fn now(&self) -> u32;
    /// use beacons::Pulse;
    fn pair<U: Pulse>(self, other: U) -> Pair<Self, U>
    where Self: Sized,
    {
        Pair::new(self, other)
    }
    fn dial(self) -> Dial<Self> where Self: Sized {
        Dial::new(self)
    }
    /// use beacons::{Clock, Pulse};
    fn delay(self, by: u32) -> Delay<Self> where Self: Sized {
        Delay::new(self, by)
    }
    fn try_fire(&mut self, time: u32) -> bool {
        time >= self.now()
    }
    fn signal(&self) -> u32 {
        self.now()
    }
}
"""
)
_CLOCKS = """pub struct Pair<A, B> { first: A, second: B }
impl<A, B> Pulse for Pair<A, B>
where A: Pulse, B: Pulse,
{
    fn now(&self) -> u32 { self.first.now() }
}
pub struct Dial<T> { clock: T }
impl<T: Pulse + Sized> signals::Inspect for Dial<T> {
    fn level(&self) -> u32 { self.clock.now() }
}
impl<T: Pulse + Sized> signals::Record for Dial<T> {
    fn tick(&mut self) -> u32 { self.clock.now() + 1 }
}
pub struct Delay<T> { clock: T, by: u32 }
impl<T> Delay<T> {
    pub fn reset_delay(&mut self, by: u32) { self.by = by }
}
impl<T: Pulse> Pulse for Delay<T> {
    fn now(&self) -> u32 { self.clock.now() + self.by }
    fn signal(&self) -> u32 { self.clock.now() }
}
impl<T> Meter<T> {
    pub fn reset_delay(&mut self, by: u32) { self.rate = by }
}
"""
_DIAL = (
    "I use beacons::Pulse::pair and call dial() on the pair. "
    "What does Inspect::level show? How many ticks does Record::tick count?"
)
_DELAY = (
    "I use beacons::Pulse::delay and call try_fire with a later time. "
    "What happens? Afterward I call reset_delay(2) and then signal(). What value comes back?"
)


def _rows(dial: bool) -> list[CodeUnit]:
    rows = []
    parts = []
    for module, source in (("pulse", _PULSE), ("clocks", _CLOCKS)):
        for chunk in chunk_file(parse_rust(f"src/{module}.rs", source.encode()), max_chars=1000):
            u = unit_from_chunk(asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")})
            u.via = "both"
            if u.symbol == "crate::pulse::Pulse":
                parts.append(u)
            elif u.symbol:
                rows.append(u)
    assert len(parts) > 1
    names = (
        ["Pulse::dial", "Dial::level", "Pulse::pair", "Dial::impl Inspect", "Dial::tick"]
        if dial
        else ["Pulse::try_fire", "Pulse::signal", "Delay::reset_delay", "Dial", "Delay::signal"]
    )
    front = [parts.pop(0 if dial else -1)]
    for name in names:
        u = next(u for u in rows if u.symbol.endswith("::" + name))
        rows.remove(u)
        front.append(u)
    hits = [*front, *rows, *parts]
    for i, unit in enumerate(hits, 1):
        unit.score = 1.0 / i
        unit.vector_rank = unit.lexical_rank = i
    return hits


@pytest.mark.parametrize(("dial", "question"), [(True, _DIAL), (False, _DELAY)])
async def test_return_type_binds_the_method_beside_the_other_calls(
    dial: bool, question: str
) -> None:
    rows = _rows(dial)
    visible = [u for u in rows if u.symbol != rows[0].symbol or u is rows[0]]
    expected = [*visible[:4], visible[5], visible[4], *visible[6:]]
    for size in (1, 3, 5, 10):
        st = _state()
        st.definition_rows = [{"chunk_id": rows[1].unit_id, "symbol_ids": ["method"]}]
        st.work["named_definitions"] = 1
        order = await _order(st, rows, question, k=size)
        assert [u.unit_id for u in order] == [u.unit_id for u in expected]
        assert [u.score for u in order] == [u.score for u in visible]
        assert st.result.pool == order[:_POOL_KEEP]
        assert st.body_group == tuple(u.unit_id for u in expected[1:5])
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = max(
        sum(map(estimate_unit_tokens, cards)),
        sum(map(estimate_unit_tokens, [cards[0], *order[1:5]])),
    )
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
        question=question,
    )
    assert st.result.units == [cards[0], *order[1:5]]
    assert st.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "query",
    [
        _DIAL.replace("beacons", "elsewhere"),
        _DIAL.replace("beacons", "crate::private"),
        _DIAL.replace("dial() on the pair", "super::dial()"),
        _DIAL.replace("dial() on the pair", "self::dial()"),
        _DIAL.replace("dial() on the pair", "Self::dial()"),
        _DIAL.replace("pair and call dial() on the pair", "pair(clock, dial())"),
        _DIAL.replace("Inspect::level", "other.level()"),
        _DIAL.replace("Record::tick", "Display::tick"),
        _DIAL.replace("dial()", "dial(other())"),
        _DIAL.replace("dial()", "dial!()"),
        _DIAL.replace("dial()", "dial::<Foo>()"),
        _DIAL.replace("What does Inspect::level show?", "Who calls Inspect::level?"),
        _DIAL.replace("What does Inspect::level show?", "Where is Inspect::level defined?"),
        _DIAL.replace("What does Inspect::level show?", "Which tests cover Inspect::level?"),
    ],
)
async def test_another_subject_does_not_select_an_adapter(query: str) -> None:
    rows = _rows(True)
    st = _state()
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("Pulse::pair", "Pair<Self, U>", "Pair<Other, U>"),
        ("Pulse::pair", "Pair<Self, U>", "Pair<Self, String>"),
        ("Pulse::pair", "U: Pulse", "U: Clone"),
        ("Pulse::pair", "pair<U: Pulse>", "pair<U>"),
        ("Pulse::pair", "use beacons::Pulse;", "use beacons::PulseRate;"),
        ("Pulse::dial", "Dial<Self>", "Dial<Other>"),
        ("Pair::impl Pulse", "Pulse for", "legacy::Pulse for"),
        ("Pair::impl Pulse", "B: Pulse", "B: Clone"),
        ("Dial::impl Record", "Record for", "Emit for"),
        ("Dial::impl Record", "Dial<T>", "legacy::Dial<T>"),
        ("Dial::impl Record", "Dial<T>", "Dial<u32>"),
        (
            "Dial::impl Record",
            "impl<T: Pulse + Sized> signals::Record for Dial<T>",
            "impl<T, U> signals::Record for Dial<T, U>",
        ),
        ("Dial::impl Record", "fn tick", "fn other"),
        ("Dial::level", "level(&self) -> u32", "level(self) -> Other"),
        ("Dial::tick", "tick(&mut self)", "tick()"),
        ("Dial::tick", "+ 1 }", "+ 1"),
    ],
)
async def test_adapter_methods_need_complete_and_compatible_declarations(
    name: str, before: str, after: str
) -> None:
    rows = _rows(True)
    unit = next(u for u in rows if u.symbol.endswith("::" + name))
    assert before in unit.body
    unit.body = unit.body.replace(before, after)
    st = _state()
    assert (await _order(st, rows, _DIAL))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize(
    "case",
    [
        "split",
        "header",
        "another_crate",
        "name_conflict",
        "outside",
        "unranked",
        "missing",
        "weak",
        "pinned",
    ],
)
async def test_an_ambiguous_or_missing_method_keeps_the_original_page(case: str) -> None:
    rows = _rows(False)
    st = _state()
    method = rows[5]
    if case == "split":
        rows[-1].body = rows[-1].body.replace("trait Pulse", "trait Other")
    elif case == "header":
        rows[0].body = rows[0].body.replace("pub trait Pulse", "trait Pulse")
    elif case == "another_crate":
        rows.append(rows[0].model_copy(update={"path": "other/src/pulse.rs", "unit_id": "other"}))
    elif case == "name_conflict":
        rows.append(method.model_copy(update={"unit_id": "alternate"}))
    elif case == "outside":
        method.start_line = method.end_line = 60
    elif case == "unranked":
        rows[5:5] = [_other(i) for i in range(10, 10 + _POOL_KEEP)]
    elif case == "missing":
        rows.remove(method)
    elif case == "weak":
        method.via = "vector"
    else:
        st.definition_rows = [{"chunk_id": rows[4].unit_id, "symbol_ids": ["a"]}]
        st.work["named_definitions"] = 1
    assert (await _order(st, rows, _DELAY))[:5] == rows[:5]
    assert not st.body_group


def _delay_calls() -> list[CodeUnit]:
    rows = _rows(False)
    front = [rows.pop(0)]
    for name in ("Dial", "Pair", "Pulse::delay", "Meter::reset_delay", "Pulse::signal"):
        unit = next(u for u in rows if u.symbol.endswith("::" + name))
        rows.remove(unit)
        front.append(unit)
    return front + rows


async def test_an_inner_closing_brace_cannot_prove_the_trait_default_is_inherited() -> None:
    source = _CLOCKS.replace(
        "fn signal(&self) -> u32 { self.clock.now() }",
        "fn signal(&self) -> u32 { self.clock.now()" + " + 1" * 30 + " }",
    )
    chunks = [
        c
        for c in chunk_file(parse_rust("src/clocks.rs", source.encode()), max_chars=200)
        if c.scope.endswith("::Delay::impl Pulse")
    ]
    assert len(chunks) > 1
    first = chunks[0]
    assert first.content.rstrip().endswith("self.by }")
    partial = unit_from_chunk(asdict(first) | {"chunk_id": first.chunk_id("ns")})
    rows = [
        u
        for u in _delay_calls()
        if not u.symbol.endswith(("::Delay::signal", "::Delay::impl Pulse"))
    ]
    rows.append(partial)
    st = _state()
    query = "I use beacons::Pulse::delay and call signal(). What value comes back?"
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize("inherent", [False, True])
@pytest.mark.parametrize(
    "item",
    [
        "handlers::generate!();",
        "generate! { signal }",
        "generate![signal];",
    ],
)
async def test_an_item_macro_can_supply_an_override(inherent: bool, item: str) -> None:
    role = "impl<T> Delay<T>" if inherent else "impl<T: Pulse> Pulse for Delay<T>"
    source = role + " {\n    " + item + "\n    fn now(&self) -> u32 { self.clock.now() }\n}\n"
    suffix = "::Delay::impl" if inherent else "::Delay::impl Pulse"
    chunk = next(
        c
        for c in chunk_file(parse_rust("src/clocks.rs", source.encode()))
        if c.scope.endswith(suffix)
    )
    rows = [u for u in _delay_calls() if not u.symbol.endswith((suffix, "::Delay::signal"))]
    if inherent:
        outline = next(u for u in rows if u.symbol.endswith("::Delay::impl Pulse"))
        outline.body = "impl<T: Pulse> Pulse for Delay<T> {\nfn now(&self) -> u32 { 0 }\n}"
    rows.append(unit_from_chunk(asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")}))
    st = _state()
    query = "I use beacons::Pulse::delay. I call signal() on a Delay. What happens?"
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


async def test_a_conditional_override_needs_the_build_configuration() -> None:
    rows = _delay_calls()
    outline = next(u for u in rows if u.symbol.endswith("::Delay::impl Pulse"))
    outline.body = outline.body.replace("fn signal(", '#[cfg(feature = "extra")]\n    fn signal(')
    st = _state()
    query = "I use beacons::Pulse::delay. I call signal() on a Delay. What happens?"
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize("argument", ["&other", " &mut other", "other", "&other.clock"])
async def test_qualified_calls_can_supply_an_independent_receiver(argument: str) -> None:
    rows = _delay_calls()
    st = _state()
    query = (
        "Given other: Clock, I use beacons::Pulse::delay(clock, 2). "
        f"What does Pulse::signal({argument}) return?"
    )
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize(
    "request_text",
    [
        "What does Pulse::signal return for a Clock?",
        "On a Clock, what does Pulse::signal return?",
        "What does Pulse::signal return when the receiver is a Clock?",
        "Given other: Clock, what does Pulse::signal return on other?",
        "For &Clock, what does Pulse::signal return?",
        "What does Pulse::signal return for &Clock?",
        "What does Pulse::signal return for &mut clocks::Clock?",
        "What does Pulse::signal return on other: Clock?",
        "What does Pulse::signal return on other: &mut Clock?",
        "I call signal() on another Clock. What happens?",
    ],
)
async def test_another_receiver_need_not_appear_in_the_hits(request_text: str) -> None:
    rows = _delay_calls()
    st = _state()
    query = "I use beacons::Pulse::delay. " + request_text
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


async def test_other_traits_on_an_adapter_are_not_competing_receivers() -> None:
    rows = _rows(True)
    for trait, name in (("Inspect", "level"), ("Record", "tick")):
        rows.append(
            rows[2].model_copy(
                update={
                    "unit_id": trait,
                    "path": "src/signals.rs",
                    "symbol": f"crate::signals::{trait}::{name}",
                    "body": f"fn {name}(&self) -> u32 {{ 42 }}\n",
                }
            )
        )
    st = _state()
    query = _DIAL.replace("on the pair", "on a Pair").replace("show?", "show on a Dial?")
    order = await _order(st, rows, query)
    assert rows[5].unit_id in st.body_group
    assert rows[5].unit_id in {u.unit_id for u in order[:5]}


async def test_two_conditional_factories_can_have_different_results() -> None:
    rows = _delay_calls()
    outline = next(u for u in rows if u.symbol.endswith("::Pulse") and "fn delay(" in u.body)
    outline.body = outline.body.replace(
        "    fn delay(",
        '    #[cfg(not(feature = "real"))]\n    fn delay(self, by: u32) -> Pair<Self, Self> {\n'
        '    // … body elided (indexed as its own chunk) …\n    #[cfg(feature = "real")]\n    fn delay(',
    )
    st = _state()
    query = "I use beacons::Pulse::delay. Without the real feature, what does Pulse::signal return?"
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


async def test_a_raw_identifier_can_override_a_default() -> None:
    source = _CLOCKS.replace("fn signal(", "fn r#signal(")
    rows = [
        u
        for u in _delay_calls()
        if not u.symbol.endswith(("::Delay::signal", "::Delay::impl Pulse"))
    ]
    rows.extend(
        unit_from_chunk(asdict(c) | {"chunk_id": c.chunk_id("ns")})
        for c in chunk_file(parse_rust("src/clocks.rs", source.encode()))
        if c.scope.endswith(("::Delay::impl Pulse", "::Delay::r#signal"))
    )
    st = _state()
    query = "I use beacons::Pulse::delay. I call signal() on a Delay. What happens?"
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize("evidence", ["all", "impl", "method", "absent"])
async def test_a_trait_call_can_name_a_different_receiver_that_inherits_a_default(
    evidence: str,
) -> None:
    rows = _delay_calls()
    if evidence != "all":
        rows = [u for u in rows if not u.symbol.endswith("::Pair")]
    if evidence in ("method", "absent"):
        rows = [u for u in rows if not u.symbol.endswith("::Pair::impl Pulse")]
    if evidence == "absent":
        rows = [u for u in rows if "::Pair::" not in u.symbol]
    st = _state()
    query = "I use beacons::Pulse::delay. I call Pulse::signal on a Pair. What happens?"
    if evidence == "method":
        assert any(u.symbol.endswith("::Pair::now") for u in rows)
        query = "I use beacons::Pulse::delay and a Pair. What does Pulse::signal return?"
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize("evidence", ["method", "outline", "both", "structure"])
async def test_a_bare_call_on_another_named_type_does_not_select_the_adapter(evidence: str) -> None:
    rows = _delay_calls()
    if evidence == "method":
        rows = [u for u in rows if not u.symbol.endswith("::Meter::impl")]
    elif evidence == "outline":
        rows.pop(4)
    elif evidence == "structure":
        rows = [u for u in rows if "::Meter::" not in u.symbol]
        rows.append(
            rows[1].model_copy(
                update={
                    "unit_id": "meter",
                    "symbol": "crate::clocks::Meter",
                    "body": "pub struct Meter<T> { rate: T }",
                }
            )
        )
    st = _state()
    query = "I use beacons::Pulse::delay. I call reset_delay(2) on a Meter. What happens?"
    assert (await _order(st, rows, query))[:5] == rows[:5]
    assert not st.body_group


@pytest.mark.parametrize(
    "method",
    [
        '#[cfg(feature = "extra")]\n    fn extra(&self) {}',
        'fn now(&self) -> u32 { log!("}"); self.clock.now() }',
        "fn now(&self) -> u32 {\n        self.clock.now()\n    }",
        "fn now(\n        &self,\n    ) -> u32 {\n        self.clock.now()\n    }",
    ],
)
async def test_a_complete_impl_can_inherit_a_default_beside_a_multiline_method(method: str) -> None:
    source = "impl<T: Pulse> Pulse for Delay<T> {\n    " + method + "\n}\n"
    chunk = next(
        c
        for c in chunk_file(parse_rust("src/clocks.rs", source.encode()))
        if c.scope.endswith("::Delay::impl Pulse")
    )
    rows = [
        u
        for u in _delay_calls()
        if not u.symbol.endswith(("::Delay::signal", "::Delay::impl Pulse"))
    ]
    rows.append(unit_from_chunk(asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")}))
    st = _state()
    query = "I use beacons::Pulse::delay. I call signal() on a Delay. What happens?"
    order = await _order(st, rows, query)
    assert rows[5].unit_id in st.body_group
    assert rows[5].unit_id in {u.unit_id for u in order[:5]}
