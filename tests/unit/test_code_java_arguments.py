"""An argument shared by Java calls can identify their implementation overloads."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import place_java_context
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.extract.chunker import _ELIDE_DEFAULT, continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_java_context import _function
from tests.unit.test_code_java_documentation import _serve
from tests.unit.test_code_java_members import _state, _unit
from tests.unit.test_code_related_methods import _order

_SETUP = 'I create `var item = shelf.entry("red").seal();` and use a CacheTree named rows. '
_PAIR = "What is `rows.contains(item)`? What does `rows.read(item)` return?"
_SINGLE = "What does rows.read(item) return?"


def _rows() -> list[CodeUnit]:
    root = _unit(1, "CacheTree")
    root.via = "lexical"
    root.vector_rank = 0
    root.end_line = 759
    root.body = "public class CacheTree {\n"
    argument = _unit(3, "Entry")
    argument.body = (
        "public interface Entry<V> {\n"
        "    /** See {@link EntryBuilder#seal()}. */\n    V value();\n}\n"
    )
    builder = _unit(4, "EntryBuilder")
    builder.body = (
        "public class EntryBuilder<V> implements Entry<V> {\n"
        "    public EntryBuilder<V> seal() {\n" + _ELIDE_DEFAULT + "}\n"
    )
    producer = _unit(5, "EntryShelf")
    producer.body = (
        "public class EntryShelf {\n"
        "    public EntryBuilder<String> entry(String id) {\n" + _ELIDE_DEFAULT + "}\n"
    )
    tail = _unit(12, "CacheTree")
    tail.start_line, tail.end_line = 760, 1100
    tail.body = continuation_prefix("//") + root.body
    rows = [
        root,
        _unit(2, "CacheTree", "CacheTree"),
        argument,
        builder,
        producer,
        _function(
            6,
            "contains",
            "public boolean contains(String id) { Entry<?> key = find(id); return key != null && contains(key); }",
        ),
        _function(7, "read", "public <V> V read(Entry<V> key) { return resolve(key); }"),
        _function(
            8,
            "resolve",
            "public Object resolve(String id) { Entry<?> key = find(id); return resolve(key); }",
        ),
        _function(
            9, "contains", "public boolean contains(Entry<?> key) { return data.containsKey(key); }"
        ),
        _function(
            10,
            "read",
            "public Object read(String id) { Entry<?> key = find(id); return read(key); }",
        ),
        _function(11, "resolve", "public <V> V resolve(Entry<V> key) { return data.get(key); }"),
        tail,
    ]
    for u in rows[5:11]:
        u.via = "vector"
        u.lexical_rank = 0
        part = tail if ".resolve" in u.symbol else root
        if part is root and u.start_line >= 800:
            u.start_line = u.end_line = u.start_line - 250
        part.body += "    " + u.body.partition("{")[0] + "{\n" + _ELIDE_DEFAULT
    rows.extend(_unit(i, f"Other{i}") for i in range(13, _POOL_KEEP + 13))
    return rows


@pytest.mark.parametrize("decay", [0.0, 0.5])
async def test_a_fluent_argument_keeps_the_implementations_and_their_local_helper(
    monkeypatch: pytest.MonkeyPatch, decay: float
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    rows, st = _rows(), _state(1, 2)
    original = [u.model_copy() for u in rows]
    question = _SETUP + _PAIR
    order = await _order(st, rows, question)
    assert [u.unit_id for u in order[:5]] == ["1", "2", "9", "7", "11"]
    assert st.body_group == ("9", "7", "11")
    assert order[5].unit_id == "6"
    assert order[7].unit_id == "8"
    assert st.result.pool == order[:_POOL_KEEP]
    assert len({u.unit_id for u in order}) == len(order)
    assert [u.score for u in order[:8]] == [u.score for u in rows[:8]]
    assert await _order(_state(1, 2), rows, question, k=1) == order
    assert await _order(_state(1, 2), rows, question.replace(" ", "\n"), k=_POOL_KEEP) == order
    cards, _ = budget_units(order[:5], 0, bodies="none")
    expected = [cards[0], *order[1:5]]
    cost = sum(map(estimate_unit_tokens, expected))
    cap = max(cost, sum(map(estimate_unit_tokens, cards)))
    await _serve(st, order, question, cap)
    assert st.result.units == expected
    assert st.result.tokens_returned == cost
    await _serve(st, order, question, cap, bodies="none")
    assert st.result.units == cards
    st.result.page_offset = 1
    await _serve(st, order, question, cap)
    assert st.result.units == budget_units(order[1:5], cap)[0]
    assert rows == original


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        (_SETUP, ["1", "2", "7", "11", "3"]),
        (
            'I use a CacheTree named rows. I create `var item = shelf.entry("red").seal()`. ',
            ["1", "2", "7", "11", "3"],
        ),
        (_SETUP.replace("named rows", "rows = new CacheTree()"), ["1", "2", "7", "11", "3"]),
        ("I have an Entry<String> item and a CacheTree named rows. ", ["1", "2", "3", "7", "11"]),
    ],
)
async def test_a_single_call_can_pass_the_argument_to_an_overloaded_helper(
    setup: str, expected: list[str]
) -> None:
    rows, st = _rows(), _state(1, 2)
    order = await _order(st, rows, setup + _SINGLE)
    assert [u.unit_id for u in order[:5]] == expected
    assert st.body_group == ("7", "11")


@pytest.mark.parametrize(
    "question",
    [
        "I have a String item and a CacheTree named rows. " + _PAIR,
        "I have an Entry item and a CacheTree named rows. item = other. " + _PAIR,
        _SETUP.replace("var item", "String item") + _PAIR,
        _SETUP.replace("var item", "var other") + _PAIR,
        _SETUP.replace("seal()", "toString()") + _PAIR,
        _SETUP.replace("seal()", "seal(1, 2)") + _PAIR,
        _SETUP.replace('entry("red")', "entry()") + _PAIR,
        _SETUP.replace("seal()", "seal().other(nested())") + _PAIR,
        _SETUP.replace("seal()", "seal().\n    toString()") + _PAIR,
        _SETUP.replace("seal()", "seal() . toString ()") + _PAIR,
        _SETUP.replace("seal()", "seal(). <String>get()") + _PAIR,
        _SETUP.replace("seal()", "seal(). value") + _PAIR,
        _SETUP.replace("entry(", "other(") + _PAIR,
        _SETUP + 'I also call rows.read("x"). ' + _PAIR,
        _SETUP.replace("named rows", "named index") + _PAIR,
        _SETUP.replace("CacheTree", "pkg.CacheTree") + _PAIR,
        _SETUP.replace("CacheTree", "pkg. CacheTree") + _PAIR,
        _SETUP.replace("named rows", "rows = new Other()") + _PAIR,
        _SETUP + "rows = other. " + _PAIR,
        _SETUP + "item = other. " + _PAIR,
        _SETUP + _PAIR.replace("rows.read", "other.read"),
        _SETUP + _PAIR.replace("rows.read", "other. rows.read"),
        _SETUP + _PAIR.replace("rows.read", "rows.lookup"),
        _SETUP + _PAIR.replace("read(item)", "read(other)"),
        _SETUP + _PAIR.replace("read(item)", "read(item, 3)"),
        _SETUP + _PAIR + " Does rows.write(item) change it?",
        _SETUP + _PAIR + " What about size?",
        _SETUP + "Which method calls rows.read(item)?",
        _SETUP + "Where is rows.read(item) defined?",
    ],
)
async def test_ambiguous_calls_keep_the_first_result_for_each_symbol(question: str) -> None:
    rows, st = _rows(), _state(1, 2)
    await _order(st, rows, question)
    assert not st.body_group


@pytest.mark.parametrize(
    "issue",
    [
        "receiver",
        "type",
        "builder",
        "unrelated_builder",
        "unrelated_parameter",
        "unrelated_local",
        "unrelated_generic",
        "unconnected_outline",
        "missing_builder",
        "conflicting_terminal",
        "weak",
        "producer",
        "hidden_producer",
        "superclass",
        "link",
        "parameter",
        "reassigned",
        "other_object",
        "hidden",
        "extra",
        "incomplete",
        "namespace",
        "id",
        "refill",
        "mixed",
        "unresolved",
        "partial",
    ],
)
def test_incomplete_evidence_cannot_supply_an_overload(issue: str) -> None:
    rows, st = _rows(), _state(1, 2)
    if issue == "receiver":
        rows.append(_unit(200, "CacheTree").model_copy(update={"path": "other/CacheTree.java"}))
    elif issue == "type":
        rows.append(_unit(200, "Entry").model_copy(update={"path": "other/Entry.java"}))
    elif issue == "builder":
        rows[3].body = rows[3].body.replace("EntryBuilder<V> seal", "String seal")
    elif issue == "unrelated_builder":
        rows[3].body = rows[3].body.replace("implements Entry", "implements Other")
    elif issue == "unrelated_parameter":
        rows[2].body = rows[2].body.replace("interface Entry", "interface Other")
    elif issue == "unrelated_local":
        rows[9].body = rows[9].body.replace("Entry<?>", "Other<?>")
    elif issue == "unrelated_generic":
        for i in (0, 6, 10, 11):
            rows[i].body = rows[i].body.replace("Entry<V> key", "Entry<Integer> key")
    elif issue == "unconnected_outline":
        rows[11].start_line += 1
    elif issue == "missing_builder":
        rows[3] = _function(
            4, "seal", "public EntryBuilder<V> seal() { return this; }", "EntryBuilder"
        )
    elif issue == "conflicting_terminal":
        rows[3].body += "public String seal(String id) {"
    elif issue == "weak":
        for u in rows:
            u.via = "lexical"
    elif issue == "producer":
        rows[4].body = rows[4].body.replace("EntryBuilder<String>", "Other")
    elif issue == "hidden_producer":
        rows[4].body += "public Other entry(String alias) {"
    elif issue == "superclass":
        rows[0].body = rows[0].body.replace("class CacheTree", "class CacheTree extends Storage")
    elif issue == "link":
        rows[2].body = rows[2].body.replace("seal()", "close()")
    elif issue == "parameter":
        rows[10].body = rows[10].body.replace("Entry<V>", "Entry<Integer>")
    elif issue == "reassigned":
        rows[6].body = rows[6].body.replace("return", "key = other; return")
    elif issue == "other_object":
        rows[6].body = rows[6].body.replace("return resolve", "return other. resolve")
    elif issue == "hidden":
        rows[0].body += "    public int read(Object key) {\n"
    elif issue == "extra":
        rows.append(_function(200, "read", "public int read(Object key) { return 0; }"))
    elif issue == "incomplete":
        rows[10].elided = True
    elif issue == "namespace":
        rows[10].namespace = "other"
    elif issue == "id":
        rows[10].unit_id = rows[6].unit_id
    elif issue == "refill":
        rows = rows[:_POOL_KEEP]
    elif issue == "mixed":
        rows[9].body = rows[9].body.replace("read(key)", "other.read(key)")
    elif issue == "unresolved":
        st = _state(2)
    else:
        st.result.legs_timed_out = ["vector"]
    duplicates = rows[8:12]
    del rows[8:12]
    assert place_java_context(st, rows, _SETUP + _SINGLE, duplicates) is rows
    assert not st.body_group


async def test_a_helper_can_have_only_one_declaration() -> None:
    rows, st = _rows(), _state(1, 2)
    rows[11].body = rows[11].body.replace(
        "public Object resolve(String id) {\n" + _ELIDE_DEFAULT, ""
    )
    rows.pop(7)
    order = await _order(st, rows, _SETUP + _PAIR)
    assert [u.unit_id for u in order[:5]] == ["1", "2", "9", "7", "11"]
    assert st.body_group == ("9", "7", "11")


async def test_one_question_can_ask_for_the_two_direct_methods_alone() -> None:
    rows, st = _rows(), _state(1, 2)
    rows[6].body = rows[6].body.replace("resolve(key)", "data.get(key)")
    order = await _order(st, rows, _SETUP + _PAIR)
    assert [u.unit_id for u in order[:4]] == ["1", "2", "9", "7"]
    assert st.body_group == ("9", "7")


async def test_a_permitted_intermediate_type_can_connect_the_declared_return() -> None:
    rows, st = _rows(), _state(1, 2)
    rows[2].body = rows[2].body.replace(
        "interface Entry<V>", "sealed interface Entry<V> permits RecordEntry"
    )
    rows[3].body = rows[3].body.replace("implements Entry", "extends RecordEntry")
    order = await _order(st, rows, _SETUP + _SINGLE)
    assert [u.unit_id for u in order[:4]] == ["1", "2", "7", "11"]


async def test_a_private_helper_can_receive_the_same_parameter() -> None:
    rows, st = _rows(), _state(1, 2)
    for u in rows[10:12]:
        u.body = u.body.replace("public <V> V resolve", "private <V> V resolve")
    order = await _order(st, rows, _SETUP + _SINGLE)
    assert [u.unit_id for u in order[:4]] == ["1", "2", "7", "11"]


async def test_a_second_package_can_define_the_same_argument_type() -> None:
    rows, st = _rows(), _state(1, 2)
    rows.append(_unit(200, "Entry").model_copy(update={"path": "other/Entry.java"}))
    query = "I have an Entry<String> item and a CacheTree named rows. " + _SINGLE
    await _order(st, rows, query)
    assert not st.body_group


@pytest.mark.parametrize(
    ("index", "declaration"),
    [(4, "EntryBuilder<String> entry"), (3, "EntryBuilder<V> seal"), (9, "Entry<?> key")],
)
@pytest.mark.parametrize(
    "prefix", ["other.", "other .\n ", "other. /* type */ ", "other$", "other.@Clean "]
)
async def test_a_qualified_type_does_not_name_the_local_class(
    index: int, declaration: str, prefix: str
) -> None:
    rows, st = _rows(), _state(1, 2)
    rows[index].body = rows[index].body.replace(declaration, prefix + declaration)
    rows[index].end_line += prefix.count("\n")
    await _order(st, rows, _SETUP + _SINGLE)
    assert not st.body_group


@pytest.mark.parametrize("separator", [" . ", "$"])
async def test_a_nested_type_cannot_supply_the_implemented_interface(separator: str) -> None:
    rows, st = _rows(), _state(1, 2)
    rows[3].body = rows[3].body.replace("implements Entry", f"implements Entry{separator}Nested")
    await _order(st, rows, _SETUP + _SINGLE)
    assert not st.body_group
