"""The requested member can fit beside its interface when the whole factory cannot."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_script_factories import _VIEW_QUERY, _state, _unit

_DECL = """export interface Canvas {
  /** Repaint the current frame and alert listeners synchronously. */
  refreshView(frame: Frame): void
  subscribe(callback: Listener): Unsubscribe
}"""
_START = """export function makeSurface(wrap?: Decorator): Canvas {
  if (typeof wrap !== "undefined") {
    return wrap(makeSurface)()
  }
  const listeners = new Set<Listener>()
"""
_FN = """  function refreshView(frame: Frame) {
    paint(frame)
    listeners.forEach(callback => callback(frame))
  }
"""
_END = (
    _FN
    + """  const canvas = { refreshView, subscribe }
  return canvas
}"""
)


def _fixture() -> tuple[_SearchState, list[CodeUnit]]:
    st = _state()
    interface = _unit("Canvas", _DECL, start=51)
    interface.kind = "class_skeleton"
    interface.body = "/** " + "The rendering API. " * 20 + "*/\n" + _DECL
    first = _unit("makeSurface", _START, start=120)
    first.unit_id = "first"
    body = _unit("makeSurface", "  // " + "Details. " * 70 + "\n" + _END, start=first.end_line + 1)
    body.body = continuation_prefix("//") + "export function makeSurface(\n" + body.body
    st.script_parts = [first]
    return st, [interface, body, _unit("repaint", "function repaint() {}", start=22)]


async def _show(
    st: _SearchState, rows: list[CodeUnit], query: str, cap: int, *, bodies: str = "auto"
) -> None:
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "n",
        st,
        rows,
        top_k=len(rows),
        token_budget=cap,
        bodies=bodies,
        track_path="",
        embedder=None,
        question=query,
    )


@pytest.mark.parametrize("keep_intro", [False, True])
async def test_a_complete_nested_declaration_keeps_the_public_api_and_the_other_members(
    keep_intro: bool,
) -> None:
    st, rows = _fixture()
    untouched = [u.model_copy() for u in rows]
    cap = budget_units(rows, 0, bodies="none")[1] + (153 if keep_intro else 136)
    before, _ = budget_units(rows, cap)
    assert before[0].body and before[1].elided and before[2].body
    await _show(st, rows, _VIEW_QUERY, cap)
    api, member, other = st.result.units
    assert api.body == (rows[0].body if keep_intro else _DECL)
    assert (api.start_line, api.end_line) == (rows[0].start_line, rows[0].end_line)
    assert member.body == _FN
    assert (member.start_line, member.end_line) == (rows[1].start_line + 1, rows[1].start_line + 4)
    assert member.granularity == "window" and not member.elided
    assert member.next == before[1].next
    assert other == before[2] and rows == untouched
    assert not st.body_group and not st.named_method_id
    assert st.result.tokens_returned == sum(map(estimate_unit_tokens, st.result.units)) <= cap


@pytest.mark.parametrize("local", [False, True])
async def test_a_symbol_used_by_two_object_literals_can_also_be_a_local_string(local: bool) -> None:
    st, rows = _fixture()
    api, unit, _ = rows
    api.body = api.body.replace(
        "subscribe(callback: Listener): Unsubscribe", "[Symbol.iterator](): Iterator"
    )
    unit.body = unit.body.replace("refreshView, subscribe", "refreshView, [key]: iterator")
    setup = 'const key = "refreshView"; ' if local else ""
    unit.body = unit.body.replace(
        "  // Details.", setup + "const other = { [key]: iterator }; // Details."
    )
    cap = budget_units(rows, 0, bodies="none")[1] + 160
    before, _ = budget_units(rows, cap)
    assert before[0].body and before[1].elided
    await _show(st, rows, _VIEW_QUERY, cap)
    assert st.result.units[1].body == ("" if local else _FN)


@pytest.mark.parametrize(
    "case",
    [
        "lookup",
        "typed",
        "other",
        "whole",
        "oversize",
        "cards",
        "named",
        "gap",
        "input",
        "method",
        "missing",
        "competing",
        "two",
        "moved",
        "different",
        "shadow",
        "write",
        "docs",
        "foreign",
        "second",
        "topic",
        "owner",
        "overload",
        "spread",
        "generic",
        "quoted",
        "computed",
        "too_many",
        "ambiguous",
        "guard",
        "overlap",
        "unrelated",
        "intro",
    ],
)
async def test_an_unrelated_or_incomplete_declaration_keeps_the_page(case: str) -> None:
    st, rows = _fixture()
    assert st.script_parts
    first = st.script_parts[0]
    outline, unit, _ = rows
    query = _VIEW_QUERY
    bodies = "auto"
    cap = budget_units(rows, 0, bodies="none")[1] + 136
    if case == "lookup":
        query = "Where do I find canvas.refreshView(frame)?"
    elif case == "typed":
        first.body = first.body.replace(": Canvas", ": Other")
    elif case == "other":
        first.body = first.body.replace("return wrap(makeSurface)()", "return other")
    elif case == "whole":
        cap = 2000
    elif case == "oversize":
        unit.body = unit.body.replace("paint(frame)", 'paint("' + "x" * 2000 + '")')
    elif case == "cards":
        bodies = "none"
    elif case == "named":
        st.definition_rows = [{"chunk_id": unit.unit_id}]
    elif case == "gap":
        first.end_line -= 1
    elif case == "input":
        query = "If I pass canvas.refreshView(frame) to lib.render(x), which callbacks run?"
    elif case == "method":
        unit.body = unit.body.replace("function refreshView", "function reload")
    elif case == "missing":
        st.script_parts = []
    elif case == "competing":
        rows.append(unit.model_copy(update={"unit_id": "copy", "path": "src/other.ts"}))
    elif case == "two":
        unit.body = unit.body.replace("paint(frame)", "refreshView(frame)")
    elif case == "moved":
        unit.body = unit.body.replace("{ refreshView,", "{ repaint,")
    elif case == "different":
        unit.body = unit.body.replace("return canvas", "return other")
    elif case == "shadow":
        unit.body = unit.body.replace("const canvas", "refreshView = noop; const canvas")
    elif case == "write":
        unit.body = unit.body.replace("return canvas", "canvas.refreshView = noop; return canvas")
    elif case == "docs":
        outline.body = outline.body.replace("The rendering API.", "refreshView details.", 1)
    elif case == "foreign":
        first.namespace = "foreign"
    elif case == "second":
        query += " What does screen.draw(frame) return?"
    elif case == "topic":
        query = "Which tests cover canvas.refreshView(frame)?"
    elif case == "owner":
        query = query.replace("canvas.", "image.")
    elif case == "overload":
        outline.body = outline.body.replace("subscribe", "refreshView")
    elif case == "spread":
        unit.body = unit.body.replace("refreshView, subscribe", "refreshView, ...other")
    elif case == "generic":
        first.body = first.body.replace(": Canvas", ": Canvas | Other")
    elif case == "quoted":
        unit.body = unit.body.replace("refreshView, subscribe", "refreshView, 'refreshView': noop")
    elif case == "computed":
        unit.body = unit.body.replace("refreshView, subscribe", "refreshView, [key]: subscribe")
    elif case == "too_many":
        unit.body = unit.body.replace("Details.", "refreshView refreshView")
    elif case == "ambiguous":
        unit.body = unit.body.replace("Details.", "makeSurface makeSurface")
    elif case == "guard":
        first.body = first.body.replace('typeof wrap !== "undefined"', "wrap === mode")
    elif case == "overlap":
        first.start_line += 1
        first.end_line += 1
    elif case == "unrelated":
        unit.body = unit.body.replace("  function refreshView", "  init(); function refreshView")
    elif case == "intro":
        outline.body = outline.body.replace("/**", "/** introduction */ let extra; /**", 1)
    expected = budget_units(rows, cap, bodies=bodies)
    await _show(st, rows, query, cap, bodies=bodies)
    assert (st.result.units, st.result.tokens_returned) == expected
