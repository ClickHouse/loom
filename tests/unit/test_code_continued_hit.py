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
        path="benchmark/feature.js",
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
        "used between pieces",
        "used in template",
        "another call",
        "unresolved alias",
        "other argument",
        "overwrite",
        "delete option",
        "parenthesized delete",
        "array target",
        "object target",
        "bracket write",
        "computed write",
        "wrapped assignment",
        "wrapped member",
        "destructured callback",
        "destructured assignment",
        "benchmark request",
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
    elif reason == "used between pieces":
        tail.body = tail.body.replace("copy(input);", "const total = count(records);", 1).replace(
            "records[0]", "total"
        )
    elif reason == "used in template":
        tail.body = tail.body.replace("records[0]", "`${count(records)}`")
    elif reason == "another call":
        query = _QUERY.replace("api.combine", "api.split")
    elif reason == "unresolved alias":
        helper.path = "lib/feature.js"
        tail.body = tail.body.replace("records[0]", "size(records)")
    elif reason == "other argument":
        first.body = first.body.replace("options.mode", "records.mode")
        tail.body = tail.body.replace("options.mode", "records.mode")
    elif reason == "overwrite":
        first.body = first.body.replace(
            "const full = options.mode === 'all'", "options.mode = 'all'"
        )
    elif reason == "delete option":
        first.body = first.body.replace(
            "const full = options.mode === 'all'", "delete options.mode"
        )
    elif reason in ("parenthesized delete", "array target", "object target"):
        target = {
            "parenthesized delete": "delete (options.mode)",
            "array target": "[options.mode] = records",
            "object target": "({mode: options.mode} = records[0])",
        }[reason]
        first.body = first.body.replace("const full = options.mode === 'all'", target)
    elif reason == "destructured callback":
        tail.body = tail.body.replace("if (", "records.map(({options}) => { if (").replace(
            "records[0]; }", "records[0]; } });"
        )
    elif reason in ("bracket write", "computed write", "wrapped assignment", "wrapped member"):
        write = {
            "bracket write": "options['mode'] = 'all';",
            "computed write": "options[key] = 'all';",
            "wrapped assignment": "(options) = records[0];",
            "wrapped member": "(options).mode = 'all';",
        }[reason]
        tail.body = tail.body.replace("copy(input);", write, 1)
    elif reason == "destructured assignment":
        tail.body = tail.body.replace("copy(input);", "({options} = record);", 1)
    elif reason == "benchmark request":
        query = "In the benchmark " + _QUERY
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


@pytest.mark.parametrize(
    "write",
    [
        "(options as Config).mode = 'all';",
        "options!.mode = 'all';",
        "delete (options as any)['mode'];",
        "(<Config>options).mode = 'all';",
        "(options satisfies Config).mode = 'all';",
    ],
)
async def test_typescript_assertions_cannot_hide_a_write(write: str) -> None:
    st, page, whole = _page()
    first, helper = page
    tail = st.repeated_units[0]
    first.path = tail.path = whole.path = "lib/merge.ts"
    assert (await _reply(st, page, _cap(whole, helper)))[0] == whole
    tail.body = tail.body.replace("copy(input);", write, 1)
    whole.body = first.body + tail.body.removeprefix(_MARKER)
    assert await _reply(st, page, _cap(whole, helper)) == page


async def test_a_direct_call_can_use_spare_budget_without_an_option() -> None:
    st, page, whole = _page()
    query = "What does combine(rows) return?"
    combined = [whole, page[1]]
    cap = budget_units(combined, 0)[1]
    assert await _reply(st, page, cap, query) == combined
    assert await _reply(st, page, cap - 1, query) == page
    assert await _reply(st, page, cap, "What does read(rows) return?") == page
    assert await _reply(st, page, cap, "What does other.combine(rows) return?") == page


async def test_a_numbered_preview_keeps_the_first_piece_and_a_helper_body() -> None:
    st, page, whole = _page()
    first, helper = page
    (tail,) = st.repeated_units
    tail.body = tail.body.replace("copy(input);", "const total = count(records);", 1).replace(
        "if (options.", "if (total && options."
    )
    whole.body = first.body + tail.body.removeprefix(_MARKER)
    other = helper.model_copy(
        update={
            "path": "benchmarks/output.js",
            "symbol": "output::print",
            "unit_id": "extra",
            "body": "function print(x) {\n" + "    log(x);\n" * 6 + "}\n",
            "end_line": 8,
        }
    )
    page.append(other)
    cap = _cap(whole, other) + estimate_unit_tokens(helper)
    assert budget_units(page, cap - 1)[0] == page
    preview, linked, sample = await _reply(st, page, cap - 1)
    assert linked == helper and sample.elided and sample.unit_id == other.unit_id
    assert preview.granularity == "preview" and preview.next == f"code.symbol name={first.symbol}"
    assert (preview.start_line, preview.end_line) == (first.start_line, whole.end_line)
    actual = {int(n): line for n, line in (row.split("\t", 1) for row in preview.body.splitlines())}
    rows = dict(enumerate(whole.body.splitlines(), first.start_line))
    assert actual.items() < rows.items()
    assert {10, 11, 12, 37, 38, 39} <= actual.keys()
    assert await _reply(st, page, cap) == [whole, helper, sample]


async def test_no_room_for_the_decision_leaves_the_original_page_intact() -> None:
    st, page, _ = _page()
    first, helper = page
    tail = st.repeated_units[0]
    tail.body = tail.body.replace("if (", "if (count(records) && ").replace(
        "return full", "consume(" + "x, " * 128 + "value); return full"
    )
    page.append(
        helper.model_copy(
            update={
                "unit_id": "extra",
                "path": "benchmarks/other.js",
                "symbol": "unrelated",
                "body": "function unrelated() {}\n",
                "end_line": 1,
            }
        )
    )
    cap = _cap(first, page[2]) + estimate_unit_tokens(helper)
    assert budget_units(page, cap)[0] == page
    assert await _reply(st, page, cap) == page
