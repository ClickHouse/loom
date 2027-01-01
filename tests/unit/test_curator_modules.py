"""The curator writes review candidates and correction records, and changes no fact but
where a namespace's administrators set a maintenance rule: the module of that rule
(`curator_maintenance.py`) expires a memory, rejects a proposal, pins a verified memory
and unpins an automatic pin it rotates out, and names the functions of `MAINTENANCE` alone.

The other modules reach the write path of facts only to ask what a write would do: they name
no handler of an operation but those of two reports, and define those of the two
operations they serve, `curator.status` and `curator.opinions_request`. Of the
functions a handler named `<function>_op` hands its call to they name only
`memory.set`'s, called as a dry run. They reach corrections only to open one, record a
stage, close it, cancel it and read where one stands, and never the module that accepts
a plan. The reports are `namespace.audit` and `namespace.validate`, which write
nothing: the module that counts a pass's findings runs them, and it alone names their
handlers.

The census reads the modules' source: a name, an attribute, an import, a keyword of a
class pattern and a text constant. It resolves no binding and follows no call. It does
not see a name or a module path the source does not spell whole, a name with no
underscore inside a longer text (`handler`, `decide`, `suggest`), a name written as a
call's keyword, a value reached under another name (a positional class pattern, a name
bound to something else, the write module as an attribute of its package or of a module
that imports it), or a function of another module that writes a fact itself."""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Iterable
from pathlib import Path
from types import FunctionType, ModuleType, SimpleNamespace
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
# The module of `ALLOWED` and of the functions it hands its write to: a curator module
# imports `ALLOWED` from it under that name, nothing else of it, and never the module.
WRITE_MODULE = "server.memory.app.write"
_WRITE_MODULE_TEXT = re.compile(rf"{re.escape(WRITE_MODULE)}(?!\w)")
# The functions the handlers of `memory.pin`, `knowledge.upsert` and `memory.bulk_set` hand
# their writes to; the last is in a module its handler's module imports whole.
OTHER_WRITES = {"handle_memory_pin", "handle_knowledge_upsert", "handle_memory_bulk_set"}
# The reports of a pass that run through their operation's handler, by the module that
# runs them. Each is a read: its operation declares that it changes nothing.
REPORTS = {"memory/app/finding_counts.py": {"handle_namespace_audit", "handle_namespace_validate"}}
# The module that runs a namespace's own maintenance rule, and what it names: `memory.apply`,
# which it calls to expire, `decide`, which it calls to reject a proposal, and three reads.
RULES = "memory/app/curator_maintenance.py"
MAINTENANCE = {
    "handle_memory_apply",
    "handle_memory_history",
    "handle_memory_list",
    "handle_run_list",
    "decide",
}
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


def _function(handler: Any, name: str) -> Any:
    """What the handler's module holds under `name`, or the first callable of that name
    in a module it imports whole; None when neither holds one."""
    scope = inspect.unwrap(handler).__globals__
    if name in scope:
        return scope[name]
    modules = (m for m in scope.values() if inspect.ismodule(m))
    return next((f for m in modules if callable(f := getattr(m, name, None))), None)


def _handlers(operations: Iterable[Any]) -> set[str]:
    """The name of every operation's handler function, and of the function a handler
    named `<function>_op` hands its call to: the function of that name in the
    handler's module, or in a module it imports."""
    names: set[str] = set()
    for op in operations:
        name = op.handler.__name__
        names.add(name)
        if name.endswith("_op"):
            behind = name.removesuffix("_op")
            # A renamed function would leave a name here that no module can import.
            assert callable(_function(op.handler, behind)), (
                f"{name}: no function {behind} in its module or one it imports"
            )
            names.add(behind)
    return names


def _text(node: ast.AST) -> str | None:
    """The text of a str or bytes constant; None for any other node."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        return node.value.decode("utf-8", "replace")
    return None


def _name_of(node: ast.AST) -> str:
    """The name a node reads, or the attribute it reaches; '' for any other node."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _named(tree: ast.AST) -> dict[str, int]:
    """Every name a module's source holds, with the first line a node that holds it
    starts on: a name it reads or assigns, an attribute it reaches, each part of a module
    path it imports, each name it imports and imports as, a keyword of a class pattern,
    and a text constant, since `getattr(module, "<name>")` reaches a function by its
    name as text. A text counts whole and by each word of it that holds an underscore:
    such a word is a name, not prose, and `pkgutil.resolve_name("<module>:<name>")`
    reaches a function by one. A name bound by `def`, `class`, a parameter,
    `except ... as` or a match capture is no name node and is not held."""
    names: dict[str, int] = {}
    for node in ast.walk(tree):
        found: list[str] = []
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found = (getattr(node, "module", None) or "").split(".")
            for alias in node.names:
                found += [*alias.name.split("."), alias.asname or ""]
        elif isinstance(node, ast.MatchClass):
            found = list(node.kwd_attrs)
        elif (text := _text(node)) is not None:
            found = [text, *(word for word in re.findall(r"\w+", text) if "_" in word)]
        elif _name_of(node):
            found = [_name_of(node)]
        for name in filter(None, found):
            names[name] = min(node.lineno, names.get(name, node.lineno))
    return names


def _refused(name: str, tree: ast.AST, handlers: set[str]) -> dict[str, int]:
    """The names the curator module at `name` may not hold, each with its line: the
    handler of an operation, but for the reports `REPORTS` allows that module, for what
    `MAINTENANCE` allows the module of a namespace's rule and for `ALLOWED`, which
    `_write_uses` reads; the word `handler`, by which an operation taken from the registry
    gives its handler, and so a module of that name, which holds one; and the module that
    accepts a plan."""
    allowed = REPORTS.get(name, set()) | (MAINTENANCE if name == RULES else set())
    refused = (handlers | {"handler", ACCEPTING}) - {ALLOWED} - allowed
    return {n: line for n, line in _named(tree).items() if n in refused}


def _is_write_module(path: str) -> bool:
    """Whether a module path is the write module's, in full or as a relative import
    writes it."""
    return f".{WRITE_MODULE}".endswith(f".{path}")


def _takes_more(node: ast.Import | ast.ImportFrom) -> bool:
    """Whether an import takes more of the write path than `ALLOWED` from the write
    module under its own name: the write module itself, another name of it, or a name
    that holds `ALLOWED` taken from another module or under another name."""
    module = (node.module or "") if isinstance(node, ast.ImportFrom) else ""
    for alias in node.names:
        own = _is_write_module(module) and alias.name == ALLOWED and alias.asname in (None, ALLOWED)
        holds = ALLOWED in alias.name or ALLOWED in (alias.asname or "")
        if _is_write_module(f"{module}.{alias.name}".strip(".")):
            return True
        if (_is_write_module(module) or holds) and not own:
            return True
    return False


def _is_dry_run(call: ast.Call) -> bool:
    """Whether the write the call sends is a dry run as the draft step sends it: its
    first argument is `<write>.model_copy(update={...})`, where every key of the
    update is a constant and the update holds `dry_run`, each time as the constant
    True."""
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
            return bool(flags) and all(
                isinstance(v, ast.Constant) and v.value is True for v in flags
            )
    return False


def _write_uses(tree: ast.AST) -> tuple[int, list[int]]:
    """How many times a module calls `ALLOWED`, and the lines that hold the function's
    name any other way than as the function of the draft step's dry-run call or as its
    import from the write module under its own name, or that import or name the write
    module. A call that is no such dry run may write a fact. A read that binds the
    function to another name or hands it on as a value, an import under another name or
    from another module, a class pattern and a text that holds its name would each let
    the module call it where this census counts no call. A longer name that holds it,
    such as `_handle_memory_set`, is the function it hands its write to, and an import
    of the write module or of another name of it, or a text that holds the module's
    path, reaches the functions beneath that one."""
    calls: set[int] = set()
    wrong: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _name_of(node.func) == ALLOWED:
            calls.add(id(node.func))
            if not _is_dry_run(node):
                wrong.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            beyond = _takes_more(node)
        elif isinstance(node, ast.MatchClass):
            beyond = any(ALLOWED in attr for attr in node.kwd_attrs)
        elif (text := _text(node)) is not None:
            # The module's path as a whole: `write_fence` beside it is another module.
            beyond = ALLOWED in text or bool(_WRITE_MODULE_TEXT.search(text))
        else:
            beyond = ALLOWED in _name_of(node) and id(node) not in calls
        if beyond:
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
    """Fails when a module of the curator names, as a name, an import, a text or a
    word of one that holds an underscore, the handler of an operation, but for those of
    `namespace.audit` and `namespace.validate` in the module that runs them, the
    function behind a handler named `<function>_op` other than `memory.set`'s, or an
    operation's `handler` attribute; holds the name of `memory.set`'s function any
    other way than as the function of the draft step's dry-run call and as its import
    from the write module under its own name; imports or names the write module or
    another name of it; names the module that accepts a plan; or calls a correction
    function other than open, checkpoint, close, cancel and the three reads. Each would
    let a pass change a fact, which only a person's review may. The handlers of the
    curator's own two operations are defined in its modules and named nowhere in
    them."""
    handlers = _handlers(ALL_OPERATIONS)
    assert {ALLOWED, *OTHER_WRITES} <= handlers and len(handlers) > 300
    # The handlers the module docstring gives as not found inside a longer text.
    plain = {n for n in handlers if "_" not in n}
    assert plain == {"decide", "suggest"}, (
        "list each handler with no underscore in its name in this set and, after "
        "`handler`, in this module's docstring"
    )
    words = ", ".join(f"`{word}`" for word in sorted({"handler", *plain}))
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
    assert {*REPORTS, RULES} <= set(names)
    modules = {f"server.{name.removesuffix('.py').replace('/', '.')}" for name in names}
    own = {op.name for op in ALL_OPERATIONS if inspect.unwrap(op.handler).__module__ in modules}
    assert own == OWN
    calls = 0
    corrected: set[str] = set()
    for name, path in names.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        named = _refused(name, tree, handlers)
        assert not named, (
            f"{name}: a handler, an operation's `handler` or the accepting module, named "
            f"as a name or in a text at {named} (name: line). The plain words {words} "
            "are refused whatever they name"
        )
        beyond = _correction_calls(tree) - CORRECTION_CALLS
        assert not beyond, (name, sorted(beyond))
        corrected |= _correction_calls(tree)
        here, wrong = _write_uses(tree)
        assert not wrong, (
            f"{name}: lines {wrong} hold {ALLOWED} outside the dry-run call, or import or "
            f"name {WRITE_MODULE}"
        )
        calls += here
    # The draft step's one call, so the check above is over a call that exists.
    assert calls == 1
    # The correction step's calls, so the check of them is over calls that exist.
    assert corrected == CORRECTION_CALLS


def test_a_maintenance_rule_only_expires_rejects_and_pins() -> None:
    """Fails when the module of a namespace's rule sends `memory.apply` another action than
    `expire`, decides a proposal otherwise than by rejecting it, or writes a version that
    changes more of a stored memory than its pin: only a person's review makes a proposal
    a fact."""
    tree = ast.parse((SERVER / RULES).read_text(encoding="utf-8"))
    dicts = [n for n in ast.walk(tree) if isinstance(n, ast.Dict)]
    actions = [
        ast.unparse(value)
        for node in dicts
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "action"
    ]
    assert actions and set(actions) == {"'expire'"}
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    decided = [ast.unparse(call.args[3]) for call in calls if _name_of(call.func) == "decide"]
    assert decided == ["'reject'"]
    built = [call for call in calls if _name_of(call.func) == "build_memory_version_row"]
    assert [{k.arg for k in call.keywords} for call in built] == [
        {"version", "updated_at", "pinned", "pinned_by"}
    ]


# What `_write_uses` answers for a call on a source's second line that is no dry run,
# and for a use that is no call on its first line and on its second.
_CALL = (1, [2])
_FIRST = (0, [1])
_SECOND = (0, [2])


@pytest.mark.parametrize(
    ("source", "found"),
    [
        pytest.param("async def f(w):\n    await handle_memory_set(w)\n", _CALL, id="no dry run"),
        pytest.param(
            "async def f(w):\n    await handle_memory_set(w, why=g(dry_run=True))\n",
            _CALL,
            id="a dry run of another call",
        ),
        pytest.param(
            "async def f(w):\n    await handle_memory_set(note(w, dry_run=True))\n",
            _CALL,
            id="a dry run of another callee",
        ),
        pytest.param(
            "async def f(w):\n"
            '    await handle_memory_set(copy.replace(w, update={"dry_run": True}))\n',
            _CALL,
            id="a dry run of another copy",
        ),
        pytest.param(
            'async def f(w, k):\n    await handle_memory_set(w.model_copy(update={"key": k}))\n',
            _CALL,
            id="a copy with no dry run",
        ),
        pytest.param(
            'async def f(w):\n    await handle_memory_set(w.model_copy(deep={"dry_run": True}))\n',
            _CALL,
            id="a dry run under another keyword of the copy",
        ),
        pytest.param(
            "async def f(w, later):\n"
            '    await handle_memory_set(w.model_copy(update={"dry_run": True, **later}))\n',
            _CALL,
            id="an update that unpacks a mapping",
        ),
        pytest.param(
            "async def f(w, k):\n"
            '    await handle_memory_set(w.model_copy(update={"dry_run": True, k: False}))\n',
            _CALL,
            id="an update with a computed key",
        ),
        pytest.param(
            'async def f(w):\n    await handle_memory_set(w.model_copy(update={b"dry_run": True}))\n',
            _CALL,
            id="a copy keyed by bytes",
        ),
        pytest.param(
            "async def f(w):\n"
            '    await handle_memory_set(w.model_copy(update={"dry_run": True, "dry_run": False}))\n',
            _CALL,
            id="a dry run set and unset",
        ),
        pytest.param(
            'async def f(w):\n    await handle_memory_set(input=w.model_copy(update={"dry_run": True}))\n',
            _CALL,
            id="a dry run sent by keyword",
        ),
        pytest.param(
            'async def f(w):\n    await handle_memory_set(model_copy(w, update={"dry_run": True}))\n',
            _CALL,
            id="a dry run of a copy that is no method",
        ),
        pytest.param(
            "async def f(w):\n    await handle_memory_set(w.model_copy(update=dict(dry_run=True)))\n",
            _CALL,
            id="an update that is no mapping written out",
        ),
        pytest.param(
            "async def f(w, flag):\n"
            '    await handle_memory_set(w.model_copy(update={"dry_run": flag}))\n',
            _CALL,
            id="a dry run that is no constant",
        ),
        pytest.param("write_fact = handle_memory_set\n", _FIRST, id="bound to another name"),
        pytest.param("write_fact = partial(write.handle_memory_set)\n", _FIRST, id="handed on"),
        pytest.param(
            "from server.memory.app.write import handle_memory_set as write_fact\n",
            _FIRST,
            id="imported under another name",
        ),
        pytest.param(
            "from server.memory.app.handlers import handle_memory_set as write_fact\n",
            _FIRST,
            id="imported under another name from a module that hands it on",
        ),
        pytest.param(
            "from server.memory.app.handlers import _handle_memory_set\n",
            _FIRST,
            id="the function beneath it, imported from a module that hands it on",
        ),
        pytest.param(
            "from server.memory.app.handlers import live_row_by_id as handle_memory_set\n",
            _FIRST,
            id="another function imported under its name",
        ),
        pytest.param(
            "from server.memory.app.handlers import handle_memory_set\n",
            _FIRST,
            id="imported under its own name from a module that hands it on",
        ),
        pytest.param("from . import handle_memory_set\n", _FIRST, id="imported from no module"),
        pytest.param(
            'write_fact = getattr(write, "handle_memory_set")\n', _FIRST, id="named as text"
        ),
        pytest.param(
            'send = getattr(write, b"handle_memory_set".decode())\n', _FIRST, id="named as bytes"
        ),
        pytest.param(
            'send = operator.attrgetter("write.handle_memory_set")(app)\n',
            _FIRST,
            id="named inside a text",
        ),
        pytest.param(
            "match write:\n    case object(handle_memory_set=send):\n        pass\n",
            _SECOND,
            id="a class pattern",
        ),
        pytest.param(
            "async def f(app, w):\n    await app.write._handle_memory_set(w)\n",
            _SECOND,
            id="the function beneath it",
        ),
        pytest.param(
            "from server.memory.app.write import _memory_set_phases\n",
            _FIRST,
            id="another name of the write module",
        ),
        pytest.param(
            "from server.memory.app.write import *\n", _FIRST, id="every name of the write module"
        ),
        pytest.param(
            "from server.memory.app.write import handle_memory_set, _memory_set_phases\n",
            _FIRST,
            id="another name of the write module beside the function",
        ),
        pytest.param(
            "import os, server.memory.app.write\n",
            _FIRST,
            id="the write module after another import",
        ),
        pytest.param(
            "import server.memory.app.write, os\n",
            _FIRST,
            id="the write module before another import",
        ),
        pytest.param("from server.memory.app import write\n", _FIRST, id="the write module"),
        pytest.param(
            "import server.memory.app.write as w\n", _FIRST, id="the write module by its path"
        ),
        pytest.param("from . import write\n", _FIRST, id="the write module, relative"),
        pytest.param(
            'w = sys.modules["server.memory.app.write"]\n', _FIRST, id="the write module as text"
        ),
        pytest.param(
            'send = pkgutil.resolve_name("server.memory.app.write:_memory_set_phases")\n',
            _FIRST,
            id="another name of the write module as text",
        ),
    ],
)
def test_a_use_of_the_write_function_outside_a_dry_run_call_is_found(
    source: str, found: tuple[int, list[int]]
) -> None:
    """Fails when the census passes a module that calls `memory.set`'s function other
    than as the draft step's dry run, that holds its name in a way the census counts no
    call for, or that imports or names the write module or another name of it; or when
    it answers another count of calls or another line than the source holds."""
    assert _write_uses(ast.parse(source)) == found


_IMPORT = "from server.memory.app.write import handle_memory_set"
_DRY_RUN = 'w.model_copy(update={"dry_run": True})'


@pytest.mark.parametrize(
    ("imported", "write"),
    [
        pytest.param(_IMPORT, _DRY_RUN, id="the draft step's call"),
        pytest.param(
            _IMPORT,
            'w.model_copy(update={"key": k, "dry_run": True})',
            id="another field written out beside the dry run",
        ),
        pytest.param(f"{_IMPORT} as handle_memory_set", _DRY_RUN, id="imported as its own name"),
        pytest.param("from .write import handle_memory_set", _DRY_RUN, id="a relative import"),
    ],
)
def test_a_dry_run_call_of_the_write_function_is_counted(imported: str, write: str) -> None:
    """Fails when the census refuses the call the draft step makes, the same call with
    another field written out beside `dry_run`, or the function's import from the write
    module under its own name."""
    source = f"{imported}\nasync def f(w, k):\n    return await handle_memory_set({write})\n"
    assert _write_uses(ast.parse(source)) == (1, [])


@pytest.mark.parametrize(
    "source",
    [
        'fence = sys.modules["server.memory.app.write_fence"]\n',
        "from server.memory.app.write_fence import held\n",
        "from server.memory.app import write_notes\n",
    ],
)
def test_a_module_beside_the_write_module_is_not_the_write_module(source: str) -> None:
    """Fails when the census reads a module whose path begins with the write module's,
    such as `write_fence`, as the write module."""
    assert _write_uses(ast.parse(source)) == (0, [])


_DRAFTS = "memory/app/curator_drafts.py"
_AUDIT = "from server.memory.app.handlers import handle_namespace_audit\n"


@pytest.mark.parametrize(
    ("name", "source", "refused"),
    [
        pytest.param(
            _DRAFTS,
            "send = OPERATIONS_BY_NAME[op].handler\n",
            {"handler": 1},
            id="an operation's handler",
        ),
        pytest.param(
            _DRAFTS,
            "from server.operations.handler import run\n",
            {"handler": 1},
            id="a module named handler",
        ),
        pytest.param(
            _DRAFTS,
            'pin = getattr(handlers, "handle_memory_pin")\n',
            {"handle_memory_pin": 1},
            id="a handler as text",
        ),
        pytest.param(
            "memory/store/finding_counts.py",
            _AUDIT,
            {"handle_namespace_audit": 1},
            id="a report's handler outside the module that runs it",
        ),
        pytest.param(
            "memory/app/finding_counts.py",
            _AUDIT,
            {},
            id="a report's handler in the module that runs it",
        ),
        pytest.param(
            _DRAFTS,
            "\nimport server.knowledge.app.corrections_apply\n",
            {ACCEPTING: 2},
            id="the accepting module",
        ),
        pytest.param(_DRAFTS, f"{_IMPORT}\n", {}, id="memory.set's function"),
        pytest.param(
            _DRAFTS,
            "async def handle_memory_pin(w):\n    return w\n",
            {},
            id="a function defined under a handler's name",
        ),
        pytest.param(
            _DRAFTS,
            "async def handle_memory_pin(w):\n    return w\nx = handle_memory_pin\n",
            {"handle_memory_pin": 3},
            id="a function defined under a handler's name and read",
        ),
    ],
)
def test_a_name_a_curator_module_may_not_hold_is_refused(
    name: str, source: str, refused: dict[str, int]
) -> None:
    """Fails when the census passes a curator module that holds the handler of an
    operation, the word `handler` or the accepting module, refuses the handlers of the
    two reports in the module that runs them, or allows them in another; or when it
    refuses a function defined under a handler's name or the import of `memory.set`'s
    function."""
    assert set(REPORTS) == {"memory/app/finding_counts.py"}
    assert _refused(name, ast.parse(source), _handlers(ALL_OPERATIONS)) == refused


def test_a_name_is_found_as_text_in_a_module_path_and_in_a_class_pattern() -> None:
    """Fails when the census misses a handler a module holds as text or inside one, the
    accepting module in the path of an import or inside a text, or an operation's
    `handler` read as an attribute, a whole text, a subscript's text or a class
    pattern's keyword."""
    by_text = ast.parse('pin = getattr(handlers, "handle_memory_pin")\n')
    assert _named(by_text) == {"pin": 1, "getattr": 1, "handlers": 1, "handle_memory_pin": 1}
    inside = 'pin = pkgutil.resolve_name("server.memory.app.handlers:handle_memory_pin")\n'
    assert "handle_memory_pin" in _named(ast.parse(inside))
    # A word of prose is no name: only the whole text and its words with an underscore.
    prose = _named(ast.parse('"""The step may decide on a handler here."""\n'))
    assert list(prose) == ["The step may decide on a handler here."]
    # So a name with no underscore is found as a whole text and not inside a longer one.
    assert "decide" in _named(ast.parse('send = getattr(change_requests, "decide")\n'))
    longer = 'send = pkgutil.resolve_name("server.memory.app.change_requests:decide")\n'
    assert "decide" not in _named(ast.parse(longer))
    # The first line a node that holds a name starts on, whatever order the walk meets
    # its nodes in.
    assert _named(ast.parse("f(a)\na = 1\n"))["a"] == 1
    for accepting in (
        "from server.knowledge.app.corrections_apply import _accept\n",
        'apply = importlib.import_module("server.knowledge.app.corrections_apply")\n',
    ):
        assert ACCEPTING in _named(ast.parse(accepting)), accepting
    for source in (
        "send = OPERATIONS_BY_NAME[op].handler\n",
        'send = getattr(OPERATIONS_BY_NAME[op], "handler")\n',
        'send = vars(op)["handler"]\n',
        "match op:\n    case Operation(handler=send):\n        pass\n",
    ):
        assert "handler" in _named(ast.parse(source)), source


async def _lonely_op() -> None:
    """A handler named `<function>_op` whose module holds no such function."""


async def _paired() -> None:
    """The function `_paired_op` hands its call to."""


async def _paired_op() -> None:
    await _paired()


async def parse_op() -> None:
    """A handler whose function, `parse`, is in a module this one imports whole."""
    ast.parse("")


def _handler_among(scope: dict[str, Any]) -> Any:
    """A handler whose module holds the names of `scope`."""
    return FunctionType(_paired_op.__code__, scope, "far_op")


def test_a_handler_whose_function_is_gone_fails_the_census() -> None:
    """Fails when a handler named `<function>_op` passes with no function of that name
    in its module or one it imports: the census would then guard a name no module can
    import; or when a handler whose function is in a module its own imports whole is
    refused; or when a value an imported module holds under the name counts as the
    function, or hides the function a later module holds; or when a handler whose own
    module holds a value that is no function under the name passes for a function a
    module it imports holds."""
    with pytest.raises(AssertionError, match="_lonely_op: no function _lonely in its module"):
        _handlers([SimpleNamespace(handler=_lonely_op)])
    assert _handlers([SimpleNamespace(handler=_paired_op)]) == {"_paired_op", "_paired"}
    assert _handlers([SimpleNamespace(handler=parse_op)]) == {"parse_op", "parse"}
    value, function = ModuleType("value"), ModuleType("function")
    vars(value)["far"], vars(function)["far"] = 1, _paired
    assert _function(_handler_among({"a": value}), "far") is None
    assert _function(_handler_among({"a": value, "b": function}), "far") is _paired
    # The handler's own module decides first, whatever it holds under the name.
    with pytest.raises(AssertionError, match="far_op: no function far in its module"):
        _handlers([SimpleNamespace(handler=_handler_among({"far": 1, "b": function}))])
