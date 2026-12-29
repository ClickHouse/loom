"""Match a generator's legacy version alias to a module-qualified yield from."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_flow_roles import _stops
from loom.file_intent import LocationPair, paired_locations, simple_report
from loom.file_lookups import _assigned, _body, _params
from loom.file_scoped_pairs import restricted_location
from loom.file_selection import _EXCLUSION
from loom.file_validators import _bindings, _digest, _name

if TYPE_CHECKING:
    from loom.file_links import Link

_VERSIONS = re.compile(
    r"(?<!\S)([a-z]+[0-9]+) (?:alongside|and|next to|together with) ([a-z]+_[0-9]+_[0-9]+)(?= |,|$)"
)
_ALIAS_NAME = r"(?:that|the|this) (?:legacy |old )?alias"
_ALIAS = re.compile(
    rf"where (?:is {_ALIAS_NAME} (?:emitted|yielded|generated)|"
    rf"does (?:the (?:code|generator|helper)|it) (?:emit|yield|generate) {_ALIAS_NAME})"
)
_OUTPUTS = r"(?:the |these |those )?(?:resulting )?([a-z]+s) "
_FORWARD = re.compile(
    rf"where (?:are {_OUTPUTS}|do {_OUTPUTS}get )"
    r"(?:included in|added to|forwarded to) (?:the )?(.+)"
)
_SEQUENCE = re.compile(r"([a-z]+) ([a-z]+) (?:sequence|list|stream)")
_SEQUENCE_OF = re.compile(r"(?:sequence|list|stream) of ([a-z]+) ([a-z]+)s")


def candidate(caller: str, helper: str) -> bool:
    subject, sep, result = helper.strip("_").partition("_")
    return bool(sep and result.endswith("s") and caller.strip("_").endswith("_" + subject + "s"))


class Aliases(NamedTuple):
    values: frozenset[bytes]


class Table(NamedTuple):
    name: str
    constructor: str
    aliases: Aliases


class Request(NamedTuple):
    caller: str
    target: str
    key: bytes
    reverse: bool

    def candidate(self, link: Link) -> bool:
        return (
            link.kind == "calls"
            and link.caller.path.endswith(".py")
            and link.target.path.endswith(".py")
            and self.names(link.caller.name, link.target.name)
        )

    def names(self, caller: str, target: str) -> bool:
        return caller.strip("_") == self.caller and target.strip("_") == self.target


def requested(query: str) -> bool:
    """Both questions can fit the form while the report names no versions."""
    pair = paired_locations(query)
    return pair is not None and any(
        _ALIAS.fullmatch(one.lower()) and _FORWARD.fullmatch(two.lower())
        for one, two in ((pair.first, pair.second), (pair.second, pair.first))
    )


def request(query: str, pair: LocationPair) -> Request | None:
    if "alias" not in query.lower() or _EXCLUSION.search(query):
        return None
    versions = _VERSIONS.search(pair.report)
    if not versions:
        return None
    cleaned = re.sub(" +", " ", pair.report.replace(versions[0], "two forms", 1))
    cleaned = re.sub(
        r"^for (?:one|each|a single) (?:architecture|variant|platform|target),? ",
        "",
        cleaned,
        flags=re.I,
    )
    if (
        not simple_report(cleaned)
        or restricted_location(cleaned)
        or re.search(
            r"\b(?:exclud(?:e[sd]?|ing)|omit(?:s|ted|ting)?|"
            r"lack(?:s|ed|ing)?|missing|fail(?:ed|s|ing)? to)\b",
            cleaned,
            re.I,
        )
    ):
        return None
    for reverse in (False, True):
        one, two = (pair.second, pair.first) if reverse else (pair.first, pair.second)
        if _ALIAS.fullmatch(one.lower()) and (flow := _FORWARD.fullmatch(two.lower())):
            collection = _SEQUENCE.fullmatch(flow[3]) or _SEQUENCE_OF.fullmatch(flow[3])
            if not collection:
                continue
            owner, item = collection.groups()
            caller = f"{owner}_{item}s"
            target = f"{item}_{flow[1] or flow[2]}"
            return Request(caller, target, _digest(" ".join(versions.groups())), reverse)
    return None


def _ends_scan(step: ast.stmt) -> bool:
    return isinstance(step, (ast.Return, ast.Raise, ast.Continue, ast.Break)) or (
        isinstance(step, ast.If) and _stops(step)
    )


def forwarded(fn: ast.FunctionDef, module: str, target: str) -> bool:
    """A direct yield from retains every item emitted by this particular module."""
    args = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
    writes = _bindings(fn)
    if fn.decorator_list or writes[module]:
        return False
    for stmt in _body(fn):
        if _ends_scan(stmt):
            break
        local, value = _assigned(stmt)
        if local and value is not None:
            args.add(local)
        match stmt:
            case ast.Expr(
                ast.YieldFrom(ast.Call(ast.Attribute(ast.Name(obj), method), [ast.Name(arg)], []))
            ) if obj == module and method == target and arg in args and writes[arg] == 1:
                return True
    return False


class _Use(NamedTuple):
    table: str
    constructor: str
    family: str
    major: int | None
    minor: int | None
    same: bool


def _yields(
    standard: ast.stmt, branch: ast.stmt, item: str, writes: Mapping[str, int]
) -> tuple[str, str, str] | None:
    match standard, branch:
        case (
            ast.Expr(
                ast.Yield(
                    ast.Call(
                        ast.Attribute(ast.Constant(str(fmt)), "format"),
                        [ast.Starred(ast.Name(key)), ast.Name(current)],
                        [],
                    )
                )
            ),
            ast.If(
                ast.NamedExpr(
                    ast.Name(alias),
                    ast.Call(
                        ast.Attribute(ast.Name(table), "get"),
                        [ast.Name(version)],
                        [],
                    ),
                ),
                [
                    ast.Expr(
                        ast.Yield(
                            ast.JoinedStr(
                                [
                                    ast.FormattedValue(ast.Name(label), -1, None),
                                    ast.Constant("_"),
                                    ast.FormattedValue(ast.Name(suffix), -1, None),
                                ]
                            )
                        )
                    )
                ],
                [],
            ),
        ) if (
            item == current == suffix
            and version == key
            and alias == label
            and len({version, item, alias, table}) == 4
            and writes.get(alias) == writes.get(key) == 1
            and not writes.get(table)
            and (name := re.fullmatch(r"([a-z]+)_\{\}_\{\}_\{\}", fmt))
        ):
            return table, key, name[1]
    return None


def _components(args: list[ast.expr]) -> tuple[int | None, int | None, bool] | None:
    if len(args) != 2:
        return None
    parts: list[int | None] = []
    names: list[list[str]] = []
    for arg in args:
        if isinstance(arg, ast.Constant) and type(arg.value) is int:
            parts.append(arg.value)
            continue
        # Compare the entire path. A computed receiver need not be stable.
        path = []
        while isinstance(arg, ast.Attribute):
            path.append(arg.attr)
            arg = arg.value
        if not isinstance(arg, ast.Name):
            return None
        names.append([*path, arg.id])
        parts.append(None)
    same = len(names) == 2 and names[0] == names[1]
    return parts[0], parts[1], same


def _uses(fn: ast.FunctionDef) -> Iterator[_Use]:
    args = _params(fn)
    if len(args) != 1:
        return
    writes = _bindings(fn)
    if writes[args[0]] != 1:
        return
    for loop in _body(fn):
        if _ends_scan(loop):
            return
        if not (
            isinstance(loop, ast.For)
            and _name(loop.iter) == args[0]
            and (item := _name(loop.target))
            and writes[item] == 1
        ):
            continue
        pending: list[list[ast.stmt]] = [loop.body]
        while pending:
            body = pending.pop()
            for index, step in enumerate(body):
                if _ends_scan(step):
                    break
                if isinstance(step, ast.For):
                    pending.append(step.body)
                if not isinstance(step, ast.If) or not index or len(step.body) != 2:
                    continue
                declared, ctor = _assigned(body[index - 1])
                parts = _yields(step.body[0], step.body[1], item, writes)
                if not parts or not isinstance(ctor, ast.Call) or not _name(ctor.func):
                    continue
                table, key, family = parts
                if (
                    key == declared
                    and not writes[_name(ctor.func)]
                    and isinstance(step.test, ast.Call)
                    and not step.test.keywords
                    and tuple(map(_name, step.test.args)) == (item, key)
                    and not ctor.keywords
                    and (parts_of_version := _components(ctor.args))
                ):
                    yield _Use(table, _name(ctor.func), family, *parts_of_version)


def _entries(mapping: ast.Dict, use: _Use) -> dict[tuple[int, int], str]:
    entries = {}
    for k, v in zip(mapping.keys, mapping.values, strict=True):
        match k, v:
            case (
                ast.Call(ast.Name(ctor), [ast.Constant(a), ast.Constant(b)], []),
                ast.Constant(str(alias)),
            ) if (
                ctor == use.constructor
                and type(a) is int
                and type(b) is int
                and 0 <= a < 10**6
                and 0 <= b < 10**6
                and re.fullmatch(r"[a-z]+[0-9]+", alias)
                and (a, b) not in entries
            ):
                entries[a, b] = alias
            case _:
                return {}
    return {
        (a, b): name
        for (a, b), name in entries.items()
        if (not use.same or a == b)
        and (use.major is None or use.major == a)
        and (use.minor is None or use.minor == b)
    }


def table(
    helper: ast.FunctionDef,
    tree: ast.Module,
    bindings: Mapping[str, int],
    redirected: frozenset[str],
) -> Table | None:
    uses = list(_uses(helper))
    if len(uses) != 1:
        return None
    use = uses[0]
    # A second read could mutate the dictionary through a subscript,
    # a method call or an alias before the generator uses it.
    if (
        bindings.get(use.table) != 1
        or bindings.get(use.constructor, 0) > 1
        or not redirected.isdisjoint((use.table, use.constructor))
        or sum(
            isinstance(n, ast.Name) and n.id == use.table and isinstance(n.ctx, ast.Load)
            for n in ast.walk(tree)
        )
        != 1
    ):
        return None
    for stmt in tree.body:
        name, value = _assigned(stmt)
        if name == use.table and isinstance(value, ast.Dict):
            pairs = _entries(value, use)
            if pairs:
                return Table(
                    use.table,
                    use.constructor,
                    Aliases(
                        frozenset(
                            _digest(f"{v} {use.family}_{a}_{b}") for (a, b), v in pairs.items()
                        )
                    ),
                )
    return None


def referenced_members(tree: ast.Module) -> frozenset[str]:
    # An imported alias in either module can mutate the table before use.
    members = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            members.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            members.update(item.name for item in node.names)
    return frozenset(members)
