"""An invoked callback can explain a failure that the entry point ignores."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search import go_callbacks
from server.code.app.search.go_callbacks import extend_callback, select_callback
from server.code.app.search.go_evidence import select_go
from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain import deadline as code_deadline
from server.code.domain.deadline import Budget
from server.code.domain.extract import bounded_parse
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_go import parse_go
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from server.observability import degradations
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time


def _unit(name: str, line: int, body: str, path: str = "view.go") -> CodeUnit:
    return CodeUnit(
        path=path,
        symbol=f"/.display::{name}",
        start_line=line,
        end_line=line + len(body.splitlines()) - 1,
        body=body,
        kind="function",
    )


_ENTRY = _unit(
    "View::Draw",
    2,
    """func (v *View) Draw() error {
    v.Action()(v, []int{})
    return nil
}""",
)
_FACTORY = _unit(
    "View::Action",
    10,
    """func (v *View) Action() func(*View, []int) {
    if v.custom != nil { return v.custom }
    return func(x *View, rows []int) {
        x.prepare()
        show := x.display()
        // A failure here goes to the diagnostic stream.
        failure := show(x.stream(), x)
        if failure != nil {
            x.report(failure)
        }
    }
}""",
)
_GET = _unit(
    "View::display",
    30,
    """func (v *View) display() func(w io.Writer, item interface{}) error {
    if v.format != nil { return v.format.write }
    return basic
}""",
)
_SET = _unit(
    "View::SetFormat",
    40,
    """func (v *View) SetFormat(s string) {
    if s == "" {
        v.format = nil
        return
    }
    v.format = compile(s)
}""",
)
_MAKE = _unit(
    "compile",
    2,
    """func compile(s string) *pattern {
    return &pattern{
        text: s,
        write: func(w io.Writer, item interface{}) error {
            p := parse(s)
            return p.Emit(w, item)
        },
    }
}""",
    "format.go",
)
_REPORT = _unit(
    "View::report",
    50,
    """func (a *View) report(items ...interface{}) {
    a.log(fmt.Sprintln(items...))
}""",
)
_LOG = _unit(
    "View::log",
    60,
    """func (v *View) log(items ...interface{}) {
    fmt.Fprint(v.diag(), items...)
}""",
)
_POOL = [_ENTRY, _GET, _SET, _LOG, _MAKE, _FACTORY, _REPORT]


def test_the_error_handler_and_the_function_that_can_fail_follow_the_callback() -> None:
    before = [u.model_copy(deep=True) for u in _POOL]
    assert select_callback(_POOL, 0, 5) == (6, 4)
    assert _POOL == before


def _state(expired: bool = False) -> _SearchState:
    return _SearchState(
        CodeSearchResult(budget=Budget(0) if expired else None),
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


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("pinned", [False, True])
async def test_the_search_keeps_the_direct_call_when_extras_cannot_fit(
    expired: bool,
    pinned: bool,
) -> None:
    rows = [
        u.model_copy(update={"unit_id": str(i), "via": "both", "score": 1.0 - i / 10})
        for i, u in enumerate(_POOL)
    ]
    st = _state(expired)
    purpose = " to display the log" if pinned else ""
    ordered = await place_related(st, rows, f"What happens when I call v.Draw(){purpose}?", [])
    expected = ("0", "5") if expired or pinned else ("0", "5", "6", "4")
    assert st.body_group == ("0", "5")
    assert st.supporting_ids == expected[2:]
    if pinned:
        assert [u.unit_id for u in ordered] == ["0", "1", "5", "3", "2", "4", "6"]
    else:
        assert tuple(u.unit_id for u in ordered[: len(expected)]) == expected
    assert [u.score for u in ordered] == [u.score for u in rows]
    assert sorted(u.unit_id for u in ordered) == [u.unit_id for u in rows]


@pytest.mark.parametrize("cut", ["", "Go callback", "also retrieval"])
@pytest.mark.parametrize("size", [3, 5])
@pytest.mark.parametrize(
    "query",
    ["What happens when I call v.Draw()?", "How does v.Draw() report errors?"],
)
async def test_the_direct_pair_keeps_its_space_on_a_short_or_tight_page(
    monkeypatch: pytest.MonkeyPatch, size: int, query: str, cut: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    view = _unit(
        "View",
        100,
        "type View struct {\n" + "".join(f"    ok{i} bool\n" for i in range(10)) + "}\n",
    )
    view.kind = "class_skeleton"
    rows = [
        u.model_copy(
            update={"unit_id": u.symbol.split("::")[-1], "via": "both", "score": 1 / (i + 1)}
        )
        for i, u in enumerate([view, *_POOL])
    ]
    st = _state()
    if cut:
        budget = Budget(5000)
        st.result.budget = budget
        parse = bounded_parse.parse

        def stop(*args: Any) -> Any:
            budget.started -= 10
            return parse(*args)

        monkeypatch.setattr(bounded_parse, "parse", stop)
    repo = cast(Any, Mock(spec_set=[]))
    order = await _order_window(
        repo,
        "o",
        "ns",
        st,
        rows,
        query=query,
        top_k=size,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    assert [u.unit_id for u in order[:3]] == ["View", "Draw", "Action"]
    if cut:
        assert st.result.partial and "Go callback" in st.result.partial_reason
        if cut == "also retrieval":
            st.result.legs_timed_out = ["lexical"]
    else:
        assert [u.unit_id for u in order[3:5]] == ["report", "compile"]
    cards = budget_units(order[:size], 0, bodies="none")[0]
    cap = sum(map(estimate_unit_tokens, [cards[0], *order[1:3], *cards[3:]]))
    assert budget_units(order[:size], cap)[0][2].elided
    await _serve_page(
        repo,
        "o",
        "ns",
        st,
        order,
        top_k=size,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    if cut == "also retrieval":
        assert st.result.units[2].elided
    else:
        assert st.result.units[1:3] == order[1:3]
    assert st.result.partial == bool(cut)
    assert st.result.tokens_returned <= cap


def test_a_missing_renderer_leaves_room_for_the_error_handlers_direct_call() -> None:
    assert select_callback([_ENTRY, _LOG, _REPORT, _FACTORY], 0, 3) == (2, 1)


def test_a_value_receiver_can_forward_the_error_unchanged() -> None:
    entry = _unit("Job::Run", 2, "func (j Job) Run() { j.step()(j) }")
    factory = _unit(
        "Job::step",
        5,
        """func (j Job) step() func(Job) {
        return func(work Job) {
            task := work.next()
            problem := task()
            if problem != nil { work.warn(problem) }
        }
    }""",
    )
    warn = _unit("Job::warn", 20, "func (j Job) warn(e error) { j.append(e) }")
    save = _unit("Job::append", 23, "func (j Job) append(e error) { j.history.Add(e) }")
    assert select_callback([warn, factory, entry, save], 2, 1) == (0, 3)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("x.display()", "other.x.display()"),
        ("x.report(failure)", "other.x.report(failure)"),
        ("if failure != nil", "if shadow := failure; shadow != nil"),
        ("x.report(failure)", "x.report(failure); x.report(failure)"),
        ("x.prepare()", "x.prepare(); x = other"),
        ("x *View", "x *Other"),
        ("x.display()", "other.display()"),
        ("x.prepare()", "x := other"),
        ("show(x.stream(), x)", "other(x.stream(), x)"),
        ("failure != nil", "failure == nil"),
        ("x.report(failure)", "x.report(other)"),
        ("x.report(failure)", "other.report(failure)"),
        ("x.report(failure)", 'println("x.report(failure)")'),
        ("x.report(failure)", "/* x.report(failure) */"),
    ],
)
def test_the_same_receiver_must_handle_the_returned_failure(old: str, new: str) -> None:
    factory = _FACTORY.model_copy(update={"body": _FACTORY.body.replace(old, new)})
    assert select_callback([_ENTRY, factory, _REPORT], 0, 1) == ()


@pytest.mark.parametrize(
    "call", ["v.Action()", "v.Action()(other, []int{})", "later := v.Action()"]
)
def test_only_the_immediate_invocation_on_the_receiver_counts(call: str) -> None:
    entry = _ENTRY.model_copy(update={"body": _ENTRY.body.replace("v.Action()(v, []int{})", call)})
    assert select_callback([entry, _FACTORY, _REPORT], 0, 1) == ()


def test_an_ambiguous_or_unreadable_handler_does_not_move_either_result() -> None:
    assert select_callback(_POOL, 0, 5, [_REPORT]) == ()
    for changes in (
        {"elided": True},
        {"start_line": 8, "end_line": 10},
        {"path": "alt.go"},
        {"symbol": "/.display::View::report#2"},
        {"symbol": "/.display::Other::report"},
        {"body": _REPORT.body.removesuffix("}")},
    ):
        assert select_callback([_ENTRY, _FACTORY, _REPORT.model_copy(update=changes)], 0, 1) == ()


def test_the_constructor_needs_a_unique_getter_and_setter_even_below_the_page() -> None:
    other = _unit("View::Reset", 75, "func (v *View) Reset(s string) { v.format = backup(s) }")
    new = _unit("New", 78, "func New(s string) *View { return &View{format: backup(s)} }")
    for extra in (_GET, _SET, _MAKE, other, new):
        assert select_callback([*_POOL, extra], 0, 5) == (6, 3)
        assert select_callback(_POOL, 0, 5, [extra]) == (6, 3)


@pytest.mark.parametrize("path", ["defaults.go", "other/defaults.go"])
@pytest.mark.parametrize(
    "initializer", ['format: backup("fallback")', 'nil, backup("fallback")', "/* note */ nil, nil"]
)
def test_a_package_variable_can_initialize_the_field_outside_a_function(
    path: str, initializer: str
) -> None:
    source = f"package display\n\nvar defaultView = &View{{{initializer}}}\n".encode()
    chunks = chunk_file(parse_go(path, source))
    extra = next(unit_from_chunk(asdict(c)) for c in chunks if "defaultView" in c.content)
    assert extra.kind == "other" and not extra.symbol
    expected = (6, 4) if "/" in path else (6, 3)
    assert select_callback([*_POOL, extra], 0, 5) == expected
    assert select_callback(_POOL, 0, 5, [extra]) == expected


@pytest.mark.parametrize(
    "statement",
    [
        "v.format /* fallback */ = backup(s)",
        "v. /* note */ format = backup(s)",
        "other := View{nil, backup(s)}",
        "other := &View{format /* other */: backup(s)}",
    ],
)
def test_other_visible_writes_compete_even_across_comments(statement: str) -> None:
    extra = _unit("View::Reset", 75, f"func (v *View) Reset(s string) {{ {statement} }}")
    assert select_callback([*_POOL, extra], 0, 5) == (6, 3)


@pytest.mark.parametrize("values", ['format: backup("fallback")', 'nil, backup("fallback")'])
def test_a_send_can_supply_a_different_callback(values: str) -> None:
    body = f"func register(ch chan View) {{ ch <- View{{{values}}} }}"
    assert select_callback([*_POOL, _unit("register", 85, body)], 0, 5) == (6, 3)


@pytest.mark.parametrize(
    ("literal", "competes"),
    [
        ('[]*View{{nil, backup("fallback")}}', True),
        ('map[string]View{"foo": {nil, backup("fallback")}}', True),
        ('map[int]*View{3: first, 6: /* new */ {nil, backup("fallback")}}', True),
        ('[]View{first, {nil, backup("fallback")}}', True),
        ("[]*View{first, second}", False),
        ('map[string]View{"foo": first}', False),
    ],
)
def test_a_collection_can_omit_the_type_of_a_new_element(literal: str, competes: bool) -> None:
    source = f"package display\n\nvar registeredDefaults = {literal}\n".encode()
    chunks = chunk_file(parse_go("defaults.go", source))
    extra = next(unit_from_chunk(asdict(c)) for c in chunks if "registeredDefaults" in c.content)
    assert select_callback([*_POOL, extra], 0, 5) == ((6, 3) if competes else (6, 4))


def test_setting_a_field_on_a_copy_does_not_supply_the_callers_callback() -> None:
    units = _POOL.copy()
    units[2] = _SET.model_copy(update={"body": _SET.body.replace("(v *View)", "(v View)")})
    assert select_callback(units, 0, 5) == (6, 3)


def test_only_a_local_constructor_that_installs_the_returned_field_counts() -> None:
    for changes in (
        {"path": "other/format.go"},
        {"path": "format_test.go"},
        {"symbol": "/.others::compile"},
        {"body": _MAKE.body.replace("write:", "read:")},
        {"elided": True},
    ):
        units = _POOL.copy()
        units[4] = _MAKE.model_copy(update=changes)
        assert select_callback(units, 0, 5) == (6, 3)


def test_a_conflicting_writer_still_leaves_the_handler() -> None:
    units = [_ENTRY, _FACTORY, _REPORT, _LOG]
    assert select_callback(units, 0, 1, [_LOG]) == (2,)


async def test_a_captured_receiver_can_check_the_error_in_the_if_statement() -> None:
    entry = _unit("View::Draw", 2, "func (v *View) Draw() { v.Action()() }")
    factory = _unit(
        "View::Action",
        10,
        """func (p *View) Action() func() {
            return func() {
                draw := p.display()
                if err := draw(p.stream(), p); err != nil { p.report(err) }
            }
        }""",
    )
    units = [entry, _GET, _SET, _LOG, _MAKE, factory, _REPORT]
    direct = select_go(units, "What happens when I call v.Draw()?")
    assert await extend_callback(units, direct, [], None) == (0, 5, 6, 4)


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("dst := x", (2,)),
        ("dst := other", ()),
        ("dst := x; dst = other", ()),
        ("dst := x; x = other", ()),
        ("dst := x; f := func() { dst = other }; f()", ()),
    ],
)
def test_an_alias_must_keep_the_same_receiver(setup: str, expected: tuple[int, ...]) -> None:
    factory = _unit(
        "View::Action",
        10,
        f"""func (p *View) Action() func(*View, []int) {{
            return func(x *View, rows []int) {{
                {setup}
                if err := dst.display()(x.stream(), x); err != nil {{ dst.report(err) }}
            }}
        }}""",
    )
    assert select_callback([_ENTRY, factory, _REPORT], 0, 1) == expected


def test_the_constructor_can_initialize_more_fields_after_the_callback() -> None:
    units = _POOL.copy()
    body = _MAKE.body.replace("        text: s,\n", "").replace(
        "        },", "        },\n        text: s,"
    )
    units[4] = _unit("compile", 2, body, "format.go")
    assert select_callback(units, 0, 5) == (6, 4)


async def test_an_unavailable_parser_preserves_the_direct_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*args: object) -> None:
        raise ImportError

    monkeypatch.setattr(bounded_parse, "parse", unavailable)
    direct = select_go(_POOL, "What happens when I call v.Draw()?")
    with degradations.scoped():
        assert await extend_callback(_POOL, direct, [], None) == (0, 5)
        assert degradations.current() == ["code_index: go_callback_unread"]
        assert not degradations.keepable()


@pytest.mark.parametrize("limited", [True, False])
async def test_a_worker_timeout_before_the_budget_expires_is_a_missed_lookup(
    monkeypatch: pytest.MonkeyPatch, limited: bool
) -> None:
    async def unavailable(*args: object) -> None:
        raise TimeoutError("internal worker detail")

    monkeypatch.setattr(
        go_callbacks, "asyncio", SimpleNamespace(timeout=asyncio.timeout, to_thread=unavailable)
    )
    budget = Budget(5000) if limited else None
    with degradations.scoped():
        assert await extend_callback(_POOL, (0, 5), [], budget) == (0, 5)
        assert degradations.current() == ["code_index: go_callback_unread"]
        assert not budget or not budget.cut


def test_a_late_callback_cannot_add_a_note_after_the_request_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workers: list[contextvars.Context] = []

    async def delayed(*args: object) -> None:
        workers.append(contextvars.copy_context())
        await asyncio.sleep(60)
        raise AssertionError("the callback outlived the request")

    clock = ManualClock(t=10)
    monkeypatch.setattr(code_deadline, "time", clock)
    monkeypatch.setattr(
        go_callbacks, "asyncio", SimpleNamespace(timeout=asyncio.timeout, to_thread=delayed)
    )
    result = CodeSearchResult(budget=Budget(1000, started=clock.t))
    with degradations.scoped(), asyncio.Runner() as runner, idle_time(runner.get_loop(), clock):
        assert runner.run(extend_callback(_POOL, (0, 5), [], result.budget)) == (0, 5)
        assert clock.t == 11
        assert result.partial and "Go callback" in result.partial_reason
        workers[0].run(degradations.partial, "code_index", "go_callback_unread")
        assert not degradations.current()


async def test_an_unmatched_callback_is_an_ordinary_result() -> None:
    with degradations.scoped():
        assert await extend_callback(_POOL, (0, 4), [], None) == (0, 4)
        assert not degradations.current()


@pytest.mark.parametrize("expired", [False, True])
async def test_stopping_before_or_during_parse_keeps_the_direct_call(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    main = threading.get_ident()
    threads = []
    budget = Budget(0 if expired else 5000)
    parse = bounded_parse.parse

    def first(*args: Any) -> Any:
        threads.append(threading.get_ident())
        budget.started -= 10
        return parse(*args)

    monkeypatch.setattr(bounded_parse, "parse", first)
    assert await extend_callback(_POOL, (0, 5), [], budget) == (0, 5)
    assert budget.cut == ["Go callback"]
    assert len(threads) == int(not expired)
    assert main not in threads


async def test_a_refill_cannot_reorder_the_first_page_when_the_parser_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    paint = _unit("View::Paint", 100, "func (v *View) Paint() {}")
    pool = [
        u.model_copy(update={"unit_id": str(i), "via": "both", "score": 1 / (i + 1)})
        for i, u in enumerate([*_POOL, paint, paint])
    ]

    async def page(size: int, offset: int) -> list[str]:
        st = _state()
        st.result.page_offset = offset
        order = await _order_window(
            cast(Any, Mock(spec_set=[])),
            "o",
            "ns",
            st,
            pool,
            query="What happens when I call v.Draw()?",
            top_k=size,
            path_prefix="",
            sort_by="score",
            min_fan_in=0,
            exclude_unit_ids=None,
            allow_forwarded=True,
        )
        return [u.unit_id for u in order[offset:size]]

    first = await page(3, 0)
    token = bounded_parse.LOCK_WAIT.set(bounded_parse.LockWait(0))
    try:
        remaining = await page(len(pool), 3)
    finally:
        bounded_parse.LOCK_WAIT.reset(token)
    assert first + remaining == ["0", "5", "1", "2", "3", "4", "6", "7", "8"]


def test_the_resolver_observes_the_callers_parse_deadline() -> None:
    wait = bounded_parse.LockWait(0)
    token = bounded_parse.LOCK_WAIT.set(wait)
    try:
        assert select_callback(_POOL, 0, 5) == ()
        assert wait.gave_up and bounded_parse.LOCK_WAIT.get() is wait
    finally:
        bounded_parse.LOCK_WAIT.reset(token)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("func(w io.Writer, item interface{}) error", "func(w io.Writer, item interface{}) bool"),
        ("v.format.write", "v.other.write"),
        ("v.format != nil", "v.format == nil"),
    ],
)
def test_the_getter_must_return_the_checked_fields_error_callback(old: str, new: str) -> None:
    units = _POOL.copy()
    units[1] = _GET.model_copy(update={"body": _GET.body.replace(old, new)})
    assert select_callback(units, 0, 5) == (6, 3)
