"""Corroborate two reported spellings with a Python rule and its use."""

from __future__ import annotations

import ast
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_flow_roles import _stops, module_import
from loom.file_links import Link
from loom.file_local_calls import _dynamic_receivers, _functions, _mutations, _writes, source_tree
from loom.file_lookups import _assigned, _body, _params
from loom.file_passage_links import Links, _span
from loom.file_passage_terms import Document, _base
from loom.file_selection import _locations, _ordered_anchors
from loom.file_subjects import _direct_import, _module_path, _scope
from loom.file_validators import _attr, _bindings, _name, _package
from loom.file_version_aliases import referenced_members

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_passages import Match

_Digest = Callable[[str], bytes]
_Forms = frozenset[tuple[bytes, bytes]]
_SEPARATORS = {".": r"dotted|dots?|periods?", "_": r"underscores?", "-": r"hyphens?|dashes?"}
_RULE = re.compile(r"\b(?:rules?|grammar|patterns?|syntax)\b")
_FEATURE = r"(?:case|capitalization|punctuation|spelling)"
_PRESERVE = re.compile(
    r"\b(?:keeps?|preserves?|retains?) (?:its |the |their )?(?:original )?"
    rf"{_FEATURE}(?: and {_FEATURE})?$"
)
_CONVERT = re.compile(r"\b(?:normaliz\w*|convert\w*|replace\w*|turns?|maps?|canonicaliz\w*)\b")
_ACCEPT = re.compile(r"\b(?:accepts?|allows?|lets?|admits?|recognizes?)\b")
_REJECT = re.compile(r"\b(?:rejects?|forbids?|disallows?|invalid)\b")


class Site(NamedTuple):
    rule: str
    caller: str
    forms: _Forms = frozenset()
    edge: int = 0
    middle: int = 0


def select(
    actions: tuple[str, str, str], sites: tuple[Site, ...], ranked: list[Match], digest: _Digest
) -> tuple[str, ...] | None:
    report, left, right = actions
    if not sites or not ranked or not any(mark in report for mark in _SEPARATORS):
        return None
    names = _ordered_anchors(report)
    if (
        len(names) != 2
        or any(not re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", name) for name in names)
        or re.search(
            r"\b(?:if|cannot|not|unless|never|without|only|or|different|another|other|before|after|leading)\b",
            " ".join(actions),
            re.I,
        )
    ):
        return None
    first, second = names
    prefix, _, after = report.partition(first)
    between, marker, tail = after.partition(second)
    if not marker or tail:
        return None
    reverse = bool(_RULE.search(right.lower()))
    rule, use = (right.lower(), left.lower()) if reverse else (left.lower(), right.lower())
    if (
        not _RULE.search(rule)
        or _RULE.search(use)
        or _REJECT.search(prefix.lower())
        or " and " in rule
        or " and " in _PRESERVE.sub("", use)
    ):
        return None
    if second[:-1] == first and second[-1] in _SEPARATORS:
        if (
            not _PRESERVE.search(use)
            or not re.search(r"\b(?:accepts?|keeps?|preserves?|retains?) $", prefix, re.I)
            or not re.fullmatch(
                r"(?: as (?:written|entered|given))?,? (?:but |and )?rejects? ", between, re.I
            )
            or not re.search(r"\b(?:trailing|final|last|ending)\b", rule)
            or not _REJECT.search(rule)
            or _ACCEPT.search(rule)
        ):
            return None
        mark = second[-1]
        matches = [
            site
            for site in sites
            if site.edge & (1 << ord(first[0]))
            and site.edge & (1 << ord(first[-1]))
            and all(site.middle & (1 << ord(c)) for c in first[1:-1])
            and site.middle & (1 << ord(mark))
            and not site.edge & (1 << ord(mark))
        ]
    else:
        changes = [(a, b) for a, b in zip(first, second, strict=False) if a != b]
        if (
            len(first) != len(second)
            or len(changes) != 1
            or not set(changes[0]).issubset(_SEPARATORS)
            or not _CONVERT.search(use)
            or not re.fullmatch(r" (?:instead of|in place of|rather than) ", between, re.I)
            or not re.search(r"\b(?:same|equivalent|canonical|normalized)(?: [a-z]+){1,2}$", use)
            or re.search(r"\b(?:upper|lower|mixed|title)(?:case)?\b", use)
            or not _ACCEPT.search(rule)
            or _REJECT.search(rule)
        ):
            return None
        mark = changes[0][0]
        pair = digest(first), digest(second)
        matches = [site for site in sites if pair in site.forms]
    marks = {c for c, word in _SEPARATORS.items() if re.search(rf"\b(?:{word})\b", rule)}
    if len(matches) != 1 or marks != {mark}:
        return ()
    site = matches[0]
    paths = site.rule, site.caller
    if site.edge:
        # A character class fits many inputs. The caller must independently
        # lead on code terms. A finite alias has the exact two spellings.
        best = ranked[0]
        if (
            best.path != site.caller
            or not best.local
            or (len(ranked) > 1 and best.score <= ranked[1].score)
        ):
            return ()
    elif not any(m.path == site.rule and m.literals for m in ranked):
        return ()
    return _locations(left + " and " + right, paths[::-1] if reverse else paths)


# Read only finite word alternatives and a single separator class. The
# repository's pattern is data and is never passed to a regular expression engine.
_WORD = re.compile(
    r"(\w{1,64})(?:(\?)|\[([._-]{2})\](\w{1,64})|"
    r"(?:\[([._-]{2})\])?\((\w{1,64}(?:\|\w{1,64}){1,8})\))?(?:\||$)",
    re.ASCII,
)


def _forms(pattern: str, old: str, new: str, digest: _Digest) -> _Forms:
    if not pattern.startswith(r"\b(") or not pattern.endswith(r")\b"):
        return frozenset()
    text = pattern[3:-3]
    seen: set[str] = set()
    pairs = set()
    pos = 0
    while pos < len(text):
        branch = _WORD.match(text, pos)
        if not branch or text.endswith("|"):
            return frozenset()
        pos = branch.end()
        prefix, optional, sep, tail, grouped, words = branch.groups()
        marks = sep or grouped or ""
        suffixes = words.split("|") if words else [tail or ""]
        for suffix in suffixes:
            choices = [prefix + c + suffix for c in marks or ("",)]
            if optional:
                choices.append(prefix[:-1])
            for word in choices:
                # An earlier word boundary can stop a match before a separator.
                if not word or word in seen or re.split(r"[.-]", word, maxsplit=1)[0] in seen:
                    return frozenset()
                seen.add(word)
            if len(seen) > 64:
                return frozenset()
            if set(marks) == {old, new}:
                before, after = prefix + old + suffix, prefix + new + suffix
                if before.replace(old, new) == after:
                    pairs.add((digest(before), digest(after)))
    return frozenset(pairs)


def _mask(chars: str, insensitive: bool) -> int:
    letters = (
        chars.replace("a-z", "abcdefghijklmnopqrstuvwxyz")
        .replace("A-Z", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        .replace("0-9", "0123456789")
    )
    if letters.count("-") > 1 or "-" in letters.strip("-"):
        return 0
    if insensitive:
        letters = letters.lower() + letters.upper()
    return sum(1 << ord(c) for c in set(letters))


def _classes(pattern: str, insensitive: bool) -> tuple[int, int] | None:
    """One edge character, or two edge characters around a repeated middle."""
    parts = re.fullmatch(
        r"\[([a-zA-Z0-9._-]{1,32})\]\|\[\1\]\[([a-zA-Z0-9._-]{1,32})\]\*\[\1\]", pattern
    )
    if not parts:
        return None
    edge, middle = (_mask(chars, insensitive) for chars in parts.groups())
    if not edge or not middle or edge & middle != edge:
        return None
    return edge, middle


def _pattern(node: ast.expr) -> tuple[str, set[str]] | None:
    match node:
        case ast.Call(
            ast.Attribute(ast.Name("re"), "compile"), [ast.Constant(str(value)), *rest], []
        ):
            if len(value) > 512 or not value.isascii() or len(rest) > 1:
                return None
            flags: set[str] = set()
            while rest:
                match rest.pop():
                    case ast.BinOp(a, ast.BitOr(), b):
                        rest.extend([a, b])
                    case ast.Attribute(ast.Name("re"), "ASCII" | "IGNORECASE" | "VERBOSE" as flag):
                        flags.add(flag)
                    case _:
                        return None
            if "VERBOSE" in flags:
                if "#" in value or re.search(r"\\\s|\[[^]]*\s", value):
                    return None
                value = "".join(value.split())
            return value, flags
    return None


class _Page:
    """Temporary declarations in one checked Python module."""

    def __init__(self, path: str, tree: ast.Module, rows: Mapping[str, _Declaration]):
        self.path = path
        self.tree = tree
        self.names = _bindings(tree, namespace_only=True)
        self.names.update(_scope(tree).redirected)
        module = path[:-3].replace("/", ".")
        self.classes = {
            cls.name: cls
            for cls in tree.body
            if isinstance(cls, ast.ClassDef)
            and self.names[cls.name] == 1
            and not cls.decorator_list
            and not cls.keywords
            and (row := rows.get(module + "::" + cls.name))
            and (row.kind, row.path, row.start, row.end)
            == ("class", path, cls.lineno, cls.end_lineno)
        }
        self.members = {name: _bindings(cls) for name, cls in self.classes.items()}
        self.functions = {
            row.qualified.partition("::")[2]: (row, fn)
            for row, fn in _functions(path, tree, rows)
            if not fn.decorator_list
            and not any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn))
        }
        changes = list(_mutations(tree))
        local = self._caches() if any(key == "*" for _, key in changes) else {}
        self.changed = Counter(local.get(obj, key) if obj else key for obj, key in changes)
        self.values = {name: value for name, value in map(_assigned, tree.body) if name and value}

    def owns(self, *names: str) -> bool:
        return (
            not self.names["*"]
            and not self.changed["*"]
            and all(self.names[name] == 1 and not self.changed[name] for name in names)
        )

    def _caches(self) -> dict[ast.expr, str]:
        """Scope a descriptor's nonescaping dictionary writes to its typed instance."""
        local: dict[ast.expr, str] = {}
        for method, (_, fn) in self.functions.items():
            if not method.endswith("::__get__") or len(_params(fn)) != 3:
                continue
            owner = _name(fn.args.args[1].annotation)
            if (
                owner in self.classes
                and not self.classes[owner].bases
                and not self.members[owner]["__getattribute__"]
                and method != owner + "::__get__"
            ):
                for ref in _dynamic_receivers(fn, method=True):
                    local[ref] = owner
        return local

    def member(self, owner: str, name: str) -> bool:
        if not owner:
            return self.owns(name)
        members = self.members.get(owner)
        return bool(
            members
            and self.owns(owner)
            and not self.changed[name]
            and members[name] == 1
            and not {"__getattribute__", "__getattr__", "__setattr__"}.intersection(members)
        )


def _original(fn: ast.FunctionDef) -> tuple[ast.Call, str] | None:
    """A successful check must return the argument, discarding the callee's result."""
    args = _params(fn)
    if not args or len(args) > 2 or (len(args) == 2 and args[0] != "self"):
        return None
    raw = args[-1]
    steps = _body(fn)
    match steps[:1]:
        case [ast.If(ast.UnaryOp(ast.Not(), ast.Name(test)), [ast.Raise()], [])] if test == raw:
            steps = steps[1:]
    match steps:
        case [
            ast.Try(
                [ast.Expr(ast.Call() as call)],
                [ast.ExceptHandler(_, _, [ast.Raise()])],
                [ast.Return(ast.Name(result))],
                [],
            )
        ]:
            pass
        case [ast.Expr(ast.Call() as call), ast.Return(ast.Name(result))]:
            pass
        case _:
            return None
    match call:
        case ast.Call(
            ast.Attribute(ast.Name(module), _),
            [ast.Name(arg)],
            [ast.keyword(str(flag), ast.Constant(True))],
        ):
            if raw == result == arg and not _bindings(fn)[module]:
                return call, flag
    return None


def _checked(fn: ast.FunctionDef, flag: str, target: _Page) -> tuple[int, int] | None:
    args = fn.args
    if (
        args.vararg
        or args.kwarg
        or args.posonlyargs
        or len(args.args) != 1
        or [a.arg for a in args.kwonlyargs] != [flag]
    ):
        return None
    match _body(fn):
        case [
            ast.If(
                ast.BoolOp(ast.And(), [ast.Name(enabled), ast.UnaryOp(ast.Not(), test)]),
                [ast.Raise()],
                [],
            ),
            *rest,
            ast.Return(),
        ] if enabled == flag:
            if any(isinstance(n, (ast.Raise, ast.Return)) for step in rest for n in ast.walk(step)):
                return None
        case _:
            return None
    match test:
        case ast.Call(ast.Attribute(ast.Name(pattern), "fullmatch"), [ast.Name(value)], []) if (
            value == args.args[0].arg
        ):
            if (
                target.owns(pattern)
                and not _bindings(fn)[pattern]
                and (expr := target.values.get(pattern))
                and (parts := _pattern(expr))
            ):
                return _classes(parts[0], "IGNORECASE" in parts[1])
    return None


def _visible(fn: ast.FunctionDef) -> Iterator[ast.stmt]:
    """Straight-line values and single-statement arms, without crossing an exit."""
    for step in _body(fn):
        yield step
        if isinstance(step, ast.If) and isinstance(step.test, (ast.Name, ast.Call, ast.Compare)):
            for arm in (step.body, step.orelse):
                if len(arm) == 1:
                    yield arm[0]
        if _stops(step):
            break


def _returns_argument(fn: ast.FunctionDef, caller: _Page) -> bool:
    params = _params(fn)
    if len(params) != 1 or _bindings(fn)[params[0]] != 1:
        return False
    for step in _visible(fn):
        match step:
            case ast.Return(ast.Name(name)) if name == params[0]:
                return True
            case ast.Return(ast.Call(ast.Name(cls), [ast.Name(name)], [])) if name == params[0]:
                return cls in caller.classes and caller.owns(cls) and not _bindings(fn)[cls]
    return False


def _replacement(fn: ast.FunctionDef, caller: _Page) -> tuple[str, str] | None:
    match _body(fn):
        case [ast.Return(ast.expr() as expr)]:
            if (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Name)
                and len(expr.args) == 1
                and not expr.keywords
            ):
                if (
                    not caller.owns(expr.func.id)
                    or _bindings(fn)[expr.func.id]
                    or not (wrap := caller.functions.get(expr.func.id))
                    or not _returns_argument(wrap[1], caller)
                ):
                    return None
                expr = expr.args[0]
            match expr:
                case ast.Call(
                    ast.Attribute(ast.Name(arg), "replace"),
                    [ast.Constant(str(old)), ast.Constant(str(new))],
                    [],
                ) if _params(fn) == (arg,) and old != new and {old, new} <= _SEPARATORS.keys():
                    return old, new
    return None


def _matched(step: ast.stmt, name: str) -> ast.stmt | None:
    """The only action on a successful match, with no alternative assignment."""
    match step:
        case ast.If(
            ast.Compare(ast.Name(check), [ast.IsNot()], [ast.Constant(None)]), [action], []
        ) if check == name:
            return action
    return None


def _converted(fn: ast.FunctionDef, caller: _Page) -> tuple[ast.Call, str, str, str, str] | None:
    """A typed caller selects a literal rule and converts the entire matched token."""
    params = _params(fn)
    if len(params) != 1:
        return None
    receiver = params[0]
    steps = _body(fn)
    match steps[:1]:
        case [ast.Assign([ast.Name()], ast.Attribute(ast.Name(obj), _))] if obj == receiver:
            steps = steps[1:]
    if len(steps) < 2:
        return None
    result, call = _assigned(steps[0])
    match call:
        case ast.Call(
            ast.Attribute(ast.Name(obj), _),
            [ast.Subscript(ast.Attribute(ast.Name(base), field), ast.Constant(str(key)))],
            [],
        ) if obj == base == receiver:
            pass
        case _:
            return None
    match _matched(steps[1], result):
        case ast.Return(
            ast.Call(ast.Name(convert), [ast.Subscript(ast.Name(found), ast.Constant(0))], [])
        ) if found == result:
            bindings = _bindings(fn)
            if (
                bindings[receiver] == 1
                and not bindings[convert]
                and caller.owns(convert)
                and (helper := caller.functions.get(convert))
                and (pair := _replacement(helper[1], caller))
            ):
                return call, field, key, *pair
    return None


def _matcher(fn: ast.FunctionDef) -> str:
    """The scanner returns the match directly, optionally advancing a cursor."""
    params = _params(fn)
    if len(params) != 2 or params[0] != "self" or _bindings(fn)[params[1]] != 1:
        return ""
    steps = _body(fn)
    match steps[:1]:
        case [
            ast.Assert(
                ast.Compare(ast.Attribute(ast.Name("self"), _), [ast.Is()], [ast.Constant(None)])
            )
        ]:
            steps = steps[1:]
    match steps:
        case [ast.Return(ast.Call() as call)]:
            pass
        case [
            ast.Assign([ast.Name(saved)], ast.Call() as call),
            guard,
            ast.Return(ast.Name(output)),
        ] if saved == output:
            match _matched(guard, saved):
                case ast.Assign(
                    [ast.Attribute(ast.Name("self"), _)],
                    ast.Call(ast.Attribute(ast.Name(source), "end"), [], []),
                ) if source == saved:
                    pass
                case _:
                    return ""
        case _:
            return ""
    match call:
        case ast.Call(ast.Attribute(ast.Name(name), "match"), [text, *offset], []) if (
            name == params[1] and len(offset) <= 1 and all(map(_attr, offset))
        ):
            return _attr(text)
    return ""


def _reaches(caller: _Page, owner: str, field: str, user: str) -> tuple[str, set[ast.expr]] | None:
    """Follow the constructed scanner as a first argument through typed local helpers."""
    tables: set[str] = set()
    reads: set[ast.expr] = set()
    forwards: dict[str, set[str]] = {}
    pending: set[str] = set()
    for name, (_, fn) in caller.functions.items():
        if "::" in name or not fn.args.args or not caller.owns(name):
            continue
        arg = fn.args.args[0]
        match _body(fn):
            case [
                ast.Return(
                    ast.Call(
                        ast.Name(start),
                        [
                            ast.Call(
                                ast.Name(cls),
                                [ast.Name(raw)],
                                [ast.keyword(key, ast.Name(table) as ref)],
                            )
                        ],
                        [],
                    )
                )
            ] if cls == owner and key == field and raw == arg.arg:
                if any(_bindings(fn)[n] for n in (start, cls, table)):
                    return None
                tables.add(table)
                reads.add(ref)
                pending.add(start)
        if _name(arg.annotation) == owner:
            bindings = _bindings(fn)
            if bindings[arg.arg] == 1:
                forwards[name] = set()
                for step in _visible(fn):
                    value = step.value if isinstance(step, ast.Return) else _assigned(step)[1]
                    if isinstance(value, ast.List) and len(value.elts) == 1:
                        value = value.elts[0]
                    match value:
                        case ast.Call(ast.Name(dst), [ast.Name(obj), *_]) if (
                            obj == arg.arg and not bindings[dst]
                        ):
                            forwards[name].add(dst)
    visited: set[str] = set()
    while pending and len(visited) < 32:
        current = pending.pop()
        visited.add(current)
        pending.update(set(forwards.get(current, ())) - visited)
    return (tables.pop(), reads) if not pending and len(tables) == 1 and user in visited else None


def _read_only(tree: ast.Module, name: str, field: str, reads: set[ast.expr]) -> bool:
    """A table or its alias may be indexed, never passed on or updated."""
    aliases = {name}
    for node in ast.walk(tree):
        match node:
            case ast.Subscript(ref, _, ast.Load()):
                reads.add(ref)
            case ast.Assign([ast.Name(alias)], ast.Attribute(_, attr) as ref) if attr == field:
                aliases.add(alias)
                reads.add(ref)
            case ast.Compare(
                ast.Attribute(_, attr) as left, [ast.Is() | ast.IsNot()], [ast.Name(other) as ref]
            ) if attr == field and other == name:
                reads.update((left, ref))
            case ast.Compare(_, [ast.In()], [ast.Attribute(_, attr) as ref]) if attr == field:
                reads.add(ref)
    return all(
        node in reads
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.Name)
            and node.id in aliases
            or isinstance(node, ast.Attribute)
            and node.attr == field
        )
        and isinstance(node.ctx, ast.Load)
    )


def _table(
    caller: _Page, target: _Page, owner: str, field: str, source: str, user: str
) -> ast.Dict | None:
    if (
        target.changed[field] != 1
        or caller.changed[field]
        or not target.member(owner, "__init__")
        or target.classes[owner].bases
        or not (init := target.functions.get(owner + "::__init__"))
    ):
        return None
    fn = init[1]
    if len(fn.args.args) != 2 or fn.args.args[0].arg != "self":
        return None
    fields = {}
    for stmt in _body(fn):
        match stmt:
            case ast.Assign([ast.Attribute(ast.Name("self"), name)], value) | ast.AnnAssign(
                ast.Attribute(ast.Name("self"), name), _, ast.expr() as value
            ):
                if name in fields or not isinstance(value, (ast.Constant, ast.Name)):
                    return None
                fields[name] = _name(value)
            case _:
                return None
    parameter = fields.get(field)
    if (
        not parameter
        or fields.get(source) != fn.args.args[1].arg
        or [a.arg for a in fn.args.kwonlyargs] != [parameter]
        or not (use := _reaches(caller, owner, parameter, user))
    ):
        return None
    name, reads = use
    if not all(_read_only(tree, name, field, reads) for tree in (target.tree, caller.tree)):
        return None
    table_value = target.values.get(name)
    module = target.path.rsplit("/", 1)[-1][:-3]
    if (
        isinstance(table_value, ast.Dict)
        and caller.owns(name)
        and target.owns(name)
        and any(
            isinstance(s, ast.ImportFrom)
            and s.module == module
            and s.level == 1
            and any(a.name == name and not a.asname for a in s.names)
            for s in caller.tree.body
        )
    ):
        return table_value
    return None


def _alternatives(table: ast.Dict, key: str, old: str, new: str, digest: _Digest) -> _Forms:
    keys = [x.value for x in table.keys if isinstance(x, ast.Constant) and isinstance(x.value, str)]
    if len(table.keys) != len(set(keys)) or len(keys) > 64 or key not in keys:
        return frozenset()
    rule = _pattern(table.values[keys.index(key)])
    if not rule or "IGNORECASE" in rule[1]:
        return frozenset()
    return _forms(rule[0], old, new, digest)


def _uses(
    caller: _Page,
    target: _Page,
    sources: Mapping[str, str],
    catalog: FileCatalog,
    calls: set[tuple[bytes, tuple[int, int]]],
    digest: _Digest,
) -> Iterator[Site | None]:
    if (
        not target.owns("re")
        or target.changed["compile"]
        or not any(
            isinstance(n, ast.Import) and any(a.name == "re" and not a.asname for a in n.names)
            for n in target.tree.body
        )
    ):
        return
    for row, fn in caller.functions.values():
        if original := _original(fn):
            call, flag = original
            if not isinstance(call.func, ast.Attribute):
                continue
            name = call.func.attr
            module = _name(call.func.value)
            owner = row.qualified.partition("::")[2].rpartition("::")[0]
            if (
                (digest(name), _span(call.lineno, call.lineno)) in calls
                and caller.member(owner, fn.name)
                and caller.owns(module)
                and target.owns(name)
                and not caller.changed[name]
                and (helper := target.functions.get(name))
                and module_import(caller.tree, Link(row, helper[0], "calls"), sources) == module
            ):
                classes = _checked(helper[1], flag, target)
                yield Site(target.path, caller.path, frozenset(), *classes) if classes else None
        elif converted := _converted(fn, caller):
            call, field, key, old, new = converted
            if not isinstance(call.func, ast.Attribute):
                continue
            name = call.func.attr
            owner = _name(fn.args.args[0].annotation)
            owners = catalog._owners.get(owner, ())
            if (
                (digest(name), _span(call.lineno, call.lineno)) in calls
                and caller.owns(fn.name, owner)
                and target.owns(owner)
                and len(owners) == 1
                and owners[0].path == target.path
                and _direct_import(caller.tree, Link(row, owners[0], "calls"), sources)
                and not caller.changed[name]
                and target.member(owner, name)
                and (helper := target.functions.get(owner + "::" + name))
                and (source := _matcher(helper[1]))
            ):
                table = _table(caller, target, owner, field, source, fn.name)
                forms = _alternatives(table, key, old, new, digest) if table else frozenset()
                yield Site(target.path, caller.path, forms) if forms else None


def _exposed(
    caller: _Page,
    target: _Page,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    writes: dict[str, set[str]],
    *,
    mutable: bool,
) -> bool:
    """A sibling can patch either end or import the shared mutable table."""
    pages = (caller, target)
    modules = {page.path.rpartition("/")[2][:-3] for page in pages}
    names = {"*", "__dict__", "__class__", "compile"}
    for page in pages:
        names.update(page.names)
        names.update(fn.name for _, fn in page.functions.values())
    tables = {
        key for key, value in target.values.items() if mutable and isinstance(value, ast.Dict)
    }
    for path, source in sources.items():
        if path in (caller.path, target.path) or not any(mod in source for mod in modules):
            continue
        if path not in writes:
            writes[path] = _writes(source_tree(path, sources, trees))
        if names & writes[path] or tables and tables.intersection(referenced_members(trees[path])):
            return True
    return False


def _near(doc: Document, term: bytes, span: tuple[int, int]) -> bool:
    """Cheap nomination only. Inspect the posted term around the linked declaration or call."""
    ends = doc.layout.ends
    positions = doc.positions.get(term, ())
    start, stop = span
    if not positions or start >= len(ends):
        return False
    i = bisect_left(positions, ends[start - 1] if start else 0)
    return i < len(positions) and positions[i] < ends[min(stop, len(ends) - 1)]


def _candidates(
    sources: Mapping[str, str], docs: tuple[Document, ...], links: Links, digest: _Digest
) -> dict[tuple[str, str], set[tuple[bytes, tuple[int, int]]]]:
    # Check existing postings before opening any syntax tree. Comments and
    # unrelated uses can nominate a pair, but cannot establish either rule.
    compile_key, full, match_key, replace_key, enabled = (
        digest(_base(word)) for word in ("compile", "fullmatch", "match", "replace", "true")
    )
    indexed = {doc.path: doc for doc in docs}
    rules = {doc.path for doc in docs if compile_key in doc.positions}
    if not rules:
        return {}
    words = {path for path in rules if r"\b" in sources[path]}
    candidates: dict[tuple[str, str], set[tuple[bytes, tuple[int, int]]]] = {}
    for pair, group in links.items():
        if (
            rules.isdisjoint(pair)
            or _package(pair[0]) != _package(pair[1])
            or _package(pair[0]) not in sources
        ):
            continue
        for link in group:
            if link.kind not in ("named", "typed"):
                continue
            a, b, call, decl = (
                (link.a, link.b, link.left[0], link.right[0])
                if link.from_left
                else (link.b, link.a, link.right[0], link.left[0])
            )
            if b in rules and (
                _near(indexed[b], full, decl)
                and _near(indexed[a], enabled, call)
                or b in words
                and replace_key in indexed[a].positions
                and _near(indexed[b], match_key, decl)
            ):
                candidates.setdefault((a, b), set()).add((link.symbol, call))
    return candidates


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    docs: tuple[Document, ...],
    links: Links,
    digest: _Digest,
) -> tuple[Site, ...]:
    """Only existing passage links can nominate a checked sibling."""
    if (
        not links
        or not 3 <= len(sources) <= 64
        or sum(m.size_bytes or 0 for m in catalog._modules) > 1024 * 1024
    ):
        return ()
    candidates = _candidates(sources, docs, links, digest)
    if not candidates or len(candidates) > 16:
        return ()
    if sum(map(len, catalog._owners.values())) > 4096:
        return ()
    participants = {path for pair in candidates for path in pair}
    rows = [row for group in catalog._owners.values() for row in group if row.path in participants]
    counts = Counter(row.qualified for row in rows)
    verified = {r.qualified: r for r in rows if counts[r.qualified] == 1 and r.tier == "treesitter"}
    paths = set(sources)
    pages: dict[str, _Page] = {}
    writes: dict[str, set[str]] = {}
    found: list[Site] = []
    checks = 0
    for (a, b), calls in candidates.items():
        if not _module_path(a, paths) or not _module_path(b, paths):
            return ()
        try:
            for path in a, b, _package(a):
                if path not in pages:
                    pages[path] = _Page(path, source_tree(path, sources, trees), verified)
            package = pages[_package(a)]
            if package.changed or any(
                package.names[n] for n in ("*", "__getattr__", b.rpartition("/")[2][:-3])
            ):
                continue
            for site in _uses(pages[a], pages[b], sources, catalog, calls, digest):
                # Failed table walks count against the same budget as successful ones.
                checks += 1
                if checks > 16:
                    return ()
                if site:
                    if _exposed(
                        pages[a], pages[b], sources, trees, writes, mutable=bool(site.forms)
                    ):
                        return ()
                    found.append(site)
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            return ()
    return tuple(found)
