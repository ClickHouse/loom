"""Find the Python generator that forwards its input when a setting is absent."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import location_request
from loom.file_keyed_records import private, replacements
from loom.file_lookups import _body, _function, _params
from loom.file_selection import _OTHER_INTENT, _ordered_anchors, _separate_request
from loom.file_subjects import _direct_import, _module_path, _scope
from loom.file_validators import _bindings, _digest

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog
    from loom.file_links import Link

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_ABSENT = re.compile(
    r"\b(?:when|if) (?:the )?([a-z]+) (?:is|was) (?:unset|missing|absent|unknown|unspecified|none)$"
)
_FORWARD = re.compile(
    r"where does (?:the )?([a-z]{3,}er) (?:(?:decide|choose) to )?"
    r"(pass|yield|forward|return) (?:the )?(original |raw |unmodified )?([a-z]+)"
    r"( through| unchanged| unmodified)?"
)
_ENABLED = re.compile(
    r"(?:i|we) (?:enabled|selected|requested|turned on) (?:the )?([a-z]+(?: [a-z]+){0,2}?)"
    r"(?: (?:for|on|during) (?:an? |the )?([a-z]+(?: [a-z]+)?))?"
    r"(?:,? (?:but|yet) (?:(?:i|we) )?(?:still )?(?:got|received|saw) ([a-z]+))?"
)


class Site(NamedTuple):
    path: str
    role: bytes
    field: bytes
    items: bytes
    flag: _Words
    context: _Words
    observed: _Words


class Request(NamedTuple):
    role: str
    field: bytes
    items: bytes
    flag: _Words
    context: _Words
    observed: bytes

    def helper(self, name: str) -> bool:
        return any(_role(w) == self.role for w in name.split("_"))

    def candidate(self, link: Link) -> bool:
        return _eligible(link) and self.helper(link.target.name)

    def paths(self, sites: tuple[Site, ...]) -> tuple[str, ...] | None:
        role = _digest(self.role)
        if not any(
            s.role == role and s.items == self.items and s.field == self.field for s in sites
        ):
            return None
        # Partial overlap can signal an alternative. Only a single site that
        # explains the whole context can support a suggestion.
        candidates = [
            s
            for s in sites
            if s.role == role
            and s.field == self.field
            and s.items == self.items
            and (not self.flag or self.flag == s.flag)
            and (not self.context or not self.context.isdisjoint(s.context))
            and (not self.observed or self.observed in s.observed)
        ]
        paths = {s.path for s in candidates}
        if len(paths) == 1 and any(self.context <= s.context for s in candidates):
            return tuple(paths)
        return ()


def _eligible(link: Link) -> bool:
    return (
        link.kind == "calls"
        and link.target.kind == "function"
        and link.caller.kind in ("function", "method")
        and link.caller.qualified.count("::") == 2
    )


def _role(verb: str) -> str:
    return verb.removesuffix("e") + "er"


def request(query: str, terms: _Terms) -> Request | None:
    """The missing setting can be part of either the report or the question."""
    if (
        len(query) > 256
        or "where does" not in query.lower()
        or not (part := location_request(query))
    ):
        return None
    report, action = part.report.lower(), part.action.lower()
    if missing := _ABSENT.search(action):
        action = action[: missing.start()].rstrip()
    elif missing := _ABSENT.search(report):
        report = report[: missing.start()].rstrip()
    else:
        return None
    move = _FORWARD.fullmatch(action)
    if (
        not move
        or not (move[3] or move[5])
        or (move[5] == " through" and move[2] != "pass")
        or _OTHER_INTENT.search(query)
        or _ordered_anchors(query)
        or _separate_request(query)
    ):
        return None
    flag = context = frozenset[bytes]()
    observed = b""
    if report:
        setup = _ENABLED.fullmatch(report)
        if not setup or re.search(r"\b(?:and|or|not|only|never|also|then|instead|no)\b", report):
            return None
        flag = frozenset(terms(setup[1]))
        context = frozenset(terms(setup[2] or ""))
        if len(flag) != len(setup[1].split()) or (setup[2] and not context):
            return None
        if setup[3]:
            observed = _digest(setup[3])
    return Request(move[1], _digest(missing[1]), _digest(move[4]), flag, context, observed)


class _Guard(NamedTuple):
    field: str
    operation: str
    observed: bytes


def _guard(fn: ast.FunctionDef) -> _Guard | None:
    """The other branch must transform elements of the same argument."""
    match _body(fn):
        case [
            ast.If(
                ast.Compare(
                    ast.Attribute(ast.Name(owner), field), [ast.Is()], [ast.Constant(None)]
                ),
                [ast.Expr(ast.YieldFrom(ast.Name(data))), ast.Return(None)],
                [],
            ),
            ast.Assign([ast.Name(receiver)], ast.Call() as factory),
            ast.For(ast.Name(item), ast.Name(sequence), steps, []),
            *tail,
        ] if (
            _params(fn) == (data, owner)
            and data == sequence
            and len({owner, data, receiver, item}) == 4
        ):
            pass
        case _:
            return None
    # A factory can return the constructor for this setting.
    config = factory.func if isinstance(factory.func, ast.Call) else factory
    match config.args:
        case [ast.Attribute(ast.Name(obj), attr)] if (obj, attr) == (owner, field):
            pass
        case _:
            return None
    match steps:
        case [ast.Expr(ast.Yield(ast.Call() as transform))]:
            pass
        case [
            ast.Assign([ast.Name(result)], ast.Call() as transform),
            ast.If(ast.Name(test), [ast.Expr(ast.Yield(ast.Name(output)))], []),
        ] if result == test == output and result not in {receiver, data, item, owner}:
            pass
        case _:
            return None
    match transform:
        case ast.Call(ast.Attribute(ast.Name(actor), verb), [ast.Name(arg)], []) if (
            actor == receiver and arg == item and verb in fn.name.split("_")
        ):
            pass
        case _:
            return None
    # Only a direct final call on the same receiver can corroborate
    # the reported input type after the loop.
    observed = b""
    match tail:
        case [ast.Assign(_, finish) | ast.Expr(ast.Yield(finish)), *_]:
            match finish:
                case ast.Call(ast.Attribute(ast.Name(obj), op), [ast.Constant(value)]) if (
                    obj == receiver and op == verb
                ):
                    observed = _digest(type(value).__name__)
    return _Guard(field, verb, observed)


def _caller(fn: ast.FunctionDef, helper: str, missing: str) -> tuple[str, str, bool] | None:
    """A nested generator may supply the input. Only the outer method can return it."""
    match _body(fn):
        case [
            *setup,
            ast.If(
                ast.Name(flag),
                [
                    ast.Assign(
                        [ast.Name(result)],
                        ast.Call(ast.Name(name), [ast.Name(data), ast.Name("self")], []),
                    )
                ],
                [],
            ),
            ast.Return(ast.Name(output)),
        ] if name == helper and result == output == data:
            pass
        case _:
            return None
    args = _params(fn)
    writes = _bindings(fn, namespace_only=True)
    if (
        len(setup) > 64
        or args[:1] != ("self",)
        or flag not in args[1:]
        or len({data, flag, helper, "self"}) != 4
        or writes[helper]
        or writes["self"] != 1
        or writes[flag] != 1
        or writes[data] != 2
        or any(map(private, (helper, *writes)))
    ):
        return None
    available = set(args)
    assigned: dict[str, ast.expr] = {}
    producers: dict[str, ast.FunctionDef] = {}
    guards: list[ast.If] = []
    for stmt in setup:
        if isinstance(stmt, ast.FunctionDef):
            if stmt.decorator_list or stmt.args.defaults or stmt.args.kw_defaults:
                return None
            if writes[stmt.name] == 1:
                producers[stmt.name] = stmt
                available.add(stmt.name)
            continue
        if any(
            isinstance(n, (ast.Yield, ast.YieldFrom, ast.NamedExpr))
            or (
                isinstance(n, ast.Name)
                and (
                    n.id == helper
                    or (isinstance(n.ctx, ast.Load) and writes[n.id] and n.id not in available)
                )
            )
            for n in ast.walk(stmt)
        ):
            return None
        match stmt:
            case ast.Assign([ast.Name(name)], value) if name == data or writes[name] == 1:
                available.add(name)
                assigned[name] = value
            case ast.If():
                guards.append(stmt)
            case _:
                return None
    # A generator reads its closure on iteration. A captured condition
    # can be assigned after the generator is created.
    choices = assigned.copy()
    switches = _switches(assigned, producers, guards) if guards else set()
    if not all(_allows(g, flag, missing, choices, switches) for g in guards):
        return None
    if data in args:
        return data, flag, False
    if data not in assigned:
        return None
    supplied = False
    for source, branch in _inputs(assigned[data], assigned, flag, missing, choices):
        if isinstance(source, ast.Name) and source.id not in args[1:]:
            continue
        supplied = True
        match source:
            case ast.Call(ast.Name(producer), [], []) if producer in producers:
                if _reads_stream(producers[producer], flag, missing, branch):
                    return data, flag, True
    return (data, flag, False) if supplied else None


def _switches(
    assigned: dict[str, ast.expr], producers: dict[str, ast.FunctionDef], guards: list[ast.If]
) -> set[str]:
    """Find inputs shared by two guards or used to choose the stream."""
    pending = [
        node.test
        for root in (*assigned.values(), *producers.values())
        for node in ast.walk(root)
        if isinstance(node, (ast.If, ast.IfExp))
    ]
    switches = _dependencies(pending, assigned)
    seen: set[str] = set()
    for root in guards:
        for check in ast.walk(root):
            if isinstance(check, ast.If):
                names = _dependencies([check.test], assigned)
                switches.update(seen & names)
                seen.update(names)
    return switches


def _dependencies(pending: list[ast.expr], assigned: dict[str, ast.expr]) -> set[str]:
    """Count a variable once per condition, including references through aliases."""
    names: set[str] = set()
    while pending:
        for item in ast.walk(pending.pop()):
            if isinstance(item, ast.Name) and item.id not in names:
                names.add(item.id)
                if item.id in assigned:
                    pending.append(assigned[item.id])
    return names - {"self"}


def _allows(
    check: ast.If, flag: str, missing: str, choices: dict[str, ast.expr], switches: set[str]
) -> bool:
    """The input must survive every validation guard on the way to the call."""
    while True:
        if (
            len(check.body) != 1
            or not isinstance(check.body[0], ast.Raise)
            or False not in _arms(check.test, flag, missing, choices, switches=switches)
        ):
            return False
        _assume(check.test, False, flag, choices)
        if not check.orelse:
            return True
        if len(check.orelse) != 1 or not isinstance(check.orelse[0], ast.If):
            return False
        check = check.orelse[0]


def _assume(node: ast.expr, value: bool, flag: str, choices: dict[str, ast.expr]) -> None:
    # A local keeps its value across the call. A later attribute
    # lookup on the same object can produce a different value.
    test: ast.expr | None = node
    while test:
        match test:
            case ast.UnaryOp(ast.Not(), operand):
                test = operand
                value = not value
            case ast.Name(name) if name != flag:
                test = choices.get(name)
                choices[name] = ast.Constant(value)
            case _:
                break


def _branches(
    test: ast.expr, flag: str, missing: str, choices: dict[str, ast.expr]
) -> Iterator[tuple[bool, dict[str, ast.expr]]]:
    for arm in _arms(test, flag, missing, choices):
        branch = choices.copy()
        _assume(test, arm, flag, branch)
        yield arm, branch


def _alias(node: ast.expr, assigned: Mapping[str, ast.expr]) -> ast.expr:
    # Bound chains in untrusted source, including cycles. An unresolved
    # local cannot justify either arm of a conditional.
    for _ in range(8):
        if not isinstance(node, ast.Name) or node.id not in assigned:
            break
        node = assigned[node.id]
    return node


def _arms(
    test: ast.expr,
    flag: str,
    missing: str,
    assigned: Mapping[str, ast.expr],
    *,
    switches: set[str] | None = None,
) -> tuple[bool, ...]:
    """Which sides of a choice can supply the input when the caller flag is set?"""
    test = _alias(test, assigned)
    positive = True
    for _ in range(8):
        if not isinstance(test, ast.UnaryOp) or not isinstance(test.op, ast.Not):
            break
        positive = not positive
        test = _alias(test.operand, assigned)
    else:
        return ()
    match test:
        case ast.Name(name) if name == flag:
            return (positive,)
        case ast.Attribute(ast.Name("self"), field) if field == missing:
            return (not positive,)
        case ast.Compare(left, [op], [ast.Constant(None)]) if isinstance(op, (ast.Is, ast.IsNot)):
            match _alias(left, assigned):
                case ast.Attribute(ast.Name("self"), field):
                    if field == missing:
                        return (positive == isinstance(op, ast.Is),)
                    if isinstance(left, ast.Attribute):
                        return (True, False)
            # A local's truth value cannot establish its identity.
            return ()
        case ast.Constant(value):
            return (positive == bool(value),)
        case ast.Name(name) if name not in assigned and name != "self":
            return (True, False)
        case ast.Attribute(ast.Name("self"), _):
            return (True, False)
        case ast.Call(
            ast.Name("hasattr"), [ast.Attribute(ast.Name("self"), field), ast.Constant(str())], []
        ) if field != missing:
            return (True, False)
        case ast.BoolOp(ast.And(), [first, *_]) if switches is not None and positive:
            # An independent first test can skip the rest of a validation
            # guard. Do not infer a value for the remaining operands.
            if any(
                (isinstance(n, ast.Name) and (n.id == flag or n.id in assigned))
                or (isinstance(n, ast.Attribute) and n.attr == missing)
                for n in ast.walk(test)
            ):
                return ()
            match first:
                case ast.Attribute(ast.Name("self"), _):
                    return (True, False)
                case ast.Compare(ast.Name(name), [ast.IsNot()], [ast.Constant(None)]) if (
                    name != "self" and name not in switches
                ):
                    return (True, False)
    # In particular, a captured call result can be a generator, which
    # is always truthy. Do not use it as an unconstrained condition.
    return ()


def _reads_stream(
    fn: ast.FunctionDef, flag: str, missing: str, assigned: dict[str, ast.expr]
) -> bool:
    """Only count a yield from the producer on a path consistent with the call."""
    bound = _bindings(fn, namespace_only=True)
    if bound[flag] or bound["self"] or fn.args.args or fn.args.posonlyargs or fn.args.kwonlyargs:
        return False
    pending = [(fn.body, assigned)]
    while pending:
        statements, choices = pending.pop()
        for stmt in statements:
            match stmt:
                case ast.Expr(
                    ast.YieldFrom(
                        ast.Call(
                            ast.Attribute(ast.Attribute(ast.Name("self"), _), "read" | "stream")
                        )
                    )
                ):
                    return True
                case ast.If():
                    # A producer local can shadow a captured condition.
                    if any(isinstance(n, ast.Name) and bound[n.id] for n in ast.walk(stmt.test)):
                        break
                    pending.extend(
                        (stmt.body if arm else stmt.orelse, branch)
                        for arm, branch in _branches(stmt.test, flag, missing, choices)
                    )
                    break
                case ast.Try():
                    pending.append((stmt.body, choices))
                    break
                case ast.Return() | ast.Raise():
                    break
    return False


def _inputs(
    value: ast.expr,
    assigned: Mapping[str, ast.expr],
    flag: str,
    missing: str,
    choices: dict[str, ast.expr],
) -> Iterator[tuple[ast.expr, dict[str, ast.expr]]]:
    """Keep the selected arm's conditions when tracing a captured stream."""
    pending = [(value, choices)]
    # Aliases can bring several paths to the same expression with
    # different conditions. Bound the total work even for a branching DAG.
    for _ in range(128):
        if not pending:
            return
        expr, current = pending.pop()
        match expr:
            case ast.IfExp(test, yes, no):
                pending.extend(
                    (yes if arm else no, branch)
                    for arm, branch in _branches(test, flag, missing, current)
                )
            case ast.Name(name) if name in assigned:
                pending.append((assigned[name], current))
            case ast.Name(name) if name == flag:
                continue
            case ast.Attribute(ast.Name("self"), field) if field == missing:
                continue
            case ast.Name() | ast.Attribute() | ast.Call():
                yield expr, current


def _context(cls: str, fn: ast.FunctionDef, helper: str, download: bool, terms: _Terms) -> _Words:
    words = frozenset(terms(f"{cls} {fn.name} {helper}"))
    label = frozenset(terms("download"))
    # A name cannot substitute for a read on the selected path.
    if not download:
        return words - label
    if set(terms("response stream")) <= words:
        return words | label
    return words


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    terms: _Terms,
    local_calls: tuple[Link, ...] = (),
) -> tuple[Site, ...]:
    if not sources or not (catalog._links or local_calls):
        return ()
    paths = set(sources)
    generators = {p for p, src in sources.items() if "yield" in src}
    links = [
        link
        for link in catalog._links or local_calls
        if _eligible(link)
        and link.target.path in generators
        and catalog._owners.get(link.target.name) == (link.target,)
        and all(_module_path(d.path, paths) for d in (link.caller, link.target))
    ]
    files = {d.path for link in links for d in (link.caller, link.target)}
    if sum(len(sources[p]) for p in files) > 1024 * 1024:
        return ()
    try:
        for p in files:
            if p not in trees:
                trees[p] = ast.parse(sources[p])
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return ()
    bindings = cache(_bindings)
    scope = cache(_scope)
    changed = cache(replacements)
    guards = cache(_guard)

    @cache
    def function_at(path: str, name: str) -> ast.FunctionDef | None:
        return _function(catalog, trees[path], path, name)

    found = []
    for link in links:
        a, b = link.caller, link.target
        origin, target = trees[a.path], trees[b.path]
        helper = function_at(b.path, b.name)
        if not helper or not (guard := guards(helper)):
            continue
        _, cls, method = a.qualified.split("::")
        declaration = catalog._class_owner(cls)
        owner = next(
            (c for c in origin.body if isinstance(c, ast.ClassDef) and c.name == cls), None
        )
        if (
            not declaration
            or not owner
            or (owner.lineno, owner.end_lineno) != (declaration.start, declaration.end)
            or declaration.path != a.path
            or owner.decorator_list
            or a.qualified != declaration.qualified + "::" + a.name
            or bindings(owner)[method] != 1
            or bindings(origin)[cls] != 1
            or bindings(origin)[b.name] != 1
            or bindings(target)[b.name] != 1
            or bindings(origin)["*"]
            or bindings(target)["*"]
            or not scope(origin).redirected.isdisjoint((cls, method, b.name))
            or b.name in scope(target).redirected
            or (cls, method) in changed(origin)
        ):
            continue
        fn = next(
            (n for n in owner.body if isinstance(n, ast.FunctionDef) and n.name == method), None
        )
        if (
            not fn
            or (fn.lineno, fn.end_lineno) != (a.start, a.end)
            or any(getattr(n, "type_params", ()) for n in (owner, fn, helper))
            or not (call := _caller(fn, b.name, guard.field))
            or not _direct_import(origin, link, sources)
        ):
            continue
        data, flag, download = call
        if guard.operation not in flag.split("_"):
            continue
        found.append(
            Site(
                b.path,
                _digest(_role(guard.operation)),
                _digest(guard.field),
                _digest(data),
                frozenset(terms(flag)),
                _context(cls, fn, b.name, download, terms),
                frozenset((guard.observed, _digest(data))),
            )
        )
    return tuple(found)
