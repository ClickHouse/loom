"""Find two named Python classes when the first operation constructs the second."""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import paired_locations
from loom.file_links import Link
from loom.file_selection import _OTHER_INTENT, _locations
from loom.file_validators import _bindings, _member

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_STEP = re.compile(r"(?i:where) (does )?([A-Z][A-Za-z]+) ([a-z ]+)")
_GRAMMAR = frozenset(
    "a an the and for from in at on of with its own those these one both into".split()
)
_OTHER = re.compile(
    r"\b(?:not|never|cannot|no|neither|nor|unless|or|only|also|but|then|instead|without|"
    r"where|which|what|who|why|how|show|find|locate|caller|callee|plus|alongside|"
    r"including|as|(?:along|together) with|in addition to|except|excluding|else|followed|"
    r"that|it|they|he|she|we|you|since|because|once|until|if|whenever|whether|although|"
    r"assuming|provided|given|despite|during|upon|to)\b"
)


class _Action(NamedTuple):
    name: str
    verb: bytes
    words: _Words
    filters: _Words


def _action(step: str, terms: _Terms) -> _Action | None:
    match = _STEP.fullmatch(step)
    if not match or "  " in step or _OTHER_INTENT.search(step) or _OTHER.search(match[3]):
        return None
    auxiliary, name, operation = match.groups()
    first, _, rest = operation.partition(" ")
    if not rest or first in ("is", "was", "gets", "has") or not (auxiliary or first.endswith("s")):
        return None
    # An extra action needs a separate search. A filter can be checked
    # locally when the method compares every named operand.
    filters: _Words = frozenset()
    qualifier = re.search(
        r" (?:when|while|after|before) filtering by ([a-z]+(?: and [a-z]+)?)$", rest
    )
    if qualifier:
        filters = frozenset(terms(qualifier[1].replace(" and ", " ")))
        if len(filters) != len(qualifier[1].split(" and ")):
            return None
        rest = rest[: qualifier.start()]
    if re.search(r"\b(?:before|after|when|while|by)\b", rest):
        return None
    # Spell out Python's short type names only once per concept.
    types = {"dictionary": "dict", "integer": "int", "boolean": "bool", "string": "str"}
    rest = " ".join(types.get(word, word) for word in rest.split())
    objects: _Words = frozenset()
    if re.search(r"\band\b", rest):
        # Two final objects can share the operation. Both need evidence.
        pair = re.search(r"\b([a-z]+) and ([a-z]+)$", rest)
        if not pair or len(re.findall(r"\band\b", rest)) != 1:
            return None
        objects = frozenset(terms(pair[1] + " " + pair[2]))
        if len(objects) != 2:
            return None
    # A word from the other class name can be a real operand here.
    # Only the subject of this action must be discounted.
    subject = set(terms(name))
    # A pronoun can introduce the origin of a second object, for
    # example "ones imported from a file". Keep both object names.
    rest = re.sub(r"\b(?:those|ones) [a-z]{4,}ed (for|from|in|with) ", r"\1 ", rest, count=1)
    nouns = " ".join(word for word in rest.split() if word not in _GRAMMAR)
    words = frozenset(terms(nouns)).difference(subject)
    if not objects <= words:
        return None
    verb = next(terms(first), b"")
    if len(words | filters) < 2 or not words - filters or not verb:
        return None
    return _Action(name, verb, words, filters)


class _Construction(NamedTuple):
    owner: _Declaration
    link: Link


def _module_path(path: str, paths: set[str]) -> bool:
    components = path[:-3].split("/")
    # A module can hide a namespace directory anywhere along this path.
    return (
        path.endswith(".py")
        and all(part.isidentifier() for part in components)
        and path[:-3] + "/__init__.py" not in paths
        and not any("/".join(components[:i]) + ".py" in paths for i in range(1, len(components)))
    )


def _constructions(catalog: FileCatalog) -> Iterator[_Construction]:
    paths = {m.path for m in catalog._modules}
    for link in catalog._links:
        caller, target = link.caller, link.target
        if (
            link.kind != "calls"
            or caller.kind not in ("method", "function")
            or target.kind != "class"
        ):
            continue
        path, _, name = caller.qualified.rpartition("::")[0].rpartition("::")
        owners = catalog._owners.get(name, ())
        if (
            len(owners) == 1
            and owners[0].kind == "class"
            and catalog._owners.get(target.name) == (target,)
            and owners[0].path == caller.path
            and owners[0].start < caller.start <= caller.end <= owners[0].end
            and _module_path(target.path, paths)
            and _module_path(caller.path, paths)
            and path == caller.path[:-3].replace("/", ".")
            and caller.qualified == owners[0].qualified + "::" + caller.name
            and target.qualified == target.path[:-3].replace("/", ".") + "::" + target.name
        ):
            yield _Construction(owners[0], link)


def _candidates(catalog: FileCatalog) -> list[tuple[_Construction, list[_Declaration]]]:
    """Use the same limits before asking for source and before parsing it."""
    constructions = list(_constructions(catalog))
    if not constructions or len(constructions) > 64:
        return []
    paths = {d.path for owner, link in constructions for d in (owner, link.target)}
    if sum(m.size_bytes or 0 for m in catalog._modules if m.path in paths) > 256 * 1024:
        return []
    targets = {link.target.qualified: link.target for _, link in constructions}
    members: dict[str, list[_Declaration]] = {}
    for rows in catalog._owners.values():
        for row in rows:
            name, _, leaf = row.qualified.rpartition("::")
            target = targets.get(name)
            if (
                target
                and row.kind in ("method", "function")
                and leaf == row.name
                and row.path == target.path
                and target.start < row.start <= row.end <= target.end
            ):
                members.setdefault(name, []).append(row)
    # _member checks the class namespace for each method.
    return [
        (site, methods)
        for site in constructions
        if (methods := members.get(site.link.target.qualified)) and len(methods) <= 128
    ]


def _actions(query: str, terms: _Terms) -> tuple[_Action, _Action] | None:
    if not (pair := paired_locations(query)) or pair.report:
        return None
    left, right = _action(pair.first, terms), _action(pair.second, terms)
    if not left or not right or not (left.words - right.words and right.words - left.words):
        return None
    return left, right


def can_locate(catalog: FileCatalog, query: str, terms: _Terms) -> bool:
    if not catalog._links or not (actions := _actions(query, terms)):
        return False
    left, right = actions
    return any(
        owner.name == left.name
        and link.target.name == right.name
        and _locations(query, (owner.path, link.target.path))
        for (owner, link), _ in _candidates(catalog)
    )


class _Method(NamedTuple):
    operations: _Words
    identifiers: _Words
    compared: _Words
    named: _Words


class Site(NamedTuple):
    source: _Construction
    caller: _Method
    methods: tuple[_Method, ...]


class _Scope(NamedTuple):
    guards: frozenset[str]
    redirected: frozenset[str]


def _scope(tree: ast.Module) -> _Scope:
    guards = {"TYPE_CHECKING"}
    redirected: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.alias) and node.name == "TYPE_CHECKING" and node.asname:
            guards.add(node.asname)
        elif isinstance(node, ast.Global):
            # Even a nested class body can replace an imported name.
            redirected.update(node.names)
    return _Scope(frozenset(guards), frozenset(redirected))


def _method(
    fn: ast.FunctionDef, terms: _Terms, guards: frozenset[str], target: str = ""
) -> _Method | None:
    """Match the verb separately so opposite operations on the same objects cannot agree."""
    pending: list[ast.AST] = list(fn.body)
    identifiers: set[str] = set()
    operations: set[str] = {fn.name}
    compared: set[str] = set()
    called = False
    while pending:
        node = pending.pop()
        if sys.version_info >= (3, 12) and isinstance(node, ast.TypeAlias):
            continue
        if isinstance(node, ast.AnnAssign):
            # Local annotations do not execute, even if they contain calls.
            if node.value is not None:
                pending.append(node.value)
            continue
        if isinstance(node, (ast.If, ast.IfExp, ast.While)) and isinstance(node.test, ast.Constant):
            return None
        if isinstance(node, ast.BoolOp) and any(
            isinstance(v, ast.Constant) for v in node.values[:-1]
        ):
            return None
        if isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return None
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id == target:
                    called = True
                else:
                    operations.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                operations.add(node.func.attr)
        if isinstance(node, ast.If):
            operations.update(("check", "decide"))
            for test in ast.walk(node.test):
                if isinstance(test, ast.Compare):
                    for operand in (test.left, *test.comparators):
                        if isinstance(operand, ast.Attribute):
                            compared.add(operand.attr)
                        elif isinstance(operand, ast.Name):
                            compared.add(operand.id)
        if isinstance(node, ast.Name) and node.id != target and isinstance(node.ctx, ast.Load):
            identifiers.add(node.id)
        if isinstance(node, ast.Attribute):
            identifiers.add(node.attr)
        pending.extend(ast.iter_child_nodes(node))
    if (target and not called) or not guards.isdisjoint(identifiers):
        return None
    verbs = {word for name in operations if (word := next(terms(name), b""))}
    if any(name.lstrip("_").partition("_")[0] == "merge" for name in operations):
        verbs.update(terms("combine"))
    return _Method(
        frozenset(verbs),
        frozenset(term for word in identifiers for term in terms(word)),
        # Only a single-term name can stand for one filter. Two filters
        # need two different operands even when a field mentions both.
        frozenset(parts[0] for word in compared if len(parts := tuple(terms(word))) == 1),
        frozenset(terms(fn.name)),
    )


def _direct_import(tree: ast.Module, link: Link, sources: Mapping[str, str]) -> bool:
    name = link.target.name
    module = link.target.path[:-3].replace("/", ".")
    package = link.caller.path[:-3].replace("/", ".").rpartition(".")[0]
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not any(a.name == name and not a.asname for a in node.names):
            continue
        if node.level:
            return node.level == 1 and module == package + "." + node.module
        # Either the repository or its source directory can be the import root.
        root = node.module.partition(".")[0]
        if module == node.module:
            other = "src/" + root
        elif module == "src." + node.module:
            other = root
        else:
            return False
        return other + ".py" not in sources and not any(p.startswith(other + "/") for p in sources)
    return False


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module], terms: _Terms
) -> tuple[Site, ...]:
    if not sources or not catalog._links:
        return ()
    candidates = _candidates(catalog)
    paths = {d.path for (owner, link), _ in candidates for d in (owner, link.target)}
    for path in paths:
        if path not in trees:
            try:
                trees[path] = ast.parse(sources[path])
            except (SyntaxError, ValueError, OverflowError, RecursionError):
                return ()
    # Methods on one class share a namespace. Discard all syntax and
    # binding counts when this checkout has been indexed.
    bindings = cache(_bindings)
    scope = cache(_scope)
    found = []
    methods: dict[_Declaration, tuple[_Method, ...]] = {}
    for site, rows in candidates:
        owner, link = site
        target = link.target
        tree = trees[owner.path]
        member = _member(tree, owner, link.caller, bindings=bindings)
        here, there = bindings(tree), bindings(trees[target.path])
        origin, destination = scope(tree), scope(trees[target.path])
        if (
            not member
            or not origin.redirected.isdisjoint((owner.name, target.name, link.caller.name))
            or target.name in destination.redirected
            or here[owner.name] != 1
            or here[target.name] != 1
            or here["*"]
            or there[target.name] != 1
            or there["*"]
            or not _direct_import(tree, link, sources)
        ):
            continue
        cls, fn = member
        if sys.version_info >= (3, 12) and any(
            getattr(p, "name", None) == target.name for p in (*cls.type_params, *fn.type_params)
        ):
            continue
        if bindings(fn)[target.name]:
            continue
        caller = _method(fn, terms, origin.guards, target.name)
        if not caller:
            continue
        if target not in methods:
            methods[target] = tuple(
                method
                for row in rows
                if row.name not in destination.redirected
                and (body := _member(trees[target.path], target, row, bindings=bindings))
                and (method := _method(body[1], terms, destination.guards))
            )
        found.append(Site(site, caller, methods[target]))
    return tuple(found)


def paths(query: str, evidence: tuple[Site, ...], terms: _Terms) -> tuple[str, ...]:
    if not (actions := _actions(query, terms)):
        return ()
    left, right = actions

    def supports(action: _Action, other: _Action, code: _Method) -> bool:
        hits = action.words & code.identifiers
        return (
            action.verb in code.operations
            and len(hits | action.filters) >= 2
            and bool(hits - other.words - other.filters - action.filters)
            and action.filters <= code.compared
            and action.words <= hits | code.named
        )

    for site in evidence:
        owner, link = site.source
        if (
            owner.name == left.name
            and link.target.name == right.name
            and supports(left, right, site.caller)
            and any(supports(right, left, code) for code in site.methods)
        ):
            return _locations(query, (owner.path, link.target.path))
    return ()
