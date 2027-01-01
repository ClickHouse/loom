"""Follow a factory's return expressions to the callable objects in the search pool."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from symtable import SymbolTable, symtable

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path
from server.code.app.search.public_import import RankedSources, _changes_export, _ranked_export
from server.code.app.search.python_bindings import binding_counts, writes_attribute
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_python import import_candidates, module_scope
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo

_CALL = re.compile(r"(?<![\w.:>])([a-z]\w*)\.([a-z]\w*)\.([a-z]\w*)\s*\(", re.ASCII)


def _source(unit: CodeUnit) -> str:
    if (
        unit.kind != "function"
        or unit.granularity != "unit"
        or unit.elided
        or not unit.unit_id
        or not 0 < len(unit.body) <= MAX_BODY_CHARS
        or unit.body.startswith(continuation_prefixes())
        or unit.symbol.partition("::")[0] != module_scope(unit.path)
        or _noise_path(unit.path, prose=True)
    ):
        return ""
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    return "".join(lines or ())


def _constructors(unit: CodeUnit) -> list[str]:
    """All branches return the same wrapper, possibly around one more constructor."""
    fn = python_function(_source(unit))
    if (
        not isinstance(fn, ast.FunctionDef)
        or fn.decorator_list
        or fn.name != bare_name(unit.symbol)
        or not isinstance(fn.body[-1], ast.Return)
    ):
        return []
    parameters = {p.arg for p in [*fn.args.posonlyargs, *fn.args.args]}
    bound = binding_counts(ast.walk(fn))
    nodes = py_member_reads._binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    outer: set[str] = set()
    inner: set[str] = set()
    for node in nodes:
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return []
        if not isinstance(node, ast.Return):
            continue
        value = node.value
        for names in (outer, inner):
            if (
                not isinstance(value, ast.Call)
                or not isinstance(value.func, ast.Name)
                or bound[value.func.id]
                or len(value.args) != 1
                or value.keywords
            ):
                return []
            names.add(value.func.id)
            value = value.args[0]
            if isinstance(value, ast.Name):
                break
        if not isinstance(value, ast.Name) or value.id not in parameters or bound[value.id] != 1:
            return []
    if len(outer) != 1 or len(inner) > 1 or outer & inner:
        return []
    return [*outer, *inner]


def _exported(entry: str, owner: str, name: str, tree: ast.Module) -> bool:
    """A public module can be a single import of the defining module."""
    imports = ast.parse(entry).body
    if len(imports) != 1 or not isinstance(stmt := imports[0], ast.ImportFrom):
        return False
    if stmt.level or stmt.module != owner or len(stmt.names) != 1 or stmt.names[0].asname:
        return False
    if stmt.names[0].name != "*":
        return stmt.names[0].name == name
    # A wildcard alone does not tell us which names the implementation exports.
    uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "__all__"]
    if binding_counts(py_member_reads._binding_nodes(tree))["__all__"] != 1:
        return False
    return len(uses) == 1 and any(
        isinstance(n, ast.Assign)
        and n.targets == uses
        and isinstance(n.value, ast.List | ast.Tuple)
        and all(
            isinstance(item, ast.Constant) and isinstance(item.value, str) for item in n.value.elts
        )
        and any(isinstance(item, ast.Constant) and item.value == name for item in n.value.elts)
        for n in tree.body
    )


def _loads_module(
    path: str, tree: ast.Module, scope: list[ast.AST], module: str, trees: dict[str, ast.Module]
) -> bool:
    """An initializer can expose the submodule, or leave it to the loader."""
    bindings = binding_counts(scope)
    count = bindings[module]
    # A package hook can intercept the relative import before the loader runs.
    if bindings["__getattr__"]:
        from server.code.app.search.lazy_module import loads_submodule

        return not count and loads_submodule(path, tree, module, trees)
    if not count:
        return True
    return count == 1 and any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.level == 1
        and stmt.module is None
        and any(item.name == module and item.asname is None for item in stmt.names)
        for stmt in tree.body
    )


def _declares(trees: dict[str, ast.Module], unit: CodeUnit, source: str) -> bool:
    """Match a top-level factory or an explicitly declared call method, including its span."""
    _, name, *method = unit.symbol.split("::")
    body = trees[unit.path].body
    if method:
        classes = [n for n in body if isinstance(n, ast.ClassDef) and n.name == name]
        if len(classes) != 1 or classes[0].keywords or classes[0].bases or method != ["__call__"]:
            return False
        if classes[0].decorator_list:
            from server.code.app.search.record_decorator import builds_record

            if not builds_record(classes[0], unit.path, trees):
                return False
        body = classes[0].body
        scope = py_member_reads._binding_nodes(ast.Module(body=body, type_ignores=[]))
        counts = binding_counts(scope)
        if counts["__call__"] != 1 or counts["__new__"]:
            return False
    lines = source.split("\n")
    return _source(unit).removesuffix("\n") == "\n".join(
        lines[unit.start_line - 1 : unit.end_line]
    ) and any(
        isinstance(n, ast.FunctionDef)
        and not n.decorator_list
        and n.name == bare_name(unit.symbol)
        and n.lineno == unit.start_line
        and n.end_lineno == unit.end_line
        for n in body
    )


def _replaces_call(tree: ast.Module, owners: set[str]) -> bool:
    """An unrelated constructor can store a callback on its own instance."""
    methods = {"__call__", "__new__"}
    if not writes_attribute(ast.walk(tree), methods, dynamic=False):
        return False
    local: set[ast.AST] = set()
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name in owners:
            continue
        for fn in cls.body:
            if (
                not isinstance(fn, ast.FunctionDef)
                or fn.name != "__init__"
                or fn.decorator_list
                or not fn.args.args
                or fn.args.posonlyargs
                or fn.args.args[0].arg != "self"
                or binding_counts(ast.walk(fn))["self"] != 1
            ):
                continue
            scope = py_member_reads._binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
            local.update(
                n
                for n in scope
                if isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name)
                and n.value.id == "self"
            )
    return writes_attribute((n for n in ast.walk(tree) if n not in local), methods, dynamic=False)


def _exposes_globals(tree: ast.Module, *, package: bool) -> bool:
    """A nested initializer can replace an export without a global declaration."""
    # A directory listing only needs the keys. A local package hook can
    # cache a submodule by name. The loader checks that assignment below.
    allowed: set[ast.AST] = set()
    for stmt in tree.body:
        if not isinstance(stmt, ast.FunctionDef):
            continue
        for node in ast.walk(stmt):
            match node:
                case ast.Call(func=ast.Name(id="set"), args=[ast.Call(func=callee)]):
                    if stmt.name == "__dir__":
                        allowed.add(callee)
                case ast.Subscript(
                    value=ast.Call(func=callee), slice=ast.Name(), ctx=ast.Store()
                ) if package and stmt.name == "__getattr__":
                    allowed.add(callee)
    return any(
        n not in allowed
        and (
            (isinstance(n, ast.Name) and n.id == "globals")
            or (isinstance(n, ast.Attribute) and n.attr in {"globals", "__globals__"})
            or (isinstance(n, ast.alias) and n.name == "globals")
        )
        for n in ast.walk(tree)
    )


@dataclass(frozen=True)
class _Factory:
    entry: str
    root: CodeUnit
    methods: list[CodeUnit]

    def match(self, texts: dict[str, str]) -> str | None:
        try:
            return self._check(texts)
        except (SyntaxError, ValueError, RecursionError):
            return None

    def _check(self, texts: dict[str, str]) -> str | None:
        source = self.root.path
        owner, name = self.root.symbol.split("::")
        owners = {unit.symbol.split("::")[1] for unit in self.methods}
        module_name = owner.rpartition(".")[2]
        names = {name, "__call__", module_name, *owners}
        trees = {path: ast.parse(text) for path, text in texts.items()}
        for path, text in texts.items():
            tree = trees[path]
            scope = py_member_reads._binding_nodes(tree)
            if _exposes_globals(tree, package=path.endswith("/__init__.py")):
                return None
            if _changes_export(
                tree, names - {"__call__"}, bindings=scope, related=True
            ) or _replaces_call(tree, owners):
                return None
            if source != self.entry and any(
                isinstance(n, ast.Attribute) and n.attr == "__all__" for n in ast.walk(tree)
            ):
                return None
            if path == self.entry and path != source:
                continue
            if any(
                isinstance(n, ast.Return) for n in scope
            ) or "*" in py_member_reads._from_imports(scope):
                return None
            module = symtable(text, path, "exec")
            children = py_member_reads._child_scopes(module)
            if py_member_reads._global_rebindings(children) & (names | {"__all__", "__getattr__"}):
                return None
            if path.endswith("/__init__.py"):
                if not _loads_module(path, tree, scope, module_name, trees):
                    return None
                continue
            definitions = py_member_reads._definitions(scope, module, children)
            for unit in [self.root, *self.methods]:
                if unit.path == path and (
                    unit.symbol.split("::")[1] not in definitions
                    or not _declares(trees, unit, text)
                ):
                    return None
            if path != source:
                continue
            if source != self.entry and not _exported(
                texts[self.entry], owner.removeprefix("src."), name, tree
            ):
                return None
            for unit in self.methods:
                if unit.path != source and not _imports(tree, scope, unit, children):
                    return None
        return self.root.symbol


def _imports(
    tree: ast.Module, scope: list[ast.AST], unit: CodeUnit, children: list[SymbolTable]
) -> bool:
    module, name, _ = unit.symbol.split("::")
    if binding_counts(scope)[name] != 1 or name in py_member_reads._global_rebindings(children):
        return False
    return any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.level == 1
        and stmt.module == module.rpartition(".")[2]
        and any(item.name == name and item.asname is None for item in stmt.names)
        for stmt in tree.body
    )


def _target(query: str, ranked: list[CodeUnit]) -> tuple[int, str] | None:
    from server.code.app.search.function_question import (
        _LOOKUP,
        _OTHER_SUBJECT,
        _asks_for_its_callers,
        _implementation_request,
    )

    if "```" in query or "~~~" in query:
        return None
    query = " ".join(query.split())
    calls = _CALL.findall(query)
    if (
        len(calls) != 1
        or not query.endswith("?")
        or not asks_about_behavior(query)
        or not _implementation_request(query)
        or _LOOKUP.search(query)
        or _OTHER_SUBJECT.search(query)
        or _asks_for_its_callers(query)
        or spelled_names(query, 2)[0] != calls
    ):
        return None
    # The answer helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers, called_names, named_targets

    package, module, name = calls[0]
    if called_names(query) != {name} or asks_for_named_callers(query, name):
        return None
    targets = named_targets(query, [u.symbol for u in ranked]).get(name)
    if not targets or len(targets) != 1:
        return None
    matches = [i for i, u in enumerate(ranked) if u.symbol in targets]
    if len(matches) != 1 or matches[0] > 1:
        return None
    unit = ranked[matches[0]]
    root = "src/" if unit.path.startswith("src/") else ""
    if (
        unit.via != "both"
        or unit.symbol.count("::") != 1
        or not re.fullmatch(rf"{root}[a-z]\w*/{module}\.py", unit.path, re.ASCII)
    ):
        return None
    return matches[0], f"{root}{package}/{module}.py"


def _sources(group: _Factory) -> RankedSources:
    paths = {u.path for u in [group.root, *group.methods]}
    folders = {p.rpartition("/")[0] for p in paths | {group.entry}}
    inits = {f"{folder}/__init__.py" for folder in folders}
    packages = inits | ({group.entry} - paths)
    # Reject a second source root or a package shadowing a source file.
    shadows = (
        {
            base + path.removeprefix("src/")[:-3] + suffix
            for path in (paths | {group.entry} | {f"{folder}.py" for folder in folders})
            for base in ("", "src/")
            for suffix in (".py", "/__init__.py")
        }
        - packages
        - paths
    )
    # The loader and the record decorator assume the standard modules.
    # Check both source roots in the same file lookup as the package.
    for module in ("importlib", "dataclasses"):
        shadows.update(p for p in import_candidates("", module) if p.endswith(".py"))
    return RankedSources(packages, paths, shadows, group.match)


async def place_factory(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    """Keep the leader and show the declared call methods directly after the factory."""
    from server.code.app.search_fanout import FANOUT_MEMBER

    if st.intent or st.result.retrieval_risk != "low" or FANOUT_MEMBER.get():
        return ranked
    if not (target := _target(query, ranked)):
        return ranked
    index, entry = target
    root = ranked[index]
    names = _constructors(root)
    if not names:
        return ranked
    package = root.path.rpartition("/")[0]
    selected = []
    for name in names:
        candidates = [
            i
            for i, u in enumerate(ranked)
            if u.path.rpartition("/")[0] == package
            and re.fullmatch(r"[a-zA-Z_]\w*\.py", u.path.rpartition("/")[2], re.ASCII)
            and not u.path.endswith("/__init__.py")
            and u.symbol.endswith(f"::{name}::__call__")
            and u.symbol.count("::") == 2
        ]
        if len(candidates) != 1 or candidates[0] <= index:
            return ranked
        selected.append(candidates[0])
    if max(selected) < _FIRST_PAGE:
        return ranked
    methods = [ranked[i] for i in selected]
    if methods[0].path != root.path or not all(map(_source, methods)):
        return ranked
    group = [root, *methods]
    symbols = {u.symbol for u in group}
    if any(u.symbol in symbols for u in duplicates):
        return ranked
    order = [
        *range(index + 1),
        *selected,
        *(i for i in range(index + 1, len(ranked)) if i not in selected),
    ]
    displaced = (old for new, old in enumerate(order) if old < new and old < _FIRST_PAGE)
    # The qualified call names the factory, not a function with the same
    # spelling in another module. Protect other names in the surrounding text.
    rest = _CALL.sub(" ", " ".join(query.split()), 1).casefold()
    mentioned = set(re.findall(r"\w+", rest))
    if any(bare_name(ranked[i].symbol).casefold() in mentioned for i in displaced):
        return ranked
    # A leader named in the question needs its own body. A noun in the
    # preceding setup can describe the input without naming that function.
    questions = " ".join(s for s in re.split(r"(?<=[.?!])\s+", rest) if s.endswith("?"))
    if index and bare_name(ranked[0].symbol).casefold() in re.findall(r"\w+", questions):
        return ranked
    plan = _sources(_Factory(entry, root, methods))
    if await _ranked_export(repo, org, ns, st, plan) != root.symbol:
        return ranked
    st.body_group = tuple(u.unit_id for u in group)
    st.result.score_explanation_extra = "callable_factory"
    return [
        ranked[j].model_copy(update={"score": ranked[i].score}) if i != j else ranked[j]
        for i, j in enumerate(order)
    ]
