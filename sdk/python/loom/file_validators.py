"""Connect a constructor's first check to a pattern exception in its namesake."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_links import _OTHER_INTENT, Link
from loom.file_selection import _EXCLUSION, _locations, _parts

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


class _Site(NamedTuple):
    owner: _Declaration
    link: Link
    check: _Declaration


def _sites(catalog: FileCatalog) -> list[_Site]:
    """Two distinct top-level classes and one observed constructor call."""
    calls = [e for e in catalog._links if e.kind == "calls" and e.caller.name == "__init__"]
    count = Counter(e.caller for e in calls)
    candidates = [
        e
        for e in calls
        if e.target.kind == "class"
        and count[e.caller] == 1
        and e.caller.qualified.endswith(f"::{e.target.name}::__init__")
    ]
    if not 1 <= len(candidates) <= 8:
        return []
    pairs = []
    for link in candidates:
        init, target = link.caller, link.target
        rows = catalog._owners.get(target.name, ())
        if len(rows) != 2 or target not in rows:
            continue
        owner = rows[0] if rows[1] == target else rows[1]
        if (
            owner.path != init.path
            or owner.kind != "class"
            or owner.qualified + "::__init__" != init.qualified
            or owner.path.rpartition("/")[0] != target.path.rpartition("/")[0]
            or any(d.qualified != d.path[:-3].replace("/", ".") + "::" + d.name for d in rows)
        ):
            continue
        checks = [
            d
            for d in catalog._owners.get("__call__", ())
            if d.qualified == target.qualified + "::__call__"
        ]
        if (
            len(checks) == 1
            and checks[0].path == target.path
            and all(d.tier == "treesitter" for d in (*rows, init, *checks))
        ):
            pairs.append(_Site(owner, link, checks[0]))
    return pairs


def _digest(text: str) -> bytes:
    return sha256(text.encode()).digest()


class Validation(NamedTuple):
    sequence: frozenset[bytes]
    subject: frozenset[bytes]
    literals: frozenset[bytes]
    terms: frozenset[bytes]


_LITERAL = re.compile(r"""(?<![\w.])(?:(['"`])([\w-]+)\1|([@#~:!$%][\w-]+))(?![\w-]|\.\w)""")
_RELATIVE = re.compile(r"\b(?:before|ahead of)\b")
_FRONT = re.compile(r"\b(?:first|at the front)\b")
_QUEUE = re.compile(r" (?:my |(?:the )?(?:(?:custom|user(?:-provided)?) )?)([a-z]{3,})[?.]?")
_INTERNAL = re.compile(r"\b(?:built-in|internal|default|automatic|standard)\b")
_SCHEDULE = re.compile(
    r"where does (?:(?:an?|the) )?(?P<owner>[a-z]+)(?: (?P<kind>[a-z]{3,}))? "
    rf"(?P<verb>arrange for|schedule) (?:(?:its|the|an?) )?{_INTERNAL.pattern} "
    r"[a-z]{3,} to run (?:before|ahead of) "
    r"(?:my|custom|user(?:-provided)?) [a-z]{3,}[?.]?"
)
_EXEMPT = re.compile(r"\b(?:skip|bypass|avoid|exempt)(?:s|es|ed)?\b")
_PATTERN = re.compile(r"\b(?:pattern|regex|regexp|regular expression)\b")
_PROSE = _parts(
    "the and its this that for what which where why how does can lets gets "
    "accepts allows ending with insert "
    "check built internal default automatic standard puts runs inserted placed added registered "
    "before ahead first front custom user provided skip skips bypass bypasses avoid exempt from "
    "usual normal pattern regex regexp regular expression"
)


def validation_paths(
    catalog: FileCatalog, query: str, evidence: Mapping[Link, Validation] | None = None
) -> tuple[str, ...]:
    """Require two explicit questions about precedence and a specific exception."""
    if (
        not catalog._links
        or len(query) > 256
        or not query.isascii()
        or not _PATTERN.search(query.lower())
        or any(not m.path.endswith(".py") for m in catalog._modules)
    ):
        return ()
    markers = list(_LITERAL.finditer(query))
    if len(markers) != 1:
        return ()
    marker = markers[0]
    text = query[: marker.start()] + " " + query[marker.end() :]
    lower = text.lower()
    if (
        not re.fullmatch("[a-z ,.?-]+", lower)
        or _OTHER_INTENT.search(text)
        or _EXCLUSION.search(text)
        or re.search(r"\b(?:no|not|or|never|instead|if|after|without)\b", lower)
    ):
        return ()
    questions = list(re.finditer(r"\b(?:where|how|which|why|what)\b", lower))
    if len(questions) != 2 or not (
        join := re.search(r"(?:\band|\?) +$", lower[: questions[1].start()])
    ):
        return ()
    left = lower[questions[0].start() : join.start()].rstrip(", ")
    right = lower[questions[1].start() :]
    reverse = right.startswith("where ")
    order, exception = (right, left) if reverse else (left, right)
    # "First, before X" still asks about X. The internal check cannot
    # supply a missing or contradictory queue name.
    relative = _RELATIVE.search(order)
    pos = relative or _FRONT.search(order)
    if (
        not order.startswith("where ")
        or not pos
        or not (internal := _INTERNAL.search(order[: pos.start()]))
        or re.search(r"\band\b", order)
        or re.search(r"\b(?:custom|my|user)\b", order[: pos.start()])
        or re.search(r"\b(?:my|user|custom|provided|and)\b", exception)
        or not _EXEMPT.search(exception)
        or not _PATTERN.search(exception)
    ):
        return ()
    names = set(re.findall(r"\b[A-Z]\w+\b", text)) & catalog._owners.keys()
    found = [s.link for s in _sites(catalog) if names == {s.owner.name}]
    if len(found) != 1:
        return ()
    link = found[0]
    paths = (link.caller.path, link.target.path)
    if evidence is not None:
        proof = evidence.get(link)
        if not proof:
            return ()
        topic = _parts(link.target.name)
        context = _parts(text[: questions[0].start()]) - _PROSE - topic
        sequence = _parts(order)
        if relative:
            queue = _QUEUE.fullmatch(order, relative.end())
            if not queue:
                return ()
            sequence = _parts(queue[1])
            check = order[internal.end() : pos.start()].split()
            if not check or _parts(check[0]) - {"check"} - sequence:
                return ()
        if scheduled := _SCHEDULE.fullmatch(order):
            if scheduled["owner"] != link.target.name.lower() or not all(
                _digest(t) in proof.terms for t in _parts(scheduled["kind"] or "")
            ):
                return ()
            offset = questions[1 if reverse else 0].start()
            start, end = scheduled.span("verb")
            text = text[: offset + start] + text[offset + end :]
        if (
            _digest(marker[2] or marker[3]) not in proof.literals
            or not all(_digest(t) in proof.terms for t in context)
            or proof.sequence.isdisjoint(map(_digest, sequence))
            or proof.subject.isdisjoint(map(_digest, _parts(exception)))
            or not (proof.terms | proof.sequence | proof.subject).issuperset(
                map(_digest, _parts(text) - _PROSE - topic)
            )
        ):
            return ()
    return _locations(query, paths[::-1] if reverse else paths)


def _bindings(scope: ast.Module | ast.ClassDef | ast.FunctionDef) -> Counter[str]:
    """Count writes in this namespace without visiting unrelated methods."""
    names: Counter[str] = Counter()
    pending: list[ast.AST] = list(ast.iter_child_nodes(scope))
    while pending:
        n = pending.pop()
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names[n.name] += 1
            continue
        if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            names[n.id] += 1
        elif isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load):
            names[n.attr] += 1
        elif isinstance(n, ast.arg):
            names[n.arg] += 1
        elif isinstance(n, ast.alias):
            names[n.asname or n.name.split(".")[0]] += 1
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            names[n.name] += 1
        pending.extend(ast.iter_child_nodes(n))
    return names


def _member(
    tree: ast.Module, cls: _Declaration, row: _Declaration
) -> tuple[ast.ClassDef, ast.FunctionDef] | None:
    owner = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls.name), None)
    if not owner or _bindings(owner)[row.name] != 1:
        return None
    fn = next(
        (n for n in owner.body if isinstance(n, ast.FunctionDef) and n.name == row.name), None
    )
    if not fn or fn.args.posonlyargs or not fn.args.args or fn.args.args[0].arg != "self":
        return None
    for node, expected in ((owner, cls), (fn, row)):
        if node.decorator_list or (node.lineno, node.end_lineno) != (expected.start, expected.end):
            return None
    if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn)) or any(
        isinstance(n, (ast.Return, ast.Raise)) for n in fn.body[:-1]
    ):
        return None
    return owner, fn


def _imported(
    tree: ast.Module, owner: str, alias: str, protected: tuple[str, ...], path: str = ""
) -> bool:
    names = _bindings(tree)
    if names[owner] != 1 or names[alias] != 1 or names["*"] or any(names[x] for x in protected):
        return False
    for imp in tree.body:
        if not path and isinstance(imp, ast.Import):
            if any(n.name == "re" and not n.asname for n in imp.names):
                return True
        if path and isinstance(imp, ast.ImportFrom):
            package, _, module = path[:-3].replace("/", ".").rpartition(".")
            if not any(n.name == module and (n.asname or n.name) == alias for n in imp.names):
                continue
            if imp.level:
                return imp.level == 1 and imp.module is None
            return bool(imp.module and ("." + package).endswith("." + imp.module))
    return False


def _name(n: ast.AST | None) -> str:
    return n.id if isinstance(n, ast.Name) else ""


def _attr(n: ast.AST) -> str:
    return n.attr if isinstance(n, ast.Attribute) and _name(n.value) == "self" else ""


def _setup(stmts: list[ast.stmt]) -> bool:
    """Accept straight-line initialization and a possible argument type check."""
    for stmt in stmts:
        match stmt:
            case ast.Expr(value=ast.Constant(value=str())):
                continue
            case ast.Expr(
                value=ast.Call(
                    func=ast.Attribute(value=ast.Call(func=ast.Name(id="super")), attr="__init__")
                )
            ):
                continue
            case ast.If(
                test=ast.UnaryOp(
                    op=ast.Not(),
                    operand=ast.Call(
                        func=ast.Name(id="isinstance"), args=[_, ast.Name()], keywords=[]
                    ),
                ),
                body=[ast.Raise()],
                orelse=[],
            ):
                continue
            case _:
                return False
    return True


def _insert(fn: ast.FunctionDef, target: str) -> tuple[str, str] | None:
    """The last action must prepend a fresh instance, directly or by one local name."""
    match fn.body[-1]:
        case ast.Expr(
            value=ast.Call(
                func=ast.Attribute(value=queue, attr="insert"),
                args=[ast.Constant(value=index), item],
                keywords=[],
            )
        ):
            if type(index) is not int or index != 0 or not _attr(queue):
                return None
        case _:
            return None
    prefix = fn.body[:-1]
    if isinstance(item, ast.Name):
        match fn.body[-2:-1]:
            case [ast.Assign(targets=[ast.Name(id=t)], value=obj)] if t == item.id:
                prefix = prefix[:-1]
                item = obj
            case _:
                return None
    match item:
        case ast.Call(func=ast.Attribute(value=ast.Name(id=alias), attr=name)) if name == target:
            bound = _bindings(fn)
            if (
                bound[alias]
                or bound[target]
                or not _setup(prefix)
                or bound["self"] != 1
                or sum(_attr(n) == _attr(queue) for n in ast.walk(fn)) != 1
            ):
                return None
            return alias, _attr(queue)
    return None


def _guard(cls: ast.ClassDef, fn: ast.FunctionDef) -> tuple[str, str, str, str] | None:
    """The same value must govern membership, pattern rejection and success."""
    if len(fn.args.args) != 2:
        return None
    value = fn.args.args[1].arg
    match fn.body[-2:]:
        case [
            ast.If(
                test=first, body=[ast.If(test=second, body=[ast.Raise()], orelse=[])], orelse=[]
            ),
            ast.Return(value=ast.Name(id=out)),
        ]:
            pass
        case [
            ast.If(
                test=ast.BoolOp(op=ast.And(), values=[first, second]), body=[ast.Raise()], orelse=[]
            ),
            ast.Return(value=ast.Name(id=out)),
        ]:
            pass
        case _:
            return None
    match first:
        case ast.Compare(left=ast.Name(id=part), ops=[ast.NotIn()], comparators=[allowed]):
            if not _attr(allowed) or out != value:
                return None
        case _:
            return None
    match second:
        case ast.UnaryOp(
            op=ast.Not(),
            operand=ast.Call(
                func=ast.Attribute(value=rx, attr="match" | "fullmatch"),
                args=[ast.Name(id=arg)],
                keywords=[],
            ),
        ):
            if not _attr(rx) or arg != part:
                return None
        case _:
            return None
    bound = _bindings(fn)
    if (
        bound[part] != 1
        or bound["self"] != 1
        or bound[value] != 1
        or any(
            isinstance(n, ast.Return)
            and n is not fn.body[-1]
            or _attr(n) == _attr(rx)
            and n is not rx
            for n in ast.walk(fn)
        )
    ):
        return None
    marker = _prefix(cls, fn.body[:-2], part, value)
    if marker is None:
        return None
    return part, _attr(allowed), _attr(rx), marker


def _diagnostic(cls: ast.ClassDef, helper: str) -> bool:
    """Only a direct formatting call can precede the membership check here."""
    methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == helper]
    if len(methods) != 1 or methods[0].decorator_list or len(methods[0].args.args) != 2:
        return False
    match methods[0].body:
        case [
            ast.Return(
                value=ast.Call(
                    func=ast.Attribute(value=template, attr="format"), args=args, keywords=kw
                )
            )
        ]:
            values = [*args, *(k.value for k in kw)]
            return bool(
                _attr(template)
                and len(values) == 1
                and _name(values[0]) == methods[0].args.args[1].arg
            )
    return False


def _prefix(cls: ast.ClassDef, body: list[ast.stmt], part: str, value: str) -> str | None:
    """An earlier check may require a separator or validate the other half."""
    marker = first = ""
    required = ""
    for stmt in body:
        match stmt:
            case ast.Expr(value=ast.Constant(value=str())):
                continue
            case ast.Assign(
                targets=[ast.Tuple(elts=[ast.Name(id=head), ast.Name(id=key)])],
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=base), attr="split" | "rsplit"),
                    args=[ast.Constant(value=str(sep)), ast.Constant(value=1)],
                    keywords=[],
                ),
            ) if (key, base) == (part, value) and len(sep) == 1 and sep.isascii():
                marker, first = sep, head
            case ast.Assign(
                targets=[ast.Name()],
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id="self"), attr=helper),
                    args=[ast.Name(id=arg)],
                    keywords=[],
                ),
            ) if arg == value and part != value:
                if not _diagnostic(cls, helper):
                    return None
            case ast.If(test=test, body=[ast.Raise()], orelse=[]):
                match test:
                    case ast.BoolOp(
                        op=ast.Or(),
                        values=[ast.UnaryOp(op=ast.Not(), operand=ast.Name(id=name)), condition],
                    ) if name == value:
                        test = condition
                match test:
                    case ast.Compare(
                        left=ast.Constant(value=str(delim)),
                        ops=[ast.NotIn()],
                        comparators=[ast.Name(id=base)],
                    ) if base == value and not required and delim:
                        required = delim
                    case ast.UnaryOp(
                        op=ast.Not(),
                        operand=ast.Call(
                            func=ast.Attribute(value=rx, attr="match" | "fullmatch"),
                            args=[ast.Name(id=subject)],
                            keywords=[],
                        ),
                    ) if subject == first and _attr(rx):
                        pass
                    case _:
                        return None
            case _:
                return None
    if (required and required != marker) or (part != value and not marker):
        return None
    return marker


def _proof(site: _Site, left: ast.Module, right: ast.Module) -> Validation | None:
    ctor = _member(left, site.owner, site.link.caller)
    validator = _member(right, site.link.target, site.check)
    if not ctor or not validator:
        return None
    owner, init = ctor
    cls, check = validator
    insertion = _insert(init, cls.name)
    guard = _guard(cls, check)
    if not insertion or not guard:
        return None
    part, exceptions, pattern, marker = guard
    # Either module can modify the same class object before construction.
    members = ("__init__", "__call__", exceptions, pattern)
    if not _imported(
        left, owner.name, insertion[0], members, site.link.target.path
    ) or not _imported(right, cls.name, "re", members):
        return None
    bindings = _bindings(cls)
    if (
        bindings[exceptions] != 1
        or bindings[pattern] != 1
        or bindings["re"]
        or any(
            isinstance(n, ast.Attribute)
            and (n.attr in members or n.attr == cls.name)
            and not isinstance(n.ctx, ast.Load)
            for scope in (owner, cls)
            for n in ast.walk(scope)
        )
    ):
        return None
    attrs = {
        _name(s.targets[0]): s.value
        for s in cls.body
        if isinstance(s, ast.Assign) and len(s.targets) == 1
    }
    match attrs.get(pattern):
        case ast.Call(func=ast.Attribute(value=ast.Name(id="re"), attr="compile"), args=[expr, *_]):
            # A pattern may concatenate fragments. Never evaluate it or the input.
            if not all(
                isinstance(n, (ast.BinOp, ast.Add, ast.Name, ast.Load))
                or isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                for n in ast.walk(expr)
            ):
                return None
        case _:
            return None
    seq = attrs.get(exceptions)
    if not isinstance(seq, ast.Tuple) or not 1 <= len(seq.elts) <= 32:
        return None
    literals = frozenset(
        _digest(marker + n.value)
        for n in seq.elts
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.isascii()
    )
    if len(literals) != len(seq.elts):
        return None
    subjects = _parts(part) & (_parts(pattern) | _parts(exceptions)) or _parts(part)
    queue = _parts(insertion[1])
    docs = _parts(
        " ".join(
            (ast.get_docstring(n, clean=False) or "")[:256].partition("\n")[0] for n in (owner, cls)
        )
    )
    return Validation(
        frozenset(map(_digest, queue)),
        frozenset(map(_digest, subjects)),
        literals,
        frozenset(map(_digest, docs)),
    )


def validator_checks(
    catalog: FileCatalog, sources: Mapping[str, str]
) -> tuple[dict[Link, Validation], dict[str, ast.Module]]:
    """Lend the parsed modules to the other source checks during setup."""
    if not sources:
        return {}, {}
    sites = _sites(catalog)
    paths = {d.path for site in sites for d in (site.owner, site.check)}
    if not sites or not paths <= sources.keys() or sum(len(sources[p]) for p in paths) > 256 * 1024:
        return {}, {}
    try:
        trees = {p: ast.parse(sources[p]) for p in paths}
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return {}, {}
    evidence = {
        site.link: proof
        for site in sites
        if (proof := _proof(site, trees[site.owner.path], trees[site.check.path]))
    }
    return evidence, trees
