"""Keep a named concrete delegate beside the Go method that forwards to it."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_go_method_path import _pin, _unit
from tests.unit.test_code_related_methods import _order, _state

_QUESTION = "I call Allow(level). Which values reach the delegate and what does it return?"
_SETUP = "I'm testing a pack.QuotaGate with &pack.EntryGate{Min: 2} as Next. "
_BODY = """func (q *QuotaGate) Allow(v int) bool {
    if q.open() { return true }
    if q.Next == nil { return false }
    return q.Next.Allow(v)
}"""
_PEER = "func (e *EntryGate) Allow(n int) bool { return n >= e.Min }"


def _hits() -> list[CodeUnit]:
    fields = "".join(f"   item{n} int\n" for n in range(90))
    return [
        _unit("QuotaGate", "type QuotaGate struct {\n    Next Gate\n" + fields + "}", 1),
        _unit(
            "EntryGate",
            "type EntryGate struct { Min int; Max int; Default int; Last int; Observe func(int); Enabled bool }",
            101,
        ),
        _unit("QuotaGate::Allow", _BODY, 103),
        _unit(
            "QuotaGate::open",
            "func (q *QuotaGate) open() bool { if q.item0 >= q.item1 { return false }; q.item0++; return true }",
            111,
        ),
        _unit("TestOptions", "func TestOptions() {}", 116, "bundle_test.go"),
        _unit("EntryGate::Allow", _PEER, 120),
        _unit("Gate", "type Gate interface { Allow(int) bool }", 122),
    ]


@pytest.mark.parametrize(
    "setup",
    [
        _SETUP,
        "I have QuotaGate{Next: &EntryGate{}}. ",
        "I use a QuotaGate with Next=&EntryGate{}. ",
        "I use a QuotaGate with N=3, Delay=time.Hour and a fresh &EntryGate{} as Next. ",
    ],
)
async def test_explicit_field_assignment_keeps_both_implementations(setup: str) -> None:
    query = setup + _QUESTION
    rows = _hits()
    st = _state()
    _pin(st, *rows[:2])
    ordered = await _order(st, rows, query)
    assert ordered[:3] == rows[:3]
    assert ordered[3].unit_id == "EntryGate::Allow"
    assert ordered[4].unit_id == "QuotaGate::open"
    assert st.body_group == ("QuotaGate::Allow", "EntryGate::Allow")
    assert [u.score for u in ordered] == [u.score for u in rows]
    assert st.result.pool == ordered
    for depth in (1, 2, 3, len(rows)):
        retry = _state()
        _pin(retry, *rows[:2])
        assert await _order(retry, rows, query, k=depth) == ordered
    cards, _ = budget_units(ordered[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*cards[:2], *ordered[2:4], cards[4]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ordered,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=query,
    )
    assert [u.body for u in st.result.units if u.body] == [_BODY, _PEER]
    assert st.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "query",
    [
        _SETUP.replace("as Next", "as Fallback") + _QUESTION,
        _SETUP.replace("as Next", "") + _QUESTION,
        _SETUP.replace("pack.Entry", "other.Entry") + _QUESTION,
        _SETUP.replace("pack.Quota", "other.Quota") + _QUESTION,
        _SETUP.replace("Next.", "Next instead of Another.") + _QUESTION,
        _SETUP.replace("as Next", "as Next, Next: &Other{}") + _QUESTION,
        _SETUP + _QUESTION.replace("Allow(level)", "gate.Allow(level)"),
        _SETUP + _QUESTION.replace("Allow(level)", "Allow()"),
        _SETUP + _QUESTION.replace("Allow(level)", "Allow(level, mode)"),
        _SETUP + _QUESTION.replace("Allow(level)", "Allow(level) and Check()"),
        _SETUP + "Which tests cover Allow(level)?",
        _SETUP + "Where is Allow(level) defined?",
        _SETUP + "What methods call Allow(level)?",
    ],
)
async def test_an_unrelated_value_or_lookup_keeps_the_original_rank(query: str) -> None:
    rows = _hits()
    assert await place_related(_state(), rows, query, []) is rows


@pytest.mark.parametrize(
    "setup",
    [
        "I have QuotaGate{Fallback: &RetryGate{Next: &EntryGate{}}}. ",
        "I have QuotaGate{Fallback: &RetryGate{Mode: 1, Next: &EntryGate{}}}. ",
        "I have QuotaGate{Next: &EntryGate{}}. Then I set q.Next = &OtherGate{}. ",
        "I use a QuotaGate with Next=&EntryGate{}. I change Next to nil. ",
        "I use a QuotaGate with Fallback.Next=&EntryGate{}. ",
        "I have QuotaGate with Fallback set to a RetryGate with Next=&EntryGate{}. ",
        "I have QuotaGate with Fallback set to a RetryGate with an EntryGate as Next. ",
        "I use a QuotaGate with Next=&EntryGate{}. Then I set `q.Next` to nil. ",
        "I use a QuotaGate with Next=&EntryGate{}. Then `q.Next` = nil. ",
        "I have a QuotaGate and a RetryGate with an EntryGate as Next. ",
    ],
)
async def test_nested_or_replaced_fields_do_not_select_the_wrong_receiver(setup: str) -> None:
    rows = _hits()
    rows[0].body = rows[0].body.replace("item0 int", "Fallback *RetryGate")
    st = _state()
    _pin(st, *rows[:2])
    await _order(st, rows, setup + _QUESTION)
    assert not st.body_group


@pytest.mark.parametrize(
    "body",
    [
        _BODY.replace("q.Next.Allow(v)", "q.Other.Allow(v)"),
        _BODY.replace("q.Next.Allow(v)", "other.Next.Allow(v)"),
        _BODY.replace("q.Next.Allow(v)", "q.Next.Accept(v)"),
        _BODY.replace("q.Next.Allow(v)", "q.Next.Allow(2)"),
        _BODY.replace("return q.Next", "q.Next = other; return q.Next"),
        _BODY.replace("return q.Next", "q := other; return q.Next"),
        _BODY.replace("return q.Next.Allow(v)", "/* return q.Next.Allow(v) */ return false"),
        _BODY[:-1],
    ],
)
async def test_forwarding_requires_an_intact_call_on_the_field(body: str) -> None:
    rows = _hits()
    rows[2].body = body
    assert await place_related(_state(), rows, _SETUP + _QUESTION, []) is rows


@pytest.mark.parametrize(
    "case",
    [
        "interface",
        "argument",
        "result",
        "type",
        "partial",
        "elided",
        "overlap",
        "ambiguous",
        "hidden_owner",
        "duplicate",
        "scope",
        "weak",
        "other_package",
        "resolved_tail",
        "test",
    ],
)
async def test_a_second_method_requires_local_unambiguous_evidence(case: str) -> None:
    rows = _hits()
    st = _state()
    extra: list[CodeUnit] = []
    other = rows[5]
    if case == "interface":
        rows[1].body = "type EntryGate interface { Allow(int) bool }"
    elif case == "argument":
        other.body = _PEER.replace("n int", "n byte")
    elif case == "result":
        other.body = _PEER.replace("bool", "int")
    elif case == "type":
        rows[6].body = "type Gate struct {}"
    elif case == "partial":
        st.result.legs_timed_out = ["vector"]
    elif case == "elided":
        other.elided = True
    elif case == "overlap":
        other.start_line = other.end_line = rows[2].start_line
    elif case == "ambiguous":
        _pin(st, *rows[:2])
        st.definition_rows[1]["symbol_ids"] = ["one", "two"]
    elif case == "hidden_owner":
        extra = [rows[1].model_copy(update={"unit_id": "elsewhere"})]
    elif case == "duplicate":
        extra = [other.model_copy(update={"unit_id": "also"})]
    elif case == "scope":
        other.namespace = "elsewhere"
    elif case == "weak":
        other.via = "vector"
    elif case == "other_package":
        other.path = "other/peer.go"
    elif case == "resolved_tail":
        _pin(st, other)
    else:
        other.path = "options_test.go"
    assert await place_related(st, rows, _SETUP + _QUESTION, extra) is rows
    assert not st.body_group
