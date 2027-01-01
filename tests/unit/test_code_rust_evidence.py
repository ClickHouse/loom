"""A Rust behavior question can need the trait method behind a public call."""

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


def _unit(name: str, line: int, text: str, *, kind: str = "function", mod: str = "") -> CodeUnit:
    return CodeUnit(
        unit_id=f"{mod or 'lib'}.{line}",
        path=f"src/{mod or 'lib'}.rs",
        symbol="::".join(filter(None, ["crate", mod, name])),
        start_line=line,
        end_line=line + text.count("\n"),
        kind=kind,
        body=text + "\n",
        via="both",
        score=1 / line,
        vector_rank=line,
        lexical_rank=line,
    )


def _other(n: int) -> CodeUnit:
    return _unit(f"other{n}", n, f"fn other{n}() {{}}", mod="other")


def _forwarded() -> list[CodeUnit]:
    return [
        _unit("Label::read", 1, "pub fn read(s: &str) -> Result<Self, Fault> { Label::decode(s) }"),
        _other(2),
        _other(3),
        _unit(
            "Label",
            4,
            "/// A two-part label.\n" * 60 + "pub struct Label { a: String, b: String }",
            kind="class_skeleton",
        ),
        _other(5),
        _unit(
            "Label::decode",
            6,
            """fn decode(s: &str) -> Result<Self, Fault> {
    let (a, rest) = prefix(s)?;
    let b = suffix(rest)?;
    Ok(Label { a, b })
}""",
            mod="reader",
        ),
        _unit("prefix", 12, "fn prefix(s: &str) -> Pieces { validate(s, true) }", mod="reader"),
        _unit("suffix", 13, "fn suffix(s: &str) -> Pieces { validate(s, false) }", mod="reader"),
        _unit(
            "validate",
            14,
            """fn validate(s: &str, first: bool) -> Pieces {
    if first && s.len() < 2 { return Err(Fault::Short); }
    Ok(s.split_at(2))
}""",
            mod="reader",
        ),
    ]


_READ = "Our CI job uses these labels. Does Label::read accept 'x'?"


async def test_an_associated_call_keeps_the_shared_validator_under_the_cap() -> None:
    rows, st = _forwarded(), _state()
    st.definition_rows = [
        {
            "chunk_id": rows[0].unit_id,
            "symbol_ids": ["r"],
            "kind": "function",
            "scope": rows[0].symbol,
            "path": rows[0].path,
            "content": rows[0].body,
            "start_line": 1,
            "end_line": 1,
        }
    ]
    st.work["named_definitions"] = 1
    order = await _order(st, rows, _READ)
    assert [u.unit_id for u in order[:5]] == [
        "lib.1",
        "reader.6",
        "reader.12",
        "lib.4",
        "reader.14",
    ]
    assert st.body_group == ("lib.1", "reader.6", "reader.12", "reader.14")
    assert st.result.pool == order
    assert [u.score for u in order] == [u.score for u in rows]
    for k in (1, 3, 8):
        assert await _order(_state(), rows, _READ, k=k) == order
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(estimate_unit_tokens(cards[i] if i == 3 else u) for i, u in enumerate(order[:5]))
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
        question=_READ,
    )
    assert [u.elided for u in st.result.units] == [False, False, False, True, False]
    assert st.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "query",
    [
        "Where is Label::read defined?",
        "What tests cover Label::read?",
        "Who calls Label::read?",
        "Does Other::read accept 'x'?",
        "Does 'Label::read' appear in the output?",
        "I start with Label::read. What does queue.send() return?",
        "I start with Label::read. Does serialize() return an empty string?",
        "I start with Label::read. What does it.matches(text) return?",
        "What does Label::read(text).unwrap().format() return?",
        "Given a Label::read(x) value, what does serialize::<Json>(it) return?",
        "Given a Label::read(x) value, what does serialize!(it) return?",
    ],
)
async def test_another_subject_keeps_the_ranking(query: str) -> None:
    rows = _forwarded()
    assert await _order(_state(), rows, query) == rows


async def test_an_ambiguous_callee_cannot_move() -> None:
    rows = _forwarded()
    rows.append(_unit("Label::decode", 16, "fn decode() {}", mod="legacy"))
    assert await _order(_state(), rows, _READ) == rows


@pytest.mark.parametrize(
    "query",
    [
        "I used current::Label::read. What does legacy::Label::read return?",
        "Does legacy::Label::read accept x?",
        "What does Label::read return?",
    ],
)
async def test_a_second_crate_can_supply_the_requested_entry(query: str) -> None:
    def in_crate(name: str) -> list[CodeUnit]:
        units = _forwarded()
        for unit in units:
            unit.path = f"{name}/{unit.path}"
            unit.symbol = unit.symbol.replace("crate::", f"{name}::")
            unit.unit_id = f"{name}.{unit.unit_id}"
        return units

    current = in_crate("current")
    legacy = in_crate("legacy")
    rows = [current[0], legacy[0], legacy[5], *current[1:]]
    assert await _order(_state(), rows, query) == rows
    if "current::" in query:
        assert await _order(_state(), current, query) == current
    if "legacy::" in query:
        missing = [current[0], legacy[5], *current[1:]]
        assert await _order(_state(), missing, query) == missing
    split = current.copy()
    split[3] = legacy[3]
    assert await _order(_state(), split, query) == split


@pytest.mark.parametrize("both", [True, False])
async def test_an_inline_module_can_declare_the_same_short_owner(both: bool) -> None:
    rows = _forwarded()
    rows[0].body = rows[0].body.replace("Label::decode", "Self::decode")
    nested = _unit("legacy::Label", 21, "pub struct Label(u32);", kind="class_skeleton")
    if both:
        rows.append(nested)
    else:
        rows[3] = nested
    state = _state()
    assert await _order(state, rows, _READ) == rows
    assert not state.body_group


@pytest.mark.parametrize("index", [0, 5])
async def test_library_and_binary_do_not_share_a_crate_root(index: int) -> None:
    rows = _forwarded()
    rows[index].path = "src/main.rs"
    rows[index].symbol = rows[index].symbol.replace("crate::reader::", "crate::")
    assert await _order(_state(), rows, _READ) == rows


@pytest.mark.parametrize("impl", ["current", "reader"])
async def test_module_qualifiers_apply_to_the_type_declaration(impl: str) -> None:
    rows = _forwarded()
    for index, module in [(0, impl), (3, "current")]:
        rows[index].path = f"src/{module}.rs"
        rows[index].symbol = rows[index].symbol.replace("crate::", f"crate::{module}::")
    query = "Does crate::legacy::Label::read accept 'x'?"
    assert await _order(_state(), rows, query) == rows
    valid = query.replace("legacy", "current")
    assert (await _order(_state(), rows, valid))[1].unit_id == rows[5].unit_id


@pytest.mark.parametrize("receiver", ["Label", "legacy::Label"])
async def test_the_enclosing_impl_identifies_the_forwarded_receiver(receiver: str) -> None:
    rows = _forwarded()
    rows[0].body = rows[0].body.replace("Label::decode", "Self::decode")
    outline = _unit(
        "Label::impl",
        5,
        f"impl {receiver} {{\n    fn decode() {{\n}}",
        mod="reader",
        kind="class_skeleton",
    )
    outline.end_line = 11
    rows.append(outline)
    ordered = await _order(_state(), rows, _READ)
    if receiver == "Label":
        assert ordered[1].unit_id == rows[5].unit_id
    else:
        assert ordered == rows


@pytest.mark.parametrize("prefix", ["checked:: ", "checked ::\n  ", "other. ", "other .\n  "])
async def test_a_qualified_call_cannot_promote_a_local_namesake(prefix: str) -> None:
    rows = _forwarded()
    for row in rows[6:8]:
        row.body = row.body.replace("validate(", f"{prefix}validate(")
        row.end_line += prefix.count("\n")
    state = _state()
    order = await _order(state, rows, _READ)
    assert rows[8].unit_id not in state.body_group
    assert rows[8].unit_id not in {u.unit_id for u in order[:5]}


async def test_a_second_call_can_compare_the_fields_of_the_named_type() -> None:
    query = "Given a shop::Invoice, what does bill.same_id(&next) return? What does bill.eq(&next) return?"
    rows = [
        _unit(
            "Invoice::same_id",
            1,
            "pub fn same_id(&self, other: &Self) -> bool { PartialEq::eq(&self.id, &other.id) }",
        ),
        _other(2),
        _unit(
            "Invoice",
            3,
            "pub struct Invoice {\n    id: u32,\n    cost: Price,\n}",
            kind="class_skeleton",
        ),
        _other(4),
        _other(5),
        _unit(
            "Price::eq",
            10,
            "fn eq(&self, other: &Self) -> bool { self.cents == other.cents }",
            mod="price",
        ),
        _unit(
            "Price::impl PartialEq",
            9,
            "impl PartialEq for Price {\n    fn eq(&self, other: &Self) -> bool {\n}",
            kind="class_skeleton",
            mod="price",
        ),
    ]
    st = _state()
    ordered = await _order(st, rows, query)
    assert [u.unit_id for u in ordered[:3]] == ["lib.1", "price.10", "lib.3"]
    assert st.body_group == ("lib.1", "price.10")
    receipt = _unit("Receipt::same_id", 22, "fn same_id(&self, other: &Self) -> bool { true }")
    alternate = _unit("Receipt", 23, "struct Receipt { id: u32 }", kind="class_skeleton")
    for extra in ([receipt], [alternate], [alternate, receipt]):
        mixed = rows + extra
        q = query.replace("a shop::Invoice", "invoice: Invoice and bill: Receipt")
        assert await _order(_state(), mixed, q) == mixed
    mixed = rows + [alternate, receipt]
    assert (
        await _order(_state(), mixed, query.replace("shop::Invoice", "Invoice and Receipt"))
        == mixed
    )
    workspace = [
        row.model_copy(
            update=dict(
                path=f"current/{row.path}", symbol=row.symbol.replace("crate::", "current::")
            )
        )
        for row in rows
    ]
    assert await _order(_state(), workspace, query.replace("shop::", "legacy::")) == workspace
    unqualified = query.replace("shop::", "")
    assert (await _order(_state(), workspace, unqualified))[1].unit_id == workspace[5].unit_id
    for indices in ((0,), (2,), (0, 2, 5, 6)):
        ambiguous = workspace + [
            rows[i].model_copy(
                update=dict(
                    unit_id=f"legacy.{rows[i].unit_id}",
                    path=f"legacy/{rows[i].path}",
                    symbol=rows[i].symbol.replace("crate::", "legacy::"),
                )
            )
            for i in indices
        ]
        assert await _order(_state(), ambiguous, unqualified) == ambiguous
    assert await _order(_state(), rows, query.replace("shop::", "crate::legacy::")) == rows
    assert await _order(_state(), rows, query.replace("bill.eq", "other.eq")) == rows
    split = query.replace("bill.same_id", "left.bill.same_id").replace("bill.eq", "right.bill.eq")
    assert await _order(_state(), rows, split) == rows
    assert await _order(_state(), rows[:-1], query) == rows[:-1]
    custom = _unit(
        "Invoice::impl PartialEq",
        40,
        "impl PartialEq for Invoice {\n    fn eq(&self, rhs: &Self) -> bool {\n}",
        kind="class_skeleton",
    )
    explicit = [*rows, custom]
    assert await _order(_state(), explicit, query) == explicit
    another = _unit("Price::eq", 15, "fn eq(&self, rhs: &Self) -> bool { true }", mod="price")
    repeated = [*rows[:5], another, *rows[5:], *(_other(i) for i in range(20, 20 + _POOL_KEEP))]
    assert await _order(_state(), repeated, query) == [u for u in repeated if u is not rows[5]]


def _displays() -> list[CodeUnit]:
    return [
        _unit("Ticket", 1, "pub struct Ticket(u32);", kind="class_skeleton"),
        _other(2),
        _unit("Ticket::issue", 3, "pub fn issue() -> Self { Self(7) }"),
        _other(4),
        _unit("Badge::issue", 5, "pub fn issue() -> Self { Self(8) }"),
        _unit(
            "Ticket::fmt",
            6,
            'fn fmt(&self, f: &mut Formatter) -> Result { f.write_str("debug") }',
            mod="text",
        ),
        _unit("Pass::issue", 7, "pub fn issue() -> Self { Self(9) }"),
        _unit(
            "Pass::fmt",
            9,
            'fn fmt(&self, f: &mut Formatter) -> Result { f.write_str("pass") }',
            mod="text",
        ),
        _unit(
            "Pass::impl Display",
            8,
            "impl Display for Pass {\n    fn fmt(&self, f: &mut Formatter) -> Result {\n}",
            mod="text",
            kind="class_skeleton",
        ),
        _unit(
            "Ticket::impl Display",
            12,
            "impl Display for Ticket {\n    fn fmt(&self, f: &mut Formatter) -> Result {\n}",
            mod="text",
            kind="class_skeleton",
        ),
        _unit(
            "Ticket::fmt",
            13,
            'fn fmt(&self, f: &mut Formatter) -> Result { f.write_str("ticket") }',
            mod="text",
        ),
        *(_other(n) for n in range(20, _POOL_KEEP + 20)),
    ]


_PRINT = "Our release tool calls shop::Ticket::issue and to_string(). What text comes back? What does shop::Pass::issue followed by to_string() print?"


async def test_an_inherent_conversion_can_be_visible_only_in_an_impl_outline() -> None:
    rows = _displays()
    rows[1] = _unit(
        "Ticket::impl",
        13,
        "impl Ticket {\n    pub fn to_string(&self) -> String {\n    # … body elided …\n}",
        kind="class_skeleton",
    )
    state = _state()
    order = await _order(state, rows, "What does Ticket::issue().to_string() return?")
    assert order[1].unit_id == rows[1].unit_id
    assert not state.body_group


@pytest.mark.parametrize(
    "returned",
    [
        "Self::Output",
        "Ticket::Output",
        "Result<Self::Output, Fault>",
        "Option<Self::Output>",
        "Self + Send",
    ],
)
async def test_an_associated_output_cannot_select_the_factory_owners_formatter(
    returned: str,
) -> None:
    rows = _displays()
    rows[2].body = f"fn issue() -> {returned} {{ Receipt(7) }}\n"
    for query in (_PRINT, "What does Ticket::issue().to_string() return?"):
        assert await _order(_state(), rows, query) == [u for u in rows if u is not rows[10]]


@pytest.mark.parametrize("call", ["Ticket::issue()", "shop::Ticket::issue()"])
async def test_an_explicit_call_can_use_a_formatter_with_an_anonymous_lifetime(call: str) -> None:
    rows = _displays()
    rows[10].body = rows[10].body.replace("Formatter", "Formatter<'_>")
    order = await _order(_state(), rows, f"What does {call}.to_string() return?")
    assert order[1].unit_id == rows[10].unit_id


@pytest.mark.parametrize("wrapper", ["Option<Self>", "Result<Self, Fault>"])
async def test_a_direct_call_formats_the_wrapper_itself(wrapper: str) -> None:
    rows = _displays()
    rows[2].body = f"fn issue() -> {wrapper} {{ todo!() }}\n"
    query = "Why does Ticket::issue().to_string() fail to compile?"
    assert await _order(_state(), rows, query) == [u for u in rows if u is not rows[10]]


@pytest.mark.parametrize(
    ("prefix", "standard"),
    [("std::fmt::", True), ("core::fmt::", True), ("custom::", False), ("local::fmt::", False)],
)
async def test_qualified_implementation_identifies_the_formatting_trait(
    prefix: str, standard: bool
) -> None:
    rows = _displays()
    rows[9].body = rows[9].body.replace("impl Display", f"impl {prefix}Display")
    order = await _order(_state(), rows, "What does Ticket::issue().to_string() return?")
    if standard:
        assert order[1].unit_id == rows[10].unit_id
    else:
        assert order == [u for u in rows if u is not rows[10]]


async def test_display_can_win_a_shared_slot_without_moving_named_hits() -> None:
    rows, st = _displays(), _state()
    original = [u.model_copy() for u in rows]
    order = await _order(st, rows, _PRINT)
    assert [u.unit_id for u in order[:5]] == ["lib.1", "text.13", "lib.3", "text.9", "lib.5"]
    assert st.body_group == ("text.13", "text.9")
    assert [u.score for u in order] == [u.score for u in rows if u.unit_id != "text.13"]
    assert order[1].vector_rank == 13
    assert len({u.unit_id for u in order}) == len(order)
    assert len({(u.path, u.symbol) for u in order}) == len(order)
    assert st.result.pool == order[:_POOL_KEEP]
    assert rows == original
    for k in (1, 4, _POOL_KEEP):
        assert await _order(_state(), rows, _PRINT, k=k) == order


@pytest.mark.parametrize("case", ["outside", "scoped", "alias", "explicit", "refill", "custom"])
async def test_display_needs_an_unambiguous_impl_and_a_stable_slot(case: str) -> None:
    rows = _displays()
    if case == "outside":
        rows[9].end_line = 12
    elif case == "scoped":
        rows[10].namespace = "other"
    elif case == "alias":
        rows[10].unit_id = rows[4].unit_id
    elif case == "explicit":
        rows.append(
            _unit(
                "Ticket::impl Display",
                45,
                "impl Display for Ticket {\nfn fmt() {\n}",
                mod="second",
                kind="class_skeleton",
            )
        )
    elif case == "refill":
        rows = rows[:11]
    else:
        rows.append(
            _unit("Ticket::to_string", 17, "pub fn to_string(&self) -> String { String::new() }")
        )
    st = _state()
    assert await _order(st, rows, _PRINT) == [u for u in rows if u is not rows[10]]
    assert not st.body_group


async def test_a_pinned_definition_cannot_change_its_trait_on_the_second_hit() -> None:
    rows, st = _displays(), _state()
    rows[1], rows[5] = rows[5], rows[1]
    hit = rows[1]
    st.definition_rows = [
        {"chunk_id": hit.unit_id, "symbol_ids": ["p"], "kind": hit.kind, "scope": hit.symbol}
    ]
    st.work["named_definitions"] = 1
    assert await _order(st, rows, _PRINT) == [u for u in rows if u is not rows[10]]


@pytest.mark.parametrize(
    "query",
    [
        "What does shop::Ticket::issue do before separate.to_string()?",
        'What does Ticket::issue("sample".to_string()) return?',
        "What does Ticket::issue(Pass::issue()).to_string() return?",
        "I called Ticket::issue(). What does Pass::issue().to_string() print?",
        "What does Ticket::issue().to_string() return before Pass::issue()?",
        "What does Ticket::issue() return when the input calls to_string()?",
        "What does shop::Ticket::issue do when Debug::fmt and to_string() differ?",
        "What does Ticket::issue().to_string() print compared with the debug output?",
        "What does Ticket::issue().to_string() print compared with {:#?}?",
        "What does Ticket::issue().to_string() print compared with {:?}?",
        'What does Ticket::issue().to_string() print compared with "{:?}"?',
        'What does Ticket::issue().to_string() print compared with "{:#?}"?',
        "Does Ticket::issue().to_string() produce the same text as LowerHex?",
        "Does Ticket::issue().to_string() implement UpperExp?",
        "I used shop::Ticket::issue followed by to_string(). What does cache.read() return?",
        "Does shop::Ticket::issue followed by to_string() return the same value as format_text()?",
    ],
)
async def test_another_receiver_or_trait_keeps_its_formatter(query: str) -> None:
    rows = _displays()
    assert await _order(_state(), rows, query) == [u for u in rows if u is not rows[10]]


async def test_two_types_in_one_crate_can_have_the_same_name() -> None:
    rows = _forwarded()
    rows.append(_unit("Label", 80, "struct Label(u32);", mod="reader", kind="class_skeleton"))
    assert await _order(_state(), rows, _READ) == rows


@pytest.mark.parametrize(
    "body",
    [
        "pub fn read(s: &str) -> Self { Self::empty() /* Label::decode(s) */ }",
        'pub fn read(s: &str) -> Self { println!("Label::decode(s)"); Self::empty() }',
        'pub fn read(s: &str) -> Self { let _x = r#"Label::decode(s)"#; Self::empty() }',
    ],
)
async def test_a_call_in_a_comment_or_string_is_inert(body: str) -> None:
    rows = _forwarded()
    rows[0].body = body
    assert await _order(_state(), rows, _READ) == rows


async def test_a_local_binding_cannot_supply_the_shared_validator() -> None:
    rows = _forwarded()
    rows[6].body = "fn prefix(s: &str) -> Pieces { let validate = local; validate(s, true) }"
    st = _state()
    await _order(st, rows, _READ)
    assert st.body_group == ("lib.1", "reader.6")


def _delegates() -> list[CodeUnit]:
    return [
        _unit("publish", 1, "pub fn publish(item: &'static str) -> bool { enqueue(|| item) }"),
        _unit("pending", 2, "pub fn pending() -> usize { QUEUE.len() }"),
        _other(3),
        _other(4),
        _other(5),
        _unit(
            "enqueue",
            6,
            """fn enqueue<F>(item: F) -> bool
where
    F: FnOnce() -> &'static str,
{
    QUEUE.try_push(item()).is_ok()
}""",
        ),
    ]


_PUBLISH = "I call channel::publish with a full queue. What does it return? What does channel::pending() report?"


@pytest.mark.parametrize("first", ["adjust(n, 2)", "trim(n)"])
async def test_two_module_calls_share_their_delegate_once(first: str) -> None:
    rows = [
        _unit("pad", 1, f"pub fn pad(n: i32) -> i32 {{ {first} }}"),
        _unit("trim", 2, "pub fn trim(n: i32) -> i32 { adjust(n, -1) }"),
        _other(3),
        _other(4),
        _other(5),
        _unit("adjust", 6, "fn adjust(n: i32, delta: i32) -> i32 { n + delta }"),
    ]
    st = _state()
    order = await _order(st, rows, "What do layout::pad(2) and layout::trim(2) return?")
    assert [u.unit_id for u in order[:3]] == ["lib.1", "lib.2", "lib.6"]
    assert st.body_group == ("lib.1", "lib.2", "lib.6")
    assert len({u.unit_id for u in order}) == len(rows)


async def test_a_qualified_function_keeps_its_delegate_after_the_other_named_call() -> None:
    rows = _delegates()
    for k in (1, 2, 5, 10):
        st = _state()
        order = await _order(st, rows, _PUBLISH, k=k)
        assert [u.unit_id for u in order[:3]] == ["lib.1", "lib.2", "lib.6"]
        assert st.body_group == ("lib.1", "lib.2", "lib.6")
        assert [u.score for u in order] == [u.score for u in rows]
        assert st.result.pool == order


@pytest.mark.parametrize(
    "query",
    [
        "Does channel::publish(value) block?",
        "What happens if I call channel::publish twice?",
    ],
)
async def test_a_single_module_function_can_forward_to_a_generic_helper(query: str) -> None:
    rows = _delegates()
    st = _state()
    order = await _order(st, rows, query)
    assert order[1].unit_id == rows[-1].unit_id
    assert st.body_group == ("lib.1", "lib.6")


@pytest.mark.parametrize(
    "query",
    [
        "Where is channel::publish defined?",
        "Who calls channel::publish?",
        "What does channel::publish(x).unwrap() return?",
        "What does channel::publish(get_item()) return?",
        "What does channel::publish(x) return after other::pending()?",
        "I call channel::publish. What does channel::send() return?",
        "I call channel::publish. What does client.send() return?",
        "I call channel::publish. What does send!(item) return?",
        "I call channel::publish. What does send::<Queue>(item) return?",
        "What does crate::legacy::publish(x) return?",
        "What does 'channel::publish(x)' print?",
    ],
)
async def test_a_qualified_setup_does_not_choose_for_another_call(query: str) -> None:
    rows = _delegates()
    st = _state()
    assert await _order(st, rows, query) == rows
    assert not st.body_group


@pytest.mark.parametrize(
    "source",
    [
        "fn publish(enqueue: Work) -> bool { enqueue() }",
        "fn publish() -> bool { other::enqueue() }",
        "fn publish() -> bool { queue.enqueue() }",
        "fn publish() -> bool { enqueue!(item) }",
        "fn publish() -> bool { let enqueue = local; enqueue() }",
        "fn publish() -> bool { enqueue(); true }",
        "fn publish() -> bool { true /* enqueue() */ }",
        'fn publish() -> bool { check("enqueue()") }',
    ],
)
async def test_a_delegate_needs_a_single_unshadowed_local_call(source: str) -> None:
    rows = _delegates()
    rows[0].body = source
    st = _state()
    assert await _order(st, rows, _PUBLISH) == rows
    assert not st.body_group


async def test_setup_and_result_of_a_call_are_distinct_from_a_caller_request() -> None:
    rows = _delegates()
    setup = "Two writers call channel::publish. Which succeeds?"
    result = "What does a later call to channel::pending() return?"
    st = _state()
    order = await _order(st, rows, f"{setup} {result}")
    assert order[2].unit_id == rows[-1].unit_id
    assert st.body_group == ("lib.1", "lib.2", "lib.6")
    for request in ("Which workers call channel::pending()?", "When is channel::publish called?"):
        assert await _order(_state(), rows, f"{setup} {request}") == rows


def _composer() -> list[CodeUnit]:
    return [
        _unit("Composer", 1, "pub struct Composer<'a> { text: Line<'a> }", kind="class_skeleton"),
        _unit("notes", 2, "macro_rules! notes {}", mod="macros", kind="class_skeleton"),
        _unit(
            "Composer::title",
            4,
            "pub fn title(&mut self, s: &'a str) -> &mut Composer<'a> { self.text.title = s; self }",
        ),
        _unit(
            "Composer::style",
            5,
            "pub fn style(&mut self, s: Style) -> &mut Self { self.text.style = s; self }",
        ),
        _other(6),
        _unit("Composer::render", 7, "pub fn render(&self) -> Line<'a> { self.text.clone() }"),
        _unit(
            "Composer::body",
            8,
            "pub fn body(&mut self, b: Line<'a>) -> &mut Self { self.text = b; self }",
        ),
        _unit(
            "Composer::impl",
            3,
            """impl<'a> Composer<'a> {
    pub fn title(&mut self, s: &'a str) -> &mut Composer<'a> {
    pub fn style(&mut self, s: Style) -> &mut Self {
    pub fn render(&self) -> Line<'a> {
    pub fn body(&mut self, b: Line<'a>) -> &mut Self {
    // …
}""",
            kind="class_skeleton",
        ),
    ]


_COMPOSE = "I have a notes::Composer. I set title and body, then call style(Style::Bold) and render. Which title appears in the output?"


async def test_struct_keeps_setters_and_reader_ahead_of_a_crate_namesake() -> None:
    rows = _composer()
    for k in (1, 3, 5, 8):
        st = _state()
        order = await _order(st, rows, _COMPOSE, k=k)
        assert [u.unit_id for u in order[:5]] == ["lib.1", "lib.4", "lib.5", "lib.7", "lib.8"]
        assert st.body_group == ("lib.4", "lib.5", "lib.7", "lib.8")
        assert st.result.pool == order
        assert [u.score for u in order] == [u.score for u in rows]
        assert order[5].unit_id == "macros.2"


@pytest.mark.parametrize(
    "query",
    [
        _COMPOSE.replace("style(Style::Bold)", "other.style(Style::Bold)"),
        _COMPOSE.replace("style(Style::Bold)", "style(choose())"),
        _COMPOSE.replace("style(Style::Bold)", "style"),
        _COMPOSE.replace("and render", "and send"),
        _COMPOSE.replace("notes::Composer", "crate::other::Composer"),
        _COMPOSE.replace("notes::Composer", "notes::Composer and old::Composer"),
        _COMPOSE.replace("and render", "and render in notes"),
        _COMPOSE.replace("and render", "and render with notes!()"),
        _COMPOSE.replace("style(Style::Bold)", "other::style(Style::Bold)"),
        _COMPOSE.replace("and render", "and render for other::Printer"),
        _COMPOSE.replace("I set", "List workers that call style(Style::Bold). I set"),
    ],
)
async def test_a_struct_cannot_hide_another_receiver_or_named_hit(query: str) -> None:
    rows = _composer()
    st = _state()
    assert await _order(st, rows, query) == rows
    assert not st.body_group


async def test_a_resolved_definition_stays_in_place_even_when_it_names_the_crate() -> None:
    rows, st = _composer(), _state()
    st.definition_rows = [{"chunk_id": rows[1].unit_id, "symbol_ids": ["m"], "kind": rows[1].kind}]
    st.work["named_definitions"] = 1
    assert await _order(st, rows, _COMPOSE) == rows
    assert not st.body_group


def _measures(receiver: str) -> list[CodeUnit]:
    parameters = {"[T]": "<T>", "[T; N]": "<T, const N: usize>"}.get(receiver, "")
    return [
        _unit(
            "Measure",
            1,
            """pub trait Measure {
    fn samples(&self) -> usize;
    fn size(&self) -> usize {
    // … body elided …
}""",
            kind="class_skeleton",
        ),
        _unit("Measure::size", 3, "fn size(&self) -> usize { estimate(self) }"),
        _unit("Graph::samples", 8, "fn samples(&self) -> usize { self.nodes }"),
        _unit("Grid::samples", 9, "fn samples(&self) -> usize { self.rows }"),
        _unit("Series::size", 10, "fn size(&self) -> usize { self.len() }"),
        _unit(f"{receiver}::size", 14, "fn size(&self) -> usize { self.len() }"),
        _unit(
            f"{receiver}::impl Measure",
            12,
            f"""impl{parameters} Measure for {receiver} {{
    fn samples(&self) -> usize {{
    fn size(&self) -> usize {{
    // … body elided …
}}""",
            kind="class_skeleton",
        ),
        _unit(f"{receiver}::samples", 13, "fn samples(&self) -> usize { self.len() }"),
        _unit(
            "estimate",
            20,
            """fn estimate<'a>(m: &'a (impl Measure + ?Sized)) -> usize {
    struct Summary(usize);
    impl Summary {
        fn count(&self) -> usize { self.0 * 2 }
    }
    Summary(m.samples()).count()
}""",
        ),
    ]


_MEASURE = "My Measure provides samples for the points (1, 2) and (4, 5). What does Measure::size return? Does a slice give the same result?"


def _parsed_measures(implementations: bytes) -> dict[str, CodeUnit]:
    source = b"""pub trait Measure {
    fn samples(&self) -> usize;
    fn size(&self) -> usize {
        estimate(self)
    }
}

fn estimate(m: &(impl Measure + ?Sized)) -> usize { m.samples() * 2 }

"""
    return {
        chunk.scope: unit_from_chunk(asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")})
        for chunk in chunk_file(parse_rust("src/lib.rs", source + implementations))
    }


def _collection_rows(params: str, receiver: str, bounds: str) -> list[CodeUnit]:
    implementation = f"""impl{params} Measure for {receiver}{bounds} {{
    fn samples(&self) -> usize {{ 1 }}
    fn size(&self) -> usize {{ 3 }}
}}
"""
    units = _parsed_measures(implementation.encode())
    units["crate::Measure"].via = "both"
    return [
        units["crate::Measure"],
        units["crate::Measure::size"],
        _other(3),
        _other(4),
        _other(5),
        units[f"crate::{receiver}::size"],
        units[f"crate::{receiver}::impl Measure"],
        units["crate::estimate"],
    ]


async def test_multiline_trait_default_uses_the_condensed_outline() -> None:
    rows = _collection_rows("<T>", "[T]", "")
    trait = rows[0]
    assert len(trait.body.splitlines()) < trait.end_line - trait.start_line + 1
    st = _state()
    order = await _order(st, rows, _MEASURE)
    assert [u.symbol for u in order[:4]] == [
        "crate::Measure",
        "crate::Measure::size",
        "crate::estimate",
        "crate::[T]::size",
    ]
    assert st.body_group == tuple(u.unit_id for u in order[1:4])


@pytest.mark.parametrize("description", ["tuple (1, 2, 3)", "3-tuple", "tuple of three items"])
async def test_an_explicit_tuple_cannot_pick_a_missing_arity(description: str) -> None:
    rows = _collection_rows("<A, B>", "(A, B)", "")
    st = _state()
    assert await _order(st, rows, f"What does Measure::size return for a {description}?") == rows
    assert not st.body_group


async def test_a_required_member_can_be_the_only_evidence_of_another_tuple() -> None:
    units = _parsed_measures(b"""impl<A, B, C> Measure for (A, B, C) {
    fn samples(&self) -> usize { 3 }
}

impl<A, B> Measure for (A, B) {
    fn samples(&self) -> usize { 2 }
    fn size(&self) -> usize { 2 }
}
""")
    rows = [
        units["crate::Measure"],
        units["crate::Measure::size"],
        units["crate::(A, B, C)::samples"],
        _other(4),
        _other(5),
        units["crate::(A, B)::size"],
        units["crate::(A, B)::impl Measure"],
        units["crate::estimate"],
    ]
    rows[0].via = "both"
    st = _state()
    assert await _order(st, rows, "What does Measure::size return for this tuple?", k=4) == rows
    assert not st.body_group


async def test_a_slice_does_not_select_an_override_for_another_element_type() -> None:
    units = _parsed_measures(b"""impl Measure for [u16] {
    fn samples(&self) -> usize { self.len() }
}

impl Measure for [u8] {
    fn samples(&self) -> usize { self.len() }
    fn size(&self) -> usize { self.len() }
}
""")
    rows = [
        units["crate::Measure"],
        units["crate::Measure::size"],
        units["crate::[u16]::samples"],
        units["crate::[u16]::impl Measure"],
        units["crate::estimate"],
        units["crate::[u8]::impl Measure"],
        units["crate::[u8]::size"],
    ]
    rows[0].via = "both"
    question = "What does Measure::size return for a slice of three u16 values?"
    st = _state()
    assert await _order(st, rows, question, k=4) == rows
    assert not st.body_group


async def test_another_impl_can_inherit_the_default_for_a_specific_slice() -> None:
    rows = _collection_rows("<T>", "[T]", " where T: Measure")
    rows.append(
        _unit(
            "[u16]::impl Measure",
            40,
            "impl Measure for [u16] { fn samples(&self) -> usize { 1 } }",
            kind="class_skeleton",
        )
    )
    st = _state()
    assert await _order(st, rows, "What does Measure::size return on a slice of u16?") == rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("word", "params", "receiver", "bounds"),
    [
        ("slice", "", "[u8]", ""),
        ("slice", "<T: Copy>", "[T]", ""),
        ("slice", "<T>", "[T]", " where T: Clone"),
        ("slice", "<T>", "[T]", " where T: Measure + Send"),
        ("array", "<T>", "[T; 3]", ""),
        ("array", "<T>", "[T; COUNT]", ""),
        ("array", "<const N: usize>", "[u8; N]", ""),
        ("array", "<T, const N: usize>", "[T; N]", " where T: Copy"),
        ("tuple", "", "(u8, u16)", ""),
        ("tuple", "<T>", "(T, u16)", ""),
        ("tuple", "<T>", "(T, T)", ""),
        ("tuple", "<T, U: Copy>", "(T, U)", ""),
    ],
)
async def test_a_collection_word_cannot_resolve_a_specialized_impl(
    word: str, params: str, receiver: str, bounds: str
) -> None:
    rows = _collection_rows(params, receiver, bounds)
    st = _state()
    question = f"What does Measure::size return for this {word}?"
    assert await _order(st, rows, question) == rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("word", "params", "receiver", "bounds"),
    [
        ("slice", "<Item>", "[Item]", " where Item: Measure,"),
        ("array", "<const N: usize, Item>", "[Item; N]", " where Item: Measure,"),
        ("tuple", "<A, B>", "(A, B)", ""),
        ("tuple", "<A: Measure, B>", "(B, A)", " where B: Measure"),
    ],
)
async def test_the_impl_can_bind_each_collection_parameter(
    word: str, params: str, receiver: str, bounds: str
) -> None:
    rows = _collection_rows(params, receiver, bounds)
    st = _state()
    order = await _order(st, rows, f"What does Measure::size return for this {word}?")
    assert [u.symbol for u in order[:4]] == [
        "crate::Measure",
        "crate::Measure::size",
        "crate::estimate",
        f"crate::{receiver}::size",
    ]
    assert st.body_group == tuple(u.unit_id for u in order[1:4])


@pytest.mark.parametrize(
    ("word", "receiver"), [("slice", "[T]"), ("array", "[T; N]"), ("Batch", "Batch")]
)
async def test_trait_default_and_named_override_share_the_page(word: str, receiver: str) -> None:
    rows = _measures(receiver)
    entry = rows[1]
    for k in (2, 5, 8):
        st = _state()
        st.definition_rows = [
            {
                "chunk_id": entry.unit_id,
                "symbol_ids": ["s"],
                "kind": entry.kind,
                "scope": entry.symbol,
                "path": entry.path,
                "content": entry.body,
                "start_line": 3,
                "end_line": 3,
            }
        ]
        st.work["named_definitions"] = 1
        order = await _order(st, rows, _MEASURE.replace("slice", word), k=k)
        assert [u.unit_id for u in order[:4]] == ["lib.1", "lib.3", "lib.20", "lib.14"]
        assert st.body_group == ("lib.3", "lib.20", "lib.14")
        assert st.result.pool == order
        assert [u.score for u in order] == [u.score for u in rows]


@pytest.mark.parametrize(
    "query",
    [
        _MEASURE.replace("slice", "list"),
        _MEASURE.replace("slice", "slice or Series"),
        _MEASURE.replace("Measure::size", "crate::other::Measure::size"),
        _MEASURE.replace("samples", "g.samples()"),
        _MEASURE.replace("samples", "Graph::samples"),
        _MEASURE.replace("samples", "Graph samples"),
        _MEASURE.replace("samples", "samples()"),
        _MEASURE.replace("samples", "samples ()"),
        _MEASURE.replace("Does a slice", "Does print!(data) on a slice"),
        _MEASURE.replace("What does Measure::size return", "Which workers call Measure::size"),
        _MEASURE.replace("What does Measure::size return", "What wraps Measure::size"),
        _MEASURE.replace("Does a slice", "Does a slice with samples"),
        _MEASURE.replace("Does a slice", "Does a slice with Grid::samples()"),
    ],
)
async def test_a_trait_question_can_name_another_receiver_or_member(query: str) -> None:
    rows, st = _measures("[T]"), _state()
    assert await _order(st, rows, query) == rows
    assert not st.body_group


@pytest.mark.parametrize("case", ["competing", "mismatch", "elided", "outside", "wrong_trait"])
async def test_a_trait_override_needs_a_unique_enclosing_impl(case: str) -> None:
    rows = _measures("[T]")
    if case == "competing":
        rows.append(_unit("[U]::size", 40, "fn size(&self) -> usize { 0 }"))
    elif case == "mismatch":
        rows[6].body = rows[6].body.replace("fn size", "fn width")
    elif case == "elided":
        rows[6].elided = True
    elif case == "outside":
        rows[6].end_line = rows[5].start_line
    else:
        rows[6].body = rows[6].body.replace("Measure for", "Count for")
    st = _state()
    assert await _order(st, rows, _MEASURE) == rows
    assert not st.body_group


@pytest.mark.parametrize("case", ["duplicate", "partial", "overlap", "split", "extra", "foreign"])
async def test_a_delegated_body_has_to_be_complete_and_local(case: str) -> None:
    rows = _delegates()
    helper = rows[-1]
    if case == "duplicate":
        rows.append(_unit("enqueue", 30, helper.body))
    elif case == "partial":
        helper.body = helper.body.removesuffix("}\n")
    elif case == "overlap":
        helper.start_line = 1
    elif case == "split":
        helper.granularity = "file"
    elif case == "extra":
        helper.body += "fn more() {}\n"
        helper.end_line += 1
    else:
        helper.path = "src/extra.rs"
        helper.symbol = "crate::extra::enqueue"
    st = _state()
    order = await _order(st, rows, _PUBLISH)
    assert order[:5] == rows[:5]
    assert not st.body_group


async def test_the_requested_trait_member_cannot_be_treated_as_setup() -> None:
    rows = _measures("[T]")
    del rows[2:4]
    question = _MEASURE.replace("Does a slice", "Does a slice with samples")
    st = _state()
    assert await _order(st, rows, question) == rows
    assert not st.body_group


@pytest.mark.parametrize("case", ["conflict", "namesake", "missing", "other_type", "weak"])
async def test_named_methods_must_belong_to_one_fluent_impl(case: str) -> None:
    rows = _composer()
    if case == "conflict":
        rows.append(
            _unit(
                "Composer::impl Queue",
                20,
                "impl Queue for Composer { fn style(&self) {} }",
                kind="class_skeleton",
            )
        )
    elif case == "namesake":
        rows.append(_unit("Composer", 40, "struct Composer;", kind="class_skeleton", mod="second"))
    elif case == "missing":
        del rows[2]
    elif case == "other_type":
        rows[2].body = rows[2].body.replace("-> &mut Composer", "-> &mut Options")
    else:
        rows[3].via = "vector"
    st = _state()
    assert await _order(st, rows, _COMPOSE) == rows
    assert not st.body_group


async def test_delegate_fits_beside_a_named_hit_on_a_small_budget() -> None:
    rows, st = _delegates(), _state()
    rows[2] = _unit(
        "channel",
        3,
        "/// A long example.\n" * 60 + "macro_rules! channel {}",
        mod="messages",
        kind="class_skeleton",
    )
    query = "Two writers call channel::publish. What does a call to channel::pending() return?"
    order = await _order(st, rows, query)
    assert [u.unit_id for u in order[:4]] == ["lib.1", "lib.2", "messages.3", "lib.6"]
    cards, _ = budget_units(order[:4], 0, bodies="none")
    cap = sum(estimate_unit_tokens(cards[i] if i == 2 else u) for i, u in enumerate(order[:4]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=4,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert [u.elided for u in st.result.units] == [False, False, True, False]
    assert st.result.tokens_returned <= cap
