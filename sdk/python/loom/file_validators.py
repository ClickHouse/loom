"""Connect a constructor's first check to a pattern exception in its namesake."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_links import Link
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _locations, _parts

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


class _Site(NamedTuple):
    owner: _Declaration
    link: Link
    check: _Declaration


def _package(path: str) -> str:
    return path.rpartition("/")[0] + "/__init__.py"


def _candidate_calls(catalog: FileCatalog) -> list[Link]:
    """Find possible endpoints for a source check. Never publish them as catalog links."""
    files = set(catalog.source_paths)
    if not files or any(not p.endswith(".py") for p in files):
        return []
    checks = {d.qualified for d in catalog._owners.get("__call__", ())}
    pairs = []
    for init in catalog._owners.get("__init__", ()):
        parts = init.qualified.split("::")
        if len(parts) != 3 or init.kind not in ("function", "method"):
            continue
        owners = catalog._owners.get(parts[1], ())
        if len(owners) != 2:
            continue
        for target in owners:
            if (
                target.path != init.path
                and target.qualified + "::__call__" in checks
                and _package(target.path) in files
                and target.path[:-3] + "/__init__.py" not in files
                and not target.path.endswith("/__init__.py")
            ):
                pairs.append(Link(init, target, "calls"))
                if len(pairs) > 8:
                    return []
    return pairs


def _sites(catalog: FileCatalog) -> list[_Site]:
    """Require two distinct top-level classes with the indicated roles."""
    calls = [e for e in catalog._links if e.kind == "calls" and e.caller.name == "__init__"]
    if catalog._links_omitted:
        calls = _candidate_calls(catalog)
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
    split: bool


_LITERAL = re.compile(r"""(?<![\w.])(?:(['"`])([\w-]+)\1|([@#~:!$%][\w-]+))(?![\w-]|\.\w)""")
_PATTERN = re.compile(r"\b(?:pattern|regex|regexp|regular expression)\b", re.I)
_INTERNAL = re.compile(
    r"\b(?:built[- ]?in|internal|default|automatic|standard|its own)\b|#'s own\b"
)
_RELATIVE = re.compile(r" (?:before|ahead of|first in|in front of|at the front of|prior to) ")
_FRONT = re.compile(r" (?:first|at the front),?$")
_QUEUE = re.compile(
    r"(?:(?:my(?: own| custom)?|(?:the )?(?:user(?:[- ](?:provided|supplied|defined))?"
    r"|custom)|the) )?([a-z]{3,})"
    r"(?: (?:that )?i(?:'ve)? (?:provide|supply|pass|add|provided|supplied|passed|added)(?: in)?)?"
)
_LOCATION = re.compile(r"(?:where(?:'s| is| does)?|(?:which|what) (?:method|function|line|code)) ")
_PLACE = re.compile(
    r"(?:^| )(?:(?:insert|put|place|add|schedule|register|make|run)s?|arrange for)$"
)
_PLACED = re.compile(
    r"(?:inserted|put|placed|added|registered|scheduled|set|made)?(?: ?(?:to )?(?:run|execute)s?)?"
)
_NAMED = r"(?:(?:the|an?|my) )?#"
# An arbitrary word after the class name could negate or qualify the verb.
_OWNER = re.compile(
    rf"{_NAMED}|it|(?:{_NAMED}|the) (field|validator|filter|checker|rule|schema|constraint)"
)
_TARGET = re.compile(
    r"(?:(?:the|its|an?) )?(?:(?:usual|normal|default|standard) )?(?:([a-z]{3,}) )?"
    r"(?:pattern|regex|regexp|regular expression)(?: check)?"
)


def _precedence(clause: str) -> tuple[str, str] | None:
    """Bind the built-in operation to the sequence *after* the ordering relation."""
    location = _LOCATION.match(clause)
    if not location:
        return None
    left, *right = _RELATIVE.split(clause[location.end() :])
    if len(right) > 1 or not (right or _FRONT.search(left)):
        return None
    left = _FRONT.sub("", left)
    internal = _INTERNAL.search(left)
    if not internal or re.search(r"\b(?:user|custom|provided)\b", left):
        return None
    actor = re.sub(r"(?:^| )(?:its|the|an?|#'s) $", "", left[: internal.start()]).strip()
    verb = _PLACE.search(actor)
    if verb:
        actor = actor[: verb.start()]
    kind = ""
    if actor:
        if not verb or not (owner := _OWNER.fullmatch(actor)):
            return None
        kind = owner[1] or ""
    operation, _, action = left[internal.end() :].strip().partition(" ")
    if (
        not re.fullmatch("[a-z]{3,}", operation)
        or not (verb or action)
        or not _PLACED.fullmatch(action)
    ):
        return None
    if not right:
        return operation, kind
    target = _QUEUE.fullmatch(right[0])
    if not target or (
        operation not in ("check", "validation") and _parts(operation) != _parts(target[1])
    ):
        return None
    return target[1], kind


# The auxiliary changes the direction of the predicate. "Doesn't match"
# says nothing about whether the check runs.
_BYPASS = re.compile(
    r" (?P<active>(?:to )?(?:skip|bypass|avoid)) | (?P<exempt>exempt from) |"
    r" (?P<get>get (?:skipped|bypassed) for) |"
    r" (?P<passive>skipped for|bypassed for) | (?P<from>from) |"
    r" (?P<unneeded>(?:have|need) to match) | (?P<unchecked>checked against) "
)
_AUX = {
    "active": {"can", "does", "could", "lets", "allows", "enables"},
    "exempt": {"is", "makes"},
    "passive": {"is"},
    "get": {"does", "can"},
    "from": {"exempts"},
    "unneeded": {"doesn't", "does not"},
    "unchecked": {"isn't", "is not"},
}
_VALUE = re.compile(
    r"(?:(?:an?|the|this|that|my|its) )?([a-z]{3,})"
    r"(?: (ending (?:in|with)|that ends (?:in|with)))?(?: @)?"
)


def _value(phrase: str) -> tuple[str, str] | None:
    """An input ending in a literal can have a different name from its checked part."""
    if phrase in ("@", "it"):
        return "", ""
    if not (value := _VALUE.fullmatch(phrase)):
        return None
    if value[2]:
        return ("", value[1]) if phrase.endswith(" @") else None
    return value[1], ""


def _predicate(subject: str, pattern: str) -> tuple[str, str] | None:
    value = _value(subject)
    target = _TARGET.fullmatch(pattern)
    if not value or not target or (target[1] and value[0] and target[1] != value[0]):
        return None
    return target[1] or value[0], value[1]


def _exception(clause: str) -> tuple[str, str] | None:
    question, _, rest = clause.partition(" ")
    if question not in ("why", "what", "how", "where") or not (verb := _BYPASS.search(rest)):
        return None
    left, right = rest[: verb.start()], rest[verb.end() :]
    aux, _, subject = left.partition(" ")
    if subject.startswith("not "):
        aux, subject = aux + " not", subject[4:]
    if not verb.lastgroup or aux not in _AUX[verb.lastgroup]:
        return None
    if verb.lastgroup in ("passive", "get"):
        subject, right = right, subject
    return _predicate(subject, right)


_GOAL = re.compile(
    r"^(?:i(?:'m| am) also (?:trying|looking) to |i (?:also )?want to )?"
    r"(?:understand|see|know|find out) (?=(?:why|how|where|which|what) )"
)
_WHEN = re.compile(r"^when |,? when ")
_CONTRAST = re.compile(r",? (?:even (?:when|if|though)|although) ")
_MISMATCH = re.compile(r" (?:does(?:n't| not) match|fails to match) ")
_ACCEPTANCE = re.compile(r" (?:accepts? (.+)|lets? (.+) through)$")


def _accepted(clause: str) -> tuple[str, str, str] | None:
    """Keep the receiver, the checked part and the complete input distinct."""
    if "@" not in clause or not (action := _ACCEPTANCE.search(clause)):
        return None
    owner = _OWNER.fullmatch(clause[: action.start()])
    value = _value(action[1] or action[2])
    if not owner or not value:
        return None
    return owner[1] or "", value[0], value[1]


class _Request(NamedTuple):
    queue: str
    subject: str
    terms: set[str]
    reverse: bool
    ending: bool


def _request(query: str, owner: str) -> _Request | None:
    """The literal and its owner can be stated once, in either a report or a request."""
    report = None
    contrast = None
    clauses: list[str] = []
    for sentence in sentences(query):
        text = re.sub(rf"\b{re.escape(owner)}\b", "#", sentence.action).lower()
        text = re.sub(r"^(?:for|in) #,? | (?:in|for) #$", "", " ".join(text.split()))
        for clause in re.split(r",? and ", text):
            clause = _GOAL.sub("", clause)
            # Only an acceptance tied to a failed match implies a bypass.
            if link := _CONTRAST.search(clause):
                failed = _MISMATCH.split(clause[link.end() :])
                why = re.match(r"(?:why|how) (?:(?:does|can) )?", clause)
                if not why or len(failed) != 2 or not (contrast := _predicate(*failed)):
                    return None
                clauses.append(clause)
                clause = clause[why.end() : link.start()]
            outcome = _accepted(clause)
            if not outcome and not link:
                clauses.append(clause)
                continue
            if not outcome or report or (sentence.asked and not link):
                return None
            report = outcome
    if len(clauses) != 2:
        return None
    reverse = bool(_RELATIVE.search(clauses[1]) or _FRONT.search(clauses[1]))
    order, bypass = clauses[::-1] if reverse else clauses
    # A condition can supply the accepted input, never the exception itself.
    if not contrast and (when := _WHEN.search(bypass)):
        condition = bypass[when.end() :]
        if when.start():
            bypass = bypass[: when.start()]
        else:
            condition, _, bypass = condition.partition(", ")
        if report or not (report := _accepted(condition)):
            return None
    priority = _precedence(order)
    exempt = contrast or _exception(bypass)
    if not priority or not exempt:
        return None
    subjects = {s for s in (exempt[0], report[1] if report else "") if s}
    if len(subjects) != 1:
        return None
    terms = _parts(priority[1])
    if report:
        terms.update(_parts(report[0]))
    ending = exempt[1] or (report[2] if report else "")
    if ending not in ("input", "inputs", "value", "values"):
        terms.update(_parts(ending))
    return _Request(priority[0], subjects.pop(), terms, reverse, bool(ending))


def validation_paths(
    catalog: FileCatalog, query: str, evidence: Mapping[Link, Validation] | None = None
) -> tuple[str, ...]:
    """Require a known constructor and both the precedence and exception roles."""
    if (
        (not catalog._links and not catalog._links_omitted)
        or len(query) > 256
        or not _PATTERN.search(query)
        or any(not m.path.endswith(".py") for m in catalog._modules)
    ):
        return ()
    markers = list(_LITERAL.finditer(query))
    if len(markers) != 1 or not markers[0][0].isascii():
        return ()
    marker = markers[0]
    text = query[: marker.start()] + "@" + query[marker.end() :]
    if (
        not re.fullmatch("[a-zA-Z ,.?@'’-]+", text)
        or text.count("@") != 1
        or _OTHER_INTENT.search(text)
        or _EXCLUSION.search(text)
        or re.search(r"\b(?:or|never|instead|after|without)\b", text, re.I)
    ):
        return ()
    names = set(re.findall(r"\b[A-Z]\w+\b", text)) & catalog._owners.keys()
    found = [s.link for s in _sites(catalog) if names == {s.owner.name}]
    if len(found) != 1 or not (request := _request(text, found[0].target.name)):
        return ()
    link = found[0]
    paths = (link.caller.path, link.target.path)
    if evidence is not None:
        proof = evidence.get(link)
        if (
            not proof
            or _digest(marker[2] or marker[3]) not in proof.literals
            or (request.ending and not proof.split)
            or proof.sequence.isdisjoint(map(_digest, _parts(request.queue)))
            or proof.subject.isdisjoint(map(_digest, _parts(request.subject)))
            or not proof.terms.issuperset(map(_digest, request.terms - _parts(link.target.name)))
        ):
            return ()
    return _locations(query, paths[::-1] if request.reverse else paths)


def _defaults(args: ast.arguments) -> list[ast.expr]:
    return [*args.defaults, *(d for d in args.kw_defaults if d is not None)]


def _bindings(
    scope: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    namespace_only: bool = False,
) -> Counter[str]:
    """Count writes in this namespace without visiting unrelated methods."""
    names: Counter[str] = Counter()
    pending: list[ast.AST] = list(ast.iter_child_nodes(scope))
    while pending:
        n = pending.pop()
        if namespace_only:
            # Default expressions run in this scope. Comprehension
            # targets and lambda parameters belong to a nested scope.
            if isinstance(n, ast.Lambda):
                pending.extend(_defaults(n.args))
                continue
            if isinstance(n, ast.comprehension):
                pending.append(n.iter)
                pending.extend(n.ifs)
                continue
            if isinstance(n, ast.AnnAssign) and n.value is None:
                # An annotation does not store a value, but Python evaluates
                # the receiver or subscript of a non-name target.
                if not isinstance(n.target, ast.Name):
                    pending.append(n.target)
                pending.append(n.annotation)
                continue
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names[n.name] += 1
            # Annotations can also execute in the containing scope.
            pending.extend(n.decorator_list)
            if isinstance(n, ast.ClassDef):
                pending.extend(n.bases)
                pending.extend(n.keywords)
            else:
                pending.extend(
                    a.annotation
                    for a in ast.iter_child_nodes(n.args)
                    if isinstance(a, ast.arg) and a.annotation is not None
                )
                if n.returns is not None:
                    pending.append(n.returns)
                pending.extend(_defaults(n.args))
            continue
        # The context of a name or attribute has no children. Only the
        # receiver expression of an attribute can contain further writes.
        if isinstance(n, ast.Name):
            if not isinstance(n.ctx, ast.Load):
                names[n.id] += 1
            continue
        if isinstance(n, ast.Attribute):
            if not namespace_only and not isinstance(n.ctx, ast.Load):
                names[n.attr] += 1
            pending.append(n.value)
            continue
        if isinstance(n, ast.Constant) or not n._fields:
            continue
        if isinstance(n, ast.arg):
            names[n.arg] += 1
        elif isinstance(n, ast.alias):
            names[n.asname or n.name.split(".")[0]] += 1
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names[n.rest] += 1
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            names[n.name] += 1
        pending.extend(ast.iter_child_nodes(n))
    return names


def _member(
    tree: ast.Module,
    cls: _Declaration,
    row: _Declaration,
    *,
    bindings: Callable[[ast.ClassDef], Counter[str]] = _bindings,
    allow_property: bool = False,
) -> tuple[ast.ClassDef, ast.FunctionDef] | None:
    owner = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls.name), None)
    if not owner or bindings(owner)[row.name] != 1:
        return None
    fn = next(
        (n for n in owner.body if isinstance(n, ast.FunctionDef) and n.name == row.name), None
    )
    if not fn or fn.args.posonlyargs or not fn.args.args or fn.args.args[0].arg != "self":
        return None
    if owner.decorator_list or (
        fn.decorator_list
        and not (
            allow_property
            and len(fn.decorator_list) == 1
            and _name(fn.decorator_list[0]) == "property"
            and not bindings(owner)["property"]
        )
    ):
        return None
    for node, expected in ((owner, cls), (fn, row)):
        if (node.lineno, node.end_lineno) != (expected.start, expected.end):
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


def _proof(
    site: _Site, left: ast.Module, right: ast.Module, *, inferred: bool
) -> Validation | None:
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
            for scope in ((left, right) if inferred else (owner, cls))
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
        bool(marker),
    )


def _sibling_import(
    site: _Site, trees: Mapping[str, ast.Module], sources: Mapping[str, str]
) -> bool:
    """A package export or a different import root can mask the sibling module."""
    path = site.link.target.path
    package, _, name = path[:-3].rpartition("/")
    if not name.isidentifier() or not package:
        return False
    # Without a recorded edge, do not infer which object a dynamic write targets.
    for module in (trees[site.owner.path], trees[path]):
        if any(
            isinstance(n, ast.Global)
            or (
                isinstance(n, ast.Name)
                and n.id in {"setattr", "delattr", "vars", "globals", "locals", "exec", "eval"}
            )
            or (
                isinstance(n, ast.Attribute)
                and n.attr in {"__dict__", "__setattr__", "__delattr__"}
            )
            for n in ast.walk(module)
        ):
            return False
    root = trees[_package(path)]
    if _bindings(root).keys() & {name, "*", "__getattr__"}:
        return False
    for stmt in root.body:
        match stmt:
            case ast.Import() | ast.ImportFrom() | ast.Expr(value=ast.Constant(value=str())):
                continue
            case ast.Assign(targets=[ast.Name("__all__")], value=ast.List(elts=values)) if all(
                isinstance(n, ast.Constant) and isinstance(n.value, str) for n in values
            ):
                continue
            case _:
                return False
    # The constructor proof checks the actual receiver alias and its binding.
    # Here require the import to resolve within this exact package as well.
    for stmt in trees[site.owner.path].body:
        if isinstance(stmt, ast.ImportFrom) and any(a.name == name for a in stmt.names):
            if stmt.level:
                if stmt.level != 1 or stmt.module is not None:
                    return False
            else:
                relative = package.removeprefix("src/")
                if stmt.module != relative.replace("/", "."):
                    return False
                # Either the repository or its source directory could be the import root.
                root_name = relative.split("/", 1)[0]
                other = root_name if relative != package else "src/" + root_name
                if other + ".py" in sources or any(p.startswith(other + "/") for p in sources):
                    return False
    return True


def validator_checks(
    catalog: FileCatalog, sources: Mapping[str, str]
) -> tuple[dict[Link, Validation], dict[str, ast.Module]]:
    """Lend the parsed modules to the other source checks during setup."""
    if not sources:
        return {}, {}
    sites = _sites(catalog)
    paths = {d.path for site in sites for d in (site.owner, site.check)}
    if catalog._links_omitted:
        paths.update(_package(site.check.path) for site in sites)
    if not sites or not paths <= sources.keys() or sum(len(sources[p]) for p in paths) > 256 * 1024:
        return {}, {}
    try:
        trees = {p: ast.parse(sources[p]) for p in paths}
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return {}, {}
    evidence = {
        site.link: proof
        for site in sites
        if (not catalog._links_omitted or _sibling_import(site, trees, sources))
        and (
            proof := _proof(
                site,
                trees[site.owner.path],
                trees[site.check.path],
                inferred=catalog._links_omitted,
            )
        )
    }
    return evidence, trees
