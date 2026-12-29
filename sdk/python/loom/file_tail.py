"""Follow a formatting decision into a loop that keeps a nonempty prefix."""

from __future__ import annotations

import ast
import re
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import paired_locations, sentences
from loom.file_intervals import _plain_fields
from loom.file_keyed_records import replacements
from loom.file_lookups import _body, _params
from loom.file_string_parts import _writes
from loom.file_validators import _bindings, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link


def _key(field: str) -> bytes:
    return sha256(field.encode()).digest()


_TRACE = re.compile(
    r"(?:[Tt]race|[Ff]ollow|[Ww]alk me from) (?:the )?(?:decision|choice|option)"
    r"(?: in ([A-Za-z_]\w*))? to (?:drop|remove|strip|trim) trailing (?:zeroe?s|0s) "
    r"(?:through )?to the loop that (?:retains|preserves|keeps|leaves) "
    r"(?:one|the (?:last|final)(?: remaining)?) ([a-z]+) (?:component|part|element)(?: in place)?"
)
_VALUE = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*"
_TRANSFORM = re.compile(
    rf"[Ww]hy does (?:(\w+) (?:turn|convert) )?({_VALUE}) (?:into|end up as|become) ({_VALUE})"
)
_RESULT = re.compile(rf"I get ({_VALUE}) from (\w+) when I give it ({_VALUE})")


# A report can identify the operand class in place of a function name.
_FORMAT = re.compile(
    r"(?:[Oo]ur |[Tt]he |[Aa] )?[a-z]+ (?:formats|normalizes|canonicalizes|converts) "
    rf"(?:the )?([a-z]+) (?:string|value|number) ({_VALUE}) (?:to|as|into) ({_VALUE})"
)
_CHOICE = re.compile(
    r"(?:[Ww]here|[Hh]ow) does the (?:formatter|normalizer|converter) "
    r"(?:decide|choose) whether to (?:trim|strip|remove|drop) trailing (?:zeroe?s|0s)"
)
_KEEP = re.compile(
    r"(?:how|where) does ([A-Z][a-zA-Z]+) (?:avoid (?:removing|stripping|dropping) every "
    r"|(?:keep|retain|preserve) (?:at least )?one )([a-z]+) (?:component|part|element)"
)


class Retained(NamedTuple):
    owner: str
    field: bytes
    unique_names: bool


class Request(NamedTuple):
    caller: str
    owner: str
    field: bytes

    def candidate(self, link: Link) -> bool:
        if (
            link.kind != "calls"
            or link.target.kind not in ("function", "method")
            or link.target.path == link.caller.path
        ):
            return False
        if self.caller:
            return link.caller.name == self.caller
        parts = link.target.qualified.split("::")
        return len(parts) == 3 and parts[1] == self.owner

    def matches(self, name: str, retained: Retained | None) -> bool:
        if not retained or retained.field != self.field:
            return False
        if self.caller:
            return retained.unique_names and name == self.caller
        return retained.owner == self.owner


def _reduced(before: str, after: str) -> bool:
    values = before.split(".")
    while len(values) > 1 and values[-1] == "0":
        values.pop()
    return before != after and ".".join(values) == after


def _owner(query: str) -> Request | None:
    pair = paired_locations(query)
    if not pair or not _CHOICE.fullmatch(pair.first) or not (keep := _KEEP.fullmatch(pair.second)):
        return None
    if pair.report:
        report = _FORMAT.fullmatch(pair.report)
        if not report or report[1] != keep[1].lower() or not _reduced(report[2], report[3]):
            return None
    return Request("", keep[1], _key(keep[2]))


def tail_request(query: str) -> Request | None:
    if len(query) > 256 or "trailing " not in query:
        return None
    if owner := _owner(query):
        return owner
    parts = sentences(query)
    if len(parts) not in (1, 2):
        return None
    for i, step in enumerate(parts):
        if not (trace := _TRACE.fullmatch(step.action)):
            continue
        name = trace[1]
        if len(parts) == 2:
            report = parts[1 - i].text
            if change := _TRANSFORM.fullmatch(report):
                origin, before, after = change.groups()
            elif example := _RESULT.fullmatch(report):
                after, origin, before = example.groups()
            else:
                return None
            if name and origin and name != origin:
                return None
            name = name or origin
            if not _reduced(before, after):
                return None
        if name:
            return Request(name, "", _key(trace[2]))
    return None


def _conversion(stmt: ast.stmt, value: str) -> str:
    """A string input must reach the receiver through a direct constructor."""
    match stmt:
        case ast.If(
            ast.Call(ast.Name("isinstance"), [ast.Name(arg), ast.Name("str")], []),
            [
                ast.Try(
                    [
                        ast.Assign(
                            [ast.Name(output)], ast.Call(ast.Name(owner), [ast.Name(operand)], [])
                        )
                    ],
                    [
                        ast.ExceptHandler(
                            ast.Name(),
                            None,
                            [ast.Return(ast.Call(ast.Name("str"), [ast.Name(saved)], []))],
                        )
                    ],
                    [],
                    [],
                )
            ],
            [],
        ) if arg == value == output == operand == saved:
            return owner
    return ""


def _conditional_call(fn: ast.FunctionDef) -> tuple[str, str] | None:
    """Return the receiver type and the operation enabled by default."""
    if fn.decorator_list or fn.args.posonlyargs or fn.args.vararg or fn.args.kwarg:
        return None
    match fn.args:
        case ast.arguments(
            args=[ast.arg(value)], kwonlyargs=[ast.arg(option)], kw_defaults=[ast.Constant(True)]
        ):
            pass
        case _:
            return None
    body = _body(fn)
    if len(body) != 2 or not (owner := _conversion(body[0], value)):
        return None
    match body[-1]:
        case ast.Return(
            ast.Call(
                ast.Name("str"),
                [
                    ast.IfExp(
                        ast.Name(test),
                        ast.Call(ast.Attribute(ast.Name(receiver), method), [], []),
                        ast.Name(kept),
                    )
                ],
                [],
            )
        ) if option == test and value == receiver == kept:
            if {value, option, owner}.isdisjoint({"str", "isinstance"}) and len(
                {value, option, owner}
            ) == 3:
                return owner, method
    return None


def _trim_loop(step: ast.stmt, items: str, end: str) -> bool:
    # A numeric pattern also matches a float or boolean with equal value.
    if any(type(n.value) is not int for n in ast.walk(step) if isinstance(n, ast.Constant)):
        return False
    match step:
        case ast.While(
            ast.BoolOp(
                ast.And(),
                [
                    ast.Compare(ast.Name(index), [ast.Gt()], [ast.Constant(1)]),
                    ast.Compare(
                        ast.Subscript(
                            ast.Name(seq), ast.BinOp(ast.Name(last), ast.Sub(), ast.Constant(1))
                        ),
                        [ast.Eq()],
                        [ast.Constant(0)],
                    ),
                ],
            ),
            [ast.AugAssign(ast.Name(updated), ast.Sub(), ast.Constant(1))],
            [],
        ):
            return seq == items and index == end == last == updated
    return False


def _copy(steps: list[ast.stmt], owner: str, field: str, items: str, end: str) -> bool:
    """The slice must be the final value of this same field on the returned copy."""
    match steps:
        case [
            ast.If(
                ast.Compare(
                    ast.Name(count), [ast.Eq()], [ast.Call(ast.Name("len"), [ast.Name(seq)], [])]
                ),
                [ast.Return(ast.Name("self"))],
                [],
            ),
            ast.Assign(
                [ast.Name(dest)],
                ast.Call(ast.Attribute(ast.Name(cls), "__new__"), [ast.Name(arg)], []),
            ),
            *writes,
            ast.Return(ast.Name(result)),
        ] if owner == cls == arg and dest == result and count == end and seq == items:
            pass
        case _:
            return False
    if dest in (items, end, "self", "len", owner):
        return False
    found = False
    for step in writes:
        match step:
            case ast.Assign([ast.Attribute(ast.Name(to), attr)], val) if (
                to == dest and not attr.startswith("__")
            ):
                if attr == field:
                    if found or not isinstance(val, ast.Subscript) or _name(val.value) != items:
                        return False
                    cut = val.slice
                    if (
                        not isinstance(cut, ast.Slice)
                        or cut.lower
                        or cut.step
                        or _name(cut.upper) != end
                    ):
                        return False
                    found = True
                elif (
                    not isinstance(val, ast.Attribute)
                    or _name(val.value) != "self"
                    or val.attr != attr
                ):
                    return False
            case _:
                return False
    return found


def _retained_field(fn: ast.FunctionDef, cls: ast.ClassDef) -> str:
    """Identify which collection the loop trims without keeping the source."""
    if _params(fn) != ("self",):
        return ""
    owner = cls.name
    match _body(fn):
        case [
            ast.Assign([ast.Name(items)], ast.Attribute(ast.Name("self"), field)),
            ast.Assign([ast.Name(end)], ast.Call(ast.Name("len"), [ast.Name(seq)], [])),
            ast.While() as loop,
            *rest,
        ] if items == seq and len({items, end, "self", "len", owner}) == 5:
            if _trim_loop(loop, items, end) and _copy(rest, owner, field, items, end):
                names = _bindings(cls)
                if names[fn.name] == 1 and not any(
                    names[h] for h in ("__getattribute__", "__setattr__", "__new__")
                ):
                    return field
    return ""


def _may_replace(writes: set[str], method: str) -> bool:
    # Either module can replace the method on its class or on an instance.
    return not writes.isdisjoint(
        {
            method,
            "*",
            "__dict__",
            "__str__",
            "__getattribute__",
            "__setattr__",
            "__new__",
            "__bases__",
        }
    )


class TailIndex:
    """Record the two halves independently while the trees for existing call edges are live."""

    def __init__(self, catalog: FileCatalog) -> None:
        self._owners = catalog._owners
        self._targets: dict[_Declaration, tuple[str, set[tuple[str, str]]]] = {}
        self._fields: dict[_Declaration, str] = {}

    def record(
        self, row: _Declaration, node: ast.FunctionDef, tree: ast.Module, cls: ast.ClassDef | None
    ) -> None:
        if (
            row.tier != "treesitter"
            or row.kind not in ("method", "function")
            or self._owners.get(row.name, ()).count(row) != 1
        ):
            return
        module = row.path[:-3].replace("/", ".")
        if cls is None:
            if row.qualified != f"{module}::{row.name}" or not (choice := _conditional_call(node)):
                return
            owner, method = choice
            names = _bindings(tree)
            writes = _writes(tree)
            if (
                names[row.name] != 1
                or names[owner] != 1
                or any(names[k] for k in ("*", "isinstance", "str", method))
                or _may_replace(writes, method)
            ):
                return
            # Only a direct import identifies the type of the string conversion.
            for statement in tree.body:
                if (
                    not isinstance(statement, ast.ImportFrom)
                    or statement.level != 1
                    or not statement.module
                ):
                    continue
                if any(a.name == owner and not a.asname for a in statement.names):
                    package = module.rpartition(".")[0]
                    self._targets[row] = (
                        f"{package}.{statement.module}::{owner}::{method}",
                        replacements(tree),
                    )
            return
        if row.qualified != f"{module}::{cls.name}::{row.name}" or not (
            field := _retained_field(node, cls)
        ):
            return
        classes = self._owners.get(cls.name, ())
        if (
            len(classes) != 1
            or classes[0].qualified != f"{module}::{cls.name}"
            or classes[0].path != row.path
        ):
            return
        if (classes[0].start, classes[0].end) != (cls.lineno, cls.end_lineno):
            return
        if _may_replace(_writes(tree), row.name):
            return
        names = _bindings(tree)
        if (
            names[cls.name] == 1
            and not any(names[k] for k in ("*", "len", row.name))
            and _plain_fields(tree, cls.name, {field}, names)
        ):
            # Instance stores on the copy and other classes need not be unique.
            # A store on the class can install a descriptor from inside any method.
            if (cls.name, field) not in replacements(tree):
                self._fields[row] = field

    def field(self, caller: _Declaration, target: _Declaration) -> Retained | None:
        binding = self._targets.get(caller)
        field = self._fields.get(target)
        if not binding or binding[0] != target.qualified or not field:
            return None
        owner = target.qualified.split("::")[-2]
        if (owner, field) in binding[1]:
            return None
        # A class identifies the operand even when a different file reuses the
        # caller's name. Count every verified caller before deciding uniqueness.
        unique = len(self._owners[caller.name]) == len(self._owners[target.name]) == 1
        return Retained(owner, _key(field.lstrip("_")), unique)
