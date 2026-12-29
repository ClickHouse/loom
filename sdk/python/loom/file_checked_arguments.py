"""Follow an imported Python check to a type error or a saved callable."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from loom import file_bindings
from loom.file_flow_roles import module_import, package_names
from loom.file_intent import paired_locations
from loom.file_keyed_records import private, replacements
from loom.file_local_calls import probes
from loom.file_lookups import _assigned, _body, _function, _params
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors, _parts, _root
from loom.file_subjects import _direct_import, _module_path, _scope
from loom.file_validators import _attr, _bindings, _digest, _member, _name, _package

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link


_CHECK = (
    r"(?:(?:what|which) (?:test|check|predicate|helper|function) "
    r"(?:decides|determines|checks|verifies)|"
    r"(?:how|where) does (?:the )?(?:code|helper|function) (?:decide|determine|check|verify|tell)|"
    r"(?:how|where) is it (?:decided|determined|checked|verified))"
)
_CONSUMER = r"(?:where|how) does (?:the )?([a-z]+)"
_SEQUENCE = re.compile(
    rf"{_CHECK} (?:which (?:inputs|values|objects|arguments) (?:qualify|count) as sequences|"
    r"(?:whether|if) (?:an? |the )?(?:input|value|object|argument) "
    r"(?:is|counts as|qualifies as) a sequence)"
)
_REPORT = re.compile(
    rf"{_CONSUMER} (?:use|apply|rely on) (?:this|that|the) (?:check|result) "
    r"to (?:report|record|store|flag) (?:a |the )?(?:batch|bulk) type error"
)
_ACCEPTED = r"(?:a |the )?(?:list|tuple)"
_READING = r"(?:reading|processing|loading)"
_UNREAD = re.compile(rf" without {_READING} (?:even )?(?:one|a single [a-z]+)", re.I)
_BATCH = re.compile(
    r"(?:my|our|the|an?) (?:(?:batch|bulk) )?([a-z]+) "
    rf"(?:accepts {_ACCEPTED},? (?:but|yet) )?(?:rejects|fails (?:on|for|with)) "
    r"(?:an? |the )?(?:generator|iterator)(?: of [a-z]+)?"
    rf"(?: before {_READING} (?:the |a )?(?:first |single )?[a-z]+|{_UNREAD.pattern})?"
    rf"(?:,? (?:but|though|while|whereas) {_ACCEPTED} (?:works|succeeds))?"
)
_ATTRIBUTE = r"(?:an? |the )?(?:named )?(?:attribute|property)"
_CALLABLE = re.compile(
    rf"(?:(?:where|how) is {_ATTRIBUTE} (?:checked|tested|verified) for callability|"
    rf"{_CHECK} (?:whether|if|that) {_ATTRIBUTE} is callable)"
)
_STORE = re.compile(
    rf"{_CONSUMER} (?:keep|store|save|retain|cache) (?:that|the|this) "
    r"(?:checked|validated|verified) (?:callback|method|function|callable) "
    r"for (?:later )?([a-z]+)(?: later)?"
)
_CALLBACK = r"(?:my|our|the|an?) (?:named )?(?P<receiver>[a-z]+) (?:callback|method|attribute|hook)"
_INVALID = r"(?:an? |the )?(?:constant|number|string|integer|non-callable)"
_FIELD = r"(?:my|our|the|an?) (?:computed )?(?:(?P<direction>input|output) )?(?P<owner>[a-z]+)"
_SETUP = r"(?: (?:at|during) (?:setup|binding|initialization))?"
_CHANGED = re.compile(
    rf"(?:(?:changing|replacing|setting) )?{_CALLBACK}(?: (?:with|to) {_INVALID})? "
    rf"(?:broke|breaks|fails on) {_FIELD}{_SETUP}"
)
_FAILED = re.compile(
    rf"{_FIELD} (?:fails|failed|breaks|broke){_SETUP} after (?:i|we) "
    rf"(?:swapped|changed|replaced|set) {_CALLBACK} (?:for|with|to) {_INVALID}"
)


class Request(NamedTuple):
    check: str
    owner: bytes
    operation: bytes = b""
    receiver: bytes = b""


class Site(NamedTuple):
    link: Link
    fact: Request


def _actor(name: str) -> str:
    # A reader can be named for the operation it performs.
    if _root(name) in {"load", "import", _root("deserialize")}:
        return "loader"
    return name if name.endswith("er") else _root(name) + "er"


def request(query: str) -> Request | None:
    if len(query) > 256:
        return None
    lower = query.lower()
    if " and " not in lower or not ("sequence" in lower or "callab" in lower):
        return None
    if not (pair := paired_locations(query)):
        return None
    if _ordered_anchors(query) or _OTHER_INTENT.search(pair.report + " " + pair.second):
        return None
    first, second, report = pair.first.lower(), pair.second.lower(), pair.report.lower()
    # Only the complete predicate question can use "test" for a type check.
    if _SEQUENCE.fullmatch(first) and (error := _REPORT.fullmatch(second)):
        if report and (not (batch := _BATCH.fullmatch(report)) or _actor(batch[1]) != error[1]):
            return None
        return Request("sequence", _digest(error[1]))
    if _CALLABLE.fullmatch(first) and (store := _STORE.fullmatch(second)):
        owner, action = store.groups()
        receiver = b""
        if report:
            changed = _CHANGED.fullmatch(report) or _FAILED.fullmatch(report)
            if not changed or changed["owner"] != owner:
                return None
            direction = changed["direction"]
            if direction == "output" and action in {"deserialization", "decoding", "loading"}:
                return None
            if direction == "input" and action in {"serialization", "encoding", "dumping"}:
                return None
            receiver = _digest(changed["receiver"])
        return Request(
            "callable",
            _digest(_root(owner)),
            _digest(_root(action.removesuffix("ation"))),
            receiver,
        )
    return None


def requested(query: str) -> bool:
    """The predicate question alone identifies the request. The rest can contradict it."""
    if not (pair := paired_locations(query)):
        return False
    first = pair.first.lower()
    return bool(_SEQUENCE.fullmatch(first) or _CALLABLE.fullmatch(first))


class _Candidate(NamedTuple):
    link: Link
    owner: _Declaration
    check: str


def _is_sequence(words: set[str]) -> bool:
    return not words.isdisjoint({_root("sequence"), "bulk", "batch"})


def _check(link: Link, words: Callable[[str], set[str]] = _parts) -> str:
    name = link.target.name.lower()
    if (
        not any(w in name for w in ("sequence", "bulk", "batch", "callable"))
        and "bind" not in link.caller.name.lower()
    ):
        return ""
    parts = words(link.target.name)
    if _is_sequence(parts):
        return "sequence"
    if _root("callable") in parts or "bind" in words(link.caller.name):
        return "callable"
    return ""


def _candidates(catalog: FileCatalog, local_calls: tuple[Link, ...] = ()) -> list[_Candidate]:
    paths = {m.path for m in catalog._modules}
    candidates = []
    for link in catalog._links or local_calls:
        caller, target = link.caller, link.target
        if link.kind != "calls" or target.kind != "function":
            continue
        if not (check := _check(link)):
            continue
        module, _, name = caller.qualified.rpartition("::")[0].rpartition("::")
        owners = [
            row
            for row in catalog._owners.get(name, ())
            if row.path == caller.path and row.qualified == module + "::" + name
        ]
        if (
            len(owners) == 1
            and owners[0].kind == "class"
            and module == caller.path[:-3].replace("/", ".")
            and caller.qualified == owners[0].qualified + "::" + caller.name
            and caller.kind in ("method", "function")
            and target.qualified == target.path[:-3].replace("/", ".") + "::" + target.name
            and _module_path(caller.path, paths)
            and _module_path(target.path, paths)
        ):
            candidates.append(_Candidate(link, owners[0], check))
            if len(candidates) > 32:
                return []
    touched = {row.path for item in candidates for row in (item.owner, item.link.target)}
    if sum(m.size_bytes or 0 for m in catalog._modules if m.path in touched) > 512 * 1024:
        return []
    return candidates


def _named_receiver(name: str) -> str:
    source = name.strip("_")
    return source.removeprefix("bind_to_") if source.startswith("bind_to_") else ""


def _possible(catalog: FileCatalog, req: Request) -> Iterator[Link]:
    operations: set[tuple[str, str]] | None = None

    def allowed(caller: _Declaration) -> bool:
        nonlocal operations
        if req.check == "sequence":
            return any(req.owner == _digest(_actor(op)) for op in _parts(caller.name))
        receiver = _named_receiver(caller.name)
        if req.receiver and receiver and req.receiver != _digest(receiver):
            return False
        # The later operation has to be declared on this same class.
        if operations is None:
            operations = {
                (row.path, row.qualified.rpartition("::")[0])
                for name, rows in catalog._owners.items()
                if _digest(_root(name.strip("_"))) == req.operation
                for row in rows
                if row.kind in ("function", "method") and row.qualified.endswith("::" + name)
            }
        return (caller.path, caller.qualified.rpartition("::")[0]) in operations

    if not catalog._links_omitted:
        for link, _, check in _candidates(catalog):
            if check == req.check and allowed(link.caller):
                yield link
        return
    # The probe has already checked the indexed class, method and module paths.
    sizes = {m.path: m.size_bytes or 0 for m in catalog._modules}
    words = cache(_parts)
    for link in probes(
        catalog,
        caller_ok=allowed,
        target_name=lambda name: _is_sequence(words(name)) == (req.check == "sequence"),
        scope="method",
        unique=False,
    ):
        if (
            sizes[link.caller.path] + sizes[link.target.path] <= 512 * 1024
            and _check(link, words) == req.check
        ):
            yield link


def paths(
    catalog: FileCatalog, query: str, evidence: tuple[Site, ...] | None = None
) -> tuple[str, ...] | None:
    if not (req := request(query)) or any(not m.path.endswith(".py") for m in catalog._modules):
        return None
    if req.check == "sequence":
        # Keep other exclusions visible to the location check.
        query = _UNREAD.sub("", query, count=1)
    if evidence is None:
        if link := next(_possible(catalog, req), None):
            return _locations(query, (link.target.path, link.caller.path))
        return ()
    pairs = {
        (link.target.path, link.caller.path)
        for link, fact in evidence
        if req[:3] == fact[:3] and (not req.receiver or req.receiver == fact.receiver)
    }
    return _locations(query, pairs.pop()) if len(pairs) == 1 else ()


def _sequence(helper: ast.FunctionDef, tree: ast.Module) -> bool:
    """The type test and any exclusions must inspect the same argument."""
    match _body(helper):
        case [ast.Return(ast.BoolOp(ast.And(), [test, ast.UnaryOp(ast.Not(), exclude)]))]:
            match exclude:
                case ast.Call(ast.Name("isinstance"), [ast.Name(operand), types], []):
                    exclusions = types.elts if isinstance(types, ast.Tuple) else [types]
                    if not exclusions or not all(_name(t) in ("str", "bytes") for t in exclusions):
                        return False
                case _:
                    return False
        case [ast.Return(test)]:
            operand = ""
        case _:
            return False
    match test:
        case ast.Call(ast.Name("isinstance"), [ast.Name(arg), ast.Name("Sequence")], []):
            return (
                (not operand or operand == arg)
                and _params(helper) == (arg,)
                and arg not in {"Sequence", "isinstance", "str", "bytes"}
                and any(
                    isinstance(node, ast.ImportFrom)
                    and not node.level
                    and node.module in ("collections.abc", "typing")
                    and any(a.name == "Sequence" and not a.asname for a in node.names)
                    for node in tree.body
                )
            )
    return False


def _call(call: ast.Call, module: str, name: str) -> bool:
    if not module:
        return _name(call.func) == name
    return (
        isinstance(call.func, ast.Attribute)
        and _name(call.func.value) == module
        and call.func.attr == name
    )


def _type_error(step: ast.stmt, params: set[str]) -> bool:
    match step:
        case ast.Expr(ast.Call(ast.Attribute(ast.Name(store), action), [message], keywords)):
            if any(
                not kw.arg or not isinstance(kw.value, (ast.Name, ast.Constant)) for kw in keywords
            ):
                return False
            if store not in params or action not in {
                "store_error",
                "record_error",
                "add_error",
                "report_error",
            }:
                return False
            if isinstance(message, ast.List) and len(message.elts) == 1:
                message = message.elts[0]
            match message:
                case ast.Subscript(source, ast.Constant("type")):
                    return bool(_parts(_attr(source)) & {_root("message"), "error"})
                case ast.Constant("type"):
                    return True
    return False


def _iterated(step: ast.stmt, value: str) -> bool:
    expr = step.value if isinstance(step, ast.Return) else _assigned(step)[1]
    match expr:
        case ast.ListComp(_, [ast.comprehension(_, items, [], 0)]):
            match items:
                case ast.Call(ast.Name("enumerate"), [ast.Name(source)], []) | ast.Name(source):
                    return source == value
    return False


def _batch(fn: ast.FunctionDef, module: str, name: str, writes: Counter[str]) -> bool:
    if len(fn.args.args) < 2:
        return False
    value = fn.args.args[1].arg
    params = {a.arg for a in (*fn.args.args[2:], *fn.args.kwonlyargs)}
    for step in _body(fn):
        if isinstance(step, ast.If):
            break
        # Metadata setup can precede the check. Reading the input cannot.
        _, expr = _assigned(step)
        if not expr or any(
            isinstance(n, (ast.Call, ast.NamedExpr)) or _name(n) == value for n in ast.walk(expr)
        ):
            return False
    else:
        return False
    mode = _name(step.test)
    if mode not in params or mode not in {"bulk", "batch", "many"}:
        return False
    match step.body[0]:
        case ast.If(
            ast.UnaryOp(ast.Not(), ast.Call(_, [ast.Name(arg)], []) as call), [error, *_], [success]
        ):
            return (
                arg == value
                and _call(call, module, name)
                and _type_error(error, {p for p in params - {mode} if writes[p] == 1})
                and _iterated(success, value)
                and writes[value] == writes[mode] == 1
            )
    return False


def _saved(
    stmt: ast.stmt, cls: ast.ClassDef, parent: str, module: str, helper: str
) -> tuple[str, ast.FunctionDef] | None:
    match stmt:
        case ast.If(
            test,
            [
                ast.Assign(
                    [dest],
                    ast.Call(
                        _, [ast.Call(ast.Name("getattr"), [ast.Name(obj), key], [])], []
                    ) as call,
                )
            ],
            [],
        ) if parent == obj and _call(call, module, helper):
            field = _attr(dest)
            lookup = _attr(key)
            if not field or not lookup or _attr(test) != lookup or field == lookup:
                return None
            action = lookup.strip("_").removesuffix("_name").removesuffix("_method")
            if action.isalpha() and (use := file_bindings._consumer(cls, action, field)):
                return field, use
    return None


def _writes(cls: ast.ClassDef, slots: set[str]) -> Counter[str] | None:
    # An empty slot in the constructor may precede binding. Other writes
    # can replace the saved callable or hide the method that invokes it.
    empty = set()
    for member in cls.body:
        if isinstance(member, ast.FunctionDef) and member.name == "__init__":
            for step in member.body:
                # After a call can observe the instance a reset may clear
                # a callback. Only bare attribute stores initialize a slot.
                match step:
                    case ast.Assign([target], value) if _attr(target):
                        if (
                            isinstance(value, ast.Constant)
                            and value.value is None
                            and _attr(target) in slots
                        ):
                            empty.add(target)
                        read: ast.AST = value
                    case _:
                        read = step
                if any(isinstance(n, ast.Name) and n.id == "self" for n in ast.walk(read)):
                    break
    writes: Counter[str] = Counter()
    for node in ast.walk(cls):
        if isinstance(node, ast.Attribute):
            if node.attr in {"__dict__", "__setattr__", "__delattr__"}:
                return None
            if not isinstance(node.ctx, ast.Load) and node not in empty:
                writes[node.attr] += 1
        if isinstance(node, ast.Call) and _name(node.func) in {"setattr", "delattr"}:
            return None
    return writes


def _callbacks(
    catalog: FileCatalog, item: _Candidate, cls: ast.ClassDef, fn: ast.FunctionDef, module: str
) -> Iterator[Request]:
    args = _params(fn)
    steps = _body(fn)
    if len(args) < 2 or len(steps) > 8 or len(cls.body) > 128:
        return
    receiver = _named_receiver(fn.name) or args[-1]
    roles = []
    for i, stmt in enumerate(steps):
        if match := _saved(stmt, cls, args[-1], module, item.link.target.name):
            roles.append(match)
            continue
        match stmt:
            case ast.Expr(
                ast.Call(ast.Attribute(ast.Call(ast.Name("super"), [], []), action), params, [])
            ) if (
                action == fn.name and tuple(map(_name, params)) == args[1:] and i == len(steps) - 1
            ):
                break
        return
    if not roles or (writes := _writes(cls, {field for field, _ in roles})) is None:
        return
    owners = {_digest(word) for name in (cls.name, *map(_name, cls.bases)) for word in _parts(name)}
    for field, use in roles:
        if (
            writes[field] != 1
            or writes[fn.name]
            or writes[use.name]
            or not file_bindings._declared(catalog, item.owner, use)
            or bool(getattr(use, "type_params", ()))
            or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(use))
        ):
            continue
        operation = _digest(_root(use.name.strip("_")))
        for owner in owners:
            yield Request("callable", owner, operation, _digest(receiver))


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    local_calls: tuple[Link, ...] = (),
) -> tuple[Site, ...]:
    """Reuse the catalog's parse trees and retain only the facts needed at lookup."""
    if (
        not sources
        or not (catalog._links or local_calls)
        or not (candidates := _candidates(catalog, local_calls))
    ):
        return ()
    paths = {row.path for item in candidates for row in (item.owner, item.link.target)}
    try:
        for path in paths:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return ()
    names = cache(_bindings)
    scope = cache(_scope)
    exports = cache(package_names)
    replaced = cache(replacements)

    @cache
    def checked(target: _Declaration, check: str) -> bool:
        tree = trees[target.path]
        helper = _function(catalog, tree, target.path, target.name)
        builtins = (
            {"isinstance", "str", "bytes"}
            if check == "sequence"
            else {"callable", "TypeError", "ValueError"}
        )
        if (
            not helper
            or bool(getattr(helper, "type_params", ()))
            or names(tree)[target.name] != 1
            or names(tree)["*"]
            or builtins & (names(tree).keys() | names(helper).keys())
            or scope(tree).redirected & (builtins | {target.name, "Sequence"})
            or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(helper))
        ):
            return False
        if check == "sequence":
            return names(tree)["Sequence"] == 1 and _sequence(helper, tree)
        return bool(file_bindings._exception(helper))

    result = []
    for item in candidates:
        link, owner, check = item
        target = link.target
        left = trees[owner.path]
        if not checked(target, check):
            continue
        if not (member := _member(left, owner, link.caller, bindings=names)):
            continue
        cls, fn = member
        module = module_import(left, link, sources)
        if module:
            if {module, "*", "__getattr__"} & exports(sources.get(_package(target.path), "")):
                continue
        elif not _direct_import(left, link, sources):
            continue
        imported = module or target.name
        local = "enumerate" if check == "sequence" else "getattr"
        if (
            any(getattr(node, "type_params", ()) for node in (cls, fn))
            or any(map(private, (fn.name, target.name, module)))
            or names(left)[owner.name] != 1
            or names(left)[imported] != 1
            or names(left)["*"]
            or names(fn)["self"] != 1
            or names(fn)[imported]
            or names(fn)[local]
            or names(left)[local]
            or scope(left).redirected & {owner.name, fn.name, imported, local}
            or any(attr == target.name for _, attr in replaced(left))
            or file_bindings._replaced(left, cls, imported, target.name)
        ):
            continue
        if check == "sequence":
            if _batch(fn, module, target.name, names(fn)):
                for operation in _parts(fn.name):
                    result.append(Site(link, Request("sequence", _digest(_actor(operation)))))
        else:
            result.extend(Site(link, fact) for fact in _callbacks(catalog, item, cls, fn, module))
    return tuple(result)
