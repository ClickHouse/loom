"""Verify which value a Python class tests, transforms and returns."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import ClassRole
from loom.file_lookups import _body
from loom.file_scoped_pairs import indexed_class
from loom.file_validators import _attr, _bindings, _digest

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


class Choice(NamedTuple):
    operation: str
    operand: bytes
    scope: bytes = b""

    def setup(self, report: str, context: str, subject: str) -> bool:
        """A test setup names the input and can report its outcome."""
        other = re.escape(context)
        if self.operation == "await":
            match = re.fullmatch(
                rf"(?:I|We) (?:switched|moved) (?:an?|the|our|my) test to {other}"
                r"(?: and (?:the|my|our) (?:[a-z]+ )?([a-z]+) (?:still )?(?:works|fails))?",
                report,
            )
            if match:
                return not match[1] or _digest(match[1]) == self.operand
            # A fronted time clause can put the change before the subject.
            moved = re.fullmatch(
                rf"(?:After|Since) (?:switching|moving) (?:an?|the|our|my) test to {other},? "
                r"(?:I|we) can (?:still )?use (?:the|my|our) (?:[a-z]+ )?([a-z]+)",
                report,
            )
            return bool(moved and _digest(moved[1]) == self.operand)
        if re.fullmatch(
            rf"Setting (?:the )?{re.escape(subject.lower())}(?:'s)? "
            r"(?:size|length) (?:limit|cap) to None "
            r"(?:did not|didn't|does not|doesn't) (?:prevent|stop|avoid) (?:an? )?[0-9]+ "
            rf"in (?:an?|the|my|our) {other} test",
            report,
        ):
            return True
        return bool(
            re.fullmatch(
                rf"In (?:an?|the|my|our) {other} test,? (?:I|we) set (?:the )?"
                rf"{re.escape(subject.lower())}'s (?:size|length) (?:limit|cap) to None"
                r"(?: and (?:still )?got (?:an? )?[0-9]+)?",
                report,
            )
        )


def indirect(step: str) -> ClassRole | None:
    """In a question about a decision, the object can name the deciding class."""
    match = re.fullmatch(
        r"(?i:what|which (?:method|check|condition)) tells ([A-Z][A-Za-z0-9_]*) "
        r"whether (?:it (?:needs|has) )?to (await .+)",
        step,
    )
    return ClassRole(match[1], "decide whether to " + match[2]) if match else None


def action(subject: str, text: str) -> Choice | None:
    verb, _, rest = text.partition(" ")
    if verb not in {"decide", "choose", "determine"}:
        return None
    # Bind the call that supplies the result before checking the awaited local.
    awaited = re.fullmatch(
        r"whether to await (?:the |its |an? )?(?:"
        r"([a-z]+)'s (?:result|return value)|"
        r"(?:result|value) (?:that )?(?:the |its )?([a-z]+) returns|"
        r"(?:result|value) returned by (?:the |its )?([a-z]+))",
        rest,
    )
    if awaited:
        return Choice("await", _digest(awaited[1] or awaited[2] or awaited[3]))
    cap = r"(?:a |the )?(?:per-|individual )([a-z]+) (?:cap|limit)"
    default = r"(?:the )?([a-z]+)'s ([a-z]+) (?:size|length) (?:limit|cap)"
    setting = re.fullmatch(rf"between {cap} and {default}", rest) or re.fullmatch(
        rf"whether {cap} or {default} (?:applies|wins|takes precedence)", rest
    )
    if not setting or setting[1] != subject.lower():
        return None
    scope = "app" if setting[2] == "application" else setting[2]
    obj = "content" if setting[3] == "body" else setting[3]
    return Choice("limit", _digest(obj), _digest(scope))


def _awaited(
    fn: ast.AsyncFunctionDef, module: Mapping[str, int], inspect_import: bool
) -> Choice | None:
    """An unconditional await elsewhere in the method can concern a different object."""
    if (
        fn.decorator_list
        or fn.args.posonlyargs
        or not fn.args.args
        or fn.args.args[0].arg != "self"
    ):
        return None
    match fn.body:
        case [
            *prefix,
            ast.Assign([ast.Name(result)], ast.Call(ast.Attribute(ast.Name("self"), name))),
            ast.If(test, [step], []),
            ast.Return(ast.Name(returned)),
        ] if result == returned and result != "self":
            pass
        case _:
            return None
    if not all(isinstance(stmt, ast.Expr) for stmt in prefix):
        return None
    bound = _bindings(fn, namespace_only=True)
    if bound["self"] != 1:
        return None
    match test:
        case ast.UnaryOp(
            ast.Not(), ast.Call(ast.Name("isinstance"), [ast.Name(tested), ast.Name()], [])
        ):
            if tested != result or bound["isinstance"] or module.get("isinstance"):
                return None
        case ast.Call(ast.Attribute(ast.Name("inspect"), "isawaitable"), [ast.Name(tested)], []):
            if tested != result or bound["inspect"] or not inspect_import:
                return None
        case _:
            return None
    match step:
        case ast.Assign([ast.Name(dest)], ast.Await(ast.Name(value))) if dest == value == result:
            return Choice("await", _digest(name))
        case ast.Return(ast.Await(ast.Name(value))) if value == result:
            return Choice("await", _digest(name))
    return None


def _limit(getter: ast.FunctionDef, setter: ast.FunctionDef) -> Choice | None:
    """Bind a per-instance override to the setting that supplies its default."""
    name = getter.name
    if not (field := re.fullmatch(r"max_([a-z]+)_(?:size|length)", name)):
        return None
    match getter.decorator_list, setter.decorator_list, getter.args, setter.args:
        case (
            [ast.Name("property")],
            [ast.Attribute(ast.Name(prop), "setter")],
            ast.arguments([], [ast.arg("self")], None, [], [], None, []),
            ast.arguments([], [ast.arg("self"), ast.arg(value)], None, [], [], None, []),
        ) if prop == name and value != "self":
            pass
        case _:
            return None
    match _body(setter):
        case [ast.Assign([dest], ast.Name(stored))] if (
            stored == value and _attr(dest) == "_" + name
        ):
            pass
        case _:
            return None
    match _body(getter):
        case [
            ast.If(
                ast.Compare(checked, [ast.IsNot()], [ast.Constant(None)]),
                [ast.Return(returned)],
                [],
            ),
            *middle,
            ast.Return(ast.Subscript(ast.Attribute(ast.Name(scope), "config"), ast.Constant(key))),
        ] if returned and _attr(checked) == _attr(returned) == "_" + name and key == name.upper():
            pass
        case _:
            return None
    if middle:
        match middle:
            case [
                ast.If(
                    ast.UnaryOp(ast.Not(), ast.Name(active)),
                    [ast.Return(ast.Attribute(ast.Call(ast.Name("super"), [], []), inherited))],
                    [],
                )
            ] if active == scope and inherited == name:
                pass
            case _:
                return None
    return Choice("limit", _digest(field[1]), _digest(scope.removeprefix("current_")))


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> frozenset[tuple[_Declaration, Choice]]:
    """Check both getter and setter spans when the index repeats a property name."""
    found = set()
    budget = 1024 * 1024
    for path, source in sources.items():
        if (
            "if" not in source
            or "return" not in source
            or not ("await" in source or ("@property" in source and ".setter" in source))
        ):
            continue
        budget -= len(source)
        if budget < 0:
            return frozenset()
        try:
            if path not in trees:
                trees[path] = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return frozenset()
        tree = trees[path]
        names = _bindings(tree, namespace_only=True)
        inspect_import = names["inspect"] == 1 and any(
            isinstance(node, ast.Import)
            and any(a.name == "inspect" and not a.asname for a in node.names)
            for node in tree.body
        )
        for cls in tree.body:
            if (
                not isinstance(cls, ast.ClassDef)
                or cls.decorator_list
                or names[cls.name] != 1
                or names["*"]
                or not (owner := indexed_class(catalog, cls.name))
                or (owner.path, owner.start, owner.end) != (path, cls.lineno, cls.end_lineno)
            ):
                continue
            bound = _bindings(cls, namespace_only=True)
            methods: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
            for fn in cls.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods.setdefault(fn.name, []).append(fn)
            for name, group in methods.items():
                declarations = catalog._owners.get(name, ())
                if bound[name] != len(group) or not 1 <= len(declarations) <= 128:
                    continue
                match group:
                    case [ast.AsyncFunctionDef() as method]:
                        choice = _awaited(method, names, inspect_import)
                    case [ast.FunctionDef() as getter, ast.FunctionDef() as setter] if not (
                        names["property"] or bound["property"]
                    ):
                        choice = _limit(getter, setter)
                    case _:
                        continue
                if not choice:
                    continue
                rows = [d for d in declarations if d.qualified == owner.qualified + "::" + name]
                if (
                    len(rows) == len(group)
                    and all(d.path == path and d.kind in {"method", "function"} for d in rows)
                    and {(d.start, d.end) for d in rows}
                    == {(m.lineno, m.end_lineno) for m in group}
                ):
                    found.add((owner, choice))
    return frozenset(found)
