"""Resolve literal Python handler registrations and check their imports."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

from server.code.app.search import public_import
from server.code.app.search.factory_export import _returns_class
from server.code.app.search.factory_member import _wildcard
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import (
    _source_mention,
    is_generated_file,
)
from server.code.app.search.python_bindings import (
    binding_counts,
    writes_attribute,
)
from server.code.app.search.python_context_manager import _arguments
from server.code.app.search.python_handler_tables import (
    _TABLE_ROLES,
    _Factory,
    _factory_nodes,
    _module_alias,
    _mutated,
    _table_aliases,
)
from server.code.app.search.ranked_python import (
    plain_function,
    production_source,
    source_lines,
)
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_python import first_present_candidate, module_scope
from server.code.domain.extract.py_member_reads import (
    _binding_nodes,
    _child_scopes,
    _definitions,
    _global_rebindings,
)
from server.code.domain.units import CodeUnit


def _items(mapping: ast.Dict) -> dict[str, ast.expr]:
    # Memo keys and cursors fold whitespace even inside the caller's literal.
    items = {
        k.value: v
        for k, v in zip(mapping.keys, mapping.values, strict=True)
        if isinstance(k, ast.Constant)
        and isinstance(k.value, str)
        and not any(c.isspace() for c in k.value)
    }
    return items if len(items) == len(mapping.keys) else {}


@dataclass(frozen=True, slots=True)
class _InputKeys:
    outer: set[str]
    nested: set[str]


def _targets(data: ast.expr, table: ast.Dict) -> tuple[dict[str, tuple[str, str]], _InputKeys]:
    # A dictionary under an unrelated option can contain keys that look like operations.
    handlers = _items(table)
    found: dict[str, tuple[str, str]] = {}
    keys = _InputKeys(set(), set())
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, (ast.List, ast.Tuple)):
            pending.extend(reversed(value.elts))
        elif isinstance(value, ast.Dict):
            items = _items(value)
            if not items and value.keys:
                return {}, keys
            (keys.outer if value is data else keys.nested).update(items)
            for key, child in items.items():
                if key not in handlers:
                    continue
                match handlers[key]:
                    case ast.Attribute(value=ast.Name(id=module), attr=fn):
                        found[key] = module, fn
                        pending.append(child)
                    case _:
                        return {}, keys
    return found, keys


def _handler_table(options: list[ast.keyword]) -> tuple[str, ast.Dict] | None:
    if any(not k.arg for k in options) or len({k.arg for k in options}) != len(options):
        return None
    dynamic = [k for k in options if not isinstance(k.value, ast.Constant)]
    # Even a lone dictionary can be metadata or defaults for a computed map.
    tables = [k for k in dynamic if k.arg and k.arg.rsplit("_", 1)[-1] in _TABLE_ROLES]
    if len(tables) != 1 or not tables[0].arg or not isinstance(tables[0].value, ast.Dict):
        return None
    for option in dynamic:
        if option is tables[0] or isinstance(option.value, ast.Attribute):
            continue
        value = option.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and not value.keywords
            and all(isinstance(arg, ast.Constant) for arg in value.args)
        ):
            return None
    return tables[0].arg, tables[0].value


def _factory_source(
    units: list[CodeUnit], registration: CodeUnit, name: str
) -> ast.FunctionDef | None:
    """A factory defining a class can span several adjacent ranked pieces."""
    symbol = f"{module_scope(registration.path)}::{name}"
    parts = sorted(
        (u for u in units if u.path == registration.path and unnumbered(u.symbol) == symbol),
        key=lambda u: u.start_line,
    )
    if not parts or sum(len(u.body) for u in parts) > 4 * MAX_BODY_CHARS:
        return None
    statements = _statements(units, registration.path, {name}, registration)
    if statements is None or any(binding_counts(_binding_nodes(t))[name] for _, t in statements):
        return None
    source: list[str] = []
    end = 0
    for u in parts:
        if (
            u.symbol != symbol
            or u.kind != "function"
            or (end and u.start_line != end + 1)
            or u.body.startswith(continuation_prefixes()) != bool(end)
            or not (lines := source_lines(u))
        ):
            return None
        if source:
            marker, _, content = u.body.partition("\n")
            headers = {prefix + source[0].strip()[:160] for prefix in continuation_prefixes()}
            if marker not in headers or not source[-1].endswith("\n") or content != "".join(lines):
                return None
        end = u.end_line
        source.extend(lines)
    if end >= registration.start_line:
        return None
    try:
        body = ast.parse("".join(source)).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    match body:
        case [ast.FunctionDef(name=fn, decorator_list=[]) as factory] if fn == name:
            return factory
    return None


def _publishes_class(fn: ast.FunctionDef, nodes: list[ast.AST], owner: ast.ClassDef) -> bool:
    """Registry keys may use stored data and static functions, never a bound helper."""
    receiver = (fn.args.posonlyargs + fn.args.args)[0].arg
    counts = binding_counts(_binding_nodes(ast.Module(body=owner.body, type_ignores=[])))
    fields: set[str] = set()
    for assignment in owner.body:
        match assignment:
            case ast.Assign(
                targets=[ast.Name(id=field)],
                value=ast.Call(func=ast.Name(id="dict" | "staticmethod")),
            ) if counts[field] == 1:
                fields.add(field)
    allowed = {
        n.value
        for n in nodes
        if isinstance(n, ast.Attribute) and (isinstance(n.ctx, ast.Store) or n.attr in fields)
    }
    for stmt in fn.body:
        match stmt:
            case (
                ast.Return(value=ast.Name() as name)
                | ast.Assign(targets=[ast.Subscript()], value=ast.Name() as name)
            ):
                allowed.add(name)
    return all(n in allowed for n in nodes if isinstance(n, ast.Name) and n.id == receiver)


def _identity_decorator(
    fn: ast.FunctionDef, call: ast.Call, field: str, methods: set[str], owner: ast.ClassDef
) -> bool:
    """A decorator can return the same class after replacing a method on the dispatch path."""
    if fn.decorator_list or _arguments(fn, call, bound=False) is None:
        return False
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match body:
        case [ast.FunctionDef() as inner, ast.Return(value=ast.Name(id=name))] if (
            inner.name == name
        ):
            nodes = list(ast.walk(inner))
            return (
                _returns_class(inner, field)
                and _publishes_class(inner, nodes, owner)
                and not writes_attribute(nodes, methods)
                and not _mutated(nodes, field)
            )
    return False


@dataclass(frozen=True, slots=True)
class _HandlerImport:
    alias: str
    module: str
    names: set[str]

    def matches(self, tree: ast.Module, bindings: list[ast.AST], before: int) -> bool:
        package, _, member = self.module.rpartition(".")
        return (
            binding_counts(n for n in bindings if not isinstance(n, ast.arg))[self.alias] == 1
            and not writes_attribute(bindings, self.names)
            and any(
                item.name == member
                and (item.asname or item.name) == self.alias
                and item.lineno < before
                for item in _package_imports(tree, package)
            )
        )


def _decorator_proof(
    units: list[CodeUnit],
    registration: CodeUnit,
    factory: ast.FunctionDef,
    field: str,
    name: str,
    call: ast.Call,
    handlers: _HandlerImport,
    methods: set[str],
    owner: ast.ClassDef,
    generator: str = "",
) -> bool | public_import.RankedSources:
    path = registration.path
    module = module_scope(path)
    symbol = f"{module}::{name}"
    hits = [u for u in units if u.path == path and unnumbered(u.symbol) == symbol]
    statements = _statements(units, path, {name}, registration)
    if statements is None or any(binding_counts(_binding_nodes(t))[name] for _, t in statements):
        return False
    if hits:
        return (
            len(hits) == 1
            and hits[0].symbol == symbol
            and hits[0].end_line < registration.start_line
            and (fn := plain_function(hits[0], [])) is not None
            and _identity_decorator(fn, call, field, methods, owner)
        )

    # The head can change after retrieval. Match both the assignment and every factory piece.
    pieces = [
        u.model_copy(update={"body": "".join(source_lines(u))})
        for u in units
        if u.path == path and (u is registration or u.symbol == f"{module}::{factory.name}")
    ]

    def match(texts: dict[str, str]) -> str | None:
        text = texts[path]
        if not public_import._matches_lines(pieces, text, text.count("\n") + 1):
            return None
        if not (parsed := public_import._module(text, path)):
            return None
        tree, scope, bindings = parsed
        children = _child_scopes(scope)
        if (
            not {factory.name, name} <= _definitions(bindings, scope, children)
            or {handlers.alias, generator} & _global_rebindings(children)
            or (generator and not _generator_import([tree], generator))
            or not handlers.matches(tree, bindings, registration.start_line)
        ):
            return None
        # Exact lines can survive inside another scope or alongside a later replacement.
        declaration = next((n for n in tree.body if n.lineno == registration.start_line), None)
        if not isinstance(declaration, ast.Assign) or not isinstance(
            declaration.targets[0], ast.Name
        ):
            return None
        if (
            binding_counts(bindings)[declaration.targets[0].id] != 1
            or writes_attribute(bindings, methods)
            or _mutated(bindings, field)
        ):
            return None
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.FunctionDef)
                and stmt.name == name
                and stmt.lineno < registration.start_line
            ):
                return path if _identity_decorator(stmt, call, field, methods, owner) else None
        return None

    return public_import.RankedSources(set(), {path}, set(), match)


def _generator_intact(units: list[CodeUnit], registration: CodeUnit, name: str) -> bool:
    """A local decorator can replace a class even if it shares a generated initializer's name."""
    path = registration.path
    symbol = f"{module_scope(path)}::{name}"
    if any(u.path == path and unnumbered(u.symbol) == symbol for u in units):
        return False
    pieces = _statements(units, path, {name}, registration)
    if pieces is None:
        return False
    return _generator_import([tree for _, tree in pieces], name)


def _generator_import(trees: list[ast.Module], name: str) -> bool:
    bindings = [n for tree in trees for n in _binding_nodes(tree) if not isinstance(n, ast.arg)]
    expected = 0
    for tree in trees:
        for stmt in tree.body:
            match stmt:
                case ast.ImportFrom(level=0, module=module, names=names) if (
                    name == "define" and module in {"attrs", "attr"}
                ) or (name == "dataclass" and module == "dataclasses"):
                    pass
                case ast.Import(names=names) if name in {"attrs", "dataclasses"}:
                    pass
                case _:
                    continue
            expected += sum(a.name == name and a.asname in (None, name) for a in names)
    return binding_counts(bindings)[name] == expected <= 1


def _method_aliases(owner: ast.ClassDef, methods: set[str]) -> bool:
    """Class assignments shadow inherited methods without an attribute write."""
    definitions = {n for n in owner.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    scope = _binding_nodes(ast.Module(body=owner.body, type_ignores=[]))
    bindings = binding_counts(
        n for n in scope if n not in definitions and not isinstance(n, ast.arg)
    )
    return not methods.isdisjoint(bindings)


def _result_proof(
    units: list[CodeUnit],
    registration: CodeUnit,
    factory: ast.FunctionDef,
    field: str,
    handlers: _HandlerImport,
    methods: set[str],
) -> bool | public_import.RankedSources:
    """Require one outer return and one binding of its result, excluding nested returns."""
    methods = methods | {"__init__"}
    if field and not _published_class_intact(units, registration, field, methods):
        return False
    scope = _binding_nodes(ast.Module(body=factory.body, type_ignores=[]))
    last = factory.body[-1]
    if not isinstance(last, ast.Return) or any(
        isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and n is not last for n in scope
    ):
        return False
    if not isinstance(last.value, ast.Name):
        return True
    result = last.value.id
    counts = binding_counts(n for n in scope if not isinstance(n, ast.arg))
    counts.update(a.arg for a in ast.iter_child_nodes(factory.args) if isinstance(a, ast.arg))
    classes = [n for n in factory.body if isinstance(n, ast.ClassDef) and n.name == result]
    if len(classes) == 1 and _method_aliases(classes[0], methods):
        return False
    generator = ""
    if len(classes) == 1 and classes[0].decorator_list:
        match classes[0].decorator_list:
            case [applied]:
                fn = applied.func if isinstance(applied, ast.Call) else applied
            case _:
                return False
        match fn:
            case ast.Name(id="define" | "dataclass"):
                generator = fn.id
            case ast.Attribute(value=ast.Name(id=module), attr=member) if (module, member) in {
                ("dataclasses", "dataclass"),
                ("attrs", "define"),
            }:
                generator = module
            case ast.Name(id=wrapper) if (
                isinstance(applied, ast.Call) and counts[result] == 1 and not counts[wrapper]
            ):
                return _decorator_proof(
                    units,
                    registration,
                    factory,
                    field,
                    wrapper,
                    applied,
                    handlers,
                    methods,
                    classes[0],
                )
            case _:
                return False
        if counts[generator] or not _generator_intact(units, registration, generator):
            return False
    if counts[result] == 1:
        return True
    if counts[result] != 2 or len(classes) != 1:
        return False
    for stmt in scope:
        match stmt:
            case ast.Assign(
                targets=[ast.Name(id=target)],
                value=ast.Call(
                    func=ast.Call(func=ast.Name(id=wrapper)) as call,
                    args=[ast.Name(id=source)],
                    keywords=[],
                ),
            ) if target == source == result and not counts[wrapper]:
                return _decorator_proof(
                    units,
                    registration,
                    factory,
                    field,
                    wrapper,
                    call,
                    handlers,
                    methods,
                    classes[0],
                    generator,
                )
    return False


def _item_readers(
    units: list[CodeUnit], registration: CodeUnit, factory: ast.FunctionDef, call: ast.Call
) -> frozenset[str]:
    """Only an unchanged methodcaller default can stand in for mapping.items()."""
    params = factory.args
    positional = params.posonlyargs + params.args
    supplied = {p.arg for p in positional[: len(call.args)]} | {kw.arg for kw in call.keywords}
    defaults: list[tuple[ast.arg, ast.expr | None]] = list(
        zip(reversed(positional), reversed(params.defaults), strict=False)
    )
    defaults.extend(zip(params.kwonlyargs, params.kw_defaults, strict=True))
    candidates = {}
    for arg, value in defaults:
        if arg.arg in supplied:
            continue
        match value:
            case ast.Call(func=ast.Name(id=name), args=[ast.Constant(value="items")], keywords=[]):
                candidates[arg.arg] = name
    if not candidates:
        return frozenset()
    path = registration.path
    pieces = _statements(units, path, set(candidates.values()), registration)
    if not pieces:
        return frozenset()
    callers = {
        alias.asname or alias.name
        for _, tree in pieces
        for stmt in tree.body
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module == "operator"
        for alias in stmt.names
        if alias.name == "methodcaller"
    }
    module = module_scope(path)
    declared = {unnumbered(u.symbol) for u in units if u.path == path}
    counts = binding_counts(n for _, tree in pieces for n in _binding_nodes(tree))
    local = binding_counts(ast.walk(factory))
    return frozenset(
        arg
        for arg, name in candidates.items()
        if name in callers
        and counts[name] == local[arg] == 1
        and f"{module}::{name}" not in declared
    )


def _module_members_intact(
    units: list[CodeUnit],
    registration: CodeUnit,
    factory: ast.FunctionDef,
    bindings: dict[str, tuple[str, str]],
) -> bool:
    """A module can replace an imported class without rebinding the import itself."""
    names = {
        n.attr
        for n in ast.walk(factory)
        if isinstance(n, ast.Attribute)
        and (origin := bindings.get(_module_alias(n.value)))
        and not origin[1]
    }
    if not names:
        return True
    statements = _statements(units, registration.path, names, registration)
    return statements is not None and not writes_attribute(
        (node for _, tree in statements for node in _binding_nodes(tree)), names
    )


def _registration(
    units: list[CodeUnit], name: str, imports: _CallImports
) -> tuple[CodeUnit, ast.Dict, _Factory, ast.FunctionDef] | None:
    package = units[0].path.removeprefix("src/").partition("/")[0]
    assignment = re.compile(rf"(?m)^{re.escape(name)}\s*(?:[:=]|[|+]=)")
    candidates = []
    for u in units:
        if not u.path.endswith(".py") or not u.path.removeprefix("src/").startswith(package + "/"):
            continue
        if bare_name(unnumbered(u.symbol)) == name and production_source(u):
            return None
        if u.symbol or name not in u.body or not _source_mention(u.path):
            continue
        if len(u.body) > MAX_BODY_CHARS or assignment.search(u.body):
            candidates.append(u)
    if len(candidates) != 1:
        return None
    unit = candidates[0]
    if is_generated_file(unit.path) or not source_lines(unit):
        return None
    try:
        body = ast.parse(unit.body).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    match body:
        case [
            ast.Assign(
                targets=[ast.Name(id=target)],
                value=ast.Call(func=ast.Name(id=builder), args=args, keywords=options) as call,
            )
        ] if target == name:
            if (
                all(isinstance(arg, ast.Constant) for arg in args)
                and (table := _handler_table(options))
                and (factory := _factory_source(units, unit, builder))
                and (bindings := imports.bindings(module_scope(unit.path), list(ast.walk(factory))))
                is not None
                and _module_members_intact(units, unit, factory, bindings)
                and (
                    checked := _factory_nodes(
                        units,
                        factory,
                        table[0],
                        bindings,
                        imports.bindings,
                        _item_readers(units, unit, factory, call),
                    )
                )
            ):
                return unit, table[1], checked, factory
    return None


def _statements(
    units: list[CodeUnit], path: str, names: set[str], skip: CodeUnit | None = None
) -> list[tuple[CodeUnit, ast.Module]] | None:
    """Bound the work even if every snippet mentions a candidate binding."""
    remaining = 4 * MAX_BODY_CHARS
    pieces = []
    for u in units:
        if u.path != path or u is skip or (u.symbol and u.kind not in {"other", "file_header"}):
            continue
        if not ("*" in u.body and "import" in u.body) and not any(name in u.body for name in names):
            continue
        remaining -= len(u.body)
        if remaining < 0 or _wildcard(u) or not source_lines(u):
            return None
        try:
            pieces.append((u, ast.parse(u.body)))
        except (SyntaxError, ValueError, RecursionError):
            return None
    return pieces


def _call_imports(
    path: str, present: set[str], nodes: list[ast.AST]
) -> dict[str, tuple[str, str]] | None:
    """Map a caller's local spellings to visible modules or functions in those modules."""
    bindings: dict[str, tuple[str, str]] = {}
    for stmt in nodes:
        if not isinstance(stmt, (ast.ImportFrom, ast.Import)):
            continue
        prefix = "." * stmt.level + (stmt.module or "") if isinstance(stmt, ast.ImportFrom) else ""
        for part in stmt.names:
            if part.name == "*":
                return None
            local = part.asname or part.name
            full = prefix + ("." if prefix and not prefix.endswith(".") else "") + part.name
            if target := first_present_candidate(path, full, present):
                binding = (module_scope(target), "")
            elif prefix and (target := first_present_candidate(path, prefix, present)):
                binding = (module_scope(target), part.name)
            else:
                continue
            if bindings.setdefault(local, binding) != binding:
                return None
    return bindings


def _stable_imports(nodes: list[ast.AST], imports: dict[str, tuple[str, str]]) -> set[str]:
    """Repeated imports of one package all bind the same object to its first component."""
    roots = {local.partition(".")[0] for local in imports}
    counts = binding_counts(nodes)
    origins: dict[str, tuple[int, str, str]] = {}
    for local in imports:
        root, dot, _ = local.partition(".")
        if dot and root in imports and imports[root] != (root, ""):
            roots.discard(root)
    for stmt in nodes:
        if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        for part in stmt.names:
            local = part.asname or part.name
            name = local.partition(".")[0]
            if name not in roots:
                continue
            if isinstance(stmt, ast.ImportFrom):
                origin = stmt.level, stmt.module or "", part.name
            else:
                origin = 0, "", part.name if part.asname else name
            if origins.setdefault(name, origin) != origin:
                roots.discard(name)
            elif local in imports or (
                isinstance(stmt, ast.Import) and not part.asname and name not in imports
            ):
                counts[name] -= 1
    return {name for name in roots if not counts[name]}


@dataclass(slots=True)
class _CallImports:
    paths: dict[str, str]
    statements: dict[str, list[CodeUnit]]
    declared: dict[str, set[str]]
    modules: dict[str, dict[str, tuple[str, str]]]
    remaining: int = 4 * MAX_BODY_CHARS

    def _module(self, path: str, present: set[str]) -> dict[str, tuple[str, str]] | None:
        rows = self.statements.get(path, [])
        headers = [u for u in rows if re.search(r"(?m)^(?:from|import)\s", u.body)]
        self.remaining -= sum(len(u.body) for u in headers)
        if self.remaining < 0 or (pieces := _statements(headers, path, {"import"})) is None:
            return None
        nodes = [n for _, tree in pieces for n in _binding_nodes(tree)]
        imported = _call_imports(path, present, nodes)
        if not imported:
            return imported
        names = {local.partition(".")[0] for local in imported}
        if self.declared.get(path, set()) & names:
            return None
        # A later statement can replace an imported constructor or helper.
        seen = {id(u) for u in headers}
        other = [u for u in rows if id(u) not in seen and any(name in u.body for name in names)]
        self.remaining -= sum(len(u.body) for u in other)
        if self.remaining < 0 or (rest := _statements(other, path, names)) is None:
            return None
        nodes.extend(n for _, tree in rest for n in _binding_nodes(tree))
        return imported if _stable_imports(nodes, imported) == names else None

    def bindings(self, module: str, nodes: list[ast.AST]) -> dict[str, tuple[str, str]] | None:
        if module not in self.paths:
            return {}
        path = self.paths[module]
        present = set(self.paths.values())
        # Only parse the headers of reached helpers. A chain of imports
        # draws from one shared source allowance.
        if module not in self.modules:
            if (imported := self._module(path, present)) is None:
                return None
            self.modules[module] = imported
        local = _call_imports(path, present, nodes)
        if local is None:
            return None
        # An import outside the pool can hide an otherwise visible module binding.
        # Keep that local name unresolved.
        unknown = {
            part.asname or part.name
            for stmt in nodes
            if isinstance(stmt, (ast.Import, ast.ImportFrom))
            for part in stmt.names
            if (part.asname or part.name) not in local
        }
        return {k: v for k, v in self.modules[module].items() if k not in unknown} | local


def _delegate_imports(units: list[CodeUnit]) -> _CallImports:
    paths = {module_scope(u.path): u.path for u in units if u.path.endswith(".py")}
    statements: dict[str, list[CodeUnit]] = {}
    declared: dict[str, set[str]] = {}
    # The candidate pool can start midway through a parenthesized import
    # or a conditional block. Neither fragment binds a name on its own.
    for u in units:
        if u.symbol.count("::") == 1 and u.kind in {"function", "class_skeleton"}:
            declared.setdefault(u.path, set()).add(bare_name(unnumbered(u.symbol)))
        if (
            u.path.endswith(".py")
            and (not u.symbol or u.kind in {"other", "file_header"})
            and not u.body.lstrip("\r\n").startswith((" ", "\t", ")"))
        ):
            statements.setdefault(u.path, []).append(u)
    return _CallImports(paths, statements, declared, {})


def _published_class_intact(
    units: list[CodeUnit], registration: CodeUnit, field: str, methods: set[str]
) -> bool:
    """A module can replace a method or update the table through a separate alias."""
    directory = registration.path.rpartition("/")[0]
    for path in {registration.path, f"{directory}/__init__.py"}:
        pieces = _statements(units, path, methods | {field}, registration)
        if pieces is None:
            return False
        nodes = [n for _, tree in pieces for n in _binding_nodes(tree)]
        if aliases := _table_aliases(nodes, field):
            pieces = _statements(units, path, {a.id for a in aliases}, registration)
            if pieces is None:
                return False
            nodes.extend(n for _, tree in pieces for n in _binding_nodes(tree))
        if writes_attribute(nodes, methods) or _mutated(nodes, field):
            return False
    return True


def _package_imports(tree: ast.Module, package: str, child: str = "") -> list[ast.alias]:
    suffix = "." + child if child else ""
    sources = {"." + child, package + suffix, package.removeprefix("src.") + suffix}
    return [
        item
        for stmt in tree.body
        if isinstance(stmt, ast.ImportFrom) and "." * stmt.level + (stmt.module or "") in sources
        for item in stmt.names
    ]


def _exports_match(
    units: list[CodeUnit],
    source: CodeUnit,
    symbol: str,
    names: set[str],
    *,
    alias: str = "",
    imported: str = "",
) -> bool:
    """An initializer can replace a named class, a factory result or a handler module."""
    path = source.path
    package, _, owner = module_scope(path).rpartition(".")
    directory = path.rpartition("/")[0]
    init = f"{directory}/__init__.py"
    bindings = {symbol: owner}
    if imported:
        bindings[imported] = ""
    competing = {f"{directory}/{child or name}/__init__.py" for name, child in bindings.items()}
    shadows = {(init, name) for name in bindings}
    if alias:
        shadows.add((path, alias))
    for u in units:
        if u.path in competing:
            return False
        if u is source or u.path not in (path, init):
            continue
        scope = unnumbered(u.symbol)
        if scope.count("::") == 1 and (u.path, bare_name(scope)) in shadows:
            return False
    protected = names | set(bindings)
    pieces = _statements(units, init, protected, source)
    if pieces is None:
        return False
    for _, tree in pieces:
        if writes_attribute(ast.walk(tree), protected):
            return False
        counts = binding_counts(_binding_nodes(tree))
        # Only a direct re-export from the defining module preserves the binding.
        for name, child in bindings.items():
            direct = sum(
                1
                for item in _package_imports(tree, package, child)
                if item.name == name and item.asname in (None, name)
            )
            if counts[name] != direct:
                return False
    return True


def _imported(
    units: list[CodeUnit], registration: CodeUnit, registry: str, alias: str, names: set[str]
) -> str:
    """Require a single earlier import from the package containing the registration."""
    package = module_scope(registration.path).rpartition(".")[0]
    imported = ""
    pieces = _statements(units, registration.path, {registry, alias, *names}, registration)
    if not pieces:
        return ""
    for u, tree in pieces:
        counts = binding_counts(ast.walk(tree))
        if counts[registry] or writes_attribute(ast.walk(tree), names):
            return ""
        if not counts[alias]:
            continue
        if counts[alias] != 1 or imported or u.end_line >= registration.start_line:
            return ""
        for item in _package_imports(tree, package):
            if (item.asname or item.name) == alias:
                imported = item.name
        if not imported:
            return ""
    if (
        not imported
        or imported == registry
        or not _exports_match(units, registration, registry, names, alias=alias, imported=imported)
    ):
        return ""
    return f"{package}.{imported}"
