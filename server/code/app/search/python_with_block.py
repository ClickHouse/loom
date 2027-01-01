"""Keep a Python context manager's cleanup with calls on the same instance."""

from __future__ import annotations

import ast
import re
from typing import NamedTuple

from server.code.app.answer_excerpts import called_names
from server.code.app.search.emitted_hook import _without_arguments
from server.code.app.search.factory_member import _wildcard, decorator_call
from server.code.app.search.function_question import (
    _EXTRA_REQUEST,
    _QUOTED_INPUT,
    _REQUEST,
    _TEST_CONTEXT,
    _implementation_request,
    asks_for_behavior_source,
)
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.python_context_manager import _available, _method, _owner_rebound
from server.code.app.search.python_local_helpers import _assignments, _exported, _supplied
from server.code.app.search.python_operations import _methods, _names_owner
from server.code.app.search.receiver_methods import (
    _HOOKS,
    _base,
    _calls,
    _consistent_outlines,
    _Function,
    _unchanged,
)
from server.code.app.search.receiver_methods import (
    _method as _plain_method,
)
from server.code.app.search.state import _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.units import CodeUnit

_CALL = re.compile(r"(?<![\w.])(([a-z_]\w*)\.(\w+))\s*\(")


class _Block(NamedTuple):
    manager: str
    action: str
    calls: dict[str, list[ast.Call]]
    subject: str


def _block(query: str) -> _Block | None:
    matches = list(_CALL.finditer(query))
    if not 2 <= len(matches) <= 6 or not asks_for_behavior_source(query):
        return None
    instance = matches[0][2]
    if len(re.findall(rf"\b{instance}\b", query)) != len(matches):
        return None
    # A test can describe the block's inputs. Keep explicit test requests.
    parts = re.split(r"(?<=[.?!]) ", query)
    questions = " ".join(s for s in parts if s.endswith("?"))
    if any(
        _REQUEST.search(s)
        or _EXTRA_REQUEST.search(s)
        or not _implementation_request(_TEST_CONTEXT.sub("", s))
        for s in parts
        if not s.endswith("?")
    ) or not _implementation_request(questions):
        return None
    managers: set[str] = set()
    calls: dict[str, list[ast.Call]] = {}
    for match in matches:
        if match[2] != instance or not (parsed := decorator_call(query, match)):
            return None
        call, end = parsed
        if query[end:].lstrip().startswith(":"):
            if not re.search(r"(?<!async )\bwith $", query[: match.start()]):
                return None
            managers.add(match[3])
        calls.setdefault(match[3], []).append(call)
    actions = {m[3] for m in _CALL.finditer(questions)} - managers
    if (
        len(managers) != 1
        or len(actions) != 1
        or len(calls) > 3
        or called_names(questions) - managers - actions
    ):
        return None
    # An enclosing caller still inside a block is a condition on the operation.
    subject = re.sub(
        r"\b((?:while|when) (?:my|our|the) )caller(?= is (?:still )?(?:in|inside|within)\b)",
        r"\1outer scope",
        query,
        flags=re.I,
    )
    return _Block(managers.pop(), actions.pop(), calls, subject)


def _instance_method(unit: CodeUnit, *, manager: bool = False) -> ast.FunctionDef | None:
    if not (fn := _method(unit)):
        return None
    args = fn.args.posonlyargs or fn.args.args
    if not args or args[0].arg != "self" or binding_counts(ast.walk(fn))["self"] != 1:
        return None
    if manager:
        if sum(isinstance(n, ast.Yield) for n in ast.walk(fn)) != 1:
            return None
        match fn.decorator_list:
            case [
                ast.Name(id="contextmanager")
                | ast.Attribute(value=ast.Name(id="contextlib"), attr="contextmanager")
            ]:
                pass
            case _:
                return None
    elif fn.decorator_list:
        return None
    # Membership tests do not expose a writable alias to the instance dictionary.
    inspected = {
        n.comparators[0]
        for n in ast.walk(fn)
        if isinstance(n, ast.Compare)
        and len(n.ops) == 1
        and isinstance(n.ops[0], (ast.In, ast.NotIn))
        and isinstance(n.comparators[0], ast.Attribute)
        and n.comparators[0].attr == "__dict__"
    }
    if any(
        (namespace_access(n) and n not in inspected)
        or (isinstance(n, ast.Attribute) and n.attr == "__class__")
        or isinstance(n, (ast.ClassDef, ast.Lambda, ast.AsyncFunctionDef, ast.YieldFrom))
        or (isinstance(n, ast.FunctionDef) and n is not fn)
        or (not manager and isinstance(n, ast.Yield))
        for n in ast.walk(fn)
    ):
        return None
    return fn


def _direct(node: ast.stmt | ast.expr) -> tuple[str, ast.Call] | None:
    match node.value if isinstance(node, ast.Expr) else node:
        case ast.Call(func=ast.Attribute(value=ast.Name(id="self"), attr=name)) as call:
            return name, call
    return None


def _cleanup(
    manager: ast.FunctionDef, action: ast.FunctionDef
) -> list[tuple[str, ast.Call]] | None:
    body = manager.body[1:] if ast.get_docstring(manager) is not None else manager.body
    match body:
        case [
            enter,
            ast.Try(
                body=[ast.Expr(value=ast.Yield(value=None | ast.Constant(value=None)))],
                handlers=[],
                orelse=[],
                finalbody=[leave],
            ),
        ]:
            pass
        case _:
            return None
    if isinstance(enter, ast.Assign) and isinstance(leave, ast.Assign):
        # The same field must be set on both sides of the yield and read by the action.
        if (
            len(enter.targets) == len(leave.targets) == 1
            and isinstance(enter.targets[0], ast.Attribute)
            and isinstance(leave.targets[0], ast.Attribute)
            and enter.targets[0].attr == leave.targets[0].attr
            and _assignments(manager, action) == [enter, leave]
        ):
            return []
        return None
    entry, exit_call = _direct(enter), _direct(leave)
    if not entry or not exit_call or entry[0] == exit_call[0]:
        return None
    # Both calls must receive a parameter of the manager, not a name from another scope.
    shared = {
        a.arg for a in (*manager.args.posonlyargs, *manager.args.args, *manager.args.kwonlyargs)
    } - {"self"}
    for _, call in (entry, exit_call):
        shared.intersection_update(
            a.id for a in [*call.args, *(k.value for k in call.keywords)] if isinstance(a, ast.Name)
        )
    return [entry, exit_call] if shared else None


def _chain(
    ranked: list[CodeUnit], methods: dict[str, int], block: _Block
) -> tuple[dict[str, ast.FunctionDef], tuple[int, ...]] | None:
    functions: dict[str, ast.FunctionDef] = {}

    def add(name: str, calls: list[ast.Call]) -> bool:
        if name not in methods or methods[name] >= _POOL_KEEP:
            return False
        if name not in functions:
            fn = _instance_method(ranked[methods[name]], manager=name == block.manager)
            if not fn:
                return False
            functions[name] = fn
        return all(_supplied(functions[name], c, bound=True) is not None for c in calls)

    for name in block.calls:
        if not add(name, block.calls[name]):
            return None
    manager = functions[block.manager]
    cleanup = _cleanup(manager, functions[block.action])
    if cleanup is None:
        return None
    priority = [block.manager, block.action]
    if cleanup:
        (entry, start), (exit_name, finish) = cleanup
        if (
            set(block.calls) - {block.manager, block.action, entry}
            or exit_name in block.calls
            or not add(entry, [start])
            or not add(exit_name, [finish])
        ):
            return None
        priority.append(exit_name)
        # One direct delegate can hold the actual cleanup behind the public method.
        exit_fn = functions[exit_name]
        if writes_attribute(ast.walk(exit_fn), set(methods)):
            return None
        if calls := _calls(exit_fn, include_discarded=True):
            delegates = [direct for stmt in exit_fn.body if (direct := _direct(stmt))]
            if len(calls) != 1 or len(delegates) != 1:
                return None
            name, call = delegates[0]
            if name in functions or not add(name, [call]):
                return None
            priority.append(name)
    else:
        # When a flag gates iteration, the iterable can explain the unguarded result.
        action = functions[block.action]
        loops = [stmt for stmt in action.body if isinstance(stmt, ast.For)]
        if len(loops) == 1 and (iterator := _direct(loops[0].iter)):
            name, call = iterator
            if name not in functions and name in methods and methods[name] < _POOL_KEEP:
                helper = _plain_method(ranked[methods[name]])
                if (
                    isinstance(helper, ast.FunctionDef)
                    and _supplied(helper, call, bound=True) is not None
                ):
                    functions[name] = helper
    return functions, tuple(methods[n] for n in priority)


def select_with_block(
    ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> tuple[tuple[int, ...], tuple[int, ...], str] | None:
    """Return the related hits, the bodies a small page needs first and the request."""
    root = ranked[0]
    if (
        len(query) > MAX_BODY_CHARS
        or ":" not in query
        or not query.endswith("?")
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or root.kind != "function"
        or root.symbol.count("::") != 2
        or not (block := _block(query))
    ):
        return None
    module, owner, lead = root.symbol.split("::")
    if not owner.isidentifier() or lead not in (block.manager, block.action):
        return None
    scope = f"{module}::{owner}"
    rows = ranked + hidden
    methods = _methods(ranked, scope)
    base = _base(ranked, scope)
    if not base or base[0] or not base[1] or not block.calls.keys() <= methods.keys():
        return None
    # An argument value or local receiver name cannot identify its class.
    prose = _QUOTED_INPUT.sub("''", query.replace("`", ""))
    if _CALL.findall(prose) != _CALL.findall(query):
        return None
    prose = re.sub(rf"\b(?i:{owner})\b(?!\s*\.\w)", owner, _without_arguments(prose))
    package = module.rpartition(".")[0].rpartition(".")[2]
    qualifier = root.path.rpartition("/")[2].removesuffix(".py")
    if package and f"{package}.{owner}" in prose:
        qualifier = package
        prose = re.sub(rf"(?<![\w.]){re.escape(package)}\.{owner}\b", owner, prose)
    if (
        not _names_owner(ranked, hidden, module, owner, prose)
        or _owner_rebound(query, module, owner)
        or re.search(r"\b(?:setattr|delattr)\s*\(", query)
        or any(_wildcard(u) for u in rows if u.path == root.path and not u.symbol)
    ):
        return None
    if not (selection := _chain(ranked, methods, block)):
        return None
    functions, priority = selection
    # The package can replace the cleanup method even when the query never names it.
    if qualifier != "__init__" and not _exported(
        root, rows, qualifier, owner, frozenset(functions.keys() | _HOOKS)
    ):
        return None
    manager = functions[block.manager]
    # Keep the relative ranks of explicitly named calls, including an earlier setup.
    selected = tuple(sorted(methods[n] for n in functions))
    checked = list(selected)
    if "__init__" in methods:
        checked.append(methods["__init__"])
    targets = {ranked[i].symbol for i in checked}
    chain: list[_Function] = list(functions.values())
    if (
        any(unnumbered(u.symbol) in targets for u in hidden)
        or not _available(
            ranked[methods[block.manager]],
            rows,
            qualified=isinstance(manager.decorator_list[0], ast.Attribute),
        )
        or not _unchanged(
            ranked, {n: [i] for n, i in methods.items()}, chain, hidden, read_method=_method
        )
        # A discarded file-level chunk can still contain a method replacement.
        or not _consistent_outlines(rows, hidden, {scope}, checked)
    ):
        return None
    return selected, priority, block.subject
