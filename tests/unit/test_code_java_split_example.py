"""A class comment can document a call and its configuration in separate chunks."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import place_java_context
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_java_documentation import _doc, _serve
from tests.unit.test_code_java_members import _state, _unit
from tests.unit.test_code_related_methods import _order

_QUERY = (
    'I use a FrameWriter with writer.strict(true). I configure writer.field("date").trim().asText(). '
    'For `writer.encode("  a  ")`, what does payload() return?'
)
_EXAMPLE = (
    " * <li>Whitespace around text is discarded.\n"
    " * <pre><code>\n"
    " * FrameWriter sink = new FrameWriter();\n"
    ' * sink.field( "key" ).trim().asText();\n'
    ' * sink.encode( " b " );\n'
    " * </code></pre>\n"
    " * The output contains just the letter.</li>\n"
)


def _rows() -> list[CodeUnit]:
    outline = _unit(1, "FrameWriter")
    tail = (
        " * <p>Strict mode rejects empty keys.</p>\n"
        " * See {@link #strict(boolean)}.\n"
        " */\n"
        "class FrameWriter {\n"
    )
    start = outline.start_line - tail.count("\n") + 1
    continuation = _doc(3, "FrameWriter", tail, start)
    continuation.body = continuation_prefix("//") + "/**\n" + tail
    head = "/**\n" + " * Other fields preserve whitespace.\n" * 80 + _EXAMPLE
    example = _doc(4, "FrameWriter", head, start - head.count("\n"))
    return [
        outline,
        _unit(2, "FrameWriter", "FrameWriter"),
        continuation,
        example,
        _unit(5, "Frame"),
    ]


@pytest.mark.parametrize("reverse", [False, True])
async def test_example_and_link_fit_without_moving_results_or_changing_the_pool(
    reverse: bool,
) -> None:
    rows = _rows()
    if reverse:
        rows[2:4] = reversed(rows[2:4])
    st = _state(1, 2)
    ordered = await _order(st, rows, _QUERY)
    assert st.result.pool == ordered == rows
    await _serve(st, ordered, _QUERY, 900)
    assert [u.unit_id for u in st.result.units] == [u.unit_id for u in rows]
    by_id = {u.unit_id: u for u in st.result.units}
    assert by_id["3"].body == next(u for u in rows if u.unit_id == "3").body
    excerpt = by_id["4"]
    assert excerpt.body == _EXAMPLE
    assert excerpt.granularity == "window"
    assert excerpt.end_line == by_id["3"].start_line - 1
    assert excerpt.start_line == excerpt.end_line + 1 - _EXAMPLE.count("\n")
    assert st.result.tokens_returned <= 900
    assert st.result.pool == rows
    assert next(u for u in rows if u.unit_id == "4").body.startswith("/**")
    await _serve(st, ordered, _QUERY, 0)
    assert st.result.units == rows


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("I use", "OtherWriter writer = stream. I use"),
        ("I configure", "I set writer.name().pad(). I configure"),
        ("strict(true)", "strict(1)"),
        ("strict(true)", "verbose(true)"),
        ("writer.strict", "other.strict"),
        ("writer.field", "other.field"),
        ("trim()", "pad()"),
        ("writer.encode", "other.encode"),
        ("encode", "decode"),
        ("what does", "which file contains"),
    ],
)
def test_example_requires_the_same_configuration_and_operation(old: str, new: str) -> None:
    rows = _rows()
    st = _state(1, 2)
    assert place_java_context(st, rows, _QUERY.replace(old, new), []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "case",
    [
        "gap",
        "prefix",
        "owner",
        "link",
        "example",
        "span",
        "literal",
        "comment",
        "markup",
        "source",
        "method",
    ],
)
def test_both_parts_must_belong_to_one_class_comment(case: str) -> None:
    rows = _rows()
    tail, head = rows[2:4]
    if case == "gap":
        tail.start_line += 1
        tail.end_line += 1
    elif case == "prefix":
        tail.body = tail.body.replace("/**", "/*")
    elif case == "owner":
        tail.body = tail.body.replace("class FrameWriter", "class Frame")
    elif case == "link":
        tail.body = tail.body.replace("#strict", "Frame#strict")
    elif case == "example":
        head.body = head.body.replace("new FrameWriter", "new Frame")
    elif case == "span":
        head.start_line += 1
    elif case == "comment":
        head.body = head.body.replace("sink.encode", "// sink.encode")
    elif case == "markup":
        head.body = head.body.replace("</li>", "")
    elif case == "source":
        rows[0].start_line += 1
    elif case == "method":
        rows[4] = _unit(5, "FrameWriter", "strict")
    else:
        head.body = head.body.replace('sink.encode( " b " )', 'log("sink.encode()")')
    st = _state(1, 2)
    assert place_java_context(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("method", ["encode", "field"])
def test_a_link_to_the_example_call_does_not_establish_a_separate_setting(method: str) -> None:
    rows = _rows()
    rows[2].body = rows[2].body.replace("strict(boolean)", f"{method}(String)")
    st = _state(1, 2)
    assert place_java_context(st, rows, _QUERY, []) is rows
    assert not st.body_group


async def test_both_passages_must_fit_beside_every_card() -> None:
    rows = _rows()
    st = _state(1, 2)
    ordered = await _order(st, rows, _QUERY)
    cards, cost = budget_units(rows, 0, bodies="none")
    await _serve(st, ordered, _QUERY, cost)
    assert st.result.units == budget_units(rows, cost)[0]
    await _serve(st, ordered, _QUERY, 900, bodies="none")
    assert st.result.units == cards
