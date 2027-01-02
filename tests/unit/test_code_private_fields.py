"""Restore the returned calculation without displacing the source already on the page."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.risk import apply_staged, reserve_for
from server.code.app.search.handler import _charge_annotations
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_related_methods import _state

_QUERY = (
    "I run `const task = new Queue({limit: 4})` then `task.submit(7, {report})`. "
    "What is `report.result` afterward?"
)
_LONG = (
    "My Node.js app uses `const task = new Queue({limit: 4})`. "
    "I run `const report = {}; task.submit(7, {report})`. "
    "What are report.result and report.refused?"
)
_ENTRY = """  submit(n, options) {
    const { report } = options;
    const reply = this.#accept(n, options, report);
    this.last = reply;
    return reply;
  }
"""
_HELPER = """  #accept(n, options, report) {
    const size = n * 2;
    if (size > this.limit) {
      // The caller sees the reason.
      if (report) {
        report.result = 'full';
        report.refused = true;
      }
      return false;
    }
    report.result = 'ok';
    return true;
  }
"""


def _rows(*, long: bool = False, ext: str = "ts") -> list[CodeUnit]:
    def unit(name: str, body: str, start: int) -> CodeUnit:
        return CodeUnit(
            unit_id=name or "class",
            path="src/queue." + ext,
            symbol="src.queue::Queue" + ("::" + name if name else ""),
            kind="function" if name else "class_skeleton",
            body=body,
            start_line=start,
            end_line=start + body.count("\n") - 1,
            via="both",
        )

    private = _HELPER
    if long:
        private = private.replace("    return true;", "    save(n);\n" * 80 + "    return true;")
    helper = unit("#accept", private, 28)
    wrapper = unit("submit", _ENTRY, 20)
    if long:
        wrapper.body = "/** " + "Details. " * 80 + "*/\n" + wrapper.body
    outline = unit(
        "", "export class Queue {\n  submit(n, options) {\n  #accept(n, options, report) {\n}\n", 1
    )
    outline.end_line = helper.end_line + 1
    return [outline, helper, wrapper]


async def _reply(
    rows: list[CodeUnit],
    query: str = _QUERY,
    *,
    long: bool = False,
    defer: bool = True,
    st: _SearchState | None = None,
) -> _SearchState:
    st = st or _state()
    st.result.pool = rows.copy()
    page = rows[:3]
    cards, _ = budget_units(page, 0, bodies="none")
    budget = sum(map(estimate_unit_tokens, [page[0], cards[1], cards[2] if long else page[2]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        rows,
        top_k=3,
        bodies="auto",
        token_budget=budget,
        question=query,
        track_path="",
        embedder=None,
        defer_body=defer,
    )
    assert st.result.pool == rows
    assert (st.result.units, st.result.tokens_returned) == budget_units(page, budget)
    return st


@pytest.mark.parametrize("ext", ["ts", "js"])
async def test_an_elided_private_result_can_use_the_unspent_annotation_reserve(ext: str) -> None:
    rows = _rows(ext=ext)
    res = (await _reply(rows)).result
    assert res.units[1].elided and res.units[2].body
    assert res.deferred_source
    res.units[1].amp = 9
    res.units[2].callees = [{"path": rows[1].path, "name": rows[1].symbol, "line": 22}]
    before = res.units
    budget = res.tokens_returned + 195
    _charge_annotations(res, spent=30, reserve=195, token_budget=budget)
    assert res.units[1].body == _HELPER and not res.units[1].elided
    assert res.units[1].amp == 9
    assert res.units[0] is before[0] and res.units[2] is before[2]
    assert res.tokens_returned <= budget
    assert res.tokens_returned >= sum(map(estimate_unit_tokens, res.units))


async def test_a_guarded_return_shows_the_call_and_the_deciding_branch() -> None:
    rows = _rows(long=True)
    res = (await _reply(rows, _LONG, long=True)).result
    assert res.units[1].elided and res.units[2].elided
    assert res.deferred_source
    budget = res.tokens_returned + 200
    _charge_annotations(res, spent=12, reserve=200, token_budget=budget)
    assert res.tokens_returned <= budget
    result, unit = res.units[1], rows[1]
    assert result.granularity == "preview"
    assert (result.start_line, result.end_line) == (unit.start_line, unit.end_line)
    assert result.next == f"code.symbol name={unit.symbol}"
    assert res.units[2].body == _ENTRY and res.units[2].granularity == "unit"
    assert res.units[1].body == "".join(
        f"{n}\t{line}" for n, line in enumerate(_HELPER.splitlines(True), 28) if n <= 37 and n != 31
    )


async def test_the_private_method_can_unpack_the_options_after_an_earlier_call() -> None:
    rows = _rows()
    rows[0].symbol += "#2"
    rows[0].body = "// … continued from " + rows[0].body
    rows[1].body = _HELPER.replace(
        "options, report) {", "options, previous) {\n    const { report = previous } = options;"
    )
    rows[1].end_line += 1
    rows[0].end_line += 1
    query = _QUERY.replace(" then ", ". I use `task.clear('previous')`, then ")
    res = (await _reply(rows, query)).result
    assert res.deferred_source
    _charge_annotations(res, spent=15, reserve=204, token_budget=res.tokens_returned + 204)
    assert res.units[1].body == rows[1].body


async def test_a_runtime_qualifier_that_names_a_real_file_is_still_a_file_request() -> None:
    rows = _rows(long=True)
    for unit in rows:
        unit.path = "src/Code.js"
    res = (await _reply(rows, _LONG.replace("Node.js", "Code.js"), long=True)).result
    assert not res.deferred_source


@pytest.mark.parametrize(
    "question",
    [
        _QUERY.replace("new Queue", "new Job"),
        _QUERY.replace("task.submit", "other.submit"),
        _QUERY.replace("task.submit", "task = other; task.submit"),
        _QUERY.replace("task.submit", "task.submit = other; task.submit"),
        _QUERY.replace("task.submit", "task.submit(3, {report}); task.submit"),
        _QUERY.replace("{report}", "{another}"),
        _QUERY.replace("{report}", "{report: other}"),
        _QUERY.replace("{report}", "{report}, {other}"),
        _QUERY.replace("{report}", "report, {other}"),
        _QUERY.replace("{report}", "other, {report}"),
        _QUERY.replace("{report}", "report, {report}"),
        _QUERY.replace("{report}", "{report, ...other}"),
        _QUERY.replace("{report}", "{report, report: other}"),
        _QUERY.replace("7,", "...values,"),
        _QUERY.replace(" then ", " then `other.run()` and "),
        _QUERY.replace(" then ", " then `const task = new Queue()` and "),
        _QUERY.replace(" then ", " then `const report = other` and "),
        _QUERY.replace(" then ", ". What about this? In another example, "),
        _QUERY.replace("task.submit", "task` and `.submit"),
        _QUERY.replace("task.submit", "task.submit(1); other.run(); task.submit"),
        _QUERY.replace("const task", "`const task"),
        _QUERY.replace("`report.result", "report.result"),
        _QUERY.replace("report.result", "report.unrelated"),
        _QUERY.replace("report.result", "other.result"),
        _QUERY + " Where is submit defined?",
        "In `queue.ts`, " + _QUERY,
        _LONG.replace("Node.js", "`Code.js`"),
        _LONG.replace("Node.js", "src/Code.js"),
    ],
)
async def test_ambiguous_inputs_and_file_requests_keep_the_cards(question: str) -> None:
    assert not (await _reply(_rows(), question)).result.deferred_source


@pytest.mark.parametrize(
    ("slot", "old", "new"),
    [
        (2, "this.#accept", "other.#accept"),
        (2, "this.#accept", "false && this.#accept"),
        (2, "this.#accept", "() => this.#accept"),
        (2, "return reply", "return reply + 1"),
        (2, "this.last = reply;", "if (!n) return 0;"),
        (2, "options, report)", "options, other)"),
        (2, "options, report)", "report, options)"),
        (2, "options, report)", "options, ...items, report)"),
        (2, "{ report } = options", "report = {}"),
        (2, "{ report } = options", "{ report } = n"),
        (2, "{ report } = options", "{ other: report } = options"),
        (2, "submit(n, options)", "submit(options, n)"),
        (2, "submit(", "static submit("),
        (1, "#accept", "#decline"),
        (1, "report.result", "another.result"),
        (1, "report.result", "/* report.result */ other.result"),
        (1, "report.result", "report.resultText"),
        (1, "report.result =", "report.result ==="),
        (1, "report.result =", "report = {}; report.result ="),
        (1, "report.result =", "const f = () => report.result ="),
        (0, "class Queue", "interface Queue"),
    ],
)
async def test_a_returned_call_must_write_the_requested_field(
    slot: int, old: str, new: str
) -> None:
    rows = _rows()
    assert old in rows[slot].body
    rows[slot].body = rows[slot].body.replace(old, new)
    assert not (await _reply(rows)).result.deferred_source


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("return false;", "consume(n);"),
        ("report.refused = true;", "report.result = 'denied';"),
        ("if (report)", "if (debug)"),
        ("report.refused = true;", "if (extra) report.refused = true;"),
        ("report.refused = true;", "other.refused = true;"),
        ("report.refused = true;", "const run = () => report.refused = true;"),
        ("report.result = 'ok';", "report.refused = false; report.result = 'ok';"),
        ("report.refused = true;", "const report = {}; report.refused = true;"),
    ],
)
async def test_a_preview_needs_a_distinctive_write_in_an_early_return(old: str, new: str) -> None:
    rows = _rows(long=True)
    assert old in rows[1].body
    rows[1].body = rows[1].body.replace(old, new)
    assert not (await _reply(rows, _LONG, long=True)).result.deferred_source


@pytest.mark.parametrize(
    "case",
    [
        "duplicate",
        "overlap",
        "path",
        "namespace",
        "scope",
        "owner",
        "continuation",
        "repeated",
        "generated",
        "ambiguous",
        "off",
    ],
)
async def test_each_member_needs_one_complete_definition_in_the_same_class(case: str) -> None:
    rows = _rows()
    st = _state()
    if case == "duplicate":
        rows.append(
            rows[1].model_copy(update={"unit_id": "again", "symbol": rows[1].symbol + "#2"})
        )
    elif case == "overlap":
        rows[1].start_line -= 4
        rows[1].end_line -= 4
    elif case == "path":
        rows[2].path = "src/other.ts"
    elif case == "namespace":
        rows[2].namespace = "other"
    elif case == "scope":
        rows[1].symbol = "src.queue::Other::#accept"
    elif case == "owner":
        rows[0].end_line = rows[1].start_line - 1
    elif case == "continuation":
        rows[1].body = "// … continued from other() {\n" + rows[1].body
    elif case == "repeated":
        st.repeated_units = [rows[2].model_copy(update={"unit_id": "more"})]
    elif case == "generated":
        for unit in rows:
            unit.path = "src/queue.generated.ts"
    elif case == "ambiguous":
        st.ranked_symbols[rows[1].unit_id] = ["first", "second"]
    assert not (await _reply(rows, st=st, defer=case != "off")).result.deferred_source


@pytest.mark.parametrize("shortfall", [0, 1])
async def test_annotations_and_both_sources_must_fit_together(shortfall: int) -> None:
    res = (await _reply(_rows(long=True), _LONG, long=True)).result
    assert res.deferred_source
    res.units[2].amp = 5
    res.units[2].callees = [{"name": res.units[1].symbol, "path": res.units[1].path, "line": 22}]
    original = res.units
    spent = 10
    expanded = res.deferred_source.apply(original)
    assert expanded
    needed = max(
        sum(map(estimate_unit_tokens, expanded)),
        res.tokens_returned + spent + res.deferred_source.extra_tokens,
    )
    _charge_annotations(res, spent=spent, reserve=204, token_budget=needed - shortfall)
    assert res.tokens_returned <= needed - shortfall
    if shortfall:
        assert res.units is original
        assert all(u.elided for u in res.units[1:])
    else:
        assert res.units == expanded and res.tokens_returned == needed
        assert res.units[2].amp == 5 and res.units[2].callees == original[2].callees


@pytest.mark.parametrize(
    "prefix",
    [
        "options.report = { ...options.report };",
        "delete options.report;",
        "delete options['report'];",
        "const alias = options; alias.report = {};",
        "rewrite(options);",
        "Object.assign(options, { report: {} });",
        "options.report ||= {};",
        "options[which] = {};",
        "options.report.refused = true;",
    ],
)
async def test_the_options_must_reach_the_unpacking_unchanged(prefix: str) -> None:
    rows = _rows(long=True)
    entry = rows[2]
    entry.body = entry.body.replace("    const { report }", f"    {prefix}\n    const {{ report }}")
    entry.end_line += 1
    assert not (await _reply(rows, _LONG, long=True)).result.deferred_source


@pytest.mark.parametrize(
    ("index", "old", "new"),
    [
        (2, "submit(n, options)", "submit(this: Queue, options: any, n: any)"),
        (2, "submit(n, options)", "submit(n, ...options)"),
        (2, "submit(n, options)", "submit(n, [options])"),
        (2, "submit(n, options)", "submit(n, options, x = (n = 1))"),
        (2, "submit(n, options)", "submit(n, options, x = (options.report = {}))"),
        (1, "#accept(n, options, report)", "#accept(n, options, ...report)"),
        (1, "#accept(n, options, report)", "#accept(n, options, {report})"),
    ],
)
async def test_a_binding_must_refer_to_the_actual_argument(index: int, old: str, new: str) -> None:
    rows = _rows(long=True)
    assert old in rows[index].body
    rows[index].body = rows[index].body.replace(old, new)
    assert not (await _reply(rows, _LONG, long=True)).result.deferred_source


@pytest.mark.parametrize(
    "transform",
    [
        "n = Math.min(n, 1);",
        "if (n > 1) n = 1;",
        "n--;",
        "this.limit = n;",
        "normalize(options);",
        "const alias = options; alias.limit = n;",
    ],
)
async def test_a_transformation_cannot_be_hidden_before_the_guard(transform: str) -> None:
    rows = _rows(long=True)
    entry = rows[2]
    entry.body = entry.body.replace("    const reply", f"    {transform}\n    const reply")
    entry.end_line += 1
    res = (await _reply(rows, _LONG, long=True)).result
    if res.deferred_source:
        page = res.deferred_source.apply(res.units)
        assert page and transform in page[2].body
        assert page[2].body == entry.body.partition("\n")[2]


async def test_a_type_only_receiver_does_not_consume_an_argument() -> None:
    rows = _rows(long=True)
    rows[2].body = rows[2].body.replace(
        "submit(n, options)", "submit(this: Queue, n: number, options: any)"
    )
    rows[1].body = rows[1].body.replace(
        "#accept(n, options, report)", "#accept(this: Queue, n: number, options: any, report: any)"
    )
    assert (await _reply(rows, _LONG, long=True)).result.deferred_source


async def test_recording_unrelated_metadata_can_precede_the_private_call() -> None:
    rows = _rows(long=True)
    entry = rows[2]
    entry.body = entry.body.replace(
        "const { report } = options;",
        "const { report = active.events ? {} : undefined } = options;\n"
        "    if (report) { report.queue = this; if (n !== undefined) report.count = n; }",
    )
    entry.end_line += 1
    assert (await _reply(rows, _LONG, long=True)).result.deferred_source


@pytest.mark.parametrize("ext", ["ts", "js"])
@pytest.mark.parametrize(
    "reset",
    [
        "Object.assign(report, { refused: false });",
        "report['refused'] = false;",
        "if (report) clear(options);",
    ],
)
async def test_a_caller_reset_stays_between_the_private_call_and_return(
    ext: str, reset: str
) -> None:
    rows = _rows(long=True, ext=ext)
    rows[2].body = rows[2].body.replace("this.last = reply;", reset)
    res = (await _reply(rows, _LONG, long=True)).result
    _charge_annotations(res, spent=10, reserve=204, token_budget=res.tokens_returned + 204)
    assert not res.units[1].elided and "report.refused = true;" in res.units[1].body
    assert f"    {reset}\n    return reply;" in res.units[2].body


@pytest.mark.parametrize("ext", ["ts", "js"])
@pytest.mark.parametrize(
    "read",
    [
        "report.count",
        "report['count']",
        "report?.count",
        "options.report.count",
        "report[key]",
        "'count' in report ? 10 : 0",
        "Object.hasOwn(report, 'count') ? 8 : 0",
        "Object.keys(report).length",
    ],
)
async def test_the_caller_can_supply_an_input_to_the_guard(ext: str, read: str) -> None:
    rows = _rows(long=True, ext=ext)
    rows[2].body = rows[2].body.replace(
        "    const reply", "    if (report) report.count = 0;\n    const reply"
    )
    rows[2].end_line += 1
    rows[1].body = rows[1].body.replace("n * 2", read)
    res = (await _reply(rows, _LONG, long=True)).result
    _charge_annotations(res, spent=10, reserve=204, token_budget=res.tokens_returned + 204)
    assert read in res.units[1].body
    assert "if (report) report.count = 0;" in res.units[2].body


@pytest.mark.parametrize(
    "hint", ["ReportOptions", "{ report?: Details }", "Pick<Params, 'report'>"]
)
async def test_a_typed_unpacking_keeps_its_annotation(hint: str) -> None:
    rows = _rows(long=True)
    rows[2].body = rows[2].body.replace("{ report } =", f"{{ report }}: {hint} =")
    res = (await _reply(rows, _LONG, long=True)).result
    _charge_annotations(res, spent=10, reserve=204, token_budget=res.tokens_returned + 204)
    assert f"{{ report }}: {hint}" in res.units[2].body and res.units[1].body


@pytest.mark.parametrize(
    "setup",
    ["let x = this.options;", "const x = {options: 2};", "log('options');", "let x: options;"],
)
async def test_a_property_string_or_type_does_not_use_the_parameter(setup: str) -> None:
    rows = _rows(long=True)
    rows[1].body = rows[1].body.replace(
        "options, report) {",
        f"options, previous) {{\n    {setup}\n    const {{ report = previous }} = options;",
    )
    rows[1].end_line += 2
    rows[0].end_line += 2
    res = (await _reply(rows, _LONG, long=True)).result
    assert res.deferred_source
    page = res.deferred_source.apply(res.units)
    assert page and setup in page[1].body


@pytest.mark.parametrize("case", ["pair", "partial", "short", "ample"])
async def test_only_a_complete_pair_can_displace_optional_callees(case: str) -> None:
    res = (await _reply(_rows(long=True), _LONG, long=True)).result
    assert res.deferred_source
    reserve = reserve_for(3)
    calls = [{"name": "record", "path": "queue.ts", "line": 12}] * 3
    original = res.units
    spent = apply_staged([(u, 2, 4, True, calls) for u in original], reserve_tokens=reserve)
    assert all(u.callees for u in original)
    allowance = {"short": 20, "ample": reserve}.get(case, 90)
    budget = res.tokens_returned + res.deferred_source.extra_tokens + allowance
    if case == "partial":
        res.legs_timed_out = ["lexical"]
    _charge_annotations(res, spent=spent, reserve=reserve, token_budget=budget)
    assert all((u.churn, u.amp, u.tested) == (2, 4, True) for u in res.units)
    assert all(u.callees for u in original)
    if case in {"short", "partial"}:
        assert res.units is original and not res.units[1].body
        return
    assert res.units[0].callees and bool(res.units[2].callees) == (case == "ample")
    assert res.units[1].body and res.units[2].body == _ENTRY
    assert sum(map(estimate_unit_tokens, res.units)) <= res.tokens_returned <= budget


async def test_a_blank_line_inside_a_template_is_part_of_the_value() -> None:
    rows = _rows(long=True)
    rows[1].body = rows[1].body.replace("n * 2", "`a\n\nb`.length")
    rows[0].end_line += 2
    rows[1].end_line += 2
    res = (await _reply(rows, _LONG, long=True)).result
    assert res.deferred_source
    page = res.deferred_source.apply(res.units)
    assert page and "30\t\n31\tb`.length;" in page[1].body


@pytest.mark.parametrize("use", ["reset(options);", "const alias = options; alias.report = {};"])
async def test_the_private_method_can_also_replace_an_output_before_unpacking(use: str) -> None:
    rows = _rows(long=True)
    rows[1].body = rows[1].body.replace(
        "options, report) {",
        f"options, previous) {{\n    {use}\n    const {{ report = previous }} = options;",
    )
    rows[1].end_line += 2
    rows[0].end_line += 2
    assert not (await _reply(rows, _LONG, long=True)).result.deferred_source
