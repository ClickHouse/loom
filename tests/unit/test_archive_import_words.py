"""Every code an archive import job answers has the words a person reads, the same in the
dashboard's copy: each state, skip reason and live status, each error the leg ends a job
on and each reason under it (read from the code that raises them), and each pause and
undo outcome. A failure says what to do, and no entry names an operation or a code. The
dashboard's copy of the state sets, and of the source kinds that import an export, is the
server's."""

from __future__ import annotations

import ast
import functools
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import get_args

import pytest

from server.knowledge.app.archive_import import STOPPABLE
from server.knowledge.domain.archive_jobs import (
    ARCHIVE_SETTINGS,
    ARCHIVE_WORDS,
    ENDED,
    KNOWN,
    OPEN,
    UNDOING,
)
from server.knowledge.domain.slack import FOLLOW_STATES
from server.knowledge.domain.slack_archive import ARCHIVE_KINDS, SkipReason
from server.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
COPY = ROOT / "frontend/src/lib/archiveImportWords.json"
STATES = ROOT / "frontend/src/lib/archiveImportStates.json"
APP = ROOT / "server/knowledge/app"
LEG = APP / "archive_leg.py"
READERS = (APP / "archive_parts.py", LEG)
FORMAT = ROOT / "server/knowledge/domain/slack_archive.py"
# The attributes of a caught exception the reader follows, each to the modules that raise
# it and the position its value is raised at: `e.code` under `except ArchiveUnreadable as
# e` stands for each code an ArchiveUnreadable is raised with.
CAUGHT: dict[tuple[str, str], tuple[tuple[Path, ...], int]] = {
    ("ArchiveUnreadable", "code"): (READERS, 0),
    ("ArchiveUnreadable", "reason"): (READERS, 1),
    ("ArchivePaused", "reason"): (tuple(APP.glob("*.py")), 0),
    ("ArchiveFormatError", "reason"): ((FORMAT,), 0),
}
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
    module passes for it where it calls that function, and an attribute in `CAUGHT` of a
    caught exception for each value the exception is raised with; any other argument fails,
    naming the call, since its values cannot be read."""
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
            elif (raised := _caught(path, arg)) is not None:
                found |= raised
            else:
                where = f"{path.name}:{call.lineno} passes {ast.unparse(arg)}"
                pytest.fail(f"{where}: give the code as a text constant")
    return found


def _caught(path: Path, arg: ast.expr) -> set[str] | None:
    """The values `arg`, an attribute in `CAUGHT` of the exception an enclosing `except`
    names, is raised with; None for any other expression."""
    if not (isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name)):
        return None
    _, parents = _parse(path)
    bound = arg.value.id
    node = parents.get(arg)
    while node is not None and not (isinstance(node, ast.ExceptHandler) and node.name == bound):
        node = parents.get(node)
    if not (isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name)):
        return None
    error = node.type.id
    raised = CAUGHT.get((error, arg.attr))
    return None if raised is None else _raised(raised[0], error, raised[1])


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


def _default(path: Path, name: str, param: str) -> set[str]:
    """The text constant the module's function `name` defaults its parameter `param` to,
    which a call that leaves the parameter out passes; none for no such default."""
    tree, _ = _parse(path)
    found: set[str] = set()
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name == name):
            continue
        positional = [*fn.args.posonlyargs, *fn.args.args]
        defaults = [
            *zip(
                positional[len(positional) - len(fn.args.defaults) :],
                fn.args.defaults,
                strict=True,
            ),
            *zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True),
        ]
        found |= {
            d.value
            for a, d in defaults
            if a.arg == param and isinstance(d, ast.Constant) and isinstance(d.value, str)
        }
    return found


def test_the_dashboard_copy_is_the_server_table() -> None:
    assert json.loads(COPY.read_text(encoding="utf-8")) == ARCHIVE_WORDS
    sets = {
        "open": OPEN,
        "stoppable": STOPPABLE,
        "ended": ENDED,
        "undoing": UNDOING,
        "kinds": ARCHIVE_KINDS,
    }
    assert json.loads(STATES.read_text(encoding="utf-8")) == {
        name: sorted(states) for name, states in sets.items()
    }


# Read in the test, so a code the reader cannot follow fails its own case.
@pytest.mark.parametrize(
    ("kind", "read"),
    [
        ("states", lambda: KNOWN),
        ("skip", lambda: frozenset(get_args(SkipReason))),
        ("live_status", lambda: frozenset({"not_held", *FOLLOW_STATES})),
        ("errors", lambda: _values(LEG, "end", None, "error")),
        ("error_reasons", lambda: _values(LEG, "end", None, "error_reason")),
        ("paused", lambda: _values(LEG, "pause", 0)),
        (
            "undo_outcomes",
            lambda: _values(LEG, "_restore", 2, "why") | _default(LEG, "_restore", "why"),
        ),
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
    # A stall gives an undo's job back through `_restore`'s default, a failing turn by name.
    assert "stalled" in _default(LEG, "_restore", "why")
    assert "failed" in _values(LEG, "_restore", 2, "why")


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


def test_the_reader_follows_a_caught_exception_to_its_raises(tmp_path: Path) -> None:
    path = tmp_path / "leg.py"
    path.write_text(
        "def run(job):\n    try:\n        go()\n    except ArchiveUnreadable as e:\n"
        "        job.end('failed', error=e.code)\n",
        encoding="utf-8",
    )
    raised = _raised(READERS, "ArchiveUnreadable", 0)
    assert raised and _values(path, "end", None, "error") == raised


@pytest.mark.parametrize(
    ("body", "passed"),
    [
        ("job.end('failed', error=other.code)", "other.code"),
        ("job.end('failed', error=codes[0])", "codes[0]"),
        ("job.end('failed', error=code())", "code()"),
        ("job.end('failed', error=f'leg_{n}')", "f'leg_{n}'"),
        (
            "try:\n        go()\n    except ValueError as e:\n        job.end('failed', error=e.code)",
            "e.code",
        ),
        (
            "try:\n        go()\n    except ArchiveUnreadable as e:\n"
            "        job.end('failed', error=e.args)",
            "e.args",
        ),
    ],
)
def test_the_reader_names_an_argument_it_cannot_read(
    tmp_path: Path, body: str, passed: str
) -> None:
    path = tmp_path / "leg.py"
    path.write_text(f"def run(job, other, codes, n):\n    {body}\n", encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match=rf"leg\.py:\d+ passes {re.escape(passed)}:"):
        _values(path, "end", None, "error")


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
