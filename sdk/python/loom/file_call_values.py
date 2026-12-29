"""Check a value crossing an imported call, including callers with nested helpers."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import _COMMAND, _REPORT_REQUEST, LocationPair, paired_locations, sentences
from loom.file_lookups import _assigned, _body
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _locations
from loom.file_validators import _bindings, _digest

if TYPE_CHECKING:
    from loom.file_links import Link


class Value(NamedTuple):
    operation: str
    subject: bytes
    detail: bytes
    delimiter: str = ""


class Route(NamedTuple):
    value: Value
    link: Link


class Request(NamedTuple):
    value: Value
    owner: str = ""

    def candidate(self, link: Link) -> bool:
        caller, target = link.caller, link.target
        if (
            link.kind != "calls"
            or target.kind != "function"
            or target.qualified.count("::") != 1
            or caller.path == target.path
            or caller.kind not in ("function", "method")
        ):
            return False
        if self.value.operation == "wrap":
            return caller.qualified.count("::") == 1 and "context" in target.name.split("_")
        parts = caller.qualified.split("::")
        return len(parts) == 3 and parts[-2] == self.owner


def _report(text: str) -> bool:
    # Distinguish a description of a read from an instruction to read a file.
    text = re.sub(r"\b(i|we|can|could|still) read\b", r"\1 accessed", text, flags=re.I)
    text = re.sub(r"\b(gives?|shows?|returns?) me\b", r"\1", text, flags=re.I)
    return not (_COMMAND.search(text) or _REPORT_REQUEST.search(text))


def question(query: str) -> LocationPair | None:
    if len(query) > 256 or " and " not in query.lower():
        return None
    parts = sentences(query)
    if not parts or any(p.asked or not _report(p.text) for p in parts[:-1]):
        return None
    pair = paired_locations(parts[-1].text)
    if (
        not pair
        or re.search(r"\band\b|[./]", pair.first + " " + pair.second, re.I)
        or re.search(r"\.(?:py|pyi|js|go|ts|java|rs)\b", query, re.I)
        or _EXCLUSION.search(query)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
    ):
        return None
    if len(re.findall(r"\b(?:what|which|why|where|how|who)\b", query, re.I)) != 2 or re.search(
        r"\b(?:not|no|never|except|unless|instead|without|or|then|also|only|please|another|else|"
        r"compare|find|show|identify|list|include|give|explain)\b|n['’]t\b|[;:_()]",
        query,
        re.I,
    ):
        return None
    return LocationPair(" ".join(p.text for p in parts[:-1]), pair.first, pair.second)


def request(query: str) -> Request | None:
    pair = question(query)
    if not pair:
        return None
    left, right = pair.first.lower(), pair.second.lower()
    if (
        (
            wrapper := re.fullmatch(
                r"(?:where|how) is (?:the |a )?([a-z]+) (?:generator|iterator|stream)"
                r" (?:wrapped|enclosed)",
                left,
            )
        )
        and re.fullmatch(
            r"(?:how|where) does (?:the wrapper|it) (?:enter|prime|push|activate) (?:the"
            r" |its )?(?:current )?context before (?:the )?(?:first|initial)"
            r" (?:item|chunk|yield|value)(?: is requested)?",
            right,
        )
        and (not pair.report or wrapper[1] in pair.report.lower().split())
    ):
        return Request(Value("wrap", _digest(wrapper[1]), _digest("context")))
    # An explicit subject takes precedence over an incidental mention in the report.
    subjects = set(re.findall(r"\b[A-Z][A-Za-z]{2,}\b", pair.first.partition(" ")[2]))
    reported = set(re.findall(r"\b[A-Z][A-Za-z]{2,}\b", pair.report))
    reported.difference_update(("The", "This", "Our", "When", "With", "After", "Before"))
    if len(subjects | reported) != 1 or re.search(
        r"\b[A-Z][A-Za-z]{2,}\b", pair.second.partition(" ")[2]
    ):
        return None
    owner = next(iter(subjects or reported))
    widths = re.findall(
        r"\b([a-z]+) (?:size|length|width) (?:of|is|equals) (?:zero|0)(?![\w.-])",
        pair.report.lower(),
    )
    if (
        len(widths) == 1
        and re.fullmatch(
            r"(?:where|how) does (?:the reader|iteration|" + re.escape(owner.lower()) + r") "
            r"(?:switch to|select|choose|use) (?:the )?(?:cached|reused|saved|buffered) "
            r"(?:slices?|chunks?)",
            left,
        )
        and re.fullmatch(
            r"(?:what|which (?:function|helper|method)) (?:sets|chooses|determines) "
            r"(?:the )?(?:(?:slice|chunk|block) )?(?:length|size|width)(?: in this case)?",
            right,
        )
        and not re.search(r"\b(?:[1-9]\d*|negative|positive|non-?zero)\b", query, re.I)
    ):
        return Request(Value("slice", _digest(owner.lower()), _digest(widths[0])), owner)
    fields = re.findall(r"\b(?:has|with|using) (?:an? |the )?([a-z]+)\b", pair.report.lower())
    if (
        subjects
        and len(fields) == 1
        and re.fullmatch(
            r"(?:where|how) does [a-z]+ (?:choose|pick|select|determine) (?:the |its"
            r" )?(?:output )?key",
            left,
        )
        and re.search(r"\bnest(?:ed|ing)\b", query, re.I)
        and re.fullmatch(
            r"which (?:code|function|helper|method) (?:walks|splits|follows|traverses)"
            r" (?:the )?(?:dots?|slash(?:es)?|colons?)(?: to (?:populate|fill|write|build)"
            r" (?:the )?(?:result|output|dictionary|record))?",
            right,
        )
    ):
        marks = {
            d
            for noun, d in (("dot", "."), ("slash", "/"), ("colon", ":"))
            if re.search(rf"\b{noun}(?:es|s)?\b", right)
        }
        if len(marks) == 1:
            return Request(
                Value("nested", _digest(owner.lower()), _digest(fields[0]), marks.pop()), owner
            )
    return None


def paths(query: str, req: Request, routes: tuple[Route, ...]) -> tuple[str, ...]:
    selected = [
        (r.link.caller.path, r.link.target.path)
        for r in routes
        if req.candidate(r.link) and req.value == r.value
    ]
    return _locations(query, selected[0]) if len(selected) == 1 else ()


def _wrap(fn: ast.FunctionDef, helper: ast.FunctionDef) -> Value | None:
    # The nested generator must be the argument to the returned call.
    match _body(fn):
        case [
            *_,
            ast.FunctionDef() as inner,
            ast.Return(ast.Call(ast.Name(target), [ast.Call(ast.Name(make), [], [])], [])),
        ] if (
            target == helper.name
            and make == inner.name
            and not inner.decorator_list
            and not inner.args.args
            and not inner.args.kwonlyargs
            and not inner.args.posonlyargs
        ):
            pass
        case _:
            return None
    match _body(inner):
        case [ast.Expr(ast.YieldFrom(ast.Call(ast.Attribute(ast.Name(subject), _), _, _))), *_]:
            pass
        case _:
            return None
    if (
        subject not in {p.arg for p in fn.args.args}
        or _bindings(fn)[subject] != 1
        or _bindings(fn)[inner.name] != 1
        or _bindings(inner)[subject]
    ):
        return None
    # Advancing a different iterator cannot establish that this one entered its context.
    match _body(helper):
        case [
            setup,
            ast.FunctionDef() as wrapper,
            assignment,
            ast.Expr(ast.Call(ast.Name("next"), [ast.Name(used)], [])),
            ast.Return(ast.Name(returned)),
        ] if not wrapper.decorator_list and len(helper.args.args) == 1:
            pass
        case _:
            return None
    output, call = _assigned(assignment)
    if (
        output != used
        or output != returned
        or not output
        or wrapper.args.args
        or wrapper.args.posonlyargs
        or wrapper.args.kwonlyargs
    ):
        return None
    match call:
        case ast.Call(ast.Name(name), [], []) if name == wrapper.name:
            pass
        case _:
            return None
    if isinstance(setup, ast.Try):
        if (
            len(setup.body) != 1
            or setup.orelse
            or setup.finalbody
            or not all(
                handler.body and isinstance(handler.body[-1], (ast.Return, ast.Raise))
                for handler in setup.handlers
            )
        ):
            return None
        setup = setup.body[0]
    source, value = _assigned(setup)
    match value:
        case ast.Call(ast.Name("iter"), [ast.Name(arg)], []) if (
            arg == helper.args.args[0].arg and source
        ):
            pass
        case _:
            return None
    match _body(wrapper):
        case [
            *prefix,
            ast.With(
                [ast.withitem(ast.Name(context), None)],
                [ast.Expr(ast.Yield(ast.Constant(None))), relay],
            ),
        ]:
            pass
        case _:
            return None
    if not _primed(prefix, context, relay, source) or _bindings(wrapper)[context] != 1:
        return None
    bound = _bindings(helper)
    if (
        any(bound[n] != 1 for n in (wrapper.name, source, output, arg))
        or _bindings(wrapper)[source]
        or bound["iter"]
        or bound["next"]
    ):
        return None
    return Value("wrap", _digest(subject), _digest("context"))


def _primed(prefix: list[ast.stmt], context: str, relay: ast.stmt, source: str) -> bool:
    if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for step in prefix for n in ast.walk(step)):
        return False
    match prefix:
        case [
            ast.If(
                ast.Compare(
                    ast.NamedExpr(ast.Name(bound), ast.Call()), [ast.Is()], [ast.Constant(None)]
                ),
                [ast.Raise()],
                [],
            )
        ] if bound == context:
            pass
        case [step] if _assigned(step)[0] == context and isinstance(_assigned(step)[1], ast.Call):
            pass
        case _:
            return False
    if isinstance(relay, ast.Try) and len(relay.body) == 1 and not relay.handlers:
        relay = relay.body[0]
    match relay:
        case ast.Expr(ast.YieldFrom(ast.Name(sent))):
            return sent == source
    return False


def _width(helper: ast.FunctionDef) -> bool:
    """A nonpositive size must turn into the same buffer's length before slicing."""
    if len(helper.args.args) != 2:
        return False
    data, size = (a.arg for a in helper.args.args)
    match _body(helper):
        case [
            start,
            ast.If(condition, [change], []),
            ast.While(
                ast.Compare(ast.Name(cursor), [ast.Lt()], [limit]),
                [
                    ast.Expr(
                        ast.Yield(
                            ast.Subscript(
                                ast.Name(buf),
                                ast.Slice(
                                    ast.Name(lo),
                                    ast.BinOp(ast.Name(left), ast.Add(), ast.Name(width)),
                                    None,
                                ),
                            )
                        )
                    ),
                    ast.AugAssign(ast.Name(updated), ast.Add(), ast.Name(step)),
                ],
                [],
            ),
        ]:
            pass
        case _:
            return False
    key, initial = _assigned(start)
    field, replacement = _assigned(change)
    if (
        not isinstance(initial, ast.Constant)
        or type(initial.value) is not int
        or initial.value != 0
        or not key
        or not key == lo == left == cursor == updated
        or not size == field == width == step
        or buf != data
        or len({key, data, size}) < 3
        or _bindings(helper)["len"]
    ):
        return False
    for length in (replacement, limit):
        match length:
            case ast.Call(ast.Name("len"), [ast.Name(subject)], []) if subject == data:
                pass
            case _:
                return False
    match condition:
        case ast.BoolOp(
            ast.Or(), [ast.Compare(ast.Name(a), [ast.Is()], [ast.Constant(None)]), other]
        ) if a == size:
            condition = other
    match condition:
        case ast.Compare(ast.Name(a), [ast.LtE() | ast.Eq()], [ast.Constant(n)]):
            return a == size and type(n) is int and n == 0
    return False


def _read(expr: ast.expr | None, receiver: str) -> bool:
    match expr:
        case ast.Call(ast.Attribute(obj, "read" | "stream" | "readinto" | "receive")):
            while isinstance(obj, ast.Attribute):
                obj = obj.value
            return isinstance(obj, ast.Name) and obj.id == receiver
    return False


def _fresh(fn: ast.FunctionDef, receiver: str, field: str, locals_: set[str]) -> bool:
    assignments: dict[str, ast.expr | None] = {}
    values: list[ast.expr | None] = []
    for step in ast.walk(fn):
        if step is fn:
            continue
        match step:
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef() | ast.Lambda():
                return False
            case ast.Name(name) if name in locals_:
                return False
            case ast.Attribute(ast.Name(obj), attr) if obj == receiver and attr == field:
                return False
            case ast.Assign() | ast.AnnAssign():
                key, expr = _assigned(step)
                assignments[key] = expr
            case ast.Yield(value) | ast.YieldFrom(value):
                values.append(value)
    bound = _bindings(fn, namespace_only=True)
    return (
        bool(values)
        and not bound[receiver]
        and all(
            _read(v, receiver)
            or (
                isinstance(v, ast.Name)
                and bound[v.id] == 1
                and _read(assignments.get(v.id), receiver)
            )
            for v in values
        )
    )


def _reused(fn: ast.FunctionDef, helper: ast.FunctionDef, owner: str) -> Value | None:
    if not _width(helper) or not fn.args.args:
        return None
    match _body(fn):
        case [*_, load, build, choose, ast.If() as adjust, ast.Return(ast.Name(out))]:
            if adjust.orelse or len(adjust.body) != 1 or not isinstance(adjust.test, ast.Name):
                return None
            key, expr = _assigned(adjust.body[0])
            match expr:
                case ast.Call(ast.Name(), [ast.Name(v), *_], []) if v == key == out:
                    pass
                case _:
                    return None
        case [*_, load, build, choose, ast.Return(ast.Name(out))]:
            pass
        case _:
            return None
    cached, source = _assigned(load)
    live, fresh = _assigned(build)
    dest, choice = _assigned(choose)
    match source, choice:
        case (
            ast.Call(ast.Name(name), [ast.Attribute(ast.Name(obj), attr), ast.Name(size)], []),
            ast.IfExp(ast.Attribute(ast.Name(other), flag), ast.Name(yes), ast.Name(no)),
        ):
            pass
        case _:
            return None
    # The alternative must come from a separate, locally declared generator.
    match fresh:
        case ast.Call(ast.Name(producer), [], []):
            pass
        case _:
            return None
    if not any(
        isinstance(n, ast.FunctionDef)
        and n.name == producer
        and not n.decorator_list
        and not n.args.args
        and not n.args.posonlyargs
        and not n.args.kwonlyargs
        and outer_yield(n)
        and _fresh(n, obj, attr, {cached, live, dest})
        for n in fn.body[: fn.body.index(load)]
    ):
        return None
    params = {p.arg for p in fn.args.args[1:]}
    bound = _bindings(fn, namespace_only=True)
    if (
        bound[producer] != 1
        or name != helper.name
        or obj != other
        or obj != fn.args.args[0].arg
        or cached != yes
        or live != no
        or out != dest
        or size not in params
        or len({cached, live, dest, obj, size}) < 5
        or any(bound[v] != 1 for v in (cached, live, size, obj))
        or flag not in {attr + "_consumed", attr + "_cached", "has_" + attr.lstrip("_")}
    ):
        return None
    return Value("slice", _digest(owner.lower()), _digest(size.partition("_")[0]))


def _delimiter(helper: ast.FunctionDef) -> str:
    if len(helper.args.args) != 3:
        return ""
    data, key, value = (p.arg for p in helper.args.args)
    match _body(helper):
        case [
            ast.If(
                ast.Compare(ast.Constant(mark), [ast.In()], [ast.Name(tested)]),
                [
                    ast.Assign(
                        [ast.Tuple([ast.Name(head), ast.Name(tail)])],
                        ast.Call(
                            ast.Attribute(ast.Name(arg), "split"),
                            [ast.Constant(delim), ast.Constant(n)],
                            [],
                        ),
                    ),
                    bind,
                    *checks,
                    ast.Expr(
                        ast.Call(
                            ast.Name(recur), [ast.Name(dst), ast.Name(rest), ast.Name(passed)], []
                        )
                    ),
                ],
                [ast.Assign([ast.Subscript(ast.Name(obj), ast.Name(field))], ast.Name(written))],
            )
        ]:
            pass
        case _:
            return ""
    if (
        not isinstance(mark, str)
        or mark not in (".", "/", ":")
        or mark != delim
        or n != 1
        or type(n) is not int
        or not arg == tested == key == field
        or data != obj
        or tail != rest
        or not value == passed == written
        or recur != helper.name
        or len({data, key, value, head, tail, dst, recur}) != 7
    ):
        return ""
    if checks:
        match checks:
            case [
                ast.If(
                    ast.UnaryOp(
                        ast.Not(),
                        ast.Call(ast.Name("isinstance"), [ast.Name(child), ast.Name("dict")], []),
                    ),
                    [ast.Raise()],
                    [],
                )
            ] if child == dst:
                pass
            case _:
                return ""
    name, expr = _assigned(bind)
    match expr:
        case ast.Call(
            ast.Attribute(ast.Name(root), "setdefault"), [ast.Name(k), ast.Dict([], [])], []
        ) if root == data and name == dst and k == head:
            return mark
    return ""


def _blocks(fn: ast.FunctionDef) -> Iterator[list[ast.stmt]]:
    pending = [_body(fn)]
    while pending:
        block = pending.pop()
        yield block
        for step in block:
            if isinstance(step, (ast.If, ast.For)):
                pending.extend([step.body, step.orelse])


def _mapping(fn: ast.FunctionDef, cls: ast.ClassDef, output: str, changed: frozenset[str]) -> int:
    """An empty dictionary or a class attribute bound to the dictionary type."""
    for step in fn.body:
        target, expr = _assigned(step)
        if target != output:
            continue
        match expr:
            case ast.Dict([], []):
                return step.lineno
            case ast.Call(ast.Attribute(ast.Name(obj), field), [], []) if (
                fn.args.args
                and obj == fn.args.args[0].arg
                and _bindings(cls)[field] == 1
                and field not in changed
                and _bindings(fn, namespace_only=True)[obj] == 1
            ):
                for declaration in cls.body:
                    name, value = _assigned(declaration)
                    if name == field and isinstance(value, ast.Name) and value.id == "dict":
                        return step.lineno
    return 0


def writes(fn: ast.FunctionDef, cls: ast.ClassDef, changed: frozenset[str]) -> dict[str, str]:
    """Index adjacent key assignments once for all callees of this function."""
    match fn.body[-1]:
        case ast.Return(ast.Name(output)):
            pass
        case _:
            return {}
    start = _mapping(fn, cls, output, changed)
    if not start:
        return {}
    seen: dict[str, str] = {}
    for group in _blocks(fn):
        for prior, stmt in zip(group, group[1:], strict=False):
            match stmt:
                case ast.Expr(
                    ast.Call(ast.Name(name), [ast.Name(dst), ast.Name(key), ast.Name()], [])
                ) if dst == output and prior.lineno > start:
                    target, expr = _assigned(prior)
                    match expr:
                        case ast.BoolOp(
                            ast.Or(), [ast.Attribute(ast.Name(), attr), ast.Name()]
                        ) if target == key:
                            seen[name] = attr
    if not seen or _bindings(fn, namespace_only=True)[output] != 1:
        return {}
    return seen


def references(fn: ast.FunctionDef) -> Counter[str] | None:
    """Reject a nested function that can redirect a write to its caller."""
    refs: Counter[str] = Counter()
    for n in ast.walk(fn):
        if isinstance(n, (ast.Nonlocal, ast.Global)):
            return None
        if isinstance(n, ast.Name):
            refs[n.id] += 1
    return refs


def outer_yield(fn: ast.FunctionDef) -> bool:
    """Nested generators do not make the enclosing function a generator."""
    pending: list[ast.AST] = list(fn.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            # Decorators, bases and defaults run in the enclosing scope.
            pending.extend(
                child
                for child in ast.iter_child_nodes(node)
                if not isinstance(child, ast.stmt) and child is not node.body
            )
        else:
            pending.extend(ast.iter_child_nodes(node))
    return False


def inspect(
    fn: ast.FunctionDef,
    cls: ast.ClassDef | None,
    helper: ast.FunctionDef,
    keys: Callable[[ast.FunctionDef, ast.ClassDef], dict[str, str]],
) -> Value | None:
    if (
        fn.decorator_list
        or helper.decorator_list
        or helper.args.kwonlyargs
        or helper.args.posonlyargs
        or helper.args.vararg
        or helper.args.kwarg
    ):
        return None
    if cls is None:
        return _wrap(fn, helper) if "context" in helper.name.split("_") else None
    if cls.decorator_list:
        return None
    if len(helper.args.args) == 2:
        return _reused(fn, helper, cls.name)
    if (
        len(helper.args.args) == 3
        and (mark := _delimiter(helper))
        and (field := keys(fn, cls).get(helper.name))
    ):
        return Value("nested", _digest(cls.name.lower()), _digest(field), mark)
    return None


def overloads(
    tree: ast.Module, fn: ast.FunctionDef, writes: Mapping[str, int], redirected: frozenset[str]
) -> int:
    """Only adjacent signatures from typing can precede the concrete definition."""
    count = writes[fn.name] - 1
    if count <= 0:
        return 0
    end = tree.body.index(fn)
    if end < count:
        return 0
    modules: set[str] = set()
    names: set[str] = set()
    for entry in tree.body[: end - count]:
        if isinstance(entry, ast.Import):
            modules.update(a.asname or a.name for a in entry.names if a.name == "typing")
        if isinstance(entry, ast.ImportFrom) and entry.module == "typing" and not entry.level:
            names.update(a.asname or a.name for a in entry.names if a.name == "overload")
    for entry in tree.body[end - count : end]:
        match entry:
            case ast.FunctionDef(name, params, [ast.Expr(ast.Constant(value))], [decorator]) if (
                name == fn.name
                and value is Ellipsis
                and not params.defaults
                and not any(params.kw_defaults)
            ):
                pass
            case _:
                return 0
        match decorator:
            case ast.Name(label) if label in names:
                pass
            case ast.Attribute(ast.Name(label), "overload") if label in modules:
                pass
            case _:
                return 0
        if writes[label] != 1 or label in redirected:
            return 0
    return count
