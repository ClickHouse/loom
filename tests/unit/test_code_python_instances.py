"""An explicit Python instance can disambiguate a method below a class outline."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import place_python_operations
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_python_operations import _other, _type
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    "I create `p = Pool()` and assign `a = p.get('id', label='x')`, "
    "then `b = p.get('id', label='y')`. What is `b.label`? "
    "Does `Pool().get('id') is a` evaluate to true or false?"
)
_DIRECT = "What does `Pool().get('xyz')` return for an unknown key?"


def _rows() -> list[CodeUnit]:
    outer, init = _type("Item", 1, ("__init__", "(self, label):\n        self.label = label"))
    inner, build = _type(
        "Entry",
        10,
        (
            "__init__",
            "(self, key, label):\n        super().__init__(label)\n        self.key = key",
        ),
        base="Item",
    )
    owner, method = _type(
        "Pool",
        20,
        (
            "get",
            "(self, key, label=None) -> Entry:\n"
            "        if key not in self:\n"
            "            self[key] = Entry(key, label)\n"
            "        return self[key]",
        ),
        base="dict[str, Entry]",
    )
    return [outer, owner, init, *_other(), method, inner, build]


def _pinned() -> _SearchState:
    st = _state()
    st.definition_rows = [{"chunk_id": "Pool", "symbol_ids": ["the-owner"]}]
    st.work["named_definitions"] = 1
    return st


@pytest.mark.parametrize("decay", [0.0, 0.5])
@pytest.mark.parametrize("q", [_QUERY, _DIRECT, "With `p = Pool(); p.get('id')`, what happens?"])
async def test_a_resolved_class_keeps_the_operation_and_its_result(
    decay: float, q: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    rows = _rows()
    for k in (1, 2, 4, 5, 9):
        st = _pinned()
        order = await _order(st, rows, q, k=k)
        assert [u.unit_id for u in order[:5]] == [
            "Item",
            "Pool",
            "Pool.get",
            "Entry.__init__",
            "Item.__init__",
        ]
        assert order == st.result.pool
        assert sorted(u.unit_id for u in order) == sorted(u.unit_id for u in rows)
        assert st.body_group == ("Pool.get", "Entry.__init__", "Item.__init__")


def test_a_short_budget_shows_the_method_before_the_leading_outline() -> None:
    st = _pinned()
    rows = _rows()
    rows[0].body = rows[0].body.replace(
        "class Item:", 'class Item:\n    """' + "A note. " * 180 + '"""'
    )
    result = place_python_operations(st, rows, _QUERY, [])[:5]
    assert result[2].unit_id == "Pool.get"
    cards, _ = budget_units(result, 0, bodies="none")
    budget = sum(map(estimate_unit_tokens, cards[:2] + result[2:]))
    assert st.body_group == tuple(u.unit_id for u in result[2:])
    served, _ = budget_units(result, budget, bodies="auto", body_group=(2, 3, 4))
    assert served[0].elided and served[2:] == result[2:]


@pytest.mark.parametrize(
    "q",
    [
        "Where is `Pool().get('id')` defined?",
        "What happens when `other.Pool().get('id')` runs?",
        "Who calls `Pool().get('id')`?",
        "What does `'Pool().get(1)'` print?",
        "What does `Pool().get(1, extra=True)` return?",
        "What does `Pool().get()` return?",
        "With `p = Pool()`, what does `q.get(2)` return?",
        "With `p = Pool(); p = other`, what does `p.get(2)` return?",
        "With `p = Pool()`, then p = another, what does `p.get(2)` return?",
        "With `p = Pool()`, then `p` = another, what does `p.get(2)` return?",
        "With `p = Pool()`, I replace `p.get` with a mock. What does `p.get(2)` return?",
        "I replace `Pool.get` with a mock. What does `Pool().get(2)` return?",
        "With `p = Pool() # default\np.get = custom`, what does `p.get(2)` return?",
        "I replace `Pool` with a mock. What does `Pool().get(2)` return?",
        "With `p = Pool()`, I mock `get`. What does `p.get(2)` return?",
        "With `p = Pool()`, what do `p.get(2)` and `q.get(3)` return?",
        "With `p = Pool(); p.get = custom`, what does `p.get(2)` return?",
        "With `p = Pool()`, what does `p.get(2)` return? Show the tests too.",
        "With `Pool = other`, what does `Pool().get(2)` return?",
        "What does `Pool().get(bad` return?",
        "What does `p.get(3)` return after `p = Pool()`?",
        "What does `p.get(1) if False else Pool().get(1)` return?",
    ],
)
def test_skip_competing_calls_and_lookups(q: str) -> None:
    st, rows = _pinned(), _rows()
    assert place_python_operations(st, rows, q, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("index", [1, -3])
@pytest.mark.parametrize("hidden", [True, False])
def test_a_second_class_or_method_prevents_selection(index: int, hidden: bool) -> None:
    st, rows = _pinned(), _rows()
    other = rows[index].model_copy(update={"unit_id": "other"})
    if not hidden:
        rows.append(other)
    assert place_python_operations(st, rows, _QUERY, [other] if hidden else []) is rows
    assert not st.body_group


def test_a_shadowed_result_type_cannot_supply_its_constructor() -> None:
    rows, st = _rows(), _pinned()
    method = rows[-3]
    method.body = method.body.replace("if key not in self:", "Entry = make")
    method.body = method.body.replace("            self[key]", "        self[key]")
    result = place_python_operations(st, rows, _QUERY, [])
    assert result[2].unit_id == "Pool.get"
    assert st.body_group == ("Pool.get",)


@pytest.mark.parametrize(
    "source",
    [
        "        self[other] = Entry(key, label)\n        return self[key]",
        "        log(Entry(key, label))\n        return self[key]",
        "        value = Entry(key, label)\n        return self[key]",
        "        self[key] = Entry(key, label)\n        return self[other]",
        "        self[key] = Entry(key, label)\n        self[key] = cached\n        return self[key]",
    ],
)
def test_an_unrelated_constructor_cannot_identify_the_returned_object(source: str) -> None:
    st, rows = _pinned(), _rows()
    method = rows[-3]
    method.body = method.body.partition("\n")[0] + "\n" + source + "\n"
    method.end_line = method.start_line + len(source.splitlines())
    assert place_python_operations(st, rows, _DIRECT, [])[2].unit_id == "Pool.get"
    assert st.body_group == ("Pool.get",)


def test_a_constructor_returned_directly_can_supply_a_field() -> None:
    rows, st = _rows(), _pinned()
    method = rows[-3]
    method.body = method.body.partition("\n")[0] + "\n        return Entry(key, label)\n"
    method.end_line = method.start_line + 1
    place_python_operations(st, rows, _DIRECT, [])
    assert st.body_group == ("Pool.get", "Entry.__init__", "Item.__init__")


@pytest.mark.parametrize("callable_without_arguments", [True, False])
def test_the_receiver_can_have_its_own_initializer(callable_without_arguments: bool) -> None:
    args = "self, value=1" if callable_without_arguments else "self, value"
    owner, init, method = _type(
        "Pool",
        3,
        ("__init__", f"({args}):\n        self.value = value"),
        ("get", "(self, key):\n        return self.value"),
    )
    rows, st = [owner, *_other(), init, method], _pinned()
    result = place_python_operations(st, rows, _DIRECT, [])
    if callable_without_arguments:
        assert st.body_group == ("Pool.get", "Pool.__init__")
    else:
        assert result is rows
        assert not st.body_group
