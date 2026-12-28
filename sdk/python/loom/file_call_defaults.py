"""Connect a reported default with the assignment of an imported helper's result."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from loom.file_flow_roles import _stops
from loom.file_intent import paired_locations, simple_report
from loom.file_lookups import _assigned, _body
from loom.file_selection import (
    _EXCLUSION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _ordered_anchors,
)
from loom.file_validators import _digest, _name

if TYPE_CHECKING:
    from loom.file_links import Link

# A literal can be more informative than a method name. Match it in the
# expression that determines the value, not in the surrounding documentation.
_LITERAL = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+")
_SETTING = re.compile(r"(?<!\S)([A-Z][A-Z0-9]*_[A-Z0-9_]+)=[a-zA-Z0-9]+(?= |,|$)")
_MEDIA = re.compile(
    r"(?<!\S)(text|application|audio|video|image|message|multipart)/[a-z0-9+.-]+ "
    r"(?:without (?:a |an |the )?|with no )([a-z]+)(?= |,|$)"
)
_DEFAULT = re.compile(
    r"(?:which (?:code|helper|function) (?:picks|selects|returns|chooses) (?:the|that|this) default"
    r"|where is (?:the|that|this) default (?:selected|chosen|returned))"
)
_VALUE = r"(?:it|that value|the result)"
_ASSIGN = re.compile(
    rf"(?:which (?:code|function|method) (?:assigns|writes|applies|sets) {_VALUE} "
    rf"|where is {_VALUE} (?:(?:assigned|written|applied|set) )?)"
    r"(?:to|on) (?:the |a )?(?:newly (?:built|created) |new )?([a-z]+)"
)
_READ = re.compile(
    r"where is (?:that|the|this) (environment )?(?:variable|value|setting) "
    r"(?:read|interpreted|parsed)"
)
_ACTOR = r"(?:the )?((?:command-line )?[a-z]+)"
_OPTION = re.compile(
    rf"(?:(?:how|where) does {_ACTOR} (?:use|apply)|what does {_ACTOR} do with) {_VALUE} "
    r"(?:when|if) (?:I (?:omit|leave out) (?:the )?([a-z]+)(?: flag| option)?|"
    r"(?:the )?([a-z]+)(?: flag| option)? is (?:omitted|missing))"
)
_IN_ENV = re.compile(r"in (?:the|my|our) environment(?:, (.+))?")
_UNREAD = re.compile(
    r"^(?:I|We) (?:have not|haven't) read the (?:body|payload|content|input) "
    r"(?:yet |yet, )?(?:and|but) "
)
_SCOPE = re.compile(
    r"\b(?:under|within|outside|inside|path|directory|folder|module|package|revision|branch|"
    r"repo|repository|tests?|examples?|instead|elsewhere|only|except|excluding|never|not|cannot|also|"
    r"unrelated|another|both|extra|other|using|versus|against|commit|checkout|no|or|"
    r"excludes?|additional|require[sd]?|requested|must|should|needed|mandatory|"
    r"helpers?|functions?|callers?|files|wants?|sought|"
    r"wrong|different|without|unless|either|neither|nor)\b|n't\b",
    re.I,
)


class Default(NamedTuple):
    value: bytes
    receiver: bytes
    subject: frozenset[bytes] = frozenset()


class Request(NamedTuple):
    default: Default
    locations: str

    def matches(self, actual: Default) -> bool:
        return (
            actual.value == self.default.value
            and actual.receiver == self.default.receiver
            and self.default.subject <= actual.subject
        )


def request(query: str) -> Request | None:
    pair = paired_locations(query)
    if not pair or not pair.report or not query.endswith("?") or _OTHER_OWNER.search(query):
        return None
    report, first, second = pair
    if _DEFAULT.fullmatch(first.lower()) and (assign := _ASSIGN.fullmatch(second.lower())):
        media = _MEDIA.search(report)
        values = [
            w
            for w in report.replace(",", " ").split()
            if _LITERAL.fullmatch(w) and any(c.isdigit() for c in w)
        ]
        if not media or len(values) != 1 or len(_MEDIA.findall(report)) != 1:
            return None
        if not re.search(
            rf"(?<!\S){assign[1]} (?:already )?(?:uses|shows|says|reports|has|contains) "
            rf"{re.escape(values[0])}(?= |,|$)",
            report,
        ):
            return None
        report = report.replace(media[0], "content", 1).replace(values[0], "value", 1)
        report = re.sub(r"\bbefore I read the ([a-z]+)$", r"before reading the \1", report)
        # An unread body describes when the default was visible. Never
        # remove a negation attached to the value or its assignment.
        report = _UNREAD.sub("", report)
        report = re.sub(r", (?:yet|although|even though) ", ", ", report)
        choice = Default(_digest(":".join((media[1], media[2], values[0]))), _digest(assign[1]))
    elif (read := _READ.fullmatch(first.lower())) and (option := _OPTION.fullmatch(second)):
        setting = _SETTING.search(report)
        if not setting or len(_SETTING.findall(report)) != 1:
            return None
        before, after = report[: setting.start()], report[setting.end() :]
        # Either the report or the question must identify the environment.
        if before == "With " and (env := _IN_ENV.fullmatch(after.removeprefix(" "))):
            report = env[1] or ""
        elif read[1] and (
            prefix := re.fullmatch(r"(?:(After|When) )?(?:I|[Ww]e) (?:set|export) ", before)
        ):
            if after and not after.startswith(", "):
                return None
            report = after[2:] if prefix[1] and after else prefix[0] + "the setting" + after
        else:
            return None
        if re.match(r"^[a-z]{3,}ing (?:a|an|the) ", report):
            report = "The " + report

        subject = (option[1] or option[2]).replace("command-line", "cli")
        required = frozenset(
            _digest(word) for word in subject.split() if word not in {"caller", "code"}
        )
        choice = Default(_digest(setting[1]), _digest(option[3] or option[4]), required)
    else:
        return None
    if report and (
        not simple_report(report)
        or _SCOPE.search(report)
        or _ordered_anchors(report)
        or _EXCLUSION.search(report)
        or _OTHER_INTENT.search(report)
    ):
        return None
    return Request(choice, pair.first + " and " + pair.second + "?")


class Policy(NamedTuple):
    key: bytes
    # A named parameter supplies the parser input. The environment reader
    # takes no argument.
    parameter: str


def _parsed_pair(body: list[ast.stmt], parameter: str) -> tuple[str, str] | None:
    """Trace one parser call to its input, directly or through a mapping key."""
    match body:
        case [stmt]:
            source = parameter
        case [
            ast.Assign(
                [ast.Name(source)],
                ast.Call(ast.Attribute(ast.Name(obj), "get"), [ast.Constant(str())], []),
            ),
            ast.If(ast.UnaryOp(ast.Not(), ast.Name(tested)), [ast.Return(ast.Constant(None))], []),
            stmt,
        ] if tested == source and obj == parameter:
            pass
        case _:
            return None
    match stmt:
        case ast.Assign(
            [ast.Tuple([ast.Name(media), ast.Name(attrs)])],
            ast.Call(ast.Name(), [ast.Name(value)], []),
        ) if value == source and media != attrs:
            return media, attrs
    return None


def _literal_default(body: list[ast.stmt], parameter: str) -> bytes:
    # Both gates refer to the same parsed input. The first returns an
    # explicit setting and the next supplies the missing value.
    for pos in (1, 3):
        if len(body) < pos + 2 or not (pair := _parsed_pair(body[:pos], parameter)):
            continue
        match body[pos : pos + 2]:
            case [
                ast.If(
                    ast.Compare(ast.Constant(str(key)), [ast.In()], [ast.Name(attrs)]),
                    [ast.Return(selected)],
                    [],
                ),
                ast.If(
                    ast.Compare(ast.Constant(str(group)), [ast.In()], [ast.Name(media)]),
                    [ast.Return(ast.Constant(str(value)))],
                    [],
                ),
            ] if (
                (media, attrs) == pair
                and key.isascii()
                and group.isascii()
                and _LITERAL.fullmatch(value)
            ):
                pass
            case _:
                continue
        if (
            isinstance(selected, ast.Call)
            and isinstance(selected.func, ast.Attribute)
            and selected.func.attr == "strip"
            and not selected.keywords
            and len(selected.args) <= 1
            and all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in selected.args)
        ):
            selected = selected.func.value
        match selected:
            case ast.Subscript(ast.Name(obj), ast.Constant(field)) if obj == attrs and field == key:
                return _digest(":".join((group, key, value)))
    return b""


def _returned(result: ast.expr | None, name: str) -> bool:
    match result:
        case ast.Call(ast.Name("bool"), [inner], []):
            result = inner
    if _name(result) == name:
        return True
    match result:
        case ast.BoolOp(
            ast.And(),
            [
                ast.Name(first),
                ast.Compare(
                    ast.Call(ast.Attribute(ast.Name(other), "lower" | "casefold"), [], []),
                    [ast.In() | ast.NotIn()],
                    [ast.Set(items) | ast.Tuple(items) | ast.List(items)],
                ),
            ],
        ) if first == other == name and items:
            return all(isinstance(i, ast.Constant) and isinstance(i.value, str) for i in items)
    return False


def policy(fn: ast.FunctionDef) -> Policy | None:
    if (
        fn.decorator_list
        or fn.args.vararg
        or fn.args.kwarg
        or fn.args.posonlyargs
        or fn.args.kwonlyargs
    ):
        return None
    body = _body(fn)
    if len(fn.args.args) == 1:
        param = fn.args.args[0].arg
        if default := _literal_default(body, param):
            return Policy(default, param)
    elif not fn.args.args and len(body) == 2 and isinstance(body[1], ast.Return):
        name, expr = _assigned(body[0])
        if not name or name in {"os", "bool"} or not _returned(body[1].value, name):
            return None
        match expr:
            case ast.Call(
                ast.Attribute(ast.Attribute(ast.Name("os"), "environ"), "get"),
                [ast.Constant(str(key))],
                [],
            ) if re.fullmatch(r"[A-Z][A-Z0-9_]+", key):
                return Policy(_digest(key), "")
    return None


def _called(call: ast.expr | None, name: str, arity: int) -> bool:
    return (
        isinstance(call, ast.Call)
        and _name(call.func) == name
        and len(call.args) == arity
        and not call.keywords
    )


def _receiver(body: list[ast.stmt], name: str, bindings: Mapping[str, int], parameter: str) -> str:
    if not body or not isinstance(body[-1], ast.Return):
        return ""
    returned = _name(body[-1].value)
    if any(_stops(stmt) for stmt in body[:-1]):
        return ""
    created = False
    for stmt in body[:-1]:
        local, value = _assigned(stmt)
        if (
            local
            and isinstance(value, ast.Call)
            and local == returned
            and _name(value.func).lower() == local.lower()
            and bindings.get(local) == 1
        ):
            created = True
        match stmt:
            case ast.Assign(
                [ast.Attribute(ast.Name(owner), field)],
                ast.Call(args=[ast.Attribute(ast.Name(source), attr)]) as call,
            ):
                if (
                    owner == source
                    and attr == parameter
                    and bindings.get(field) == 1
                    and owner == returned
                    and created
                    and _called(call, name, 1)
                    and field in name.split("_")
                ):
                    return owner
    return ""


def _passes(step: ast.stmt) -> bool:
    """Before the option check, reject an earlier return on the missing input."""
    if isinstance(step, ast.Try):
        # The call can follow a successful setup even if failure raises.
        return all(_passes(stmt) for stmt in (*step.body, *step.orelse, *step.finalbody))
    if isinstance(step, ast.If) and any(
        isinstance(part, (ast.Return, ast.Raise)) for part in ast.walk(step)
    ):
        return False
    return not _stops(step)


def _option(
    fn: ast.FunctionDef, name: str, bindings: Mapping[str, int]
) -> tuple[str, str, int] | None:
    params = {p.arg for p in fn.args.args + fn.args.kwonlyargs}
    for pos, (stmt, guard) in enumerate(pairwise(fn.body)):
        if not _passes(stmt):
            break
        local, value = _assigned(stmt)
        if not local or bindings.get(local) != 1 or not _called(value, name, 0):
            continue
        match guard:
            case ast.If(ast.Compare(ast.Name(arg), [ast.Is()], [ast.Constant(None)]), [assign], []):
                target, ref = _assigned(assign)
                if (
                    arg in params
                    and bindings.get(arg) == 2
                    and target == arg
                    and _name(ref) == local
                ):
                    return arg, local, pos + 2
    return None


def consumption(
    link: Link, fn: ast.FunctionDef, source: Policy, bindings: Mapping[str, int]
) -> Default | None:
    name = link.target.name
    if bindings.get(name):
        return None
    if source.parameter:
        if receiver := _receiver(_body(fn), name, bindings, source.parameter):
            return Default(source.key, _digest(receiver.lower()))
    elif usage := _option(fn, name, bindings):
        option, local, begin = usage
        words = {link.caller.path.rsplit("/", 1)[-1][:-3], fn.name}
        passed = False
        for step in fn.body[begin:]:
            if isinstance(step, (ast.Expr, ast.Return)) and isinstance(step.value, ast.Call):
                call = step.value
                names = {_name(arg) for arg in call.args} | {
                    _name(kw.value) for kw in call.keywords
                }
                if local in names or option in names:
                    words.add(_name(call.func))
                passed |= option in names
            if isinstance(step, ast.Return):
                passed |= _name(step.value) == option
            if not _passes(step):
                break
        if passed:
            return Default(
                source.key,
                _digest(option),
                frozenset(_digest(part) for w in words for part in w.split("_") if part),
            )

    return None
