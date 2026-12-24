"""The curator writes review candidates and correction records, and changes no fact.
Its modules reach the write path of facts only to ask what a write would do: they name
no handler of an operation but those of the two operations they serve themselves,
`curator.status` and `curator.opinions_request`, and of the functions a handler named
`<function>_op` hands its call to only `memory.set`'s, which is called as a dry run.
They reach corrections only to open one, record a stage, close it, cancel it and read
where one stands, and never the module that accepts a plan. The module that counts a
pass's findings names the handlers of `namespace.audit` and `namespace.validate`, two
of the reports it runs, which write nothing.

The census reads the names a module's source holds, as a name, an import, an attribute
or text. A name built while the module runs is not seen."""

from __future__ import annotations

import ast
import inspect
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.operations.registry import ALL_OPERATIONS

SERVER = Path(__file__).resolve().parents[2] / "server"
# Every module of the scheduled pass and of what it writes: the worker, each step, the
# gates, the prompts, the codes, the finding counts and the store.
MODULES = sorted(
    [
        *SERVER.glob("memory/workers/curator*.py"),
        *SERVER.glob("memory/app/curator*.py"),
        *SERVER.glob("memory/domain/curator*.py"),
        *SERVER.glob("memory/store/curator*.py"),
        *SERVER.glob("memory/*/finding_counts.py"),
    ]
)
# The function `memory.set`'s handler (`handle_memory_set_op`) hands its write to: the
# one a curator module may name, to call as a dry run.
ALLOWED = "handle_memory_set"
# The functions the handlers of `memory.pin` and `knowledge.upsert` hand their writes to.
OTHER_WRITES = {"handle_memory_pin", "handle_knowledge_upsert"}
# The reports of a pass that run through their operation's handler, by the module that
# runs them. Each is a read: its operation declares that it changes nothing.
REPORTS = {"memory/app/finding_counts.py": {"handle_namespace_audit", "handle_namespace_validate"}}
# The operations whose handler a curator module defines: the two the curator serves.
OWN = {"curator.status", "curator.opinions_request"}
# The module of the correction functions as a curator module imports it, and the module
# that accepts and applies a plan.
CORRECTIONS = "corrections"
ACCEPTING = "corrections_apply"
# What a curator module calls of the correction functions: the four writes of a
# correction's own record, the two reads the step decides by, and the read the status
# links a reported fact to its newest correction by.
CORRECTION_CALLS = {
    "open_correction",
    "checkpoint_correction",
    "close_correction",
    "cancel_correction",
    "newest_attempt",
    "every_replica_stores_corrections",
    "newest_for_reports",
}
# The tuple a correction function is called as and the row the status's read answers:
# values, not functions.
VALUES = {"Caller", "CorrectionLink"}


def _bare(name: str) -> str:
    """A name without its leading underscores: `_handle_memory_set` is the function
    `handle_memory_set` hands its write to."""
    return name.lstrip("_")


def _handlers(operations: Iterable[Any]) -> set[str]:
    """The name of every operation's handler function, and of the function a handler
    named `<function>_op` hands its call to: the function of that name in the
    handler's module."""
    names: set[str] = set()
    for op in operations:
        name = op.handler.__name__
        names.add(name)
        if name.endswith("_op"):
            behind = name.removesuffix("_op")
            # A renamed function would leave a name here that no module can import.
            assert callable(inspect.unwrap(op.handler).__globals__.get(behind)), (
                f"{name}: no function {behind} in its module"
            )
            names.add(behind)
    return names


def _named(tree: ast.AST) -> dict[str, int]:
    """Every name a module reads, imports, reaches as an attribute or holds as text,
    without its leading underscores, with the first line that holds it:
    `getattr(module, "<name>")` reaches a function by its name as text."""
    names: dict[str, int] = {}
    for node in ast.walk(tree):
        found: list[str] = []
        if isinstance(node, ast.Name):
            found = [node.id]
        elif isinstance(node, ast.Attribute):
            found = [node.attr]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found = [node.value]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            found = [alias.name.rsplit(".", 1)[-1] for alias in node.names]
            found += [alias.asname for alias in node.names if alias.asname]
        for name in found:
            names[_bare(name)] = min(node.lineno, names.get(_bare(name), node.lineno))
    return names


def _defined(tree: ast.AST) -> set[str]:
    """The functions a module defines itself: an operation's own handler lives in one."""
    return {
        _bare(node.name)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _handler_reads(tree: ast.AST) -> list[int]:
    """The lines where a module reads the attribute `handler`: an operation taken from
    the registry gives its handler that way, under no name this census reads."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "handler"
    ]


def _write_name(node: ast.AST) -> str:
    """The name the node reads `ALLOWED`, or the function beneath it, by: a name, or an
    attribute of a module. No text for any other node."""
    name = ""
    if isinstance(node, ast.Name):
        name = node.id
    elif isinstance(node, ast.Attribute):
        name = node.attr
    return name if _bare(name) == ALLOWED else ""


def _true(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_dry_run(call: ast.Call) -> bool:
    """Whether the write the call sends is a dry run as the draft step sends it: its
    first argument is `<write>.model_copy(update={...})`, where every key of the
    update is written out as text and `dry_run` is the constant True."""
    if not call.args or not isinstance(write := call.args[0], ast.Call):
        return False
    if not (isinstance(write.func, ast.Attribute) and write.func.attr == "model_copy"):
        return False
    for keyword in write.keywords:
        if keyword.arg == "update" and isinstance(keyword.value, ast.Dict):
            keys = keyword.value.keys
            # An unpacked mapping has no key here, and a computed key may be `dry_run`.
            if not all(isinstance(k, ast.Constant) for k in keys):
                return False
            flags = [
                v
                for k, v in zip(keys, keyword.value.values, strict=True)
                if isinstance(k, ast.Constant) and k.value == "dry_run"
            ]
            return bool(flags) and all(_true(v) for v in flags)
    return False


def _write_uses(tree: ast.AST) -> tuple[int, list[int]]:
    """How many times a module calls `ALLOWED`, and the lines where it uses the function
    any other way than as the function of the draft step's dry-run call. A call that is
    no such dry run may write a fact. A read that binds the function to another name or
    hands it on as a value, an import under another name and its name as text would
    each let the module call it where this census sees no call. The same name behind
    leading underscores is the function `ALLOWED` hands its write to."""
    calls: set[int] = set()
    wrong: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _write_name(node.func) == ALLOWED:
            calls.add(id(node.func))
            if not _is_dry_run(node):
                wrong.append(node.lineno)
    for node in ast.walk(tree):
        if _write_name(node):
            if id(node) not in calls:
                wrong.append(node.lineno)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _bare(node.value) == ALLOWED:
                wrong.append(node.lineno)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.name.rsplit(".", 1)[-1]
                renamed = alias.asname not in (None, ALLOWED)
                if _bare(name) == ALLOWED and (name != ALLOWED or renamed):
                    wrong.append(node.lineno)
    return len(calls), sorted(wrong)


def _correction_calls(tree: ast.AST) -> set[str]:
    """The correction functions a module calls: each `corrections.<name>(...)`, and each
    name it imports from that module."""
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == CORRECTIONS
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(f"app.{CORRECTIONS}"):
            called.update(alias.name for alias in node.names)
    return called - VALUES


def test_the_curator_writes_only_drafts_and_corrections() -> None:
    """Fails when a module of the curator imports or names, as a name or as text, the
    handler of any operation other than its own two, `namespace.audit` and
    `namespace.validate`, or the function behind a handler named `<function>_op` other
    than `memory.set`'s, reads an operation's `handler` attribute, uses `memory.set`'s
    function any other way than as the function of the draft step's dry-run call, names
    the module that accepts a plan, or calls a correction function other than open,
    checkpoint, close, cancel and the three reads: each would let a pass change a fact,
    which only a person's review may."""
    handlers = _handlers(ALL_OPERATIONS)
    assert {ALLOWED, *OTHER_WRITES} <= handlers and len(handlers) > 300
    assert {path.name for path in MODULES} >= {
        "curator.py",
        "curator_corrections.py",
        "curator_drafts.py",
        "curator_opinions.py",
        "curator_questions.py",
        "curator_gates.py",
        "curator_prompts.py",
        "finding_counts.py",
    }
    reads = {op.handler.__name__ for op in ALL_OPERATIONS if op.read_only}
    assert set().union(*REPORTS.values()) <= reads
    assert ACCEPTING in {p.stem for p in SERVER.glob("knowledge/app/*.py")}
    names = {path.relative_to(SERVER).as_posix(): path for path in MODULES}
    assert set(REPORTS) <= set(names)
    modules = {f"server.{name.removesuffix('.py').replace('/', '.')}" for name in names}
    own = {op.name for op in ALL_OPERATIONS if inspect.unwrap(op.handler).__module__ in modules}
    assert own == OWN
    calls = 0
    corrected: set[str] = set()
    for name, path in names.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        refused = handlers - {ALLOWED} - _defined(tree) - REPORTS.get(name, set())
        named = {n: line for n, line in _named(tree).items() if n in refused}
        assert not named, f"{name}: a handler named, as a name or as text, at {named} (name: line)"
        assert not _handler_reads(tree), (name, _handler_reads(tree))
        assert ACCEPTING not in _named(tree), name
        beyond = _correction_calls(tree) - CORRECTION_CALLS
        assert not beyond, (name, sorted(beyond))
        corrected |= _correction_calls(tree)
        here, wrong = _write_uses(tree)
        assert not wrong, f"{name}: lines {wrong} use {ALLOWED} outside the dry-run call"
        calls += here
    # The draft step's one call, so the check above is over a call that exists.
    assert calls == 1
    # The correction step's calls, so the check of them is over calls that exist.
    assert corrected == CORRECTION_CALLS


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("async def f(w):\n    await handle_memory_set(w)\n", id="no dry run"),
        pytest.param(
            "async def f(w):\n    await handle_memory_set(w, why=g(dry_run=True))\n",
            id="a dry run of another call",
        ),
        pytest.param(
            "async def f(w):\n    await handle_memory_set(note(w, dry_run=True))\n",
            id="a dry run of another callee",
        ),
        pytest.param(
            "async def f(w, later):\n"
            '    await handle_memory_set(w.model_copy(update={"dry_run": True, **later}))\n',
            id="an update that unpacks a mapping",
        ),
        pytest.param(
            "async def f(w, k):\n"
            '    await handle_memory_set(w.model_copy(update={"dry_run": True, k: False}))\n',
            id="an update with a computed key",
        ),
        pytest.param(
            "async def f(w):\n"
            '    await handle_memory_set(w.model_copy(update={"dry_run": True, "dry_run": False}))\n',
            id="a dry run set twice",
        ),
        pytest.param(
            "async def f(w):\n"
            '    await write._handle_memory_set(w.model_copy(update={"dry_run": True}))\n',
            id="the function beneath it",
        ),
        pytest.param(
            "from server.memory.app.write import _handle_memory_set\n",
            id="the function beneath it, imported",
        ),
        pytest.param("write_fact = handle_memory_set\n", id="bound to another name"),
        pytest.param("write_fact = partial(write.handle_memory_set)\n", id="handed on"),
        pytest.param(
            "from server.memory.app.write import handle_memory_set as write_fact\n",
            id="imported under another name",
        ),
        pytest.param('write_fact = getattr(write, "handle_memory_set")\n', id="named as text"),
    ],
)
def test_a_use_of_the_write_function_outside_a_dry_run_call_is_found(source: str) -> None:
    """Fails when the census passes a module that calls `memory.set`'s function other
    than as the draft step's dry run, or that reaches it, or the function beneath it,
    in a way the census counts no call for."""
    _, wrong = _write_uses(ast.parse(source))
    assert wrong


@pytest.mark.parametrize(
    "write",
    ['w.model_copy(update={"dry_run": True})', 'w.model_copy(update={"key": k, "dry_run": True})'],
)
def test_a_dry_run_call_of_the_write_function_is_counted(write: str) -> None:
    """Fails when the census refuses the call the draft step makes, or the same call
    with another field written out beside `dry_run`."""
    source = (
        "from server.memory.app.write import handle_memory_set\n"
        f"async def f(w, k):\n    return await handle_memory_set({write})\n"
    )
    assert _write_uses(ast.parse(source)) == (1, [])


def test_a_handler_is_found_by_text_by_its_private_name_and_through_the_registry() -> None:
    """Fails when the census misses a handler a module holds as text or behind leading
    underscores, or a read of an operation's `handler` attribute."""
    by_text = ast.parse('pin = getattr(handlers, "handle_memory_pin")\n')
    assert _named(by_text) == {"pin": 1, "getattr": 1, "handlers": 1, "handle_memory_pin": 1}
    assert "handle_memory_pin" in _named(ast.parse("from w import _handle_memory_pin as p\n"))
    assert _handler_reads(ast.parse("x = 1\ny = OPERATIONS_BY_NAME[op].handler(w)\n")) == [2]
    assert _handler_reads(ast.parse("handler = OPERATIONS_BY_NAME[op]\n")) == []


async def _lonely_op() -> None:
    """A handler named `<function>_op` whose module holds no such function."""


async def _paired() -> None:
    """The function `_paired_op` hands its call to."""


async def _paired_op() -> None:
    await _paired()


def test_a_handler_whose_function_is_gone_fails_the_census() -> None:
    """Fails when a handler named `<function>_op` passes with no function of that name
    in its module: the census would then guard a name no module can import."""
    with pytest.raises(AssertionError, match="_lonely_op: no function _lonely in its module"):
        _handlers([SimpleNamespace(handler=_lonely_op)])
    assert _handlers([SimpleNamespace(handler=_paired_op)]) == {"_paired_op", "_paired"}
