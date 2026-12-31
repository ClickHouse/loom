"""Bind a Python decode handler and a second class operation to their own methods."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_class_operands import _barriers, _constant_guard
from loom.file_conflicts import only_implementation
from loom.file_intent import sentences, simple_report
from loom.file_keyed_records import private_member, replacements
from loom.file_scoped_pairs import (
    directories_agree,
    indexed_class,
    indexed_method,
    restricted_location,
)
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _locations, class_request
from loom.file_subjects import _scope
from loom.file_validators import _bindings, _digest, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog
    from loom.file_scoped_pairs import Method

_OWNER = r"([A-Z][A-Za-z0-9_]*)"
_ACTION = rf"(?i:how|where) does {_OWNER} "
_FAILURE = re.compile(
    rf"{_ACTION}(?:report|signal|raise|handle) (?:an? )?decod(?:e|ing) (?:failure|error)"
)
_PREFIX = re.compile(
    rf"{_ACTION}(?:test|check) (?:for a match at the (?:start|beginning) of "
    r"(?:the )?(?:text|input|string)|"
    r"(?:if|whether) (?:the )?(?:text|input|string) (?:starts|begins) with a match)"
)
_ORIGIN = re.compile(
    rf"{_ACTION}(?:get|take|read|pull|copy|obtain) (the|that|this) ([a-z]+)(?: from)?"
)
_CODEC = r"(?i:utf[-_]?(?:8|16|32)|(?:us[-_])?ascii|latin[-_]?1|iso[-_]?8859[-_]1)"
_REPORTED = re.compile(rf"(?<![\w-])({_CODEC})(?i:-encoded)?(?![\w-])")
_CONDITION = (
    r"(?:if|when) (?:the|those|these|its) bytes "
    rf"(?:fail to decode as|aren't valid|are not valid|cannot be decoded as) ({_CODEC})"
)
_ENCODING = rf"(?i:which|what) (?:encoding|codec) does {_OWNER} (?:try|use)"
_AFTER = re.compile(rf"{_ENCODING} {_CONDITION}")
_BEFORE = re.compile(rf"(?i:{_CONDITION}), {_ENCODING}")


def _codec(name: str) -> str:
    result = name.lower().replace("-", "").replace("_", "")
    return {"iso88591": "latin1", "usascii": "ascii"}.get(result, result)


class Request(NamedTuple):
    paths: tuple[str, str]
    keys: tuple[tuple[str, bytes], tuple[str, bytes]]


def _report(text: str) -> bool:
    if not text:
        return True
    text = _REPORTED.sub("encoding", text)
    # Other codec names contain digits, which simple_report already rejects.
    if re.search(r"\bascii\b", text, re.I):
        return False
    # An error message or log is an observation, not a source directory.
    text = re.sub(r"^((?:our|the|my) logs?) show ", r"\1 contain ", text, flags=re.I)
    text = re.sub(r"\bin (?:our|the|my) logs?\b", "logged", text, flags=re.I)
    text = re.sub(r"\bin an? (?:[A-Z]+ )?(?:error|exception|warning|message)\b", "message", text)
    # A valid or malformed code is an input, not a request for source.
    text = re.sub(r"\b(valid|invalid|malformed) code\b", r"\1 identifier", text, flags=re.I)
    # The two observations can share a subject.
    text = re.sub(r" but (?=accepts |reports |flags |allows )", " but it ", text)
    text = re.sub(r"\b(?:added|tacked|tagged) on\b", "appended", text)
    return bool(
        simple_report(text)
        and not class_request(text)
        and not re.search(r"n't\b", text, re.I)
        and not restricted_location(text)
        and not _OTHER_INTENT.search(text)
        and not re.search(r"\b(?:never|not|no|cannot|can't|ignore[sd]?)\b", text, re.I)
    )


def _roles(first: str, second: str, report: str) -> tuple[str, bytes, str, bytes] | None:
    if (failure := _FAILURE.fullmatch(first)) and (prefix := _PREFIX.fullmatch(second)):
        codecs = {_codec(v) for v in _REPORTED.findall(report)}
        if len(codecs) > 1:
            return None
        return failure[1], _digest("raise:" + next(iter(codecs), "")), prefix[1], _digest("match")
    if not (origin := _ORIGIN.fullmatch(first)):
        return None
    field = origin[3]
    if (report or origin[2] != "the") and field not in report.lower().split():
        return None
    if after := _AFTER.fullmatch(second):
        owner, codec = after.groups()
    elif before := _BEFORE.fullmatch(second):
        codec, owner = before.groups()
    else:
        return None
    if any(_codec(v) != _codec(codec) for v in _REPORTED.findall(report)):
        return None
    return origin[1], _digest("copy:" + field), owner, _digest(f"retry:{field}:{_codec(codec)}")


def _parts(query: str) -> tuple[list[str], str, bool] | None:
    if (
        len(query) > 256
        or " and " not in query.lower()
        or not re.search(r"\b(?:decod\w*|encoding|codec)\b", query, re.I)
    ):
        return None
    parts = sentences(re.sub(" +", " ", query))
    if not 1 <= len(parts) <= 2:
        return None
    report = parts[0].text if len(parts) == 2 else ""
    clauses = re.split(r",? and ", parts[-1].action)
    if len(clauses) != 2:
        return None
    return clauses, report, bool(report and parts[0].asked)


def needs_verification(catalog: FileCatalog, query: str) -> bool:
    """A conflicting observation must not turn a handler check into a name lookup."""
    if not (parts := _parts(query)) or not all(m.path.endswith(".py") for m in catalog._modules):
        return False
    first, second = parts[0]
    return any(
        (_FAILURE.fullmatch(left) and _PREFIX.fullmatch(right))
        or (_ORIGIN.fullmatch(left) and (_BEFORE.fullmatch(right) or _AFTER.fullmatch(right)))
        for left, right in ((first, second), (second, first))
    )


def request(catalog: FileCatalog, query: str) -> Request | None:
    if not (parts := _parts(query)) or _EXCLUSION.search(query) or _OTHER_OWNER.search(query):
        return None
    clauses, report, asked = parts
    if asked or not _report(report):
        return None
    for reverse in (False, True):
        if roles := _roles(clauses[0], clauses[1], report):
            first, action, second, other = roles
            # Only here has the grammar established that "test" is the verb.
            locations = query
            if _PREFIX.fullmatch(clauses[1]):
                locations = re.sub(rf"(\bdoes +{second} +)test\b", r"\1check", query)
            a = indexed_class(catalog, first)
            b = indexed_class(catalog, second)
            if (
                not a
                or not b
                or a.path == b.path
                or not all(m.path.endswith(".py") for m in catalog._modules)
                or not all(
                    any(
                        indexed_method(owner, label, rows)
                        for label, rows in catalog._owners.items()
                    )
                    for owner in (a, b)
                )
                or not directories_agree(catalog, locations, a.path, b.path)
                or not _locations(locations, (a.path, b.path))
            ):
                return None
            paths = (b.path, a.path) if reverse else (a.path, b.path)
            return Request(paths, ((a.qualified, action), (b.qualified, other)))
        clauses.reverse()
    return None


_ERROR = re.compile(r"invalid_([a-zA-Z0-9_-]+)")


def _prefix(step: ast.If, args: set[str]) -> bool:
    match step.test, step.body:
        case (
            ast.Compare(
                ast.Call(
                    ast.Attribute(ast.Attribute(ast.Name("self"), pattern), "match"),
                    [ast.Name(value)],
                    [],
                ),
                [ast.Is()],
                [ast.Constant(None)],
            ),
            [ast.Raise()],
        ):
            return value in args and pattern in {"pattern", "regex", "regexp", "expression"}
    return False


def _decode(step: ast.stmt) -> tuple[str, str, str] | None:
    match step:
        case ast.Assign(
            [ast.Name(local)],
            ast.Call(
                ast.Attribute(ast.Attribute(ast.Name("self"), field), "decode"),
                [ast.Constant(str() as codec)],
                [],
            ),
        ) if re.fullmatch(_CODEC, codec):
            return local, field, _codec(codec)
    return None


def _handling(step: ast.Try) -> Iterator[bytes]:
    if step.finalbody or step.orelse or len(step.handlers) != 1 or len(step.body) != 1:
        return
    handler = step.handlers[0]
    if _name(handler.type) != "UnicodeDecodeError" or len(handler.body) != 1:
        return
    source, result = step.body[0], handler.body[0]
    match source, result:
        case ast.Return(ast.Call()), ast.Raise(ast.Call(_, [ast.Constant(str() as tag)], [])):
            if error := _ERROR.fullmatch(tag):
                yield _digest("raise:")
                yield _digest("raise:" + _codec(error[1]))
            return
    first, second = _decode(source), _decode(result)
    if first and second and first[:2] == second[:2] and first[2] != second[2]:
        yield _digest(f"retry:{first[1]}:{first[2]}")


def _stop(step: ast.stmt) -> bool:
    """Follow only simple branches to a handler, prefix check or copy."""
    if not isinstance(step, ast.If):
        return not isinstance(step, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Pass))
    # A short circuit can hide inside a call or comparison.
    return _constant_guard(step) or any(
        isinstance(n, (ast.BoolOp, ast.IfExp)) for n in ast.walk(step.test)
    )


def _possible(fn: ast.FunctionDef) -> bool:
    """Check only the statement shapes that can yield an action, ignoring reachability."""
    pending = fn.body.copy()
    while pending:
        match pending.pop():
            case ast.Assign([ast.Attribute()], ast.Attribute(ast.Attribute())):
                return True
            case ast.Try(_, [ast.ExceptHandler(ast.Name("UnicodeDecodeError"))]):
                return True
            case ast.If(ast.Compare(ast.Call(ast.Attribute(_, "match")))):
                return True
            case ast.If(_, body, otherwise):
                pending.extend(body)
                pending.extend(otherwise)
    return False


def _actions(fn: ast.FunctionDef, guards: frozenset[str]) -> Iterator[bytes]:
    bindings = _bindings(fn, namespace_only=True)
    if (
        bindings["self"] != 1
        or bindings["UnicodeDecodeError"]
        or any(
            isinstance(n, (ast.Yield, ast.YieldFrom))
            or isinstance(n, ast.Name)
            and n.id in guards
            or isinstance(n, ast.Attribute)
            and n.attr in guards
            or isinstance(n, ast.AnnAssign)
            and _name(n.target) == "UnicodeDecodeError"
            for n in ast.walk(fn)
        )
    ):
        return
    args = {a.arg for a in (*fn.args.args[1:], *fn.args.kwonlyargs) if bindings[a.arg] == 1}
    exits = _barriers(fn.body, stop=_stop)
    pending = [fn.body]
    while pending:
        for step in pending.pop():
            match step:
                case ast.If():
                    if _stop(step):
                        break
                    if _prefix(step, args):
                        yield _digest("match")
                    pending.extend([step.body, step.orelse])
                    if step in exits:
                        break
                case ast.Assign(
                    [ast.Attribute(ast.Name(local), field)],
                    ast.Attribute(ast.Attribute(ast.Name(receiver), _), source),
                ) if local == receiver and field == source:
                    yield _digest("copy:" + field)
                case ast.Try():
                    yield from _handling(step)
                    break
                case ast.Assign() | ast.AnnAssign() | ast.Expr() | ast.Pass():
                    continue
                case _:
                    break


def sites(
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    methods: tuple[Method, ...],
) -> frozenset[tuple[str, bytes]]:
    """Reuse the parsed module to check names outside each verified method."""
    if not methods or not sources:
        return frozenset()
    # Tree-sitter verified both spans. The AST omits trailing comments.
    methods_at = {
        (m.declaration.path, m.declaration.qualified, m.declaration.start) for m in methods
    }
    found: Counter[tuple[str, bytes]] = Counter()
    for path in {m.declaration.path for m in methods}:
        text = sources.get(path)
        if not text or (
            "UnicodeDecodeError" not in text and "match" not in text and "=" not in text
        ):
            continue
        try:
            if path not in trees:
                trees[path] = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        tree = trees[path]
        prefix = path[:-3].replace("/", ".") + "::"
        candidates: dict[ast.ClassDef, list[ast.FunctionDef]] = {}
        for cls in tree.body:
            if (
                not isinstance(cls, ast.ClassDef)
                or bool(getattr(cls, "type_params", ()))
                or cls.decorator_list
            ):
                continue
            name = prefix + cls.name
            for fn in cls.body:
                if (
                    not isinstance(fn, ast.FunctionDef)
                    or private_member(cls.name, fn.name)
                    or fn.decorator_list
                    or bool(getattr(fn, "type_params", ()))
                    or not fn.args.args
                    or fn.args.args[0].arg != "self"
                    or fn.args.posonlyargs
                    or (path, name + "::" + fn.name, fn.lineno) not in methods_at
                    or not _possible(fn)
                ):
                    continue
                candidates.setdefault(cls, []).append(fn)
        if not candidates:
            continue
        # Other methods can still redirect a name or replace the candidate.
        names = _bindings(tree, namespace_only=True)
        guards, redirected = _scope(tree)
        if names["*"] or names["UnicodeDecodeError"] or "UnicodeDecodeError" in redirected:
            continue
        changed = replacements(tree)
        for cls, functions in candidates.items():
            if names[cls.name] != 1 or cls.name in redirected:
                continue
            name = prefix + cls.name
            members = _bindings(cls, namespace_only=True)
            globals_in_class = _scope(cls).redirected if redirected else frozenset()
            for fn in functions:
                if (
                    fn.name in globals_in_class
                    or (cls.name, fn.name) in changed
                    or not only_implementation(cls, fn, members[fn.name])
                ):
                    continue
                found.update((name, key) for key in _actions(fn, guards))
    return frozenset(key for key, n in found.items() if n == 1)
