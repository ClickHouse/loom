"""A class comment can document a call and its configuration in separate chunks."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.code.app.search.definitions import _definition_leg
from server.code.app.search.related_methods import place_java_context
from server.code.app.search.serve import _serve_page
from server.code.domain.extract.chunker import _ELIDE_DEFAULT, chunk_file, continuation_prefix
from server.code.domain.extract.lang_java import parse_java
from server.code.domain.units import CodeUnit, budget_units
from server.settings import settings
from tests.unit.test_code_java_context import _function
from tests.unit.test_code_java_documentation import _doc, _serve
from tests.unit.test_code_java_members import _REPO, _state, _unit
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


def _rows(owner: str = "FrameWriter") -> list[CodeUnit]:
    outline = _unit(1, owner)
    tail = (
        " * <p>Strict mode rejects empty keys.</p>\n"
        " * See {@link #strict(boolean)}.\n"
        " */\n"
        f"class {owner} {{\n"
    )
    start = outline.start_line - tail.count("\n") + 1
    continuation = _doc(3, owner, tail, start)
    continuation.body = continuation_prefix("//") + "/**\n" + tail
    head = (
        "/**\n"
        + " * Other fields preserve whitespace.\n" * 80
        + _EXAMPLE.replace("FrameWriter", owner)
    )
    example = _doc(4, owner, head, start - head.count("\n"))
    return [
        outline,
        _unit(2, owner, owner),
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
    ("old", "new"),
    [
        ("writer.strict(true)", "/* writer.strict(true) */"),
        ("writer.strict(true)", "// writer.strict(true)"),
        ("writer.field", "session. writer.field"),
        ("writer.field", "session.\nwriter.field"),
        ("writer.strict", "session. writer.strict"),
        ("writer.encode", "session. writer.encode"),
        ("writer.field", "/* writer.field"),
        ("For", "writer = new FrameWriter(); For"),
        ("For", "writer = another; For"),
        ("For", "I set `writer` = `new FrameWriter()`. For"),
        ("For", "I set `writer` = new FrameWriter(). For"),
    ],
)
async def test_an_inactive_or_different_receiver_keeps_the_ordinary_page(
    old: str, new: str
) -> None:
    rows = _rows()
    query = _QUERY.replace(old, new)
    if new == "/* writer.field":
        query = query.replace("asText()", "asText() */")
    st = _state(1, 2)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 815)
    assert not st.body_group
    assert st.result.units == budget_units(ordered, 815)[0]


@pytest.mark.parametrize(
    "question",
    [
        'After writer.field("date").trim(), what does other.decode(3) return?',
        'After writer.field("date").trim(), what does payload() return?',
        'I configure writer.field("date").trim(). For other.encode("a"), what does writer.field("a") return?',
        'I configure writer.field("date").trim(). For writer.encode("a"), what does other.decode(3) return?',
    ],
)
async def test_the_requested_action_must_be_separate_from_configuration(question: str) -> None:
    rows = _rows()
    rows[3].body = rows[3].body.replace(".asText()", "")
    query = "I use a FrameWriter with writer.strict(true). " + question
    st = _state(1, 2)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 815)
    assert not st.body_group
    assert st.result.units == budget_units(ordered, 815)[0]


@pytest.mark.parametrize(
    ("suffix", "other"),
    [
        (".pad(width())", ".truncate(width())"),
        ("", ".limit(max())"),
        (".pad(width())", ""),
        (" .pad(1)", ""),
        (". pad(1)", ". truncate(1)"),
        (".trim()", "\n * .strip()"),
        ("", "[0]"),
        ("::<String>encode", ""),
    ],
)
async def test_a_common_chain_prefix_cannot_replace_the_outline(suffix: str, other: str) -> None:
    rows = _rows()
    rows[3].body = rows[3].body.replace("asText();", f"asText(){other};")
    rows[3].start_line -= other.count("\n")
    query = _QUERY.replace("asText()", f"asText(){suffix}")
    st = _state(1, 2)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 820)
    assert not st.body_group
    assert st.result.units == budget_units(ordered, 820)[0]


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


@pytest.mark.parametrize(
    ("argument", "action"),
    [
        *((arg, "payload()") for arg in ("", "true", "1", '"a", "b"', "value()", '"text"')),
        ('"text"', "encode()"),
        ('"text"', "writer\n .encode()"),
        ('"text"', "writer. encode()"),
    ],
)
async def test_only_the_matching_overload_gets_the_example(argument: str, action: str) -> None:
    rows = _rows()
    rows[0].body = rows[0].body.replace(
        "    int field0;\n",
        "    /** Returns the cached frame without encoding it again. */\n"
        "    public String encode() {\n"
        + _ELIDE_DEFAULT
        + "    public String encode(String text) {\n",
    )
    query = _QUERY.replace('"  a  "', argument).replace("payload()", action)
    st = _state(1, 2)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 850)
    if argument == '"text"' and action == "payload()":
        assert st.result.units[3].body == _EXAMPLE
    else:
        assert not st.body_group
        assert "Returns the cached frame" in st.result.units[0].body
        assert st.result.units == budget_units(ordered, 850)[0]


@pytest.mark.parametrize(
    ("declaration", "matches"),
    [
        ("public String encode(String... text) {", True),
        ("public String encode(int... numbers) {", False),
        ("public String encode(String text) {", False),
        ("/** encode(String... text) */", False),
        ("public String encode(String... text) {\npublic String encode(String text) {", False),
    ],
)
def test_only_a_unique_varargs_declaration_allows_different_counts(
    declaration: str, matches: bool
) -> None:
    rows = _rows()
    rows[0].body = rows[0].body.replace("int field0;", declaration)
    st = _state(1, 2)
    st.java_methods["encode"] = (rows[0].path, rows[0].symbol + ".encode")
    place_java_context(st, rows, _QUERY.replace('"  a  "', '"key", "value"'), [])
    assert bool(st.body_group) is matches


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("varargs", [False, True])
def test_an_overload_outside_the_page_can_rule_out_the_example(hidden: bool, varargs: bool) -> None:
    rows = _rows()
    rows[0].body = rows[0].body.replace("int field0;", "public String encode(String... text) {")
    param = "String... text" if varargs else "String text"
    method = _function(
        6, "encode", f"public String encode({param}) {{ return render(text); }}", "FrameWriter"
    )
    if not hidden:
        rows.append(method)
    query = _QUERY.replace('"  a  "', '"key", "value"')
    st = _state(1, 2)
    st.java_methods["encode"] = (rows[0].path, rows[0].symbol + ".encode")
    place_java_context(st, rows, query, [method] if hidden else [])
    assert bool(st.body_group) is varargs


@pytest.mark.parametrize(
    ("argument", "kind", "other"),
    [("true", "boolean", "Boolean"), ("1", "int", "long"), ('"x"', "String", "Object")],
)
async def test_a_link_to_a_wider_setting_cannot_displace_the_exact_rule(
    argument: str, kind: str, other: str
) -> None:
    rows = _rows()
    rows[0].body = rows[0].body.replace(
        "    int field0;\n",
        f"    public void strict({kind} exact) {{\n"
        + _ELIDE_DEFAULT
        + f"    public void strict({other} wide) {{\n",
    )
    rows[2].body = rows[2].body.replace("strict(boolean)", f"strict({other})")
    query = _QUERY.replace("strict(true)", f"strict({argument})")
    st = _state(1, 2)
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 850)
    assert not st.body_group
    assert st.result.units == budget_units(ordered, 850)[0]


@pytest.mark.parametrize(
    ("inherits", "base", "matches"),
    [
        ("extends Encoder", "class Encoder { public String encode(String one) {} }", False),
        ("implements Encoder", "interface Encoder { default String encode(String one) {} }", False),
        ("implements Encoder", "interface Encoder extends More {}", False),
        ("implements Encoder", "interface Encoder { void reset(); }", True),
        ("implements Encoder", "", False),
    ],
)
async def test_a_varargs_example_checks_inherited_overloads(
    inherits: str, base: str, matches: bool
) -> None:
    rows = _rows()
    for row in (rows[0], rows[2]):
        row.body = row.body.replace("class FrameWriter {", f"class FrameWriter {inherits} {{")
    rows[0].body = rows[0].body.replace("int field0;", "public String encode(String... text) {")
    if base:
        parent = _unit(6, "Encoder")
        parent.body = base + "\n"
        parent.end_line = parent.start_line
        rows.append(parent)
    query = _QUERY.replace('"  a  "', '"key", "value"')
    st = _state(1, 2)
    st.java_methods["encode"] = (rows[0].path, rows[0].symbol + ".encode")
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 850)
    assert bool(st.body_group) is matches
    if not matches:
        assert inherits in st.result.units[0].body
        assert st.result.units == budget_units(ordered[:5], 850)[0]


@pytest.mark.parametrize("other", ["missing", "none", "annotation", "interface", "tail"])
async def test_only_the_index_can_rule_out_an_elided_fixed_overload(other: str) -> None:
    rows = _rows()
    signature = "    public String encode(String... args) { return args[0]; }\n"
    fixed = "    @Deprecated\n    public String encode(String key) { return key.trim(); }\n"
    parent = " implements Encoder" if other == "interface" else ""
    extra = fixed if other in {"annotation", "tail"} else ""
    source = f"class FrameWriter{parent} {{\n{signature}{extra}}}\n".encode()
    parsed = parse_java(rows[0].path, source)
    symbols = list(parsed.symbols)
    outline = next(c for c in chunk_file(parsed) if c.kind == "class_skeleton")
    assert outline.content.count("encode(") == 1
    rows[0].body = outline.content
    if other == "tail":
        rows[0].body = rows[0].body.partition("@Deprecated")[0]
    if other == "interface":
        interface = _unit(6, "Encoder")
        base = "interface Encoder {\n" + fixed.replace("public", "default") + "}\n"
        parsed_base = parse_java(interface.path, base.encode())
        symbols.extend(parsed_base.symbols)
        interface.body = next(
            c.content for c in chunk_file(parsed_base) if c.kind == "class_skeleton"
        )
        assert "encode(" not in interface.body
        rows.append(interface)
        rows[2].body = rows[2].body.replace(
            "class FrameWriter {", "class FrameWriter implements Encoder {"
        )
    query = _QUERY.replace('"  a  "', '"key", "value"')
    st = _state(1, 2)
    repo = AsyncMock()
    repo.symbols_named.return_value = [
        dict(name=s.name, qualified_name=s.qualified_name, kind=s.kind, path=s.path)
        for s in symbols
        if s.name == "encode" and other != "missing"
    ]
    repo.definition_chunks.return_value = []
    await _definition_leg(
        repo,
        "o",
        "n",
        "m",
        query=query,
        long_report=False,
        run=True,
        work={},
        path_prefix="",
        scope=None,
        java_methods=st.java_methods,
    )
    repo.symbols_named.assert_awaited_once()
    assert "encode" in repo.symbols_named.await_args.args[2]
    ordered = await _order(st, rows, query)
    await _serve(st, ordered, query, 750)
    assert bool(st.body_group) == (other == "none")
    if other != "none":
        assert st.result.units == budget_units(ordered[:5], 750)[0]


@pytest.mark.parametrize("top_k", [3, 5])
async def test_a_split_comment_keeps_file_decay_on_short_and_full_pages(
    monkeypatch: pytest.MonkeyPatch, top_k: int
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _rows("Writer")
    query = _QUERY.replace("FrameWriter", "Writer")
    ordinary = await _order(_state(1, 2), rows, query, k=top_k, plain=False)
    st = _state(1, 2)
    ordered = await _order(st, rows, query, k=top_k)
    assert [u.unit_id for u in ordinary] == list("12534")
    assert ordered == st.result.pool == ordinary
    await _serve_page(
        _REPO,
        "o",
        "ns",
        st,
        ordered,
        top_k=top_k,
        token_budget=850,
        bodies="auto",
        track_path="",
        embedder=None,
        question=query,
    )
    if top_k == 3:
        assert st.result.units == budget_units(ordinary[:top_k], 850)[0]
    else:
        assert st.result.units[3].body == rows[2].body
        assert st.result.units[4].body == _EXAMPLE.replace("FrameWriter", "Writer")
