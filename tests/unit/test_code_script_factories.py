"""Use a factory's returned functions as evidence for behavior questions."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _POOL_KEEP, CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.deadline import Budget
from server.code.domain.extract import bounded_parse
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units


def _unit(name: str, body: str, *, path: str = "src/menu.ts", start: int = 1) -> CodeUnit:
    return CodeUnit(
        unit_id=name,
        symbol=f"src.menu::{name}",
        path=path,
        kind="function",
        start_line=start,
        end_line=start + len(body.splitlines()) - 1,
        body=body,
        via="both",
    )


def _state(*, named: bool = False) -> _SearchState:
    state = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    if named:
        state.work["named_definitions"] = 1
        state.definition_rows = [
            dict(chunk_id="createTools", symbol_ids=["factory"], kind="function")
        ]
    return state


_FACTORY = """export default function createTools(tasks, report) {
  const tools = {};
  for (const key in tasks) {
    if (typeof tasks[key] === 'function') {
      tools[key] = makeTool(tasks[key], report);
    }
  }
  return tools;
}"""
_CALLBACK = """function makeTool(task, report) {
  return function (event) { return report(task(event)); };
}"""
_TOOL_QUERY = "I pass createTools a JavaScript object with a function repaint. What does its repaint() return?"


def _tools(
    source: str = _FACTORY, helper: str = _CALLBACK, path: str = "src/menu.ts"
) -> list[CodeUnit]:
    lead = _unit("createTools", source, path=path, start=20)
    noise = [_unit(f"item{i}", "function item() {}", path="lib/other.ts") for i in range(6)]
    callback = _unit("makeTool", helper, path=path)
    rows = [lead, *noise, callback]
    for i, unit in enumerate(rows):
        unit.score = 1 / (i + 1)
        unit.vector_rank = i + 1
    return rows


@pytest.mark.parametrize("path", ["src/menu.ts", "src/menu.js"])
async def test_an_object_of_callbacks_keeps_the_factory_and_its_closure(path: str) -> None:
    helper = _CALLBACK
    if path.endswith(".ts"):
        helper = "function makeTool<T extends Task>(task: T, report: Report) { return (e: Event) => report(task(e)); }"
    rows = _tools(helper=helper, path=path)
    original = [u.model_copy() for u in rows]
    state = _state(named=True)
    ranked = await _order_window(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        rows,
        query=_TOOL_QUERY,
        top_k=2,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert state.result.pool == ranked
    assert [u.unit_id for u in ranked] == [
        "createTools",
        "makeTool",
        *(u.unit_id for u in rows[1:-1]),
    ]
    assert state.body_group == ("createTools", "makeTool")
    assert [u.score for u in ranked] == [u.score for u in original]
    assert ranked[1].vector_rank == len(rows)
    assert rows == original


@pytest.mark.parametrize(
    ("branch", "second"),
    [
        ("if (tasks.repaint) return builtins();", "builtins"),
        ("switch (tasks.kind) { case 0: return; }", "builtins"),
        ("function inner() { return builtins(); }", "makeTool"),
        ("if (typeof tasks === 'function') return makeTool(tasks, report);", "makeTool"),
    ],
)
async def test_an_early_return_can_change_which_implementation_runs(
    branch: str, second: str
) -> None:
    rows = _tools(_FACTORY.replace("const tools", f"{branch}\n  const tools"))
    rows[1] = _unit("builtins", "function builtins() { return { repaint }; }", start=9)
    rows[1].score = 0.5
    state = _state(named=True)
    ranked = await _order_window(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        rows,
        query=_TOOL_QUERY,
        top_k=2,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert [u.unit_id for u in ranked[:2]] == ["createTools", second]
    assert bool(state.body_group) is (second == "makeTool")


async def test_the_slot_of_an_explicit_name_is_pinned() -> None:
    rows = _tools()
    namesake = _unit("createTools", "function createTools() {}", path="tests/menu.test.ts")
    namesake.unit_id = "test"
    rows.insert(6, namesake)
    state = _state(named=True)
    ranked = await place_related(state, rows, "How does createTools(tasks) build its result?", [])
    assert state.body_group == ("createTools", "makeTool")
    assert ranked[6] is namesake


@pytest.mark.parametrize(
    "source",
    [
        _FACTORY.replace("tasks, report", "tasks, makeTool"),
        _FACTORY.replace("const tools", "const makeTool = other; const tools"),
        _FACTORY.replace("makeTool(", "api.makeTool("),
        _FACTORY.replace("tools[key] =", "other[key] ="),
        _FACTORY.replace("return tools", "return other"),
        _FACTORY.replace("tools[key] =", "// tools[key] ="),
        _FACTORY.replace("tools[key] =", "const unused = () => tools[key] ="),
        _FACTORY.replace("tools[key] =", "const unused ="),
    ],
)
async def test_the_helper_must_supply_the_returned_property(source: str) -> None:
    rows = _tools(source)
    assert await place_related(_state(named=True), rows, _TOOL_QUERY, []) is rows


@pytest.mark.parametrize(
    "query",
    [
        "Where is createTools defined? What does it return?",
        "Which tests check what createTools returns?",
        "What does code that calls createTools return?",
        "What does createTools return compared to fetchItems()?",
        "How does createTools work? What does Other.repaint() return?",
        "How does createTools change makeTool?",
    ],
)
async def test_lookups_and_other_explicit_targets_keep_their_order(query: str) -> None:
    rows = _tools()
    assert await place_related(_state(named=True), rows, query, []) is rows


async def test_a_missing_or_ambiguous_closure_keeps_the_page() -> None:
    rows = _tools()
    assert await place_related(_state(named=True), rows, _TOOL_QUERY, [rows[-1]]) is rows
    assert (
        await place_related(_state(named=True), rows, _TOOL_QUERY, [], allow_callback=False) is rows
    )
    changes: list[dict[str, object]] = [
        {"body": "function makeTool(task) {\n return task;\n}"},
        {"path": "other/menu.ts"},
        {"elided": True},
        {"start_line": 22, "end_line": 24},
    ]
    for change in changes:
        rows = _tools()
        rows[-1] = rows[-1].model_copy(update=change)
        assert await place_related(_state(named=True), rows, _TOOL_QUERY, []) is rows


@pytest.mark.parametrize("target", ["makeTool", "createTools"])
@pytest.mark.parametrize("kind", ["function", "other"])
async def test_a_write_elsewhere_in_the_module_can_replace_either_binding(
    target: str,
    kind: str,
) -> None:
    rows = _tools(path="src/menu.js")
    extra = _unit(
        "replace",
        f"{target} = (task, report) => event => task(event);",
        path=rows[0].path,
        start=10,
    )
    extra.kind = kind
    if kind == "other":
        extra.symbol = ""
    rows[1] = extra
    st = _state(named=True)
    assert await place_related(st, rows, _TOOL_QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("duplicate", ["makeTool", "createTools"])
@pytest.mark.parametrize("hidden", [False, True])
async def test_a_numbered_declaration_can_replace_a_factory_or_its_helper(
    duplicate: str,
    hidden: bool,
) -> None:
    rows = _tools(path="src/menu.js")
    body = f"function {duplicate}() {{ return () => 42; }}"
    extra = _unit(duplicate + "#2", body, path=rows[0].path, start=60)
    if not hidden:
        rows[1] = extra
    state = _state(named=True)
    assert await place_related(state, rows, _TOOL_QUERY, [extra] if hidden else []) is rows
    assert not state.body_group


_SETUP = """export function buildCanvas(paint) {
  const visible = true;
"""
_METHOD = """  function refreshView(frame) {
    if (visible) paint(frame);
  }
  const canvas = { refreshView };
  return canvas;
}"""
_VIEW_QUERY = "I call canvas.refreshView(frame). Which callbacks run before refreshView returns?"


def _canvas(tail: str = _METHOD) -> tuple[list[CodeUnit], list[CodeUnit]]:
    interface = _unit(
        "Canvas",
        "/** " + "abc " * 160 + "*/\ninterface Canvas { refreshView(frame: Frame): void; }",
    )
    interface.kind = "class_skeleton"
    start = _unit("buildCanvas", _SETUP, start=10)
    start.unit_id = "start"
    end = _unit("buildCanvas", tail, start=start.end_line + 1)
    end.body = continuation_prefix("//") + "export function buildCanvas(\n" + end.body
    return [interface, end], [start]


@pytest.mark.parametrize(
    ("following", "rival", "prefer"),
    [
        ("", "", True),
        (", zoom: paint", "", True),
        (", [actions.REFRESH]: noop", "", False),
        (", [actions.REFRESH]() {}", "", False),
        (", get [actions.REFRESH]() { return noop }", "", False),
        (", [eventName]: noop", "", False),
        (", 'refresh\\x56iew': noop", "", False),
        (", 'refreshView': noop", "", False),
        (", ...defaults", "", False),
        ("", "const refreshView = x => save(x); return { refreshView };", False),
        ("", "return { refreshView(frame) { save(frame) } };", False),
        ("", "return { refreshView: save };", False),
    ],
)
async def test_an_overwritten_property_cannot_take_the_space_of_the_interface(
    following: str,
    rival: str,
    prefer: bool,
) -> None:
    rows, first = _canvas(_METHOD.replace("{ refreshView }", "{ refreshView" + following + " }"))
    rows[0].path = "src/types.ts"
    first[0].body = first[0].body.replace("true;", "true; // Used by refreshView.")
    tail = [
        _unit(f"item{i}", "function item() {}", path="lib/other.ts")
        for i in range(_POOL_KEEP - len(rows))
    ]
    if rival:
        tail[0] = _unit("other", "function other() {" + rival + "}", path="src/other.ts")
    pool = rows + tail + first
    for i, row in enumerate(pool):
        row.score = 1 / (i + 1)
        row.vector_rank = i + 1
    state = _state()
    ranked = await _order_window(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        pool,
        query=_VIEW_QUERY,
        top_k=2,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert [u.unit_id for u in ranked[:2]] == ["Canvas", "buildCanvas"]
    assert state.result.pool == ranked[:_POOL_KEEP]
    assert state.body_group == (("buildCanvas",) if prefer else ())
    cap = budget_units(rows, 0)[1] - 1
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        ranked,
        top_k=2,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_VIEW_QUERY,
    )
    assert state.result.units[0].elided is prefer
    assert state.result.units[1].elided is not prefer
    assert state.result.tokens_returned <= cap


@pytest.mark.parametrize("kind", ["other", "class_skeleton"])
@pytest.mark.parametrize("ext", ["ts", "tsx", "jsx", "mjs", "vue", "svelte", "astro"])
async def test_a_second_object_can_bind_the_requested_method(kind: str, ext: str) -> None:
    rows, first = _canvas()
    obj = _unit("canvas", "export const canvas = { refreshView: paint };", path=f"src/view.{ext}")
    obj.kind = kind
    if kind == "other":
        obj.symbol = ""
    rows.append(obj)
    st = _state()
    assert await place_related(st, rows, _VIEW_QUERY, first) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "source",
    [
        "export class Canvas { refreshView(frame) { return this.onRefresh(frame); } }",
        "class Canvas { refreshView(frame) {} }",
        "interface Canvas { panel: { refreshView(frame: Frame): void } }",
        "interface Canvas { refreshView(): string; refreshView(x: Frame): void; }",
    ],
)
async def test_a_class_or_an_unrelated_signature_keeps_the_outline(source: str) -> None:
    rows, duplicates = _canvas()
    rows[0].body = rows[0].body.splitlines()[0] + "\n" + source
    state = _state()
    assert await place_related(state, rows, _VIEW_QUERY, duplicates) is rows
    assert not state.body_group
    cap = budget_units(rows, 0)[1] - 1
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        rows,
        top_k=2,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_VIEW_QUERY,
    )
    assert state.result.units[0].body == rows[0].body
    assert state.result.units[1].elided


@pytest.mark.parametrize("typed", [False, True])
async def test_a_tight_page_prefers_the_implementation_inside_the_factory(typed: bool) -> None:
    rows, duplicates = _canvas()
    if typed:
        rows[1].body = rows[1].body.replace("refreshView };", "refreshView } as unknown as Canvas;")
    else:
        rows[0].path = "src/menu.d.ts"
        for row in [*rows[1:], *duplicates]:
            row.path = "src/menu.js"
    state = _state()
    ranked = await place_related(state, rows, _VIEW_QUERY, duplicates)
    assert ranked == rows
    assert state.body_group == ("buildCanvas",)
    cap = budget_units(rows, 0)[1] - 1
    assert budget_units(rows, cap)[0][1].elided
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        state,
        ranked,
        top_k=2,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_VIEW_QUERY,
    )
    assert state.result.units[0].elided
    assert state.result.units[1] == rows[1]
    assert state.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "gap",
        "shadow",
        "key",
        "comment",
        "owner",
        "lookup",
        "other",
        "early_return",
        "ambiguous",
        "outline",
        "hidden",
    ],
)
async def test_a_method_needs_one_complete_factory_returning_that_binding(case: str) -> None:
    query = _VIEW_QUERY
    rows, duplicates = _canvas()
    if case == "missing":
        duplicates.clear()
    elif case == "gap":
        duplicates[0].end_line -= 1
    elif case == "shadow":
        rows, duplicates = _canvas(
            _METHOD.replace("const canvas", "refreshView = other; const canvas")
        )
    elif case == "key":
        rows, duplicates = _canvas(_METHOD.replace("{ refreshView }", "{ refreshView: noop }"))
    elif case == "comment":
        rows, duplicates = _canvas(
            _METHOD.replace("function refreshView", "/* function refreshView").replace(
                "const canvas", "*/ const canvas"
            )
        )
    elif case == "owner":
        query = query.replace("canvas.", "other.")
    elif case == "lookup":
        query = "Where is canvas.refreshView(frame) defined? What does it return?"
    elif case == "other":
        query += " How does it compare to panel.redraw()?"
    elif case == "early_return":
        rows, duplicates = _canvas(
            _METHOD.replace("const canvas", "if (visible) return other; const canvas")
        )
    elif case == "outline":
        rows[0].body = "interface Canvas {\n/* refreshView(frame) */ }"
    elif case == "hidden":
        duplicates.append(
            _unit("createBoard", "function createBoard() { function refreshView() {} }")
        )
    else:
        rows.append(_unit("refreshView", "function refreshView() {}"))
    state = _state()
    assert await place_related(state, rows, query, duplicates) is rows
    assert not state.body_group


@pytest.mark.parametrize("interface", [False, True])
async def test_a_factory_that_uses_the_last_millisecond_cannot_start_another_parse(
    monkeypatch: pytest.MonkeyPatch, interface: bool
) -> None:
    from server.code.app.search import script_factories
    from server.code.app.search.script_evidence import parse_script

    state = _state(named=not interface)
    deadline = state.result.budget = Budget(10_000)

    def expire(path: str, data: bytes) -> object:
        result = parse_script(path, data)
        deadline.ms = 0
        return result

    calls = Mock(side_effect=expire)
    monkeypatch.setattr(script_factories, "parse_script", calls)
    rows, duplicates = _canvas() if interface else (_tools(), [])
    query = _VIEW_QUERY if interface else _TOOL_QUERY
    assert await place_related(state, rows, query, duplicates) is rows
    assert state.result.partial
    calls.assert_called_once()


async def test_the_optional_parse_respects_the_request_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = Mock(side_effect=bounded_parse.ParseTimeout("busy"))
    monkeypatch.setattr(bounded_parse, "parse", parser)
    rows = _tools()
    state = _state(named=True)
    state.result.budget = Budget(0)
    assert await place_related(state, rows, _TOOL_QUERY, []) is rows
    assert state.result.partial
    parser.assert_not_called()
    assert await place_related(_state(named=True), rows, _TOOL_QUERY, []) is rows
    parser.assert_called_once()
