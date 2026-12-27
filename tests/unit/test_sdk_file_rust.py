"""A checked decimal parser is distinct from wrappers and error messages."""

from __future__ import annotations

import sys

import pytest

from tests.unit.test_sdk_file_stage_links import _HEAD, _catalog

_PATH = "src/records.rs"
_Q = "Where does the parser reject decimal digits that overflow a u32?"
_FIELD = "A very long order quantity made of valid digits fails to parse. Where does the parser catch a number too big to fit in a u32?"
_BODY = """use crate::Order;
impl FromStr for Order {
    type Err = Fault;
    fn from_str(data: &str) -> Result<Self, Self::Err> {
        let (quantity, rest) = read_number(data, Key::Quantity)?;
        let code = lookup(rest)?;
        Ok(Order { quantity, code })
    }
}

fn read_number(s: &str, key: Key) -> Result<(u32, &str), Fault> {
    let mut n = 0;
    let mut total = 0u32;
    while let Some(&d) = s.as_bytes().get(n) {
        if d < b'0' || d > b'9' {
            break;
        }
        if total == 0 && n > 0 {
            return Err(Fault::Prefix(key));
        }
        match total
            .checked_mul(10)
            .and_then(|v| v.checked_add((d - b'0') as u32))
        {
            Some(next) => total = next,
            None => return Err(Fault::Range(key)),
        }
        n += 1;
    }
    if n > 0 {
        Ok((total, &s[n..]))
    } else {
        Err(Fault::Empty)
    }
}
"""
_SIMPLE = """fn decode(digits: &str) -> Result<u32, Fault> {
    let mut count: u32 = 0;
    for b in digits.bytes() {
        if !b.is_ascii_digit() {return Err(Fault::Character);}
        count = count.checked_mul(10)
            .and_then(|x| x.checked_add(u32::from(b - b'0')))
            .ok_or(Fault::Range)?;
    }
    Ok(count)
}
"""
_BASE = {
    "src/lib.rs": """mod records;
mod surface;
pub struct Order { quantity: u32, code: u16 }
""",
    "src/surface.rs": """// Where does the parser reject decimal digits that overflow a u32?
pub fn parse(data: &str) -> Result<Order, Fault> {
    data.parse()
}
""",
}


def _lookup(query, body=_BODY, *, extra=None, stale="", compiler="", root="", want=None):
    src = _BASE | {_PATH: body} | (extra or {})
    if root:
        src["src/lib.rs"] = root
    cat = _catalog(src, stale=stale, compiler=compiler)
    local = cat.with_sources(src, expected_commit=_HEAD)
    assert local is not None
    lazy = cat.defer_sources(lambda *args: src, expected_commit=_HEAD)
    assert lazy is not None
    if want:
        assert cat.source_paths_for(query, expected_commit=_HEAD)
    assert not local.shortlist(query, expected_commit="f" * 40)
    result = local.shortlist(query, expected_commit=_HEAD)
    assert lazy.shortlist(query, expected_commit=_HEAD) == result
    return result


@pytest.mark.parametrize("width", ["u8", "u16", "u32", "u64", "u128", "usize"])
@pytest.mark.parametrize("body", [_BODY, _SIMPLE])
def test_decimal_overflow_identifies_the_checked_loop(body, width):
    assert _lookup(_Q.replace("u32", width), body.replace("u32", width), want=True) == (_PATH,)


@pytest.mark.parametrize(
    "query",
    [
        _FIELD,
        "My order quantity contains only valid digits but is too long to parse. Where does the parser detect that the number exceeds what a u32 can hold?",
        "Where is u32 overflow detected when parsing a long string of decimal digits?",
        "Where does parsing digits into a u32 report an overflow?",
    ],
)
def test_a_qualified_failure_must_reach_the_decimal_parser(query):
    assert _lookup(query, want=True) == (_PATH,)


@pytest.mark.parametrize(
    "q",
    [
        "Which function detects overflow while parsing a decimal string as u32?",
        "Where does the parser reject decimal values greater than u32::MAX?",
        "A string of digits won't fit into a u32. Where is that checked during parsing?",
        "Where is the overflow caught? I'm parsing a decimal number into a u32.",
        "Where does the parser reject a decimal value larger than a u32 can hold?",
        "My order quantity is all digits but doesn’t fit in a u32. Which parser check rejects it?",
        "Which check catches overflow when parsing the quantity of an order from decimal digits into a u32?",
    ],
)
def test_overflow_binds_the_input_and_the_requested_check_across_sentences(q):
    assert _lookup(q, want=True) == (_PATH,)


_FIT = "Where does the parser detect that a number won't fit in a u32?"
_DIGITS = "My quantity consists entirely of valid digits, but it's very long and parsing fails."


@pytest.mark.parametrize(
    "q",
    [
        _FIT + " " + _DIGITS,
        _DIGITS + " " + _FIT,
        _FIT + " " + _DIGITS.replace("quantity", "order quantity").replace("it's", "it is"),
        _FIT + " " + _DIGITS.replace("consists entirely of", "contains only"),
    ],
)
def test_a_reported_digit_field_must_be_read_by_the_checked_parser(q):
    assert _lookup(q, want=True) == (_PATH,)
    assert not _lookup(q, _SIMPLE)


@pytest.mark.parametrize(
    "old,new",
    [
        ("quantity", "code"),
        ("quantity", "invoice quantity"),
        ("quantity", "quantity field in the header"),
        ("valid", "invalid"),
        ("valid", "hexadecimal"),
        ("it’s", "it’s not"),
        ("and parsing fails", "and parsing succeeds"),
        ("and parsing fails", "and decoding fails"),
        ("and parsing fails", "and parsing fails only after reading the record"),
        ("won't fit", "will fit"),
        ("u32", "u64"),
    ],
)
def test_the_report_cannot_reverse_the_overflow_or_the_failed_operation(old, new):
    q = _FIT + " " + _DIGITS.replace("it's", "it’s")
    assert old in q
    assert not _lookup(q.replace(old, new))


@pytest.mark.parametrize(
    "q",
    [
        "Where is the overflow caught? I'm parsing a hexadecimal number into a u32.",
        "A string of digits fits into a u32. Where is that checked during parsing?",
        "A string of digits won't fit into a u32. Where is that printed during parsing?",
        "A string of digits won't fit into a u32. Where is the parser defined?",
        "My order code is all digits but doesn't fit in a u32. Which parser check rejects it?",
        "My order quantity is all digits but doesn't fit in a u32. Which parser check accepts it?",
        "Which check catches overflow when parsing the quantity of an invoice from decimal digits into a u32?",
        "Where does parsing a decimal string fail because the digit count exceeds u32?",
        "Which function ignores an overflow while parsing a decimal string as u32?",
        "Where does the parser fail to catch u32 overflow in decimal digits?",
        "Where does the parser reject decimal values greater than u32::MIN?",
        "Where does the parser reject decimal values greater than u32::max?",
        "Which function catches overflow in parsing the order of a quantity from decimal digits into a u32?",
        "Where is the overflow caught? I'm parsing a decimal number into a u32. Where do I log it?",
        "Where is a decimal number too large to parse as u32 accepted?",
    ],
)
def test_distinct_limits_and_opposite_outcomes_cannot_share_a_parser(q):
    assert not _lookup(q)


@pytest.mark.parametrize(
    "a,b",
    [
        ("total = 0u32", "total = 0u64"),
        ("checked_mul(10)", "checked_mul(16)"),
        ("checked_add", "wrapping_add"),
        ("d - b'0'", "key - b'0'"),
        ("d - b'0'", "d - b'1'"),
        ("0u32;", "0u32; return Err(Fault::Range(key));"),
        ("n += 1", "n += 2"),
        ("as u32", "as u16"),
        ("total = next", "other = next"),
        ("Some(next)", "Some(_)"),
        ("v.checked_add", "total.checked_add"),
        ("return Err(Fault::Range(key))", "break"),
        ("None =>", "_ if false =>"),
        ("Ok((total,", "Ok((n,"),
        ("Result<(u32", "Result<(u64"),
        ("match total", "if false { match total"),
        ("match total", "let mut total = 0; match total"),
        ("s.as_bytes()", "other.as_bytes()"),
        ("d > b'9'", "d > b'8'"),
        ("fn read_number", "#[cfg(skip)]\nfn read_number"),
        ("n > 0 {", "n < 0 {"),
    ],
)
def test_unproven_arithmetic_and_wrong_results_do_not_answer(a, b):
    assert a in _BODY
    assert not _lookup(_Q, _BODY.replace(a, b))


@pytest.mark.parametrize(
    "change", ["stale", "compiler", "missing", "ambiguous", "unsupported", "orphan", "unavailable"]
)
def test_the_operation_requires_one_verified_function_and_module(monkeypatch, change):
    other = _SIMPLE.replace("decode", "other")
    mods = _BASE["src/lib.rs"] + "mod other;\n"
    if change == "unavailable":
        monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    kwargs = {
        "stale": {"stale": "read_number"},
        "compiler": {"compiler": "read_number"},
        "missing": {"root": "mod surface;\n"},
        "orphan": {"root": "#[cfg(other)]\n" + _BASE["src/lib.rs"]},
        "ambiguous": {"root": mods, "extra": {"src/other.rs": other}},
        "unsupported": {
            "root": mods,
            "extra": {"src/other.rs": other.replace("checked_add", "saturating_add")},
        },
    }.get(change, {})
    assert not _lookup(_Q, **kwargs)


@pytest.mark.parametrize(
    "query",
    [
        _Q.replace("u32", "u16"),
        _Q.replace("u32", "u32 or u64"),
        _Q.replace("digits", "hex digits"),
        _Q.replace("overflow", "never overflow"),
        _Q.replace("overflow", "underflow"),
        _Q.replace("parser", "formatter"),
        _Q.replace("parser", "parser test"),
        _Q.replace("parser", "parser documentation"),
        _Q.replace("digits", "negative digits"),
        _Q.replace("reject", "print"),
        _Q + " What formats the error?",
        _Q.replace("reject", "not reject"),
        _Q.replace("overflow", "fit in"),
        _Q.replace("digits", "digits with leading zeros"),
        _FIELD.replace("quantity", "amount"),
        _FIELD.replace("order", "invoice"),
        _FIELD.replace("order quantity", "order quantity unknown"),
        _FIELD.replace("quantity", "code"),
        _Q.replace("Where", "In which two files"),
        _Q.replace("u32", "U32"),
    ],
)
def test_the_width_context_and_failure_must_all_agree(query):
    assert not _lookup(query)


@pytest.mark.parametrize(
    "a,b",
    [
        ("read_number(data,", "other(data,"),
        ("read_number(data,", "read_number(other,"),
        ("let (quantity, rest)", "let (other, rest)"),
        ("let (quantity, rest)", "let read_number=other; let (quantity, rest)"),
        ("let (quantity, rest)", "return Err(Fault::Empty); let (quantity, rest)"),
        ("FromStr for Order", "FromStr for Invoice"),
    ],
)
def test_a_mentioned_field_needs_a_call_on_the_received_input(a, b):
    assert not _lookup(_FIELD, _BODY.replace(a, b))


@pytest.mark.parametrize(
    "before,after",
    [
        ("|v| v.checked_add", "|d| d.checked_add"),
        ("let mut total = 0u32;", "let mut total: u64 = 0u32;"),
        ("let mut total = 0u32;", "let mut total = 0;"),
        ("let mut total = 0u32;", "let mutable = 0u32;"),
        ("if total == 0 && n > 0", "if total == 1 && n > 0"),
        ("total = next,", "total = n,"),
        ("let mut n = 0;", "letmutn = 0;"),
        ("None => return Err(", "None => returnErr("),
    ],
)
def test_counter_and_operand_names_cannot_be_conflated(before, after):
    assert before in _BODY
    assert not _lookup(_Q, _BODY.replace(before, after))


@pytest.mark.parametrize(
    "before,after",
    [
        ("let code =", "let quantity=0; let code ="),
        ("let code =", "fn read_number(a: &str, k: Key) -> Stuff { unreachable!() } let code ="),
        ("let code =", "return Err(Fault::Range(key)); let code ="),
        ("let code =", "let (quantity, code) ="),
        ("impl FromStr for Order", "impl Display for Order"),
        ("Ok(Order { quantity, code })", "Ok(Order { quantity:0, code })"),
    ],
)
def test_a_result_field_cannot_come_from_a_different_value(before, after):
    assert not _lookup(_FIELD, _BODY.replace(before, after))


@pytest.mark.parametrize(
    "query",
    [
        "Where does the parser reject decimal digits that overflow a U32?",
        "Where does the parser reject digits that fit a u32 while the number of digits overflows?",
        "Where does the parser reject decimal digits that overflow a u32 and how is it reported?",
        "Where does the parser reject overflow in a number of digits in a u32?",
    ],
)
def test_a_limit_on_the_count_of_digits_is_a_different_question(query):
    assert not _lookup(query)


@pytest.mark.parametrize(
    "argument", ["read(code, quantity, 1)", "other((code,quantity,code))", "read(code,quantity,3)"]
)
def test_a_nested_reference_is_not_the_returned_field(argument):
    result = "Ok(Order { quantity: 0, code: " + argument + " })"
    assert not _lookup(_FIELD, _BODY.replace("Ok(Order { quantity, code })", result))


@pytest.mark.parametrize("name", ["Value", "Number", "Input", "String", "Decimal", "Range"])
def test_a_named_parser_may_use_a_common_word(name):
    query = _Q.replace("the parser", f"the {name} parser")
    other = (
        "pub struct "
        + name
        + ";\nimpl "
        + name
        + " { pub fn parse(s: &str) -> Option<u32> { s.parse().ok() } }\n"
    )
    assert not _lookup(query, extra={"src/surface.rs": other})


@pytest.mark.parametrize(
    "prefix,ok",
    [
        ("#![cfg(any())]", False),
        ("#![cfg(test)]", False),
        ("#![cfg_attr(not(debug), cfg(hidden))]", False),
        ("#![cfg /* conditional */ (test)]", False),
        ("#![allow(non_snake_case)]", True),
        ("#![doc(hidden)]", True),
        ('#![cfg_attr(not(feature = "run"), no_std)]', True),
    ],
)
@pytest.mark.parametrize("parent", [True, False])
def test_module_conditions_must_leave_the_parser_available(prefix, ok, parent):
    root = _BASE["src/lib.rs"]
    body = _BODY
    if parent:
        root = prefix + "\n" + root
    else:
        body = prefix + "\n" + body
    for q in (_Q, _FIELD):
        assert _lookup(q, body, root=root) == ((_PATH,) if ok else ())


@pytest.mark.parametrize(
    "early",
    [
        "if true { return Err(Fault::Empty); }",
        "if (!false) { return Err(Fault::Empty); }",
        "loop { }",
        "unreachable!();",
    ],
)
def test_a_field_must_be_reachable(early):
    assert not _lookup(_FIELD, _BODY.replace("let code =", early + " let code ="))


@pytest.mark.parametrize(
    "attr",
    [
        '#![doc = "See cfg flags."]',
        '#![cfg_attr(feature = "cfg", allow(unused))]',
        "#![allow(/* cfg */unused)]",
    ],
)
@pytest.mark.parametrize("kind", ["root", "function"])
def test_config_words_in_strings_and_comments_do_not_disable_links(attr, kind):
    from tests.unit.test_sdk_file_stage_links import _GET, _LIB, _PUT, _TEXT, _TRACE

    text = _TEXT.copy()
    path = _LIB if kind == "root" else _GET
    text[path] = attr + "\n" + text[path]
    local = _catalog(text).with_sources(text, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_TRACE, expected_commit=_HEAD) == (_PUT, _GET)


@pytest.mark.parametrize(
    "step",
    [
        "let ignored = { return Ok(Order { quantity: 0, code: 0 }); };",
        "let ignored = { panic!(); };",
        "let ignored = loop {};",
        "let ignored = if true { return Ok(Order{quantity:0,code:0}) } else { 0 };",
    ],
)
def test_an_initializer_cannot_skip_the_result_field(step):
    assert not _lookup(_FIELD, _BODY.replace("let code =", step + " let code ="))


def test_a_mutable_binding_cannot_prove_the_result():
    start = (
        _BODY[: _BODY.index("fn read_number")]
        .replace(
            "let (quantity, rest) = read_number(data, Key::Quantity)?;",
            "let mut quantity = decode(data)?; quantity = 0;",
        )
        .replace("lookup(rest)?", "0")
    )
    assert not _lookup(_FIELD, start + _SIMPLE)


@pytest.mark.parametrize(
    "quantity", ["valid digits", "valid decimal digits", "digits", "values", "characters"]
)
@pytest.mark.parametrize("join", [" ", "  "])
def test_value_overflow_does_not_mean_a_limit_on_count(quantity, join):
    q = f"Where does the parser reject a decimal string when the number{join}of {quantity} exceeds u32::MAX?"
    assert not _lookup(q)
