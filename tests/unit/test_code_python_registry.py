"""A package can expose a different name from the one used in Python."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search.python_registry import place_python_registry
from server.code.app.search.serve import _serve_page
from server.code.app.search.window import _order_window
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_related_methods import _state

_QUERY = "I use filters.apply on rows. What does `bottom(rows)` return?"
_BUILD = """    def collect(cls):
        actions = {}
        for name, action in methods(cls):
            if not name.startswith('run_'):
                continue
            actions[name[4:]] = action
        cls.actions = actions
"""
_MARKED = """            mark = getattr(action, 'allows', None)
            if mark is not None:
                actions[name[4:]] = {'method': action, 'allows': mark}
"""
_METHOD = """    @allows('sequence')
    def run_bottom(self, rows):
        return self.choose(rows)
"""
_CLASS = """class Filters(metaclass=Collector):
    @allows('sequence')
    def run_bottom(self, rows):
    # … body elided …
    def choose(self, rows):
    # … body elided …
"""


def _rows() -> list[CodeUnit]:
    rows = [
        ("apply", 1, "def apply(expr, rows): return run(expr, rows)\n"),
        ("parse", 3, "def parse(value): return value\n"),
        ("format", 5, "def format(value): return str(value)\n"),
        ("display", 7, "def display(rows): print(rows)\n"),
        ("decode", 9, "def decode(rows): return rows\n"),
        ("Collector::collect", 12, _BUILD),
        ("Filters", 24, _CLASS),
        ("Filters::run_bottom", 25, _METHOD),
        ("Filters::choose", 29, "    def choose(self, rows): return rows[-1]\n"),
    ]
    return [
        CodeUnit(
            unit_id=name,
            path="filters/runtime.py",
            symbol=f"filters.runtime::{name}",
            start_line=start,
            end_line=start + len(source.splitlines()) - 1,
            kind="class_skeleton" if name == "Filters" else "function",
            via="both",
            body=source,
            score=1 / i,
            vector_rank=i,
        )
        for i, (name, start, source) in enumerate(rows, 1)
    ]


@pytest.mark.parametrize("src", [True, False])
@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("query", [_QUERY, "What does filters.apply('bottom(rows)', data) return?"])
def test_the_method_and_registry_keep_the_public_call_first(
    src: bool, marked: bool, query: str
) -> None:
    rows = _rows()
    if src:
        for row in rows:
            row.path = "src/" + row.path
            row.symbol = "src." + row.symbol
    if marked:
        rows[5].body = _BUILD.replace("            actions[name[4:]] = action\n", _MARKED)
        rows[5].end_line += 2
    state = _state()
    saved = [row.model_copy() for row in rows]
    placed = place_python_registry(state, rows, query, [])
    assert [u.vector_rank for u in placed[:5]] == [1, 8, 9, 6, 2]
    assert [u.score for u in placed] == [u.score for u in rows]
    assert rows == saved
    assert state.body_group == tuple(u.unit_id for u in placed[:4])


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("filters.apply", "other.apply"),
        _QUERY.replace("bottom(rows)", "service.bottom(rows)"),
        _QUERY.replace("bottom(rows)", "bottom(rows) and top(rows)"),
        _QUERY.replace("bottom(rows)", "top(rows)"),
        _QUERY.replace("What does", "Where does"),
        _QUERY.replace("What does", "Which tests cover"),
        _QUERY.replace("`bottom(rows)`", "bottom(rows)"),
        _QUERY.replace("filters.apply", "filters.apply('bottom(request)')"),
    ],
)
def test_only_one_call_in_an_embedded_expression_can_move_a_method(query: str) -> None:
    rows = _rows()
    state = _state()
    assert place_python_registry(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "other",
    [
        "filters.apply('top(sort(rows))', data)",
        "filters.apply('top(rows)[0]', data)",
        "filters.apply('top(rows)', data)",
        "filters.apply(other, data)",
        "top(rows)[0]",
        "top",
        "bottom compared with top",
    ],
)
@pytest.mark.parametrize(("slot", "size"), [(4, 5), (5, 7), (7, 10)])
async def test_the_call_in_setup_must_not_hide_the_requested_operation(
    other: str, slot: int, size: int
) -> None:
    rows = _rows()
    other_call = rows[4].model_copy(
        update={
            "unit_id": "top",
            "symbol": "filters.runtime::Other::run_top"
            if slot == 4
            else "filters.runtime::Filters::run_top",
            "body": "    def run_top(self, rows): return rows[0]\n",
            "start_line": 31,
            "end_line": 31,
        }
    )
    rows.insert(slot, other_call)
    state = _state()
    query = f"I use `filters.apply('bottom(rows)', data)`. What does `{other}` return?"
    ranked = await _order_window(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        rows,
        query=query,
        top_k=size,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert ranked[slot].unit_id == other_call.unit_id
    assert not state.body_group


def test_a_lower_ranked_public_name_keeps_its_slot_when_helpers_move_up() -> None:
    rows = _rows()
    rows[1], rows[7] = rows[7], rows[1]
    rows.insert(
        5,
        rows[4].model_copy(
            update={
                "unit_id": "top",
                "symbol": "filters.runtime::Filters::run_top",
                "body": "    def run_top(self, rows): return rows[0]\n",
                "start_line": 31,
                "end_line": 31,
            }
        ),
    )
    state = _state()
    query = "What does filters.apply('bottom(rows)', data) return for the top row?"
    ranked = place_python_registry(state, rows, query, [])
    assert state.body_group
    assert ranked[5].unit_id == "top"


@pytest.mark.parametrize(
    "other",
    [
        "filters.apply('rows[:2]', data)",
        "filters.apply(other, data)",
        "filters.Apply(other, data)",
        "filters._apply(other, data)",
        "filters.apply",
    ],
)
def test_an_inline_setup_does_not_hide_a_separate_request(other: str) -> None:
    rows = _rows()
    query = f"I used `bottom(rows)` with filters.apply. What does `{other}` return?"
    assert place_python_registry(_state(), rows, query, []) is rows


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("name[4:]", "name[5:]"),
        ("name[4:]", "name[4:7]"),
        ("name[4:]", "alias[4:]"),
        ("= action\n", "= alternative\n"),
        ("methods(cls)", "methods(Other)"),
        ("methods(cls)", "inspect.getmembers(cls, inspect.iscoroutinefunction)"),
        ("methods(cls)", "inspect.getmembers(cls, predicate=inspect.isclass)"),
        ("methods(cls)", "methods(cls, active=True)"),
        ("methods(cls)", "only_external(cls)"),
        ("name.startswith", "key.startswith"),
        ("'run_'", "'get_'"),
        ("continue", "break"),
        ("cls.actions", "other.actions"),
        ("= actions\n", "= defaults\n"),
    ],
)
def test_a_similar_name_without_the_registration_is_insufficient(old: str, new: str) -> None:
    rows = _rows()
    rows[5].body = _BUILD.replace(old, new)
    assert rows[5].body != _BUILD
    assert place_python_registry(_state(), rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "selector",
    [
        "inspect.getmembers(cls)",
        "inspect.getmembers(cls, inspect.isfunction)",
        "inspect.getmembers(cls, predicate=inspect.isfunction)",
    ],
)
def test_public_synchronous_method_selector(selector: str) -> None:
    rows = _rows()
    rows[5].body = _BUILD.replace("methods(cls)", selector)
    state = _state()
    assert place_python_registry(state, rows, _QUERY, [])[1].unit_id == rows[7].unit_id
    assert state.body_group


@pytest.mark.parametrize(
    "result",
    [
        "display(expr)",
        "display(expr, data)",
        "str(expr)",
        "expr",
        "str((expr, data))",
        "expr.format_map(data)",
        "'{}: {}'.format(expr, data)",
        "'{}: {}'.format(expr, data).strip()",
        "format(expr, data)",
        "bytes(expr, data)",
        "int(expr, data)",
        "str(expr, data).strip()",
        "str('{}: {}'.format(expr, data))",
        "display().format(expr, data).strip()",
    ],
)
def test_preserve_the_function_that_processes_the_string_argument(result: str) -> None:
    rows = _rows()
    # A separate hit named format should not be needed for this guard.
    rows.pop(2)
    rows[0].symbol = "filters.runtime::format_message"
    rows[0].body = f"def format_message(expr, data): return {result}\n"
    state = _state()
    query = "What does filters.format_message('bottom(rows)', data) return?"
    assert place_python_registry(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "fault",
    [
        "disabled",
        "scope",
        "partial",
        "expired",
        "hidden",
        "overloaded",
        "class",
        "decorator",
        "missing",
        "owner",
        "namespace",
        "other definition",
        "stale",
        "ambiguous",
    ],
)
def test_unverified_and_incomplete_results_keep_the_original_order(fault: str) -> None:
    rows = _rows()
    hidden = []
    state = _state()
    if fault == "disabled":
        state.fusion_signals = False
    elif fault == "scope":
        state.constrained = True
    elif fault == "expired":
        state.result.budget = Budget(ms=0)
    elif fault == "partial":
        state.result.legs_timed_out.append("lexical")
    elif fault == "hidden":
        hidden.append(rows[7].model_copy(update={"unit_id": "hidden"}))
    elif fault == "overloaded":
        rows[2].symbol = rows[7].symbol + "#2"
    elif fault == "class":
        rows[6].body = _CLASS.replace("Collector", "Other")
    elif fault == "owner":
        rows[7].path = "filters/other.py"
    elif fault == "missing":
        rows[5].elided = True
    elif fault == "decorator":
        rows[5].body = _BUILD.replace("            actions[name[4:]] = action\n", _MARKED)
        rows[5].end_line += 2
        rows[7].body = _METHOD.replace("allows", "checks")
    elif fault == "namespace":
        rows[7].namespace = "elsewhere"
    elif fault == "other definition":
        rows[2].symbol = "filters.runtime::bottom"
    elif fault == "ambiguous":
        state.definition_rows = [{"chunk_id": rows[0].unit_id, "symbol_ids": ["a", "b"]}]
        state.work["named_definitions"] = 1
    elif fault == "stale":
        rows[7].end_line += 1
    assert place_python_registry(state, rows, _QUERY, hidden) is rows
    assert not state.body_group


@pytest.mark.parametrize("index", [5, 7, 8])
def test_a_second_definition_cannot_supply_part_of_a_registered_call(index: int) -> None:
    rows = _rows()
    second = rows[index].model_copy(update={"unit_id": "more", "symbol": rows[index].symbol + "#2"})
    assert place_python_registry(_state(), rows, _QUERY, [second]) is rows


@pytest.mark.parametrize("first", ["'Evaluate an expression.'", "''", "audit(expr)"])
def test_the_entry_point_and_builder_can_have_a_docstring(first: str) -> None:
    rows = _rows()
    rows[0].body = f"def apply(expr, rows):\n    {first}\n    return run(expr, rows)\n"
    rows[0].end_line = 3
    rows[5].body = _BUILD.replace("actions = {}", "'Collect handlers.'\n        actions = {}")
    rows[5].end_line += 1
    state = _state()
    placed = place_python_registry(state, rows, _QUERY, [])
    if first == "audit(expr)":
        assert placed is rows
    else:
        assert [unit.unit_id for unit in placed[:4]] == [rows[i].unit_id for i in (0, 7, 8, 5)]


def test_a_class_method_does_not_match_a_plain_function_selector() -> None:
    rows = _rows()
    rows[5].body = _BUILD.replace("methods(cls)", "inspect.getmembers(cls, inspect.isfunction)")
    rows[7].body = _METHOD.replace("@allows('sequence')", "@classmethod")
    rows[6].body = _CLASS.replace("@allows('sequence')", "@classmethod")
    assert place_python_registry(_state(), rows, _QUERY, []) is rows


def test_another_package_function_cannot_stand_in_for_the_named_entry_point() -> None:
    rows = _rows()
    rows[2].symbol = "filters.runtime::Viewer::format"
    rows[2].body = "    def format(self, expr, data): return display(expr, data)\n"
    state = _state()
    query = "I use filters.apply. What does filters.format('bottom(rows)', data) return?"
    assert place_python_registry(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "path", ["filters/tests/test_api.py", "filters/vendor/example.py", "filters/readme.md"]
)
def test_only_a_production_entry_point_can_identify_a_package(path: str) -> None:
    rows = _rows()
    public = rows.pop(0)
    public.path = path
    public.symbol = path.rpartition(".")[0].replace("/", ".") + "::apply"
    rows.insert(3, public)
    st = _state()
    assert place_python_registry(st, rows, _QUERY, []) is rows
    assert not st.body_group


async def test_keep_the_longest_affordable_prefix_on_a_large_page() -> None:
    rows = _rows()
    rows[0].body = (
        "def apply(expr, rows):\n"
        "    '''Evaluate the expression against the supplied list of rows and return matching rows. "
        "The expression can use top, bottom or sorted.'''\n"
        "    return run(expr, rows)\n"
    )
    rows[0].end_line = 3
    rows[5:5] = [
        rows[1].model_copy(update={"unit_id": f"extra{i}", "symbol": f"filters.runtime::extra{i}"})
        for i in range(SEARCH_MAX_RESULTS - 5)
    ]
    for i, row in enumerate(rows[1:SEARCH_MAX_RESULTS]):
        row.body = (
            f"def {row.unit_id}(values):\n"
            "    if not values:\n        return None\n"
            '    return sorted(values, key=lambda x: x.get("name", ""))\n'
        )
        row.start_line = 44 + 5 * i
        row.end_line = row.start_line + 3
    for rank, unit in enumerate(rows, 1):
        unit.score = round(0.15 / rank, 6)
        unit.vector_rank = rank
        unit.signature = unit.body.splitlines()[0].strip()
    query = "What does filters.apply('bottom(rows)', data) return?"
    st = _state()
    repo = cast(Any, Mock(spec_set=[]))
    ranked = await _order_window(
        repo,
        "o",
        "ns",
        st,
        rows,
        query=query,
        top_k=SEARCH_MAX_RESULTS,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert st.body_group
    cap = 2048
    await _serve_page(
        repo,
        "o",
        "ns",
        st,
        ranked,
        top_k=SEARCH_MAX_RESULTS,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    expected = max(
        size
        for size in range(1, SEARCH_MAX_RESULTS + 1)
        if (page := budget_units(ranked[:size], cap, body_group=(0,))[0])
        and len(page) == size
        and page[0].body
    )
    assert expected > 5
    assert len(st.result.units) == expected
    assert st.result.units[0].body == rows[0].body
    assert st.result.tokens_returned <= cap
    assert st.result.pool == ranked


@pytest.mark.parametrize("entry", range(5))
@pytest.mark.parametrize("method", range(1, 7))
async def test_a_public_spelling_keeps_the_implementation_visible(entry: int, method: int) -> None:
    rows = _rows()
    target = rows.pop(7)
    public = rows.pop(0)
    target.body = target.body.replace(
        "        return self.choose(rows)",
        "        if not rows:\n            return None\n        return self.choose(rows)",
    )
    target.end_line += 2
    rows.insert(entry, public)
    rows.insert(method, target)
    for rank, unit in enumerate(rows, 1):
        unit.score = 1 / rank
        unit.vector_rank = rank
        unit.signature = unit.body.splitlines()[0].strip()
    st = _state()
    query = "What does filters.apply('bottom(rows)', data) return?"
    repo = cast(Any, Mock(spec_set=[]))
    ranked = await _order_window(
        repo,
        "o",
        "ns",
        st,
        rows,
        query=query,
        top_k=5,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    ids = [u.unit_id for u in ranked]
    for named in (public, target):
        assert ids.index(named.unit_id) <= rows.index(named)
    for size, cap in ((5, 430), (7, 590), (5, 500), (4, 385)):
        before, _ = budget_units(rows[:size], cap)
        await _serve_page(
            repo,
            "o",
            "ns",
            st,
            ranked,
            top_k=size,
            bodies="auto",
            token_budget=cap,
            track_path="",
            embedder=None,
            question=query,
        )
        direct = {target.unit_id, public.unit_id}
        assert {u.unit_id for u in before if u.unit_id in direct and u.body} <= {
            u.unit_id for u in st.result.units if u.body
        }, (size, cap)


@pytest.mark.parametrize("slot", range(2, SEARCH_MAX_RESULTS))
async def test_a_later_class_used_by_the_public_function_keeps_its_source(slot: int) -> None:
    rows = _rows()
    rows[0].body = "def apply(expr, rows): return Reader().run(expr, rows)\n"
    for i in range(SEARCH_MAX_RESULTS):
        rows.append(
            rows[1].model_copy(
                update={"unit_id": f"extra{i}", "symbol": f"filters.runtime::extra{i}"}
            )
        )
    rows.insert(
        slot,
        rows[1].model_copy(
            update={
                "unit_id": "Reader",
                "symbol": "filters.runtime::Reader",
                "kind": "class_skeleton",
                "body": "class Reader: ...\n",
                "start_line": 42,
                "end_line": 42,
            }
        ),
    )
    for unit in rows:
        unit.signature = unit.body.splitlines()[0].strip()
    cap = {4: 430, 5: 510}.get(slot, 150 * (slot + 1))
    await _check_entry_source(rows, slot, cap, called_method=True)


@pytest.mark.parametrize(("slot", "cap"), [(4, 400), (5, 500)])
@pytest.mark.parametrize("receiver", ["engine", "engine()"])
async def test_a_method_with_the_entry_points_name_keeps_its_source(
    slot: int, cap: int, receiver: str
) -> None:
    rows = _rows()
    rows[0].body = f"def apply(expr, rows): return {receiver}.apply(expr, rows)\n"
    rows.insert(
        slot,
        rows[4].model_copy(
            update={
                "unit_id": "engine",
                "symbol": "filters.runtime::Engine::apply",
                "body": "    def apply(self, expr, rows): return display(expr, rows)\n",
                "start_line": 33,
                "end_line": 33,
            }
        ),
    )
    await _check_entry_source(rows, slot, cap, called_method=True)


@pytest.mark.parametrize("slot", [1, 2, 3, 4, 5])
async def test_a_late_entry_point_fits_before_larger_helpers(slot: int) -> None:
    rows = _rows()
    rows.insert(slot, rows.pop(0))
    await _check_entry_source(rows, slot, 380 if slot < 5 else 500, called_method=False)


async def _check_entry_source(
    rows: list[CodeUnit], slot: int, cap: int, *, called_method: bool
) -> None:
    for rank, u in enumerate(rows, 1):
        u.score = 1 / rank
        u.vector_rank = rank
    state = _state()
    query = "What does filters.apply('bottom(rows)', data) return?"
    repo = cast(Any, Mock(spec_set=[]))
    ranked = await _order_window(
        repo,
        "o",
        "ns",
        state,
        rows,
        query=query,
        top_k=slot + 1,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    await _serve_page(
        repo,
        "o",
        "ns",
        state,
        ranked,
        top_k=slot + 1,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    if called_method:
        assert not state.body_group
    bodies = {unit.unit_id: unit.body for unit in state.result.units}
    assert bodies[rows[slot].unit_id] == rows[slot].body


@pytest.mark.parametrize("signature", [False, True])
@pytest.mark.parametrize("reader", [False, True])
@pytest.mark.parametrize(("size", "long_doc"), [(5, False), (3, True), (5, True)])
async def test_direct_bodies_survive_the_cost_of_larger_cards(
    reader: bool, signature: bool, size: int, long_doc: bool
) -> None:
    rows = _rows()
    entry = rows[0]
    entry.start_line = 33
    entry.end_line = 35
    entry.body = (
        "def apply(expr, rows):\n"
        "    '''Evaluate the expression on all rows and return an ordered list of results.'''\n"
        "    return run(expr, rows)\n"
    )
    if long_doc:
        entry.body = entry.body.replace(
            "Evaluate the expression on all rows and return an ordered list of results.", "x" * 612
        )
    direct = {"apply"}
    if reader:
        entry.body = entry.body.replace("return run", "return Reader().run")
        rows[1].kind = "class_skeleton"
        rows[1].symbol = "filters.runtime::Reader"
        rows[1].unit_id = "Reader"
        rows[1].body = "class Reader:\n    def run(self, expr, rows): ...\n"
        rows[1].end_line += 1
        if long_doc:
            rows[1].body += "".join(f"    def read{i}(self): ...\n" for i in range(10))
            rows[1].end_line += 10
        direct.add("Reader")
    else:
        rows.insert(4, rows.pop(0))
    for rank, u in enumerate(rows, 1):
        u.score = 1 / rank
        u.vector_rank = rank
        if signature:
            u.signature = u.body.splitlines()[0].strip()
    st = _state()
    query = "What does filters.apply('bottom(rows)', data) return?"
    repo = cast(Any, Mock(spec_set=[]))
    ranked = await _order_window(
        repo,
        "o",
        "ns",
        st,
        rows,
        query=query,
        top_k=5,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert st.body_group
    for cap in range(300, 661, 5):
        before, _ = budget_units(rows[:size], cap)
        await _serve_page(
            repo,
            "o",
            "ns",
            st,
            ranked,
            top_k=size,
            bodies="auto",
            token_budget=cap,
            track_path="",
            embedder=None,
            question=query,
        )
        served = st.result.units
        assert st.result.tokens_returned <= cap
        assert [u.unit_id for u in served] == [u.unit_id for u in ranked[: len(served)]]
        assert st.result.pool == ranked
        assert {u.unit_id for u in before if u.unit_id in direct and u.body} <= {
            u.unit_id for u in served if u.body
        }, cap


@pytest.mark.parametrize("name", ["run", "top", "`top`"])
@pytest.mark.parametrize("prefix", ["run_", "get_", "_find_by_"])
@pytest.mark.parametrize(
    "template",
    [
        "I use {call}. What does {name} return?",
        "Given {call}, what does {name} return?",
        "What does {name} return after {call}?",
        "What does {call} return compared with {name}?",
    ],
)
async def test_the_setup_cannot_take_the_budget_of_a_later_operation(
    name: str, template: str, prefix: str
) -> None:
    rows = _rows()
    rows[1], rows[7] = rows[7], rows[1]
    rows.insert(
        5,
        rows[4].model_copy(
            update={
                "unit_id": "top",
                "symbol": f"filters.runtime::Filters::{prefix}top",
                "body": f"    def {prefix}top(self, rows): return list(sorted(rows, key=lambda x: x['score'], reverse=True)[:3])\n",
                "start_line": 31,
                "end_line": 31,
            }
        ),
    )
    if name == "run":
        rows[5].unit_id = "run"
        rows[5].symbol = "filters.runtime::run"
        rows[5].body = (
            "def run(expr, rows):\n    op = parse(expr)\n"
            "    if op: return Filters.actions[op.key](Filters(), rows)\n    return []\n"
        )
        rows[5].end_line = rows[5].start_line + 3
    for rank, u in enumerate(rows, 1):
        u.score = 1 / rank
        u.vector_rank = rank
    state = _state()
    query = template.format(call="filters.apply('bottom(rows)', data)", name=name)
    repo = cast(Any, Mock(spec_set=[]))
    ranked = await _order_window(
        repo,
        "o",
        "ns",
        state,
        rows,
        query=query,
        top_k=6,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    cap = 500
    assert budget_units(rows[:6], cap)[0][5].body == rows[5].body
    await _serve_page(
        repo,
        "o",
        "ns",
        state,
        ranked,
        top_k=6,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert not state.body_group
    assert state.result.units[5].body == rows[5].body


def test_the_readers_class_keeps_its_slot_ahead_of_a_second_helper() -> None:
    rows = _rows()
    rows[0].body = "def apply(expr, rows): return Reader().run(expr, rows)\n"
    rows[1].kind = "class_skeleton"
    rows[1].symbol = "filters.runtime::Reader"
    rows[1].body = "class Reader: ...\n"
    rows[7].body = _METHOD.replace("self.choose(rows)", "self.finish(self.choose(rows))")
    rows.append(
        rows[8].model_copy(
            update={
                "unit_id": "finish",
                "symbol": "filters.runtime::Filters::finish",
                "body": "    def finish(self, value): return str(value)\n",
                "start_line": 30,
                "end_line": 30,
            }
        )
    )
    state = _state()
    placed = place_python_registry(state, rows, _QUERY, [])
    assert [u.unit_id for u in placed[:5]] == [rows[i].unit_id for i in (0, 1, 7, 8, 5)]
    assert state.body_group == tuple(rows[i].unit_id for i in (0, 7, 8, 5))


@pytest.mark.parametrize("other", [False, True])
async def test_a_competing_module_keeps_its_place_after_file_decay(other: bool) -> None:
    rows = _rows()
    query = "What does filters.apply('bottom(rows)', data) return?"
    if other:
        query = "I use filters.apply('bottom(rows)', data). What does top return?"
    else:
        rows[0].body = "def apply(expr, rows): return message(expr, rows)\n"
    rows.insert(
        5,
        rows[4].model_copy(
            update={
                "unit_id": "protected",
                "score": 1 / 6,
                "vector_rank": 6,
                "path": "filters/other.py",
                "symbol": "filters.other::Other::run_top" if other else "filters.other::message",
                "body": "    def run_top(self, rows): return rows[0]\n"
                if other
                else "def message(expr, rows): return str((expr, rows))\n",
            }
        ),
    )
    state = _state()
    ranked = await _order_window(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        rows,
        query=query,
        top_k=5,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert ranked[2].unit_id == "protected"
    assert not state.body_group


@pytest.mark.parametrize("refill", [True, False])
async def test_page_size_keeps_the_same_prefix_and_honors_the_budget(refill: bool) -> None:
    repo = cast(Any, Mock(spec_set=[]))
    rows = _rows()
    if refill:
        rows.append(rows[1].model_copy(update={"unit_id": "repeat"}))
    for size in [1, 2, 5, len(rows)]:
        state = _state()
        ranked = await _order_window(
            repo,
            "o",
            "ns",
            state,
            rows,
            query=_QUERY,
            top_k=size,
            path_prefix="",
            sort_by="score",
            min_fan_in=0,
            exclude_unit_ids=None,
            allow_forwarded=True,
        )
        assert [u.vector_rank for u in ranked[:5]] == (
            [1, 2, 3, 4, 5] if refill else [1, 8, 9, 6, 2]
        )
        _, budget = budget_units(ranked[:size], 0, bodies="none")
        await _serve_page(
            repo,
            "o",
            "ns",
            state,
            ranked,
            top_k=size,
            bodies="auto",
            token_budget=budget,
            track_path="",
            embedder=None,
            question=_QUERY,
        )
        assert state.result.tokens_returned <= budget
        assert state.result.pool == ranked
