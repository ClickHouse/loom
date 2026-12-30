"""Connect a parser's unconsumed prefix to the first write in Display."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_diagnostics import (
    _collection,
    _parsers,
    _separator,
    _subjects,
    collection_call,
    display_method,
    first_item,
    from_str_input,
)
from loom.file_intent import paired_locations
from loom.file_omissions import _pair, _success, _value_arm, parsed_components, parsed_prefix
from loom.file_rust import _code, _decimal, _steps, ok_value
from loom.file_selection import _locations, _root, _spelling
from loom.file_stage_links import ModuleLoader, _items, _Module, _parser, _text, rust_package

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog


_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_REPORT = re.compile(
    r"(?:I|We) parsed? (?:(?:the|an?) (?P<subject>[a-z]+) )?"
    rf"(?P<start>`?)(?P<number>{_NUMBER}\.{_NUMBER}\.{_NUMBER})(?P=start)"
    r"(?: as (?:an? |the )?(?P<quote>`?)(?P<owner>[A-Z]\w*)(?P=quote))?"
    r",? (?:and|but) it (?:prints|printed|displays|displayed) as "
    r"(?P<end>`?)(?P<symbol>[!#%&*+<=>@^|~-]{1,2})(?P=number)(?P=end)"
)
_DEFAULT = re.compile(
    r"where (?:(?:an?|the) (?:omitted|missing|implicit) operator "
    r"(?:gets|takes) (?:its|the) default|"
    r"(?:does )?(?:the )?parser (?:choose|select|pick|set|use)s? "
    r"(?:(?:an?|the) )?(?:default operator|operator (?:when|if) "
    r"(?:(?:i|we) (?:omit it|leave it out)|it is (?:omitted|missing))))"
)
_EMIT = re.compile(
    r"where (?:does )?(?:the )?formatter (?:write|emit|print|add)s? "
    r"(?:(?:the|that|this) )?(?:extra |leading )?(?:symbol|prefix|operator)"
)


class _Request(NamedTuple):
    owner: str
    symbol: str
    reverse: bool


def _request(query: str) -> _Request | None:
    if "operator" not in query.lower() or not (pair := paired_locations(query)):
        return None
    report = _REPORT.fullmatch(pair.report)
    if not report or report["subject"] and report["owner"]:
        return None
    first, second = pair.first.lower(), pair.second.lower()
    reverse = bool(_EMIT.fullmatch(first) and _DEFAULT.fullmatch(second))
    if not reverse and not (_DEFAULT.fullmatch(first) and _EMIT.fullmatch(second)):
        return None
    return _Request(report["owner"] or _root(report["subject"] or ""), report["symbol"], reverse)


def _candidates(catalog: FileCatalog) -> list[tuple[str, str, str]]:
    """Require a unique pair of methods on a root type, in separate modules."""
    result = []
    for module, owner in _parsers(catalog):
        types = catalog._owners.get(owner, ())
        writers = [
            m[1]
            for row in catalog._owners["fmt"]
            if row.tier == "treesitter"
            and row.kind == "function"
            and (m := re.fullmatch(rf"crate::(\w+)::{owner}::fmt", row.qualified))
        ]
        if (
            len(types) == len(writers) == 1
            and writers[0] != module
            and types[0].kind == "struct"
            and types[0].qualified == "crate::" + owner
            and types[0].tier == "treesitter"
        ):
            result.append((module, writers[0], owner))
    return result


def can_trace_operator(catalog: FileCatalog, query: str) -> bool:
    if not rust_package(catalog) or not (request := _request(query)):
        return False
    name = request.owner
    for _, _, owner in _candidates(catalog):
        names = _spelling(owner)
        if (
            not name
            or name == owner
            or name.islower()
            and (name == _root(owner) or names and name.startswith(names[-1]))
        ):
            return _parser() is not None
    return False


class OperatorSite(NamedTuple):
    symbol: bytes
    paths: tuple[str, str]


def operator_paths(
    query: str, sites: Mapping[bytes, OperatorSite | None], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    if not sites or not (request := _request(query)):
        return ()
    site = sites.get(digest(request.owner))
    if not site or site.symbol != digest(request.symbol):
        return ()
    return _locations(query, site.paths[::-1] if request.reverse else site.paths)


def _fallback(fn: Node) -> str:
    """Only a chain testing non-digit prefixes can prove the branch taken by a number."""
    arg = re.fullmatch(r"\((\w+):&str\)", _code(fn.child_by_field_name("parameters")))
    if not arg or fn.end_byte - fn.start_byte > 8192:
        return ""
    source = arg[1]
    body = _steps(fn.child_by_field_name("body"))
    if len(body) == 2 and (
        data := re.fullmatch(rf"let(\w+)={source}\.as_bytes\(\);", _code(body[0]))
    ):
        check = rf"{data[1]}\.first\(\)==Some\(&b'[^0-9']'\)"
        body.pop(0)
    else:
        check = rf"(?:letSome\(\w+\)={source}\.strip_prefix|{source}\.starts_with)\('[^0-9']'\)"
    if len(body) != 1 or body[0].type != "if_expression":
        return ""
    while len(body) == 1 and body[0].type == "if_expression":
        if not re.fullmatch(check, _code(body[0].child_by_field_name("condition"))):
            return ""
        body = _steps(body[0].child_by_field_name("alternative"))
    if len(body) != 1 or body[0].type != "block":
        return ""
    steps = _steps(body[0])
    if len(steps) != 1:
        return ""
    if _text(steps[0]) == "None":
        return "None"
    pair = re.fullmatch(rf"\((\w+::\w+),{source}\)", _code(steps[0]))
    return pair[1] if pair else ""


def _skips_digits(mod: _Module, branch: Node, source: str) -> bool:
    test = _code(branch.child_by_field_name("condition"))
    guard = re.fullmatch(rf"letSome\([\w,()]+\)=(\w+)\({source}\)", test)
    return bool(
        guard
        and guard[1] not in mod.imports
        and (fn := mod.functions.get(guard[1]))
        and _fallback(fn) == "None"
    )


def _variant(mod: _Module, root: _Module, enum: str, reader: str) -> str:
    if (
        mod.imports.get(enum) != "crate::"
        or not (variants := root.types.get(enum))
        or reader in mod.imports
        or not (fn := mod.functions.get(reader))
        or _code(fn.child_by_field_name("return_type")) != f"({enum},&str)"
        or not (fallback := _fallback(fn)).startswith(enum + "::")
    ):
        return ""
    member = fallback.split("::")[1]
    if member in variants:
        return fallback
    # An associated constant can name the variant independently of its spelling.
    values = [
        _code(const.child_by_field_name("value"))
        for impl in _items(mod.root)
        if impl.type == "impl_item"
        and _text(impl.child_by_field_name("type")) == enum
        and not impl.child_by_field_name("trait")
        and (body := impl.child_by_field_name("body"))
        for const in _items(body)
        if const.type == "const_item"
        and _text(const.child_by_field_name("name")) == member
        and _text(const.child_by_field_name("type")) in ("Self", enum)
    ]
    if len(values) != 1:
        return ""
    variant = values[0].replace("Self::", enum + "::")
    return variant if variant in {enum + "::" + name for name in variants} else ""


class _Parsed(NamedTuple):
    field: str
    variant: str
    digits: tuple[str, ...]


def _digits(mod: _Module, steps: list[Node], field: str, rest: str) -> tuple[str, ...]:
    """All three components must call the decimal reader on the current remainder."""
    digits: list[str] = []
    decimal = ""
    false_flags: set[str] = set()
    for step in steps:
        name = _pair(step, rest)
        expr = step.child_by_field_name("value")
        # A wildcard-only write cannot change a false flag on the numeric path.
        binding = name or _text(step.child_by_field_name("pattern"))
        false_flags.discard(binding)
        if not name or not expr:
            if _code(expr) == "false":
                false_flags.add(binding)
            continue
        if decimal:
            # parsed_components proved these branches require a delimiter.
            # Only after the third number do we know the remainder is empty.
            if len(digits) == 3 and expr.type == "if_expression":
                continue
            if (
                _code(expr.child_by_field_name("condition"))
                != f"letSome({rest})={rest}.strip_prefix('.')"
            ):
                return ()
            body = _steps(expr.child_by_field_name("consequence"))
            if body and body[0].type == "assignment_expression":
                assigned = _text(body.pop(0).child_by_field_name("left"))
                if assigned == field:
                    return ()
                false_flags.discard(assigned)
            # A wildcard can replace the default only when its reader accepts a digit.
            if len(body) == 1 and body[0].type == "if_expression":
                if not _skips_digits(mod, body[0], rest):
                    return ()
                body = _value_arm(body, rest, false_flags=false_flags)
            if not body or _pair(body[0], rest) != name:
                return ()
            expr = body[0].child_by_field_name("value")
        call = re.fullmatch(rf"(\w+)\({rest}(?:,\w+)?\)\?", _code(expr))
        if not call or decimal and decimal != call[1]:
            return ()
        decimal = call[1]
        digits.append(name)
    if (
        len(digits) != 3
        or decimal in mod.imports
        or not (fn := mod.functions.get(decimal))
        or _decimal(fn, prefix=True) not in ("u32", "u64", "u128")
    ):
        return ()
    return tuple(digits)


def _parsed(
    root: _Module, mod: _Module, owner: str, reader: Node, *, partial: bool
) -> _Parsed | None:
    decl = root.structs.get(owner)
    arg = re.fullmatch(r"\((\w+):&str\)", _code(reader.child_by_field_name("parameters")))
    steps = _steps(reader.child_by_field_name("body"))
    if not decl or not arg or len(steps) < 2 or reader.end_byte - reader.start_byte > 8192:
        return None
    source = arg[1]
    start = steps.pop(0)
    read = re.fullmatch(rf"let\(\w+,(\w+)\)=(\w+)\({source}\);", _code(start))
    if not read or read[2] == source or not (field := _pair(start, read[1])):
        return None
    rest, function = read.groups()
    fields = {
        _text(n.child_by_field_name("name")): _code(n.child_by_field_name("type"))
        for n in _steps(decl.child_by_field_name("body"))
        if n.type == "field_declaration"
    }
    if not (variant := _variant(mod, root, fields.get(field, ""), function)):
        return None
    if partial:
        if not (result := _success(steps, owner)) or result[1] != rest:
            return None
        literal = result[0]
    else:
        direct = ok_value(steps.pop())
        if (
            not direct
            or direct.type != "struct_expression"
            or _text(direct.child_by_field_name("name")) not in ("Self", owner)
        ):
            return None
        literal = direct
    values = _steps(literal.child_by_field_name("body"))
    if not any(n.type == "shorthand_field_initializer" and _text(n) == field for n in values):
        return None
    if partial and len(steps) > 1:
        if not parsed_components([start, *steps], source, rest, literal) and not parsed_prefix(
            reader, source, owner
        ):
            return None
        digits = _digits(mod, steps, field, rest)
        if not digits or not set(digits) <= {_text(n) for n in values}:
            return None
    else:
        value = rest
        if partial:
            if len(steps) != 1 or not (value := _pair(steps[0], rest)) or value == field:
                return None
            sep = _separator(rest, steps[0].child_by_field_name("value"), "split_once")
            if not re.fullmatch(r"'[^0-9.]'", sep):
                return None
        elif steps:
            return None
        digits = tuple(
            f
            for f in fields
            if fields[f] == "String" and any(_code(n) == f"{f}:{value}.to_owned()" for n in values)
        )
        if len(digits) != 1:
            return None
    return _Parsed(field, variant, digits)


def _writes(node: Node, sink: str, value: str, *, dotted: bool = False) -> bool:
    fmt = r"\.\{\}" if dotted else r"\{\}"
    return bool(
        re.fullmatch(
            rf'write!\(\s*{sink}\s*,\s*"{fmt}"\s*,\s*{re.escape(value)}\s*\)\??', _text(node)
        )
    )


def _writes_digits(steps: list[Node], sink: str, digits: tuple[str, ...]) -> bool:
    if not steps or not _writes(steps[0], sink, "self." + digits[0]):
        return False
    if len(digits) == 1:
        return len(steps) == 1 or len(steps) == 2 and _code(steps[1]) == "Ok(())"
    if len(steps) != 3 or _code(steps.pop()) != "Ok(())":
        return False
    for field in digits[1:]:
        if len(steps) != 2 or steps[1].type != "if_expression":
            return False
        test = _code(steps[1].child_by_field_name("condition"))
        binding = re.fullmatch(rf"letSome\((\w+)\)=&?self\.{field}", test)
        steps = _steps(steps[1].child_by_field_name("consequence"))
        if not binding or not steps or not _writes(steps[0], sink, binding[1], dotted=True):
            return False
    # A suffix may follow only when the value actually contains one.
    return len(steps) == 1 or bool(
        len(steps) == 2
        and steps[1].type == "if_expression"
        and not steps[1].child_by_field_name("alternative")
        and re.fullmatch(
            r"!self\.\w+\.is_empty\(\)", _code(steps[1].child_by_field_name("condition"))
        )
    )


def _formats_items(mod: _Module, owner: str, field: str) -> bool:
    """Display must forward the first item without a leading separator."""
    if not (display := display_method(mod, owner)):
        return False
    sink, steps = display
    if steps and re.fullmatch(
        rf'ifself\.{field}\.is_empty\(\)\{{return{sink}\.write_str\("[^"]*"\);\}}', _code(steps[0])
    ):
        steps.pop(0)
    if len(steps) != 2 or steps[0].type != "for_expression" or _code(steps[1]) != "Ok(())":
        return False
    loop = steps[0]
    pattern = _code(loop.child_by_field_name("pattern"))
    items = _code(loop.child_by_field_name("value"))
    body = _steps(loop.child_by_field_name("body"))
    if enumerated := re.fullmatch(r"\((\w+),(\w+)\)", pattern):
        index, pattern = enumerated.groups()
        if (
            items != f"self.{field}.iter().enumerate()"
            or len(body) != 2
            or not re.fullmatch(
                rf'if{index}>0\{{{sink}\.write_str\("[^"]*"\)\?;\}}', _code(body.pop(0))
            )
        ):
            return False
    elif items not in (f"&self.{field}", f"self.{field}.iter()"):
        return False
    return (
        pattern.isidentifier()
        and pattern != sink
        and len(body) == 1
        and _writes(body[0], sink, pattern)
    )


def _prefix(mod: _Module, owner: str, parsed: _Parsed) -> str:
    if not (display := display_method(mod, owner)):
        return ""
    sink, steps = display
    enum = parsed.variant.split("::")[0]
    if (
        mod.imports.get(enum) != "crate::"
        or len(steps) < 3
        or steps[0].type != "let_declaration"
        or not (name := _text(steps[0].child_by_field_name("pattern"))).isidentifier()
        or name == sink
        or not (match := steps[0].child_by_field_name("value"))
        or match.type != "match_expression"
        or _code(match.child_by_field_name("value")) != "self." + parsed.field
        or _code(steps[1]) != f"{sink}.write_str({name})?"
        or not _writes_digits(steps[2:], sink, parsed.digits)
    ):
        return ""
    symbols = {}
    for arm in _steps(match.child_by_field_name("body")):
        key = arm.child_by_field_name("pattern")
        pattern = _code(key)
        value = arm.child_by_field_name("value")
        if (
            not key
            or key.child_by_field_name("condition")
            or not re.fullmatch(rf"{enum}::\w+", pattern)
            or pattern in symbols
            or not value
            or value.type != "string_literal"
            or any(n.type == "attribute_item" for n in arm.named_children)
        ):
            return ""
        symbols[pattern] = _text(value)[1:-1]
    return symbols.get(parsed.variant, "")


def _symbol(root: _Module, mod: _Module, out: _Module, owner: str) -> str:
    reader = mod.functions.get(owner + "::from_str")
    if not reader or not (signature := from_str_input(reader, mod)):
        return ""
    source, error = signature
    steps = _steps(reader.child_by_field_name("body"))
    collection = _collection(owner, root.structs[owner], steps.pop()) if steps else None
    if collection:
        field, ty = collection
        if not steps or field == source or not _formats_items(out, owner, field):
            return ""
        if re.search(r"\.trim(?:_start)?_matches\('[0-9.]'\)", _code(steps[0])):
            return ""
        for step in steps:
            if step.type == "if_expression" and not _skips_digits(mod, step, source):
                return ""
        if not (call := collection_call(steps, source, field, mod)):
            return ""
        if (
            not (first := first_item(call[0], ty, error, mod, indexed=call[1]))
            or not first.split.reader
        ):
            return ""
        reader = first.split.reader
        owner = ty[4:-1]
    if mod.imports.get(owner) != "crate::" or out.imports.get(owner) != "crate::":
        return ""
    parsed = _parsed(root, mod, owner, reader, partial=bool(collection))
    return _prefix(out, owner, parsed) if parsed else ""


def operator_sites(
    catalog: FileCatalog, load: ModuleLoader | None, digest: Callable[[str], bytes]
) -> dict[bytes, OperatorSite | None]:
    if not load or not (candidates := _candidates(catalog)) or not (root := load("lib")):
        return {}
    sites: dict[bytes, OperatorSite | None] = {}
    for module, writer, owner in candidates:
        if (
            module not in root.children
            or writer not in root.children
            or not (decl := root.structs.get(owner))
            or not (mod := load(module))
            or not (out := load(writer))
            or mod.imports.get(owner) != "crate::"
            or out.imports.get(owner) != "crate::"
            or "write" in out.imports
            or any(
                node.type == "macro_definition"
                and _text(node.child_by_field_name("name")) == "write"
                for scope in (root, out)
                for node in scope.root.named_children
            )
            or not (symbol := _symbol(root, mod, out, owner))
        ):
            continue
        site = OperatorSite(digest(symbol), (mod.path, out.path))
        for name in _subjects(owner, decl) | {owner}:
            key = digest(name)
            sites[key] = site if key not in sites else None
    return sites
