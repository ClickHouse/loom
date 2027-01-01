"""Find a direct assertion for the input syntax in a Python behavior question."""

from __future__ import annotations

import ast
import re

from server.code.app.search.factory_member import _wildcard
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _source_mention
from server.code.app.search.public_import import _module, imported_function
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.python_branches import _function
from server.code.app.search.python_local_helpers import _local_method, _supplied
from server.code.app.search.ranked_python import plain_function, production_source, source_lines
from server.code.app.search.receiver_methods import (
    _calls,
    _conflicting_outline,
    _outline_source,
    _replaced,
)
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.lang_python import module_files, module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.extract.py_member_reads import _binding_nodes
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit

# A separator on its own is common to unrelated inputs. Keep the opening
# delimiter too, since accepting a sequence can differ from accepting a scalar.
_SIGNS = r"[!$%&*+/:<=>?@^|~-]"
_OPERATOR = re.compile(rf"(?<!{_SIGNS})({_SIGNS}{{2,}})\s*([\[({{])")
_QUALIFIED = re.compile(r"\b\w+(?:\s*(?:\.|::)\s*\w+)+\b")


def _literal(value: ast.expr) -> bool:
    # A computed expectation might just repeat the call.
    pending = [value]
    while pending:
        match pending.pop():
            case ast.Constant():
                continue
            case ast.List(elts=items) | ast.Tuple(elts=items):
                pending.extend(items)
            case ast.Dict(keys=keys, values=values) if None not in keys:
                pending.extend(k for k in keys if k is not None)
                pending.extend(values)
            case ast.Call(func=ast.Name(id="dict"), args=[], keywords=fields) if all(
                k.arg for k in fields
            ):
                pending.extend(k.value for k in fields)
            case _:
                return False
    return True


def _asserts(
    unit: CodeUnit, package: str, public: ast.FunctionDef, syntax: tuple[str, str]
) -> bool:
    if (
        not unit.path.endswith(".py")
        or not is_test_unit_path(unit.path)
        or is_vendored(unit.path)
        or not unit.symbol.startswith(module_scope(unit.path) + "::test_")
        or unit.symbol.count("::") != 1
        or not (fn := plain_function(unit, []))
        or any(isinstance(node, ast.arg) for node in ast.walk(fn.args))
    ):
        return False
    source = "".join(source_lines(unit))
    if unit.body[: -len(source)].strip() not in source:
        return False
    statements = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match statements:
        case [
            ast.Assert(
                test=ast.Compare(
                    left=ast.Call(
                        func=ast.Attribute(value=ast.Name(id=owner), attr=method),
                        args=[ast.Constant(value=str(text))],
                        keywords=[],
                    ) as call,
                    ops=[ast.Eq()],
                    comparators=[expected],
                )
            )
        ]:
            return (
                (owner, method) == (package, public.name)
                and _supplied(public, call, bound=False) is not None
                and _OPERATOR.findall(text) == [syntax]
                and _literal(expected)
            )
    return False


def _changes_test_call(tree: ast.AST, targets: set[str]) -> bool:
    # Setup hooks and fixtures can run before the assertion. A local name in
    # a sibling function cannot change it, but a write through an alias can.
    nodes = list(ast.walk(tree))
    if writes_attribute(nodes, targets):
        return True
    # writes_attribute already checked the target of each explicit setter.
    # Keep rejecting setters passed around as values.
    setters: set[ast.AST] = set()
    for node in nodes:
        match node:
            case ast.Call(
                func=ast.Name(id="setattr" | "delattr") | ast.Attribute(attr="setattr" | "delattr"),
                args=[_, ast.Constant(value=str()), *_],
            ):
                setters.add(node.func)
            case ast.Global(names=names) if targets.intersection(names):
                return True
            case ast.Call(func=ast.Attribute(attr="multiple")) if any(
                k.arg in targets for k in node.keywords
            ):
                return True
            case ast.Call(func=ast.Name(id="patch") | ast.Attribute(attr="patch" | "object")):
                if any(
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value.rpartition(".")[2] in targets
                    for arg in [*node.args, *(k.value for k in node.keywords)]
                ):
                    return True
    return any(node not in setters and namespace_access(node) for node in nodes)


def _named_test_change(unit: CodeUnit, targets: set[str]) -> bool:
    if unit.kind == "function":
        fn = python_function("".join(source_lines(unit)))
        return fn is None or _changes_test_call(fn, targets)
    # Methods have separate chunks. An outline can still show a class-level
    # assignment, even when the corresponding file-level chunk is absent.
    if unit.kind == "class_skeleton" and not targets.isdisjoint(re.findall(r"\w+", unit.body)):
        source = _outline_source(unit)
        module = _module(source, unit.path) if source else None
        return module is None or _changes_test_call(module[0], targets)
    return False


def _test_scope(parts: list[CodeUnit], package: str, name: str) -> bool:
    """Accept a direct import. Reject a visible alias or a replacement."""
    targets = {package, name, "dict"}
    for unit in parts:
        if unit.symbol:
            defined = unnumbered(unit.symbol).partition("::")[2]
            if defined in {package, "dict"} or _named_test_change(unit, targets):
                return False
            continue
        if unit.kind not in {"other", "file_header"}:
            continue
        source = "".join(source_lines(unit))
        if not source or not (module := _module(source, unit.path)):
            return False
        tree, _, nodes = module
        direct = {
            alias
            for stmt in tree.body
            if isinstance(stmt, ast.Import)
            for alias in stmt.names
            if alias.name == package and not alias.asname
        }
        counts = binding_counts(n for n in nodes if n not in direct)
        if counts[package] or counts["dict"] or _changes_test_call(tree, targets):
            return False
    return True


def _inherited(cls: ast.ClassDef, package: str) -> set[tuple[str, str]]:
    # Without a receiver outline, a test subclass can suggest a defining
    # module. Its method can only support the direct assertion.
    match cls.bases:
        case [
            ast.Attribute(value=ast.Attribute(value=ast.Name(id=root), attr=module), attr=base)
        ] if root == package:
            declared = binding_counts(_binding_nodes(ast.Module(body=cls.body, type_ignores=[])))
            return {
                (f"{module}.{base}", name)
                for fn in cls.body
                if isinstance(fn, ast.FunctionDef)
                and not fn.decorator_list
                and fn.args.args
                and fn.args.args[0].arg == "self"
                and binding_counts(ast.walk(fn))["self"] == 1
                for name in _calls(fn, include_discarded=True)
                if not declared[name]
            }
    return set()


def _forwarded_component(public: ast.FunctionDef) -> str:
    """Require the wrapper to pass its input and one component to the same call."""
    params = public.args.posonlyargs or public.args.args
    body = public.body[1:] if ast.get_docstring(public) is not None else public.body
    if (
        not params
        or len(body) != 1
        or not isinstance(body[0], ast.Return)
        or not isinstance(call := body[0].value, ast.Call)
        or not isinstance(call.func, ast.Name)
        or not call.args
        or any(k.arg is None for k in call.keywords)
    ):
        return ""
    match [*call.args, *(k.value for k in call.keywords)]:
        case [ast.Name(id=source), ast.Name(id=component)] if source == params[0].arg:
            bound = binding_counts(ast.walk(public))
            if not bound[component] and not bound[call.func.id]:
                return component
    return ""


def _tested_methods(parts: list[CodeUnit], package: str, component: str) -> set[tuple[str, str]]:
    """A sibling test can exercise a component the public function uses directly."""
    direct: set[str] = set()
    inherited: set[tuple[str, str]] = set()
    for unit in parts:
        if package not in unit.body or not (fn := plain_function(unit, [])):
            continue
        counts = binding_counts(ast.walk(fn))
        if counts[package]:
            continue
        receivers: set[str] = set()
        calls: set[str] = set()
        for stmt in fn.body:
            match stmt:
                case ast.ClassDef():
                    inherited.update(_inherited(stmt, package))
                case ast.Assign(
                    targets=[ast.Name(id=receiver)],
                    value=ast.Call(func=ast.Attribute(value=ast.Name(id=owner), attr=cls)),
                ) if owner == package and cls == component and counts[receiver] == 1:
                    receivers.add(receiver)
                case _ if receivers:
                    for node in _binding_nodes(ast.Module(body=[stmt], type_ignores=[])):
                        match node:
                            case ast.Call(
                                func=ast.Attribute(value=ast.Name(id=target), attr=name)
                            ) if target in receivers:
                                calls.add(name)
        if calls and not writes_attribute(ast.walk(fn), {component, *calls}):
            direct.update(calls)
    return {(component, name) for name in direct} | {
        (owner, name) for owner, name in inherited if name in direct
    }


def _checks_topic(fn: ast.FunctionDef, topic: str) -> bool:
    for node in _binding_nodes(ast.Module(body=fn.body, type_ignores=[])):
        match node:
            case ast.Compare(
                left=ast.Name() | ast.Attribute(),
                ops=[ast.Eq()],
                comparators=[ast.Constant(value=str(tag))],
            ) if tag.rpartition(":")[2] == topic:
                return True
    return False


def _owner_available(
    rows: list[CodeUnit], test: CodeUnit, outline: CodeUnit, name: str, component: str
) -> bool:
    """A short component name can refer to a different class in the same package."""
    root = rows[0]
    cls = bare_name(outline.symbol)
    targets = {cls, name, component}
    declarations: dict[str, dict[int, str]] = {key: {} for key in targets}
    header = _outline_source(outline).partition("\n")[0]
    owner = {**declarations, cls: {outline.start_line: header}}
    if component != cls:
        base = rf"class\s+{re.escape(component)}\s*\(\s*{re.escape(cls)}\s*\)\s*:"
        for u in rows:
            if (
                unnumbered(u.symbol).partition("::")[2] != component
                or u.path.rpartition("/")[0] != outline.path.rpartition("/")[0]
            ):
                continue
            if (
                owner[component]
                or u.path != outline.path
                or u.kind != "class_skeleton"
                or not re.match(base, _outline_source(u))
                or _conflicting_outline(u, [], {name})
            ):
                return False
            owner[component] = {u.start_line: _outline_source(u).partition("\n")[0]}
    competing = imported = False
    for u in rows:
        if u.path == outline.path:
            if _replaced(u, owner, targets):
                return False
        elif u.path == test.path:
            if _replaced(u, declarations, targets) or _named_test_change(u, targets):
                return False
        elif u.path == root.path:
            if unnumbered(u.symbol).partition("::")[2] in {cls, component}:
                return False
            if not _replaced(u, declarations, targets):
                continue
            source = "".join(source_lines(u))
            if not source or not (module := _module(source, root.path)):
                return False
            # An import of the base class cannot vouch for a receiver alias
            # or assignment in the same initializer.
            visible = {cls, component} & binding_counts(module[2]).keys()
            if not visible or any(
                imported_function(
                    root.path,
                    binding,
                    {root.path: source},
                    {outline.path},
                    name,
                    related=frozenset(targets),
                )
                != outline.path
                for binding in visible
            ):
                return False
            imported |= cls in visible
        elif (
            u.kind == "class_skeleton"
            and bare_name(unnumbered(u.symbol)) == cls
            and u.path.rpartition("/")[0] == outline.path.rpartition("/")[0]
        ):
            competing = True
    return imported or not competing


def _companion(
    ranked: list[CodeUnit],
    rows: list[CodeUnit],
    test: CodeUnit,
    package: str,
    public: ast.FunctionDef,
    parts: list[CodeUnit],
) -> tuple[int, ...]:
    """An example illustrates one outcome. Look for a branch on the same topic."""
    stem = test.path.rpartition("/")[2].removesuffix(".py")
    topic = stem.removeprefix("test_")
    if topic == stem or not topic or not bare_name(test.symbol).startswith(stem + "_"):
        return ()
    if not (component := _forwarded_component(public)):
        return ()
    methods = _tested_methods(parts, package, component)
    outlines = {u.symbol: u for u in ranked[:_FIRST_PAGE] if u.kind == "class_skeleton"}
    matches: list[int] = []
    for i, unit in enumerate(ranked[:_POOL_KEEP]):
        owner, _, name = unit.symbol.rpartition("::")
        module, _, cls = owner.partition("::")
        if (
            topic not in unit.body
            or not {(cls, name), (f"{module.rpartition('.')[2]}.{cls}", name)} & methods
            or not (outline := outlines.get(owner))
            or unit.path != outline.path
            or unit.path.rpartition("/")[0] != ranked[0].path.rpartition("/")[0]
            or not production_source(unit, methods=True)
            or not (fn := _local_method(unit))
            or not _checks_topic(fn, topic)
        ):
            continue
        if not _owner_available(rows, test, outline, name, component):
            return ()
        if _conflicting_outline(outline, [unit], set()) or any(
            (u is not unit and unnumbered(u.symbol).endswith("::" + name))
            or (u is not outline and unnumbered(u.symbol) == owner)
            for u in rows
        ):
            return ()
        matches.append(i)
    return tuple(matches) if len(matches) == 1 else ()


def _available(rows: list[CodeUnit], package: str, name: str) -> bool:
    root = rows[0]
    paths = tuple("/" + p for p in module_files(package))
    if not ("/" + root.path).endswith(paths):
        return False
    modules = (
        module_files(root.path.rpartition("/")[0] + "/" + name)
        if root.path.endswith("/__init__.py")
        else ()
    )
    for u in rows:
        if u is not root and unnumbered(u.symbol) == root.symbol:
            return False
        if u.path == root.path:
            if _wildcard(u) or _replaced(u, {name: {}}, {name}):
                return False
        elif u.path in modules or (("/" + u.path).endswith(paths) and _source_mention(u.path)):
            return False
    return True


def select_input_example(
    ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> tuple[int, ...]:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import (
        _BLOCK_INPUT,
        asks_for_coding_source,
        group_subject,
    )

    root = ranked[0]
    if (
        len(query) > MAX_BODY_CHARS
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or not production_source(root)
    ):
        return ()
    # Memo and cursor keys collapse whitespace. Restore only the fence
    # boundaries for the line-based parser so a retry keeps the same order.
    query = re.sub(r" ((?:```|~~~)\S*) ", r"\n\1\n", query)
    if (
        not (block := _BLOCK_INPUT.search(query))
        or not asks_for_coding_source(query)
        or len(operators := _OPERATOR.findall(block["code"])) != 1
        or not (public := _function(root))
    ):
        return ()
    setup, request = query[: block.start()], query[block.end() :]
    # Match the whole reference first. Otherwise an extra qualifier can
    # hide a second target or leave a two-part suffix looking like the call.
    names = list(_QUALIFIED.finditer(setup))
    if (
        len(names) != 1
        or setup[: names[0].start()].rstrip().endswith(".")
        or not (target := re.fullmatch(r"(\w+)\s*\.\s*(\w+)", names[0][0]))
        or _QUALIFIED.search(request)
        or called_names(setup + request)
        or "=" in setup
    ):
        return ()
    package, name = target.groups()
    rows = [*ranked, *hidden]
    if public.name != name or not _available(rows, package, name):
        return ()
    syntax = operators[0]
    candidates = [
        i
        for i, u in enumerate(rows)
        if len(u.body) <= MAX_BODY_CHARS
        and name in u.body
        and syntax[0] in u.body
        and syntax in _OPERATOR.findall(u.body)
    ]
    if len(candidates) > _FIRST_PAGE:
        return ()
    matches = [i for i in candidates if _asserts(rows[i], package, public, syntax)]
    if len(matches) != 1 or not _FIRST_PAGE <= matches[0] < len(ranked):
        return ()
    test = ranked[matches[0]]
    local = module_files(test.path.rpartition("/")[0] + "/" + package)
    if any(
        u.path in local or (u is not test and unnumbered(u.symbol) == test.symbol) for u in rows
    ):
        return ()
    parts = [u for u in rows if u.path == test.path]
    if sum(len(u.body) for u in parts) > _FIRST_PAGE * MAX_BODY_CHARS or not _test_scope(
        parts, package, name
    ):
        return ()
    selected = (0, matches[0], *_companion(ranked, rows, test, package, public, parts))
    ids = tuple(ranked[i].unit_id for i in selected)
    return selected if group_subject(query, ranked[:_FIRST_PAGE], ids) else ()
