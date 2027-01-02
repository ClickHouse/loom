"""A resolved method can use its own type's space on a short source page."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app.search.definitions import _definition_leg
from server.code.app.search.resolved_method import fit_resolved_method
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_rust import parse_rust
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from tests.unit.test_code_related_methods import _state

_ASK = "I use crate::Queue::take_one to inspect a buffer. What value do I get if it is empty?"


def _example(
    python: bool = False,
) -> tuple[_SearchState, list[CodeUnit], int]:
    st = _state()
    owner, path = ("stream::Queue", "stream.py") if python else ("crate::Queue", "src/lib.rs")
    header = "class Queue:\n" if python else "pub trait Queue {\n"
    method = (
        "    def take_one(self):\n        return self.items.pop() if self.items else None\n"
        if python
        else "    fn take_one(&mut self) -> Option<u8> {\n        self.items.pop()\n    }\n"
    )
    marker = "#" if python else "//"
    source = [
        header + f"    {marker} An unrelated entry in the outline.\n" * 32,
        f"    {marker} Remove the next item from the queue.\n" * 4 + method,
        method.replace("take_one", "get"),
        header + f"    {marker} Extra.\n" * 82,
    ]
    page = [
        CodeUnit(
            unit_id=name,
            symbol=owner if not i else f"{owner}::{name}",
            kind="class_skeleton" if i in (0, 3) else "function",
            path=path,
            via="both",
            score=1 / (i + 1),
            start_line=100 * i + 1,
            end_line=100 * i + body.count("\n"),
            body=body,
        )
        for i, (name, body) in enumerate(
            zip(["type", "take_one", "get", "other"], source, strict=True)
        )
    ]
    st.definition_rows = [dict(chunk_id=page[1].unit_id, symbol_ids=["method"], kind="function")]
    st.work["named_definitions"] = 1
    st.result.pool = page
    cards, _ = budget_units(page, 0, bodies="none")
    budget = sum(map(estimate_unit_tokens, [page[0], cards[1], page[2], cards[3]]))
    return st, page, budget


async def _reply(
    st: _SearchState, page: list[CodeUnit], budget: int, query: str, *, top_k: int = 4
) -> list[CodeUnit]:
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        page,
        top_k=top_k,
        bodies="auto",
        token_budget=budget,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.tokens_returned == sum(map(estimate_unit_tokens, st.result.units)) <= budget
    return st.result.units


@pytest.mark.parametrize(
    ("python", "query"),
    [(False, _ASK), (True, "I call Queue.take_one after an export. What does it return?")],
)
async def test_method_can_replace_its_outline_but_no_other_body(python: bool, query: str) -> None:
    st, page, cap = _example(python)
    previous, _ = budget_units(page, cap)
    assert [bool(u.body) for u in previous] == [True, False, True, False]
    original = [u.model_copy() for u in page]
    after = await _reply(st, page, cap, query)
    assert after[0].elided and after[1] == page[1]
    assert after[2:] == previous[2:]
    assert [u.unit_id for u in after] == [u.unit_id for u in previous]
    assert st.result.pool == page == original
    assert await _reply(st, page, cap, query.replace(" ", "\n")) == after


@pytest.mark.parametrize(
    "query",
    [
        "I use other::Stack::take_one. What will it return?",
        "I use garden::extra::Queue::take_one. What will it return?",
        "Who calls Queue::take_one, and what does it return?",
        "Show the tests for Queue::take_one. What does it return?",
        "I use Queue::take_one. What does Queue::get() return?",
        "I use Queue::take_one. What does Queue::len() return?",
        "I use Queue::take_one. What does Queue::len return?",
        "I use Queue::take_one. What does count() return?",
        "Which file defines Queue::take_one?",
        "I use Queue::take_one. Where does the result appear?",
        "How does take_one handle an empty buffer?",
    ],
)
async def test_another_request_keeps_the_existing_budget(query: str) -> None:
    st, page, cap = _example()
    assert await _reply(st, page, cap, query) == budget_units(page, cap)[0]


@pytest.mark.parametrize(
    "reason", ["ambiguous", "unresolved", "group", "partial", "other", "scope"]
)
async def test_uncertain_definitions_keep_the_existing_budget(reason: str) -> None:
    st, page, cap = _example()
    if reason == "ambiguous":
        st.definition_rows[0]["symbol_ids"].append("second")
    elif reason == "unresolved":
        st.definition_rows = []
    elif reason == "group":
        st.body_group = ("type", "get")
    elif reason == "partial":
        st.result.legs_timed_out = ["vector"]
    elif reason == "other":
        page[1].path = "another/src/lib.rs"
    else:
        st.constrained = True
    st.result.units, _ = budget_units(page, cap)
    assert fit_resolved_method(st, page, _ASK, cap) is None


@pytest.mark.parametrize(
    "request_text",
    [
        "What fields does the Queue class contain?",
        "What attributes does Queue have?",
        "What are the other methods?",
        "What does the get method return?",
        "What does get return?",
    ],
)
async def test_setup_method_keeps_the_outline_for_questions_about_the_type(
    request_text: str,
) -> None:
    st, page, cap = _example(True)
    query = "I use Queue.take_one. " + request_text
    assert await _reply(st, page, cap, query) == budget_units(page, cap)[0]


@pytest.mark.parametrize(
    "second",
    [
        "Now I call q.peek(). What does it return?",
        "Now I call q.peek. What does it return?",
        "Now I call peek(). What does it return?",
        "Now I call self.peek(). What does it return?",
        "Now I call peek. What does it return?",
        "What does peek return?",
        "What if I call peek?",
    ],
)
async def test_a_second_operation_keeps_the_outline(second: str) -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace(
        "# An unrelated entry in the outline.", "def peek(self) -> int | None: ...", 1
    )
    query = f"I used Queue.take_one previously. {second}"
    previous, _ = budget_units(page, cap)
    assert "def peek" in previous[0].body and previous[1].elided
    assert await _reply(st, page, cap, query) == previous


@pytest.mark.parametrize(
    "request_text",
    [
        "What is the default value of capacity?",
        "What capacity does it use by default?",
        "What does Queue.take_one do when capacity is reached?",
        "What is the default limit?",
    ],
)
async def test_a_question_about_a_class_default_preserves_it(request_text: str) -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace(
        "# An unrelated entry in the outline.", "capacity: int = 25", 1
    )
    query = "I use Queue.take_one. " + request_text
    previous, _ = budget_units(page, cap)
    assert "capacity" in previous[0].body and previous[1].elided
    assert await _reply(st, page, cap, query) == previous


async def test_a_method_that_cannot_fit_does_not_trade_away_other_bodies() -> None:
    st, page, cap = _example()
    page[1].body = "    // source\n" * 200 + page[1].body
    assert await _reply(st, page, cap, _ASK) == budget_units(page, cap)[0]


@pytest.mark.parametrize(
    ("prefix", "question"),
    [
        ("crate", "I use crate::Queue::take_one. What does other::Queue::take_one return?"),
        ("crate::old", "I used old::Queue::take_one. What does new::Queue::take_one return?"),
        ("crate::old", "I use new::Queue::take_one. What does take_one return?"),
    ],
)
async def test_competing_rust_paths_preserve_the_outline(prefix: str, question: str) -> None:
    st, page, cap = _example()
    for unit in page:
        unit.symbol = unit.symbol.replace("crate", prefix)
    assert await _reply(st, page, cap + 12, question) == budget_units(page, cap + 12)[0]


@pytest.mark.parametrize("receiver", ["Queue", "Other"])
async def test_a_trait_method_can_share_the_inherent_method_scope(receiver: str) -> None:
    source = b"""pub struct Queue {
    items: Vec<u8>,
    capacity: usize,
    overflow: Option<u8>,
    dropped: usize,
    last_read: Option<u8>,
}
struct Other { items: Vec<u8> }
trait Legacy {
    fn take_one(&mut self) -> Option<u8>;
}
impl Legacy for RECEIVER {
    fn take_one(&mut self) -> Option<u8> {
        self.items.first().copied()
    }
}
impl Queue {
    pub fn take_one(&mut self) -> Option<u8> {
        self.items.pop()
    }
}
"""
    parsed = parse_rust("src/lib.rs", source.replace(b"RECEIVER", receiver.encode()))
    rows = [asdict(c) | {"chunk_id": c.chunk_id("ns")} for c in chunk_file(parsed)]
    repo = AsyncMock()
    repo.symbols_named.return_value = [asdict(s) for s in parsed.symbols if s.name == "take_one"]
    # The chunk lookup returns the first declaration in each file and scope.
    repo.definition_chunks.return_value = [
        next(r for r in rows if r["scope"] == "crate::Queue::take_one")
    ]
    st = _state()
    query = "What does Queue::take_one return?"
    st.definition_rows = await _definition_leg(
        repo,
        "o",
        "ns",
        "m",
        query=query,
        long_report=False,
        run=True,
        work=st.work,
        path_prefix="",
        scope=None,
    )
    outline = unit_from_chunk(next(r for r in rows if r["scope"] == "crate::Queue"))
    outline.via = "both"
    page = [outline, unit_from_chunk(st.definition_rows[0])]
    cards, _ = budget_units(page, 0, bodies="none")
    cap = estimate_unit_tokens(outline) + estimate_unit_tokens(cards[1])
    assert budget_units(page, cap)[0] == [outline, cards[1]]
    after = await _reply(st, page, cap, query)
    if receiver == "Queue":
        assert after == [outline, cards[1]]
    else:
        assert after[0].elided and "self.items.pop()" in after[1].body


_PAIR = "I use q = Queue(). What does q.get() return compared with q.take_one()?"


def _siblings(python: bool = True) -> tuple[_SearchState, list[CodeUnit], int]:
    st, (outline, method, first, _), _ = _example(python)
    setup = first.model_copy(
        update={
            "unit_id": "new",
            "symbol": first.symbol.removesuffix("get") + "new",
            "body": first.body.replace("get", "new"),
            "start_line": first.start_line + 100,
            "end_line": first.end_line + 100,
        }
    )
    page = [first, outline, setup, method]
    st.result.pool = page
    st.definition_rows = [dict(chunk_id="type", symbol_ids=["owner"])]
    if not python:
        st.definition_rows.append(dict(chunk_id="new", symbol_ids=["setup"]))
    st.work["named_definitions"] = len(st.definition_rows)
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [first, outline, setup, cards[3]]))
    return st, page, cap


@pytest.mark.parametrize(
    ("python", "query"),
    [
        (True, _PAIR),
        (
            False,
            "I start each test with `let mut q = Queue::new();`. "
            "What does q.get(q.size()) return? What happens if I use q.take_one(q.size())?",
        ),
    ],
)
async def test_two_calls_share_their_owners_space(python: bool, query: str) -> None:
    st, page, cap = _siblings(python)
    original = [u.model_copy() for u in page]
    before, _ = budget_units(page, cap)
    assert before[:3] == page[:3] and before[3].elided
    after = await _reply(st, page, cap, query)
    assert after[0] == page[0] and after[1].elided and after[2:] == page[2:]
    assert [u.unit_id for u in after] == [u.unit_id for u in before]
    assert st.result.pool == page == original
    assert await _reply(st, page, cap, query.replace(" ", "\n")) == after


@pytest.mark.parametrize(
    "query",
    [
        "I use q = Queue(). What does q.get() return compared with x.take_one()?",
        "I use q = Stack(). What does q.get() return compared with q.take_one()?",
        "I use q = Queue(). q = Stack(). What does q.get() return compared with q.take_one()?",
        "I use q = Queue(). What does q.get(q.take_one()) return?",
        "I use q = Queue(). q.get = stub. What do q.get() and q.take_one() return?",
        "I use q = Queue().items(). What do q.get() and q.take_one() return?",
        "I use q = Queue.make(). What do q.get() and q.take_one() return?",
        "I use q = Queue(). What do q.get() and q.take_one return?",
        "I use q = Queue(). Where are q.get() and q.take_one() defined?",
        "I use q = Queue(). Which tests cover q.get() and q.take_one()?",
        "I use q = Queue(). What do q.get() and q.take_one() return? What fields does Queue have?",
        "I use q = Queue(). What do q.get() and q.take_one() return compared with q.peek()?",
    ],
)
async def test_other_subjects_keep_the_outline(query: str) -> None:
    st, page, cap = _siblings()
    assert await _reply(st, page, cap, query) == budget_units(page, cap)[0]


@pytest.mark.parametrize(
    "reason", ["size", "duplicate", "split", "ambiguous", "group", "path", "overload"]
)
async def test_a_pair_requires_whole_unambiguous_methods(reason: str) -> None:
    st, page, cap = _siblings()
    if reason == "size":
        page[-1].body += "        # More processing.\n" * 100
        page[-1].end_line += 100
    elif reason == "duplicate":
        st.repeated_units = [page[-1].model_copy(update={"unit_id": "second"})]
    elif reason == "split":
        page[-1].granularity = "span"
    elif reason == "ambiguous":
        st.definition_rows[0]["ambiguous_scope"] = True
    elif reason == "group":
        st.body_group = ("get", "new")
    elif reason == "overload":
        st.ranked_symbols[page[-1].unit_id] = ["one", "two"]
    else:
        page[-1].path = "another/stream.py"
    assert await _reply(st, page, cap, _PAIR) == budget_units(page, cap)[0]


async def test_a_cursor_retry_does_not_change_body_order() -> None:
    st, page, cap = _siblings()
    assert await _reply(st, page, cap, _PAIR, top_k=3) == page[:3]
    st.result.page_offset = 1
    prefix = page[0].model_copy(update={"unit_id": "earlier", "symbol": "stream::earlier"})
    st.result.pool = [prefix, *page]
    assert await _reply(st, st.result.pool, cap, _PAIR, top_k=5) == budget_units(page, cap)[0]


async def test_a_pair_only_uses_the_outline_when_the_whole_method_fits() -> None:
    st, page, _ = _siblings()
    page[-1].body += "        # Remaining steps.\n" * 90
    page[-1].end_line += 90
    cards, _ = budget_units(page, 0, bodies="none")
    expected = [page[0], cards[1], *page[2:]]
    cap = sum(map(estimate_unit_tokens, expected))
    assert await _reply(st, page, cap, _PAIR) == expected
    assert await _reply(st, page, cap - 1, _PAIR) == [*page[:3], cards[-1]]


async def test_a_pair_does_not_hide_a_requested_default() -> None:
    st, page, cap = _siblings()
    page[1].body = page[1].body.replace("# An unrelated entry in the outline.", "capacity = 7", 1)
    query = _PAIR + " What is the default capacity?"
    before, _ = budget_units(page, cap)
    assert "capacity = 7" in before[1].body and before[-1].elided
    assert await _reply(st, page, cap, query) == before


async def test_another_owners_namesake_does_not_supply_the_second_method() -> None:
    st, page, cap = _siblings()
    page[-1].symbol = "stream::Other::take_one"
    assert await _reply(st, page, cap, _PAIR) == budget_units(page, cap)[0]


async def test_a_direct_pair_keeps_a_namesake_on_the_page() -> None:
    st, page, cap = _siblings()
    page[2].symbol = "stream::Other::get"
    page[2].body = page[0].body
    query = "I use Queue. What do Queue.get() and Queue.take_one() return?"
    before, _ = budget_units(page, cap)
    assert before[1].body and before[-1].elided
    after = await _reply(st, page, cap, query)
    assert after[1].elided and after[2] == before[2] and after[-1] == page[-1]
