"""A second chunk already in the search can explain the rest of the first call."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_related_methods import _state

_QUERY = "What does api.combine(rows, {mode: 'left'}) return?"
_HEAD = "function combine(records, options) {\n    const full = options.mode === 'all';\n"
_TAIL = (
    "    copy(input);\n" * 25 + "    if (options.mode === 'left') { return records[0]; }\n"
    "    return full ? records : [];\n}\n"
)
_MARKER = "// … continued from function combine(records, options) {\n"


def _page() -> tuple[_SearchState, list[CodeUnit], CodeUnit]:
    first = CodeUnit(
        path="lib/merge.js",
        symbol="lib.merge::combine",
        kind="function",
        unit_id="head",
        body=_HEAD,
        start_line=10,
        end_line=11,
        via="both",
    )
    last = first.end_line + _TAIL.count("\n")
    tail = first.model_copy(
        update={
            "unit_id": "tail",
            "body": _MARKER + _TAIL,
            "start_line": 12,
            "end_line": last,
        }
    )
    whole = first.model_copy(
        update={
            "body": _HEAD + _TAIL,
            "end_line": last,
            "granularity": "window",
        }
    )
    helper = CodeUnit(
        path="lib/feature.js",
        symbol="lib.feature::count",
        kind="function",
        unit_id="side",
        start_line=1,
        end_line=13,
        via="both",
        body="function count(values) {\n"
        + "    update(values);\n" * 10
        + "    return values.length;\n}\n",
    )
    st = _state()
    st.repeated_units = [tail]
    st.ranked_symbols = {"head": ["merge"], "tail": ["merge"], "side": ["feature"]}
    return st, [first, helper], whole


def _cap(whole: CodeUnit, helper: CodeUnit) -> int:
    return estimate_unit_tokens(whole) + budget_units([helper], 0, bodies="none")[1]


async def _reply(
    st: _SearchState,
    page: list[CodeUnit],
    cap: int,
    query: str = _QUERY,
    bodies: str = "auto",
) -> list[CodeUnit]:
    st.result.pool = [u.model_copy(deep=True) for u in page]
    repeated = [u.model_copy(deep=True) for u in st.repeated_units]
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        page,
        top_k=len(page),
        bodies=bodies,
        token_budget=cap,
        question=query,
        track_path="",
        embedder=None,
    )
    assert st.result.pool == page
    assert st.repeated_units == repeated
    assert not cap or st.result.tokens_returned <= cap
    return st.result.units


async def test_a_repeated_read_and_later_check_keep_both_sides_of_the_split() -> None:
    st, page, whole = _page()
    cap = _cap(whole, page[1])
    assert budget_units(page, cap)[0] == page
    after = await _reply(st, page, cap)
    assert after[0] == whole
    assert after[1].elided and after[1].unit_id == "side"
    assert st.result.tokens_returned == cap
    assert await _reply(st, page, cap - 1) == page


@pytest.mark.parametrize(
    "reason",
    [
        "same file",
        "requested",
        "reads option",
        "decides result",
        "used in setup",
        "shadowed",
        "reassigned",
        "expired",
        "overloaded",
        "different receiver",
        "comment",
        "literal",
        "other key",
        "shared name",
        "same id",
        "multiple symbols",
        "unknown symbol",
        "foreign symbol",
        "namespace",
        "gap",
        "heading",
        "stale",
        "partial",
        "constrained",
        "card",
        "unbounded",
        "location",
        "other path",
        "missing marker",
        "wrong kind",
    ],
)
async def test_do_not_trade_source_without_an_exact_continuation_and_option(reason: str) -> None:
    st, page, whole = _page()
    first, helper = page
    (tail,) = st.repeated_units
    query, bodies = _QUERY, "auto"
    if reason == "same file":
        helper.path = first.path
    elif reason == "requested":
        query = _QUERY[:-1] + " compared with count(rows)?"
    elif reason == "reads option":
        helper.body = helper.body.replace("values.length", "options.mode")
    elif reason == "decides result":
        tail.body = tail.body.replace("records[0]", "count(records)")
    elif reason == "used in setup":
        first.body = first.body.replace("options.mode", "count(options.mode)")
    elif reason == "shadowed":
        tail.body = tail.body.replace("if (", "return function (options) { if (").replace(
            "records[0]; }", "records[0]; } };"
        )
    elif reason == "reassigned":
        tail.body = tail.body.replace("copy(input);", "options = {};", 1)
    elif reason == "expired":
        st.result.budget = Budget(ms=0)
    elif reason == "overloaded":
        st.repeated_units.append(
            tail.model_copy(update={"unit_id": "other", "symbol": tail.symbol + "#2"})
        )
    elif reason == "different receiver":
        tail.body = tail.body.replace("options.mode", "another.mode")
    elif reason == "comment":
        tail.body = tail.body.replace("if (", "// if (")
    elif reason == "literal":
        tail.body = tail.body.replace("if (", 'log("if (').replace("]; }", ']; }");')
    elif reason == "other key":
        query = _QUERY.replace("mode:", "choice:")
    elif reason == "shared name":
        helper.symbol, helper.path = first.symbol + "#2", first.path
    elif reason == "same id":
        tail.unit_id = "head"
    elif reason == "multiple symbols":
        st.ranked_symbols["tail"].append("other")
    elif reason == "unknown symbol":
        del st.ranked_symbols["tail"]
    elif reason == "foreign symbol":
        st.ranked_symbols["tail"] = ["another"]
    elif reason == "namespace":
        tail.namespace = "elsewhere"
    elif reason == "gap":
        tail.start_line += 1
        tail.end_line += 1
    elif reason == "heading":
        tail.body = tail.body.replace("combine(", "split(")
    elif reason == "stale":
        tail.end_line += 5
    elif reason == "partial":
        st.result.legs_timed_out.append("lexical")
    elif reason == "constrained":
        st.constrained = True
    elif reason == "card":
        bodies = "none"
    elif reason == "location":
        query = "Where is api.combine(rows, {mode: 'left'}) defined?"
    elif reason == "other path":
        tail.path = "src/merge.js"
    elif reason == "missing marker":
        tail.body = _TAIL
    elif reason == "wrong kind":
        tail.kind = "other"
    cap = 0 if reason == "unbounded" else _cap(whole, helper)
    assert await _reply(st, page, cap, query, bodies) == budget_units(page, cap, bodies=bodies)[0]


async def test_a_direct_call_can_use_spare_budget_without_an_option() -> None:
    st, page, whole = _page()
    query = "What does combine(rows) return?"
    combined = [whole, page[1]]
    cap = budget_units(combined, 0)[1]
    assert await _reply(st, page, cap, query) == combined
    assert await _reply(st, page, cap - 1, query) == page
    assert await _reply(st, page, cap, "What does read(rows) return?") == page
    assert await _reply(st, page, cap, "What does other.combine(rows) return?") == page
