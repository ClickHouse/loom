"""The curator writes review candidates and correction records, and changes no fact.
Its modules reach the write path of facts only to ask what a write would do: they name
no handler of an operation, and of the functions a handler named `<function>_op` hands
its call to only `memory.set`'s, which is called as a dry run. They reach corrections
only to open one, record a stage, close it, cancel it and read where one stands, and
never the module that accepts a plan. The module that counts a pass's findings names
the handlers of the two reports it runs, which write nothing."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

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
# The reports a pass counts, by the one module that runs them. Each is a read: its
# operation declares that it changes nothing.
REPORTS = {"finding_counts.py": {"handle_namespace_audit", "handle_namespace_validate"}}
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


def _handlers() -> set[str]:
    """The name of every operation's handler function, and of the function a handler
    named `<function>_op` hands its call to: the function of that name in the
    handler's module."""
    names: set[str] = set()
    for op in ALL_OPERATIONS:
        name = op.handler.__name__
        names.add(name)
        if name.endswith("_op"):
            behind = name.removesuffix("_op")
            # A renamed function would leave a name here that no module can import.
            assert callable(inspect.unwrap(op.handler).__globals__.get(behind)), name
            names.add(behind)
    return names


def _named(tree: ast.AST) -> set[str]:
    """Every name a module reads, imports or reaches as an attribute."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.name.rsplit(".", 1)[-1] for alias in node.names)
            names.update(alias.asname for alias in node.names if alias.asname)
    return names


def _defined(tree: ast.AST) -> set[str]:
    """The functions a module defines itself: an operation's own handler lives in one."""
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _reads(node: ast.AST) -> bool:
    """Whether the node reads `ALLOWED`: by its name, or as an attribute of a module."""
    return (isinstance(node, ast.Name) and node.id == ALLOWED) or (
        isinstance(node, ast.Attribute) and node.attr == ALLOWED
    )


def _is_dry_run(call: ast.Call) -> bool:
    """Whether the call's argument sets `dry_run` to the constant True: as a keyword,
    or as an entry of the `update` a copy of the write is made with."""
    for node in ast.walk(call):
        if (
            isinstance(node, ast.keyword)
            and node.arg == "dry_run"
            and isinstance(node.value, ast.Constant)
            and node.value.value is True
        ):
            return True
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "dry_run"
                    and isinstance(value, ast.Constant)
                    and value.value is True
                ):
                    return True
    return False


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
    """Fails when a module of the curator imports or names the handler of any operation
    other than the two reports a pass counts, or the function behind a handler named
    `<function>_op` other than `memory.set`'s, names that one anywhere but as the
    function of a call with `dry_run=True`, names the module that accepts a plan, or
    calls a correction function other than open, checkpoint, close, cancel and the
    three reads: each would let a pass change a fact, which only a person's review
    may."""
    handlers = _handlers()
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
    calls = 0
    corrected: set[str] = set()
    for path in MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        named = (_named(tree) & handlers) - _defined(tree)
        named -= REPORTS.get(path.name, set())
        assert named <= {ALLOWED}, (path.name, sorted(named - {ALLOWED}))
        assert ACCEPTING not in _named(tree), path.name
        beyond = _correction_calls(tree) - CORRECTION_CALLS
        assert not beyond, (path.name, sorted(beyond))
        corrected |= _correction_calls(tree)
        called: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _reads(node.func):
                calls += 1
                called.add(id(node.func))
                assert _is_dry_run(node), f"{path.name}:{node.lineno} is not a dry run"
        # The function is read only to be called there: never bound to another name or
        # handed on as a value, to be called elsewhere.
        for node in ast.walk(tree):
            if _reads(node):
                assert id(node) in called, f"{path.name}:{getattr(node, 'lineno', 0)}"
    # The draft step's one call, so the check above is over a call that exists.
    assert calls == 1
    # The correction step's calls, so the check of them is over calls that exist.
    assert corrected == CORRECTION_CALLS
