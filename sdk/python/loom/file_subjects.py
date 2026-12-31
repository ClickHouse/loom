"""Find two named Python classes when the first operation constructs the second."""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Callable, Collection, Iterator, Mapping
from functools import cache
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import paired_locations
from loom.file_links import Link
from loom.file_selection import _OTHER_INTENT, _locations
from loom.file_validators import _attr, _bindings, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_STEP = re.compile(
    r"(?i:where) (does )?(?:the ([A-Z][A-Za-z]+) ([a-z]+)|([A-Z][A-Za-z]+)) ([a-z ]+)"
)
_TYPES = {"dictionary": "dict", "integer": "int", "boolean": "bool", "string": "str"}
_COLLECTIONS = frozenset({"dict", "list", "tuple", "str", "set"})
_GRAMMAR = frozenset(
    "a an the and for from in at on of with its own those these one both into".split()
)
_GUARD_SYNTAX = _GRAMMAR.union(
    "intact together under when while before after by collecting combining".split()
)
_OTHER = re.compile(
    r"\b(?:not|never|cannot|no|neither|nor|unless|or|only|also|but|then|instead|without|"
    r"where|which|what|who|why|how|show|find|locate|caller|callee|plus|alongside|"
    r"including|as|(?:along|together) with|in addition to|except|excluding|else|followed|"
    r"that|it|they|he|she|we|you|since|because|once|until|if|whenever|whether|although|"
    r"assuming|provided|given|despite|during|upon|to)\b"
)


class _Guard(NamedTuple):
    operation: str
    value: bytes
    operand: bytes


def _operand(name: str) -> bytes:
    # Stemming can make the key and value indistinguishable or drop a digit.
    return sha256(name.replace(" ", "_").encode()).digest()


class _Action(NamedTuple):
    name: str
    verb: bytes | _Guard
    words: _Words
    filters: _Words
    base: bytes = b""


def _guarded(name: str, base: str, verb: str, rest: str, terms: _Terms) -> _Action | None:
    # Bind each operand separately. Swapping a key and its value changes the request.
    if verb == "decide":
        wrap = re.fullmatch(
            r"whether to wrap ([a-z]+(?: [a-z]+)?) under (?:an? |the )?([a-z]+(?: [a-z]+)?)",
            rest,
        )
        if not wrap or base:
            return None
        action = "wrap"
        value, operand = wrap.groups()
        if value == operand:
            return None
    else:
        keep = re.fullmatch(
            r"(?:a|an|the) ([a-z]+) of ([a-z]+)( together| intact)?"
            r"( (?:when|while) (?:collecting|combining) (?:exceptions|failures|errors))?",
            rest,
        )
        if not keep or not (keep[3] or keep[4]):
            return None
        action = "collect" if keep[4] else "keep"
        value, operand = _TYPES.get(keep[1], keep[1]), keep[2]
        if value not in _COLLECTIONS:
            return None
    # An optional article or modifier can otherwise fill a missing operand.
    if _OTHER.search(f"{base} {value} {operand}") or any(
        _GUARD_SYNTAX.issuperset(part.split()) for part in (value, operand)
    ):
        return None
    guard = _Guard(action, _operand(value), _operand(operand))
    words = frozenset(terms(value + " " + operand)).difference(terms(name + " " + base))
    if len(words) < 2:
        return None
    return _Action(name, guard, words, frozenset(), sha256(base.encode()).digest() if base else b"")


def _action(step: str, terms: _Terms) -> _Action | None:
    match = _STEP.fullmatch(step)
    if not match or "  " in step or _OTHER_INTENT.search(step):
        return None
    auxiliary, qualified, base, bare, operation = match.groups()
    name = qualified or bare
    first, _, rest = operation.partition(" ")
    if not rest or first in ("is", "was", "gets", "has") or not (auxiliary or first.endswith("s")):
        return None
    # A rejected guard must not turn "intact" or "together" into an operand.
    root = first.removesuffix("s")
    if (root == "decide" and rest.startswith("whether ")) or (
        root in ("keep", "retain", "preserve")
        and re.search(r"\b(?:together|intact|(?:when|while) (?:collecting|combining))\b", rest)
    ):
        return _guarded(name, base or "", root, rest, terms)
    if base or _OTHER.search(operation):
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
    rest = " ".join(_TYPES.get(word, word) for word in rest.split())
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


def _candidates(
    catalog: FileCatalog, keep: Callable[[Link], bool] | None = None
) -> list[tuple[_Construction, list[_Declaration]]]:
    """Use the same limits before asking for source and before parsing it."""
    constructions = [s for s in _constructions(catalog) if keep is None or keep(s.link)]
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
    # Only the caller collects. Only the constructed class can wrap a value.
    if isinstance(left.verb, _Guard) and left.verb.operation == "wrap":
        return None
    if isinstance(right.verb, _Guard) and right.verb.operation != "wrap":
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
    operations: frozenset[bytes | _Guard]
    identifiers: _Words
    compared: _Words
    named: _Words


class Site(NamedTuple):
    source: _Construction
    caller: _Method
    methods: tuple[_Method, ...]
    base: bytes


class _Scope(NamedTuple):
    guards: frozenset[str]
    redirected: frozenset[str]


def _scope(tree: ast.Module | ast.ClassDef) -> _Scope:
    guards = {"TYPE_CHECKING"}
    redirected: set[str] = set()
    # Imports and global declarations are statements. Visit nested
    # suites, including handlers and match cases, without walking expressions.
    pending: list[ast.stmt | ast.ExceptHandler | ast.match_case] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(tree, ast.ClassDef) and isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            # A nested global declaration cannot redirect a class member.
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "TYPE_CHECKING" and alias.asname:
                    guards.add(alias.asname)
        elif isinstance(node, ast.Global):
            # Even a nested class body can replace an imported name.
            redirected.update(node.names)
        else:
            for field in ("body", "orelse", "finalbody", "handlers", "cases"):
                pending.extend(getattr(node, field, ()))
    return _Scope(frozenset(guards), frozenset(redirected))


def _after_setup(fn: ast.FunctionDef) -> tuple[set[str], list[ast.stmt]]:
    """Only simple local initialization can precede the guarded decision."""
    lists: set[str] = set()
    for i, stmt in enumerate(fn.body):
        match stmt:
            case ast.Expr(ast.Constant(str())) | ast.Pass():
                continue
            case ast.Assign([ast.Name(name)], value) | ast.AnnAssign(ast.Name(name), _, value) if (
                name != "self"
            ):
                match value:
                    case ast.List([]):
                        lists.add(name)
                        continue
                    case ast.Dict([], []) | ast.Constant() | ast.Name():
                        continue
        return lists, fn.body[i:]
    return lists, []


def _type_parameters(cls: ast.ClassDef, fn: ast.FunctionDef) -> set[str]:
    if sys.version_info >= (3, 12):
        return {getattr(p, "name", "") for p in (*cls.type_params, *fn.type_params)}
    return set()


def _tested_field(term: ast.expr, hidden: frozenset[str]) -> str:
    # A field inside a tuple or generator need not affect its truth value.
    match term:
        case ast.Compare(
            value, [ast.Eq() | ast.NotEq() | ast.Is() | ast.IsNot()], [ast.Constant() | ast.Name()]
        ):
            return _attr(value)
        case ast.Call(ast.Name("isinstance"), [value, ast.Name(kind)], []) if (
            kind in _COLLECTIONS and hidden.isdisjoint(("isinstance", kind))
        ):
            return _attr(value)
        case ast.UnaryOp(ast.Not(), value):
            return _attr(value)
    return _attr(term)


def _wrapped(
    member: tuple[ast.ClassDef, ast.FunctionDef], module: frozenset[str]
) -> tuple[_Guard, ...]:
    cls, fn = member
    _, steps = _after_setup(fn)
    match steps:
        case [ast.If(test, [yes], [no])] | [ast.If(test, [yes], []), no]:
            checks = test.values if isinstance(test, ast.BoolOp) else [test]
            local = _bindings(fn)
            hidden = module.union(local, _type_parameters(cls, fn))
            tested = {_tested_field(term, hidden) for term in checks}
            if not all(tested) or len(tested) != len(checks) or local["self"] != 1:
                return ()
            for plain, wrapped in ((yes, no), (no, yes)):
                match plain, wrapped:
                    case ast.Return(v), ast.Return(ast.Dict([key], [value])) if v and key:
                        item, field = _attr(v), _attr(key)
                        if (
                            item
                            and field
                            and item != field
                            and _attr(value) == item
                            and tested <= {item, field}
                        ):
                            return (_Guard("wrap", _operand(item), _operand(field)),)
    return ()


def _collection(node: ast.If) -> tuple[str, str, str] | None:
    # The condition and both branches must all use the same value.
    match node:
        case ast.If(
            ast.Call(
                ast.Name("isinstance"), [ast.Attribute(ast.Name(obj), attr), ast.Name(kind)], []
            ),
            [ast.Expr(ast.Call(ast.Attribute(ast.Name(dest), "append"), [single], []))],
            [ast.Expr(ast.Call(ast.Attribute(ast.Name(other), "extend"), [many], []))],
        ) if dest == other and obj != dest and kind in _COLLECTIONS:
            if all(
                isinstance(v, ast.Attribute) and _name(v.value) == obj and v.attr == attr
                for v in (single, many)
            ):
                return kind, dest, obj
    return None


def _consumer(stmt: ast.stmt, target: str, dest: str) -> set[ast.Name]:
    # The constructor can be unconditional or require a nonempty list.
    reads: set[ast.Name] = set()
    match stmt:
        case ast.If(ast.Name() as test, [then], []) if test.id == dest:
            reads.add(test)
            stmt = then
    match stmt:
        case ast.Return(call) | ast.Raise(call) | ast.Assign(_, call) | ast.AnnAssign(_, _, call):
            if (
                isinstance(call, ast.Call)
                and _name(call.func) == target
                and not any(isinstance(arg, ast.Starred) for arg in call.args)
                and len({k.arg for k in call.keywords}) == len(call.keywords)
            ):
                for arg in (*call.args, *(k.value for k in call.keywords if k.arg is not None)):
                    if isinstance(arg, ast.Name) and arg.id == dest:
                        return reads | {arg}
    return set()


def _kept(
    fn: ast.FunctionDef, target: str, bound: Mapping[str, int], shadowed: set[str]
) -> Iterator[_Guard]:
    lists, steps = _after_setup(fn)
    if not lists or len(steps) < 2 or bound["self"] != 1 or "isinstance" in shadowed:
        return
    step, following = steps[:2]
    match step:
        case ast.For(_, ast.Attribute(ast.Name("self")), [only], []):
            step = only
        case ast.For(_, ast.Name(source), [only], []):
            # A local initializer can leave the loop with nothing to visit.
            if bound[source] != 1 or not any(
                isinstance(a, ast.arg) and a.arg == source for a in ast.iter_child_nodes(fn.args)
            ):
                return
            step = only
    caught = ""
    if isinstance(step, ast.Try):
        # An earlier handler could catch the exception before this decision.
        if not step.handlers or step.orelse or step.finalbody:
            return
        handler = step.handlers[0]
        if (
            _name(handler.type) != target
            or not handler.name
            or bound[handler.name] != 1
            or not all(
                isinstance(s, (ast.Expr, ast.Assign, ast.AnnAssign))
                and isinstance(s.value, ast.Call)
                for s in (*step.body, *handler.body[:-1])
            )
        ):
            return
        caught = handler.name
        step = handler.body[-1]
    if not isinstance(step, ast.If) or not (proof := _collection(step)):
        return
    kind, dest, obj = proof
    if kind in shadowed or dest not in lists or bound[dest] != 1:
        return
    consumer = _consumer(following, target, dest)
    if not consumer:
        return
    # Every other use can alias or mutate the list, including a slice write.
    permitted = set(ast.walk(step)) | consumer
    for node in ast.walk(fn):
        if isinstance(node, (ast.Global, ast.Nonlocal)) and dest in node.names:
            return
        if (
            isinstance(node, ast.Name)
            and node.id == dest
            and isinstance(node.ctx, ast.Load)
            and node not in permitted
        ):
            return
    guard = _Guard("keep", _operand(kind), _operand(dest))
    yield guard
    if caught == obj:
        yield guard._replace(operation="collect")


def _base(cls: ast.ClassDef, catalog: FileCatalog) -> bytes:
    if len(cls.bases) != 1 or not isinstance(cls.bases[0], ast.Name):
        return b""
    base = cls.bases[0].id.lower()
    compound = {cls.name.lower() + base, base + cls.name.lower()}
    if any(name.replace("_", "").lower() in compound for name in catalog._owners):
        return b""
    return sha256(base.encode()).digest()


def _method(
    fn: ast.FunctionDef,
    terms: _Terms,
    guards: frozenset[str],
    target: str = "",
    facts: tuple[_Guard, ...] = (),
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
    verbs: set[bytes | _Guard] = {word for name in operations if (word := next(terms(name), b""))}
    if any(name.lstrip("_").partition("_")[0] == "merge" for name in operations):
        verbs.update(terms("combine"))
    verbs.update(facts)
    return _Method(
        frozenset(verbs),
        frozenset(term for word in identifiers for term in terms(word)),
        # Only a single-term name can stand for one filter. Two filters
        # need two different operands even when a field mentions both.
        frozenset(parts[0] for word in compared if len(parts := tuple(terms(word))) == 1),
        frozenset(terms(fn.name)),
    )


def _direct_import(tree: ast.Module, link: Link, sources: Mapping[str, str]) -> bool:
    return named_import(tree, link.caller.path, link.target.path, link.target.name, sources.keys())


def named_import(
    tree: ast.Module,
    caller: str,
    target: str,
    name: str,
    sources: Collection[str],
    *,
    alias: str | None = None,
) -> bool:
    """Check a direct import and its local spelling against possible source roots."""
    # A package at the same path wins over its sibling .py file.
    if target[:-3] + "/__init__.py" in sources:
        return False
    module = target[:-3].replace("/", ".")
    package = caller[:-3].replace("/", ".").rpartition(".")[0]
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not any(a.name == name and a.asname == alias for a in node.names):
            continue
        if node.level:
            return node.level == 1 and module == package + "." + node.module
        return absolute_import(module, node.module, sources)
    return False


def absolute_import(module: str, name: str, sources: Collection[str]) -> bool:
    """Either the repository or its source directory can be the import root."""
    root = name.partition(".")[0]
    if module == name:
        other = "src/" + root
    elif module == "src." + name:
        other = root
    else:
        return False
    return other + ".py" not in sources and not any(p.startswith(other + "/") for p in sources)


class Constructor(NamedTuple):
    source: _Construction
    cls: ast.ClassDef
    fn: ast.FunctionDef
    bound: Mapping[str, int]
    hidden: set[str]
    guards: frozenset[str]
    module: frozenset[str]
    destination: _Scope
    members: tuple[tuple[ast.ClassDef, ast.FunctionDef], ...]


def constructors(
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    candidates: list[tuple[_Construction, list[_Declaration]]],
    *,
    allow_property: bool = False,
) -> Iterator[Constructor]:
    """Check a call's owners, import and declaration spans while the trees are available."""
    paths = {d.path for (owner, link), _ in candidates for d in (owner, link.target)}
    for path in paths:
        if path not in trees:
            try:
                trees[path] = ast.parse(sources[path])
            except (SyntaxError, ValueError, OverflowError, RecursionError):
                return
    # Methods on one class share a namespace. Discard all syntax and
    # binding counts when this checkout has been indexed.
    bindings = cache(_bindings)
    scope = cache(_scope)
    members: dict[_Declaration, tuple[tuple[ast.ClassDef, ast.FunctionDef], ...]] = {}
    for site, rows in candidates:
        owner, link = site
        target = link.target
        tree = trees[owner.path]
        here, there = bindings(tree), bindings(trees[target.path])
        origin, destination = scope(tree), scope(trees[target.path])
        member = _member(
            tree,
            owner,
            link.caller,
            bindings=bindings,
            allow_property=allow_property
            and not here["property"]
            and "property" not in origin.redirected,
        )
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
        hidden = bindings(fn).keys() | origin.redirected | _type_parameters(cls, fn)
        if target.name in hidden:
            continue
        if target not in members:
            members[target] = tuple(
                body
                for row in rows
                if row.name not in destination.redirected
                and (body := _member(trees[target.path], target, row, bindings=bindings))
            )
        yield Constructor(
            site,
            cls,
            fn,
            bindings(fn),
            hidden | here.keys(),
            origin.guards,
            frozenset(there) | destination.redirected,
            destination,
            members[target],
        )


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module], terms: _Terms
) -> tuple[Site, ...]:
    if not sources or not catalog._links:
        return ()
    found = []
    methods: dict[_Declaration, tuple[_Method, ...]] = {}
    for check in constructors(sources, trees, _candidates(catalog)):
        target = check.source.link.target
        kept = tuple(_kept(check.fn, target.name, check.bound, check.hidden))
        caller = _method(check.fn, terms, check.guards, target.name, kept)
        if not caller:
            continue
        if target not in methods:
            module = check.module & (_COLLECTIONS | {"isinstance"})
            methods[target] = tuple(
                method
                for body in check.members
                if (
                    method := _method(
                        body[1], terms, check.destination.guards, facts=_wrapped(body, module)
                    )
                )
            )
        found.append(
            Site(check.source, caller, methods[target], _base(check.cls, catalog) if kept else b"")
        )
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
            and (not left.base or left.base == site.base)
            and supports(left, right, site.caller)
            and any(supports(right, left, code) for code in site.methods)
        ):
            return _locations(query, (owner.path, link.target.path))
    return ()
