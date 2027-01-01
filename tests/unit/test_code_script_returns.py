"""Keep the code computing a named script function's return value on the page."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_related_methods import _order, _state
from tests.unit.test_code_script_factories import _unit

_QUERY = "What does estimate(new Parcel(2)) return? What does estimate([3, 4]) return?"
_ENTRY = """export function estimate(item) {
  if (item.weight) return weigh(item.weight);
  if (item.length) return measure(item);
  return weigh(0);
}"""


def _named() -> _SearchState:
    st = _state()
    st.work["named_definitions"] = 1
    st.definition_rows = [dict(chunk_id="estimate", symbol_ids=["entry"], kind="function")]
    return st


def _rows(path: str = "src/menu.js") -> list[CodeUnit]:
    units = [
        _unit("estimate", _ENTRY, path=path, start=20),
        _unit("weigh", "const weigh = weight => weight * 3;", path=path),
        _unit("measure", "const measure = sizes => sizes.length + 1;", path=path, start=5),
        *[_unit(f"item{i}", "function item() {}", path=f"other/{i}.js") for i in range(6)],
    ]
    for i, unit in enumerate(units):
        unit.score = 1 - i / 50
        unit.vector_rank = i + 1
    return units


@pytest.mark.parametrize("path", ["src/menu.js", "src/menu.ts"])
async def test_file_diversity_keeps_both_results_of_the_named_call(path: str) -> None:
    rows = _rows(path)
    if path.endswith(".ts"):
        rows[0].body = _ENTRY.replace("estimate(item)", "estimate<T>(item: T): number")
    original = [u.model_copy() for u in rows]
    for depth in (1, 2, 5, len(rows)):
        st = _named()
        ranked = await _order(st, rows, _QUERY, k=depth)
        assert [u.unit_id for u in ranked[:3]] == ["estimate", "weigh", "measure"]
        assert st.body_group == ("estimate", "weigh", "measure")
        assert st.result.pool == ranked
        assert [u.vector_rank for u in ranked] == list(range(1, len(rows) + 1))
        assert [u.score for u in ranked] == sorted((u.score for u in ranked), reverse=True)
        assert rows == original
    cap = budget_units(ranked[:5], 0)[1]
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert [u.body for u in st.result.units[:3]] == [u.body for u in rows[:3]]
    assert st.result.tokens_returned <= cap


async def test_a_single_returned_call_can_supply_the_calculation() -> None:
    rows = _rows()
    rows[0] = _unit(
        "estimate", "export const estimate = x => weigh(x);", path=rows[0].path, start=20
    )
    rows[0].score = 1
    st = _named()
    ranked = await _order(st, rows, "What does estimate(12) return?")
    assert st.body_group == ("estimate", "weigh")
    assert ranked[1].unit_id == "weigh"
    assert ranked[2].unit_id == "item0"


async def test_only_predicates_guarding_a_returned_helper_join_the_page() -> None:
    rows = _rows()
    path = rows[0].path
    rows[0] = _unit(
        "estimate",
        """export function estimate(item) {
  if (loggable(item)) report(item)
  if (boxed(item) && boxed(item.outer)) {
    if (heavy(item)) return weigh(item.weight)
    return measure(item)
  }
  return 0
}""",
        path=path,
        start=20,
    )
    rows[0].score = 1
    for i, name in enumerate(("loggable", "boxed", "heavy"), 1):
        rows.append(_unit(name, f"const {name} = x => x.{name};", path=path, start=6 + i))
    st = _named()
    ranked = await _order(st, rows, _QUERY)
    assert st.body_group == ("estimate", "weigh", "measure", "boxed", "heavy")
    assert tuple(u.unit_id for u in ranked[:5]) == st.body_group


@pytest.mark.parametrize(
    "body",
    [
        "return item.weigh(item);",
        "return obj?.weigh(item);",
        "const weigh = other; return weigh(item);",
        "weigh = other; return weigh(item);",
        "return () => weigh(item);",
        "function inner() { return weigh(item); } return 1;",
        "if (weigh(item)) return true; return false;",
        "weigh(item); return 1;",
        "/* return weigh(item); */ return 1;",
        "return 'return weigh(item)';",
        "return /return weigh(item)/;",
        "return\nweigh(item);",
    ],
)
async def test_only_a_direct_unshadowed_call_supplies_the_value(body: str) -> None:
    rows = _rows()
    rows[0] = _unit(
        "estimate", "export function estimate(item) {" + body + "}", path=rows[0].path, start=20
    )
    assert await place_related(_named(), rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "query",
    [
        "Which tests cover what estimate(7) returns?",
        "Where is estimate(7) defined? What does it return?",
        "Which function calls estimate(7)?",
        "What does estimate(7) return in src/menu.js?",
        "What does api.estimate(7) return?",
        "What does estimate(7) return compared with measure(7)?",
        "What does estimate(7) return? What about another(5)?",
        "What does new estimate(7) return?",
    ],
)
async def test_other_subjects_keep_their_results(query: str) -> None:
    rows = _rows()
    assert await place_related(_named(), rows, query, []) is rows


@pytest.mark.parametrize(
    "case",
    [
        "missing_pin",
        "other_pin",
        "multiple_pins",
        "group",
        "cursor",
        "graph",
        "namesake",
        "write",
        "ambiguous",
        "overlap",
        "elided",
        "mutable",
        "nonlocal",
        "oversize",
        "lexical",
        "test_path",
        "namespace",
        "continuation",
    ],
)
async def test_the_whole_binding_must_be_available_and_unambiguous(case: str) -> None:
    st = _named()
    rows = _rows()
    rows[0] = _unit(
        "estimate", "export const estimate = x => weigh(x);", path=rows[0].path, start=20
    )
    duplicates = []
    if case == "missing_pin":
        st = _state()
    elif case == "other_pin":
        st.definition_rows[0]["chunk_id"] = "weigh"
    elif case == "multiple_pins":
        st.definition_rows.append(dict(chunk_id="weigh", symbol_ids=["second"], kind="function"))
        st.work["named_definitions"] = 2
    elif case == "group":
        st.body_group = ("measure",)
    elif case == "graph":
        st.work["called_helpers_ms"] = 0
    elif case == "namesake":
        rows.append(_unit("estimate#2", "function estimate() {}", path="src/other.js"))
    elif case == "write":
        rows.append(_unit("replace", "estimate = other;", path=rows[0].path, start=40))
    elif case == "ambiguous":
        duplicates.append(_unit("weigh#2", "const weigh = other;", path=rows[0].path, start=8))
    elif case == "overlap":
        rows[1].start_line = rows[1].end_line = 20
    elif case == "elided":
        rows[1].elided = True
    elif case == "mutable":
        rows[1].body = "let weigh = x => x;"
    elif case == "nonlocal":
        rows[1].path = "src/other.js"
    elif case == "oversize":
        rows[1].body += " " * 8192
    elif case == "lexical":
        rows[1].via = "lexical"
    elif case == "test_path":
        for row in rows[:3]:
            row.path = "tests/menu.test.js"
    elif case == "namespace":
        rows[1].namespace = "other"
    elif case == "continuation":
        duplicates.append(rows[1].model_copy(update={"unit_id": "part"}))
    previous = st.body_group
    assert (
        await place_related(st, rows, _QUERY, duplicates, allow_callback=case != "cursor") is rows
    )
    assert st.body_group == previous


async def test_no_parse_starts_after_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.search import script_options
    from server.code.app.search.script_evidence import parse_script
    from server.code.domain.deadline import Budget

    st = _named()
    deadline = st.result.budget = Budget(10000)

    def expire(path: str, data: bytes) -> object:
        deadline.ms = 0
        return parse_script(path, data)

    parser = Mock(side_effect=expire)
    monkeypatch.setattr(script_options, "parse_script", parser)
    rows = _rows()
    assert await place_related(st, rows, _QUERY, []) is rows
    parser.assert_called_once()
    assert st.result.partial and not st.body_group


async def test_each_branch_can_supply_a_different_result() -> None:
    rows = _rows()
    path = rows[0].path
    rows[0].body = _ENTRY.replace("return weigh(0)", "return fallback()")
    rows.append(_unit("fallback", "const fallback = () => 99;", path=path, start=9))
    st = _named()
    await place_related(st, rows, _QUERY, [])
    assert st.body_group == ("estimate", "weigh", "measure", "fallback")


async def test_a_parameter_can_shadow_a_module_function() -> None:
    rows = _rows()
    rows[0] = _unit(
        "estimate", "export const estimate = (x, weigh) => weigh(x);", path=rows[0].path, start=20
    )
    assert await place_related(_named(), rows, _QUERY, []) is rows
