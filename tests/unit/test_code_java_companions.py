"""A private overload can implement one of two public methods in a comparison."""

from __future__ import annotations

import pytest

from server.code.app.search.java_documentation import _short_outline
from server.code.app.search.related_methods import place_java_context
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.deadline import Budget
from server.code.domain.extract.chunker import _ELIDE_DEFAULT, continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_java_context import _function
from tests.unit.test_code_java_documentation import _serve
from tests.unit.test_code_java_members import _state, _unit
from tests.unit.test_code_related_methods import _order

_QUERY = "I have a parcel with two labels. What does compact() return? What does expanded() return?"


def _rows() -> list[CodeUnit]:
    owner = _unit(1, "Parcel")
    units = [
        owner,
        _function(
            2,
            "compact",
            "public String compact() { Buffer out = pool.take(); compact(out); return out.get(); }",
            "Parcel",
        ),
        _unit(3, "Envelope"),
        _unit(4, "Package"),
        _unit(5, "Box"),
        _function(6, "expanded", "public String expanded() { return format(labels()); }", "Parcel"),
        _function(
            7,
            "format",
            'private static String format(List<Label> labels) { return join(labels, ", "); }',
            "Parcel",
        ),
        _function(
            8,
            "compact",
            "private void compact(Buffer buffer) { for (Label item : labels()) buffer.add(item.id()); }",
            "Parcel",
        ),
    ]
    owner.end_line = 890
    owner.body = continuation_prefix("//") + "public class Parcel {\n"
    for u in units:
        if u.kind == "function":
            u.via = "vector"
            u.lexical_rank = 0
            owner.body += (
                "    /** Label format. */\n    " + u.body.partition("{")[0] + "{\n" + _ELIDE_DEFAULT
            )
    units.extend(_unit(i, f"Type{i}") for i in range(9, _POOL_KEEP + 10))
    return units


async def test_a_local_call_in_a_lambda_can_use_the_same_overload() -> None:
    rows, st = _rows(), _state(2)
    rows[1].body = rows[1].body.replace("compact(out);", "labels().forEach(x -> compact(out));")
    order = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in order[:5]] == list("12687")


async def test_format_and_text_in_literal_input_are_not_receiver_names() -> None:
    rows, st = _rows(), _state(2)
    query = _QUERY.replace(
        "a parcel with two labels", "XML `<label>Red  Label</label>` with two spaces after Red"
    )
    order = await _order(st, rows, query)
    assert [u.unit_id for u in order[:5]] == list("12687")


@pytest.mark.parametrize("decay", [0.0, 0.5])
async def test_both_calls_keep_their_private_implementations_across_page_sizes(
    decay: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    rows, st = _rows(), _state(2)
    original = [u.model_copy() for u in rows]
    order = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in order[:5]] == list("12687")
    assert st.body_group == tuple("12687")
    assert st.result.pool == order[:_POOL_KEEP]
    assert await _order(_state(2), rows, _QUERY, k=2) == order
    assert await _order(_state(2), rows, _QUERY, k=_POOL_KEEP) == order
    assert [u.score for u in order[:_POOL_KEEP]] == [
        u.score for u in (rows[:7] + rows[8:])[:_POOL_KEEP]
    ]
    assert sorted(u.unit_id for u in order) == sorted(u.unit_id for u in original)
    assert order[3].vector_rank == 8 and order[3].symbol == order[1].symbol
    assert rows == original


@pytest.mark.parametrize("delta", [-2, -1, 0, 1, 2])
async def test_the_outline_contract_survives_only_when_all_four_bodies_fit(delta: int) -> None:
    rows, st = _rows(), _state(2)
    order = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in order[:5]] == list("12687")
    short = _short_outline(order[0])
    assert short
    compact = [short, *order[1:5]]
    cap = sum(map(estimate_unit_tokens, compact)) + delta
    ordinary, _ = budget_units(order[:5], cap)
    await _serve(st, order, _QUERY, cap)
    assert st.result.units == (compact if delta >= 0 else ordinary)
    assert st.result.tokens_returned <= cap
    assert st.result.pool[0].body == rows[0].body
    await _serve(st, order, _QUERY, cap, bodies="none")
    assert all(u.elided for u in st.result.units)
    st.result.budget = Budget(0)
    await _serve(st, order, _QUERY, cap)
    assert st.result.units == ordinary


async def test_a_parameterless_private_delegate_also_supplies_the_result() -> None:
    rows = _rows()
    for u in (rows[0], rows[5], rows[6]):
        u.body = u.body.replace("format(labels())", "format()").replace(
            "format(List<Label> labels)", "format()"
        )
    order = await _order(_state(2), rows, _QUERY)
    assert [u.unit_id for u in order[:5]] == list("12687")


async def test_unabridged_outlines_and_cursor_pages_keep_their_bodies() -> None:
    st = _state(2)
    order = await _order(st, _rows(), _QUERY)
    cap = sum(map(estimate_unit_tokens, order[:5]))
    await _serve(st, order, _QUERY, cap)
    assert st.result.units == order[:5]
    st.result.page_offset = 1
    await _serve(st, order, _QUERY, cap // 2)
    assert st.result.units == budget_units(order[1:5], cap // 2)[0]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("compact()", "compact(output)"),
        _QUERY.replace("compact()", 'compact("output")'),
        _QUERY.replace("compact()", "compact('x')"),
        _QUERY.replace("compact()", "Parcel#compact()"),
        _QUERY.replace("compact()", "other.<Item>compact()"),
        _QUERY + " What does preview return?",
        _QUERY.replace("compact()", "other.compact()"),
        _QUERY.replace("expanded()", "other. expanded()"),
        "What does compact() on Parcel return? What does expanded() on Letter return?",
        "What does compact() on parcel return? What does expanded() on letter return?",
        "For Parcel, what does compact() return? For Letter, what does expanded() return?",
        "The receiver is Letter. What does compact() return? What does expanded() return?",
        "The receiver is pkg.Letter. What does compact() return? What does expanded() return?",
        "Receiver: Letter. What does compact() return? What does expanded() return?",
        "I use `pkg.Letter`. What does compact() return? What does expanded() return?",
        "I use `pkg.Letter<Item>`. What does compact() return? What does expanded() return?",
        "I'm using Letter. It's empty. What does compact() return? What does expanded() return?",
        "My type is 'Letter'. What does compact() return? What does expanded() return?",
        "I use a Letter. What does compact() return? What does expanded() return?",
        "Envelope holds labels. What does compact() return? What does expanded() return?",
        _QUERY.replace("expanded()", "compact()"),
        _QUERY + " What does preview() return?",
        _QUERY + " Where are these methods declared?",
        "List their callers. " + _QUERY,
        "Show their tests. " + _QUERY,
    ],
)
def test_only_the_two_bare_calls_can_select_the_helpers(query: str) -> None:
    rows, st = _rows(), _state(2)
    duplicate = rows.pop(7)
    assert place_java_context(st, rows, query, [duplicate]) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "issue",
    [
        "type",
        "field",
        "literal",
        "owner",
        "malformed",
        "elided",
        "extra",
        "scope",
        "qualified",
        "private",
        "comment",
        "split",
        "package",
        "pin",
        "overload",
        "shadow",
        "missing",
        "overlap",
        "namespace",
        "id",
        "refill",
    ],
)
def test_incomplete_or_ambiguous_evidence_keeps_the_ranking(issue: str) -> None:
    rows, st = _rows(), _state(2)
    helper = rows.pop(7)
    others = [helper]
    if issue == "type":
        rows[1].body = rows[1].body.replace("Buffer out", "Other out")
    elif issue == "field":
        rows[1].body = "public String compact() { compact(buffer); return buffer.get(); }"
    elif issue == "literal":
        rows[5].body = rows[5].body.replace("labels()", "null")
    elif issue == "owner":
        rows[0].body = rows[0].body.replace("class Parcel", "class Other")
    elif issue == "malformed":
        rows[0].body += "/* unfinished"
    elif issue == "elided":
        helper.elided = True
    elif issue == "extra":
        rows[0].body += "private String format(String text) {"
    elif issue == "scope":
        helper.symbol = helper.symbol.replace("::Parcel", "::Parcel.Inner")
    elif issue == "qualified":
        rows[5].body = rows[5].body.replace("return format", "return remote.format")
    elif issue == "private":
        helper.body = helper.body.replace("private", "public")
    elif issue == "comment":
        rows[1].body = rows[1].body.replace("compact(out);", "/* compact(out); */")
    elif issue == "split":
        helper.body = continuation_prefix("//") + helper.body
    elif issue == "package":
        others.append(_unit(250, "Parcel").model_copy(update={"path": "other/Parcel.java"}))
    elif issue == "pin":
        st = _state(3)
    elif issue == "overload":
        others.append(helper.model_copy(update={"unit_id": "250"}))
    elif issue == "shadow":
        rows.append(
            _function(250, "expanded", "public String expanded() { return title; }", "Other")
        )
    elif issue == "missing":
        rows[0].body = rows[0].body.replace("private void compact", "private void unrelated")
    elif issue == "overlap":
        helper.start_line = helper.end_line = rows[1].start_line
    elif issue == "namespace":
        helper.namespace = "other"
    elif issue == "id":
        helper.unit_id = rows[2].unit_id
    else:
        rows = rows[: _POOL_KEEP - 1]
    assert place_java_context(st, rows, _QUERY, others) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "prefix", ["other.<Buffer>", "other.<Buffer> ", "other. ", "other. /* call */ "]
)
def test_an_explicit_receiver_does_not_use_a_private_local_overload(prefix: str) -> None:
    rows, st = _rows(), _state(2)
    duplicate = rows.pop(7)
    rows[1].body = rows[1].body.replace("compact(out);", prefix + "compact(out);")
    assert place_java_context(st, rows, _QUERY, [duplicate]) is rows
    assert not st.body_group


@pytest.mark.parametrize("outline", [False, True])
def test_the_accessor_could_select_an_inherited_overload(outline: bool) -> None:
    rows, st = _rows(), _state(2)
    duplicate = rows.pop(7)
    rows[0].body = rows[0].body.replace("class Parcel {", "class Parcel extends Package {")
    peer = "public String format(Set<Label> labels) { return key; }"
    if outline:
        rows[3].body = rows[3].body.replace("int field0;", peer)
    else:
        rows.append(_function(250, "format", peer, "Package"))
    assert place_java_context(st, rows, _QUERY, [duplicate]) is rows
    assert not st.body_group
