"""Check constructor inputs, paired fields and selection rules on named Python classes."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom import file_paired_columns
from loom.file_hooks import _dataclasses
from loom.file_intent import paired_locations
from loom.file_keyed_records import private_member, replacements
from loom.file_lookups import _body
from loom.file_scoped_pairs import (
    directories_agree,
    indexed_class,
    indexed_method,
    supports_class_operands,
)
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _locations
from loom.file_subjects import _scope
from loom.file_validators import _attr, _bindings, _digest, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_OWNER = r"(?P<owner>[A-Z][A-Za-z0-9_]*)"
_QUESTION = r"(?i:where|how) does " + _OWNER
_FIELDS = r"(?i:which|what) (?:components|parts|fields|inputs|parameters|arguments)"
_CREATION = (
    r"(?:(?:on|during|at) (?:construction|initialization|creation)"
    r"|when it(?: is|'s) (?:created|constructed|initialized))"
)
_COMPONENTS = re.compile(
    rf"{_FIELDS} does {_OWNER} (?P<op>lowercase|uppercase|casefold|strip) {_CREATION}"
)
_CONVERTED = re.compile(
    rf"{_FIELDS} of (?:(?:an?|the) )?{_OWNER} are (?:converted|changed) to "
    rf"(?P<op>lowercase|uppercase) {_CREATION}"
)
_CHAR_PAIR = (
    r"(?:(?:an?|the) )?(?:leading|initial) (?P<first>[a-z]+) "
    r"(?:and|followed by) (?:an? )?(?P<second>[a-z]+)"
)
_PREFIX = re.compile(rf"{_QUESTION} (?:handle|treat|interpret|recognize|process) {_CHAR_PAIR}")
_MEANING = re.compile(rf"(?i:what) does {_CHAR_PAIR} mean (?:to|in|for) {_OWNER}")
_CHARACTERS = {
    "star": "*",
    "asterisk": "*",
    "dot": ".",
    "period": ".",
    "hash": "#",
    "slash": "/",
    "colon": ":",
    "dash": "-",
    "underscore": "_",
    "plus": "+",
}
_FALLBACK = re.compile(
    rf"{_QUESTION} (?:fall back|switch) to (?:an? |the )?(?P<value>[a-z]+(?: [a-z]+)?) "
    r"(?:if|when) (?:no (?P<single>[a-z]+) matches|(?:none of the|no) (?P<many>[a-z]+)s match)"
)
_RESULT = r"(?i:which|what) (?P<value>[a-z]+)"
_MATCH = r"(?:when|if) (?:that|the|an?|this) (?P<guard>[a-z]+) matches"
_CHOICE = re.compile(rf"{_RESULT} does {_OWNER} (?:pick|choose|use|return|select) {_MATCH}")
_CHOSEN = re.compile(rf"{_RESULT} is (?:picked|chosen|used|returned|selected) by {_OWNER} {_MATCH}")


def _key(kind: str, value: str, guard: str = "") -> bytes:
    return _digest(" ".join((kind, value, guard)))


class _Action(NamedTuple):
    owner: str
    key: bytes
    guard: str = ""
    mapping: bool = False


class _Questions(NamedTuple):
    init: _Action
    selection: _Action
    report: str
    init_first: bool


class Request(NamedTuple):
    paths: tuple[str, str]
    actions: frozenset[tuple[str, bytes]]


def _constructor(step: str) -> _Action | None:
    if fields := _COMPONENTS.fullmatch(step) or _CONVERTED.fullmatch(step):
        return _Action(fields["owner"], _key("fields", fields["op"].removesuffix("case")))
    if prefix := _PREFIX.fullmatch(step) or _MEANING.fullmatch(step):
        chars = "".join(_CHARACTERS.get(prefix[k], "") for k in ("first", "second"))
        if len(chars) == 2:
            return _Action(prefix["owner"], _key("prefix", chars))
    return None


def _choice(step: str) -> _Action | None:
    if result := _CHOICE.fullmatch(step) or _CHOSEN.fullmatch(step):
        guard = result["guard"]
        return _Action(
            result["owner"], _key("mapping", result["value"], guard), guard, mapping=True
        )
    if fallback := _FALLBACK.fullmatch(step):
        guard = fallback["single"] or fallback["many"]
        value = fallback["value"].replace(" ", "_")
        return _Action(fallback["owner"], _key("fallback", value, guard), guard)
    return None


_SUBJECT = r"(?i:my|our|the|a|an) ([a-z]+)"
_WILDCARD = r"\*\.[a-z0-9-]+(?:\.[a-z0-9-]+)+"
_EFFECT = r"(?: and (?:it )?(?:only )?(?:affects|matches|applies to) [a-z]+)?"
_MAPPING = re.compile(
    rf"{_SUBJECT}(?: for (?:pattern|({_WILDCARD})))? "
    rf"(?:maps|points|mapped|resolves|resolved) to None{_EFFECT}"
)
_ASSIGNED = re.compile(
    rf"(?:I|We)(?:'ve| have)? ([a-z]+) {_WILDCARD} (?:with (?:a value of )?|to )None{_EFFECT}"
)
_PICK = (
    rf"{_SUBJECT} (?:used|picked|selected|chose|uses|selects|went with) (?:the|an?) "
    r"(?P<value>[a-z]+(?: [a-z]+)?)"
)
_ITEMS = r"(?:(?i:multiple|several|many|some|the) )?(?P<items>[A-Za-z][a-z]*)"
_STATE = r"(?:available|present|listed)"
_SELECTED = re.compile(rf"{_PICK} (?:despite|with) {_ITEMS}(?: (?:being |still )?{_STATE})?")
_AVAILABLE = re.compile(rf"{_ITEMS} (?:are|were) {_STATE},? (?:but|yet) {_PICK}")


def _observation(report: str, init: _Action, selection: _Action) -> bool:
    """Accept an observed outcome of the choice, never a third requested location."""
    if not report:
        return True
    if selection.mapping:
        wildcard = init.key == _key("prefix", "*.")
        if mapping := _MAPPING.fullmatch(report):
            return mapping[1] == selection.guard and (not mapping[2] or wildcard)
        if wildcard and (assigned := _ASSIGNED.fullmatch(report)):
            return assigned[1] == selection.guard.removesuffix("e") + "ed"
        return False
    if picked := _SELECTED.fullmatch(report) or _AVAILABLE.fullmatch(report):
        return (
            picked["items"].lower() in (selection.guard, selection.guard + "s")
            and _key("fallback", picked["value"].replace(" ", "_"), selection.guard)
            == selection.key
        )
    return False


def _questions(query: str) -> _Questions | None:
    """Recognize the two operations even if the report contradicts one of them."""
    pair = paired_locations(query)
    if not pair or _OTHER_INTENT.search(pair.first + " " + pair.second):
        return None
    for first, second in ((pair.first, pair.second), (pair.second, pair.first)):
        if (init := _constructor(first)) and (selection := _choice(second)):
            return _Questions(init, selection, pair.report, first == pair.first)
    return None


def needs_verification(catalog: FileCatalog, query: str) -> bool:
    """Defer a name match only where the source checker can run."""
    return (
        _questions(query) is not None or file_paired_columns.paths(catalog, query) is not None
    ) and supports_class_operands(catalog)


def request(catalog: FileCatalog, query: str) -> Request | None:
    if not (pair := _questions(query)) or _OTHER_OWNER.search(query) or _EXCLUSION.search(query):
        return None
    init, selection, report, init_first = pair
    if (
        init.owner == selection.owner
        or not _observation(report, init, selection)
        or not supports_class_operands(catalog)
    ):
        return None
    a, b = indexed_class(catalog, init.owner), indexed_class(catalog, selection.owner)
    if (
        not a
        or not b
        or a.path == b.path
        or not indexed_method(a, "__init__", catalog._owners.get("__init__", ()))
        or not any(
            label != "__init__" and indexed_method(b, label, rows)
            for label, rows in catalog._owners.items()
        )
        or not _locations(query, (a.path, b.path))
        or not directories_agree(catalog, query, a.path, b.path)
    ):
        return None
    paths = (a.path, b.path) if init_first else (b.path, a.path)
    return Request(paths, frozenset(((a.qualified, init.key), (b.qualified, selection.key))))


def _prefix(branch: ast.If, inputs: set[str], writes: Counter[tuple[str, str]]) -> str:
    """Require the branch to remove exactly the tested characters from the same input."""
    match branch.test:
        case ast.Call(ast.Attribute(source, "startswith"), [ast.Constant(str() as chars)], []) if (
            len(chars) == 2 and all(c in _CHARACTERS.values() for c in chars)
        ):
            pass
        case _:
            return ""
    first = branch.body[0]
    if not isinstance(first, ast.Assign):
        return ""
    value = first.value
    if isinstance(value, ast.Call) and len(value.args) == 1 and not value.keywords:
        value = value.args[0]
    match value:
        case ast.Subscript(obj, ast.Slice(ast.Constant(start), None, None)) if (
            type(start) is int and start == 2
        ):
            if isinstance(source, ast.Attribute) and isinstance(obj, ast.Attribute):
                if source.attr != obj.attr or writes[(_name(source.value), source.attr)]:
                    return ""
                source, obj = source.value, obj.value
            if _name(source) == _name(obj) and _name(source) in inputs:
                return chars
    return ""


def _constant_guard(step: ast.If) -> bool:
    # Comparisons and calls can wrap a short-circuited expression.
    seen_name = False
    for node in ast.walk(step.test):
        if isinstance(node, ast.Name):
            seen_name = True
        if isinstance(node, ast.BoolOp) and any(
            not any(isinstance(n, ast.Name) for n in ast.walk(operand)) for operand in node.values
        ):
            return True
        if isinstance(node, ast.IfExp):
            return True
    return not seen_name


def _barriers(body: list[ast.stmt], *, straight_line: bool = False) -> set[ast.stmt]:
    """Stop at a literal guard or an exit on every arm, including nested elif."""
    exits: set[ast.stmt] = set()
    branches = []
    pending = body.copy()
    while pending:
        step = pending.pop()
        if straight_line and not isinstance(
            step, (ast.If, ast.Assign, ast.AnnAssign, ast.Expr, ast.Pass)
        ):
            exits.add(step)
        elif isinstance(step, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            exits.add(step)
        elif isinstance(step, (ast.If, ast.For)):
            if isinstance(step, ast.If):
                if _constant_guard(step):
                    exits.add(step)
                    continue
                if step.orelse:
                    branches.append(step)
            pending.extend(step.body)
            pending.extend(step.orelse)
    for branch in reversed(branches):
        if all(any(node in exits for node in arm) for arm in (branch.body, branch.orelse)):
            exits.add(branch)
    return exits


def _initialization(fn: ast.FunctionDef) -> Iterator[bytes]:
    bound = _bindings(fn, namespace_only=True)
    if bound["self"] != 1:
        return
    inputs = {a.arg for a in fn.args.args[1:] + fn.args.kwonlyargs if bound[a.arg] == 1}
    receivers = inputs.copy()
    writes = Counter(
        (_name(n.value), n.attr)
        for n in ast.walk(fn)
        if isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load)
    )
    fields: dict[str, set[str]] = {}
    body = _body(fn)
    exits = _barriers(body)
    for branch in body:
        step = branch
        match step:
            case ast.Assign([target], ast.Call(ast.Attribute(ast.Name(arg), op), [], [])) if (
                op in ("lower", "upper", "strip", "casefold")
                and arg in inputs
                and _attr(target) in (arg, "_" + arg)
                and writes[("self", _attr(target))] == 1
            ):
                fields.setdefault(op, set()).add(arg)
            case ast.Assign([ast.Name(name)], ast.Call(_, [ast.Name(arg)], [])) if (
                arg in inputs and bound[name] == 1
            ):
                receivers.add(name)
            case ast.If():
                while isinstance(step, ast.If):
                    if _constant_guard(step):
                        break
                    if chars := _prefix(step, receivers, writes):
                        yield _key("prefix", chars)
                    if len(step.orelse) != 1:
                        break
                    step = step.orelse[0]
        if branch in exits:
            break
    for method, arguments in fields.items():
        if len(arguments) >= 2:
            yield _key("fields", method)


def _mapping(fn: ast.FunctionDef) -> bytes | None:
    """The matching key selects its own value or the same default as a miss."""
    match _body(fn):
        case [
            ast.For(
                ast.Tuple([ast.Name(key), ast.Name(value)]),
                ast.Call(ast.Attribute(mapping, "items"), [], []),
                [ast.If(test, [ast.Return(choice)], [])],
                [],
            ),
            ast.Return(ast.Attribute() as other),
        ] if (items := _attr(mapping).removeprefix("_")).endswith("s"):
            pass
        case _:
            return None
    match test, choice:
        case (
            ast.Call(ast.Attribute(ast.Name(receiver), "matches" | "match"), [ast.Name(arg)], []),
            ast.IfExp(
                ast.Compare(ast.Name(checked), [ast.Is()], [ast.Constant(None)]),
                default,
                ast.Name(selected),
            ),
        ) if (
            receiver == key
            and len({key, value, arg, "self"}) == 4
            and arg in {p.arg for p in fn.args.args[1:]}
            and checked == selected == value
            and _attr(default) == _attr(other)
            and _attr(default) in (value, "_" + value)
        ):
            return _key("mapping", value, items[:-1])
    return None


def _tests_item(test: ast.expr, name: str) -> bool:
    """A name inside a nested filter can refer to a different candidate."""
    pending: list[ast.AST] = [test]
    while pending:
        node = pending.pop()
        if isinstance(
            node, (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)
        ):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == name:
            return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def _candidate(step: ast.stmt) -> tuple[str, str, str] | None:
    """Bind the optional result of a search to its input collection."""
    match step:
        case ast.Assign(
            [ast.Name(candidate)], ast.Call(ast.Name("next"), [iterator, ast.Constant(None)], [])
        ):
            pass
        case _:
            return None
    if any(isinstance(node, ast.NamedExpr) for node in ast.walk(iterator)):
        return None
    selector = isinstance(iterator, ast.Call)
    if isinstance(iterator, ast.Call):
        if (
            len(iterator.args) != 1
            or iterator.keywords
            or not set(_name(iterator.func).split("_")) & {"select", "selector", "match", "filter"}
        ):
            return None
        iterator = iterator.args[0]
    match iterator:
        case ast.GeneratorExp(
            item,
            [ast.comprehension(ast.Name(name), ast.Attribute(ast.Name(owner), group), filters, 0)],
        ) if (
            group == name + "s"
            and candidate in (name, "best_" + name, "matching_" + name)
            and owner not in (name, candidate)
        ):
            # A selector can take a pair of the candidate and its ranking key.
            if isinstance(item, ast.Tuple) and len(item.elts) == 2 and selector:
                item = item.elts[0]
            if _name(item) == name and (
                selector or any(_tests_item(test, name) for test in filters)
            ):
                return candidate, owner, name
    return None


def _result(step: ast.stmt, owner: str) -> ast.expr | None:
    match step:
        case ast.Expr(ast.Yield(ast.Tuple([ast.Name(obj), value]))) if obj == owner:
            return value
        case ast.Return(value):
            return value
    return None


def _fallback(step: ast.stmt, branch: ast.If) -> Iterator[bytes]:
    candidate = _candidate(step)
    if not candidate:
        return
    chosen, owner, item = candidate
    match branch:
        case ast.If(
            ast.Name(checked),
            [yes],
            [
                ast.If(
                    ast.Compare(
                        ast.Attribute(ast.Name(obj), field), [ast.IsNot()], [ast.Constant(None)]
                    ),
                    [no],
                    _,
                )
            ],
        ) if (
            checked == chosen == _name(_result(yes, owner))
            and owner == obj
            and type(yes) is type(no)
            and isinstance(value := _result(no, owner), ast.Attribute)
            and _name(value.value) == obj
            and value.attr == field
        ):
            yield _key("fallback", field, item)
            # The standard source distribution abbreviation names this field only.
            if field == "sdist":
                for spelling in ("source_archive", "source_distribution"):
                    yield _key("fallback", spelling, item)


def _selections(fn: ast.FunctionDef, *, builtin_next: bool) -> Iterator[bytes]:
    if choice := _mapping(fn):
        yield choice
    if not builtin_next or _bindings(fn, namespace_only=True)["next"]:
        return
    exits = _barriers(fn.body)
    pending = [fn.body]
    while pending:
        suite = pending.pop()
        for index, step in enumerate(suite):
            if isinstance(step, ast.If):
                if _constant_guard(step):
                    break
                if index and isinstance(suite[index - 1], ast.Assign):
                    yield from _fallback(suite[index - 1], step)
            if isinstance(step, (ast.For, ast.If)):
                pending.extend((step.body, step.orelse))
            if step in exits:
                break


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    hooks: Mapping[str, tuple[str, str]],
) -> frozenset[tuple[str, bytes]]:
    """Keep only indexed class names and digests of the operations checked in their bodies."""
    if not sources or not supports_class_operands(catalog):
        return frozenset()
    found: set[tuple[str, bytes]] = set()
    for path, text in sources.items():
        if "class " not in text or not re.search(
            r"\b(?:startswith|lower|upper|strip|casefold|next|items|zip)\s*\(", text
        ):
            continue
        try:
            if path not in trees:
                trees[path] = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        tree = trees[path]
        names = _bindings(tree, namespace_only=True)
        redirected = _scope(tree).redirected if "zip" in text else frozenset()
        paired = (
            "zip" in text
            and file_paired_columns.BUILTINS.isdisjoint(names)
            and file_paired_columns.BUILTINS.isdisjoint(redirected)
        )
        changed = replacements(tree) if paired else set()
        for cls in tree.body:
            if (
                not isinstance(cls, ast.ClassDef)
                or names[cls.name] != 1
                or names["*"]
                or not (owner := indexed_class(catalog, cls.name))
                or owner.path != path
                or (owner.start, owner.end) != (cls.lineno, cls.end_lineno)
            ):
                continue
            if cls.decorator_list and cls.name not in hooks:
                if len(cls.decorator_list) != 1:
                    continue
                alias = _dataclasses(tree, "dataclass", cls.decorator_list[0], cls.lineno)
                if not alias or names[alias] != 1:
                    continue
            members = _bindings(cls, namespace_only=True)
            for fn in cls.body:
                if (
                    not isinstance(fn, ast.FunctionDef)
                    or fn.decorator_list
                    or members[fn.name] != 1
                    or not fn.args.args
                    or fn.args.args[0].arg != "self"
                    or fn.args.posonlyargs
                    or not (row := indexed_method(owner, fn.name, catalog._owners.get(fn.name, ())))
                    or (row.start, row.end) != (fn.lineno, fn.end_lineno)
                ):
                    continue
                keys = (
                    _initialization(fn)
                    if fn.name == "__init__"
                    else _selections(fn, builtin_next="next" in text and not names["next"])
                )
                found.update((owner.qualified, key) for key in keys)
                if (
                    paired
                    and cls.name not in redirected
                    and fn.name not in redirected
                    and not private_member(cls.name, fn.name)
                    and (cls.name, fn.name) not in changed
                    and not getattr(cls, "type_params", ())
                    and not getattr(fn, "type_params", ())
                    and (padding := file_paired_columns.padding(fn))
                ):
                    found.add((owner.qualified, padding))
    return frozenset(found)
