"""Check which fields reach a Python string and which parts come from an archive name."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from itertools import pairwise
from typing import TYPE_CHECKING

from loom.file_intent import _COMMAND, _FILE_ROLE, _LOCATION, Sentence, paired_locations, sentences
from loom.file_lookups import _body, _params
from loom.file_selection import looks_named
from loom.file_validators import _attr, _bindings, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_FIND = (
    r"(?:(?:show(?: me)?|find|identify|locate|point (?:me to|out)|i(?:'m| am) looking for) "
    r"(?:the )?|(?:which|what) )"
)
_FORMATTER = r"(?:formatting (?:code|logic|step)|part of formatting|formatter)"
_FORMAT_STEP = rf"{_FIND}{_FORMATTER} (?:that )?"
_DECIDE = r"(?:determine|control|set|decide|choose)s?"
_VIA_STR = r"(?:through|via|with) (?-i:str)\(\)"
_FORMAT_HINT = re.compile(rf"\b(?:{_FORMATTER}\b|where does str\(\))")
# The nouns "order" and "formatter" can belong to different requests.
# Require a sorting operation, a claim about sequence or a round trip.
_ORDER_HINT = re.compile(
    r"\b(?:(?:re)?sort(?:s|ed|ing)?|reorder(?:s|ed|ing)?|ordered|ordering|"
    r"rearrang(?:es?|ed|ing|ement)|round[ -]?trip(?:s|ped|ping)?|"
    rf"(?:{_DECIDE}|changes?|preserves?|reverses?|alters?) (?:the |their |its )?order|"
    r"order (?:by|set|chosen|controlled|determined))\b"
)
# When the request is about selecting a formatter, its input can be
# "customer orders" or "round trip tickets". Keep any later predicate.
_SELECT_FORMATTER = re.compile(
    r"\b(?:selects?|chooses?|picks?|uses?|creates?|builds?|loads?|registers?) +"
    r"(?:[\w-]+ +){0,4}$"
)
_PASSIVE_FORMATTER = re.compile(r"\b(?:is|are|was|were|gets?|got) +(?:[\w-]+ +){0,4}$")
_FORMATTER_SELECTED = re.compile(
    r"\b(?:selected|chosen|picked|used|created|built|loaded|registered)\b"
)
_FORMAT_TOPIC = re.compile(
    r" +(?:for|of)(?: +(?:the|an?|its|their))?"
    r"(?: +(?!(?:the|an?|their|its|to|and|or|but|that|which|who|whose|where|when|while|"
    r"before|after|in|by|with|without|using|via)\b)[\w-]+){1,6}"
)
_ORDER = re.compile(
    rf"(?:{_FORMAT_STEP}|where does (?-i:str)\(\) )"
    rf"(?:{_DECIDE} (?:the )?order (?:of|for)|sorts?|orders?) "
    r"(?:the )?([a-z]\w*)('s | |\.)([a-z]\w*)",
    re.I,
)
_CHANGE = re.compile(
    rf"why (?:can|does|might|would) (?:a round[ -]?trip {_VIA_STR}|(?-i:str)\(\)) "
    r"(?:rearrange|reorder|sort) (\w+)",
    re.I,
)
_ROUND_TRIP = re.compile(
    r"why (?:do|can|might|would) (?:the )?([a-z]\w*) (?:in|of|on) (?:an? |the )?([a-z]\w*) "
    rf"(?:come back|return) in a different order after a round[ -]?trip {_VIA_STR}",
    re.I,
)
_MOVED = re.compile(
    rf"after (?:i|we) round[ -]?trip (?:an? |the )?([a-z]\w*) {_VIA_STR},? "
    r"its ([a-z]\w*) (?:have moved around|are in a different order)",
    re.I,
)
_ORDER_ONLY = re.compile(
    rf"{_FORMAT_STEP}{_DECIDE} (the|their) order(?: and explain why it changes)?", re.I
)
_ARCHIVE_NAME = r"(?:source )?archive(?: file)?(?: ?name)?"
_LABEL = r"[a-z]+(?: [a-z]+)?"
_HAS = r"(?:contains|includes|has)"
_CONTAINS = re.compile(
    rf"(?:(?:given|for|with) (?:an? |the )?{_ARCHIVE_NAME} whose |"
    rf"(?:my|our|an?|the) {_ARCHIVE_NAME}'s )"
    rf"({_LABEL}) {_HAS} ([a-z]+)[,.]? "
)
_ADJECTIVES = {"hyphenated": "-", "dashed": "-", "dotted": ".", "underscored": "_"}
_DESCRIBED = re.compile(
    rf"(?:my|our|an?|the) {_ARCHIVE_NAME} {_HAS} (?:an? )?"
    rf"(?:({'|'.join(_ADJECTIVES)})|([a-z]+)[- ](?:delimited|separated)) ({_LABEL})[,.]? "
)
_BOUNDARY = re.compile(
    rf"{_FIND}(?:line|code|step) (?:that )?(?:picks|selects|finds|chooses|decides|determines) "
    r"(?:the |which )?"
    r"(?:last |rightmost )?([a-z]+) (?:(?:marking|that marks) (?:the )?boundary between|"
    rf"separating|(?:that )?separates) (?:the )?({_LABEL}) (?:and|from) (?:the )?([a-z]+)"
)
_SPLIT = re.compile(
    r"\b(?:boundary|separat(?:es|ed|ing|ors?|ion)|r?split(?:s|ting)?|r?partition(?:s|ed|ing)?|"
    r"divides?|divided|dividing|delimit\w*)\b"
    # "Parse separate shipments with tracking codes" uses an adjective.
    # A later preposition alone cannot establish a split.
    r"|\b(?:to separate|separate (?:the|their|its|an?))\b"
    r"|(?:^|[.?!] )separate "
    # A subject can include a role ("the archive parser"). An arbitrary
    # trailing word could be the main verb in "does the reader parse ...".
    r"|\b(?:do(?:es)?|can|will|should) (?:the |an? )?[\w.()]+ "
    r"(?:(?:class|module|helper|method|function|parser|reader|code) )?"
    r"(?:(?:not|never) )?separate\b"
    r"|\b(?:which|what) (?:code )?[\w.()]+ separate\b"
)
_SEPARATORS = {
    "hyphen": "-",
    "dash": "-",
    "underscore": "_",
    "dot": ".",
    "period": ".",
    "plus": "+",
}
_SEPARATOR_ADJECTIVE = re.compile(
    rf"\b(?:[a-z]+-|(?:{'|'.join(_SEPARATORS)}|comma) +)(?:separated|delimited)\b"
)
_PLURALS = {
    word + ("es" if word.endswith(("sh", "s")) else "s"): char for word, char in _SEPARATORS.items()
}


def _boundary_request(text: str) -> str:
    if report := _CONTAINS.match(text):
        field, plural = report.groups()
        char = _PLURALS.get(plural)
    elif report := _DESCRIBED.match(text):
        adjective, word, field = report.groups()
        char = _ADJECTIVES[adjective] if adjective else _SEPARATORS.get(word)
    else:
        return ""
    if not char or not (cut := _BOUNDARY.fullmatch(text, report.end())):
        return ""
    word, left, right = cut.groups()
    short = field.split()[-1]
    if char != _SEPARATORS.get(word) or left not in (field, short) or right == short:
        return ""
    # The shorter reference still needs the full label on the checked operand.
    return f"split:{char}:{field}:{right}"


def _order_request(parts: tuple[Sentence, ...]) -> tuple[str, str] | None:
    if match := _ORDER.fullmatch(parts[0].action):
        owner, separator, field = match.groups()
        if len(parts) == 2:
            change = _CHANGE.fullmatch(parts[1].action)
            if not change or change[1] not in ("them" if field.endswith("s") else "it", field):
                return None
        if separator == ".":
            return owner, field
    elif len(parts) == 2 and (lookup := _ORDER_ONLY.fullmatch(parts[1].action)):
        if question := _ROUND_TRIP.fullmatch(parts[0].action):
            field, owner = question.groups()
        elif not parts[0].asked and (report := _MOVED.fullmatch(parts[0].action)):
            owner, field = report.groups()
        else:
            return None
        if lookup[1].lower() == "their" and not field.endswith("s"):
            return None
    else:
        return None
    return owner.capitalize() if owner.islower() else owner, field


_QUESTION = re.compile(r"(?<!\S)(?:where|which|what|how) (?!to )", re.I)


def _location_head(text: str) -> bool:
    # A relative clause ("the formatter, which sorts ...") modifies the
    # current request. A second location ("which method ...") starts a new one.
    head, _, rest = text.partition(" ")
    if head.lower() in {"where", "how"}:
        return True

    def location(role: str) -> bool:
        phrase = "which " + role
        return bool(
            _LOCATION.match(phrase)
            or _FILE_ROLE.match(phrase)
            or role.lower().startswith("part of ")
        )

    # Check "which ServiceName method" without interpreting the verb in
    # "which sorts method names" as a class. Preserve identifier case here.
    owner, _, role = rest.partition(" ")
    return location(rest) or (looks_named(owner.removesuffix("'s")) and location(role))


def _requests(prose: str) -> Iterator[str]:
    """A report can qualify both requests. A modifier in one cannot qualify the other."""
    if (pair := paired_locations(prose)) and _location_head(pair.second):
        for step in (pair.first, pair.second):
            yield f"{pair.report}. {step}" if pair.report else step
        return
    parts = sentences(prose)

    def request(part: Sentence) -> bool:
        return bool(part.asked or _COMMAND.match(part.action) or _QUESTION.match(part.action))

    report = ""
    scopes: tuple[str, ...] = (prose,)
    if len(parts) > 1 and all(map(request, parts[1:])):
        if not request(parts[0]):
            # Keep the full stop so that the first word of a question cannot
            # become the last word of the reported field.
            report = parts[0].text + ". "
            scopes = tuple(p.action for p in parts[1:])
        elif not parts[0].has("why"):
            scopes = tuple(p.action for p in parts)
    for text in scopes:
        start = 0
        for first, second in pairwise(_QUESTION.finditer(text)):
            if not _location_head(text[second.start() :]):
                continue
            # Keep a lead-in like "and in the other class, which ..." together.
            gap = text[first.end() : second.start()].lower()
            join = max(gap.rfind(" and "), gap.rfind("; "))
            if join < 0:
                join = gap.rfind(", ")
            if join >= 0:
                end = first.end() + join
                yield report + text[start:end]
                start = end + 1
        yield report + text[start:]


def _reports_order(query: str, prose: str, *, named: bool) -> bool:
    if "str()" in prose and (_ROUND_TRIP.match(query) or _MOVED.match(query)):
        return True
    if not _FORMAT_HINT.search(prose):
        return False
    # Two class names can be ordinary words. The source check for a pair
    # needs the same distinction as the lookup by declaration name.
    steps = tuple(_requests(query))
    check_input = named or len(steps) > 1

    def claim(text: str) -> bool:
        if not (formatter := _FORMAT_HINT.search(text)):
            return False
        before = text[: formatter.start()]
        tail = text[formatter.end() :]
        if (
            check_input
            and (
                _SELECT_FORMATTER.search(before)
                or (_PASSIVE_FORMATTER.search(before) and _FORMATTER_SELECTED.search(tail))
            )
            and (topic := _FORMAT_TOPIC.match(tail))
        ):
            tail = tail[topic.end() :]
        return bool(
            _ORDER_HINT.search(before)
            or re.search(r"\border of\b", before)
            or _ORDER_HINT.search(tail)
            or re.search(r"\borders?\b", tail)
        )

    return any(claim(step.lower()) for step in steps)


def _reports_split(text: str, *, named: bool) -> bool:
    if "archive" not in text:
        return False
    # A description alone can rule out a filename guess. A named lookup
    # needs a split request distinct from the archive adjective.
    if description := _DESCRIBED.match(text):
        if not named:
            return True
        text = text[description.end() :]
    elif "whose " not in text and not re.search(rf"{_ARCHIVE_NAME}(?:['’]s| {_HAS}) ", text):
        return False
    if named:
        return bool(_SPLIT.search(_SEPARATOR_ADJECTIVE.sub(" ", text)))
    return "separat" in text or bool(_SPLIT.search(text))


def string_request(catalog: FileCatalog, query: str, *, named: bool = False) -> str | None:
    """A filename alone cannot establish sorting or a split between two fields."""
    if len(query) > 256:
        return None
    prose = query.lower()
    order = _reports_order(query, prose, named=named)
    split = "archive" in prose and any(
        _reports_split(step.lower(), named=named) for step in _requests(query)
    )
    if not (order or split) or not all(m.path.endswith(".py") for m in catalog._modules):
        return None
    parts = sentences(query)
    if not 1 <= len(parts) <= 2:
        return ""
    if (
        split
        and (len(parts) == 1 or not parts[0].asked)
        and (key := _boundary_request(". ".join(p.action.lower() for p in parts)))
        and any("filename" in name.split("_") for name in catalog._owners)
    ):
        return key
    if order and (request := _order_request(parts)):
        owner, field = request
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
