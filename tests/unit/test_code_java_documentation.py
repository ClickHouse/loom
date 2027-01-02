"""Java questions can require a contract and an implementation on the same page."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from server.code.app.search.related_methods import place_java_context
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP, _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_java_context import _function
from tests.unit.test_code_java_members import _REPO, _state, _unit
from tests.unit.test_code_related_methods import _order

_LINKS = (
    "I reuse a TicketBatch and a ClaimRecord. "
    "What does batch.currentKey() return? What does record.readKey(batch) return?"
)
_MODE = (
    "I use TreeWalker with visitLeaves set to true. "
    "Which nodes are emitted and what comes back from getVisits()?"
)
_TYPED = (
    "I pass a RenderStyle to PageLayout.render. "
    "What does getText() return, or does rendering throw?"
)
_CALLS = (
    'I define a field with Column.named("owner").trim(true). I send it to RowSink. '
    'What values does readNames("owner") return? What does readPairs("owner") contain?'
)


def _doc(i: int, owner: str, body: str, start: int = 1) -> CodeUnit:
    return _unit(i, owner).model_copy(
        update={
            "kind": "other",
            "symbol": "",
            "start_line": start,
            "end_line": start + body.count("\n") - 1,
            "body": body,
        }
    )


def _links() -> list[CodeUnit]:
    return [
        _unit(1, "ClaimRecord"),
        _unit(2, "TicketBatch"),
        _unit(3, "TicketBatch", "TicketBatch"),
        _unit(4, "ClaimHandler"),
        _doc(
            5,
            "ClaimRecord",
            "/** A call to {@link #readKey(TicketBatch)} uses the saved key.\n"
            " * Reusing a batch changes {@link TicketBatch#currentKey()} only. */\n"
            "public class ClaimRecord {\n",
        ),
    ]


def _mode() -> list[CodeUnit]:
    return [
        _unit(1, "TreeWalker"),
        _unit(2, "TreeWalker", "TreeWalker"),
        _unit(3, "Node"),
        _function(4, "traverse", "void traverse() { walk(); }", "LegacyWalker"),
        _doc(
            5,
            "TreeWalker",
            "/** With {@link Traversal#ALL} include every child.\n"
            " * Use {@linkplain #visit(Node) the visitor} at each step. */\n"
            "public class TreeWalker {\n",
        ),
        _function(
            6,
            "walk",
            "void walk(final boolean visitLeaves) { "
            "walk(visitLeaves ? Traversal.ALL : Traversal.INNER); }",
            "TreeWalker",
        ),
        _function(
            7, "visit", "void visit(Node n) { if (mode == Traversal.ALL) emit(n); }", "TreeWalker"
        ),
    ]


def _typed() -> list[CodeUnit]:
    return [
        _unit(1, "PageLayout"),
        _function(
            2, "render", "void render(final RenderStyle style) { paint(style); }", "PageLayout"
        ),
        _function(3, "getText", "String getText() { return text; }", "Page"),
        _unit(4, "TextBox"),
        _unit(5, "Screen"),
        _doc(6, "PageLayout", "/** Paints a page.\n * @param style the default colors. */\n", 198),
        _function(7, "paint", "private void paint(RenderStyle arg) { draw(arg); }", "PageLayout"),
    ]


def _calls() -> list[CodeUnit]:
    return [
        _unit(1, "RowSink"),
        _function(2, "named", "static Column named() { return new Column(); }", "Column"),
        _unit(3, "RowSink", "RowSink"),
        _unit(4, "Column"),
        _doc(5, "Record", "/** A row. */\npublic class Record {\n"),
        _function(6, "readNames", "String[] readNames(String k) { return names(k); }", "Record"),
        _function(7, "readPairs", "Map readPairs(int index) { return map(index); }", "Record"),
        _doc(8, "Record", "/** Indexed.\n * @param index field. */\n", 698),
        _doc(
            9,
            "Record",
            "/** Unpaired values use the empty string.\n * @param key field name.\n"
            " * @return pairs. */\n",
            997,
        ),
        _function(
            10,
            "readPairs",
            "Map readPairs(final String key) { return map(key); }",
            "Record",
        ),
    ]


@pytest.mark.parametrize(
    ("example", "question", "pins", "first", "bodies"),
    [
        (_links, _LINKS, (2, 3), "12345", "25"),
        (_mode, _MODE, (1, 2), "12675", "675"),
        (_typed, _TYPED, (2, 3), "12367", "2367"),
        (_calls, _CALLS, (2, 3), "12349", "49"),
    ],
)
async def test_linked_sources_fit_beside_the_resolved_cards_on_every_page(
    example: Callable[[], list[CodeUnit]],
    question: str,
    pins: tuple[int, ...],
    first: str,
    bodies: str,
) -> None:
    rows = example()
    rows.extend(_unit(i, f"Peer{i}") for i in range(11, 11 + _POOL_KEEP))
    st = _state(*pins)
    ordered = await _order(st, rows, question)
    assert [u.unit_id for u in ordered[:5]] == list(first)
    assert st.body_group == tuple(bodies)
    assert [u.score for u in ordered[:5]] == [u.score for u in rows[:5]]
    assert await _order(_state(*pins), rows, question, k=1) == ordered
    assert await _order(_state(*pins), rows, question, k=_POOL_KEEP) == ordered
    assert st.result.pool == ordered[:_POOL_KEEP]
    cards, _ = budget_units(ordered[:5], 0, bodies="none")
    cap = sum(
        estimate_unit_tokens(u if u.unit_id in bodies else c)
        for u, c in zip(ordered[:5], cards, strict=True)
    )
    await _serve_page(
        _REPO,
        "o",
        "ns",
        st,
        ordered,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=question,
    )
    assert st.result.tokens_returned <= cap
    assert all(u.body for u in st.result.units if u.unit_id in bodies)


def test_unnamed_class_does_not_displace_a_result() -> None:
    rows = _calls()
    other = rows.pop()
    query = _CALLS.replace(" I send it to RowSink.", "")
    assert place_java_context(_state(2, 3), rows, query, [other]) is rows


@pytest.mark.parametrize("gap", [False, True])
async def test_resolved_class_may_span_several_consecutive_outlines(gap: bool) -> None:
    rows = _calls()
    first = rows[0]
    second = first.model_copy(
        update={
            "unit_id": "11",
            "start_line": first.end_line + 1 + int(gap),
            "end_line": first.end_line + 4,
            "body": continuation_prefix("//") + "int count;\n",
        }
    )
    rows[0] = second.model_copy(
        update={
            "unit_id": "12",
            "start_line": second.end_line + 1,
            "end_line": second.end_line + 4,
        }
    )
    rows.extend([second, first])
    rows.extend(_unit(i, f"Peer{i}") for i in range(13, 13 + _POOL_KEEP))
    st = _state(1, 2, 3)
    ordered = await _order(st, rows, _CALLS)
    assert ordered[0] is rows[0]
    assert st.body_group == (() if gap else ("4", "9"))


def _large_mode() -> list[CodeUnit]:
    rows = _mode()
    rows[4] = _doc(
        5,
        "TreeWalker",
        "/** Walk a tree.\n * <p>Use {@link Traversal#ALL} to include all nodes.</p>\n"
        " * <p>The {@linkplain #visit(Node) visitor} runs for each node.\n"
        " * Child nodes come first.</p>\n"
        + " * Further examples of calls.\n" * 120
        + " */\npublic class TreeWalker {\n",
        23,
    )
    return rows


async def _serve(
    st: _SearchState, ordered: list[CodeUnit], query: str, budget: int, *, bodies: str = "auto"
) -> None:
    await _serve_page(
        _REPO,
        "o",
        "ns",
        st,
        ordered,
        top_k=5,
        token_budget=budget,
        bodies=bodies,
        track_path="",
        embedder=None,
        question=query,
    )


@pytest.mark.parametrize(
    "call",
    [
        'walk("leaf")',
        "walk()",
        "walk(1234)",
        "walk(false)",
        "walk(true) and walk(false)",
        "visit()",
        'visit("leaf")',
    ],
)
async def test_incompatible_policy_call_keeps_the_original_outline(call: str) -> None:
    rows = _mode()
    rows[0].body = rows[0].body.replace("int field0;", "String walk(String key);")
    rows.append(_function(8, "walk", "String walk(String key) { return key; }", "TreeWalker"))
    rows.extend(_unit(i, f"Peer{i}") for i in range(11, 11 + _POOL_KEEP))
    query = f"I use TreeWalker with visitLeaves set to true. What does {call} return?"
    st = _state(1, 2)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 807)
    assert [u.unit_id for u in ordered[:5]] == list("12345")
    assert not st.body_group
    assert "String walk(String key)" in st.result.units[0].body
    assert st.result.tokens_returned <= 807


@pytest.mark.parametrize(
    "setup",
    [
        "I call walk(false).",
        "I call walker.walk(false).",
        "I call walk(true), then walker.walk(false).",
        "I call walker.walk(false), then walk(true).",
        "I call walk(true). I also call walk(false).",
        'I call walk("leaf").',
        "I call walker.visit().",
        'I call visit("leaf").',
        'I call visit(node), then walker.visit("leaf").',
        "String node = key. I call walker.visit(node).",
        "int node; I call visit(node).",
        "var node = 1. I call visit(node).",
    ],
)
async def test_policy_checks_calls_before_the_question(setup: str) -> None:
    rows = _mode()
    rows[3] = _function(
        4, "emitInner", "void emitInner() { if (mode == Traversal.INNER) emit(); }", "TreeWalker"
    )
    query = _MODE.replace("Which nodes", f"{setup} Which nodes")
    st = _state(1, 2)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 807)
    assert [u.unit_id for u in ordered[:5]] == list("12345")
    assert not st.body_group
    assert st.result.units[3].body == rows[3].body
    assert st.result.tokens_returned <= 807


@pytest.mark.parametrize(
    "setup",
    [
        "I call walk(true).",
        "I call walker.walk(visitLeaves).",
        "I call walk(true), then walker.walk(true).",
        "I call walk(true), then visit(node).",
        'I pass the text "walk(false)" to a logger.',
    ],
)
def test_policy_setup_does_not_change_the_subject(setup: str) -> None:
    st = _state(1, 2)
    query = _MODE.replace("Which nodes", f"{setup} Which nodes")
    place_java_context(st, _mode(), query, [])
    assert st.body_group == ("6", "7", "5")
    assert st.group_question == _MODE.split(". ", 1)[1]


@pytest.mark.parametrize(
    ("call", "matches"),
    [
        ("walk(false, true)", True),
        ("walk(true, false)", False),
        ("walk(false, visitLeaves)", True),
        ("walk(false, otherFlag)", False),
        ("visit(node)", True),
        ("getVisits()", True),
    ],
)
def test_policy_call_checks_the_configured_argument_position(call: str, matches: bool) -> None:
    rows = _mode()
    rows[5].body = rows[5].body.replace("final boolean", "boolean verbose, final boolean")
    st = _state(1, 2)
    place_java_context(st, rows, _MODE.replace("getVisits()", call), [])
    assert bool(st.body_group) is matches


@pytest.mark.parametrize(("value", "matches"), [("true", False), ("false", True)])
def test_explicit_call_must_also_agree_with_a_disabled_flag(value: str, matches: bool) -> None:
    rows = _mode()
    rows[4].body = rows[4].body.replace("Traversal#ALL", "Traversal#INNER")
    rows[6].body = rows[6].body.replace("Traversal.ALL", "Traversal.INNER")
    st = _state(1, 2)
    query = _MODE.replace("true", "false").replace("getVisits()", f"walk({value})")
    place_java_context(st, rows, query, [])
    assert bool(st.body_group) is matches


async def test_linked_comment_excerpt_uses_physical_lines_and_leaves_cursor_intact() -> None:
    rows = _large_mode()
    st = _state(1, 2)
    ordered = await _order(st, rows, _MODE)
    await _serve(st, ordered, _MODE, 700)
    assert [u.unit_id for u in st.result.units] == ["1", "2", "6", "7", "5"]
    assert st.result.tokens_returned <= 700
    excerpt = st.result.units[4]
    assert excerpt.granularity == "window"
    assert (excerpt.start_line, excerpt.end_line) == (23, 26)
    assert excerpt.body == "".join(rows[4].body.splitlines(keepends=True)[:4])
    assert st.result.pool[4].body == rows[4].body
    assert st.result.pool[4].granularity == "unit"
    assert all(u.body for u in st.result.units[2:])
    await _serve(st, ordered, _MODE, 0)
    assert st.result.units[4].body == rows[4].body
    await _serve(st, ordered, _MODE, 700, bodies="none")
    assert not any(u.body for u in st.result.units)
    st.result.page_offset = 2
    await _serve(st, ordered, _MODE, 700)
    assert [u.unit_id for u in st.result.units] == ["6", "7", "5"]
    assert all(u.granularity != "window" for u in st.result.units)


async def test_later_policy_link_remains_in_the_physical_window() -> None:
    rows = _large_mode()
    lines = rows[4].body.splitlines()
    lines[1:4] = [lines[2], lines[3], lines[1]]
    rows[4].body = "\r\n".join([*lines, ""])
    st = _state(1, 2)
    ordered = await _order(st, rows, _MODE)
    await _serve(st, ordered, _MODE, 700)
    excerpt = st.result.units[4]
    assert (excerpt.start_line, excerpt.end_line) == (23, 26)
    assert excerpt.body == "\r\n".join([*lines[:4], ""])
    assert st.result.tokens_returned <= 700


@pytest.mark.parametrize("case", ["prefix", "span", "boundary", "other"])
async def test_unverified_window_keeps_the_original_cards(case: str) -> None:
    rows = _large_mode()
    st = _state(1, 2)
    ordered = await _order(st, rows, _MODE)
    doc = ordered[4]
    if case == "prefix":
        doc.body = "/** Generated prefix. */\n" + doc.body
    elif case == "span":
        doc.end_line -= 1
    elif case == "boundary":
        doc.body = doc.body.replace("</p>", "")
    else:
        ordered[3].path = "other/TreeWalker.java"
    await _serve(st, ordered, _MODE, 700)
    assert st.result.tokens_returned <= 700
    assert len(st.result.units) == 5
    assert st.result.units[4].elided


async def test_repeated_outline_markers_can_shrink_without_omitting_source() -> None:
    from server.code.domain.extract.chunker import _ELIDE_DEFAULT

    rows = _calls()
    other = rows.pop()
    physical = [f"    int compute{i}() {{\n" for i in range(38)]
    rows[3] = rows[3].model_copy(
        update={"body": "class Column {\n" + "".join(line + _ELIDE_DEFAULT for line in physical)}
    )
    st = _state(2, 3)
    ordered = place_java_context(st, rows, _CALLS, [other])
    await _serve(st, ordered, _CALLS, 850)
    shown = st.result.units[3]
    assert shown.body.count(_ELIDE_DEFAULT) == 1
    assert shown.kind == "class_skeleton"
    assert shown.pointer == rows[3].pointer
    assert all(line in shown.body for line in physical)
    assert shown.body.count("# …") == len(physical)
    assert st.result.units[4].body == rows[8].body
    assert st.result.tokens_returned <= 850
    assert ordered[3].body.count(_ELIDE_DEFAULT) == len(physical)


@pytest.mark.parametrize(
    ("example", "query", "pins", "index", "before", "after"),
    [
        (_links, _LINKS, (2, 3), 4, "class ClaimRecord", "class Unrelated"),
        (_links, _LINKS, (2, 3), 4, "TicketBatch#", "OtherBatch#"),
        (_links, _LINKS, (2, 3), 4, "#readKey", "#writeKey"),
        (_mode, _MODE, (1, 2), 5, "visitLeaves ?", "!visitLeaves ?"),
        (_mode, _MODE, (1, 2), 5, "visitLeaves ?", "other.visitLeaves ?"),
        (_mode, _MODE, (1, 2), 5, "{ walk(", "{ visitLeaves = true; walk("),
        (_mode, _MODE, (1, 2), 6, "visit(Node n)", "visit(int n)"),
        (_mode, _MODE, (1, 2), 6, "Traversal.ALL", "Traversal.INNER"),
        (_mode, _MODE, (1, 2), 4, "#visit(Node)", "#visit(String)"),
        (_typed, _TYPED, (2, 3), 1, "paint(style)", "other.paint(style)"),
        (_typed, _TYPED, (2, 3), 1, "paint(style)", "style = other; paint(style)"),
        (_typed, _TYPED, (2, 3), 1, "paint(style)", 'log("paint(style)")'),
        (_typed, _TYPED, (2, 3), 5, "@param style", "@param other"),
        (_typed, _TYPED, (2, 3), 6, "RenderStyle arg", "String arg"),
        (_typed, _TYPED, (2, 3), 6, "private", "public"),
        (_calls, _CALLS, (2, 3), 9, "String key", "Integer key"),
        (_calls, _CALLS, (2, 3), 8, "@param key", "@param other"),
        (_calls, _CALLS, (2, 3), 4, "class Record", "class Column"),
    ],
)
def test_only_the_documented_declaration_supports_the_group(
    example: Callable[[], list[CodeUnit]],
    query: str,
    pins: tuple[int, ...],
    index: int,
    before: str,
    after: str,
) -> None:
    rows = example()
    assert before in rows[index].body
    rows[index].body = rows[index].body.replace(before, after)
    duplicates = [rows.pop()] if example is _calls else []
    assert place_java_context(_state(*pins), rows, query, duplicates) is rows


@pytest.mark.parametrize(
    "query",
    [
        _TYPED + " Where is PageLayout defined?",
        _TYPED + " Which function calls render?",
        _TYPED + " Show me the source files?",
        _TYPED + " Which tests cover it?",
        _TYPED.replace("getText()", "other.getText()"),
        _TYPED.replace("PageLayout.render", "PageLayout.render(1)"),
        _TYPED.replace("getText()", "different()"),
        "I call render(1). " + _TYPED,
        "int style = 1. I call render(style). " + _TYPED,
    ],
)
def test_a_different_subject_or_source_request_preserves_the_order(query: str) -> None:
    rows = _typed()
    assert place_java_context(_state(2, 3), rows, query, []) is rows


@pytest.mark.parametrize("overload", [False, True])
async def test_a_compatible_overload_cannot_validate_a_different_pin(overload: bool) -> None:
    rows = _typed()
    query = _TYPED.replace("getText()", "getText(1)")
    if overload:
        other = _function(8, "getText", "String getText(int i) { return text[i]; }", "Page")
        assert place_java_context(_state(2, 3), rows, query, [other]) is rows
        rows.append(other)
    st = _state(2, 3)
    ordered = await _order(st, rows, query)
    assert not st.body_group
    assert [u.unit_id for u in ordered[:5]] == list("12345")


@pytest.mark.parametrize(
    ("called", "allowed"),
    [
        ("render(style) and getText()", True),
        ("render() and getText()", False),
        ("render(style) and getText(1)", False),
        ("getText() and getText(1)", False),
        ("getText(1) and getText()", False),
    ],
)
def test_each_requested_call_must_accept_its_arguments(called: str, allowed: bool) -> None:
    st = _state(2, 3)
    place_java_context(st, _typed(), _TYPED.replace("getText()", called), [])
    assert bool(st.body_group) is allowed


def test_wrong_literal_type_keeps_the_outline_with_the_requested_signature() -> None:
    rows = _typed()
    rows[2] = _function(3, "getText", "String getText(char id) { return text[id]; }", "Page")
    rows[4] = _unit(5, "Page")
    rows[4].body = "class Page {\n    String getText(String id) {\n}\n"
    other = _function(8, "getText", "String getText(String id) { return lookup(id); }", "Page")
    query = _TYPED.replace("getText()", 'getText("title")')
    assert place_java_context(_state(2, 3), rows, query, [other]) is rows


@pytest.mark.parametrize(
    "setup",
    [
        "int id = 1.",
        "final int id = 2.",
        "Integer id = source.",
        "String id = name. int id = 1.",
        "var id = new Token().",
        "var id = 1.",
        "I call getText(1). String id = name.",
    ],
)
async def test_variable_argument_cannot_promote_the_wrong_pinned_overload(setup: str) -> None:
    rows = _typed()
    rows[2] = _function(3, "getText", "String getText(String id) { return lookup(id); }", "Page")
    rows[4] = _unit(5, "Page")
    rows[4].body = "class Page {\n    String getText(int id) {\n}\n"
    rows.append(_function(8, "getText", "String getText(int id) { return text[id]; }", "Page"))
    rows.extend(_unit(i, f"Peer{i}") for i in range(11, 11 + _POOL_KEEP))
    query = setup + " " + _TYPED.replace("getText()", "getText(id)")
    st = _state(2, 3)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 807)
    assert [u.unit_id for u in ordered[:5]] == list("12345")
    assert not st.body_group
    assert "String getText(int id)" in st.result.units[4].body
    assert st.result.tokens_returned <= 807


def test_declared_argument_matching_the_pin_keeps_the_verified_group() -> None:
    rows = _typed()
    rows[2] = _function(3, "getText", "String getText(String id) { return lookup(id); }", "Page")
    query = "String id = source. " + _TYPED.replace("getText()", "getText(id)")
    st = _state(2, 3)
    place_java_context(st, rows, query, [])
    assert st.body_group == ("2", "3", "6", "7")


@pytest.mark.parametrize(
    ("pinned", "alternative", "argument", "setup"),
    [
        ("long", "int", "1", ""),
        ("Integer", "int", "1", ""),
        ("Object", "boolean", "true", ""),
        ("Object", "String", '"name"', ""),
        ("String", "Object", "id", "String id = source. "),
        ("int", "Number", "id", "int id = 1. "),
        ("String", "Object", "id", ""),
    ],
)
async def test_compatible_overloads_keep_the_original_page(
    pinned: str, alternative: str, argument: str, setup: str
) -> None:
    rows = _typed()
    rows[2] = _function(3, "getText", f"String getText({pinned} id) {{ return text; }}", "Page")
    signature = f"String getText({alternative} id)"
    rows[4] = _unit(5, "Page")
    rows[4].body = "class Page {\n    " + signature + " {\n}\n"
    rows.append(_function(8, "getText", signature + " { return text; }", "Page"))
    rows.extend(_unit(i, f"Peer{i}") for i in range(11, 11 + _POOL_KEEP))
    query = setup + _TYPED.replace("getText()", f"getText({argument})")
    st = _state(2, 3)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 807)
    assert [u.unit_id for u in ordered[:5]] == list("12345")
    assert not st.body_group
    assert signature in st.result.units[4].body
    assert st.result.tokens_returned <= 807


@pytest.mark.parametrize("location", ["late", "duplicate", "outline", "split_outline"])
def test_any_retained_overload_can_make_a_pin_ambiguous(location: str) -> None:
    rows = _typed()
    rows[2] = _function(3, "getText", "String getText(Object id) { return text; }", "Page")
    other = _function(8, "getText", "String getText(boolean id) { return text; }", "Page")
    duplicates = []
    if location == "late":
        rows.extend(_unit(i, f"Peer{i}") for i in range(11, 11 + _POOL_KEEP))
        rows.append(other)
    elif location == "duplicate":
        duplicates.append(other)
    else:
        outline = _unit(5, "Page")
        outline.body = "class Page {\n    String getText(\n        final boolean active) {\n}\n"
        if location == "outline":
            rows[4] = outline
        else:
            outline.body = continuation_prefix("//") + "class Page {\n" + outline.body
            duplicates.append(outline)
    query = _TYPED.replace("getText()", "getText(true)")
    assert place_java_context(_state(2, 3), rows, query, duplicates) is rows


def test_disjoint_literal_overload_and_same_outline_keep_a_verified_call() -> None:
    rows = _typed()
    rows[2] = _function(3, "getText", "String getText(String id) { return text; }", "Page")
    rows[4] = _unit(5, "Page")
    rows[4].body = (
        "class Page {\n   String getText(final java.lang.String key) {\n"
        "    /** See getText(Object id). */\n    String getText(int id) {\n}\n"
    )
    other = _function(8, "getText", "String getText(int id) { return text; }", "Page")
    st = _state(2, 3)
    place_java_context(st, rows, _TYPED.replace("getText()", 'getText("name")'), [other])
    assert st.body_group == ("2", "3", "6", "7")


@pytest.mark.parametrize(
    "param,selected",
    [
        ("String id, Supplier<String> fallback", True),
        ("String id, Supplier<String>... fallbacks", False),
        ("Supplier<String> fallback", False),
        ("Map<String, String> fallback", False),
    ],
)
def test_a_generic_parameter_can_rule_out_another_arity(param: str, selected: bool) -> None:
    rows = _typed()
    rows[2] = _function(3, "getText", "String getText(String id) { return text; }", "Page")
    other = _function(8, "getText", "String getText(" + param + ") { return text; }", "Page")
    st = _state(2, 3)
    place_java_context(st, rows, _TYPED.replace("getText()", 'getText("name")'), [other])
    assert bool(st.body_group) is selected


@pytest.mark.parametrize(
    "query",
    [
        _LINKS.replace("batch.currentKey", "record.currentKey"),
        _LINKS.replace("record.readKey", "batch.readKey"),
        "The batch has type OtherBatch. " + _LINKS,
        _LINKS.replace("batch.currentKey()", "currentKey()"),
    ],
)
def test_cross_class_references_must_match_each_receiver(query: str) -> None:
    rows = _links()
    assert place_java_context(_state(2, 3), rows, query, []) is rows


def test_a_matching_constructor_can_confirm_the_receiver() -> None:
    st = _state(2, 3)
    place_java_context(st, _links(), "var batch = new TicketBatch(). " + _LINKS, [])
    assert st.body_group == ("2", "5")


@pytest.mark.parametrize(
    "query",
    [
        "OtherQueue batch = source. " + _LINKS,
        "OtherQueue<Ticket> batch = source. " + _LINKS,
        "OtherQueue<List<Ticket>> batch = source. " + _LINKS,
        "OtherQueue record = source. " + _LINKS,
        "var batch = new OtherQueue(). " + _LINKS,
        "var batch = new pkg.OtherQueue<Ticket>(). " + _LINKS,
        "batch = new OtherQueue<>(); " + _LINKS,
        "var record = new OtherQueue(). " + _LINKS,
        "TicketBatch[] batch = source. " + _LINKS,
        "int batch = 1. " + _LINKS,
        _LINKS.replace("readKey(batch)", "readKey()"),
        _LINKS.replace("readKey(batch)", "readKey(batch, record)"),
        _LINKS.replace("readKey(batch)", "readKey(record)"),
        _LINKS.replace("readKey(batch)", 'readKey("batch")'),
        _LINKS.replace("currentKey()", "currentKey(batch)"),
        "OtherQueue key = source. " + _LINKS.replace("readKey(batch)", "readKey(key)"),
        _LINKS + " What does readKey() return?",
        _LINKS + ' What does readKey("a") return?',
        _LINKS + " What does currentKey() return?",
        "What does readKey(batch) return? " + _LINKS,
    ],
)
async def test_uncertain_link_keeps_the_leading_outline_under_budget(query: str) -> None:
    rows = _links()
    st = _state(2, 3)
    ordered = place_java_context(st, rows, query, [])
    await _serve(st, ordered, query, 824)
    assert [u.unit_id for u in st.result.units if u.body] == ["1", "3", "5"]
    assert not st.body_group
    assert ordered is rows


@pytest.mark.parametrize(
    "target",
    [
        "#readKey",
        "#readKey(OtherQueue)",
        "#readKey(TicketBatch, int)",
        "#readKey(TicketBatch)} or {@link #readKey(String)",
        "#readKey(TicketBatch)} or {@link #readKey",
    ],
)
def test_cross_class_link_requires_one_compatible_signature(target: str) -> None:
    rows = _links()
    rows[4].body = rows[4].body.replace("#readKey(TicketBatch)", target)
    assert place_java_context(_state(2, 3), rows, _LINKS, []) is rows


@pytest.mark.parametrize("case", ["match", "missing", "duplicate", "wrong", "unlinked", "single"])
def test_separately_documented_overload_requires_one_matching_declaration(case: str) -> None:
    rows = _links()
    rows[4].body = rows[4].body.replace("#readKey(TicketBatch)", "#readKey(String name)")
    if case != "unlinked":
        rows[4].body = rows[4].body.replace("a batch", "{@link TicketBatch} overloads")
    arg = "OtherQueue" if case == "wrong" else "TicketBatch"
    target = _function(6, "readKey", f"int readKey(final {arg} x) {{ return 1; }}", "ClaimRecord")
    if case != "missing":
        rows.append(target)
    duplicates = [target.model_copy(update={"unit_id": "7"})] if case == "duplicate" else []
    query = "TicketBatch<Ticket> batch = source. " + _LINKS
    if case == "single":
        query = query.replace("What does batch.currentKey() return? ", "")
    st = _state(2, 3)
    place_java_context(st, rows, query, duplicates)
    assert st.body_group == (("2", "5") if case == "match" else ())


@pytest.mark.parametrize("gap", [False, True])
def test_split_comment_requires_the_adjacent_continuation(gap: bool) -> None:
    rows = _mode()
    doc = rows[4]
    head, tail = doc.body.split(" */", 1)
    doc.body = head + "\n"
    doc.end_line -= 1
    following = _doc(8, "TreeWalker", " */" + tail, doc.end_line + 1 + int(gap))
    following.body = continuation_prefix("//") + head.splitlines()[0] + "\n" + following.body
    rows.append(following)
    st = _state(1, 2)
    place_java_context(st, rows, _MODE, [])
    assert bool(st.body_group) is not gap


@pytest.mark.parametrize("case", ["truncated", "gap", "duplicate", "package", "namespace"])
def test_incomplete_or_ambiguous_evidence_keeps_the_page(case: str) -> None:
    rows = _typed()
    duplicates = []
    if case == "truncated":
        rows[5].end_line += 1
    elif case == "gap":
        rows[5].start_line -= 1
        rows[5].end_line -= 1
    elif case == "duplicate":
        duplicates.append(_function(8, "paint", "private void paint(String x) {}", "PageLayout"))
    elif case == "package":
        rows.append(_unit(8, "PageLayout").model_copy(update={"path": "other/PageLayout.java"}))
    else:
        duplicates.append(_unit(8, "Peer").model_copy(update={"namespace": "other"}))
    assert place_java_context(_state(2, 3), rows, _TYPED, duplicates) is rows


async def test_deadline_or_an_insufficient_budget_keeps_the_original_cards() -> None:
    rows = _large_mode()
    st = _state(1, 2)
    ordered = await _order(st, rows, _MODE)
    await _serve(st, ordered, _MODE, 100)
    assert st.result.tokens_returned <= 100
    assert all(u.granularity != "window" for u in st.result.units)
    st.result.budget = Budget(0)
    await _serve(st, ordered, _MODE, 700)
    assert len(st.result.units) == 5
    assert st.result.units[4].elided


@pytest.mark.parametrize("prefix", ["/*", 'String text = """', r"\u002f"])
def test_marker_inside_an_uncertain_source_region_is_not_shortened(prefix: str) -> None:
    from server.code.app.search.java_documentation import _short_outline
    from server.code.domain.extract.chunker import _ELIDE_DEFAULT

    u = _unit(1, "Recorder")
    u.body = "class Recorder {\n" + _ELIDE_DEFAULT + prefix + "\n" + _ELIDE_DEFAULT
    assert _short_outline(u) is None
