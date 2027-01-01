"""An assignment can identify a Java return contract already on the page."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import place_java_context
from server.code.domain.deadline import Budget
from server.code.domain.extract.chunker import _ELIDE_DEFAULT, continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_java_context import _function
from tests.unit.test_code_java_documentation import _doc, _serve
from tests.unit.test_code_java_members import _state, _unit
from tests.unit.test_code_related_methods import _order

_QUESTION = "I call Task picked = leaf.detach(). What is the result of picked == first?"
_DOC = "    /** Removes the task.\n     * @return the first waiting task\n     */\n"
_METHOD = "    public @Nullable Task detach() {\n" + _ELIDE_DEFAULT


def _page() -> list[CodeUnit]:
    root, batch, task = _unit(1, "Leaf"), _unit(2, "Batch"), _unit(3, "Task")
    root.body = root.body.replace("class Leaf", "class Leaf extends Task")
    batch.body = batch.body.replace("}\n", (_DOC + _METHOD).replace("Task", "Batch") + "}\n")
    task.body = (
        continuation_prefix("//")
        + "public abstract "
        + task.body.replace("class Task {\n", "class Task {\n" + _DOC + _METHOD)
    )
    return [root, batch, task, _unit(4, "Queue"), _doc(5, "Task", _DOC), _unit(6, "Job")]


@pytest.mark.parametrize(
    "query",
    [
        _QUESTION,
        _QUESTION + " In what order do the waiting tasks appear in queue.jobs() after the call?",
    ],
)
async def test_the_return_contract_gets_the_body_without_changing_the_cursor(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.3)
    rows, st = _page(), _state()
    baseline = await _order(_state(), rows, query, plain=False)
    order = await _order(st, rows, query)
    assert order == baseline == st.result.pool
    assert await _order(_state(), rows, query, k=2) == order
    assert order[4].unit_id == "6"
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cards[2] = rows[2]
    cap = sum(map(estimate_unit_tokens, cards))
    ordinary, _ = budget_units(order[:5], cap)
    assert ordinary[0].body and ordinary[2].elided
    await _serve(st, order, query, cap)
    assert st.result.units == cards
    assert st.result.tokens_returned == cap
    await _serve(st, order, query, cap - 1)
    assert st.result.units == budget_units(order[:5], cap - 1)[0]
    await _serve(st, order, query, cap, bodies="none")
    assert all(unit.elided for unit in st.result.units)
    st.result.page_offset = 1
    await _serve(st, order, query, cap)
    assert st.result.units == budget_units(order[1:5], cap)[0]


@pytest.mark.parametrize(
    "header",
    [
        "class Leaf extends Task",
        "class Leaf extends Job",
        "class Leaf",
        continuation_prefix("//") + "public class Leaf extends pkg.Task",
    ],
)
@pytest.mark.parametrize(
    "modifier",
    [
        "",
        '@Contract("-> this") ',
        '@NotNull(message="must return this leaf") ',
        '@api.Check({"leaf", "task"}) ',
    ],
)
async def test_a_covariant_override_keeps_the_subclass_contract(header: str, modifier: str) -> None:
    rows, st = _page(), _state()
    override = (
        f"    /** @return this leaf */\n    public {modifier}Leaf detach() {{ return this; }}\n"
    )
    rows[0].body = header + " {\n" + override + rows[0].body.partition("\n")[2]
    rows[5].body = rows[5].body.replace("class Job", "class Job extends Task")
    rows[2].body = rows[2].body.replace("the first waiting task", "a task or null")
    query = _QUESTION.replace("picked == first", "picked == leaf")
    order = await _order(st, rows, query)
    ordinary, _ = budget_units(order[:5], 825)
    assert [u.unit_id for u in ordinary if u.body] == ["1"]
    await _serve(st, order, query, 825)
    assert st.result.units == ordinary
    assert not st.body_group


@pytest.mark.parametrize(
    "member",
    [
        "/** See {@link #detach()} */\n    public Leaf detach(int i) { return this; }",
        "public Task first() { return detach(); }",
    ],
)
def test_a_reference_or_an_overload_does_not_override_the_call(member: str) -> None:
    rows, st = _page(), _state()
    rows[0].body = rows[0].body.replace("}\n", "    " + member + "\n}\n")
    place_java_context(st, rows, _QUESTION, [])
    assert st.body_group == ("3",)


def test_a_type_bound_does_not_make_the_other_class_a_subclass() -> None:
    rows, st = _page(), _state()
    rows[1].body = rows[1].body.replace("class Batch", "class Batch<T extends Task>")
    place_java_context(st, rows, _QUESTION, [])
    assert st.body_group == ("3",)


@pytest.mark.parametrize("parent", ["Task", "Detail"])
def test_only_a_related_class_can_narrow_the_result(parent: str) -> None:
    rows, st = _page(), _state()
    rows[1].body = rows[1].body.replace("class Batch", "class Batch extends Job<Item>")
    rows[5].body = rows[5].body.replace("class Job", f"class Job<T> extends {parent}")
    place_java_context(st, rows, _QUESTION, [])
    assert st.body_group == (() if parent == "Task" else ("3",))


def test_an_unannotated_method_with_an_inline_return_tag() -> None:
    rows, st = _page(), _state()
    rows[2].body = "class Task {\n    /** @return the next task */\n" + _METHOD.replace(
        "@Nullable ", ""
    )
    place_java_context(st, rows, _QUESTION, [])
    assert st.body_group == ("3",)


@pytest.mark.parametrize(
    "query",
    [
        _QUESTION.replace("Task picked", "var picked"),
        _QUESTION.replace("Task picked", "pkg.Task picked"),
        _QUESTION.replace("Task picked", "other.\n Task picked"),
        _QUESTION.replace("leaf.", "branch.leaf."),
        _QUESTION.replace("detach()", "detach(0)"),
        _QUESTION.replace("detach()", "detach().next()"),
        _QUESTION.replace("picked == first", "other == first"),
        "I have a Batch leaf. " + _QUESTION,
        "Show the tests. " + _QUESTION,
        "List its callers. " + _QUESTION,
        _QUESTION + " What does queue.flush() return?",
        _QUESTION + " What is the value of another field?",
        _QUESTION.replace("Task picked", "Task[] picked"),
        _QUESTION.replace("leaf.", "this. leaf."),
        _QUESTION.replace("leaf.", "leaf./* use the default */"),
        _QUESTION.replace("picked == first", "other.picked == first"),
        _QUESTION + " Where is it defined?",
        _QUESTION.replace("What", "I set picked = other. What"),
    ],
)
def test_other_calls_or_requests_keep_the_original_body(query: str) -> None:
    rows, st = _page(), _state()
    assert place_java_context(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "replacement",
    [
        _METHOD,
        _DOC + _METHOD.replace("Task", "Batch"),
        _DOC + _METHOD.replace("Task", "other.Task"),
        _DOC + _METHOD + _METHOD.replace("()", "(Task... overrides)"),
        _DOC + _METHOD.replace("()", "(int i)"),
        _DOC + _METHOD.replace("public", "private"),
        _DOC.replace("@return the first waiting task", "@return") + _METHOD,
        _DOC + "    public int size() { return 1; }\n" + _METHOD,
        _DOC + _METHOD.replace("detach()", "another()"),
        _DOC + "    class Nested {\n" + _DOC + _METHOD,
        "    Wrapper w = new Wrapper() {\n" + _DOC + _METHOD,
        "    /*\n" + _DOC + _METHOD,
    ],
)
def test_a_comment_or_declaration_alone_cannot_select_the_outline(replacement: str) -> None:
    rows, st = _page(), _state()
    rows[2].body = rows[2].body.replace(_DOC + _METHOD, replacement)
    place_java_context(st, rows, _QUESTION, [])
    assert not st.body_group


@pytest.mark.parametrize(
    "cause",
    ["overload", "package", "namespace", "timeout", "pinned", "prior", "duplicate", "elided"],
)
def test_ambiguous_or_unavailable_evidence_keeps_the_page(cause: str) -> None:
    rows, st = _page(), _state()
    extra = _unit(8, "Task")
    if cause == "overload":
        extra.body = "class Task {\n    public Task detach(Task... more) {\n" + _ELIDE_DEFAULT
    elif cause == "package":
        extra.path = "other/Task.java"
    elif cause == "namespace":
        extra.namespace = "other"
    elif cause == "duplicate":
        extra = rows[2]
    elif cause == "prior":
        rows[1] = _doc(2, "Task", _DOC)
    elif cause == "elided":
        rows[2].elided = True
    elif cause == "timeout":
        st.result.budget = Budget(0)
    else:
        st = _state(2)
        rows[1] = _unit(2, "Queue", "detach")
    assert place_java_context(st, rows, _QUESTION, [extra]) is rows
    assert not st.body_group


@pytest.mark.parametrize("kind", ["class_skeleton", "function"])
def test_another_class_can_return_the_same_type(kind: str) -> None:
    rows, st = _page(), _state()
    if kind == "class_skeleton":
        other = _unit(7, "Branch")
        other.body = "class Branch {\n" + _DOC + _METHOD
    else:
        other = _function(7, "detach", "public Task detach() { return task; }", "Branch")
    place_java_context(st, rows + [other], _QUESTION, [])
    assert not st.body_group
