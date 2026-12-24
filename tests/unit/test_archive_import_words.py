"""Every code an archive import job answers has the words a person reads, the same in the
dashboard's copy: each state, skip reason and live status, each error the leg ends a job
on and each reason under it (read from the code that raises them), and each pause and
undo outcome. A failure says what to do, and no entry names an operation or a code."""

from __future__ import annotations

import ast
import functools
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import get_args

import pytest

from server.knowledge.domain.archive_jobs import ARCHIVE_SETTINGS, ARCHIVE_WORDS, KNOWN
from server.knowledge.domain.slack import FOLLOW_STATES
from server.knowledge.domain.slack_archive import SkipReason
from server.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
COPY = ROOT / "frontend/src/lib/archiveImportWords.json"
APP = ROOT / "server/knowledge/app"
LEG = APP / "archive_leg.py"
READERS = (APP / "archive_parts.py", LEG)
FORMAT = ROOT / "server/knowledge/domain/slack_archive.py"
# The kinds whose every entry is a failure with its remedy after "; ".
REMEDIED = ("live_status", "errors", "error_reasons", "paused", "undo_outcomes")
# Its words carry no remedy: the reason's words follow them.
COMPLETED_BY_REASON = "archive_unreadable"
# A dotted operation name or a snake_case code.
CODE = re.compile(r"\b[a-z]+[._][a-z_]+\b")


@functools.cache
def _parse(path: Path) -> tuple[ast.Module, dict[ast.AST, ast.AST]]:
    """The module's tree, and each node's parent."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return tree, {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _callee(call: ast.Call) -> str:
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _values(path: Path, callee: str, index: int | None, keyword: str = "") -> set[str]:
    """The text constants the module passes to `callee` at position `index` or as
    `keyword`. A parameter of the calling function passed on stands for each constant the
    module passes for it where it calls that function."""
    tree, _ = _parse(path)
    found: set[str] = set()
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and _callee(n) == callee):
        given = [k.value for k in call.keywords if keyword and k.arg == keyword]
        if index is not None and index < len(call.args):
            given.append(call.args[index])
        for arg in given:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.add(arg.value)
            elif isinstance(arg, ast.Name):
                found |= _passed_on(path, call, arg.id)
    return found


def _passed_on(path: Path, call: ast.Call, name: str) -> set[str]:
    """The constants the module passes for the parameter `name` of the function that makes
    `call`; any other name fails, naming the call, since its values cannot be read."""
    _, parents = _parse(path)
    where = f"{path.name}:{call.lineno} passes {name}"
    fn = parents.get(call)
    while fn is not None and not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        fn = parents.get(fn)
    if fn is None:
        pytest.fail(f"{where} outside a function: give the code as a text constant")
    positional = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
    if isinstance(parents.get(fn), ast.ClassDef):
        positional = positional[1:]  # self or cls, which a call names before the dot
    if name not in positional and name not in (a.arg for a in fn.args.kwonlyargs):
        pytest.fail(f"{where}, no parameter of {fn.name}: give the code as a text constant")
    return _values(path, fn.name, positional.index(name) if name in positional else None, name)


def _raised(paths: tuple[Path, ...], error: str, index: int) -> set[str]:
    return set().union(*(_values(p, error, index) for p in paths))


def test_the_dashboard_copy_is_the_server_table() -> None:
    assert json.loads(COPY.read_text(encoding="utf-8")) == ARCHIVE_WORDS


# Read in the test, so a code the reader cannot follow fails its own case.
@pytest.mark.parametrize(
    ("kind", "read"),
    [
        ("states", lambda: KNOWN),
        ("skip", lambda: frozenset(get_args(SkipReason))),
        ("live_status", lambda: frozenset({"not_held", *FOLLOW_STATES})),
        (
            "errors",
            lambda: _values(LEG, "end", None, "error") | _raised(READERS, "ArchiveUnreadable", 0),
        ),
        (
            "error_reasons",
            lambda: (
                _raised(READERS, "ArchiveUnreadable", 1) | _values(FORMAT, "ArchiveFormatError", 0)
            ),
        ),
        (
            "paused",
            lambda: _values(LEG, "pause", 0) | _raised(tuple(APP.glob("*.py")), "ArchivePaused", 0),
        ),
        ("undo_outcomes", lambda: frozenset({"failed", "stalled"})),
    ],
)
def test_every_code_has_words(kind: str, read: Callable[[], set[str] | frozenset[str]]) -> None:
    codes = read()
    assert codes, f"no {kind} code was read: the reader of the code that raises them broke"
    assert sorted(codes - ARCHIVE_WORDS[kind].keys()) == []


def test_the_leg_s_codes_are_read_through_a_helper_s_parameter() -> None:
    # `_list` passes its own parameter on: the reasons its callers give are collected.
    assert {"no_users_json", "no_channels_json", "list_too_large"} <= _raised(
        READERS, "ArchiveUnreadable", 1
    )
    assert {"archive_wrong_workspace", "job_stalled", "leg_failed"} <= _values(
        LEG, "end", None, "error"
    )


def test_the_reader_follows_a_method_s_parameter_and_names_a_name_it_cannot_follow(
    tmp_path: Path,
) -> None:
    def module(name: str, text: str) -> Path:
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    # A method's parameter sits one position later than its callers pass it: after `self`.
    method = module(
        "method.py",
        "class Job:\n    def stop(self, why):\n        end(error=why)\n"
        "def run(job):\n    job.stop('leg_failed')\n",
    )
    assert _values(method, "end", None, "error") == {"leg_failed"}
    local = module("local.py", "CODE = 'job_stalled'\ndef run():\n    end(error=CODE)\n")
    with pytest.raises(
        pytest.fail.Exception, match=r"local\.py:3 passes CODE, no parameter of run"
    ):
        _values(local, "end", None, "error")
    top = module("top.py", "end(error=CODE)\n")
    with pytest.raises(pytest.fail.Exception, match=r"top\.py:1 passes CODE outside a function"):
        _values(top, "end", None, "error")


@pytest.mark.parametrize("kind", REMEDIED)
def test_a_failure_says_what_to_do(kind: str) -> None:
    for code, words in ARCHIVE_WORDS[kind].items():
        if kind == "errors" and code == COMPLETED_BY_REASON:
            assert ";" not in words, code
            continue
        what, sep, remedy = words.partition("; ")
        assert sep and what and remedy.strip(), f"{kind} {code}: {words!r}"


def test_no_entry_names_an_operation_or_a_code() -> None:
    named = [
        (kind, code, words)
        for kind, table in ARCHIVE_WORDS.items()
        for code, words in table.items()
        if CODE.search(words)
    ]
    assert named == []


def test_the_setting_behind_a_count_is_a_setting_of_a_skip_reason() -> None:
    for reason, setting in ARCHIVE_SETTINGS.items():
        assert reason in get_args(SkipReason)
        assert setting in Settings.model_fields
