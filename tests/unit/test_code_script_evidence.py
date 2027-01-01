"""Search can select a receiver's code from the other ranked functions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.script_evidence import fit_factory, select_script
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain import deadline as code_deadline
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.clock_fake import ManualClock, idle_time


def _unit(path: str, symbol: str, body: str) -> CodeUnit:
    return CodeUnit(
        unit_id=symbol,
        path=path,
        kind="function",
        symbol=symbol,
        start_line=7,
        end_line=6 + len(body.splitlines()),
        body=body,
    )


_ENTRY = _unit(
    "src/view.ts",
    "src.view::View::render",
    """render(data: Text): View {
  const text = data.ready
    ? this.#printer.formatText(data)
    : '';
  this.display(text);
  return this;
}""",
)
_HELPER = _unit(
    "src/printer.ts",
    "src.printer::PrinterService::formatText",
    "public formatText(data: Text) { return data.value.trim(); }",
)
_QUESTION = "When I use .render('manual'), how does it handle surrounding whitespace?"


def test_a_direct_call_can_reach_a_method_beyond_the_page() -> None:
    noise = CodeUnit(path="src/view.ts", kind="class_skeleton")
    ranked = [noise, _ENTRY, *([noise] * 100), _HELPER]
    assert select_script(ranked, _QUESTION) == (1, len(ranked) - 1)
    assert ranked[1] is _ENTRY and ranked[-1] is _HELPER


@pytest.mark.parametrize("slot", [1, 6])
async def test_a_function_can_keep_a_namesake_in_place_and_still_show_its_helper(slot: int) -> None:
    st = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    entry = _ENTRY.model_copy(update={"via": "both"})
    namesake = _unit("tests/print.test.ts", "tests.print::render", "function render() {}")
    noise = [_unit("other.ts", f"other::f{i}", f"function f{i}() {{}}") for i in range(6)]
    ranked = [entry, *noise, _HELPER]
    ranked.insert(slot, namesake)
    placed = await place_related(st, ranked, _QUESTION, [])
    assert placed[slot] == namesake
    assert placed[2 if slot == 1 else 1] == _HELPER
    assert [u for u in placed if u in noise] == noise
    assert st.body_group == (entry.unit_id, _HELPER.unit_id)


def test_a_return_question_can_mention_the_callers_result() -> None:
    root = _ENTRY.model_copy(
        update={
            "body": "render(cb) { const v = this.#printer.formatText(cb); return v; }",
            "end_line": 7,
        }
    )
    question = "I call render(writeText). What does render return to my caller?"
    assert select_script([root, _HELPER], question) == (0, 1)


@pytest.mark.parametrize(
    "question",
    [
        "Who calls View.render(data)?",
        "What does Other.render(data) return?",
        "What does View.render(data) return compared with openFile()?",
        "How does the test for .render(data) work?",
        "Which documentation explains how .render(data) works?",
        "Where is View.render(data) defined?",
        "What is the definition of View.render(data)?",
        "Which file contains View.render(data)?",
        "How does .render(data) work? What are the source files?",
        "What is a usage example of .render(data)?",
        "What happens in code that uses .render(data)?",
        "How does .render(data) work? Where?",
        "How does View.render(data) work? Which functions use it?",
        "I call render(data). Who calls it?",
        "How does .render(data) work in src/view.ts?",
        "What happens when I use .render(data) and Queue.submit?",
    ],
)
def test_the_question_must_ask_about_one_method(question: str) -> None:
    assert select_script([_ENTRY, _HELPER], question) == ()


@pytest.mark.parametrize(
    "change",
    [
        {"path": "other/printer.ts"},
        {"path": "src/printer.test.ts"},
        {"path": "src/other.ts"},
        {"symbol": "src.printer::Scanner::formatText"},
        {"body": "formatImage(data) { return data; }"},
        {"body": "formatText(data: Text): string;"},
        {"namespace": "another"},
        {"body": "formatText(data) {" + " " * 9000 + "return data; }"},
        {"kind": "class_skeleton"},
        {"elided": True},
        {"granularity": "preview"},
    ],
)
def test_a_method_name_alone_cannot_identify_the_receiver(change: dict[str, object]) -> None:
    assert select_script([_ENTRY, _HELPER.model_copy(update=change)], _QUESTION) == ()


def test_ambiguous_methods_keep_the_original_order() -> None:
    other = _ENTRY.model_copy(update={"symbol": "src.view::Preview::render"})
    assert select_script([_ENTRY, _HELPER, other], _QUESTION) == ()
    other = _HELPER.model_copy(update={"symbol": "src.printer::Printer::formatText"})
    assert select_script([_ENTRY, _HELPER, other], _QUESTION) == ()


def test_no_partial_check_of_the_pool_for_collisions() -> None:
    noise = CodeUnit(path="src/view.ts", kind="class_skeleton")
    assert select_script([_ENTRY, _HELPER] + [noise] * 1000, _QUESTION) == ()


def test_multiple_receiver_calls_do_not_identify_one_helper() -> None:
    entry = _unit(
        _ENTRY.path,
        _ENTRY.symbol,
        """render(data) {
  const value = this.#printer.formatText(data);
  return this.#logger.record(value);
}""",
    )
    assert select_script([entry, _HELPER], _QUESTION) == ()


@pytest.mark.parametrize(
    "text",
    [
        "// return this.#printer.formatText(data)",
        "const ratio = a / b; // return this.#printer.formatText(data);",
        "const ratio = a / b; /* return this.#printer.formatText(data); */",
        "/* return this.#printer.formatText(data); */",
        "const example = 'return this.#printer.formatText(data)';",
        "const example = `placeholder\nreturn this.#printer.formatText(data)`;",
        "const example = /return this.#printer.formatText(data)/;",
        "function unused() { return this.#printer.formatText(data); }",
        "const unused = () => { return this.#printer.formatText(data); };",
        "const unused = this.#printer.formatText(data);",
    ],
)
def test_inactive_text_is_not_a_call(text: str) -> None:
    entry = _unit(_ENTRY.path, _ENTRY.symbol, f"render(data) {{\n{text}\nreturn this;\n}}")
    assert select_script([entry, _HELPER], _QUESTION) == ()


_TOGGLE = _unit(
    "lib/job.js",
    "lib.job::Job::notify",
    "notify(on = true) { this.#notify = on; return this; }",
)
_GUARD = _unit(
    "lib/job.js",
    "lib.job::Job::run",
    """run(job) {
  if (!job.done && this.#notify && job.active) {
    this.#sender.notify(job);
  }
}""",
)
_ACTION = _unit(
    "lib/sender.js",
    "lib.sender::sender",
    """export function sender() {
  const api = {};
  api.notify = function notify(job) {
    deliver(job, job.priority);
  };
  return api;
}""",
)
_TOGGLE_QUERY = "I call Job.notify(true). What happens if the job is already complete?"


@pytest.mark.parametrize("long_guard", [False, True])
async def test_a_tight_page_can_keep_one_whole_assignment_with_its_guard(long_guard: bool) -> None:
    lead = _TOGGLE.model_copy(update={"via": "both", "score": 1.0})
    guard = _GUARD.model_copy(update={"start_line": 9, "end_line": 13, "score": 0.4})
    expected_guard = guard
    if long_guard:
        prefix = """run(job) {
  const text = `example
if (this.#notify) { this.#sender.notify(job); }`;
"""
        prefix += "  prepare(job);\n" * 100
        branch = """  // Only active jobs can send a notification.
  if (
    !job.done && this.#notify && ready(job) &&
    job.active
  ) {
    this.#sender.notify(
      job, format(job, "}") // ignore this closing brace
    );
  }
"""
        guard.body = prefix + branch + "  finish(job);\n}"
        guard.end_line = guard.start_line + guard.body.count("\n")
        first = guard.start_line + prefix.count("\n")
        expected_guard = guard.model_copy(
            update={
                "start_line": first,
                "end_line": first + branch.count("\n") - 1,
                "body": branch,
                "granularity": "window",
            }
        )
    body = _ACTION.body.replace(
        "    deliver(job, job.priority);",
        '    if (job) {\n      deliver(job, "}"); // delimiters { in a comment\n    }',
    ).replace(
        "  return api;",
        "  api.unrelated = function() {\n" + "    emit();\n" * 120 + "  };\n  return api;",
    )
    factory = _unit(_ACTION.path, _ACTION.symbol, body)
    factory.score = 0.6
    rows = [lead, factory, guard]
    expected = factory.model_copy(
        update={
            "start_line": 9,
            "end_line": 13,
            "body": "\n".join(body.splitlines()[2:7]) + "\n",
            "granularity": "window",
        }
    )
    page = [lead, expected, expected_guard]
    cap = sum(map(estimate_unit_tokens, page))
    assert budget_units(rows, cap)[0][1].elided
    for limit in [cap, cap - 1, 0]:
        st = _SearchState(
            CodeSearchResult(),
            {},
            "m",
            None,
            False,
            "issue",
            "hybrid",
            True,
            True,
            fusion_signals=True,
        )
        order = await place_related(st, rows, _TOGGLE_QUERY, [])
        assert st.body_group == tuple(u.unit_id for u in rows)
        await _serve_page(
            Mock(spec_set=[]),
            "o",
            "ns",
            st,
            order,
            top_k=3,
            token_budget=limit,
            bodies="auto",
            track_path="",
            embedder=None,
            question=_TOGGLE_QUERY,
        )
        if limit == cap:
            assert st.result.units == page
            assert st.result.tokens_returned == cap
        else:
            assert (st.result.units, st.result.tokens_returned) == budget_units(rows, limit)
        assert order == rows
        assert factory.body == body


@pytest.mark.parametrize(
    "branch",
    [
        "if (this.#notify) { this.#sender.notify(job);",
        "if (this.#notify) { this.#sender.notify(job; }",
        "if ((this.#notify) { this.#sender.notify(job); }",
        "if (this.#notify) { this.#sender.notify(job); } else {",
        "if (this.#notify) { this.#sender.notify(job); }\n" * 2,
        "if (this.#notify) { this.#sender.notify(job); }\n"
        "if (this.#debug) { this.#sender.notify(job); }",
        "const text = 'if (this.#notify) { this.#sender.notify(job); }';",
        "/* if (this.#notify) { this.#sender.notify(job); } */",
    ],
)
def test_a_guard_window_needs_one_complete_branch(branch: str) -> None:
    body = "run(job) {\n" + "  prepare(job);\n" * 100 + "  " + branch
    guard = _unit(_GUARD.path, _GUARD.symbol, body)
    assert fit_factory([_TOGGLE, _ACTION, guard], (0, 1, 2), 350) is None


@pytest.mark.parametrize(
    "value",
    [
        "job.bytes / total > 0.9 ? urgent : { // default metadata",
        "job.ready ? urgent : { // a } in a comment",
        "/[{}]/.test(job.input) ? urgent : {",
    ],
)
def test_an_object_literal_cannot_end_the_method_window(value: str) -> None:
    code = "    const event = " + value + '\n      type: "notify",\n    };\n    deliver(event);'
    body = _ACTION.body.replace("    deliver(job, job.priority);", code)
    body = body.replace("  return api;", "  log();\n" * 200 + "  return api;")
    factory = _unit(_ACTION.path, _ACTION.symbol, body)
    result = fit_factory([_TOGGLE, factory, _GUARD], (0, 1, 2), 450)
    assert result is not None
    window = result[0][1]
    assert window.body == "\n".join(body.splitlines()[2:8]) + "\n"
    assert window.start_line == 9
    assert window.end_line == 14


def test_an_unavailable_grammar_keeps_the_normal_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.search import script_evidence

    monkeypatch.setattr(script_evidence, "_parser", Mock(side_effect=ImportError))
    assert fit_factory([_TOGGLE, _ACTION, _GUARD], (0, 1, 2), 450) is None


@pytest.mark.parametrize("continuation", [False, True])
def test_a_window_cannot_start_inside_a_comment(continuation: bool) -> None:
    text = _ACTION.body.replace("  api.notify", "  const ratio = a / b; /*\n  api.notify")
    text = text.replace("  return api;", "  */\n" + "  log();\n" * 120 + "  return api;")
    if continuation:
        text = "// … continued from export function sender(\n" + text[text.index("  api.notify") :]
    factory = _unit(_ACTION.path, _ACTION.symbol, text)
    if continuation:
        factory.end_line -= 1
    assert select_script([_TOGGLE, factory, _GUARD], _TOGGLE_QUERY) == ()
    assert fit_factory([_TOGGLE, factory, _GUARD], (0, 1, 2), 350) is None


async def test_an_expired_request_keeps_the_page_without_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.search import script_evidence

    parser = Mock(side_effect=ImportError)
    monkeypatch.setattr(script_evidence, "_parser", parser)
    lead = _TOGGLE.model_copy(update={"via": "both"})
    body = _ACTION.body.replace("  return api;", "  log();\n" * 180 + "  return api;")
    factory = _unit(_ACTION.path, _ACTION.symbol, body)
    st = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    order = await place_related(st, [lead, factory, _GUARD], _TOGGLE_QUERY, [])
    st.result.budget = Budget(0)
    await _serve_page(
        Mock(spec_set=[]),
        "o",
        "ns",
        st,
        order,
        top_k=3,
        token_budget=350,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_TOGGLE_QUERY,
    )
    parser.assert_not_called()
    assert st.result.budget.partial
    assert (st.result.units, st.result.tokens_returned) == budget_units(order, 350)


def test_a_timed_out_script_excerpt_names_the_cut_in_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.search import script_evidence

    async def slow_fit(*args: object) -> None:
        await asyncio.sleep(60)
        raise AssertionError("the excerpt outlived the request")

    clock = ManualClock(t=10)
    monkeypatch.setattr(code_deadline, "time", clock)
    worker = SimpleNamespace(to_thread=slow_fit, timeout=asyncio.timeout)
    monkeypatch.setattr(script_evidence, "asyncio", worker)
    result = CodeSearchResult(budget=Budget(1000, started=clock.t))
    with asyncio.Runner() as runner, idle_time(runner.get_loop(), clock):
        page = runner.run(
            script_evidence.factory_page([_TOGGLE, _ACTION, _GUARD], (0, 1, 2), 350, result.budget)
        )
    assert clock.t == 11
    assert page is None
    assert result.partial and "script excerpt" in result.partial_reason


def test_the_first_parse_can_use_up_the_time_for_the_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.search import script_evidence

    deadline = Mock(spec=Budget)
    deadline.left_ms.side_effect = [20, 0]
    window = Mock(return_value=_ACTION)
    monkeypatch.setattr(script_evidence, "_source_window", window)
    assert fit_factory([_TOGGLE, _ACTION, _GUARD], (0, 1, 2), 1, deadline) is None
    window.assert_called_once()


@pytest.mark.parametrize("case", ["chain", "split", "gap", "overlap", "another", "duplicate"])
async def test_search_can_use_one_contiguous_part_of_a_factory(case: str) -> None:
    st = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    lead = _TOGGLE.model_copy(update={"via": "both", "score": 0.6})
    noise = _ENTRY.model_copy(update={"score": 0.5})
    guard = _GUARD.model_copy(update={"start_line": 9, "end_line": 13, "score": 0.4})
    rest = _ACTION.model_copy(update={"score": 0.3})
    duplicates = []
    if case != "chain":
        head = _ACTION.model_copy(
            update={
                "end_line": 8,
                "body": "export function sender() {\n  const api = {};\n",
                "unit_id": "head",
            }
        )
        rest.body = "// … continued from export function sender(\n" + rest.body.split("\n", 2)[2]
        rest.start_line = 9
        if case == "gap":
            head.end_line = 7
        if case == "overlap":
            head.end_line = 9
        if case == "another":
            head.body = "// … continued from export function other(\n" + head.body
        if case == "duplicate":
            head.unit_id = rest.unit_id
        duplicates.append(head)
    ranked = [lead, noise, guard, rest]
    result = await place_related(st, ranked, _TOGGLE_QUERY, duplicates)
    if case in ("chain", "split"):
        assert [u.unit_id for u in result] == [
            lead.unit_id,
            rest.unit_id,
            guard.unit_id,
            noise.unit_id,
        ]
        assert st.body_group == (lead.unit_id, rest.unit_id, guard.unit_id)
        assert [u.score for u in result] == [u.score for u in ranked]
    else:
        assert result is ranked
        assert not st.body_group


def test_state_guard_and_factory_method_belong_together() -> None:
    assert select_script([_TOGGLE, _GUARD, _ACTION], _TOGGLE_QUERY) == (0, 2, 1)
    body = _ACTION.body.split("\n", 2)[2]
    continued = _ACTION.model_copy(
        update={
            "body": "// … continued from export function sender(\n" + body,
            "start_line": _ACTION.start_line + 2,
        }
    )
    assert select_script([_TOGGLE, _GUARD, continued], _TOGGLE_QUERY) == (0, 2, 1)
    wrong_scope = _GUARD.model_copy(update={"symbol": "lib.job::Batch::run"})
    assert select_script([_TOGGLE, wrong_scope, continued], _TOGGLE_QUERY) == ()
    other = _GUARD.model_copy(
        update={"symbol": "lib.job::Job::resume", "body": _GUARD.body.replace("run(", "resume(")}
    )
    assert select_script([_TOGGLE, _GUARD, other, continued], _TOGGLE_QUERY) == ()


def test_all_three_sites_must_agree() -> None:
    for slot, before, after in [
        (0, "#notify", "#enabled"),
        (1, "this.#notify", "this.#debug"),
        (1, "#sender", "#other"),
        (1, ".notify(", ".publish("),
        (2, "api.notify", "api.publish"),
        (2, "api.notify", "// api.notify"),
        (2, "api.notify", "log.notify"),
    ]:
        ranked = [_TOGGLE, _GUARD, _ACTION]
        item = ranked[slot]
        ranked[slot] = item.model_copy(update={"body": item.body.replace(before, after)})
        assert select_script(ranked, _TOGGLE_QUERY) == ()


def test_registered_key_reaches_the_factory_through_a_sibling_method() -> None:
    entry = _unit(
        "ui/panel.ts",
        "ui.panel::Panel::highlight",
        """highlight(tags: string[]) {
  this[setItems](this.highlight.bind(this), 'markedRows', tags);
  return this;
}""",
    )
    reader = _unit(
        "ui/panel.ts",
        "ui.panel::Panel::kDraw",
        """[kDraw](screen: Screen) {
  const markedRows = this.getMarks();
  return () => { this.#canvas.paint(screen, markedRows); };
}""",
    )
    method = _unit(
        "ui/canvas.ts",
        "ui.canvas::canvas",
        """export function canvas() {
  const drawing = {};
  drawing.paint = function paint(screen, markedRows: string[]) {
    screen.color(markedRows);
  };
  return drawing;
}""",
    )
    query = "I use .highlight(['x', 'y']). How does it affect the visible rows?"
    assert select_script([entry, method, reader], query) == (0, 1, 2)
    wrong = method.model_copy(update={"body": method.body.replace("markedRows", "otherRows")})
    assert select_script([entry, wrong, reader], query) == ()
    swapped = reader.model_copy(
        update={"body": reader.body.replace("screen, markedRows", "markedRows, screen")}
    )
    assert select_script([entry, method, swapped], query) == ()
    assert select_script([entry, method], query) == ()
