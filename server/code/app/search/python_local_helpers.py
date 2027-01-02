"""Keep a called Python function with the local defaults it consumes."""

from __future__ import annotations

import ast
import re

from server.code.app.search.constructors import _initializer, named_owner
from server.code.app.search.factory_member import _wildcard, decorator_call
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.public_import import (
    _changes_export,
    _changes_receiver,
    _class_body,
    _module,
    imported_function,
)
from server.code.app.search.python_bindings import binding_counts
from server.code.app.search.python_branches import _callee, _function
from server.code.app.search.python_operations import _methods
from server.code.app.search.ranked_python import plain_function, source_lines
from server.code.app.search.receiver_methods import (
    _OVERRIDES,
    _calls,
    _outline_source,
    _replaced,
    _unchanged,
)
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.lang_python import module_files
from server.code.domain.extract.py_member_reads import _binding_nodes
from server.code.domain.units import CodeUnit


def _exported(
    root: CodeUnit,
    rows: list[CodeUnit],
    package: str,
    name: str,
    related: frozenset[str],
    *,
    initializer: str = "",
) -> bool:
    directory, _, file = root.path.rpartition("/")
    path = directory + "/__init__.py"
    # A second source root can expose the same short module or package name.
    others = {u.path for u in rows if u.path.endswith(".py")} - {root.path, path}
    spellings = tuple("/" + p for p in module_files(package))
    if any(("/" + other).endswith(spellings) for other in others):
        return False
    direct = package != directory.rpartition("/")[2]
    if direct and package != file.removesuffix(".py"):
        return False
    # A package can shadow the module, and importing a submodule can
    # replace an earlier export even without a visible assignment.
    if root.path.removesuffix(".py") + "/__init__.py" in others or others.intersection(
        module_files(f"{directory}/{name}")
    ):
        return False
    parts = sorted((u for u in rows if u.path == path), key=lambda u: u.start_line)
    if not parts and not initializer:
        return direct
    if parts and (parts[0].start_line != 1 or sum(len(u.body) for u in parts) > MAX_BODY_CHARS):
        return False
    # An import list can straddle two adjacent file chunks.
    text = "" if parts else initializer
    end = 0
    for part in parts:
        if part.start_line <= end or part.symbol or not (lines := source_lines(part)):
            return False
        if part.start_line != end + 1:
            # Never close an import across missing source.
            if not _module(text, path):
                return False
            text += "\n"
        text += "".join(lines)
        end = part.end_line
    try:
        # Importing the submodule also executes its package initializer.
        if direct:
            return not _changes_export(ast.parse(text), {name, *related})
        return (
            imported_function(path, name, {path: text}, {root.path}, related=related) == root.path
        )
    except (SyntaxError, ValueError, RecursionError):
        return False


def _supplied(fn: ast.FunctionDef, call: ast.Call, *, bound: bool) -> set[str] | None:
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    # The constructor and instance method receive the newly created instance.
    count = len(call.args) + int(bound)
    if count > len(positional) or any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    supplied = {arg.arg for arg in positional[:count]}
    allowed = {a.arg for a in (*args.args, *args.kwonlyargs)}
    for kw in call.keywords:
        if not kw.arg or kw.arg in supplied or kw.arg not in allowed:
            return None
        supplied.add(kw.arg)
    required = positional[: len(positional) - len(args.defaults)]
    required.extend(a for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None)
    return supplied if all(a.arg in supplied for a in required) else None


def _result_calls(fn: ast.FunctionDef) -> set[str]:
    """Trace a returned value or the elements appended to a returned list."""
    nodes = _binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    values = [node.value for node in nodes if isinstance(node, ast.Return) and node.value]
    outputs = {value.id for value in values if isinstance(value, ast.Name)}
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"append", "extend"}
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in outputs
        ):
            values.extend(node.args)
    return {
        node.func.id
        for value in values
        for node in _binding_nodes(ast.Module(body=[ast.Expr(value=value)], type_ignores=[]))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def _callback(fn: ast.FunctionDef, supplied: set[str]) -> str:
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    defaults = [
        *zip(reversed(positional), reversed(args.defaults), strict=False),
        *zip(args.kwonlyargs, args.kw_defaults, strict=True),
    ]
    bindings = binding_counts(ast.walk(fn))
    calls = _result_calls(fn)
    targets = [
        value.id
        for param, value in defaults
        if isinstance(value, ast.Name)
        and param.arg not in supplied
        and param.arg in calls
        and bindings[param.arg] == 1
    ]
    return targets[0] if len(targets) == 1 else ""


def _changes_instance(method: ast.FunctionDef) -> bool:
    for node in ast.walk(method):
        match node:
            case ast.Attribute(attr="__class__", ctx=ast.Load(), value=ast.Name(id=other)) if (
                other != "self"
            ):
                continue
        if _changes_receiver(node):
            return True
    return False


def _local_method(unit: CodeUnit, hidden: list[CodeUnit] | None = None) -> ast.FunctionDef | None:
    if not (method := plain_function(unit, hidden or [])):
        return None
    args = method.args.posonlyargs or method.args.args
    if (
        not args
        or args[0].arg != "self"
        or binding_counts(ast.walk(method))["self"] != 1
        or _changes_instance(method)
    ):
        return None
    return method


def _assignments(
    setup: ast.FunctionDef, helper: ast.FunctionDef
) -> list[ast.Assign | ast.AnnAssign]:
    reads = {
        n.attr
        for n in _binding_nodes(ast.Module(body=helper.body, type_ignores=[]))
        if isinstance(n, ast.Attribute)
        and isinstance(n.ctx, ast.Load)
        and isinstance(n.value, ast.Name)
        and n.value.id == "self"
    }
    matches: list[ast.Assign | ast.AnnAssign] = []
    for statement in _binding_nodes(ast.Module(body=setup.body, type_ignores=[])):
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets = [statement.target]
        else:
            continue
        if any(
            isinstance(target, ast.Attribute)
            and target.attr in reads
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            for target in targets
        ):
            matches.append(statement)
    return matches


def _receiver(
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    fn: ast.FunctionDef,
    owner: str,
    call: ast.Call,
) -> tuple[int, ...]:
    root = ranked[0]
    scope = root.symbol.rpartition("::")[0]
    calls = _calls(fn)
    if len(calls) != 1 or fn.name in calls or _changes_instance(fn):
        return ()
    name = calls.pop()
    target = _callee(ranked, root, f"{scope}::{name}")
    outline = _callee(ranked, root, scope)
    if target is None or outline is None:
        return ()
    cls = ranked[outline]
    init = _initializer(ranked, cls)
    if (
        init is None
        or init >= _POOL_KEEP
        or cls.kind != "class_skeleton"
        or cls.elided
        or len(cls.body) > MAX_BODY_CHARS
        or not (setup := _local_method(ranked[init], hidden))
        or not isinstance(call.func, ast.Attribute)
        or not isinstance(call.func.value, ast.Call)
        or _supplied(setup, call.func.value, bound=True) is None
        or not (helper := _local_method(ranked[target]))
        or not all(
            cls.start_line < ranked[i].start_line <= ranked[i].end_line <= cls.end_line
            for i in (0, init, target)
        )
    ):
        return ()
    members = {fn.name, name, "__init__"}
    # The outline retains a stub for each method and full overload signatures.
    source = re.sub(
        r"(?m)^([ \t]+)def (\w+)\(.*(?::|(?=\n[ \t]+#))$",
        r"\1def \2(): pass",
        _outline_source(cls),
    )
    parsed = _module(source, cls.path)
    # Python normalizes identifiers but the index keeps the source spelling.
    if (
        not source.startswith(f"class {owner}:")
        or not parsed
        or owner not in parsed[1].get_identifiers()
    ):
        return ()
    body = _class_body(parsed[0], parsed[1], owner, members)
    if not body or binding_counts(ast.walk(parsed[0])).keys() & _OVERRIDES:
        return ()
    declarations = {owner: {cls.start_line: source.partition("\n")[0]}}
    if any(_replaced(u, declarations, members) for u in (*ranked, *hidden) if u.path == root.path):
        return ()
    methods = _methods(ranked, scope)
    if not methods:
        return ()
    # The constructor may span several chunks. Use its complete parsed body once.
    slots = {name: [i] for name, i in methods.items() if name != "__init__"}
    if not _unchanged(ranked, slots, [setup, fn, helper], hidden, read_method=_local_method):
        return ()

    if not (writes := _assignments(setup, helper)):
        return ()
    # The AST spans all pieces, but the page can show only one of them.
    piece = ranked[init]
    offset = (
        min(
            u.start_line
            for u in (piece, *hidden)
            if u.path == piece.path and u.symbol == piece.symbol
        )
        - 1
    )
    if any(
        piece.start_line <= offset + stmt.lineno
        and stmt.end_lineno is not None
        and offset + stmt.end_lineno <= piece.end_line
        for stmt in writes
    ):
        return (0, target, init)
    return (0, target)


def select_local_helpers(
    ranked: list[CodeUnit],
    query: str,
    hidden: list[CodeUnit],
) -> tuple[str, tuple[int, ...]] | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    root = ranked[0]
    name = bare_name(root.symbol)
    if (
        len(ranked) <= _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or not name.isidentifier()
        or name not in query
        or root.symbol.count("::") not in (1, 2)
        # A deeper cursor retry can give the named constructor priority.
        or named_owner(ranked, query) is not None
        or not (fn := _function(root))
    ):
        return None
    owner = root.symbol.split("::")[1] if fn.col_offset else ""
    prefix = re.escape(owner) + r"\(\)\." if owner else ""
    matches = list(re.finditer(rf"(?<![\w.])((?:(\w+)\.)?{prefix}{re.escape(name)})\s*\(", query))
    if len(matches) != 1 or not (parsed := decorator_call(query, matches[0])):
        return None
    match = matches[0]
    call, end = parsed
    subject = query[: match.end()] + ")" + query[end:]
    # A decorator in the setup can have the same name as a lookup verb.
    subject = re.sub(r"(?<![\w.])@\w+\.\w+\b(?=[^?]*\. )", "@decorator", subject)
    supplied = _supplied(fn, call, bound=bool(owner))
    if supplied is None or not asks_for_behavior_source(subject):
        return None
    rows = [*ranked, *hidden]
    if not match[2] and any(
        u.path != root.path and unnumbered(u.symbol).endswith("::" + root.symbol.partition("::")[2])
        for u in rows
    ):
        return None
    local = [u for u in rows if u.path == root.path]
    if any(_wildcard(u) for u in local if not u.symbol) or any(u.namespace for u in hidden):
        return None
    if owner:
        scope = root.symbol.rpartition("::")[0]
        if any(
            unnumbered(u.symbol) == scope
            or (u.symbol != unnumbered(u.symbol) and unnumbered(u.symbol) == f"{scope}::__init__")
            for u in hidden
            if u.path == root.path
        ):
            return None
        selected = _receiver(ranked, hidden, fn, owner, call)
    else:
        target = _callback(fn, supplied)
        index = _callee(ranked, root, f"{root.symbol.partition('::')[0]}::{target}")
        if (
            not target
            or index is None
            or ranked[index].end_line >= root.start_line
            or not _function(ranked[index])
        ):
            return None
        selected = (0, index)
    if not selected or selected[1] < _FIRST_PAGE:
        return None
    units = [ranked[i] for i in selected]
    # A keyword default can change through an alias to the defaults
    # dictionary, without rebinding the function or its attribute.
    initializer = root.path.rpartition("/")[0] + "/__init__.py"
    if any(u.path in (root.path, initializer) and "__kwdefaults__" in u.body for u in rows):
        return None
    related = {bare_name(u.symbol) for u in units}
    related.update({"__defaults__", "__code__"})
    if owner:
        related |= {"__init__", *_OVERRIDES}
    module = match[2] or root.path.rsplit("/", 1)[-1].removesuffix(".py")
    if not _exported(root, rows, module, owner or name, frozenset(related)):
        return None
    for unit in units[:2]:
        if sum(unnumbered(u.symbol) == unit.symbol for u in local) != 1 or any(
            _replaced(u, {bare_name(unit.symbol): {}}, related) for u in local
        ):
            return None
    if not group_subject(subject, ranked[:_FIRST_PAGE], tuple(u.unit_id for u in units)):
        return None
    return subject, selected
