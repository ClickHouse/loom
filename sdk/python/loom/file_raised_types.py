"""Follow a Python raise to an imported exception and its built-in base."""

from __future__ import annotations

import ast
import builtins
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_local_calls import _mutations, source_tree
from loom.file_lookups import _body
from loom.file_selection import _locations, _ordered_anchors, _parts
from loom.file_spelling_pairs import _namespace
from loom.file_string_parts import _indexed
from loom.file_subjects import _module_path, _scope
from loom.file_validators import _bindings, _package

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog
    from loom.file_passage_terms import Document

_Digest = Callable[[str], bytes]
_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Import = tuple[str, str | None, int]
_MAX_RAISES = 32
_MAX_CLASSES = 4
_COMMON = _parts("error exception")
_REQUIRES_ARGUMENTS = (
    UnicodeDecodeError,
    UnicodeEncodeError,
    UnicodeTranslateError,
    ExceptionGroup,
)
_RAISE = re.compile(
    r"(?:what|which)(?: (?:error|exception))? (?:does|did|can|could|will|would) "
    r"(?:[a-z-]+ ){1,5}raise(?: (?:for|on) ([a-z -]+))?",
    re.I,
)
_HANDLER = r"(?:(?:the|my|our|this|that|an?) )?(?:(?:exception|error) )?handler"
_OBJECT = r"(?:it|this|that|(?:the|this|that) (?:error|exception))"
_CATCH = re.compile(
    rf"(?:why|how) (?:does|did|can|could|will|would) {_HANDLER} (?:catch|handle) {_OBJECT}",
    re.I,
)
_TOPIC = re.compile(
    r"\bhandler for ((?:[a-z-]+ ){0,3}?[a-z-]+) "
    r"(?=runs?|ran|fires?|fired|starts?|executes?|(?:is|was) (?:called|invoked|triggered))\b",
    re.I,
)
_EXTRA_ACTION = re.compile(
    r"\b(?:or|and|catch|handle|caught|another|different|other|if|when|while|before|after)\b",
    re.I,
)
_WRITE = re.compile(r"\.\s*(\w+)\s*(?=[=,:]|$)", re.M)
_REFERENCE = re.compile(r"(?:that|this|the same) ([a-z-]+)", re.I)


class Site(NamedTuple):
    origin: str
    definition: str | None
    subject: frozenset[bytes]


def _constructor(cls: ast.ClassDef) -> bool:
    """Raising a class or calling it with no arguments can fail in its constructor."""
    writes = _bindings(cls)
    if writes["__new__"] or writes["__init_subclass__"]:
        return False
    if not writes["__init__"]:
        return True
    for fn in cls.body:
        if isinstance(fn, ast.FunctionDef) and fn.name == "__init__":
            args = fn.args
            positional = len(args.posonlyargs) + len(args.args)
            return (
                writes[fn.name] == 1
                and not fn.decorator_list
                and 1 <= positional <= 1 + len(args.defaults)
                and None not in args.kw_defaults
                and not any(
                    isinstance(n, (ast.Raise, ast.Yield, ast.YieldFrom))
                    or isinstance(n, ast.Return)
                    and n.value is not None
                    and not (isinstance(n.value, ast.Constant) and n.value.value is None)
                    for n in ast.walk(fn)
                )
            )
    return False


class _Module:
    """Bindings shared by all raises and base classes in a module during setup."""

    def __init__(self, tree: ast.Module) -> None:
        self.names = _bindings(tree)
        self.names.update(_scope(tree).redirected)
        self.classes = {
            n.name: n for n in tree.body if isinstance(n, ast.ClassDef) and _constructor(n)
        }
        # A dynamic attribute write can invalidate this module's own code.
        # Only a named write or a registry change can identify a sibling.
        self.changed: set[str] = set()
        self.exported: set[str] = set()
        for obj, key in _mutations(tree):
            self.changed.add(key)
            if obj is None or key != "*":
                self.exported.add(key)
        if _namespace(tree):
            self.changed.add("*")

    def owns(self, catalog: FileCatalog, path: str, node: ast.FunctionDef | ast.ClassDef) -> bool:
        return (
            not self.names["*"]
            and not self.names["__builtins__"]
            and self.names[node.name] == 1
            and self.changed.isdisjoint(("*", "__bases__", node.name))
            and not getattr(node, "type_params", ())
            and len(catalog._owners.get(node.name, ())) == 1
            and _indexed(catalog, path, path[:-3].replace("/", "."), node)
        )

    def ancestry(self, catalog: FileCatalog, path: str, name: str) -> tuple[str, ...]:
        chain = []
        preceding = None
        for _ in range(_MAX_CLASSES):
            cls = self.classes.get(name)
            if (
                not cls
                or (preceding is not None and cls.lineno >= preceding)
                or not self.owns(catalog, path, cls)
                or cls.keywords
                or len(cls.bases) != 1
                or not isinstance(cls.bases[0], ast.Name)
            ):
                return ()
            chain.append(name)
            name = cls.bases[0].id
            preceding = cls.lineno
            if not self.names[name]:
                root = getattr(builtins, name, None)
                if (
                    isinstance(root, type)
                    and issubclass(root, Exception)
                    and root not in _REQUIRES_ARGUMENTS
                ):
                    return (*chain, name)
                return ()
        return ()


def _imports(nodes: Iterable[ast.AST], path: str | None) -> dict[str, list[_Import]]:
    imports: dict[str, list[_Import]] = {}
    for item in nodes:
        if not isinstance(item, ast.ImportFrom) or not item.level:
            continue
        target = None
        if path and item.level == 1 and item.module and item.module.isidentifier():
            target = path.rpartition("/")[0] + "/" + item.module + ".py"
        for alias in item.names:
            imports.setdefault(alias.asname or alias.name, []).append(
                (alias.name, None if alias.asname else target, item.lineno)
            )
    return imports


def _module_scope(tree: ast.Module) -> Iterator[ast.ImportFrom | _Function]:
    """Follow module control flow without leaking imports from other scopes."""
    stack: list[ast.AST] = list(reversed(tree.body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node
        elif not isinstance(node, ast.ClassDef):
            stack.extend(
                item
                for item in ast.iter_child_nodes(node)
                if isinstance(item, (ast.stmt, ast.ExceptHandler, ast.match_case))
            )


def _origins(expr: ast.expr, *scopes: dict[str, list[_Import]]) -> Iterator[_Import]:
    """Wildcard imports and qualified raises can only count against a unique match."""
    ref = expr.func if isinstance(expr, ast.Call) else expr
    if isinstance(ref, ast.Name):
        for scope in scopes:
            yield from scope.get(ref.id, ())
            if "*" in scope:
                yield ref.id, None, 0
    elif isinstance(ref, ast.Attribute):
        root = ref.value
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name) and any(root.id in s or "*" in s for s in scopes):
            yield ref.attr, None, 0


def _raises(tree: ast.Module, path: str) -> Iterator[tuple[_Function, str, str | None, bool]]:
    """A local import or a longer body can compete, but cannot select a pair."""
    items = list(_module_scope(tree))
    top = set(tree.body)
    imports = _imports(tree.body, path)
    conditional = _imports((item for item in items if item not in top), None)
    for fn in items:
        if not isinstance(fn, _Function):
            continue
        relevant = [n for n in ast.walk(fn) if isinstance(n, (ast.ImportFrom, ast.Raise))]
        if not relevant:
            continue
        body = _body(fn)
        local_imports = _imports(relevant, None)
        bindings = None
        for step in relevant:
            if not isinstance(step, ast.Raise) or not (expr := step.exc):
                continue
            direct = (
                len(body) == 1
                and body[0] is step
                and step.cause is None
                and (
                    isinstance(expr, ast.Name)
                    or isinstance(expr, ast.Call)
                    and not expr.args
                    and not expr.keywords
                )
            )
            for name, source, line in _origins(expr, imports, local_imports, conditional):
                if bindings is None:
                    bindings = _bindings(fn)
                target = source if fn in top and line < fn.lineno and not bindings[name] else None
                yield fn, name, target, direct


def _exposed(
    path: str,
    function: str,
    chain: tuple[str, ...],
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    changes: dict[str, set[str]],
) -> bool:
    """A sibling or initializer can replace the imported class before the raise."""
    protected = {*chain, function, "__bases__", "*"}
    package = _package(path)
    # A common built-in name can occur in every handler. Only inspect siblings
    # that mention the local classes, access builtins or can patch the function.
    names = (*chain[:-1], "builtins", f'"{function}"', f"'{function}'")
    for sibling, source in sources.items():
        if _package(sibling) != package:
            continue
        if (
            sibling != package
            and not any(name in source for name in names)
            and (
                function not in source or not any(m[1] == function for m in _WRITE.finditer(source))
            )
        ):
            continue
        if sibling not in changes:
            tree = source_tree(sibling, sources, trees)
            if sibling == package and _bindings(tree)["__path__"]:
                return True
            # A write to the module registry can redirect this import. A dynamic
            # attribute on an unrelated object need not change a module binding.
            changes[sibling] = {key for obj, key in _mutations(tree) if obj is None or key != "*"}
        if not changes[sibling].isdisjoint(protected):
            return True
    return False


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    docs: tuple[Document, ...],
    digest: _Digest,
) -> tuple[Site, ...]:
    if (
        not 3 <= len(sources) <= 64
        or not docs
        or catalog._links_omitted
        or sum(m.size_bytes or 0 for m in catalog._modules) > 1024 * 1024
    ):
        return ()
    paths = set(sources)
    # Namespace packages can resolve relative imports without an initializer.
    # Require a verified package for a suggestion, never for competing raises.
    eligible = {
        d.path
        for d in docs
        if not d.type_only
        and d.path != _package(d.path)
        and _package(d.path) in paths
        and _module_path(d.path, paths)
    }
    found = []
    modules: dict[str, _Module] = {}
    candidates: list[tuple[str, _Function, str, str | None, bool]] = []
    try:
        for path, source in sources.items():
            if not path.endswith(".py") or "raise" not in source or "from" not in source:
                continue
            for fn, name, target, direct in _raises(source_tree(path, sources, trees), path):
                if len(candidates) >= _MAX_RAISES or len(name) > 128:
                    return ()
                candidates.append((path, fn, name, target, direct))
                if target is not None:
                    for participant in path, target:
                        if participant in eligible and participant not in modules:
                            modules[participant] = _Module(source_tree(participant, sources, trees))
        changes = {p: module.exported for p, module in modules.items()}
        for path, fn, name, target, direct in candidates:
            # An unverified raise can still compete on the imported class name.
            subject = _parts(name) - _COMMON
            definition = None
            if (
                target is not None
                and path != target
                and isinstance(fn, ast.FunctionDef)
                and (caller := modules.get(path))
                and (owner := modules.get(target))
                and caller.names[name] == 1
                and not caller.names["__package__"]
                # An indirect raise can never select the caller. Its imported
                # type alone can show that it belongs to a different handler.
                and (not direct or caller.owns(catalog, path, fn))
                and (chain := owner.ancestry(catalog, target, name))
                and not _exposed(path, fn.name, chain, sources, trees, changes)
            ):
                subject.intersection_update(_parts(chain[-1]))
                if direct:
                    definition = target
            if subject:
                found.append(Site(path, definition, frozenset(map(digest, subject))))
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return ()
    return tuple(found) if any(site.definition for site in found) else ()


def paths(
    query: str, parts: tuple[str, str, str], facts: tuple[Site, ...], digest: _Digest
) -> tuple[str, ...]:
    observation, left, right = parts
    reverse = bool(_CATCH.fullmatch(left))
    action, handler = (right, left) if reverse else (left, right)
    if (
        not _CATCH.fullmatch(handler)
        or not (raised := _RAISE.fullmatch(action))
        or _ordered_anchors(observation)
        or _EXTRA_ACTION.search(action)
        or observation.lower().split().count("handler") != 1
        or not (topic := _TOPIC.search(observation))
        or re.search(r"\b(?:or|and|other|except)\b", topic[1], re.I)
    ):
        return ()
    words = _parts(topic[1])
    if raised[1]:
        reference = _REFERENCE.fullmatch(raised[1])
        if reference:
            subject = _parts(reference[1])
            if not subject or not subject <= _parts(observation):
                return ()
        else:
            words.intersection_update(_parts(raised[1]))
    wanted = set(map(digest, words))
    # A partial match can make another raise ambiguous.
    matches = [site for site in facts if not site.subject.isdisjoint(wanted)]
    if len(matches) != 1:
        return ()
    site = matches[0]
    if site.definition is None or not site.subject.issubset(wanted):
        return ()
    selected = (site.origin, site.definition)
    return _locations(query, selected[::-1] if reverse else selected)
