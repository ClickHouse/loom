"""A tuple can receive a different type from the values in the input iterator."""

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
from tests.unit.test_code_rust_evidence import _other, _unit

_TRAIT = """pub trait Label: Sized {
    /// use crateset::{Label, Lane};
    fn mark<F>(self, check: F) -> Lane<Self, Self>
    where F: FnOnce(&Self) -> bool,
    {
        if check(&self) { Lane::High(self) } else { Lane::Low(self) }
    }
}
"""
_COLLECTIONS = """impl<A, B, L, R> Extend<Lane<L, R>> for (A, B)
where
    A: Extend<L>,
    B: Extend<R>,
{
    fn extend<I>(&mut self, values: I)
    where I: IntoIterator<Item = Lane<L, R>>,
    {
        for value in values {
            match value {
                Lane::High(x) => self.0.extend([x]),
                Lane::Low(x) => self.1.extend([x]),
            }
        }
    }
}
impl<V> Bag<V> {
    fn extend(&mut self, values: Vec<V>) { self.items.extend(values) }
    /// Returns all the stored values in their insertion order.
    fn into_iter(self) -> SomeIter<V> { self.items.into_iter() }
}
"""
_QUERY = (
    "I use `crateset::Label`. I have `let mut output = (vec![2, 3], vec![]);` "
    "and run `output.extend(vec![6, 0].into_iter().map(|x| x.mark(|i| *i > 3)));`. "
    "What is in `output.0` after this? What is in `output.1`?"
)


def _rows(trait: str = _TRAIT, collections: str = _COLLECTIONS) -> list[CodeUnit]:
    units: dict[str, CodeUnit] = {}
    for module, source in (("label", trait), ("collections", collections)):
        for c in chunk_file(parse_rust(f"src/{module}.rs", source.encode())):
            if c.scope:
                unit = unit_from_chunk(asdict(c) | {"chunk_id": c.chunk_id("ns")})
                unit.via = "both"
                units[c.scope.split("::", 2)[-1]] = unit
    owner = next(key for key in units if "::" not in key)
    member = next(key for key in units if key.startswith(owner + "::"))
    rows = [
        units.pop("Bag::into_iter"),
        _other(2),
        units.pop(owner),
        units.pop(member),
        _other(5),
        units.pop("Bag::extend"),
        *units.values(),
    ]
    for i, u in enumerate(rows, 1):
        u.score = 1.0 / i
        u.vector_rank = u.lexical_rank = i
    return rows


async def test_iterator_input_keeps_its_mapper_and_the_tuple_consumer() -> None:
    rows = _rows()
    method = next(u for u in rows if u.symbol.endswith("::(A, B)::extend"))
    block = next(u for u in rows if u.symbol.endswith("::(A, B)::impl Extend"))
    rows.remove(block)
    rows.extend(_other(i) for i in range(10, 10 + _POOL_KEEP))
    rows.append(block)
    expected = [rows[0], method, rows[2], rows[3], rows[1]]
    for k in (1, 3, 5, 10):
        st = _state()
        order = await _order(st, rows, _QUERY, k=k)
        assert [u.unit_id for u in order[:5]] == [u.unit_id for u in expected]
        assert [u.score for u in order] == [u.score for u in rows]
        assert st.result.pool == order[:_POOL_KEEP]
        assert st.body_group == (method.unit_id, rows[3].unit_id)
    cards, _ = budget_units(order[:5], 0, bodies="none")
    served = [cards[0], order[1], cards[2], order[3], order[4]]
    cap = sum(map(estimate_unit_tokens, served))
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
    assert st.result.units == served
    assert st.result.tokens_returned <= cap


@pytest.mark.parametrize("method", ["send", "extend"])
async def test_another_trait_can_accept_three_destinations(method: str) -> None:
    trait = """pub trait Classify: Sized {
    fn grade(self, normalize: bool) -> Route<Self, Self, Self> {
        choose(self, normalize)
    }
}
"""
    source = """impl<X, Y, Z, P, Q, S> Distribute<Route<P, Q, S>> for (X, Y, Z)
where X: Extend<P>, Y: Extend<Q>, Z: Extend<S>,
{
    fn send<Items>(&mut self, items: Items)
    where Items: IntoIterator<Item = Route<P, Q, S>>,
    {
        self.process(items)
    }
}
"""
    rows = _rows(trait, source.replace("send<", f"{method}<") + _COLLECTIONS)
    query = (
        "With crate::label::Classify I run let mut buckets = (Vec::new(), vec![], vec![false]); "
        f"buckets.{method}(batch.into_iter().map(move |flag| flag.grade(true))); "
        "What does buckets.2 contain?"
    )
    st = _state()
    order = await _order(st, rows, query)
    assert order[1].symbol.endswith(f"::(X, Y, Z)::{method}")
    assert st.body_group == (order[1].unit_id, rows[3].unit_id)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("crateset", "another"),
        _QUERY.replace("crateset::Label", "Label"),
        _QUERY.replace("vec![2, 3], ", ""),
        _QUERY.replace("vec![2, 3]", "vec![], vec![]"),
        _QUERY.replace("vec![2, 3]", "other"),
        _QUERY.replace("and run", "and let mut output = new; then run"),
        _QUERY.replace("output.extend", "left.extend"),
        _QUERY.replace("x.mark", "y.mark"),
        _QUERY.replace("x.mark", "x.other"),
        _QUERY.replace("x.mark", "x.mark().other"),
        _QUERY.replace("map(|x|", "filter(|x|"),
        _QUERY.replace("map(|x|", "map(|x| other(x);"),
        _QUERY.replace("output.0", "other.0"),
        _QUERY.replace("output.0", "output.3"),
        _QUERY.split("What")[0] + "What does other() do?",
        _QUERY.split("What")[0] + "Who calls extend on output?",
        _QUERY.split("What")[0] + "Which tests cover output.extend?",
        _QUERY.split("What")[0] + "Where is output.extend defined?",
    ],
)
async def test_the_query_must_bind_the_tuple_and_the_mapped_value(query: str) -> None:
    rows, st = _rows(), _state()
    assert await _order(st, rows, query) == rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("Label", "fn mark", "fn other"),
        ("Label", "fn mark", "#[cfg(test)]\n    fn mark"),
        ("Label::mark", "use crateset", "use unknown"),
        ("Label::mark", "Lane<Self, Self>", "Other<Self, Self>"),
        ("Label::mark", "Lane<Self, Self>", "Lane<Self>"),
        ("Label::mark", "Lane<Self, Self>", "inner::Lane<Self, Self>"),
        ("Label::mark", "Lane<Self, Self>", "bool where F: Fn() -> Lane<Self, Self>"),
        ("(A, B)::impl Extend", "fn extend", "fn other"),
        ("(A, B)::impl Extend", "fn extend", "#[cfg(test)]\n    fn extend"),
        ("(A, B)::impl Extend", "(A, B)", "(A, A)"),
        ("(A, B)::impl Extend", "A: Extend<L>", "A: Extend<L> + Special"),
        ("(A, B)::impl Extend", "Extend<Lane", "Other<Lane"),
        ("(A, B)::impl Extend", "Lane<L, R>", "Lane<L, L>"),
        ("(A, B)::extend", "Lane<L, R>", "Lane<R, L>"),
        ("(A, B)::extend", "IntoIterator", "Other"),
        ("(A, B)::extend", "&mut self", "self"),
    ],
)
async def test_source_must_bind_both_methods_to_the_same_item(
    name: str, before: str, after: str
) -> None:
    rows, st = _rows(), _state()
    unit = next(u for u in rows if u.symbol.endswith("::" + name))
    assert before in unit.body
    unit.body = unit.body.replace(before, after)
    assert await _order(st, rows, _QUERY) == rows
    assert not st.body_group


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "outside",
        "one_leg",
        "pinned",
        "second_crate",
        "split",
        "unranked",
        "long",
        "competing_impl",
        "duplicate",
        "override",
        "delivered",
    ],
)
async def test_a_missing_or_ambiguous_target_keeps_its_order(case: str) -> None:
    rows, st = _rows(), _state()
    method = next(u for u in rows if u.symbol.endswith("::(A, B)::extend"))
    block = next(u for u in rows if u.symbol.endswith("::(A, B)::impl Extend"))
    if case == "missing":
        rows.remove(block)
    elif case == "outside":
        method.end_line = block.end_line
    elif case == "one_leg":
        method.via = "lexical"
    elif case == "pinned":
        st.definition_rows = [
            {"chunk_id": rows[1].unit_id, "symbol_ids": ["fixed"], "kind": rows[1].kind}
        ]
        st.work["named_definitions"] = 1
    elif case == "second_crate":
        rows.append(rows[3].model_copy(update={"unit_id": "other", "path": "other/src/lib.rs"}))
    elif case == "split":
        block.body = block.body.rstrip()[:-1]
    elif case == "unranked":
        rows[5:5] = [_other(i) for i in range(10, 10 + _POOL_KEEP)]
    elif case == "long":
        method.body = "/// extra\n" * 1000 + method.body
    elif case == "competing_impl":
        rows.append(
            block.model_copy(
                update={"unit_id": "alternate", "symbol": "crate::collections::(U, V)::impl Extend"}
            )
        )
    elif case == "duplicate":
        rows.append(method.model_copy(update={"unit_id": "duplicate"}))
    elif case == "override":
        rows.append(
            block.model_copy(
                update={
                    "unit_id": "override",
                    "symbol": "crate::collections::Special::impl Label",
                    "body": "impl Label for Special { fn mark(self, b: bool) -> Lane { todo!() } }",
                }
            )
        )
    order = await _order(st, rows, _QUERY, plain=case != "delivered")
    assert order[:5] == rows[:5]
    assert not st.body_group


async def test_a_refill_keeps_the_same_prefix_and_retains_the_repeated_tail() -> None:
    rows = _rows()
    repeat = rows[1].model_copy(update={"unit_id": "repeat"})
    rows.append(repeat)
    first, retry = _state(), _state()
    narrow = await _order(first, rows, _QUERY, k=2)
    wide = await _order(retry, rows, _QUERY, k=len(rows))
    assert first.body_group == retry.body_group == (wide[1].unit_id, rows[3].unit_id)
    assert wide[1].symbol.endswith("::(A, B)::extend")
    assert wide == [*narrow, repeat]
    assert retry.result.pool == wide


async def test_a_mapper_already_at_the_front_keeps_its_place() -> None:
    rows, st = _rows(), _state()
    rows[1], rows[3] = rows[3], rows[1]
    order = await _order(st, rows, _QUERY)
    assert order[1] is rows[1]
    assert order[3].symbol.endswith("::(A, B)::extend")
    assert st.body_group == (rows[1].unit_id, order[3].unit_id)


async def test_an_inherent_mapper_can_appear_only_in_an_impl_outline() -> None:
    source = """impl Item {
    fn mark<F>(self, check: F) -> Lane<Self, Self>
    where F: FnOnce(&Self) -> bool,
    {
        if check(&self) { Lane::Low(self) } else { Lane::High(self) }
    }
}
"""
    rows = [
        u for u in _rows(collections=_COLLECTIONS + source) if not u.symbol.endswith("::Item::mark")
    ]
    assert any(u.symbol.endswith("::Item::impl") and "fn mark" in u.body for u in rows)
    query = (
        _QUERY.replace("vec![2, 3]", "vec![]")
        .replace("vec![6, 0]", "vec![Item, Item]")
        .replace("|i| *i > 3", "|_| true")
    )
    st = _state()
    assert await _order(st, rows, query) == rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("module", "visibility"),
    [("collections", ""), ("collections", "pub "), ("other", "pub(crate) "), ("", "")],
)
async def test_two_visible_item_types_cannot_connect_the_methods(
    module: str, visibility: str
) -> None:
    declaration = "enum Lane<L, R> { High(L), Low(R) }"
    rows, st = _rows(), _state()
    rows.append(_unit("Lane", 40, visibility + declaration, mod="label", kind="class_skeleton"))
    rows.append(_unit("Lane", 50, visibility + declaration, mod=module, kind="class_skeleton"))
    assert await _order(st, rows, _QUERY) == rows
    assert not st.body_group


async def test_a_private_item_in_an_unrelated_module_cannot_reach_either_method() -> None:
    declaration = "enum Lane<L, R> { High(L), Low(R) }"
    rows, st = _rows(), _state()
    rows.append(_unit("Lane", 40, "pub " + declaration, kind="class_skeleton"))
    rows.append(_unit("Lane", 50, declaration, mod="other", kind="class_skeleton"))
    order = await _order(st, rows, _QUERY)
    assert order[1].symbol.endswith("::(A, B)::extend")
    assert st.body_group == (order[1].unit_id, rows[3].unit_id)
