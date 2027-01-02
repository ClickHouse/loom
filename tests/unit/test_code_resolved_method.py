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
from server.code.app.search.window import _order_window
from server.code.domain.deadline import Budget
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.extract.lang_rust import parse_rust
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from server.code.store.index import CodeRepo
from server.observability import degradations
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


def _repo(page: list[CodeUnit]) -> Mock:
    repo = Mock(spec_set=CodeRepo)
    head = "c" * 40
    repo.state_with_clock.return_value = ({"ns": {"git_head": {"value": head, "version": 1}}}, 1)
    repo.file_rows_for_paths.return_value = {
        u.path: dict(indexed_commit=head, index_error="", loc=1000) for u in page
    }
    repo.symbol_spans_by_ids.return_value = [
        dict(
            symbol_id=u.unit_id,
            qualified_name=u.symbol,
            path=u.path,
            start_line=u.start_line,
            end_line=u.end_line,
            extent_commit=head,
        )
        for u in (page[0], page[-1])
    ]
    repo.file_parser_definitions.return_value = list(repo.symbol_spans_by_ids.return_value)
    return repo


async def _reply(
    st: _SearchState,
    page: list[CodeUnit],
    budget: int,
    query: str,
    *,
    top_k: int = 4,
    repo: Mock | None = None,
) -> list[CodeUnit]:
    await _serve_page(
        cast(Any, repo or (_repo(page) if st.ranked_symbols else Mock(spec_set=[]))),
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


@pytest.mark.parametrize(
    ("python", "declaration", "question"),
    [
        (True, "def __init__(self, capacity=7):", "What is the default capacity?"),
        (True, "max_size: int = 7", "What is the max size?"),
        (False, "pub(crate) capacity: usize,", "Is capacity a usize?"),
    ],
)
async def test_one_call_keeps_a_requested_member(
    python: bool, declaration: str, question: str
) -> None:
    st, page, _ = _example(python)
    page[0].body = page[0].body.replace(page[0].body.splitlines()[1], "    " + declaration, 1)
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [page[0], cards[1], page[2], cards[3]]))
    before, _ = budget_units(page, cap)
    assert declaration in before[0].body and before[1].elided
    method = "Queue.take_one" if python else "Queue::take_one"
    query = f"I use {method}. What does it return?"
    assert (await _reply(st, page, cap, query))[0].elided
    assert await _reply(st, page, cap, f"{query} {question}") == before


@pytest.mark.parametrize(
    "declaration",
    [
        "def put(self, value: int):",
        "def __init__(self, value: int):",
        "def __init__(self, value=0):",
        "DEFAULT_VALUE = 7",
    ],
)
@pytest.mark.parametrize(
    "query",
    ["I call Queue.take_one. What value does it return?", "What value does Queue.take_one return?"],
)
async def test_an_unrelated_parameter_can_be_a_word_in_the_question(
    declaration: str, query: str
) -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace("# An unrelated entry in the outline.", declaration, 1)
    before, _ = budget_units(page, cap)
    assert declaration in before[0].body and before[1].elided
    after = await _reply(st, page, cap, query)
    assert after[0].elided and after[1] == page[1]


@pytest.mark.parametrize(
    ("parameter", "query"),
    [
        ("items=()", "What does Queue.take_one return when there are no items?"),
        ("items=()", "What does Queue.take_one return with the default parameters?"),
        ("items=()", "What is the return value of Queue.take_one if there are no items?"),
        ("items=()", "What does Queue.take_one return? What about when there are no items?"),
        ("items=()", "What does Queue.take_one return? What is its value when there are no items?"),
        (
            "items=()",
            "What does Queue.take_one return when there are no items? Does it raise an error?",
        ),
        ("value=None", "I use Queue.take_one. What value do I get if it is empty?"),
    ],
)
async def test_a_constructor_parameter_need_not_be_a_field(parameter: str, query: str) -> None:
    st, page, cap = _example(True)
    declaration = f"def __init__(self, {parameter}):"
    page[0].body = page[0].body.replace("# An unrelated entry in the outline.", declaration, 1)
    before, _ = budget_units(page, cap)
    assert declaration in before[0].body and before[1].elided
    after = await _reply(st, page, cap, query)
    assert after[0].elided and after[1] == page[1]


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("TIMEOUT", "What does Queue.take_one return when timeout is 3?"),
        ("VALUE", "I use Queue.take_one. What value do I get if it is empty?"),
    ],
)
async def test_the_result_or_an_explicit_argument_need_not_request_a_default(
    name: str, query: str
) -> None:
    st, page, cap = _example(True)
    declaration = f"DEFAULT_{name} = 30"
    page[0].body = page[0].body.replace("# An unrelated entry in the outline.", declaration, 1)
    after = await _reply(st, page, cap, query)
    assert after[0].elided and after[1] == page[1]


async def test_an_ordinary_verb_does_not_request_a_special_method() -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace(
        "# An unrelated entry in the outline.", "def __call__(self): ...", 1
    )
    before, _ = budget_units(page, cap)
    assert "__call__" in before[0].body and before[1].elided
    query = "I call Queue.take_one. What does it return?"
    assert (await _reply(st, page, cap, query))[1] == page[1]
    assert await _reply(st, page, cap, query + " What about __call__?") == before


@pytest.mark.parametrize("verb", ["yield", "produce"])
async def test_a_value_question_does_not_ask_for_a_private_field(verb: str) -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace("# An unrelated entry in the outline.", "_value = 7", 1)
    query = f"What value does Queue.take_one {verb}?"
    assert (await _reply(st, page, cap, query))[1] == page[1]


@pytest.mark.parametrize("field", ["_items", "ITEMS", "DEFAULT_ITEMS"])
async def test_a_private_collection_can_share_a_word_with_the_input(field: str) -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace(
        "# An unrelated entry in the outline.", f"{field}: list[int]", 1
    )
    before, _ = budget_units(page, cap)
    assert field in before[0].body and before[1].elided
    query = "What does Queue.take_one return when there are no items?"
    assert (await _reply(st, page, cap, query))[1] == page[1]
    assert await _reply(st, page, cap, query + f" What about {field}?") == before


async def test_a_split_method_name_can_describe_the_input() -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace(
        "# An unrelated entry in the outline.", "def is_empty(self): ...", 1
    )
    before, _ = budget_units(page, cap)
    assert "is_empty" in before[0].body and before[1].elided
    query = "What does Queue.take_one return when the queue is empty?"
    assert (await _reply(st, page, cap, query))[1] == page[1]
    assert await _reply(st, page, cap, query + " What about is_empty?") == before


async def test_a_multiline_signature_keeps_the_field_after_it() -> None:
    parsed = parse_python(
        "stream.py",
        b"""class Queue:
    def __init__(
        self, items: list[int]
    ) -> None:
        self.items = items

    capacity = 7

    def take_one(self):
        if self.items:
            return self.items.pop()
        return None
""",
    )
    rows = [asdict(c) | {"chunk_id": c.chunk_id("ns")} for c in chunk_file(parsed)]
    outline = next(row for row in rows if row["kind"] == "class_skeleton")
    method = next(row for row in rows if row["scope"].endswith("::take_one"))
    page = [unit_from_chunk(outline), unit_from_chunk(method)]
    page[0].via = "both"
    st = _state()
    st.definition_rows = [method]
    st.work["named_definitions"] = 1
    cards, _ = budget_units(page, 0, bodies="none")
    cap = estimate_unit_tokens(page[0]) + estimate_unit_tokens(cards[1])
    query = "I use Queue.take_one. What does it return?"
    assert (await _reply(st, page, cap, query))[0].elided
    after = await _reply(st, page, cap, query + " What is the default capacity?")
    assert "capacity = 7" in after[0].body and after[1].elided


@pytest.mark.parametrize("pair", [False, True])
async def test_an_open_interval_in_documentation_cannot_hide_a_field(pair: bool) -> None:
    source = (
        'class Queue:\n    """Holds values in (0, 10]."""\n    capacity = 7\n'
        "    def get(self):\n        return self.items[0]\n"
        "    def take_one(self):\n"
        "        if not self.items:\n            raise IndexError('empty queue')\n"
        "        return self.items.pop()\n"
    )
    parsed = parse_python("stream.py", source.encode())
    chunks = chunk_file(parsed)
    outline = next(c for c in chunks if c.kind == "class_skeleton")
    called = next(c for c in chunks if c.scope.endswith("::take_one"))
    st, page, _ = _siblings() if pair else _example(True)
    index = 1 if pair else 0
    page[index].body = outline.content
    if not pair:
        page = page[:2]
        st.result.pool = page
    method = 3 if pair else 1
    page[method].body = called.content
    page[method].end_line = page[method].start_line + len(called.content.splitlines()) - 1
    cap = budget_units(page, 0)[1] - 1
    query = _PAIR if pair else "I use Queue.take_one. What does it return?"
    before, _ = budget_units(page, cap)
    assert "capacity = 7" in before[index].body and before[method].elided
    assert (await _reply(st, page, cap, query))[method].body == page[method].body
    after = await _reply(st, page, cap, query + " What is the default capacity?")
    assert after == before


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


def _queue_with_trait(receiver: str) -> ParsedFile:
    source = b"""#[derive(Default)]
pub struct Queue {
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
    pub fn new() -> Self { Self::default() }
    pub fn get(&self) -> Option<u8> { self.items.first().copied() }
    pub fn take_one(&mut self) -> Option<u8> {
        self.items.pop()
    }
}
"""
    return parse_rust("src/lib.rs", source.replace(b"RECEIVER", receiver.encode()))


@pytest.mark.parametrize("receiver", ["Queue", "Other"])
async def test_a_trait_method_can_share_the_inherent_method_scope(receiver: str) -> None:
    parsed = _queue_with_trait(receiver)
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
    if not python:
        setup.body = "    pub fn new() -> Self {\n        Self { items: Vec::new() }\n    }\n"
    page = [first, outline, setup, method]
    st.ranked_symbols = {u.unit_id: [u.unit_id] for u in page}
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
        (True, _PAIR.replace("Queue()", "Queue(items=make_values())")),
        (True, _PAIR.replace("Queue()", "Queue([1, 2]) from tools.collections")),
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
        "I use Queue. Queue = Stack. What do Queue.get() and Queue.take_one() return?",
        "I use Queue. Queue.get = stub. What do Queue.get() and Queue.take_one() return?",
        "I use q = Queue().items(). What do q.get() and q.take_one() return?",
        "I use q = Queue()[0]. What do q.get() and q.take_one() return?",
        "I use q = Queue() if active else Stack(). What do q.get() and q.take_one() return?",
        "I use q = Queue() or Stack(). What do q.get() and q.take_one() return?",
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
    repo = _repo(page)
    assert await _reply(st, page, cap - 1, _PAIR, repo=repo) == [*page[:3], cards[-1]]
    repo.state_with_clock.assert_not_awaited()


@pytest.mark.parametrize(
    "query",
    [
        _PAIR + " What is the default capacity?",
        _PAIR + " What arguments does Queue accept?",
        _PAIR + " What are the default arguments to the initializer?",
        _PAIR + " What are the defaults at construction?",
        _PAIR[:-1] + " and which arguments does its initializer accept?",
        _PAIR[:-1] + " and what are the default arguments when instantiating it?",
        _PAIR[:-1] + ", and what defaults does it use?",
        _PAIR + " What capacity does it start with?",
        _PAIR + " What is its capacity?",
        _PAIR + " What are the defaults for Queue()?",
        _PAIR + " What is the default value of capacity?",
        _PAIR + " What capacity does it use by default?",
        _PAIR.replace("What does", "Tell me the default capacity. What does"),
        _PAIR[:-1] + " (and what's the default capacity)?",
    ],
)
@pytest.mark.parametrize(
    "declaration",
    [
        "capacity = 7",
        "_capacity = 7",
        "limit = capacity = 7",
        "(capacity, limit) = (2, 4)",
        "CAPACITY = 7\n    def __init__(self, limit=CAPACITY):",
        "DEFAULT_CAPACITY = 7\n    def __init__(self, limit=DEFAULT_CAPACITY):",
        "def __init__(self, capacity: int = 7):",
        "def __init__(self, items=(), capacity=7):",
        "def __init__(self, items=make(items=()), capacity=7):",
    ],
)
async def test_a_pair_does_not_hide_a_requested_default(query: str, declaration: str) -> None:
    st, page, _ = _siblings()
    page[1].body = page[1].body.replace("# An unrelated entry in the outline.", declaration, 1)
    cap = sum(map(estimate_unit_tokens, page[:3])) + estimate_unit_tokens(
        budget_units(page, 0, bodies="none")[0][-1]
    )
    before, _ = budget_units(page, cap)
    assert declaration in before[1].body and before[-1].elided
    assert await _reply(st, page, cap, query) == before


@pytest.mark.parametrize(
    "declaration",
    ["def __init__(self, limits: tuple[int, int] = (1, 20)):", "left, limits = 1, 20"],
)
async def test_a_comparison_keeps_a_default_inside_a_compound_declaration(declaration: str) -> None:
    st, page, _ = _siblings()
    page[1].body = page[1].body.replace("# An unrelated entry in the outline.", declaration, 1)
    cap = budget_units(page, 0)[1] - 1
    before, _ = budget_units(page, cap)
    assert declaration in before[1].body and before[-1].elided
    assert await _reply(st, page, cap, _PAIR + " What are the default limits?") == before


async def test_another_owners_namesake_does_not_supply_the_second_method() -> None:
    st, page, cap = _siblings()
    page[-1].symbol = "stream::Other::take_one"
    assert await _reply(st, page, cap, _PAIR) == budget_units(page, cap)[0]


@pytest.mark.parametrize("receiver", ["Queue", "Other"])
async def test_a_pair_keeps_the_outline_for_an_unranked_overload(receiver: str) -> None:
    parsed = _queue_with_trait(receiver)
    rows = [asdict(c) | {"chunk_id": c.chunk_id("ns")} for c in chunk_file(parsed)]
    # Only the first declaration in each scope reached the ranking.
    scopes = ["crate::Queue" + suffix for suffix in ("::get", "::new", "", "::take_one")]
    hits = [next(r for r in rows if r["scope"] == scope) for scope in scopes]
    page = [unit_from_chunk(r) for r in hits]
    for u in page:
        u.via = "both"
    st = _state()
    st.ranked_symbols = {str(r["chunk_id"]): r["symbol_ids"] for r in hits}
    st.definition_rows = hits[1:3]
    st.work["named_definitions"] = 2
    repo = _repo(page)
    for row in repo.symbol_spans_by_ids.return_value:
        row["symbol_id"] = st.ranked_symbols[row["symbol_id"]][0]
    repo.file_parser_definitions.return_value = [
        dict(symbol_id=s.id, qualified_name=s.qualified_name)
        for s in parsed.symbols
        if s.qualified_name in (page[0].symbol, page[-1].symbol)
    ]
    query = "I use `Queue` with let mut q = Queue::new(). What do q.get() and q.take_one() return?"
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*page[:3], cards[-1]]))
    before, _ = budget_units(page, cap)
    assert before[2].body and before[-1].elided
    after = await _reply(st, page, cap, query, repo=repo)
    if receiver == "Queue":
        assert "self.items.first()" in page[-1].body
        assert after == before
    else:
        assert after[2].elided and "self.items.pop()" in after[-1].body


@pytest.mark.parametrize("result", ["Self", "Queue", "Snapshot", "Option<Self>"])
async def test_a_factory_can_return_a_different_owner(result: str) -> None:
    st, page, _ = _siblings(False)
    page[2].symbol = "crate::Queue::open"
    page[2].body = f"    pub fn open() -> {result} {{\n        Default::default()\n    }}\n"
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*page[:3], cards[-1]]))
    before, _ = budget_units(page, cap)
    assert before[1].body and before[3].elided
    query = "I use let mut q = Queue::open(). What do q.get() and q.take_one() return?"
    after = await _reply(st, page, cap, query)
    if result in {"Self", "Queue"}:
        assert after[1].elided and after[3] == page[3]
    else:
        assert after == before


async def test_a_direct_pair_keeps_a_namesake_on_the_page() -> None:
    st, page, cap = _siblings()
    page[2].symbol = "stream::Other::get"
    page[2].body = page[0].body
    query = "I use Queue. What do Queue.get() and Queue.take_one() return?"
    before, _ = budget_units(page, cap)
    assert before[1].body and before[-1].elided
    after = await _reply(st, page, cap, query)
    assert after[1].elided and after[2] == before[2] and after[-1] == page[-1]


@pytest.mark.parametrize("visibility", ["pub", "pub(crate)"])
async def test_a_pair_preserves_the_public_field_type(visibility: str) -> None:
    st, page, cap = _siblings(False)
    page[1].body = page[1].body.replace(
        "// An unrelated entry in the outline.", f"{visibility} capacity: usize,", 1
    )
    query = "I use q = Queue::new(). What do q.get() and q.take_one() return? Is capacity a usize?"
    before, _ = budget_units(page, cap)
    assert "capacity: usize" in before[1].body and before[-1].elided
    assert await _reply(st, page, cap, query) == before


@pytest.mark.parametrize("helper", ["_get", "__get__", "get_"])
async def test_a_private_helper_can_share_the_called_methods_spelling(helper: str) -> None:
    st, page, _ = _siblings()
    page[1].body += f"\n    def {helper}(self): ...\n"
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*page[:3], cards[3]]))
    after = await _reply(st, page, cap, _PAIR)
    assert after[1].elided and after[3].body == page[3].body
    query = _PAIR + f" What about {helper}?"
    assert await _reply(st, page, cap, query) == budget_units(page, cap)[0]


async def test_a_method_parameter_is_not_a_python_class_field() -> None:
    st, page, cap = _example(True)
    page[0].body = page[0].body.replace(
        "# An unrelated entry in the outline.", "def take_one(self, limit: int = 5):", 1
    )
    page[1].body = page[1].body.replace("take_one(self)", "take_one(self, limit: int = 5)")
    query = "I use Queue.take_one. What does it return when limit is 3?"
    before, _ = budget_units(page, cap)
    assert before[0].body and before[1].elided
    after = await _reply(st, page, cap, query)
    assert after[0].elided and after[1] == page[1]


@pytest.mark.parametrize("python", [True, False])
async def test_a_pair_can_name_a_parameter_in_the_method_bodies(python: bool) -> None:
    st, page, _ = _siblings(python)
    if python:
        signature = "def take_one(self,\n                 limit: int = 5):"
        original = "def take_one(self):"
        query = "I use q = Queue(). What do q.get() and q.take_one(3) return when limit is 3?"
    else:
        signature = "fn take_one(&mut self, limit: usize)"
        original = "fn take_one(&mut self)"
        query = "I use q = Queue::new(). What do q.get() and q.take_one(3) return when limit is 3?"
    page[1].body = page[1].body.replace(page[1].body.splitlines()[1], "    " + signature, 1)
    page[-1].body = page[-1].body.replace(original, signature)
    page[-1].end_line += signature.count("\n")
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*page[:3], cards[-1]]))
    before, _ = budget_units(page, cap)
    assert signature in before[1].body and before[-1].elided
    after = await _reply(st, page, cap, query)
    assert after[1].elided and signature in after[-1].body


@pytest.mark.parametrize(
    ("path", "field"),
    [("Queue.java", "public int capacity = 7;"), ("queue.ts", "public capacity = 7;")],
)
async def test_a_pair_keeps_other_languages_field_declarations(path: str, field: str) -> None:
    st, page, cap = _siblings()
    for u in page:
        u.path = path
    page[1].body = page[1].body.replace("# An unrelated entry in the outline.", field, 1)
    query = "I use q = new Queue(). What do q.get() and q.take_one() return? What is the default capacity?"
    before, _ = budget_units(page, cap)
    assert field in before[1].body and before[-1].elided
    assert await _reply(st, page, cap, query) == before


async def test_a_pair_keeps_both_named_owners() -> None:
    st, (first, outline, _, second), _ = _siblings()
    other = outline.model_copy(
        update={"path": "other.py", "symbol": "other::Queue", "unit_id": "other"}
    )
    page = [first, other, outline, second]
    st.definition_rows.append(dict(chunk_id="other", symbol_ids=["other"]))
    st.work["named_definitions"] = 2
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*page[:3], cards[-1]]))
    before, _ = budget_units(page, cap)
    assert before[:3] == page[:3] and before[-1].elided
    assert await _reply(st, page, cap, _PAIR) == before


@pytest.mark.parametrize("split", [False, True])
async def test_method_extents_include_unranked_continuations(split: bool) -> None:
    text = (
        "class Queue:\n"
        "    capacity = 7\n"
        "    def get(self):\n        return self.items[0]\n"
        "    def take_one(self):\n        total = 0\n"
        + "        total += self.items[0]  # Accumulate the next item.\n" * (120 if split else 60)
        + "        return total\n"
    )
    parsed = parse_python("stream.py", text.encode())
    rows = [asdict(c) | {"chunk_id": c.chunk_id("ns")} for c in chunk_file(parsed)]
    methods = [r for r in rows if r["scope"].endswith("::take_one")]
    assert len(methods) == (2 if split else 1) and "return total" in methods[-1]["content"]
    first = next(r for r in rows if r["scope"].endswith("::get"))
    outline = next(r for r in rows if r["kind"] == "class_skeleton")
    hits = [first, outline, methods[0]]
    page = [unit_from_chunk(r) for r in hits]
    for unit in page:
        unit.via = "both"
    repo = _repo(page)
    repo.symbols_named.return_value = [asdict(s) for s in parsed.symbols]
    repo.definition_chunks.return_value = [outline]
    spans = {s.qualified_name: s for s in parsed.symbols}
    for row in repo.symbol_spans_by_ids.return_value:
        sym = spans[row["qualified_name"]]
        row.update(symbol_id=sym.id, start_line=sym.start_line, end_line=sym.end_line)
    st = _state()
    st.ranked_symbols = {str(r["chunk_id"]): r["symbol_ids"] for r in hits}
    st.definition_rows = await _definition_leg(
        cast(Any, repo),
        "o",
        "ns",
        "m",
        query=_PAIR,
        long_report=False,
        run=True,
        work=st.work,
        path_prefix="",
        scope=None,
    )
    ordered = await _order_window(
        cast(Any, repo),
        "o",
        "ns",
        st,
        page,
        query=_PAIR,
        top_k=3,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
    )
    assert ordered == page and not st.repeated_units
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [page[0], cards[1], page[2]]))
    before, _ = budget_units(page, cap)
    assert before[1].body and before[2].elided
    assert ("return total" not in page[2].body) is split
    after = await _reply(st, page, cap, _PAIR, repo=repo)
    repo.symbol_spans_by_ids.assert_awaited_once_with(
        "o", "ns", [spans[u.symbol].id for u in (page[0], page[2])], source_only=True
    )
    assert after == (before if split else [page[0], cards[1], page[2]])


@pytest.mark.parametrize("reason", ["deadline", "timeout", "moved", "stale"])
async def test_an_unverified_swap_keeps_the_page_out_of_the_memo(reason: str) -> None:
    st, page, cap = _siblings()
    repo = _repo(page)
    if reason == "deadline":
        st.result.budget = Budget(1)
    elif reason == "timeout":
        repo.symbol_spans_by_ids.side_effect = TimeoutError
    elif reason == "moved":
        repo.state_with_clock.side_effect = [
            repo.state_with_clock.return_value,
            ({"ns": {"git_head": {"value": "d" * 40, "version": 2}}}, 2),
        ]
    else:
        repo.symbol_spans_by_ids.return_value[0]["extent_commit"] = "d" * 40
    with degradations.scoped():
        assert await _reply(st, page, cap, _PAIR, repo=repo) == budget_units(page, cap)[0]
        assert not degradations.keepable()
    assert st.result.partial is (reason == "deadline")
    if reason == "deadline":
        assert "called helpers" in st.result.partial_reason
        repo.state_with_clock.assert_not_awaited()
    if reason in ("deadline", "timeout"):
        assert st.work["called_helpers_deadline"] == 1


@pytest.mark.parametrize(
    ("declaration", "question"),
    [
        ("def copy(self): ...", "What do q.get(copy=True) and q.take_one(copy=False) return?"),
        (
            "DEFAULT_CAPACITY = 7\n    def reverse(self): ...",
            "What do q.get(reverse=True) and q.take_one(reverse=True) return by default?",
        ),
        (
            "DEFAULT_CAPACITY = 7\n    def reverse(self): ...",
            "I set the capacity. What do q.get(reverse=True) and q.take_one() return by default?",
        ),
    ],
)
async def test_argument_labels_do_not_request_a_namesake_method(
    declaration: str, question: str
) -> None:
    st, page, cap = _siblings()
    page[1].body = page[1].body.replace("# An unrelated entry in the outline.", declaration, 1)
    before, _ = budget_units(page, cap)
    assert before[1].body and before[-1].elided
    after = await _reply(st, page, cap, f"I use q = Queue(). {question}")
    assert after[1].elided and after[-1] == page[-1]
