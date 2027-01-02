"""Find a direct assertion for the input syntax in a Python behavior question."""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import PurePosixPath
from typing import NamedTuple

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.factory_member import _wildcard
from server.code.app.search.failure_source import _aliases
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
# A period before a new sentence can separate two ordinary words.
# Keep spaces within a reference, including a longer qualified target.
_QUALIFIED = re.compile(r"\b\w+(?:\s*(?:\.(?!\s+[A-Z]\w*\s+\w)|::)\s*\w+)+\b")


def _literal(value: ast.expr) -> bool:
    # A computed expectation might just repeat the call.
    pending = [value]
    while pending:
        match pending.pop():
            case ast.Constant():
                continue
            case ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=number)) if type(number) in (
                int,
                float,
                complex,
            ):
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


def _asserting_test(
    unit: CodeUnit, package: str, public: ast.FunctionDef, syntax: tuple[str, str]
) -> ast.FunctionDef | None:
    if (
        not unit.path.endswith(".py")
        or not is_test_unit_path(unit.path)
        or is_vendored(unit.path)
        or not unit.symbol.startswith(module_scope(unit.path) + "::test_")
        or unit.symbol.count("::") != 1
        or not (fn := plain_function(unit, []))
    ):
        return None
    source = "".join(source_lines(unit))
    if unit.body[: -len(source)].strip() not in source:
        return None
    for statement in fn.body:
        match statement:
            case ast.Assert(
                test=ast.Compare(
                    left=ast.Call(
                        func=ast.Attribute(value=ast.Name(id=owner), attr=method),
                        args=[ast.Constant(value=str(text))],
                        keywords=[],
                    ) as call,
                    ops=[ast.Eq()],
                    comparators=[expected],
                )
            ) if (
                (owner, method) == (package, public.name)
                and _supplied(public, call, bound=False) is not None
                and _OPERATOR.findall(text) == [syntax]
                and _literal(expected)
            ):
                return fn
    return None


def _patch_target(call: ast.Call, index: int, key: str) -> str:
    # The replacement can be a string too. Only the target specifies a write.
    if any(isinstance(arg, ast.Starred) for arg in call.args[: index + 1]):
        return ""
    arg = (
        call.args[index]
        if len(call.args) > index
        else next((kw.value for kw in call.keywords if kw.arg == key), None)
    )
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value.rpartition(".")[2]
    return ""


def _patched_keyword(kw: ast.keyword, targets: set[str]) -> bool:
    if kw.arg is not None:
        return kw.arg in targets
    # An unpacked mapping can replace any attribute unless every key is known.
    return not isinstance(kw.value, ast.Dict) or any(
        not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value in targets
        for key in kw.value.keys
    )


class _TestScope(NamedTuple):
    unresolved: set[str]
    nodes: list[ast.AST]
    patches: set[str]

    def changes(self, targets: set[str]) -> bool:
        # Imports, fixtures and setup hooks can be ranked in any order.
        # Check all of them against the same candidate before promoting it.
        if self.unresolved & targets:
            return True
        # Explicit setters name their target. Keep rejecting setters passed
        # around as values.
        setters: set[ast.AST] = set()
        for node in self.nodes:
            match node:
                case ast.Call(func=ast.Attribute(attr=("setattr" | "delattr") as op)):
                    # With an object target, delattr adds a name and setattr adds
                    # a value. Otherwise the dotted path names the attribute.
                    limit, extra = (2, "value") if op == "setattr" else (1, "name")
                    keywords = {kw.arg for kw in node.keywords}
                    if None in keywords or any(isinstance(arg, ast.Starred) for arg in node.args):
                        return True
                    target = (
                        _patch_target(node, 0, "target")
                        if len(node.args) <= limit and extra not in keywords
                        else _patch_target(node, 1, "name")
                    )
                    if not target or target in targets:
                        return True
                    setters.update((node, node.func))
                case ast.Call(
                    func=ast.Name(id="setattr" | "delattr"),
                    args=[_, ast.Constant(value=str()), *_],
                ):
                    setters.add(node.func)
                case ast.Global(names=names) if targets.intersection(names):
                    return True
                case ast.Call(func=ast.Name(id=fn) | ast.Attribute(attr=fn)) if fn in self.patches:
                    if not (target := _patch_target(node, 0, "target")) or target in targets:
                        return True
                case ast.Call(
                    func=ast.Attribute(value=ast.Name(id=fn) | ast.Attribute(attr=fn), attr=method)
                ) if fn in self.patches:
                    if method == "multiple" and any(
                        _patched_keyword(kw, targets) for kw in node.keywords
                    ):
                        return True
                    if method == "object" and (
                        not (target := _patch_target(node, 1, "attribute")) or target in targets
                    ):
                        return True
                # Other patch helpers can replace a whole namespace. Reading
                # the helper into an alias can hide the eventual call site.
                case ast.Attribute(value=ast.Name(id=fn) | ast.Attribute(attr=fn), attr=method) if (
                    fn in self.patches and method not in {"object", "multiple"}
                ):
                    return True
        remaining = [node for node in self.nodes if node not in setters]
        return writes_attribute(remaining, targets) or any(map(namespace_access, remaining))


def _sibling_metadata(
    nodes: list[ast.AST],
    siblings: dict[int, ast.FunctionDef | ast.AsyncFunctionDef],
    detached: dict[int, ast.expr],
) -> set[ast.AST]:
    """Recognize marks and scoped patches belonging to a distinct, uncalled test."""
    if not siblings:
        return set()
    bound = binding_counts(nodes)
    uses = Counter(n.id for n in nodes if isinstance(n, ast.Name))
    uses.update(n.attr for n in nodes if isinstance(n, ast.Attribute))
    uses.update(n.name.rpartition(".")[2] for n in nodes if isinstance(n, ast.alias))
    plain: set[str] = set()
    ignored: set[ast.AST] = set()
    for line, fn in siblings.items():
        if bound[fn.name] != 1:
            continue
        decorators = fn.decorator_list
        if line in detached:
            decorators = [detached[line], *decorators]
        if not decorators:
            plain.add(fn.name)
        if uses[fn.name]:
            continue
        match decorators:
            case [ast.Call(func=ast.Attribute(attr="dict") as helper)]:
                ignored.add(helper)
            case []:
                for stmt in fn.body:
                    for node in ast.walk(stmt):
                        match node:
                            case ast.Call(func=ast.Attribute(attr="stopall"), args=[], keywords=[]):
                                ignored.add(node.func)
                            case ast.Attribute(attr="sentinel", ctx=ast.Load()):
                                ignored.add(node)
    for node in nodes:
        match node:
            case ast.Attribute(value=ast.Name(id=receiver), attr="pytestmark", ctx=ast.Store()) if (
                receiver in plain and uses[receiver] == 1
            ):
                ignored.add(node)
    return ignored


def _test_scope(parts: list[CodeUnit], package: str, test: CodeUnit) -> _TestScope | None:
    """Parse each visible test chunk once for both the call and its supporting method."""
    previous = max(
        (
            u.end_line
            for u in parts
            if u.path == test.path and u.symbol and u.end_line < test.start_line
        ),
        default=0,
    )
    bindings: set[str] = set()
    unresolved: set[str] = set()
    siblings: dict[int, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    detached: dict[int, ast.expr] = {}
    nodes: list[ast.AST] = []
    for unit in parts:
        local = unit.path == test.path
        if unit.kind == "function":
            if not (fn := python_function("".join(source_lines(unit)))):
                return None
            if local:
                bindings.add(unnumbered(unit.symbol).partition("::")[2])
                if (
                    unit is not test
                    and fn.name.startswith("test_")
                    and unit.symbol.count("::") == 1
                ):
                    siblings[unit.start_line] = fn
            nodes.extend(ast.walk(fn))
            continue
        if unit.kind == "class_skeleton":
            source = _outline_source(unit)
        elif unit.kind in {"other", "file_header"}:
            source = "".join(source_lines(unit))
        else:
            continue
        module = _module(source, unit.path) if source else None
        if not module and unit.kind == "class_skeleton":
            # Elided method bodies can leave an incomplete class declaration.
            # A name in that outline cannot be ruled out as a replacement.
            unresolved.update(re.findall(r"\w+", unit.body))
            continue
        if not module and source.startswith("@"):
            # Apply the same undecorated-test requirement as plain_function
            # when the decorator is indexed separately from its declaration.
            if local and previous < unit.end_line < test.start_line:
                return None
            module = _module(source[1:], unit.path)
            if (
                local
                and module
                and len(module[0].body) == 1
                and isinstance(expr := module[0].body[0], ast.Expr)
            ):
                detached[unit.end_line + 1] = expr.value
        if not module:
            return None
        tree, _, scope = module
        nodes.extend(ast.walk(tree))
        if not local:
            continue
        direct = {
            alias
            for stmt in tree.body
            if isinstance(stmt, ast.Import)
            for alias in stmt.names
            if alias.name == package and not alias.asname
        }
        bindings.update(binding_counts(n for n in scope if n not in direct))
    # A local name does not shadow an attribute of the imported package.
    if bindings & {package, "dict", "pytestmark"}:
        return None
    patches = {"patch"}
    while aliases := _aliases(nodes, patches):
        patches.update(aliases)
        if len(patches) > _MAX_NAMES:
            return None
    # A module mark or a wrapper applied to the test can change whether its
    # assertion is expected to pass.
    marked = {"pytestmark", bare_name(test.symbol)}
    if any(isinstance(node, ast.Name) and node.id in marked for node in nodes):
        return None
    ignored = _sibling_metadata(nodes, siblings, detached)
    return _TestScope(unresolved, [n for n in nodes if n not in ignored], patches)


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


def _forwarded_call(public: ast.FunctionDef, rows: list[CodeUnit]) -> tuple[str, str] | None:
    """Require the wrapper to pass its input and one component to the same call."""
    args = public.args
    params = [*args.posonlyargs, *args.args]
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
        return None
    match [*call.args, *(k.value for k in call.keywords)]:
        case [ast.Name(id=source), ast.Name(id=component)] if source == params[0].arg:
            bound = binding_counts(ast.walk(public))
            # The assertion supplies only the first positional argument.
            # Resolve an omitted parameter only when the wrapper forwards it.
            if bound[component] == 1 and component != source:
                defaults = [
                    *zip(reversed(params), reversed(args.defaults), strict=False),
                    *zip(args.kwonlyargs, args.kw_defaults, strict=True),
                ]
                for param, value in defaults:
                    if param.arg == component and isinstance(value, ast.Name):
                        if any(
                            "__defaults__" in u.body or "__kwdefaults__" in u.body for u in rows
                        ):
                            return None
                        component = value.id
                        break
            if not bound[component] and not bound[call.func.id]:
                return call.func.id, component
    return None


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


def _owner_available(rows: list[CodeUnit], outline: CodeUnit, name: str, component: str) -> bool:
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
    scope: _TestScope,
) -> tuple[int, ...]:
    """An example illustrates one outcome. Look for a branch on the same topic."""
    stem = test.path.rpartition("/")[2].removesuffix(".py")
    topic = stem.removeprefix("test_")
    if topic == stem or not topic or not bare_name(test.symbol).startswith(stem + "_"):
        return ()
    if not (forwarded := _forwarded_call(public, rows)):
        return ()
    delegate, component = forwarded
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
        if scope.changes({cls, name, component, delegate}) or not _owner_available(
            rows, outline, name, component
        ):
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
) -> tuple[str, tuple[int, ...]] | None:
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
        return None
    # Memo and cursor keys collapse whitespace. Restore only the fence
    # boundaries for the line-based parser so a retry keeps the same order.
    query = re.sub(r" ((?:```|~~~)\S*) ", r"\n\1\n", query)
    if (
        not (block := _BLOCK_INPUT.search(query))
        or not asks_for_coding_source(query)
        or len(operators := _OPERATOR.findall(block["code"])) != 1
        or not (public := _function(root))
    ):
        return None
    setup, request = query[: block.start()], query[block.end() :]
    # Match the whole reference first. Otherwise an extra qualifier can
    # hide a second target or leave a two-part suffix looking like the call.
    subject = " ".join((setup + " " + request).split())
    names = list(_QUALIFIED.finditer(setup))
    if (
        len(names) != 1
        or setup[: names[0].start()].rstrip().endswith(".")
        or not (target := re.fullmatch(r"(\w+)\s*\.\s*(\w+)", names[0][0]))
        or _QUALIFIED.search(request)
        or called_names(subject)
        or "=" in setup
    ):
        return None
    package, name = target.groups()
    rows = [*ranked, *hidden]
    if public.name != name or not _available(rows, package, name):
        return None
    syntax = operators[0]
    # Escapes and adjacent literals can hide the operator in source. Only
    # the parsed string can distinguish competing examples.
    candidates = [
        i
        for i, u in enumerate(rows)
        if u.kind == "function"
        and len(u.body) <= MAX_BODY_CHARS
        and (assertion := u.body.partition("assert")[2])
        and package in assertion
        and name in assertion
        and "==" in assertion
    ]
    # Keep the same source budget when many short tests call this function.
    if sum(len(rows[i].body) for i in candidates) > _FIRST_PAGE * MAX_BODY_CHARS:
        return None
    # A longer test can contradict an example even though it cannot be
    # promoted as a standalone assertion.
    matches = [
        (i, fn) for i in candidates if (fn := _asserting_test(rows[i], package, public, syntax))
    ]
    if len(matches) != 1:
        return None
    index, fn = matches[0]
    if (
        not _FIRST_PAGE <= index < len(ranked)
        or any(isinstance(node, ast.arg) for node in ast.walk(fn.args))
        or len(fn.body) != (2 if ast.get_docstring(fn) is not None else 1)
    ):
        return None
    test = ranked[index]
    local = module_files(test.path.rpartition("/")[0] + "/" + package)
    if any(
        u.path in local or (u is not test and unnumbered(u.symbol) == test.symbol) for u in rows
    ):
        return None
    parts = [u for u in rows if u.path == test.path]
    fixtures = {str(parent / "conftest.py") for parent in PurePosixPath(test.path).parents}
    context = parts + [u for u in rows if u.path in fixtures]
    if (
        sum(len(u.body) for u in context) > _FIRST_PAGE * MAX_BODY_CHARS
        or not (scope := _test_scope(context, package, test))
        or scope.changes({package, name, "dict", "pytestmark", "__code__"})
    ):
        return None
    selected = (0, index, *_companion(ranked, rows, test, package, public, parts, scope))
    ids = tuple(ranked[i].unit_id for i in selected)
    return (subject, selected) if group_subject(subject, ranked[:_FIRST_PAGE], ids) else None
