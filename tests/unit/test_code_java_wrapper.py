"""A second call on a returned Java value can run a nested override."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app.search.definitions import _SYMBOLS_PER_NAME, _definition_leg
from server.code.app.search.java_wrapper import select_java_wrapper, wrapper_request
from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_java import parse_java
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_java_members import _state
from tests.unit.test_code_related_methods import _order

_SETUP = "I have an InputKey. My source counts every call to load. I set ready = source.buffered()."
_QUESTIONS = (
    "Does ready.buffered() return the same object? "
    "After advance(), what happens when I call ready.load(item)?"
)
_QUERY = f"{_SETUP} {_QUESTIONS}"
_OWNER = "pkg.Source::Source"
_FACTORY = (
    "public final Source<T> buffered() {\n"
    "  if (!(this instanceof Source.Buffered)) {\n"
    "    return new Buffered();\n"
    "  }\n"
    "  return this;\n"
    "}\n"
)
_OVERRIDE = (
    "@Override\n"
    "public T load(InputKey key) throws IOException {\n"
    "  if (key.isEmpty()) { return null; }\n"
    "  return Source.this.load(key);\n"
    "}\n"
)


def _rows() -> list[CodeUnit]:
    def row(
        i: int,
        name: str,
        code: str,
        line: int,
        *,
        end: int = 0,
        kind: str = "function",
        owner: str = "Source",
    ) -> CodeUnit:
        return CodeUnit(
            unit_id=str(i),
            path=f"pkg/{owner}.java",
            kind=kind,
            symbol=f"pkg.{owner}::{owner}{name}" if kind != "other" else "",
            start_line=line,
            end_line=end or line + code.count("\n") - 1,
            body=code,
            via="both" if i < 5 else "vector",
            vector_rank=1 if i == 5 else i + 2,
            score=1 / (i + 1),
        )

    return [
        row(0, "", "class Library {}\n", 1, kind="class_skeleton", owner="Library"),
        row(1, "", "class InputKey {}\n", 1, kind="class_skeleton", owner="InputKey"),
        row(2, ".InputKey", "public InputKey() {}\n", 2, owner="InputKey"),
        row(3, "", "/** A buffered view of the source. */\n", 9, kind="other"),
        row(4, ".Entry.load", "public T load(InputKey key) { return null; }\n", 9, owner="Cache"),
        row(5, ".Buffered.load", _OVERRIDE, 21),
        row(6, "", "public abstract class Source<T> {\n}\n", 4, end=29, kind="class_skeleton"),
        row(7, ".buffered", _FACTORY, 10),
        row(
            8,
            ".Buffered",
            "private final class Buffered extends Source<T> {\n}\n",
            19,
            end=28,
            kind="class_skeleton",
        ),
    ]


def test_repeated_factory_and_override_belong_to_the_assigned_value() -> None:
    rows = _rows()
    assert select_java_wrapper(rows, _QUERY, []) == (7, 5)
    assert wrapper_request(_QUERY) == _QUESTIONS
    assert rows == _rows()


def _base_load(rows: list[CodeUnit], text: str) -> CodeUnit:
    return rows[5].model_copy(
        update=dict(
            symbol=f"{_OWNER}.load",
            unit_id="4",
            start_line=16,
            end_line=16,
            body=text + "\n",
            via="both",
        )
    )


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "public T load(int code) { return null; }",
        "public abstract T load(int code);",
        "public abstract T load(InputKey item, int code);",
    ],
)
async def test_an_inherited_overload_keeps_its_rank(text: str, hidden: bool) -> None:
    rows = _rows()
    base = _base_load(rows, text)
    query = _QUERY.replace("ready.load(item)", "ready.load(index)")
    if not hidden:
        rows[4] = base
    st = _state(1, 2)
    assert await place_related(st, rows, query, [base] if hidden else []) is rows
    assert not st.body_group and not st.group_question
    if not hidden:
        assert (await _order(st, rows, query))[:5] == rows[:5]


def test_matching_abstract_signature_is_not_an_overload() -> None:
    rows = _rows()
    base = _base_load(rows, "public abstract T load(InputKey item) throws IOException;")
    rows[6].body = rows[6].body.replace("{", "{\n" + base.body)
    assert select_java_wrapper(rows, _QUERY, []) == (7, 5)
    rows[6].body = rows[6].body.replace("InputKey", "OtherKey")
    assert not select_java_wrapper(rows, _QUERY, [])
    rows[6].body = rows[6].body.replace("OtherKey", "InputKey")
    rows.append(base)
    assert select_java_wrapper(rows, _QUERY, []) == (7, 5)
    extra = base.model_copy(update=dict(symbol=f"{base.symbol}#2", unit_id="10"))
    assert not select_java_wrapper(rows, _QUERY, [extra])


@pytest.mark.parametrize("parent", ["extends Base<T>", "implements Loader<T>"])
@pytest.mark.parametrize("declared", [False, True])
async def test_superclass_or_interface_can_supply_another_overload(
    parent: str, declared: bool
) -> None:
    rows = _rows()
    rows[6].body = rows[6].body.replace("Source<T>", f"Source<T> {parent}")
    if declared:
        rows.append(_base_load(rows, "public abstract T load(InputKey item);"))
        rows[-1].unit_id = "9"
    owner = "Base" if parent.startswith("extends") else "Loader"
    rows[4].path = f"pkg/{owner}.java"
    rows[4].symbol = f"pkg.{owner}::{owner}.load"
    rows[4].body = "public T load(int code) { return null; }\n"
    query = _QUERY.replace("ready.load(item)", "ready.load(index)")
    state = _state(1, 2)
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize("index", [6, 8])
async def test_an_outline_can_be_the_only_hit_for_a_competing_overload(
    index: int, declared: bool
) -> None:
    rows = _rows()
    base = "public abstract T load(InputKey item);"
    if declared:
        rows.append(_base_load(rows, base))
        rows[-1].unit_id = "9"
    rows[6].body = rows[6].body.replace("{", "{\n    " + base)
    rows[index].body = rows[index].body.replace(
        "{", "{\n    public T load(int code) {\n    # body elided"
    )
    rows[4], rows[index] = rows[index], rows[4]
    query = _QUERY.replace("ready.load(item)", "ready.load(index)")
    state = _state(1, 2)
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("extra", ["", "@Deprecated\n public T load(int number) { return null; }"])
async def test_an_annotation_can_hide_the_entire_signature_in_a_java_outline(extra: str) -> None:
    source = (
        "public abstract class Source<T> {\n"
        " public abstract T load(InputKey item) throws IOException;\n"
        f" {extra}\n"
        " /** A buffered view of the source. */\n"
        " public final Source<T> buffered() { return new Buffered(); }\n"
        " private final class Buffered extends Source<T> {\n"
        "  @Override\n"
        "  public T load(InputKey item) throws IOException { return Source.this.load(item); }\n"
        " }\n}\n"
    )
    rows = _rows()
    rows.append(_base_load(rows, ""))
    rows[-1].unit_id = "9"
    chunks = chunk_file(parse_java(rows[5].path, source.encode()))
    for unit in rows[5:]:
        chunk = next(c for c in chunks if c.scope == unit.symbol)
        unit.start_line, unit.end_line, unit.body = chunk.start_line, chunk.end_line, chunk.content
    assert "load(int" not in rows[6].body
    rows[3].start_line = rows[3].end_line = rows[7].start_line - 1
    assert ("@Deprecated" in rows[6].body) == bool(extra)
    for argument in ("1", "item"):
        query = _QUERY.replace("ready.load(item)", f"ready.load({argument})")
        st = _state(1, 2)
        order = await _order(st, rows, query)
        if extra or argument == "1":
            assert order[:5] == rows[:5]
            assert not st.body_group
        else:
            assert st.body_group == ("7", "5")


async def test_the_next_outline_chunk_can_contain_an_overload() -> None:
    fields = "".join(f" public static int value{i};\n" for i in range(240))
    source = (
        "public abstract class Source<T> {\n"
        " public abstract T load(InputKey item) throws IOException;\n"
        " /** A buffered view of the source. */\n"
        " public final Source<T> buffered() { return new Buffered(); }\n"
        " private final class Buffered extends Source<T> {\n"
        "  @Override\n"
        "  public T load(InputKey item) throws IOException { return Source.this.load(item); }\n"
        " }\n"
        f"{fields}"
        " public T load(int index) { return null; }\n}\n"
    )
    rows = _rows()
    chunks = chunk_file(parse_java(rows[5].path, source.encode()))
    for unit in rows[5:]:
        chunk = next(c for c in chunks if c.scope == unit.symbol)
        unit.start_line, unit.end_line, unit.body = chunk.start_line, chunk.end_line, chunk.content
    assert "load(int" not in rows[6].body
    assert any(c.scope == rows[6].symbol and "load(int" in c.content for c in chunks)
    rows[3].start_line = rows[3].end_line = rows[7].start_line - 1
    state = _state()
    query = _QUERY.replace("ready.load(item)", "ready.load(index)")
    assert (await _order(state, rows, query))[:5] == rows[:5]
    assert not state.body_group


@pytest.mark.parametrize("query", [_QUERY, _QUERY.replace("I set", "I   set")])
async def test_the_returned_type_identifies_the_right_namesake_on_every_page(query: str) -> None:
    rows = _rows()
    fields = "".join(f"  int slot{i};\n" for i in range(12))
    rows[0].body = f"class Library {{\n{fields}}}\n"
    rows[0].end_line = 14
    original = [u.model_copy() for u in rows]
    st = _state(1, 2)
    order = await _order(st, rows, query)
    assert order[:3] == rows[:3]
    assert [u.unit_id for u in order[3:5]] == ["7", "5"]
    assert st.body_group == ("7", "5")
    assert st.result.pool == order
    assert [u.score for u in order] == [u.score for u in rows]
    assert {u.unit_id for u in order} == {u.unit_id for u in rows}
    assert rows == original
    for k in (1, 2, 5, len(rows)):
        assert await _order(_state(1, 2), rows, query, k=k) == order
    cap = budget_units(order[:5], 0)[1] - 1
    assert any(u.elided for u in budget_units(order[:5], cap)[0][3:5])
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
        question=query,
    )
    assert st.result.units[3:] == order[3:5]
    assert st.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "case", ["setup", "different_method", "type", "resolved", "caller", "partial"]
)
async def test_an_explicit_subject_is_never_a_spare_slot(case: str) -> None:
    rows = _rows()
    state = _state(1, 2)
    query = _QUERY
    if case == "setup":
        query = "I use Cache. " + query
    elif case == "different_method":
        rows[4].symbol = "pkg.Cache::Cache.advance"
    elif case == "type":
        rows[4].kind = "class_skeleton"
    elif case == "resolved":
        state = _state(4)
    elif case == "caller":
        query += " Which functions call it?"
    else:
        state.result.legs_timed_out = ["lexical"]
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group and not state.group_question


@pytest.mark.parametrize(
    "body",
    [
        "return new Buffered();",
        "if (this instanceof Buffered) { return this; } return new Buffered(this);",
        "if (!(this instanceof Buffered)) { return new Buffered(); } return this;",
        "/* return new Unrelated(); */ return new Buffered();",
    ],
)
def test_one_type_accounts_for_every_return(body: str) -> None:
    rows = _rows()
    rows[7] = rows[7].model_copy(
        update={
            "body": f"public final Source<T> buffered() {{ {body} }}\n",
            "end_line": 10,
        }
    )
    query = (
        "Source<T> choice = input.buffered(); Does choice.buffered() allocate? "
        "What does choice.load(x) return?"
    )
    assert select_java_wrapper(rows, query, []) == (7, 5)


async def test_a_guard_can_return_a_subclass_with_a_different_override() -> None:
    rows = _rows()
    rows[8].body = "public class Buffered extends Source<T> {\n}\n"
    rows[0].body = "class Logging extends Source.Buffered {\n}\n"
    rows[0].path, rows[0].symbol = "pkg/Logging.java", "pkg.Logging::Logging"
    rows[4].path, rows[4].symbol = rows[0].path, "pkg.Logging::Logging.load"
    query = "My source is a logging subclass of the wrapper and overrides load. " + _QUERY
    state = _state(1, 2)
    state.java_methods["buffered"] = (rows[7].path, rows[7].symbol)
    assert not select_java_wrapper(rows, query, [], state.java_methods)
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group
    rows[7].body = "public final Source<T> buffered() { return new Buffered(); }\n"
    rows[7].end_line = rows[7].start_line
    assert select_java_wrapper(rows, _QUERY, [], state.java_methods) == (7, 5)


@pytest.mark.parametrize("declaration", ["var", "final Source<T>", "Source", "final var"])
def test_the_assignment_type_must_agree_with_the_returned_owner(declaration: str) -> None:
    query = (
        f"{declaration} ready = source.buffered(); Does ready.buffered() return the same object? "
        "What does ready.load(item) return?"
    )
    assert select_java_wrapper(_rows(), query, []) == (7, 5)


@pytest.mark.parametrize(
    "declaration", ["Library", "final Library<T>", "Library source; var", "Library ready;"]
)
async def test_another_declared_type_can_own_the_missing_factory(declaration: str) -> None:
    rows = _rows()
    rows[0].body = "class Library {\n  public Library buffered() {\n  public int load(int x) {\n}\n"
    query = (
        f"{declaration} ready = source.buffered(); Does ready.buffered() return the same object? "
        "What does ready.load(item) return?"
    )
    assert not select_java_wrapper(rows, query, [])
    assert await place_related(_state(0), rows, query, []) is rows


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize(
    "kind",
    [
        "My source is a Library.",
        "My source is an instance of Library.",
        "The `source` has type `Library`.",
        "Library source;",
        "I have `Library source` as input.",
        "I keep `final Library<T> ready` for later.",
        "I have Library source as input.",
        "I have Library source and InputKey item.",
        "My source variable is a Library.",
        "My ready is a Library.",
    ],
)
async def test_explicit_types_apply_on_both_sides_of_the_assignment(where: str, kind: str) -> None:
    rows, state = _rows(), _state(1, 2)
    rows[0].body = "class Library extends ExternalFactory {}\n"
    state.java_methods["buffered"] = (rows[7].path, rows[7].symbol)
    setup = f"{kind} {_SETUP}" if where == "before" else f"{_SETUP} {kind}"
    query = f"{setup} {_QUESTIONS}"
    assert not select_java_wrapper(rows, query, [], state.java_methods)
    order = await _order(state, rows, query)
    assert rows[4].unit_id in {u.unit_id for u in order[:5]}
    assert not state.body_group


@pytest.mark.parametrize("parent", ["extends Parent", "implements Factory", ""])
async def test_a_source_can_inherit_an_unindexed_factory(parent: str) -> None:
    rows, state = _rows(), _state(1, 2)
    state.java_methods["buffered"] = (rows[7].path, rows[7].symbol)
    rows[0].body = f"class Library {parent} {{}}\n"
    query = f"My input comes from Library. {_QUERY}"
    if not parent:
        assert select_java_wrapper(rows, query, [], state.java_methods) == (7, 5)
        rows[0].symbol = "pkg.Other::Other"
    assert not select_java_wrapper(rows, query, [], state.java_methods)
    ordered = await _order(state, rows, query)
    assert rows[4].unit_id in {u.unit_id for u in ordered[:5]}
    assert not state.body_group


@pytest.mark.parametrize(
    "prefix",
    [
        "If source has static type Library, does",
        "If I use a Library as source, does",
        "Given a Library, does",
        "If I borrow the object from Library, does",
    ],
)
async def test_a_question_can_name_another_receiver(prefix: str) -> None:
    rows, state = _rows(), _state(1, 2)
    state.java_methods["buffered"] = (rows[7].path, rows[7].symbol)
    rows[0].body = "class Library extends ExternalFactory {}\n"
    query = _QUERY.replace("Does", prefix)
    assert not select_java_wrapper(rows, query, [], state.java_methods)
    ordered = await _order(state, rows, query)
    assert rows[4].unit_id in {u.unit_id for u in ordered[:5]}
    assert not state.body_group


@pytest.mark.parametrize("intro", ["With", "After opening", "When I supply"])
def test_only_a_known_call_input_can_be_an_external_type(intro: str) -> None:
    rows = _rows()
    rows[1].body = "class InputKey implements Comparable {}\n"
    query = (
        "I set ready = source.buffered(). Does ready.buffered() return the same object? "
        f"{intro} an InputKey in hand, what happens when I call ready.load(item)?"
    )
    assert select_java_wrapper(rows, query, []) == (7, 5)
    assert not select_java_wrapper(rows, query.replace("InputKey", "OtherKey"), [])
    assert not select_java_wrapper(rows, query.replace("in hand", "as source"), [])


def test_a_no_argument_override_can_also_be_selected() -> None:
    rows = _rows()
    rows[5].body = "@Override public int size() { return 3; }\n"
    rows[5].symbol = f"{_OWNER}.Buffered.size"
    rows[5].end_line = rows[5].start_line
    query = "var page = input.buffered(); Does page.buffered() change page.size()?"
    assert select_java_wrapper(rows, query, []) == (7, 5)


@pytest.mark.parametrize("prefix", ["", "I have a `Library source`. ", "I use a Library. "])
@pytest.mark.parametrize(
    "suffix",
    [
        " {",
        "\n {",
        "\n throws IOException {",
        "\n ) {",
        "Option... flags) {",
        "Option\n ... flags) {",
    ],
)
async def test_another_factory_can_appear_only_in_a_class_outline(prefix: str, suffix: str) -> None:
    rows = _rows()
    signature = "buffered(" if ")" in suffix else "buffered()"
    source = (
        f"class Library {{\n public Cache.Entry {signature}{suffix}\n  return new Cache.Entry();\n }}\n}}\n"
    ).encode()
    outline = next(
        c for c in chunk_file(parse_java(rows[0].path, source)) if c.kind == "class_skeleton"
    )
    rows[0].body, rows[0].end_line = outline.content, outline.end_line
    query = f"{prefix}I set ready = source.buffered(). {_QUESTIONS}"
    assert not select_java_wrapper(rows, query, [])
    assert await place_related(_state(0), rows, query, []) is rows
    assert not select_java_wrapper(_rows(), query, [rows[0]])


@pytest.mark.parametrize(
    "setup",
    [
        "My source is a Library.",
        "My source is a Library instance.",
        "I use a Library while testing.",
    ],
)
@pytest.mark.parametrize(
    "signature", ["@Deprecated\n public Cache.Entry buffered()", "public Cache.Entry\n buffered()"]
)
async def test_a_named_class_can_hide_a_factory_signature(setup: str, signature: str) -> None:
    rows = _rows()
    source = f"class Library {{\n {signature} {{ return new Cache.Entry(); }}\n}}\n".encode()
    outline = next(
        c for c in chunk_file(parse_java(rows[0].path, source)) if c.kind == "class_skeleton"
    )
    rows[0].body, rows[0].end_line = outline.content, outline.end_line
    assert "buffered" not in outline.content
    query = f"{setup} I set ready = source.buffered(). {_QUESTIONS}"
    assert not select_java_wrapper(rows, query, [])
    assert not select_java_wrapper(_rows(), query, [rows[0]])
    assert await place_related(_state(0), rows, query, []) is rows
    state = _state(0)
    order = await _order(state, rows, query)
    assert rows[4].unit_id in {u.unit_id for u in order[:5]}
    assert not state.body_group


@pytest.mark.parametrize("collision", ["none", "other", "limit", "foreign_limit", "missing"])
async def test_only_a_unique_lookup_can_clear_an_opaque_outline(collision: str) -> None:
    rows, st = _rows(), _state(1, 2)
    if collision == "foreign_limit":
        assert select_java_wrapper(rows, _QUERY, []) == (7, 5)
    else:
        rows[1].body = "class InputKey {\n @Deprecated\n # … body elided …\n}\n"
        assert not select_java_wrapper(rows, _QUERY, [])
    method = dict(
        name="buffered", qualified_name=rows[7].symbol, path=rows[7].path, kind="function"
    )
    other = dict(method, qualified_name="pkg.InputKey::InputKey.buffered", path=rows[1].path)
    if collision == "other":
        names = [method, other]
    elif collision == "limit":
        names = [method, *[dict(other, path=f"other{i}.py") for i in range(_SYMBOLS_PER_NAME - 1)]]
    elif collision == "foreign_limit":
        names = [dict(other, path=f"other{i}.py") for i in range(_SYMBOLS_PER_NAME)]
    else:
        names = [] if collision == "missing" else [method]
    repo = AsyncMock()
    repo.symbols_named.return_value = names
    repo.definition_chunks.return_value = []
    await _definition_leg(
        repo,
        "o",
        "n",
        "m",
        query=_QUERY,
        long_report=False,
        run=True,
        work={},
        path_prefix="",
        scope=None,
        java_methods=st.java_methods,
    )
    repo.symbols_named.assert_awaited_once()
    order = await place_related(st, rows, _QUERY, [])
    if collision == "none":
        assert [u.unit_id for u in order[3:5]] == ["7", "5"]
        assert not select_java_wrapper(
            rows, "My source is an InputKey. " + _QUERY, [], st.java_methods
        )
        rows[1].body = "class InputKey {\n public Cache buffered(Option... flags) {\n}\n"
        assert not select_java_wrapper(rows, _QUERY, [], st.java_methods)
    else:
        assert order is rows


def test_an_invocation_in_a_class_outline_is_not_a_factory_declaration() -> None:
    rows = _rows()
    rows[0].body = "class Library {\n  Source value = make().buffered();\n}\n"
    assert select_java_wrapper(rows, _QUERY, []) == (7, 5)
    rows[0].body = "@interface Library {\n  boolean buffered() default true;\n}\n"
    assert select_java_wrapper(rows, _QUERY, []) == (7, 5)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("ready.load", "source.load"),
        _QUERY.replace("ready.load", "Cache.load"),
        _QUERY.replace("ready.buffered()", "other.buffered()"),
        _QUERY.replace("ready.buffered()", "ready.buffered(7)"),
        _QUERY.replace("ready = ", ""),
        _QUERY.replace("ready = ", "this.ready = "),
        _QUERY.replace("source.buffered()", "params.source.buffered()"),
        _QUERY.replace("source.buffered()", "source.buffered().clone()"),
        _QUERY.replace("source.buffered()", 'source.buffered("x")'),
        _QUERY.replace("ready.load(item)", "ready.load()"),
        _QUERY.replace("ready.load(item)", "ready.load(one, two)"),
        _QUERY.replace("ready.load(item)", '"ready.load(item)"'),
        _QUERY.replace("ready.load(item)", "ready.load(item).next()"),
        _QUERY.replace("ready.load(item)", "ready.load(item) then ready.reset()"),
        _QUERY.replace("I set", "ready = before; I set"),
        _QUERY.replace("Does", "ready = different; Does"),
        _QUERY.replace("Does", "What does write() do? Does"),
        "Show me the implementation of Cache.load. " + _QUERY,
        "Find the caller. " + _QUERY,
        "Which files contain this? " + _QUERY,
        _QUERY + " Does a listener call either of them?",
        _QUERY + " Where are these defined?",
        _QUERY + " Who calls them?",
        _QUERY + " Is a caller of the wrapper involved?",
        _QUERY + " What about a different receiver.load(item)?",
        _QUERY + " What will unrelated() return?",
        _QUERY + " What happens in the cache?",
        _QUERY.replace("ready.load(item)?", "ready.load(item) instead of Cache?"),
        _QUERY.replace("ready.load(item)?", "ready.load(item) instead of Entry?"),
        _QUERY.replace("ready.load(item)?", "ready.load(item) instead of load?"),
        "Trace the execution of load on Cache. " + _QUERY,
        "Compare Cache with the wrapper. " + _QUERY,
        _QUERY.replace("ready.load(item)", "ready.load(item).content"),
        _QUERY.replace("ready.load(item)", "ready.load(item)[0]"),
        _QUERY + " Which method returns this?",
        _QUERY.replace("Does", "Who calls"),
        _QUERY.replace("I call", "a listener calls"),
        _QUERY.replace("I call", "other code invokes"),
        _QUERY.replace("ready = source", "ready = ready"),
    ],
)
def test_unclear_bindings_and_other_subjects_keep_the_page(query: str) -> None:
    assert not select_java_wrapper(_rows(), query, [])


@pytest.mark.parametrize(
    "source",
    [
        "return this;",
        "return input;",
        "if (available) { return new Buffered(); } return this;",
        "if (other) { return new Buffered(); } return new Alternative();",
        "return new Buffered(config.mode());",
        'return new Buffered("x");',
        "return new Different();",
        "return new Buffered() {};",
        "/* return new Buffered(); */ return this;",
        'log("return new Buffered();"); return this;',
        "return new Buffered(); } public Source<T> other() { return this;",
        "if (thisinstanceofBuffered) { return this; } return new Buffered();",
    ],
)
def test_a_mention_of_a_nested_type_does_not_prove_a_binding(source: str) -> None:
    rows = _rows()
    rows[7].body = f"public final Source<T> buffered() {{ {source} }}\n"
    rows[7].end_line = rows[7].start_line
    assert not select_java_wrapper(rows, _QUERY, [])


@pytest.mark.parametrize(
    ("index", "update"),
    [
        (3, {"via": "vector"}),
        (3, {"end_line": 7}),
        (3, {"elided": True}),
        (7, {"namespace": "different"}),
        (5, {"elided": True}),
        (5, {"vector_rank": 10}),
        (5, {"end_line": 27}),
        (5, {"body": _OVERRIDE.replace("load(", "save(")}),
        (5, {"body": _OVERRIDE.replace("@Override", "@Deprecated")}),
        (5, {"body": _OVERRIDE.replace("InputKey key", "InputKey key, Key other")}),
        (5, {"symbol": f"{_OWNER}.Other.load"}),
        (5, {"path": "elsewhere/Source.java"}),
        (5, {"granularity": "skeleton"}),
        (6, {"body": "class Different {}"}),
        (6, {"end_line": 22}),
        (7, {"body": _FACTORY.replace("final ", "")}),
        (7, {"body": _FACTORY.replace("Source<T>", "Object")}),
        (7, {"body": _FACTORY.replace("buffered()", "buffered(int limit)")}),
        (7, {"body": _FACTORY[:-2]}),
        (7, {"end_line": 17}),
        (7, {"path": "elsewhere/Source.java"}),
        (8, {"body": "/* class Buffered extends Source {} */"}),
        (8, {"body": "class Buffered extends Unrelated {}"}),
        (8, {"end_line": 22}),
        (8, {"start_line": 12}),
        (8, {"symbol": f"{_OWNER}.Buffered#2"}),
        (8, {"namespace": "different"}),
    ],
)
def test_conflicting_or_partial_evidence_keeps_the_page(index: int, update: dict[str, Any]) -> None:
    rows = _rows()
    rows[index] = rows[index].model_copy(update=update)
    assert not select_java_wrapper(rows, _QUERY, [])


@pytest.mark.parametrize("index", [5, 6, 7, 8])
@pytest.mark.parametrize("duplicate", [False, True])
def test_overloads_and_ambiguous_owners_can_be_outside_the_page(
    index: int, duplicate: bool
) -> None:
    rows = _rows()
    extra = rows[index].model_copy(update={"unit_id": "extra", "symbol": rows[index].symbol + "#2"})
    assert not select_java_wrapper(
        rows if duplicate else [*rows, extra], _QUERY, [extra] if duplicate else []
    )


@pytest.mark.parametrize("index", [5, 6, 7, 8])
def test_all_parts_must_be_in_the_saved_pool(index: int) -> None:
    rows = _rows()
    removed = rows.pop(index)
    assert not select_java_wrapper(rows, _QUERY, [])
    assert not select_java_wrapper(rows, _QUERY, [removed])
