"""Panic recovery must protect each callback and report the recovered value."""

from __future__ import annotations

import sys

import pytest
from loom.file_catalog import from_files

from server.code.domain.extract.lang_go import parse_go

_HEAD = "c" * 40
_QUERY = (
    "Our shutdown hooks still ran after one panicked. "
    "Where does the worker catch the panic and report it before continuing?"
)
_CALLER = """package jobs

type Worker struct{}

func (w *Worker) Exit() {
    dispatch()
}
"""
_PAIR = (
    "We configured a flush function for our worker. Where is it invoked after the hooks, "
    "and where is a panic from a hook caught so the remaining hooks run?"
)
_FLUSH = """package jobs

type Worker struct { FlushFunc func(string) }

func (w *Worker) Flush(key string) {
    dispatch()
    w.FlushFunc(key)
}
"""
_DEFAULT = """package jobs

import "os"

type Worker struct { OnExit func(int) }

func (w *Worker) Exit(status int) {
    dispatch()
    if w.OnExit == nil {
        w.OnExit = os.Exit
    }
    w.OnExit(status)
}
"""
_HELPER = """package jobs

import (
    "fmt"
    "os"
)

var tasks = []func(){}

func invoke(task func()) {
    defer func() {
        if cause := recover(); cause != nil {
            fmt.Fprintln(os.Stderr, "failure:", cause)
        }
    }()
    task()
}

func dispatch() {
    for _, current := range tasks {
        invoke(current)
    }
}
"""


def _catalog(
    caller=_CALLER, helper=_HELPER, *, linked=True, stale="", extra=None, path="run_all.go"
):
    sources = {"worker.go": caller, path: helper, **(extra or {})}
    rows = []
    for path, source in sources.items():
        declarations = [
            dict(
                name=d.name,
                qualified_name=d.qualified_name,
                kind=d.kind,
                tier="treesitter",
                start_line=d.start_line,
                end_line=d.end_line + int(d.name == stale),
            )
            for d in parse_go(path, source.encode()).symbols
            if d.kind in ("function", "struct")
        ]
        rows.append(
            dict(
                path=path,
                indexed_commit=_HEAD,
                size_bytes=len(source.encode()),
                loc=source.count("\n") + 1,
                declarations=declarations,
                links=[],
            )
        )
    if linked:
        rows[0]["links"].append([1, 1, 1, "calls"])
    cat = from_files(
        "org",
        "code-jobs",
        dict(
            files=rows, total=len(rows), truncated=False, as_of=dict(status="fresh", commit=_HEAD)
        ),
        include_links=True,
    )
    assert cat
    return cat, sources


def _check(query=_QUERY, *, expected=(), **kwargs):
    catalog, sources = _catalog(**kwargs)
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    reads = []

    def read(commit, paths):
        reads.append((commit, paths))
        return sources

    eager = catalog.with_sources(sources, expected_commit=_HEAD)
    deferred = catalog.defer_sources(read, expected_commit=_HEAD)
    assert eager and deferred
    for view in eager, deferred:
        assert not view.shortlist(query, expected_commit="a" * 40)
        assert view.shortlist(query, expected_commit=_HEAD) == expected
    if expected:
        assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(sources)
        assert reads == [(_HEAD, tuple(sources))]
    elif not catalog.source_paths_for(query, expected_commit=_HEAD):
        assert not reads


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        "Where does the worker catch and report exit callback panics?",
        "Where does Worker recover from shutdown handler panics and log them?",
    ],
)
def test_recovery_belongs_to_the_per_callback_wrapper(query):
    _check(query, expected=("run_all.go",))


def test_another_phase_and_receiver_can_use_the_same_proof():
    query = "Where does the runner catch and report panics from flush callbacks?"
    _check(
        query,
        caller=_CALLER.replace("Worker", "Runner").replace("Exit", "Flush"),
        helper=_HELPER.replace('"fmt"\n    "os"', '"log"').replace(
            "fmt.Fprintln(os.Stderr, ", "log.Println("
        ),
        extra={
            "other/worker.go": "package other\nfunc unrelated() {}\n",
            "io_linux.go": "package jobs\nfunc openFile() {}\n",
            "io_darwin.go": "package jobs\nfunc openFile() {}\n",
        },
        expected=("run_all.go",),
    )


@pytest.mark.parametrize("name", ["Worker", "Exit", "dispatch", "invoke"])
def test_every_declaration_must_cover_its_current_body(name):
    _check(stale=name)


@pytest.mark.parametrize(
    "old,new",
    [
        ("task()", "other()"),
        ("task()", "go task()"),
        ("task()", "if false { task() }"),
        ("task()", "task = other; task()"),
        ("defer func()", "func()"),
        ("cause", "nil"),
        ("cause := recover()", "cause := something()"),
        ("cause != nil", "cause == nil"),
        ("cause != nil", "false"),
        ("fmt.Fprintln", "fmt.Sprintln"),
        ("fmt.Fprintln", "panic"),
        ('"failure:", cause', '"failure:", other'),
        ('"failure:", cause', "panic(cause)"),
        ('"failure:", cause)', '"failure:", cause); panic(cause)'),
        ('"fmt"', 'fmt "other/printer"'),
        ("os.Stderr", "other.Stderr"),
        ("invoke(current)", "invoke(other)"),
        ("invoke(current)", "go invoke(current)"),
        ("invoke(current)", "invoke(current); break"),
        ("invoke(current)", "if false { invoke(current) }"),
        ("invoke(current)", "current()"),
        ("for _, current := range tasks", "if false"),
        ("package jobs", "//go:build linux\n\npackage jobs"),
        ("package jobs", "package other"),
    ],
)
def test_the_loop_must_call_the_guarded_callback_and_report_its_panic(old, new):
    assert old in _HELPER
    _check(helper=_HELPER.replace(old, new))


@pytest.mark.parametrize(
    "extra",
    [
        {"other.go": "package jobs\nfunc recover() any { return nil }\n"},
        {"other.go": "package jobs\nfunc invoke(f func()) { f() }\n"},
        {"other.go": "package jobs\nfunc (w Worker) Exit() { other() }\n"},
        {"other/job.go": "package other\ntype Worker struct{}\n"},
        {"other.go": "package jobs\nfunc (w Worker) Shutdown() { other() }\n"},
        {"task_windows.gen.go": "package jobs\nfunc dispatch() {}\n"},
    ],
)
def test_a_competing_declaration_or_shadowed_builtin_rules_out_the_answer(extra):
    _check(extra=extra)


@pytest.mark.parametrize(
    "caller",
    [
        _CALLER.replace("dispatch()", "other()"),
        _CALLER.replace("dispatch()", "if false { dispatch() }"),
        _CALLER.replace("dispatch()", "dispatch(); dispatch()"),
        _CALLER.replace("dispatch()", "dispatch(); (dispatch)()"),
        _CALLER.replace("dispatch()", "dispatch(); again := dispatch; again()"),
        _CALLER.replace("Exit()", "Exit(dispatch func())"),
        _CALLER.replace("Exit()", "Startup()"),
    ],
)
def test_a_link_without_the_requested_unconditional_call_is_insufficient(caller):
    _check(caller=caller)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("shutdown", "startup"),
        _QUERY.replace("worker", "queue"),
        _QUERY.replace("still ran", "stopped"),
        _QUERY.replace("report it", "report something else"),
        _QUERY.replace("report it", "never report it"),
        _QUERY + " Which function calls it?",
    ],
)
def test_unbound_or_conflicting_requests_cannot_use_the_filename(query):
    _check(query)


@pytest.mark.parametrize("linked", [False, True])
def test_missing_call_or_parser_skips_the_read(monkeypatch, linked):
    catalog, _ = _catalog(linked=linked)
    if linked:
        monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    assert not catalog.source_paths_for(_QUERY, expected_commit=_HEAD)
    deferred = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD
    )
    assert deferred
    assert not deferred.shortlist(_QUERY, expected_commit=_HEAD)
    assert deferred.shortlist("Where is Worker defined?", expected_commit=_HEAD) == ("worker.go",)


@pytest.mark.parametrize("path", ["run_windows.go", "run_linux.extra.go"])
def test_a_platform_specific_loop_cannot_prove_the_default_behavior(path):
    _check(path=path)


def test_configured_function_runs_after_protected_callbacks():
    _check(_PAIR, caller=_FLUSH, expected=("worker.go", "run_all.go"))
    _check(
        "I set a shutdown handler on my worker. Where is it called after registered callbacks? "
        "Where do they recover from a panic so subsequent callbacks continue?",
        caller=_DEFAULT,
        expected=("worker.go", "run_all.go"),
    )
    _check(
        _PAIR.replace("worker", "queue"),
        caller=_FLUSH.replace("Worker", "Queue")
        .replace("key string", "")
        .replace("key", "")
        .replace("string", ""),
        expected=("worker.go", "run_all.go"),
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("dispatch()", "go dispatch()"),
        ("dispatch()", "if false { dispatch() }"),
        ("dispatch()", "dispatch(); dispatch()"),
        ("w.FlushFunc(key)", 'w.FlushFunc("other")'),
        ("w.FlushFunc(key)", "defer w.FlushFunc(key)"),
        ("w.FlushFunc(key)", "other.FlushFunc(key)"),
        ("w.FlushFunc(key)", "if false { w.FlushFunc(key) }"),
        ("w.FlushFunc(key)", "w.FlushFunc = other; w.FlushFunc(key)"),
        ("w.FlushFunc(key)", "_ = w.FlushFunc"),
        ("w.FlushFunc(key)", "/* w.FlushFunc(key) */ another(key)"),
        ("FlushFunc", "PublishFunc"),
        ("func(string)", "Callback"),
        ("func(string)", "func(int)"),
        ("func(string)", "func(string); OnFlush func(string)"),
        ("dispatch()\n    w.FlushFunc(key)", "w.FlushFunc(key)\n    dispatch()"),
    ],
)
def test_a_loop_alone_cannot_prove_the_configured_action(old, new):
    assert old in _FLUSH
    _check(_PAIR, caller=_FLUSH.replace(old, new))


@pytest.mark.parametrize(
    "old,new",
    [
        ("== nil", "!= nil"),
        ("== nil", "== nil || true"),
        ("if w.OnExit", "if w.OnExit = other; w.OnExit"),
        ("w.OnExit = os.Exit", "w.OnExit = os.Exit; return"),
        ("os.Exit", "os.Other"),
        ("os.Exit", "w.Exit"),
        ('import "os"', 'import os "internal/other"'),
        ("os.Exit", "os.Exit\n    } else {\n        w.OnExit = other"),
    ],
)
def test_a_default_must_leave_the_supplied_function_in_place(old, new):
    assert old in _DEFAULT
    _check(_PAIR.replace("flush", "exit"), caller=_DEFAULT.replace(old, new))


@pytest.mark.parametrize(
    "old,new",
    [
        ("defer func()", "go func()"),
        ("invoke(current)", "invoke(other)"),
        ("invoke(current)", "invoke(current); break"),
        ("task()", "go task()"),
        ("recover()", "other()"),
        ("fmt.Fprintln", "panic"),
    ],
)
def test_both_paths_require_the_per_callback_recovery(old, new):
    _check(_PAIR, caller=_FLUSH, helper=_HELPER.replace(old, new))


@pytest.mark.parametrize("name", ["Worker", "Flush", "dispatch", "invoke"])
def test_a_stale_declaration_invalidates_the_pair(name):
    _check(_PAIR, caller=_FLUSH, stale=name)


def test_a_second_owner_or_phase_blocks_the_pair():
    _check(_PAIR, caller=_FLUSH, extra={"other/job.go": "package other\ntype Worker struct{}\n"})
    _check(
        _PAIR.replace("flush", "shutdown"),
        caller=_DEFAULT,
        extra={"extra.go": "package jobs\nfunc (w *Worker) Shutdown() {}\n"},
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("invoked", "assigned"),
        ("after", "before"),
        ("flush", "publish"),
        ("worker", "queue"),
        ("hooks,", "startup hooks,"),
        ("caught", "never caught"),
        ("hooks run", "hooks stop"),
        ("configured", "removed"),
    ],
)
def test_unbound_action_pairs_skip_the_source_read(old, new):
    assert old in _PAIR
    query = _PAIR.replace(old, new)
    catalog, _ = _catalog(caller=_FLUSH)
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)
    _check(query, caller=_FLUSH)


@pytest.mark.parametrize("linked", [False, True])
async def test_pair_requires_a_link_and_parser_before_reading(monkeypatch, linked):
    catalog, sources = _catalog(caller=_FLUSH, linked=linked)
    if linked:
        monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    assert not catalog.source_paths_for(_PAIR, expected_commit=_HEAD)
    deferred = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD
    )
    assert deferred
    assert not deferred.shortlist(_PAIR, expected_commit=_HEAD)
    preview = {
        "as_of": {"status": "fresh", "commit": _HEAD},
        "retrieval_risk": "low",
        "results": [
            {
                "path": row.path,
                "symbol": row.qualified,
                "kind": row.kind,
                "via": "both",
                "start_line": row.start,
                "end_line": row.end,
                "body": f"{row.start}\t{sources[row.path].splitlines()[row.start - 1]}\n",
                "granularity": "preview",
                "elided": False,
                "next": "code.read expected_commit=" + _HEAD,
            }
            for row in (catalog._owners["Flush"][0], catalog._owners["dispatch"][0])
        ],
    }
    assert not await deferred._check_preview(_PAIR, "org", "code-jobs", preview)


@pytest.mark.parametrize(
    "query",
    [
        "Our callback caught a panic. Where does the scheduler increment the retry count for the rejected job?",
        "Our handler recovered from a panic. Where does the scheduler increment the retry count and submit the rejected job?",
    ],
)
def test_a_past_recovery_does_not_hide_the_requested_operation(query: str) -> None:
    code = """package jobs
type Scheduler struct { retryCount int }
func (s *Scheduler) retryRejectedJob() { s.retryCount++; submitRejectedJob(s.retryCount) }
func submitRejectedJob(attempt int) {}
"""
    catalog, sources = _catalog(caller=_FLUSH, extra={"retry.go": code})
    eager = catalog.with_sources(sources, expected_commit=_HEAD)
    assert eager
    for local in (catalog, eager):
        assert local.shortlist(query, expected_commit=_HEAD) == ("retry.go",)
