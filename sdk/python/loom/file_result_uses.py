"""Check how a Python caller uses a value returned by an imported function."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from loom import (
    file_call_defaults,
    file_call_values,
    file_encoded_fields,
    file_flow_roles,
    file_keyed_records,
    file_local_calls,
    file_stream_sizes,
    file_version_aliases,
)
from loom.file_intent import paired_locations, simple_report
from loom.file_lookups import _body
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _ordered_anchors
from loom.file_subjects import _direct_import, _scope
from loom.file_validators import _bindings, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_Terms = Callable[[str], Iterator[bytes]]
_Words = tuple[bytes, ...]
_Function = tuple[ast.FunctionDef, ast.ClassDef | None, ast.Module]


class Use(NamedTuple):
    receiver: _Words
    action: _Words
    result: _Words
    context: frozenset[bytes]
    codecs: frozenset[str] = frozenset()
    actors: frozenset[bytes] = frozenset()


class Request(NamedTuple):
    report: frozenset[bytes]
    operation: _Words
    use: Use
    owner: str = ""

    def names(self, name: str, terms: _Terms) -> bool:
        return bool(re.fullmatch("[a-z]+_[a-z]+", name)) and tuple(terms(name)) == self.operation

    def matches(self, consumed: Use) -> bool:
        return (
            not consumed.codecs
            and self.use.receiver == consumed.receiver
            and self.use.action == consumed.action
            and self.use.result == consumed.result
            and self.use.context <= consumed.actors
            and (not self.report or len(self.report & consumed.context) >= 2)
        )


_FIRST = re.compile(r"[Ww]here does (?:the )?([A-Za-z]+) ([a-z]+) (?:the |an? )?([a-z]+)")
_NEXT = re.compile(
    r"[Ww]here does it use (?:this|that|the) ([a-z]+) to ([a-z]+) (?:the |an? )?([a-z]+)"
)
_SCOPE = re.compile(
    r"\b(?:not|no|never|without|unless|only|or|exclude|other|"
    r"paths?|files?|modules?|packages?|branches|branch|version|tag|commit|revision|fork|repository|"
    r"callers?|callees?|under|within|directory|instead|before|after|rather|neither|nor|"
    r"also|all|additional|another|separate|first|last|except|cannot)\b|n['’]t\b",
    re.I,
)


_ENCODING = re.compile(r"\b(little|big)[ -]endian UTF[- ]?(16|32)\b", re.I)
_MISSING = re.compile(
    r"\bwith no (?:explicit )?encoding(?: set)? and no (?:byte[ -]order mark|BOM)\b", re.I
)
_ORDER = re.compile(
    r"[Ww]here does (?:the )?(?:client|app|system|code|program|service|reader|parser|decoder) "
    r"(?:infer|guess|determine|detect) (?:the )?byte order"
)
_DECODE = re.compile(
    r"[Ww]here does it use (?:the|this|that) (?:guess|encoding|result) to decode "
    r"(?:the )?(body|content|payload|data|bytes)"
)


class Encoding(NamedTuple):
    report: frozenset[bytes]
    initials: frozenset[bytes]
    codec: str
    receiver: frozenset[bytes]

    def names(self, name: str, terms: _Terms) -> bool:
        return bool(set(terms(name)) & set(terms("guess infer detect determine")))

    def matches(self, consumed: Use) -> bool:
        return (
            self.codec in consumed.codecs
            and len(consumed.receiver) == 1
            and consumed.receiver[0] in self.receiver
            and self.initials <= consumed.context
            and len(self.report & consumed.context) >= 2
        )


def _encoding(report: str, receiver: str, terms: _Terms) -> Encoding | None:
    # Normalize only evidence that can be checked against the caller
    # and detector. Other exclusions or numbers remain in the report.
    if not (spec := _ENCODING.search(report)):
        return None
    text = report[: spec.start()] + " " + report[spec.end() :]
    text, missing = _MISSING.subn(" ", text, count=1)
    if not missing or _SCOPE.search(text) or not simple_report(text.strip()):
        return None
    codec = "utf-" + spec[2] + ("-le" if spec[1].lower() == "little" else "-be")
    initials = frozenset(terms(" ".join(re.findall(r"\b[A-Z]{2,}\b", text))))
    objects = "body content" if receiver in ("body", "content") else receiver
    return Encoding(frozenset(terms(text)), initials, codec, frozenset(terms(objects)))


_Flow = (
    Request
    | Encoding
    | file_keyed_records.Request
    | file_flow_roles.Request
    | file_encoded_fields.Field
    | file_version_aliases.Request
)
Evidence = (
    file_version_aliases.Aliases
    | Use
    | file_keyed_records.Records
    | file_flow_roles.Use
    | file_encoded_fields.Field
)


def request(query: str, terms: _Terms) -> _Flow | None:
    pair = paired_locations(query)
    if not pair or _OTHER_INTENT.search(query) or _OTHER_OWNER.search(query):
        return None
    if versions := file_version_aliases.request(query, pair):
        return None if _SCOPE.search(pair.report) else versions
    if keyed := file_keyed_records.request(query, pair):
        return None if _SCOPE.search(keyed.query) else keyed
    if _ordered_anchors(query):
        return None
    if field := file_encoded_fields.request(pair):
        return field
    if flow := file_flow_roles.request(query, pair):
        return flow
    if _ORDER.fullmatch(pair.first) and (decode := _DECODE.fullmatch(pair.second)):
        return _encoding(pair.report, decode[1], terms)
    if (
        (pair.report and not simple_report(pair.report))
        or _EXCLUSION.search(query)
        or _SCOPE.search(query)
        or not (first := _FIRST.fullmatch(pair.first))
        or not (second := _NEXT.fullmatch(pair.second))
    ):
        return None
    role, operation, name = first.groups()
    result, action, receiver = second.groups()
    if result != name or role.lower() == "it":
        return None
    subject = frozenset(terms(role))
    if pair.report and role in {"service", "system", "app", "client"}:
        subject = frozenset()
    elif not subject:
        return None
    use = Use(tuple(terms(receiver)), tuple(terms(action)), tuple(terms(name)), subject)
    producer = tuple(terms(operation + " " + name))
    if len(producer) != 2 or not (use.receiver and use.action and use.result):
        return None
    report = frozenset(terms(pair.report))
    if pair.report and len(report) < 2:
        return None
    return Request(report, producer, use, role if role[0].isupper() else "")


def asks_about_result(query: str, terms: _Terms) -> bool:
    """An unsupported spelling or extra operand still needs an argument check."""
    if len(query) > 256 or not re.search(
        r"\bwhere\s+does\s+[^?.]+?\buse\b.+\bto\b", query, re.I | re.S
    ):
        return False
    if len(re.findall(r"\bwhere\b", query, re.I)) < 2:
        return False
    # More specific requests, such as detecting the byte order, have
    # their own checks for the returned value.
    flow = request(query, terms)
    return flow is None or isinstance(flow, Request)


def candidate(link: Link, req: _Flow, terms: _Terms) -> bool:
    if isinstance(
        req,
        (
            file_keyed_records.Request,
            file_flow_roles.Request,
            file_encoded_fields.Field,
            file_version_aliases.Request,
        ),
    ):
        return req.candidate(link)
    return (
        link.kind == "calls"
        and link.target.path.endswith(".py")
        and req.names(link.target.name, terms)
    )


def _one_argument(fn: ast.FunctionDef, *, getter: bool = False) -> bool:
    return not (
        list(map(_name, fn.decorator_list)) != (["property"] if getter else [])
        or len(fn.args.args) != 1
        or fn.args.posonlyargs
        or fn.args.kwonlyargs
        or fn.args.vararg
        or fn.args.kwarg
    )


def _returning(fn: ast.FunctionDef) -> bool:
    """Require a nontrivial computation on the argument."""
    if not _one_argument(fn):
        return False
    argument = fn.args.args[0].arg
    match _body(fn):
        case [ast.Return(value=ast.BinOp() | ast.Call() | ast.Attribute() as expr)]:
            return any(_name(item) == argument for item in ast.walk(expr)) and not any(
                isinstance(
                    item,
                    (
                        ast.Lambda,
                        ast.IfExp,
                        ast.GeneratorExp,
                        ast.comprehension,
                        ast.NamedExpr,
                        ast.BoolOp,
                        ast.Compare,
                    ),
                )
                for item in ast.walk(expr)
            )
    return False


def _use(fn: ast.FunctionDef, name: str, terms: _Terms, owner: str) -> Use | None:
    if fn.decorator_list or not re.fullmatch("[a-z]+_[a-z]+", name):
        return None
    body = _body(fn)
    if not body or not isinstance(body[-1], ast.Return):
        return None
    match body[-1].value:
        case ast.Call(ast.Attribute(ast.Name(source), action), [argument], []):
            pass
        case _:
            return None

    # The producer supplies the result directly, or through a single local
    # that is passed unmodified to the same receiver.
    writes = _bindings(fn)
    if len(body) == 1:
        result = name.rpartition("_")[2]
        producer = argument
    else:
        match body[:-1]:
            case [ast.Assign([ast.Name(result)], producer)] if (
                _name(argument) == result and writes[result] == 1
            ):
                pass
            case _:
                return None
    match producer:
        case ast.Call(ast.Name(helper), [ast.Name(receiver)], []) if name == helper:
            pass
        case _:
            return None
    if (
        not all(re.fullmatch("[a-z]+", word) for word in (result, action, source))
        or source != receiver
        or not any(a.arg == receiver for a in fn.args.args)
        or writes[helper]
        or writes[receiver] != 1
    ):
        return None
    actors = (
        frozenset(terms(owner or fn.name))
        if not re.search("[0-9]", owner or fn.name)
        else frozenset()
    )
    context = frozenset(terms(" ".join((owner, fn.name, receiver, name))))
    return Use(
        tuple(terms(receiver)), tuple(terms(action)), tuple(terms(result)), context, actors=actors
    )


def _indices(value: ast.expr, name: str) -> tuple[int, ...]:
    """Take a literal slice of the inspected four bytes, without executing code."""
    if _name(value) == name:
        return (0, 1, 2, 3)
    if not (
        isinstance(value, ast.Subscript)
        and isinstance(value.slice, ast.Slice)
        and _name(value.value) == name
    ):
        return ()
    parts: list[int | None] = []
    for v in (value.slice.lower, value.slice.upper, value.slice.step):
        if v is None:
            parts.append(None)
        elif isinstance(v, ast.Constant) and type(v.value) is int and 0 <= v.value <= 4:
            parts.append(v.value)
        else:
            return ()
    return tuple(range(4))[slice(*parts)] if parts[-1] != 0 else ()


def _zeros(tree: ast.Module) -> dict[str, int] | None:
    """Recognize named null bytes and short repeated nulls in declaration order."""
    counts: dict[str, int] = {}
    writes = _bindings(tree)
    redirected = _scope(tree).redirected
    if (
        writes["codecs"] != 1
        or "codecs" in redirected
        or not any(
            isinstance(node, ast.Import)
            and any(item.name == "codecs" and not item.asname for item in node.names)
            for node in tree.body
        )
    ):
        return None
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        name = _name(node.targets[0])
        if not name or writes[name] != 1 or name in redirected:
            continue
        match node.value:
            case (
                ast.Call(
                    func=ast.Attribute(value=ast.Constant(value="\0"), attr="encode"),
                    args=[ast.Constant(value="ascii")],
                    keywords=[],
                )
                | ast.Constant(value=b"\0")
            ):
                counts[name] = 1
            case ast.BinOp(
                left=ast.Name(id=base), op=ast.Mult(), right=ast.Constant(value=int(size))
            ):
                if size in (2, 3) and counts.get(base) == 1:
                    counts[name] = size
    return counts


_PROBES = {
    "utf-16-le": (1, 3),
    "utf-16-be": (0, 2),
    "utf-32-le": (1, 2, 3),
    "utf-32-be": (0, 1, 2),
}


def _probe(step: ast.stmt, sample: str, zeros: dict[str, int], count: int = 0) -> str:
    match step:
        case ast.If(
            test=ast.Compare(left=read, ops=[ast.Eq()], comparators=[expected]),
            body=[ast.Return(value=ast.Constant(value=str(codec)))],
            orelse=[],
        ):
            indices = _indices(read, sample)
            if not indices or indices != _PROBES.get(codec) or count not in (0, len(indices)):
                return ""
            if (
                isinstance(expected, ast.Constant)
                and expected.value == b"\0" * len(indices)
                or zeros.get(_name(expected)) == len(indices)
            ):
                return codec
    return ""


def _mark_check(head: ast.expr, sample: str, base: str, values: list[ast.expr]) -> set[str]:
    width = {"utf-16": 2, "utf-32": 4}.get(base)
    if not width or _indices(head, sample) != tuple(range(width)):
        return set()
    result = set()
    for item in values:
        if not isinstance(item, ast.Attribute) or _name(item.value) != "codecs":
            return set()
        if not (flag := re.fullmatch(rf"BOM_UTF{8 * width}_(LE|BE)", item.attr)):
            return set()
        result.add(base + "-" + flag[1].lower())
    return result


def _formats(
    fn: ast.FunctionDef, tree: ast.Module, load: Callable[[ast.Module], dict[str, int] | None]
) -> frozenset[str]:
    """Check the mark and the null positions that distinguish byte order."""
    if not _one_argument(fn):
        return frozenset()
    names = _bindings(fn)
    if names["codecs"]:
        return frozenset()
    arg = fn.args.args[0].arg
    match _body(fn):
        case [
            ast.Assign(
                targets=[ast.Name(id=sample)],
                value=ast.Subscript(
                    value=ast.Name(id=source),
                    slice=ast.Slice(lower=None, upper=ast.Constant(value=4), step=None),
                ),
            ),
            *steps,
        ]:
            if source != arg or names[sample] != 1 or names[arg] != 1:
                return frozenset()
        case _:
            return frozenset()

    declared = load(tree)
    if declared is None:
        return frozenset()
    zeros = {n: v for n, v in declared.items() if not names[n]}
    marks: set[str] = set()
    formats: set[str] = set()
    counter = ""
    for step in steps:
        match step:
            case ast.Assign(
                targets=[ast.Name(id=bound)],
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=base), attr="count"),
                    args=[ast.Name(id=zero)],
                    keywords=[],
                ),
            ) if base == sample and zeros.get(zero) == 1 and names[bound] == 1:
                counter = bound
            case ast.If(
                test=ast.Compare(left=head, ops=[ast.In()], comparators=[ast.Tuple(elts=values)]),
                body=[ast.Return(value=ast.Constant(value=str(base)))],
                orelse=[],
            ):
                if not (checked := _mark_check(head, sample, base, values)):
                    break
                marks.update(checked)
            case ast.If(
                test=ast.Compare(
                    left=ast.Name(id=key),
                    ops=[ast.Eq()],
                    comparators=[ast.Constant(value=int(size))],
                ),
                body=body,
                orelse=[],
            ) if key == counter and size in (2, 3):
                for check in body:
                    if not (codec := _probe(check, sample, zeros, size)):
                        # A prior exit for this count can shadow a later branch.
                        return frozenset(formats)
                    if codec in marks:
                        formats.add(codec)
            case ast.If(
                test=ast.Compare(
                    left=ast.Name(id=key), ops=[ast.Eq()], comparators=[ast.Constant(value=0)]
                ),
                body=[ast.Return(value=ast.Constant(value="utf-8"))],
                orelse=[],
            ) if key == counter:
                continue
            case ast.If(
                test=ast.Compare(
                    left=head,
                    ops=[ast.Eq()],
                    comparators=[ast.Attribute(value=ast.Name(id="codecs"), attr="BOM_UTF8")],
                ),
                body=[ast.Return(value=ast.Constant(value="utf-8-sig"))],
                orelse=[],
            ) if _indices(head, sample) == (0, 1, 2):
                continue
            case ast.If():
                # An unrecognized earlier branch could make the probe unreachable.
                if not (codec := _probe(step, sample, zeros)):
                    break
                if codec in marks:
                    formats.add(codec)
                # Without disjoint byte counts, a shorter probe can also
                # match the prefix needed by every later, longer probe.
                break
            case _:
                break
    return frozenset(formats)


def _codec(
    fn: ast.FunctionDef,
    name: str,
    terms: _Terms,
    owner: str,
    checked_formats: Callable[[], frozenset[str]],
) -> Use | None:
    """The same byte buffer goes into the detector and the decode call."""
    if (
        not owner
        or not fn.args.args
        or not (steps := _body(fn))
        or not isinstance(steps[0], ast.If)
    ):
        return None
    branch = steps[0]
    test = branch.test
    guards: list[ast.expr] = []
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        test, *guards = test.values
    match test:
        case ast.UnaryOp(
            op=ast.Not(), operand=ast.Attribute(value=ast.Name(id=subject), attr="encoding")
        ):
            if subject != fn.args.args[0].arg:
                return None
        case _:
            return None
    match branch.body:
        case [
            ast.Assign(
                targets=[ast.Name(id=result)],
                value=ast.Call(
                    func=ast.Name(id=helper),
                    args=[ast.Attribute(value=ast.Name(id=source), attr=receiver)],
                    keywords=[],
                ),
            ),
            ast.If(
                test=ast.Compare(
                    left=ast.Name(id=checked),
                    ops=[ast.IsNot()],
                    comparators=[ast.Constant(value=None)],
                ),
                body=[consume],
            ),
        ]:
            if (
                helper != name
                or checked != result
                or source != subject
                or not re.fullmatch("[a-z]+", receiver)
            ):
                return None
        case _:
            return None
    for guard in guards:
        match guard:
            case ast.Attribute(value=ast.Name(id=root), attr=part):
                pass
            case ast.Compare(
                left=ast.Call(
                    func=ast.Name(id="len"),
                    args=[ast.Attribute(value=ast.Name(id=root), attr=part)],
                    keywords=[],
                ),
                ops=[ast.Gt()],
                comparators=[ast.Constant(value=int())],
            ):
                pass
            case _:
                return None
        if root != subject or part != receiver:
            return None
    if isinstance(consume, ast.Try) and len(consume.body) == 1 and not consume.finalbody:
        consume = consume.body[0]
    if not isinstance(consume, ast.Return) or not isinstance(consume.value, ast.Call):
        return None
    call = consume.value
    if call.args and isinstance(call.args[0], ast.Call):
        call = call.args[0]
    match call:
        case ast.Call(
            func=ast.Attribute(
                value=ast.Attribute(value=ast.Name(id=obj), attr=field), attr="decode"
            ),
            args=[ast.Name(id=codec)],
            keywords=[],
        ):
            if obj != subject or field != receiver or codec != result:
                return None
        case _:
            return None
    writes = _bindings(fn)
    if writes[name] or writes[result] != 1 or writes[subject] != 1:
        return None
    if not (formats := checked_formats()):
        return None
    return Use(
        tuple(terms(receiver)),
        tuple(terms("decode")),
        tuple(terms(result)),
        frozenset(terms(" ".join((owner, fn.name, name)))),
        formats,
    )


def _generator(fn: ast.FunctionDef) -> bool:
    # Even a yield after an unconditional return makes a generator.
    return any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn))


class ResultIndex:
    """Reduce candidate call sites once while building the handoff index."""

    def __init__(
        self,
        catalog: FileCatalog,
        sources: Mapping[str, str],
        terms: _Terms,
        trees: dict[str, ast.Module],
    ) -> None:
        self._catalog = catalog
        self._sources = sources
        self._terms = terms
        # Several callers can share one helper or module.
        self._bindings = cache(_bindings)
        self._defaults = cache(file_call_defaults.policy)
        self._returns = cache(_returning)
        self._generator = cache(_generator)
        self._formats = cache(_formats)
        self._fields = cache(file_keyed_records.fields)
        self._key_writes = cache(file_call_values.writes)
        self._call_names = cache(file_call_values.references)
        self._outer_yield = cache(file_call_values.outer_yield)
        self._references = cache(file_version_aliases.referenced_members)
        self._versions: dict[ast.FunctionDef, file_version_aliases.Table | None] = {}
        self._replacements = cache(file_keyed_records.replacements)
        self._methods = cache(lambda: file_local_calls.method_scope(sources, trees))
        # Capturing the index here would keep the checkout alive in a cycle.
        replacements = self._replacements
        self._changed_fields = cache(
            lambda scope: frozenset(attr for _, attr in replacements(scope))
        )
        self._conversion = cache(file_encoded_fields.producer)
        self._encoder = cache(file_encoded_fields.consumer)
        self._zeros = cache(_zeros)
        self._scope = cache(_scope)
        self._package_names = cache(file_flow_roles.package_names)
        self._frame = cache(file_flow_roles.frame)
        self._functions: dict[_Declaration, _Function] = {}

    def record(
        self, row: _Declaration, node: ast.FunctionDef, tree: ast.Module, owner: ast.ClassDef | None
    ) -> None:
        parent = f"{owner.name}::" if owner else ""
        if row.qualified == row.path[:-3].replace("/", ".") + "::" + parent + node.name:
            self._functions[row] = node, owner, tree

    def default(self, link: Link) -> file_call_defaults.Default | None:
        # The use must be a direct assignment in the indexed caller. A
        # separate local function in another block need not invalidate it.
        src = self._functions.get(link.caller)
        dst = self._functions.get(link.target)
        if not src or not dst or dst[1] or not (policy := self._defaults(dst[0])):
            return None
        fn, cls, _ = src
        if (
            link.target.path[:-3] + "/__init__.py" in self._sources
            or any(getattr(decl, "type_params", ()) for decl in (cls, fn, dst[0]))
            or self._generator(dst[0])
            or self._catalog._owners[link.caller.name].count(link.caller) != 1
            or not self._bound(link, src, dst)
        ):
            return None
        if not policy.parameter:
            names = self._bindings(dst[2])
            if (
                names["os"] != 1
                or names["bool"]
                or self._scope(dst[2]).redirected.intersection(("os", "bool"))
                or not any(
                    isinstance(step, ast.Import)
                    and any(a.name == "os" and not a.asname for a in step.names)
                    for step in dst[2].body
                )
            ):
                return None
        return file_call_defaults.consumption(link, fn, policy, self._bindings(fn))

    def _measures(
        self,
        helper: ast.FunctionDef,
        target: ast.Module,
        tree: ast.Module,
        owner: str,
        method: str,
        module: str,
    ) -> bool:
        # The class body can redirect the method or mangle the import.
        if method in self._scope(tree).redirected or any(
            map(file_keyed_records.private, (method, module, helper.name))
        ):
            return False
        # Either file can replace shared dependencies through an alias.
        replaced = {attr for scope in (target, tree) for _, attr in self._replacements(scope)}
        if not replaced.isdisjoint((owner, method, module, helper.name)):
            return False
        return file_stream_sizes.producer(
            helper,
            target,
            self._bindings(target),
            self._scope(target).redirected,
            self._bindings(helper),
            replaced,
        )

    def _field_scope(self, fn: ast.FunctionDef, tree: ast.Module) -> file_encoded_fields.Scope:
        return file_encoded_fields.Scope(
            tree, fn, self._bindings(tree), self._bindings(fn), self._scope(tree).redirected
        )

    def _shadowed(self, link: Link, module: str) -> bool:
        package = link.target.path.rpartition("/")[0] + "/__init__.py"
        return not {module, "*", "__getattr__"}.isdisjoint(
            self._package_names(self._sources.get(package, ""))
        )

    def _aliases(
        self, link: Link, caller: _Function, target: _Function
    ) -> file_version_aliases.Aliases | None:
        fn, _, tree = caller
        helper, _, source = target
        module = file_flow_roles.module_import(tree, link, self._sources)
        if not module:
            return None
        # Several modules can export the same generator. Only a direct,
        # unshadowed import establishes which one supplies these values.
        if self._shadowed(link, module):
            return None
        if not file_version_aliases.forwarded(fn, module, helper.name):
            return None
        for decl in (link.caller, link.target):
            if sum(d.path == decl.path for d in self._catalog._owners[decl.name]) != 1:
                return None
        if not self._bound(link, caller, target, module):
            return None
        if helper not in self._versions:
            self._versions[helper] = file_version_aliases.table(
                helper, source, self._bindings(source), self._scope(source).redirected
            )
        table = self._versions[helper]
        if (
            not table
            or table.name in self._references(tree)
            or table.name in self._references(source)
        ):
            return None
        if any(
            name in (helper.name, table.constructor)
            for scope in (tree, source)
            for _, name in self._replacements(scope)
        ):
            return None
        return table.aliases

    def use(self, link: Link) -> Evidence | None:
        caller = self._functions.get(link.caller)
        target = self._functions.get(link.target)
        if (
            not caller
            or not target
            or target[1]
            or link.target.path[:-3] + "/__init__.py" in self._sources
        ):
            return None
        fn, cls, tree = caller
        if any(getattr(decl, "type_params", ()) for decl in (cls, fn, target[0])):
            return None
        if not cls and file_version_aliases.candidate(fn.name, target[0].name):
            if aliases := self._aliases(link, caller, target):
                return aliases
        if len(self._catalog._owners[link.target.name]) != 1:
            return None
        owner = cls.name if cls else ""
        use: Evidence | None
        module = ""
        if (
            file_encoded_fields.Field.candidate(link)
            and _one_argument(target[0])
            and (field := self._conversion(target[0]))
            and (encoder := self._encoder(fn, field))
            and encoder.helper == link.target.name
        ):
            if fn.decorator_list and not cls:
                return None
            if cls and (
                cls.decorator_list
                or cls.keywords
                or fn.decorator_list
                and self._bindings(cls)["staticmethod"]
            ):
                return None
            # An instance field such as self.path does not replace os.path.
            # Keep writes through module aliases and nested attributes.
            replaced = {
                attr
                for scope in (tree, target[2])
                for receiver, attr in self._replacements(scope)
                if receiver != "self" or self._bindings(scope)["self"]
            }
            if (
                not replaced.isdisjoint((owner, fn.name))
                or fn.name in self._scope(tree).redirected
                or not file_encoded_fields.dependencies(
                    field,
                    encoder,
                    self._field_scope(fn, tree),
                    self._field_scope(target[0], target[2]),
                    replaced,
                )
            ):
                return None
            use = field
        elif fn.decorator_list:
            if (
                not cls
                or cls.decorator_list
                or cls.keywords
                or not _one_argument(fn, getter=True)
                or not _one_argument(target[0])
            ):
                return None
            use = file_keyed_records.records(
                fn, cls, link.target.name, lambda: self._fields(target[0], target[2])
            )
            if (
                not use
                or (cls.name, fn.name) in self._replacements(tree)
                or any(self._bindings(s)["property"] for s in (tree, cls))
                or not self._scope(tree).redirected.isdisjoint(("property", fn.name))
                # Private globals in a nested class can replace a module binding.
                or any(map(file_keyed_records.private, self._scope(tree).redirected))
                or any(map(file_keyed_records.private, self._scope(target[2]).redirected))
            ):
                return None
            writes = self._bindings(target[2])
            if (
                writes["ValueError"]
                or writes["re"] > 1
                or any(("re", "split") in self._replacements(scope) for scope in (tree, target[2]))
                or ({"re", "ValueError"} & self._scope(target[2]).redirected)
            ):
                return None
        else:
            use = _use(fn, link.target.name, self._terms, owner)
            if use and (
                not self._returns(target[0])
                or (cls and (cls.decorator_list or cls.keywords))
                or fn.name in self._scope(tree).redirected
                or (
                    self._catalog._links
                    and (
                        (scope := self._methods()) is None
                        or scope.hidden(link.caller)
                        or scope.replaced(link)
                    )
                )
            ):
                return None
            if not use:
                use = _codec(
                    fn,
                    link.target.name,
                    self._terms,
                    owner,
                    lambda: self._formats(target[0], target[2], self._zeros),
                )
            if (
                not use
                and cls
                and file_flow_roles.candidate(fn, target[0], link)
                and self._frame(target[0])
            ):
                module = file_flow_roles.module_import(tree, link, self._sources)
                if module and self._shadowed(link, module):
                    return None
                use = file_flow_roles.inspect_call(
                    fn,
                    cls,
                    target[0],
                    module,
                    tree,
                    self._bindings(tree),
                    self._scope(tree).redirected,
                    self._bindings(fn),
                    self._frame(fn),
                    measures=lambda: self._measures(
                        target[0], target[2], tree, cls.name, fn.name, module
                    ),
                    builtin_len=not self._bindings(target[2])["len"]
                    and "len" not in self._scope(target[2]).redirected,
                )
                # An explicit replacement can use an alias for the class or module.
                if use and any(
                    attr == fn.name or (module and attr == link.target.name)
                    for _, attr in self._replacements(tree)
                ):
                    return None
        if (
            not use
            or self._generator(fn)
            or self._generator(target[0])
            or not self._bound(link, caller, target, module)
        ):
            return None
        return use

    def value_route(self, link: Link) -> file_call_values.Route | None:
        src = self._functions.get(link.caller)
        dst = self._functions.get(link.target)
        if (
            not src
            or not dst
            or dst[1]
            or link.target.kind != "function"
            or link.caller.kind not in ("method", "function")
            or link.target.path[:-3] + "/__init__.py" in self._sources
        ):
            return None
        fn, cls, tree = src
        helper, _, module = dst
        if any(
            (row.start, row.end) != (node.lineno, node.end_lineno)
            for row, node in ((link.caller, fn), (link.target, helper))
        ):
            return None
        value = file_call_values.inspect(
            fn, cls, helper, lambda f, c: self._key_writes(f, c, self._changed_fields(tree))
        )
        if (
            not value
            or self._bindings(fn)[helper.name]
            or not (references := self._call_names(fn))
            or references[helper.name] != 1
            or self._call_names(helper) is None
            or any(getattr(decl, "type_params", ()) for decl in (cls, fn, helper))
        ):
            return None
        names = self._bindings(module)
        redirected = self._scope(module).redirected
        stubs = file_call_values.overloads(module, helper, names, redirected)
        # Some catalogs include the signatures in addition to the implementation.
        rows = self._catalog._owners[helper.name]
        spans = {(row.start, row.end) for row in rows}
        if (
            len(spans) != len(rows)
            or any(row != link.target for row in rows)
            or len(rows) > stubs + 1
            or not self._bound(link, src, dst, stubs=stubs)
        ):
            return None
        if len(rows) > 1:
            end = module.body.index(helper)
            if not spans <= {
                (item.lineno, item.end_lineno) for item in module.body[end - stubs : end + 1]
            }:
                return None
        if self._outer_yield(fn) or (value.operation != "slice" and self._outer_yield(helper)):
            return None
        if cls and (fn.name in self._scope(cls).redirected or file_keyed_records.private(fn.name)):
            return None
        if link.caller.path[:-3] + "/__init__.py" in self._sources:
            return None
        if value.operation == "nested" and (
            self._bindings(tree)["dict"]
            or "dict" in self._scope(tree).redirected
            or not cls
            or self._bindings(cls)["dict"]
        ):
            return None
        builtins = {"wrap": ("iter", "next"), "slice": ("len",), "nested": ("isinstance", "dict")}
        if any(names[name] or name in redirected for name in builtins[value.operation]):
            return None
        if any(
            attr in (fn.name, helper.name)
            for scope in (module, tree)
            for _, attr in self._replacements(scope)
        ):
            return None
        return file_call_values.Route(value, link)

    def _bound(
        self, link: Link, caller: _Function, target: _Function, module: str = "", *, stubs: int = 0
    ) -> bool:
        fn, cls, tree = caller
        if not (module or _direct_import(tree, link, self._sources)):
            return False
        for scope, name in (
            (tree, module or link.target.name),
            (target[2], link.target.name),
            (tree, cls.name if cls else fn.name),
        ):
            writes = self._bindings(scope)
            expected = 1 + stubs if scope is target[2] else 1
            if writes["*"] or writes[name] != expected or name in self._scope(scope).redirected:
                return False
        if cls and self._bindings(cls)[fn.name] != 1:
            return False
        return True
