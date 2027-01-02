"""An unrelated constructor can occupy the last slot of a Rust formatting result."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_related_methods import _order, _state
from tests.unit.test_code_rust_evidence import _PRINT, _displays, _unit


def _rows() -> list[CodeUnit]:
    rows = _displays()
    rows[4] = _unit(
        "Badge::issue", 5, "pub fn issue(text: &str) -> Result<Self, Fault> { Ok(Self(8)) }"
    )
    rows[4].signature = "(text: &str) -> Result<Self, Fault>"
    rows[6] = _unit(
        "Pass::issue", 7, "pub fn issue(s: &str) -> Result<Self, Fault> { Self::from_str(s) }"
    )
    rows[11:11] = [
        _unit("Pass", 20, "pub struct Pass(u32);", kind="class_skeleton"),
        _unit(
            "Pass::impl FromStr",
            21,
            "impl FromStr for Pass {\n    fn from_str(s: &str) -> Result<Self, Self::Err> {\n}",
            mod="decode",
            kind="class_skeleton",
        ),
        _unit(
            "Pass::from_str",
            22,
            "fn from_str(s: &str) -> Result<Self, Self::Err> {\n"
            "    let (take, rest) = take(s)?;\n"
            "    if !rest.is_empty() { return Err(Fault); }\n"
            "    Ok(take)\n}",
            mod="decode",
        ),
        _unit(
            "take",
            41,
            "fn take(s: &str) -> Result<(Pass, &str), Fault> {\n"
            "    let (value, tail) = split(s)?;\n"
            "    Ok((Pass(value), tail))\n}",
            mod="decode",
        ),
    ]
    # The outline omits the method body but retains the source range.
    rows[12].end_line = rows[13].end_line + 1
    return rows


@pytest.mark.parametrize(("k", "budget"), [(4, 425), (5, 500)])
async def test_both_formatters_keep_priority_over_supporting_source(k: int, budget: int) -> None:
    rows, st = _rows(), _state()
    rows[0].body = "/// " + "x" * 480 + "\n" + rows[0].body
    rows[0].end_line += 1
    for i in (7, 10):
        rows[i].body = rows[i].body.replace(
            "f.write_str(", 'if f.alternate() { return f.write_str("long"); } f.write_str('
        )
    query = (
        "I use Ticket::issue and to_string(). I use Pass::issue followed by to_string(). "
        "What does each print?"
    )
    order = await _order(st, rows, query, k=k)
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=k,
        token_budget=budget,
        bodies="auto",
        track_path="",
        embedder=None,
        question=query,
    )
    assert [u.unit_id for u in st.result.units if "f.alternate()" in u.body] == [
        "text.13",
        "text.9",
    ]
    assert st.result.tokens_returned <= budget


async def test_a_repeated_setup_call_does_not_hide_the_parser() -> None:
    rows, st = _rows(), _state()
    query = "I start with shop::Ticket::issue and to_string(). " + _PRINT
    order = await _order(st, rows, query)
    assert order[4].unit_id == "decode.41"
    assert st.supporting_ids == ("decode.41",)


@pytest.mark.parametrize("binding", ["take", "parsed"])
async def test_show_the_function_parsing_the_value_that_gets_formatted(binding: str) -> None:
    rows, st = _rows(), _state()
    rows[13].body = (
        rows[13].body.replace("(take,", f"({binding},").replace("Ok(take)", f"Ok({binding})")
    )
    original = [u.model_copy() for u in rows]
    order = await _order(st, rows, _PRINT)
    assert [u.unit_id for u in order[:5]] == ["lib.1", "text.13", "lib.3", "text.9", "decode.41"]
    assert st.body_group == ("lib.1", "text.13", "lib.3", "text.9")
    assert st.supporting_ids == ("decode.41",)
    assert st.result.pool == order[:_POOL_KEEP]
    assert order[4].lexical_rank == rows[14].lexical_rank
    assert order[4].score == rows[4].score
    assert any(u.unit_id == "lib.5" for u in order[5:])
    assert len(set(u.unit_id for u in order)) == len(order)
    assert rows == original
    for depth in (1, 4, 8, _POOL_KEEP):
        assert await _order(_state(), rows, _PRINT, k=depth) == order
    for budget in (250, 850, 2400):
        _, cost = budget_units(order[:5], budget, body_group=(0, 1, 2, 3))
        assert cost <= budget


@pytest.mark.parametrize(
    ("index", "before", "after"),
    [
        (6, "Self::from_str(s)", "Other::from_str(s)"),
        (6, "Self::from_str(s)", "Self::from_str(other)"),
        (12, "impl FromStr", "impl CustomFromStr"),
        (12, "impl FromStr", "impl other::FromStr"),
        (13, "Ok(take)", "Ok(fallback)"),
        (13, "let (take", "let take = alternative; let (take"),
        (13, "take(s)?", "other::take(s)?"),
        (13, "take(s)?", "take(other)?"),
        (13, "take(s)?", "take(s)?.clone()"),
        (13, "Ok(take)", "let take = other; Ok(take)"),
        (13, "if !rest", "if broken { return Ok(fallback); } if !rest"),
        (13, "if !rest", "if broken { return other(s); } if !rest"),
        (13, "if !rest", "if broken { trace !{take} } if !rest"),
        (14, "(Pass, &str)", "(Ticket, &str)"),
        (14, "fn take", "fn other"),
    ],
)
async def test_the_parser_must_supply_the_returned_type(
    index: int, before: str, after: str
) -> None:
    rows = _rows()
    assert before in rows[index].body
    rows[index].body = rows[index].body.replace(before, after)
    order = await _order(_state(), rows, _PRINT)
    assert [u.unit_id for u in order[:5]] == ["lib.1", "text.13", "lib.3", "text.9", "lib.5"]


@pytest.mark.parametrize(
    "problem",
    [
        "mentioned",
        "outside",
        "duplicate",
        "stale",
        "unrelated",
        "different_file",
        "split",
        "larger",
        "foreign",
    ],
)
async def test_other_subjects_and_ambiguous_sources_keep_their_slots(problem: str) -> None:
    rows = _rows()
    query = _PRINT
    match problem:
        case "mentioned":
            query = "My Badge is ready. " + query
        case "outside":
            rows.append(rows.pop(14))
        case "duplicate":
            rows.append(rows[14].model_copy(update={"unit_id": "copy"}))
        case "stale":
            rows[14].elided = True
        case "unrelated":
            rows[4].symbol = "crate::Pass::issue"
        case "different_file":
            rows[14].path = "src/other.rs"
        case "split":
            rows[14].end_line += 2
        case "larger":
            rows[14].signature = "x" * 512
        case "foreign":
            rows[4].path = "tools/src/lib.rs"
    order = await _order(_state(), rows, query)
    assert not any(u.unit_id == "decode.41" for u in order[:5])
