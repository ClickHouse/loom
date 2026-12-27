"""Check which fields reach a Python string and which parts come from an archive name."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING

from loom.file_intent import sentences
from loom.file_lookups import _body, _params
from loom.file_validators import _attr, _bindings, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_FIND = r"(?:(?:show(?: me)?|find|identify|locate|point (?:me to|out)) (?:the )?|(?:which|what) )"
_FORMATTER = r"(?:formatting (?:code|logic|step)|formatter)"
_ORDER = re.compile(
    rf"(?:{_FIND}{_FORMATTER} (?:that )?|where does (?-i:str)\(\) )"
    r"(?:(?:determine|control|set|decide)s? (?:the )?order (?:of|for)|sorts?|orders?) "
    r"(?:the )?([a-z]\w*)('s | |\.)([a-z]\w*)",
    re.I,
)
_CHANGE = re.compile(
    r"why (?:can|does|might|would) (?:a round[ -]?trip (?:through|via|with) )?(?-i:str)\(\) "
    r"(?:rearrange|reorder|sort) (\w+)",
    re.I,
)
_ARCHIVE_NAME = r"(?:source )?archive(?: file)?(?: ?name)?"
_BOUNDARY = re.compile(
    rf"(?:(?:given|for|with) (?:an? |the )?{_ARCHIVE_NAME} whose |"
    rf"(?:my|our|an?|the) {_ARCHIVE_NAME}'s )"
    r"([a-z]+(?: [a-z]+)?) (?:contains|includes|has) ([a-z]+)[,.]? "
    rf"{_FIND}(?:line|code|step) (?:that )?(?:picks|selects|finds|chooses) (?:the )?"
    r"(?:last |rightmost )?([a-z]+) (?:(?:marking|that marks) (?:the )?boundary between|"
    r"separating|that separates) (?:the )?([a-z]+(?: [a-z]+)?) and (?:the )?([a-z]+)",
    re.I,
)
_SEPARATORS = {
    "hyphen": "-",
    "dash": "-",
    "underscore": "_",
    "dot": ".",
    "period": ".",
    "plus": "+",
}
_PLURALS = {
    word + ("es" if word.endswith(("sh", "s")) else "s"): char for word, char in _SEPARATORS.items()
}


def string_request(catalog: FileCatalog, query: str) -> str | None:
    """A filename alone cannot establish sorting or a split between two fields."""
    if len(query) > 256:
        return None
    prose = query.lower()
    order = re.search(
        rf"\b(?:{_FORMATTER}|where does str\(\)) .*?\b(?:orders?|sorts?)\b",
        prose,
    )
    split = (
        "archive" in prose
        and ("whose " in prose or re.search(rf"{_ARCHIVE_NAME}['’]s ", prose))
        and ("boundary between" in prose or "separat" in prose)
    )
    if not (order or split) or not all(m.path.endswith(".py") for m in catalog._modules):
        return None
    parts = sentences(query)
    if (
        split
        and 1 <= len(parts) <= 2
        and (len(parts) == 1 or not parts[0].asked)
        and (cut := _BOUNDARY.fullmatch(". ".join(p.action.lower() for p in parts)))
    ):
        field, plural, word, left, right = cut.groups()
        char = _SEPARATORS.get(word)
        if (
            char
            and char == _PLURALS.get(plural)
            and left in (field, field.split()[-1])
            and right != field.split()[-1]
            and any("filename" in name.split("_") for name in catalog._owners)
        ):
            # The shorter reference still needs the full label on the checked operand.
            return f"split:{char}:{field}:{right}"
    if order and 1 <= len(parts) <= 2 and (match := _ORDER.fullmatch(parts[0].action)):
        owner, separator, field = match.groups()
        if len(parts) == 2:
            change = _CHANGE.fullmatch(parts[1].action)
            if not change or change[1] not in ("them" if field.endswith("s") else "it", field):
                return ""
        if separator != "." and owner.islower():
            owner = owner.capitalize()
        rows = catalog._owners.get(owner, ())
        if (
            len(rows) == 1
            and rows[0].kind == "class"
            and len(catalog._matches(owner + ".__str__")) == 1
        ):
            return f"format:{owner}.{field}"
    # A conflicting operand must not fall back to a passage or filename match.
    return ""


def _sorted_field(value: ast.expr | None) -> str:
    match value:
        case ast.Call(
            ast.Attribute(ast.Constant(str()), "join"),
            [ast.Call(ast.Name("sorted"), [operand], [])],
            [],
        ):
            return _attr(operand)
    return ""


def _interpolated(value: ast.expr | None) -> ast.expr | None:
    if isinstance(value, ast.JoinedStr):
        parts = [v for v in value.values if not isinstance(v, ast.Constant)]
        match parts:
            case [ast.FormattedValue(item, -1, None)]:
                return item
        return None
    return value


def _generator(fn: ast.FunctionDef) -> str:
    """Follow one sorted join to a yield in the same branch."""
    field = ""
    inputs = set(_params(fn)[1:])
    pending = list(_body(fn))
    while pending:
        match pending.pop():
            case ast.If(test, [ast.Assign([ast.Name(local)], value), ast.Expr(ast.Yield(out))], []):
                if (
                    field
                    or not (field := _sorted_field(value))
                    or field != _attr(test)
                    or _name(_interpolated(out)) != local
                    or _bindings(fn)[local] != 1
                ):
                    return ""
            case ast.If(test, body, []) if _attr(test):
                pending.extend(body)
            case ast.Expr(ast.Yield(value)):
                term = _interpolated(value)
                match term:
                    case ast.Call(ast.Name("str"), [operand], []) if _attr(operand):
                        continue
                    case ast.Attribute(ast.Name("self"), _) | ast.Constant(str()):
                        continue
                    case ast.Name(name) if name in inputs:
                        continue
                    case _:
                        return ""
            case _:
                return ""
    return field


def _format(
    cls: ast.ClassDef, methods: Mapping[str, ast.FunctionDef], overwritten: set[str]
) -> str:
    fn = methods.get("__str__")
    if (
        not fn
        or _params(fn) != ("self",)
        or overwritten.intersection({"__str__", "__getattribute__", "__dict__"})
        or cls.bases
        or cls.keywords
    ):
        return ""
    # Dynamic writes on a slotted instance cannot replace a method.
    if "*" in overwritten:
        for step in cls.body:
            match step:
                case ast.Assign([ast.Name("__slots__")], ast.Tuple(slots)) if all(
                    isinstance(v, ast.Constant) and v.value != "__dict__" for v in slots
                ):
                    break
        else:
            return ""
    match _body(fn):
        case [ast.Return(value)]:
            if field := _sorted_field(_interpolated(value)):
                return field
        case _:
            return ""
    match value:
        case ast.Call(ast.Attribute(ast.Constant(str()), "join"), [ast.Call(op, args, [])], []):
            name = _attr(op)
            helper = methods.get(name)
            if not helper or name in overwritten or _bindings(cls)[name] != 1:
                return ""
            params = _params(helper)
            if (
                params[:1] == ("self",)
                and len(params) == len(args) + 1
                and all(_attr(arg) for arg in args)
                and not _bindings(helper)["sorted"]
            ):
                return _generator(helper)
    return ""


_ARCHIVE = re.compile(r"\.(?:zip|tgz|tar(?:\.(?:gz|bz2|xz))?)")


def _archive(step: ast.stmt, param: str, stem: str) -> bool:
    """Every accepted suffix must be removed from the inspected input."""
    while isinstance(step, ast.If):
        match step:
            case ast.If(
                ast.Call(
                    ast.Attribute(ast.Name(arg), "endswith"), [ast.Constant(str() as ext)], []
                ),
                [
                    ast.Assign(
                        [ast.Name(out)], ast.Subscript(ast.Name(src), ast.Slice(None, stop, None))
                    )
                ],
                [other],
            ) if arg == src == param and out == stem and _ARCHIVE.fullmatch(ext):
                match stop:
                    case ast.UnaryOp(
                        ast.USub(), ast.Call(ast.Name("len"), [ast.Constant(s)], [])
                    ) if s == ext:
                        step = other
                        continue
        return False
    return isinstance(step, ast.Raise)


def _label(guard: ast.stmt, operand: str, name: str) -> str:
    """Only a diagnostic raised on this operand can qualify its short name."""
    match guard:
        case ast.If(
            ast.UnaryOp(ast.Not(), ast.Name(subject)),
            [ast.Raise(ast.Call(ast.Name(), [message], []))],
            [],
        ) if subject == operand:
            if isinstance(message, ast.JoinedStr) and message.values:
                message = message.values[0]
            if isinstance(message, ast.Constant) and isinstance(message.value, str):
                labels = list(
                    re.finditer(rf"\b(?:empty|missing) ([a-z]+ {name})\b", message.value.lower())
                )
                if len(labels) == 1:
                    return labels[0][1]
    return ""


def _converted(step: ast.stmt, operand: str, result: str) -> bool:
    if isinstance(step, ast.Try):
        if (
            step.orelse
            or step.finalbody
            or len(step.body) != 1
            or any(len(h.body) != 1 or not isinstance(h.body[0], ast.Raise) for h in step.handlers)
        ):
            return False
        step = step.body[0]
    match step:
        case ast.Assign([ast.Name(out)], ast.Call(ast.Name(), [ast.Name(value)], [])):
            return out == result and value == operand
    return False


def _partition(fn: ast.FunctionDef) -> tuple[str, ...]:
    params = _params(fn)
    if len(params) != 1 or "filename" not in fn.name.split("_") or _bindings(fn)["len"]:
        return ()
    match _body(fn):
        case [
            ast.If() as check,
            ast.Assign(
                [ast.Tuple([ast.Name(first), ast.Name(sep), ast.Name(last)])],
                ast.Call(
                    ast.Attribute(ast.Name(stem), "rpartition"), [ast.Constant(str() as char)], []
                ),
            ),
            ast.If(ast.UnaryOp(ast.Not(), ast.Name(test)), [ast.Raise()], []),
            *rest,
            ast.Return(ast.Tuple([ast.Name(a), ast.Name(b)])),
        ] if test == sep and char in _SEPARATORS.values():
            pass
        case _:
            return ()
    if (
        len({*params, first, sep, last, stem}) != 5
        or not _archive(check, params[0], stem)
        or a != first.removesuffix("_part")
        or b != last.removesuffix("_part")
        or a in (b, last, sep, stem, params[0])
        or b in (first, sep, stem, params[0])
    ):
        return ()
    labels = [a]
    if rest and isinstance(rest[0], ast.If):
        if not (label := _label(rest.pop(0), first, a)):
            return ()
        labels.append(label)
    for original, result in ((first, a), (last, b)):
        if original != result and (not rest or not _converted(rest.pop(0), original, result)):
            return ()
    return tuple(f"split:{char}:{label}:{b}" for label in labels) if not rest else ()


def _indexed(
    catalog: FileCatalog, path: str, owner: str, node: ast.ClassDef | ast.FunctionDef
) -> bool:
    qualified = owner + "::" + node.name
    rows = [r for r in catalog._owners.get(node.name, ()) if r.qualified == qualified]
    return (
        len(rows) == 1
        and rows[0].path == path
        and rows[0].tier == "treesitter"
        and rows[0].kind == ("class" if isinstance(node, ast.ClassDef) else "function")
        and (rows[0].start, rows[0].end) == (node.lineno, node.end_lineno)
        and not node.decorator_list
    )


def _writes(tree: ast.Module) -> set[str]:
    overwritten = set()
    for n in ast.walk(tree):
        match n:
            case ast.Attribute(_, name, ast.Store() | ast.Del()):
                overwritten.add(name)
            case ast.Subscript(
                ast.Attribute(_, "__dict__") | ast.Call(ast.Name("vars")),
                index,
                ast.Store() | ast.Del(),
            ):
                if isinstance(index, ast.Constant) and isinstance(index.value, str):
                    overwritten.add(index.value)
                else:
                    overwritten.add("__dict__")
            case ast.Call(
                ast.Attribute(
                    ast.Attribute(_, "__dict__") | ast.Call(ast.Name("vars")),
                    "update" | "setdefault" | "__setitem__" | "__ior__",
                )
            ):
                overwritten.add("__dict__")
            case ast.Call(ast.Attribute(_, "__setattr__" | "__delattr__")):
                return {"__str__"}
            case ast.Call(ast.Name("setattr" | "delattr"), [_, ast.Constant(str() as key), *_]):
                overwritten.add(key)
            case ast.Call(ast.Name("setattr" | "delattr"), [ast.Name("self"), *_]):
                overwritten.add("*")
            case ast.Call(ast.Name("setattr" | "delattr")):
                overwritten.add("__str__")
    return overwritten


def _sites(catalog: FileCatalog, path: str, tree: ast.Module) -> Iterator[tuple[str, str]]:
    names = _bindings(tree)
    module = path[:-3].replace("/", ".")
    overwritten = _writes(tree)
    for item in tree.body:
        if isinstance(item, ast.FunctionDef):
            if not (keys := _partition(item)):
                continue
            trusted = not names["len"]
        elif isinstance(item, ast.ClassDef):
            members = _bindings(item)
            if members["__str__"] != 1 or members["__getattribute__"]:
                continue
            methods = {
                fn.name: fn
                for fn in item.body
                if isinstance(fn, ast.FunctionDef)
                and _indexed(catalog, path, module + "::" + item.name, fn)
            }
            if not (field := _format(item, methods, overwritten)):
                continue
            keys = (f"format:{item.name}.{field}",)
            trusted = not names["sorted"]
        else:
            continue
        # A competing operation still rules out a choice when its span is stale.
        valid = (
            trusted
            and not names["*"]
            and names[item.name] == 1
            and _indexed(catalog, path, module, item)
        )
        for key in keys:
            yield key, path if valid else ""


_JOIN = re.compile(r"\bjoin\s*\(\s*sorted\s*\(\s*self\s*\.")


def string_sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    digest: Callable[[str], bytes],
) -> dict[bytes, str]:
    matches: dict[bytes, str] = {}
    budget = 512 * 1024
    formatters = {r.path for r in catalog._owners.get("__str__", ())}
    for path, source in sources.items():
        if not (
            (path in formatters and "sorted" in source and _JOIN.search(source))
            or ("rpartition" in source and "filename" in source and "endswith" in source)
        ):
            continue
        budget -= len(source)
        if budget < 0:
            return {}
        try:
            if path not in trees:
                trees[path] = ast.parse(source)
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            return {}
        for key, site in _sites(catalog, path, trees[path]):
            marker = digest(key)
            matches[marker] = "" if marker in matches else site
    return matches
